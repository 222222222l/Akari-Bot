# akari_image.py - 调用 ComfyUI 工作流自主生成图片并发送到 QQ
import json
import os
import random
import re
import threading
import time
import urllib.parse
import urllib.request

MAX_UPLOAD = 4 * 1024 * 1024
NL = chr(10)
_gen_lock = threading.Semaphore(1)
_send_ts = {}

RATIOS = {
    '1:1': '1:1 (Square)',
    '2:3': '2:3 (Portrait Photo)',
    '3:2': '3:2 (Photo)',
    '3:4': '3:4 (Portrait Standard)',
    '4:3': '4:3 (Standard)',
    '9:16': '9:16 (Portrait Widescreen)',
    '16:9': '16:9 (Widescreen)',
    '21:9': '21:9 (Ultrawide)',
}
_ALIAS = {
    '方': '1:1', '正方': '1:1', '方形': '1:1', '头像': '1:1',
    '横': '16:9', '横屏': '16:9', '横图': '16:9', '壁纸': '16:9',
    '竖': '9:16', '竖屏': '9:16', '竖图': '9:16', '手机': '9:16',
    '宽': '21:9', '超宽': '21:9', '人像': '2:3', '肖像': '3:4',
}


def norm_ratio(s):
    s = (s or '').strip().replace('：', ':').replace(' ', '')
    if not s:
        return RATIOS['1:1']
    if s in RATIOS:
        return RATIOS[s]
    if s in _ALIAS:
        return RATIOS[_ALIAS[s]]
    m = re.search(r'([0-9]+)[_:xX/]([0-9]+)', s)
    if m:
        k = m.group(1) + ':' + m.group(2)
        if k in RATIOS:
            return RATIOS[k]
    return RATIOS['1:1']


def _req(url, data=None, ctype='application/json', timeout=30):
    body = None
    headers = {'Accept': 'application/json, image/*, */*'}
    if data is not None:
        body = data if isinstance(data, bytes) else json.dumps(data).encode('utf-8')
        headers['Content-Type'] = ctype
    req = urllib.request.Request(url, data=body, headers=headers,
                                 method='POST' if data is not None else 'GET')
    return urllib.request.urlopen(req, timeout=timeout)


def _api(cfg, path, data=None, timeout=30):
    base = (cfg.get('comfy_url') or 'http://127.0.0.1:8190').rstrip('/')
    return json.load(_req(base + path, data=data, timeout=timeout))


# 画阿卡林本人才带触发词，画别的内容不带
_AKARI_RE = re.compile('(?i)(akaza|akari|akarin|赤座|灯里|阿卡林|团子头)')


def uses_akari(text, cfg=None):
    '''True 表示这张是画阿卡林本人，要走带 LoRA 的工作流。'''
    trig = (cfg or {}).get('image_trigger', 'Akaza-Akari')
    raw = (text or '')
    if trig and trig.lower() in raw.lower():
        return True
    return bool(_AKARI_RE.search(raw))

def ensure_trigger(text, cfg=None):
    '''提示词里提到阿卡林就补触发词，其他内容原样返回。'''
    trig = (cfg or {}).get('image_trigger', 'Akaza-Akari')
    text = (text or '').strip()
    if not trig or not text:
        return text
    if trig.lower() in text.lower():
        return text
    if _AKARI_RE.search(text):
        return trig + ', ' + text
    return text

def build_workflow(cfg, text, ratio, seed=None, model='krea2', references=None, size=None):
    '''组装工作流。size 可以是已解析的尺寸（带 width/height），也可以是 parse_request 的原始尺寸参数。'''
    if size and 'label' not in size:
        from akari_image_models import resolve_size
        size = resolve_size(cfg, model, ratio, size)
    if model == 'moss-image':
        if references:
            raise ValueError('MOSS Image 当前只支持文字生图')
        from akari_image_models import moss_workflow
        return moss_workflow(cfg, text, ratio, seed if seed is not None else random.randint(1, 2 ** 53), size=size)
    if model not in ('krea2', 'qwen-image-2.1'):
        raise ValueError('不支持的生图模型：' + str(model))
    if model == 'qwen-image-2.1':
        from akari_image_models import qwen_workflow
        return qwen_workflow(cfg, text, ratio, seed if seed is not None else random.randint(1, 2 ** 53), references or [], size=size)
    if uses_akari(text, cfg):
        wf_path = (cfg.get('comfy_workflow')
                   or '/mnt/Comfyui/workflow/image_krea2_turbo_t2i.json')
    else:
        wf_path = (cfg.get('comfy_workflow_plain')
                   or '/mnt/Comfyui/workflow/image_krea2_turbo_t2i_plain.json')
        if not os.path.isfile(wf_path):
            wf_path = (cfg.get('comfy_workflow')
                       or '/mnt/Comfyui/workflow/image_krea2_turbo_t2i.json')
    with open(wf_path, encoding='utf-8') as f:
        wf = json.load(f)
    if seed is None:
        seed = random.randint(1, 2 ** 53)
    nt = str(cfg.get('image_node_text', '51'))
    nr = str(cfg.get('image_node_ratio', '49'))
    ns = str(cfg.get('image_node_sampler', '53'))
    nl = str(cfg.get('image_node_latent', '52'))
    for need in (nt, nr, ns):
        if need not in wf:
            raise RuntimeError('workflow node missing: ' + need)
    if size is not None and nl not in wf:
        raise RuntimeError('workflow node missing: ' + nl)
    text = ensure_trigger(text, cfg)
    wf[nt]['inputs']['text'] = text
    wf[nr]['inputs']['aspect_ratio'] = ratio
    wf[nr]['inputs']['megapixels'] = float(cfg.get('image_megapixels', 1.0))
    if size is not None:
        # 直接给空潜空间写死宽高，绕开 ResolutionSelector（它只认固定比例枚举）
        wf[nl]['inputs']['width'] = int(size['width'])
        wf[nl]['inputs']['height'] = int(size['height'])
    wf[ns]['inputs']['seed'] = seed
    prefix = 'akari_' + time.strftime('%m%d_%H%M%S')
    for node in wf.values():
        if isinstance(node, dict) and node.get('class_type') == 'SaveImage':
            node['inputs']['filename_prefix'] = prefix
    return wf, seed


def _err_detail(h, pid):
    try:
        ent = h.get(pid) or {}
        msgs = ((ent.get('status') or {}).get('messages')) or []
        for m in msgs:
            if isinstance(m, list) and m and m[0] == 'execution_error':
                d = m[1] if len(m) > 1 and isinstance(m[1], dict) else {}
                return '%s | node=%s' % (str(d.get('exception_message'))[:200],
                                         str(d.get('node_id'))[:20])
        return json.dumps(ent.get('status'), ensure_ascii=False)[:250]
    except Exception:
        return 'unknown'


def _fit_send_size(cfg, log, data):
    """QQ 上传有大小上限，出图越大越容易超：先无损重压，再转 JPEG，最后才等比缩小。"""
    limit = int(cfg.get('image_max_send_bytes', MAX_UPLOAD))
    if limit <= 0 or len(data) <= limit:
        return data
    try:
        import io
        from PIL import Image
    except Exception:
        return data
    best = data
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.seek(0)
            base = im.convert('RGBA' if 'A' in im.getbands() or 'transparency' in im.info else 'RGB')
        alpha = base.mode == 'RGBA'
        candidates = [('PNG', 1.0, None)]
        if not alpha:                       # 透明通道只能留在 PNG 里
            candidates += [('JPEG', 1.0, 92), ('JPEG', 1.0, 84), ('JPEG', 1.0, 74)]
        for scale in (0.9, 0.8, 0.7, 0.6):
            candidates.append(('PNG' if alpha else 'JPEG', scale, 88))
        for fmt, scale, quality in candidates:
            frame = base
            if scale < 1.0:
                frame = base.resize((max(16, round(base.width * scale)), max(16, round(base.height * scale))),
                                    Image.Resampling.LANCZOS)
            out = io.BytesIO()
            frame.save(out, format=fmt, optimize=True, **({'quality': quality} if quality else {}))
            packed = out.getvalue()
            if len(packed) <= limit:
                if fmt != 'PNG' or scale < 1.0:
                    log('image refitted for upload format=%s %dx%d bytes=%d' % (
                        fmt.lower(), frame.width, frame.height, len(packed)))
                return packed
            best = packed
        log('image still over upload limit after refit bytes=%d limit=%d' % (len(best), limit))
    except Exception as exc:
        log('image fit failed (%s); sending original %d bytes' % (type(exc).__name__, len(data)))
    return best


def _resize_to_request(cfg, log, data, size):
    """尺寸只是为了对齐倍数被微微挪动过时，把成品等比还原成用户点名的像素。"""
    if not size or not size.get('resizable'):
        return data
    want = size.get('requested') or {}
    try:
        tw, th = int(want['width']), int(want['height'])
    except (KeyError, TypeError, ValueError):
        return data
    if tw <= 0 or th <= 0 or (tw, th) == (size.get('width'), size.get('height')):
        return data
    try:
        import io
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            im.seek(0)
            frame = im.convert('RGBA' if 'A' in im.getbands() or 'transparency' in im.info else 'RGB')
            frame = frame.resize((tw, th), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        frame.save(out, format='PNG', optimize=True)
        log('image resized to requested %dx%d (canvas was %dx%d)' % (
            tw, th, size.get('width'), size.get('height')))
        return out.getvalue()
    except Exception as exc:
        log('image resize skipped (%s)' % type(exc).__name__)
        return data


def generate(cfg, log, text, ratio='1:1', timeout=None, model='krea2', references=None, size=None):
    """跑一次工作流。返回 (png_bytes, seed)。失败抛异常。"""
    timeout = int(timeout or (cfg.get('qwen_image_timeout', 600) if model == 'qwen-image-2.1'
                             else cfg.get('moss_image_timeout', 600) if model == 'moss-image'
                             else cfg.get('image_timeout', 180)))
    if size and 'label' not in size:      # 原始尺寸参数先解析，后面的日志和还原都用同一个结果
        from akari_image_models import resolve_size
        size = resolve_size(cfg, model, ratio, size)
    wf, seed = build_workflow(cfg, text, ratio, model=model, references=references, size=size)
    cid = 'akari%d' % random.randint(1000, 9999)
    d = _api(cfg, '/prompt', {'prompt': wf, 'client_id': cid}, timeout=25)
    pid = d.get('prompt_id')
    if not pid:
        raise RuntimeError('comfy rejected: ' + json.dumps(d, ensure_ascii=False)[:400])
    log('comfy model=%s references=%d' % (model, len(references or [])))
    if size:
        log('comfy size=%s source=%s' % (size.get('label'), size.get('source') or 'auto'))
    log('comfy queued lora=%s prompt_id=%s ratio=%s seed=%d' % (
            'akari' if model == 'krea2' and uses_akari(text, cfg) else 'off', pid[:12], ratio, seed))
    base = (cfg.get('comfy_url') or 'http://127.0.0.1:8190').rstrip('/')
    t0 = time.time()
    idle_logged = False
    while time.time() - t0 < timeout:
        time.sleep(1.5)
        h = _api(cfg, '/history/' + urllib.parse.quote(pid), timeout=25)
        if not h:
            if not idle_logged and time.time() - t0 > 30:
                idle_logged = True
                log('comfy still queueing after 30s')
            continue
        ent = h.get(pid) or {}
        st = ent.get('status') or {}
        if st.get('status_str') == 'error':
            raise RuntimeError('comfy error: ' + _err_detail(h, pid))
        # Only return saved output, never a reference/preview node's image.
        outputs = ent.get('outputs') or {}
        saved = [key for key, node in wf.items() if node.get('class_type') in ('SaveImage', 'SaveImageAdvanced')]
        for key in saved:
            out = outputs.get(key) or {}
            for img in (out.get('images') or []):
                q = urllib.parse.urlencode({
                    'filename': img['filename'],
                    'subfolder': img.get('subfolder', ''),
                    'type': img.get('type', 'output')})
                data = _req(base + '/view?' + q, timeout=90).read()
                if not data:
                    raise RuntimeError('comfy view returned empty')
                data = _resize_to_request(cfg, log, data, size)
                if len(data) > int(cfg.get('image_max_send_bytes', MAX_UPLOAD) or MAX_UPLOAD):
                    data = _fit_send_size(cfg, log, data)
                if len(data) > MAX_UPLOAD:
                    raise RuntimeError('image too large %d bytes' % len(data))
                log('comfy done %.1fs file=%s bytes=%d' % (
                    time.time() - t0, img['filename'], len(data)))
                return data, seed
        if st.get('completed'):
            raise RuntimeError('comfy completed without image output')
    raise RuntimeError('comfy timeout after %ds (prompt_id=%s)' % (timeout, pid[:12]))


def send_image_bytes(cfg, ev, token, log, data, tag='img'):
    """把图片字节发到消息所在会话。返回 ok。"""
    import akari_web
    scene = ev.get('scene') or 'group'
    target = ev.get('group_openid') if scene == 'group' else ev.get('user_openid')
    if not target:
        log('image send: no target')
        return False
    # upload once, reuse file_info (the old loop re-uploaded several MB on retry)
    try:
        _u, info = akari_web.qq_upload_image(cfg['api_base'], cfg['app_id'], token,
                                             target, data, scene)
    except Exception as e:
        log('image upload failed %r' % (e,))
        return False
    for attempt in (1, 2):
        try:
            ok, detail = akari_web.qq_send_image(cfg['api_base'], cfg['app_id'], token,
                                                 target, info,
                                                 '' if attempt == 1 else (ev.get('msg_id') or ''),
                                                 scene, _log=log)
            # send first without msg_id (media + msg_id is rejected 40034024)
            log('image %s attempt=%d ok=%s' % (tag, attempt, ok))
            if ok:
                return True
        except Exception as e:
            log('image send failed attempt=%d %r' % (attempt, e))
    return False


def request(cfg, log, ev, spec, token_get):
    """按 spec 生成并发出。spec 形如 '提示词 | 16:9 | 1024x576 | krea2'。返回 (ok, 说明)。"""
    if not cfg.get('image_enabled', True):
        return False, 'disabled'
    from akari_image_models import parse_request, refine, resolve_size, size_label, upload_references
    try:
        text, ratio, model, attachments, size_spec = parse_request(cfg, ev, spec)
        ratio = norm_ratio(ratio)
    except ValueError as exc:
        return False, str(exc)
    if not text:
        return False, 'empty prompt'
    scope = (ev.get('scene') or 'g') + ':' + (
        ev.get('group_openid') or ev.get('user_openid') or '')
    cd = int(cfg.get('image_cooldown_secs', 120))
    max_wait = int(cfg.get('image_wait_secs', 240))
    arrived = time.time()
    deadline = arrived + max_wait
    # 冷却期内不再直接丢弃请求（此前重画请求会在这里被静默丢掉，ComfyUI 收不到任务）：
    # 等待冷却结束，总等待受 image_wait_secs 约束
    last_log = 0.0
    while cd > 0 and time.time() - _send_ts.get(scope, 0) < cd:
        left = cd - (time.time() - _send_ts.get(scope, 0))
        if time.time() > deadline:
            log('image wait gave up (cooldown) scope=%s left=%ds' % (scope[:24], int(left)))
            return False, 'wait timeout'
        if time.time() - last_log >= 15:
            last_log = time.time()
            log('image waiting cooldown scope=%s left=%ds' % (scope[:24], int(left)))
        time.sleep(2.0)
    # 排队期间同一会话已经有更新的图发出去了 -> 这张不用重复画
    if _send_ts.get(scope, 0) > arrived:
        log('image joined (newer image already sent) scope=%s' % scope[:24])
        return True, 'joined'
    if not _gen_lock.acquire(timeout=max(1.0, deadline - time.time())):
        log('image wait gave up (busy) scope=%s' % scope[:24])
        return False, 'wait timeout'
    if _send_ts.get(scope, 0) > arrived:
        _gen_lock.release()
        log('image joined (sent while waiting lock) scope=%s' % scope[:24])
        return True, 'joined'
    try:
        references = upload_references(cfg, attachments, _req)
        size = resolve_size(cfg, model, ratio, size_spec)
        if size and references:
            # 参考图编辑的画布跟着图1走，尺寸参数只能用比例描述，不能强行改像素
            log('image size %s ignored in edit mode (canvas follows reference 1)' % size.get('label'))
            size = None
        if size:
            log('image size %s from %s%s' % (size.get('label'), size.get('source') or 'ratio',
                                             '' if size.get('exact') else ' (adjusted)'))
        text = refine(cfg, log, text, model, len(references), ratio=ratio, size=size)
        data, seed = generate(cfg, log, text, ratio, model=model, references=references, size=size)
        ok = send_image_bytes(cfg, ev, token_get(), log, data, tag=str(seed)[:6])
        if ok:
            _send_ts[scope] = time.time()
        return ok, ('seed=%d size=%s' % (seed, size_label(size))) if size else 'seed=%d' % seed
    except Exception as e:
        log('image generate error %r' % (e,))
        return False, repr(e)[:160]
    finally:
        _gen_lock.release()


def parse_spec(spec):
    """'提示词 | 16:9' -> (prompt, ratio)"""
    s = (spec or '').strip()
    if not s:
        return '', RATIOS['1:1']
    parts = re.split('[|｜]', s, maxsplit=1)
    text = parts[0].strip()
    ratio = norm_ratio(parts[1]) if len(parts) > 1 else RATIOS['1:1']
    return text[:900], ratio


_IMG_RE = re.compile(r'(?i)^\s*(IMAGES?|IMAGEGEN|GENIMAGE|画图|生成图片|生图|画一张)'
                     r'\s*[:：]\s*(.*)$')


def extract(text):
    """把画图指令行从正文摘出来。返回 (干净正文, [spec...])"""
    out, specs = [], []
    for ln in (text or '').split(NL):
        m = _IMG_RE.match(ln)
        if m:
            specs.append(m.group(2).strip()[:5000])
        else:
            out.append(ln)
    return NL.join(out).strip(), specs


_HINT = [
    '',
    '',
    '【画图】除了表情包，你还能用 ComfyUI 真的画一张图发到群里。',
    '调用方式：在回复的最末尾单独一行写',
    'IMAGE: 画面描述 | 比例 | 尺寸 | krea2 或 qwen-image-2.1 或 moss-image',
    '（尺寸可省；比例、尺寸、模型三样顺序可换，不需要的直接不写）',
    '用户可以直接说“用krea2生图”、“用qwen image2.1生图”或“用MOSS生图”；必须遵从指定的模型。未指定时默认krea2。',
    'MOSS、MOSS Image、MOSS-Image-SFT均使用moss-image，当前接入SFT版本。指定MOSS时必须输出IMAGE指令并选择moss-image，不要改用其他模型或派发代理任务。',
    '例：IMAGE: 一只橘猫坐在窗边，温暖阳光，水彩风格 | 16:9 | moss-image',
    '编辑图片：用户在本条消息上传1至3张图片并说明修改要求，使用qwen-image-2.1。',
    '图1为编辑目标，其余是参考图，提示词用<image1>、<image2>、<image3>按上传顺序指代。超过3张请让用户重新上传。',
    '例：IMAGE: 保持<image1>的人物，用<image2>的衣服和<image3>的背景 | 1:1 | qwen-image-2.1',
    'Krea2和MOSS目前只支持文生图。用户指定这两个模型并带参考图时，说明需要改用Qwen编辑。Qwen Image 2.1和MOSS不使用阿卡林LoRA，画阿卡林时请描述外观。',
    '系统默认用Qwen3.8-27B润色提示词；MOSS专用官方moss-image-prompt-enhancer规则，自动选择caption或Layout并编译。你只需完整保留用户的画面、原文文字、比例与尺寸要求，不要自己输出坐标。',
    '',
    '比例只能从这几个里挑：1:1、4:3、3:2、16:9、21:9、3:4、2:3、9:16',
    '（不写就默认 1:1；手机竖图用 9:16，横向场景用 16:9）。',
    '只要对方说了横、竖、壁纸、头像、全屏这类词，就必须在竖线后面写明比例，不要漏掉。',
    '',
    '尺寸（想多大就写多大）：',
    '- 具体像素：1024x1536、2048x2048（宽x高）',
    '- 档位：480p、720p、1080p、1440p、2160p（短边像素）、2m（百万像素）、2k、4k、高清、超清',
    '- 例：IMAGE: 一只橘猫坐在窗边，温暖阳光 | 16:9 | 1920x1080 | krea2',
    '- 对方说了具体分辨率、多少像素、几K、高清超清、宽高比例，就必须在竖线里把尺寸带上，不要自己默默改成默认值。',
    '- 写了具体像素就以像素为准，比例只当参考；只写档位（1080p、2k、2m）时按比例算出像素。',
    '- 系统会把尺寸调成 16 的倍数并限制总像素（Krea2/Qwen 约 4 百万，MOSS 约 2 百万）；参考图编辑的画布跟原图，尺寸参数会被忽略。',
    '',
    'Krea2触发词：仅使用krea2画阿卡林本人（阿卡林、灯里、我、粉发团子头）时才带 Akaza-Akari，放在最前面。',
    'Krea2例：IMAGE: Akaza-Akari, 粉发团子头少女坐在学校天台上看夕阳 | 3:4 | krea2',
    '画别人、动物、风景、食物、物品时不要带这个词。使用MOSS或Qwen画阿卡林时直接描述粉发双团子头、呆毛、紫色眼睛等外观。',
    '',
    '什么时候用：',
    '1. 别人明确要你画、要你生成一张图，或者想要壁纸、头像、设定图。',
    '2. 想表达的东西表情包完全装不下（具体场景、具体角色长相、具体构图）。',
    '3. 但如果对方要的是“会动的”“动图”“GIF”“让它动起来”，'
    '那就不要用 IMAGE，改用下面的 VIDEO 指令，发静图过去等于没做。',
    '除此之外的日常聊天绝对不要画图——画一张要等几十秒，很占显卡。',
    '',
    '注意：',
    '- 提示词中英文都行，写清楚主体、动作、场景、光线、风格。',
    '- 这个工作流没有负面提示词的位置，要避开什么就在正向里写清楚要什么。',
    '- 一条回复最多画一张，图和表情包同一轮只用一种。',
    '- 决定要画时，正文里先跟对方说一句你去画了，因为要等一会儿。',
]


def hint(cfg=None):
    return NL.join(_HINT).replace('未指定时默认krea2', '未指定时默认' + (cfg or {}).get('image_default_model', 'krea2'))
