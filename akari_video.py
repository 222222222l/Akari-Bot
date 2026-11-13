# akari_video.py - 把静图送进 ComfyUI 视频工作流，产出 GIF 发到 QQ
#
# 指令格式：VIDEO: [首帧来源] [尾帧来源] | 怎么动 | 比例 | 秒数
#   首帧来源三选一：
#     @附件 / @attach / @1     用对方这条消息发来的图（@2 是第二张）
#     @文件名 或 @绝对路径      显式指定已有图片（ComfyUI 的 input/output 目录）
#     留空而直接写画面描述      由我用画图工作流现画一张首帧
#   再写第二个来源（如 "@附件 @2"）就是首尾帧生成：第一张当开头、第二张当结尾。
#   工作流节点 MiniMaxH3ImageToVideo 的 last_frame 可选输入即为此准备，
#   本地权重 minimax_h3_fl2va_bf16（fl2v = first-last-to-video）本就支持首尾帧。
#
# 发出去的是压过一遍的 GIF，原片（mp4）默认存在 state/videos/，随时能要回来：
#   VIDEO: @附件 | 动作 | 4秒 | mp4     生成时就把原片一起发
#   MP4: 2                              取回本会话第 2 新的原片（空=最新）
#   /视频 2                             同一件事的指令写法
import base64
import io
import json
import os
import random
import re
import threading
import time
import urllib.parse
import urllib.request

NL = chr(10)
SAFE_BYTES = int(3.6 * 1024 * 1024)
MAX_FRAME_PX = 12000000
RAW_MAX_BYTES = 100 * 1024 * 1024      # 再大 QQ 也发不动
MP4_FORMAT = 'video/h264-mp4'
MP4_NODE = '901'                        # 原片输出节点（临时拼到工作流里）
MP4_EXT = ('.mp4', '.webm', '.mov', '.mkv')
_gen_lock = threading.Semaphore(1)
_send_ts = {}

# (缩放比, 每 N 帧留 1 帧, 色数) 画质从高往低试，直到塞进 QQ 的 4MB 上限
_LADDER = [(1.0, 2, 192), (0.8, 2, 160), (0.7, 2, 128), (0.6, 2, 128),
           (0.6, 3, 96), (0.5, 3, 80)]

_DEF_MOTION = 'the subject moves gently and naturally, subtle breathing, soft motion'
# 首尾帧生成失败时补一句，避免单帧模式照着尾帧的描述往反方向跑
_FLF_FALLBACK_MOTION = ', ending in the described final state'
_ATTACH_WORDS = ('附件', '附件图', '这张图', '这张', '这图', '上面那张', '刚才那张',
                 'attach', 'attached', 'image', 'img', 'this')
# 尾帧引用里要剥掉的连接词/标点（@附件 @2 / @1->@2 / 图1和图2）
_CONNECTORS = ' \t\r\n|｜>@~～+＋、,，。和与跟至到是-'
_ATTACH_ALIAS = ('附件图', '附件', '这张图', '这张', '这图', '上面那张', '刚才那张',
                 '我发的', '我这张', 'attach', 'attached', 'image', 'img', 'this', '图')
_CN_DIGIT = {'一': '1', '二': '2', '两': '2', '三': '3', '四': '4'}
# 对方话里的“首尾帧”意图（两张图分别当开头和结尾）
_FLF_WORDS = ('首尾帧', '首尾幀', '首尾', '尾帧', 'first-last', 'first last',
              'firstandlast', 'first and last', 'flf', 'lastframe', 'last frame',
              '首帧和尾帧', '开头和结尾', '第一张和最后一张', '图1和图2', '图一和图二')
# 对方发了图又用这些词指着它 -> 首帧直接用那张附件，不用模型写 @附件
_DEICTIC = ('这张', '这图', '上面那张', '刚才那张', '我发的', '我这张',
            '帮我动', '让它动', '让她动', '让他动', '动起来', '动一下', '做成动图',
            'animate this', 'make it move', 'this image', 'this photo')


def _req(url, data=None, timeout=60, headers=None):
    body = None
    hd = {'Accept': 'application/json, image/*, */*'}
    if headers:
        hd.update(headers)
    if data is not None:
        body = data if isinstance(data, bytes) else json.dumps(data).encode('utf-8')
        hd['Content-Type'] = 'application/json'
    r = urllib.request.Request(url, data=body, headers=hd,
                               method='POST' if data is not None else 'GET')
    return urllib.request.urlopen(r, timeout=timeout)


def _base(cfg):
    return (cfg.get('video_comfy_url') or cfg.get('comfy_url')
            or 'http://127.0.0.1:8190').rstrip('/')


def _api(cfg, path, data=None, timeout=30):
    return json.load(_req(_base(cfg) + path, data=data, timeout=timeout))


def _find_all(wf, cls):
    hit = [nid for nid, nd in wf.items()
           if isinstance(nd, dict) and nd.get('class_type') == cls]
    # dict 顺序不稳，按数字 id 排，保证“第一张 LoadImage = 首帧”这种约定可复现
    return sorted(hit, key=lambda n: (0, int(n)) if n.isdigit() else (1, n))


def _find(wf, cls):
    hit = _find_all(wf, cls)
    if not hit:
        raise RuntimeError('workflow node missing: ' + cls)
    return hit[0]


def _add_last_frame_loader(wf):
    """工作流里只有一个 LoadImage 时，现场克隆一个当尾帧来源并接到 last_frame。"""
    tgt = _find(wf, 'MiniMaxH3ImageToVideo')
    if isinstance(wf[tgt]['inputs'].get('last_frame'), list):
        return _find_all(wf, 'LoadImage')
    ids = [n for n in wf if n.isdigit()]
    new_id = str(max(int(i) for i in ids) + 1) if ids else str(len(wf) + 1)
    wf[new_id] = {'inputs': {'image': ''}, 'class_type': 'LoadImage',
                  '_meta': {'title': '加载图像（尾帧）'}}
    wf[tgt]['inputs']['last_frame'] = [new_id, 0]
    return _find_all(wf, 'LoadImage')


_I2V_WF_DEFAULT = '/mnt/Comfyui/workflow/video_minimax_h3_i2v.json'
_FLF_WF_DEFAULT = '/mnt/Comfyui/workflow/video_minimax_h3_flf2v.json'


def _combine_nodes(wf):
    return [nid for nid, n in wf.items()
            if isinstance(n, dict) and n.get('class_type') == 'VHS_VideoCombine']


def _as_mp4(node, cfg):
    """把一个 Video Combine 改成编 mp4：同一批帧，只是换个封装，不重跑模型。"""
    node['inputs'].update({'format': MP4_FORMAT, 'pix_fmt': 'yuv420p',
                           'crf': max(0, min(51, int(cfg.get('video_mp4_crf', 19)))),
                           'save_metadata': True, 'trim_to_audio': False, 'pingpong': False})
    node['_meta'] = dict(node.get('_meta') or {}, title='Raw MP4 (original)')
    return node


def build_workflow(cfg, png_name, motion, seconds, seed=None, last_png_name=None, raw_mode=None):
    """last_png_name 非空 => 首尾帧(fl2v)工作流，两张图分别接 first_frame/last_frame。

    raw_mode：None=只出 GIF；'both'= GIF + 额外一个 mp4 原片节点；'only'= 只出 mp4。"""
    if last_png_name:
        wf_path = cfg.get('video_flf_workflow') or _FLF_WF_DEFAULT
        if not os.path.isfile(wf_path):
            wf_path = ''          # 没有独立的首尾帧工作流文件，稍后在 i2v 上现场拼
    else:
        wf_path = cfg.get('video_workflow') or _I2V_WF_DEFAULT
    if not wf_path or not os.path.isfile(wf_path):
        wf_path = cfg.get('video_workflow') or _I2V_WF_DEFAULT
    with open(wf_path, encoding='utf-8') as f:
        wf = json.load(f)
    if seed is None:
        seed = random.randint(1, 2 ** 53)
    dur = float(seconds)
    lo = float(cfg.get('video_secs_min', 2))
    hi = float(cfg.get('video_secs_max', 5))
    dur = min(max(dur, lo), hi)
    loads = _find_all(wf, 'LoadImage')
    if last_png_name and len(loads) < 2:
        loads = _add_last_frame_loader(wf)
    wf[loads[0]]['inputs']['image'] = png_name
    tgt = _find(wf, 'MiniMaxH3ImageToVideo')
    if last_png_name:
        wf[loads[1]]['inputs']['image'] = last_png_name
        wf[tgt]['inputs']['last_frame'] = [loads[1], 0]
    else:
        wf[tgt]['inputs'].pop('last_frame', None)
    wf[tgt]['inputs']['prompt'] = motion
    wf[_find(wf, 'RandomNoise')]['inputs']['noise_seed'] = seed
    wf[_find(wf, 'PrimitiveFloat')]['inputs']['value'] = dur
    if cfg.get('video_megapixels'):
        wf[_find(wf, 'ImageScaleToTotalPixels')]['inputs']['megapixels'] = float(
            cfg['video_megapixels'])
    prefix = 'akari_' + time.strftime('%m%d_%H%M%S')
    for nid in _combine_nodes(wf):
        wf[nid]['inputs']['filename_prefix'] = prefix
    if raw_mode == 'only':
        for nid in _combine_nodes(wf):
            _as_mp4(wf[nid], cfg)
    elif raw_mode == 'both' and _combine_nodes(wf):
        # 拿 GIF 那个节点照着复制一份，只换格式，节点间不会抖争同一个文件名（后缀不同）
        clone = _as_mp4(json.loads(json.dumps(wf[_combine_nodes(wf)[0]])), cfg)
        clone['inputs']['filename_prefix'] = prefix
        wf[MP4_NODE if MP4_NODE not in wf else '902'] = clone
    return wf, seed, dur


def _err_detail(ent):
    try:
        msgs = ((ent.get('status') or {}).get('messages')) or []
        for m in msgs:
            if isinstance(m, list) and m and m[0] == 'execution_error':
                d = m[1] if len(m) > 1 and isinstance(m[1], dict) else {}
                return '%s | node=%s' % (str(d.get('exception_message'))[:220],
                                         str(d.get('node_id'))[:20])
        return json.dumps(ent.get('status'), ensure_ascii=False)[:250]
    except Exception:
        return 'unknown'


# ---------------- 首帧归一化与取材 ----------------

def to_png(data, tag='frame'):
    """任何输入（png/jpg/webp/gif 的字节或 data URL）统一成 RGB PNG 字节。"""
    if isinstance(data, str):
        s = data.strip()
        if s.startswith('data:'):
            s = s.split(',', 1)[-1]
        try:
            data = base64.b64decode(s)
        except Exception:
            raise RuntimeError('bad base64 ' + tag)
    from PIL import Image
    im = Image.open(io.BytesIO(data))
    im.seek(0)                      # GIF/动图取首帧
    im = im.convert('RGB')
    if im.width * im.height > MAX_FRAME_PX:
        k = (MAX_FRAME_PX / float(im.width * im.height)) ** 0.5
        im = im.resize((max(1, int(im.width * k)), max(1, int(im.height * k))),
                       Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format='PNG')
    return buf.getvalue()


def _dirs(cfg):
    inp = cfg.get('comfy_input_dir') or '/mnt/Comfyui/input'
    out = cfg.get('comfy_output_dir') or '/mnt/Comfyui/output'
    return inp, out


def _from_local(cfg, ref):
    """按文件名或路径找图；input 找不到就去 output 挑 mtime 最新的匹配项。"""
    inp, out = _dirs(cfg)
    ref = ref.strip().strip('"').strip("'")
    if os.path.isabs(ref):
        if os.path.isfile(ref):
            return open(ref, 'rb').read(), ref
        raise RuntimeError('file not found: ' + ref[:80])
    for d in (inp, out):
        p = os.path.join(d, ref)
        if os.path.isfile(p):
            return open(p, 'rb').read(), p
    stem = re.sub(r'\.(png|jpg|jpeg|webp|gif|bmp)$', '', ref, flags=re.I)
    best = None
    for d in (inp, out):
        try:
            names = os.listdir(d)
        except Exception:
            continue
        for n in names:
            if not n.lower().endswith(('.png', '.jpg', '.jpeg', '.webp', '.gif')):
                continue
            if stem.lower() in n.lower():
                p = os.path.join(d, n)
                if best is None or os.path.getmtime(p) > os.path.getmtime(best):
                    best = p
    if best:
        return open(best, 'rb').read(), best
    raise RuntimeError('no image matching: ' + ref[:80])


def _download(url, token_get, cfg):
    cap = int(cfg.get('vision_max_bytes', 8000000))
    raw = b''
    for attempt in (1, 2):
        try:
            hd = {'User-Agent': 'Mozilla/5.0'}
            if attempt == 2 and token_get:
                hdr = {'Authorization': 'QQBot ' + token_get()}
                hd.update(hdr)
            raw = _req(url, timeout=int(cfg.get('vision_dl_timeout', 25)),
                       headers=hd).read(cap + 1)
            break
        except Exception:
            raw = b''
    if not raw:
        raise RuntimeError('download frame failed: ' + url[:90])
    if len(raw) > cap:
        raise RuntimeError('frame image too large')
    return raw


def _from_attach(cfg, log, ev, idx, token_get):
    att = [a for a in (ev.get('attachments') or []) if (a or {}).get('url')]
    if not att:
        raise RuntimeError('no attached image in this message')
    i = idx if 0 < idx <= len(att) else 1
    if i > len(att):
        i = 1
    a = att[i - 1] or {}
    url = a.get('url') or ''
    if not url.startswith('http'):
        raise RuntimeError('attached image has no url')
    log('video frame from attachment #%d/%d kind=%s' % (i, len(att), a.get('url_type')))
    return _download(url, token_get, cfg), 'attachment#' + str(i)


def _norm_ref(ref):
    """把模型写的各种写法归一成 @附件 / @2 / http… / 文件名。"""
    t = (ref or '').strip().strip('"').strip("'").strip().lstrip('@').strip()
    if not t:
        return ''
    if t.startswith('http://') or t.startswith('https://') or os.path.isabs(t):
        return t
    low = re.sub(r'\s+', '', t.lower())
    m = re.match(r'^(?:第)?(?:' + '|'.join(_ATTACH_ALIAS) + r')?([0-9]|[一二两三四])(?:张|帧|个)?$',
                 low)
    if not m:
        m = re.match(r'^(?:第)?([0-9]|[一二两三四])(?:张|帧|个)?$', low)
    if m:
        return '@' + _CN_DIGIT.get(m.group(1), m.group(1))
    if re.match(r'^(?:' + '|'.join(_ATTACH_ALIAS) + r')$', low):
        return '@附件'
    return t


def pick_frame(cfg, log, ev, ref, token_get):
    """返回 (png_bytes, 来源说明)。ref 为空表示要用文字现画，交给调用方处理。"""
    low = _norm_ref(ref)
    if not low:
        return None, ''
    if low.startswith('http://') or low.startswith('https://'):
        return to_png(_download(low, token_get, cfg)), 'url'
    if low.startswith('@'):        # @附件 / @2 —— 都是这条消息的附件
        body = low[1:]
        idx = int(body) if body.isdigit() else 1
        png = to_png(_from_attach(cfg, log, ev, idx, token_get)[0])
        return png, 'attachment' + ('#' + str(idx) if idx > 1 else '')
    data, path = _from_local(cfg, low)
    log('video frame from file ' + os.path.basename(path))
    return to_png(data), 'file:' + os.path.basename(path)[:60]


def pick_frames(cfg, log, ev, refs, token_get):
    """按顺序取众帧（[首帧, 尾帧]），空 ref 占位 (None, '')。"""
    out = []
    for r in refs:
        if not (r or '').strip():
            out.append((None, ''))
            continue
        out.append(pick_frame(cfg, log, ev, r, token_get))
    return out


# ---------------- 落盘 / 生成 / 压缩 / 发送 ----------------

def stage_frame(cfg, log, png_bytes, tag=''):
    inp, _o = _dirs(cfg)
    name = ('akari_frame_' + time.strftime('%m%d_%H%M%S') + '_' + tag
            + str(random.randint(100, 999)) + '.png')
    with open(os.path.join(inp, name), 'wb') as f:
        f.write(png_bytes)
    log('video frame staged ' + name + ' bytes=%d' % len(png_bytes))
    return name


def unstage(cfg, names):
    try:
        inp, _o = _dirs(cfg)
        for name in ([names] if isinstance(names, str) else (names or [])):
            if name:
                os.remove(os.path.join(inp, name))
    except Exception:
        pass


def generate(cfg, log, png_name, motion, seconds, timeout=None, last_png_name=None, raw_mode=None):
    """跑视频工作流。返回 (gif_bytes 或 None, seed, mp4_bytes 或 None)。失败抛异常。

    GIF 是压给 QQ 看的预览，mp4 才是原片（存 state/videos/，以后能要回去）。"""
    timeout = int(timeout or cfg.get('video_timeout', 420))
    wf, seed, dur = build_workflow(cfg, png_name, motion, seconds,
                                   last_png_name=last_png_name, raw_mode=raw_mode)
    need = 2 if raw_mode == 'both' else 1
    cid = 'akari%d' % random.randint(1000, 9999)
    d = _api(cfg, '/prompt', {'prompt': wf, 'client_id': cid}, timeout=30)
    pid = d.get('prompt_id')
    if not pid:
        raise RuntimeError('comfy rejected: ' + json.dumps(d, ensure_ascii=False)[:400])
    log('video queued prompt_id=%s dur=%ss flf=%s raw=%s seed=%d' % (
        pid[:12], dur, bool(last_png_name), raw_mode or 'gif', seed))
    base = _base(cfg)
    t0 = time.time()
    slow = False
    found = {}
    while time.time() - t0 < timeout:
        time.sleep(2)
        try:
            h = _api(cfg, '/history/' + urllib.parse.quote(pid), timeout=30)
        except Exception as e:
            log('video poll err %r' % (e,))
            continue
        if not h:
            if not slow and time.time() - t0 > 60:
                slow = True
                log('video still loading models after 60s')
            continue
        ent = h.get(pid) or {}
        st = ent.get('status') or {}
        if st.get('status_str') == 'error':
            raise RuntimeError('comfy error: ' + _err_detail(ent))
        for out in (ent.get('outputs') or {}).values():
            for key in ('gifs', 'videos', 'images'):
                for item in (out.get(key) or []):
                    name = str(item.get('filename') or '')
                    kind = 'mp4' if name.lower().endswith(MP4_EXT) else 'gif'
                    if kind in found or not name:
                        continue
                    q = urllib.parse.urlencode({
                        'filename': item['filename'],
                        'subfolder': item.get('subfolder', ''),
                        'type': item.get('type', 'output')})
                    data = _req(base + '/view?' + q, timeout=120).read()
                    if not data:
                        raise RuntimeError('comfy view returned empty')
                    found[kind] = (name, data)
                    log('video raw %.1fs file=%s bytes=%d' % (time.time() - t0, name, len(data)))
        if len(found) >= need or st.get('completed'):
            if not found:
                raise RuntimeError('comfy completed without video output')
            gif = found.get('gif', (None, None))[1]
            mp4 = found.get('mp4', (None, None))[1]
            if raw_mode == 'only':
                gif, mp4 = None, mp4 or gif
            return gif, seed, mp4
    raise RuntimeError('video timeout after %ds (prompt_id=%s)' % (timeout, pid[:12]))


def shrink_gif(cfg, log, data):
    """GIF 通常远超 QQ 的 4MB 上限，按阶梯压到能发。返回 (bytes, 说明)。"""
    if len(data) <= SAFE_BYTES:
        return data, 'raw %.2fMB ok' % (len(data) / 1048576.0)
    from PIL import Image, ImageSequence
    src = Image.open(io.BytesIO(data))
    frames = [f.convert('RGB') for f in ImageSequence.Iterator(src)]
    one = int(src.info.get('duration') or 40)
    tried = []
    for scale, keep, colors in _LADDER:
        picked = list(range(0, len(frames), keep))
        if len(picked) < 2:
            continue
        small = []
        for i in picked:
            f = frames[i]
            small.append(f.resize((max(1, int(f.width * scale)),
                                   max(1, int(f.height * scale))), Image.LANCZOS))
        # 全片共用一张调色板，避免逐帧量化导致的闪烁
        pal = small[0].quantize(colors=colors, method=2, dither=1)
        conv = [pal] + [f.quantize(palette=pal, dither=0) for f in small[1:]]
        buf = io.BytesIO()
        conv[0].save(buf, format='GIF', save_all=True, append_images=conv[1:],
                     duration=[one * keep] * len(conv), loop=0, optimize=True)
        out = buf.getvalue()
        tried.append('%.1fx%d=%.1fMB' % (scale, keep, len(out) / 1048576.0))
        if len(out) <= SAFE_BYTES:
            log('gif shrunk %dx%d frames=%d %d bytes' % (
                conv[0].width, conv[0].height, len(conv), len(out)))
            return out, '%.2fMB [%s]' % (len(out) / 1048576.0, ' > '.join(tried))
    raise RuntimeError('gif too large even after ladder: ' + ' > '.join(tried))


def send_gif(cfg, ev, token, log, data, tag='gif'):
    import akari_web
    scene = ev.get('scene') or 'group'
    target = ev.get('group_openid') if scene == 'group' else ev.get('user_openid')
    if not target:
        log('gif send: no target')
        return False
    # upload once, reuse file_info (the old loop re-uploaded several MB on retry)
    try:
        _u, info = akari_web.qq_upload_image(cfg['api_base'], cfg['app_id'], token,
                                             target, data, scene)
    except Exception as e:
        log('gif upload failed %r' % (e,))
        return False
    for attempt in (1, 2):
        try:
            ok, _d = akari_web.qq_send_image(cfg['api_base'], cfg['app_id'], token,
                                             target, info,
                                             # send first without msg_id (media + msg_id -> 40034024)
                                             '' if attempt == 1 else (ev.get('msg_id') or ''),
                                             scene, _log=log)
            log('gif %s attempt=%d ok=%s' % (tag, attempt, ok))
            if ok:
                return True
        except Exception as e:
            log('gif send failed attempt=%d %r' % (attempt, e))
    return False


# ---------------- 原片（mp4）存档与取回 ----------------

_RAW_DIR_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'state', 'videos')


def scope_of(ev):
    return ((ev or {}).get('scene') or 'g') + ':' + (
        (ev or {}).get('group_openid') or (ev or {}).get('user_openid') or '')


def _raw_dir(cfg):
    return os.path.abspath(cfg.get('video_raw_dir') or _RAW_DIR_DEFAULT)


def _raw_index_path(cfg):
    return os.path.join(_raw_dir(cfg), 'index.json')


def raw_records(cfg, ev=None):
    """存档记录（新→旧）。给了 ev 就只看这个会话（同一个群 / 同一个私聊）存下的。"""
    try:
        with open(_raw_index_path(cfg), encoding='utf-8') as f:
            items = json.load(f)
    except (OSError, ValueError):
        return []
    out = []
    for it in (items if isinstance(items, list) else []):
        if not isinstance(it, dict) or not os.path.isfile(str(it.get('path') or '')):
            continue
        if ev is not None and it.get('scope') != scope_of(ev):
            continue
        out.append(it)
    return out


def archive_raw(cfg, log, ev, data, seed, sp, src=''):
    """原片落盘 + 记一条索引，顺带删掉超出条数的老片子。返回记录或 None。"""
    if not data:
        return None
    keep = max(1, int(cfg.get('video_raw_keep', 20) or 20))
    d = _raw_dir(cfg)
    try:
        os.makedirs(d, exist_ok=True)
    except OSError as e:
        log('video raw dir failed %r' % (e,))
        return None
    stamp = time.strftime('%m%d-%H%M%S')
    dest = os.path.join(d, stamp + '.mp4')
    n = 1
    while os.path.exists(dest):        # 同一秒连做两张也别互相盖掉
        dest = os.path.join(d, '%s-%d.mp4' % (stamp, n))
        n += 1
    try:
        with open(dest, 'wb') as f:
            f.write(data)
    except OSError as e:
        log('video raw save failed %r' % (e,))
        return None
    rec = dict(id=os.path.splitext(os.path.basename(dest))[0], time=time.strftime('%m-%d %H:%M'),
               scope=scope_of(ev),
               scene=ev.get('scene') or 'group', seed=int(seed), secs=float(sp.get('secs') or 0),
               flf=bool(sp.get('flf')), motion=str(sp.get('motion') or '')[:80], frame=src[:60],
               bytes=len(data), path=dest)
    items = [rec] + [x for x in raw_records(cfg) if x.get('path') != dest]
    for old in items[keep:]:
        p = str(old.get('path') or '')
        if p.startswith(d + os.sep) and os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass
    items = items[:keep]
    try:
        idx = _raw_index_path(cfg)
        tmp = idx + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(items, f, ensure_ascii=False, indent=1)
        os.replace(tmp, idx)
    except OSError as e:
        log('video raw index failed %r' % (e,))
    log('video raw archived %s %.2fMB' % (os.path.basename(dest), len(data) / 1048576.0))
    return rec


def _num_text(v):
    try:
        f = float(v)
        return str(int(f)) if abs(f - int(f)) < .01 else ('%.1f' % f)
    except (TypeError, ValueError):
        return '?'


# “就是最近那条”的意思，后面不能再拖别的描述词（‘刚才那条睡觉的’ 得走文字匹配）
_LATEST_Q = re.compile(r'^\s*(?:最[近新]|上一个|上[一条个]|上个|上次|最后|刚才|刚刚|last|latest|newest)?'
                       r'\s*的?\s*(?:那[条个]|这[条个])?\s*(?:原片|原视频|视频|mp4|gif)?'
                       r'\s*[。.!！~～\s]*$', re.I)


def find_raw(cfg, ev, query=''):
    """按“最新 / 2 / 0930-2015 / 睡觉的”找一条原片记录。"""
    pool = raw_records(cfg, ev)
    if not pool:
        return None
    q = (query or '').strip()
    if not q or _LATEST_Q.match(q):
        return pool[0]
    m = re.fullmatch(r'#?([1-9]\d?)\s*(?:条|个|张|个视频|视频|原片)?[。.!！~～]?', q)
    if m:
        i = int(m.group(1))
        return pool[i - 1] if 1 <= i <= len(pool) else None
    # 自中文没空格，按两字重叠切片去撞描述/时间/seed，分数最高的那条赢（同分拿新的）
    key = re.sub(r'[\s,，、。.!！~～]+', '', q.lower())
    grams = {key[i:i + 2] for i in range(len(key) - 1)} or ({key} if key else set())
    best, best_score = None, 0
    for it in pool:
        blob = ' '.join(str(it.get(k) or '') for k in
                        ('id', 'time', 'seed', 'motion', 'frame')).lower()
        score = sum(1 for g in grams if g in blob)
        if score > best_score:
            best, best_score = it, score
    return best


def raw_listing(cfg, ev, limit=5):
    """本会话存了哪几条原片，报给对方看。"""
    rows = raw_records(cfg, ev)[:limit]
    if not rows:
        return '这个会话里我还没存着原片呢。'
    lines = []
    for i, it in enumerate(rows, 1):
        lines.append('%d) %s · %s秒%s · %.1fMB%s' % (
            i, it.get('time'), _num_text(it.get('secs')), ' 首尾帧' if it.get('flf') else '',
            float(it.get('bytes') or 0) / 1048576.0,
            (' · ' + str(it.get('motion'))[:18]) if it.get('motion') else ''))
    return NL.join(lines)


def send_raw_file(cfg, ev, token, log, path, tag='mp4'):
    """把原片发出去。先当视频发，不行就降成普通文件。返回 (ok, 失败原因)。"""
    import akari_web
    scene = ev.get('scene') or 'group'
    target = ev.get('group_openid') if scene == 'group' else ev.get('user_openid')
    if not target:
        return False, 'no target'
    try:
        size = os.path.getsize(str(path))
    except OSError:
        return False, '文件不在了'
    if size > RAW_MAX_BYTES:
        return False, '原片 %.1fMB 太大了' % (size / 1048576.0)
    why = ''
    for file_type in (None, 4):        # None = 按后缀认（mp4 就是视频 2），4 = 普通文件
        try:
            info = akari_web.qq_upload_file(cfg['api_base'], cfg['app_id'], token, target,
                                            str(path), scene, cfg, log, file_type=file_type)
        except Exception as e:
            why = ('%r' % (e,))[:140]
            log('raw upload failed type=%s %s' % (file_type or 'auto', why))
            continue
        # 跟 GIF 一样：先裸发，带了 msg_id 反而 40034024；不行再拿 msg_id 试一次
        for msg_id in dict.fromkeys(['', ev.get('msg_id') or '']):
            try:
                ok, detail = akari_web.qq_send_media(cfg['api_base'], cfg['app_id'], token,
                                                     target, info, msg_id, scene, _log=log)
                log('raw %s type=%s msg_id=%s ok=%s' %
                    (tag, file_type or 'auto', bool(msg_id), ok))
                if ok:
                    return True, ''
                why = str(detail)[:100]
            except Exception as e:
                why = ('%r' % (e,))[:140]
                log('raw send failed type=%s msg_id=%s %s' %
                    (file_type or 'auto', bool(msg_id), why))
    return False, why


def request_raw(cfg, log, ev, query='', token_get=None):
    """把之前那条动图的原片找出来发回去。

    返回 (ok, 给对方看的一句话, 原片是不是已经发出去了)。"""
    if not cfg.get('video_raw_enabled', True):
        return False, '我没开着原片保存呢。', False
    q = (query or '').strip()
    log('video raw request ' + repr(q[:40]))
    if not raw_records(cfg, ev):
        return False, '这个会话里我没存着原片呢（只留最近几条，超期就清了）。', False
    if re.search(r'列表|有哪些|所有|全部|list', q, re.I) and not find_raw(cfg, ev, q):
        return True, raw_listing(cfg, ev), False
    rec = find_raw(cfg, ev, q)
    if not rec:
        return False, '没找到那条原片…现在存着：' + NL + raw_listing(cfg, ev), False
    ok, why = send_raw_file(cfg, ev, (token_get or (lambda: ''))(), log, rec['path'],
                            tag=str(rec.get('id')))
    if not ok:
        return False, '原片发不出去：' + why[:80], False
    return True, '原始视频发你了：%s 那条，%s 秒 · %.1fMB%s' % (
        rec.get('time'), _num_text(rec.get('secs')), float(rec.get('bytes') or 0) / 1048576.0,
        '，还是首尾帧那条' if rec.get('flf') else ''), True


# ---------------- 指令解析 ----------------

_SPLIT = re.compile('[|｜]')
_RATIO = re.compile(r'^\s*([0-9]{1,2})\s*[:：xX/]\s*([0-9]{1,2})\s*$')
_SECS = re.compile(r'^\s*([0-9]+(?:\.[0-9]+)?)\s*(?:s|S|秒)?\s*$')
# 一个字段里可能捬了好几个图片引用：@附件 @2 / @1->@2 / 图1和图2 / a.png->b.png
_REF_TOKEN = re.compile(
    r'https?://[^\s|｜，,、+]+'
    r'|[A-Za-z0-9_\-.]+\.(?:png|jpe?g|webp|gif)'
    r'|@(?:附件图|附件|这张图|这张|这图|上面那张|刚才那张|我发的|我这张|attach\w*|image|img|this|图)'
    r'\s*[0-9一二两三四]{0,2}'
    r'|@[0-9]{1,2}'
    r'|(?:附件图|附件|图|首帧|尾帧)\s*[0-9一二两三四]{1,2}'
    r'|第[一二两三四1-4][张帧]',
    re.I)
# “图1和图2”这种说法，没写“首尾”但意思就是首尾帧
_TWO_IMG = re.compile(r'(?:图|张|帧)\s*第?\s*[1２2一①][^0-9]{0,4}第?\s*[2２2二②]'
                      r'|第?\s*[1２2一①]\s*[张帧][^0-9]{0,4}第?\s*[2２2二②]\s*[张帧]')
_FLF_MARK = re.compile(r'首尾帧|首尾幀|尾帧|first[- ]?last|flf', re.I)
# “要原片”：自己占一个字段，或者整句里提到
_MP4_MARK = re.compile(r'^(?:mp4|原始视频|原视频|源视频|原片|视频文件|原始文件|源文件|raw|gif\+mp4|mp4\+gif|'
                       r'只要mp4|不要gif|不转gif|别压gif|别压成gif|不用gif|别发gif)$', re.I)
_MP4_ONLY = re.compile(r'只要mp4|不要gif|不转gif|别压gif|别压成gif|不用gif|别发gif|只看原片')
_MP4_WORD = re.compile(r'mp4|\braw\b|原始视频|原视频|源视频|原片|视频文件|原始文件|源文件|别压|不要gif|不转gif', re.I)


def _ref_parts(part):
    """拆一个字段 -> (图片引用列表, 剩下的文字)。@附件 @2 -> (['@附件','@2'], '')。"""
    toks = [m.group(0) for m in _REF_TOKEN.finditer(part)]
    toks = [t for t in (_norm_ref(x) for x in toks) if t]
    rest = _REF_TOKEN.sub(' ', part)
    rest = rest.replace('->', ' ').replace('→', ' ')
    cls = re.escape(_CONNECTORS)
    rest = re.sub('^[' + cls + ']+|[' + cls + ']+$', '', rest).strip()
    return toks, rest


def wants_flf(text):
    """对方话里是不是在要“首尾帧”（两张图一个开头一个结尾）。"""
    s = (text or '').lower()
    return any(w in s for w in _FLF_WORDS) or bool(_TWO_IMG.search(s))


def _move_prompt_to_motion(sp):
    """改成用现成的图当首帧了，模型写的那段画面描述就当动作留着，别丢。"""
    if sp['frame_prompt']:
        if sp['motion'] == _DEF_MOTION:
            sp['motion'] = sp['frame_prompt']
        else:
            sp['motion'] = sp['frame_prompt'] + ', ' + sp['motion']
        sp['frame_prompt'] = ''


def split_spec(spec, cfg=None):
    """-> dict(ref, last_ref, flf, frame_prompt, motion, ratio, secs, raw, raw_only)"""
    cfg = cfg or {}
    spec = re.sub(r'^\s*(?:/动图|/动|/gif)\s*', '', spec or '', flags=re.I)
    parts = [x.strip() for x in _SPLIT.split(spec) if x.strip()]
    ratio, secs, texts, refs = '', float(cfg.get('video_default_secs', 3)), [], []
    flf = False
    raw = raw_only = False
    for p in parts:
        m = _RATIO.match(p)
        if m:
            ratio = m.group(1) + ':' + m.group(2)
            continue
        m = _SECS.match(p)
        if m and len(p) <= 6:
            secs = float(m.group(1))
            continue
        if _MP4_MARK.match(p):          # “mp4 / 只要mp4” 这种字段只在说要原片
            raw = True
            raw_only = raw_only or bool(_MP4_ONLY.search(p))
            continue
        toks, rest = _ref_parts(p) if len(refs) < 2 else ([], p)
        if toks:
            refs.extend(toks)
            if rest and len(rest) >= 2:
                texts.append(rest)
            continue
        if _FLF_MARK.search(p):
            flf = True
            rest = _FLF_MARK.sub(' ', p)
            cls = re.escape(_CONNECTORS + ' :：')
            rest = re.sub('^[' + cls + ']+|[' + cls + ']+$', '', rest).strip()
            if rest and len(rest) >= 2:
                texts.append(rest)
            continue
        texts.append(p)
    ref = refs[0] if refs else ''
    last_ref = refs[1] if len(refs) > 1 else ''
    if ref and last_ref:
        flf = True
    if ref:
        frame_prompt = ''
        motion = ' '.join(texts) if texts else _DEF_MOTION
    elif len(texts) >= 2:
        frame_prompt, motion = texts[0], ' '.join(texts[1:])
    elif len(texts) == 1:
        frame_prompt, motion = texts[0], _DEF_MOTION
    else:
        frame_prompt, motion = '', _DEF_MOTION
    return {'ref': ref, 'last_ref': last_ref, 'flf': flf,
            'frame_prompt': frame_prompt, 'motion': motion,
            'ratio': ratio, 'secs': secs,
            'raw': raw or bool(cfg.get('video_send_raw_default', False)),
            'raw_only': raw_only}


def request(cfg, log, ev, spec, token_get):
    """一条龙：定首帧 -> 跑视频 -> 压 GIF -> 发出。返回 (ok, 说明)。"""
    if not cfg.get('video_enabled', True):
        return False, 'disabled'
    sp = split_spec(spec, cfg)
    att = [a for a in (ev.get('attachments') or []) if (a or {}).get('url')]
    ask = ((ev.get('content') or '') + ' ' + sp['frame_prompt']).lower()
    # 对方自己说了要 mp4/原片，模型写 VIDEO 行时忘了标 -> 也算，原片跟着 GIF 一起发
    if not sp['raw'] and cfg.get('video_keep_mp4', True) and _MP4_WORD.search(ask):
        sp['raw'] = True
        log('video raw requested by user text')
    # 兜底：对方发了图又指着它要动图，模型却忘了写 @附件 -> 直接用那张图
    if not sp['ref'] and cfg.get('video_prefer_attach', True) and att:
        for w in _DEICTIC:
            if w in ask:
                log('video auto-use attachment (deictic ' + w + ')')
                _move_prompt_to_motion(sp)
                sp['ref'] = '@附件'
                break
    # 兜底：对方明说要首尾帧（或图1、图2），模型只写了一个来源 -> 尾帧拿第二张附件
    # （模型指名要 @2/@3 时不算：那是它自己选定了某一张，别接手）
    model_picked_one = bool(re.match(r'^@[2-9]$', sp['ref'] or ''))
    if (cfg.get('video_flf_enabled', True) and not sp['last_ref'] and len(att) >= 2
            and not model_picked_one
            and wants_flf(ask + ' ' + (spec or '').lower())):
        sp['last_ref'] = '@2'
        sp['flf'] = True
        if not sp['ref']:
            _move_prompt_to_motion(sp)     # 现画首帧的打算作废，改用附件
            sp['ref'] = '@附件'
        log('video flf auto-detected, last frame = attachment #2')
    # 尾帧指向不存在的附件（只发了一张却要 @2）-> 退回单帧，别让首尾同一张图
    if sp['last_ref']:
        m = re.match(r'^@(\d+)$', sp['last_ref'])
        if m and int(m.group(1)) > len(att):
            log('video flf skipped: attachment #%s missing (only %d)'
                % (m.group(1), len(att)))
            sp['last_ref'] = ''
            sp['flf'] = False
    scope = scope_of(ev)
    cd = int(cfg.get('video_cooldown_secs', 240))
    max_wait = int(cfg.get('video_wait_secs', 300))
    arrived = time.time()
    deadline = arrived + max_wait
    # 冷却期内不再直接丢弃请求：等待冷却结束，总等待受 video_wait_secs 约束
    last_log = 0.0
    while cd > 0 and time.time() - _send_ts.get(scope, 0) < cd:
        left = cd - (time.time() - _send_ts.get(scope, 0))
        if time.time() > deadline:
            log('video wait gave up (cooldown) scope=%s left=%ds' % (scope[:24], int(left)))
            return False, 'wait timeout'
        if time.time() - last_log >= 15:
            last_log = time.time()
            log('video waiting cooldown scope=%s left=%ds' % (scope[:24], int(left)))
        time.sleep(2.0)
    if _send_ts.get(scope, 0) > arrived:
        log('video joined (newer gif already sent) scope=%s' % scope[:24])
        return True, 'joined'
    import akari_image
    # borrowed lock: draw and gif must never share the GPU at once
    lk = getattr(akari_image, '_gen_lock', _gen_lock)
    if not lk.acquire(timeout=max(1.0, deadline - time.time())):
        log('video wait gave up (busy) scope=%s' % scope[:24])
        return False, 'wait timeout'
    if _send_ts.get(scope, 0) > arrived:
        lk.release()
        log('video joined (sent while waiting lock) scope=%s' % scope[:24])
        return True, 'joined'
    names = []
    try:
        frames = pick_frames(cfg, log, ev, [sp['ref'], sp['last_ref']], token_get)
        srcs = []
        for i, (png, src) in enumerate(frames):
            if png is None:
                if i:                      # 没有尾帧，不是错，单帧就行
                    continue
                if not sp['frame_prompt']:
                    return False, 'empty frame'
                png, _fs = akari_image.generate(cfg, log, sp['frame_prompt'],
                                                akari_image.norm_ratio(sp['ratio']))
                src = 'drawn'
            names.append(stage_frame(cfg, log, png, tag='l' if i else 'f'))
            srcs.append(src)
        flf = len(names) > 1 and bool(cfg.get('video_flf_enabled', True))
        # 原片：默认存着（'both' = GIF + mp4），对方只要原片就只编 mp4
        raw_mode = None
        if cfg.get('video_keep_mp4', True) or sp['raw']:
            raw_mode = 'only' if sp['raw_only'] else 'both'
        t0 = time.time()
        try:
            gif, seed, mp4 = generate(cfg, log, names[0], sp['motion'], sp['secs'],
                                      last_png_name=names[1] if flf else None, raw_mode=raw_mode)
        except Exception as e:
            budget = int(cfg.get('video_timeout', 420))
            if (not flf or not cfg.get('video_flf_fallback_i2v', True)
                    or time.time() - t0 > budget * 0.5):
                raise
            # 尾帧接不上（模型不吃这个输入等）-> 退而求其次，只拿首帧做普通 i2v
            log('video flf failed (%r) -> fallback single-frame i2v' % (e,))
            gif, seed, mp4 = generate(cfg, log, names[0],
                                      sp['motion'] + _FLF_FALLBACK_MOTION, sp['secs'],
                                      raw_mode=raw_mode)
            srcs[0] += '(flf->i2v)'
        src = '+'.join(srcs)
        note = 'mp4'
        ok = True
        if gif:
            data, note = shrink_gif(cfg, log, gif)
            ok = send_gif(cfg, ev, token_get(), log, data, tag=str(seed)[:6])
        log('video total %.1fs frame=%s gif=%s mp4=%s' % (
            time.time() - t0, src, len(gif or b''), len(mp4 or b'')))
        if mp4:
            rec = archive_raw(cfg, log, ev, mp4, seed, sp, src)
            if rec and sp['raw']:            # 对方要原片 -> 紧跟着 GIF 再发一条
                rok, why = send_raw_file(cfg, ev, token_get(), log, rec['path'], tag=str(seed)[:6])
                note += '+raw' + ('ok' if rok else 'fail')
                ok = (ok and rok) if gif else rok
                if not rok:
                    log('video raw send gave up: ' + why[:120])
        if ok:
            _send_ts[scope] = time.time()
        return ok, 'seed=%d frame=%s %s' % (seed, src, note)
    except Exception as e:
        log('video error %r' % (e,))
        return False, repr(e)[:160]
    finally:
        unstage(cfg, names)
        lk.release()


_VID_RE = re.compile(r'(?i)^\s*(VIDEOS?|GIFS?|ANIMATED|FLF|动图|首尾帧|生成动图|做张动图|让它动)'
                     r'\s*[:：]\s*(.*)$')
# 取回原片的一行：MP4: / 原片: / 原始视频:
_RAW_RE = re.compile(r'(?i)^\s*(MP4|RAWVIDEO|VIDEOFILE|原片|原始视频|原视频|源视频|视频文件)'
                     r'\s*[:：]\s*(.*)$')
_RAW_WORD = re.compile(r'mp4|\braw\b|原片|原始视频|原视频|源视频|视频文件|原始文件|源文件|'
                       r'别压成gif|不要gif|不转gif|不用gif', re.I)
_POINT_WORD = ('刚才', '刚刚', '上次', '之前', '上个', '刚做', '刚生成', '发我', '给我', '发一下',
               '发个', '发过来', '重新发', '再发', '补发', '没收到', '哪去', '存哪', '列表',
               '有哪些', '全部', '都要', '想要', '要原')


def extract_raw(text):
    """把 MP4: 这类取回原片的指令行摘出来。返回 (干净正文, [查询串...])"""
    out, queries = [], []
    for ln in (text or '').split(NL):
        m = _RAW_RE.match(ln)
        if m:
            queries.append(m.group(2).strip()[:120])
        else:
            out.append(ln)
    return NL.join(out).strip(), queries


def wants_raw(text):
    """对方明说要原片，又指着之前那条动图 -> 返回查询串（可能是序号）；否则 None。

    要同时出现“原片类词”和“指代之词”，光聊天提到 mp4 不算。"""
    s = text or ''
    if not _RAW_WORD.search(s):
        return None
    if not any(w in s for w in _POINT_WORD):
        return None
    m = re.search(r'第?\s*([1-9]\d?)\s*(?:条|个|张)?\s*(?:的)?\s*(?:原片|原视频|mp4|视频)', s, re.I)
    return m.group(1) if m else ''


def extract(text):
    """把动图指令行从正文摘出来。返回 (干净正文, [spec...])"""
    out, specs = [], []
    for ln in (text or '').split(NL):
        m = _VID_RE.match(ln)
        if m:
            specs.append(m.group(2).strip()[:600])
        else:
            out.append(ln)
    return NL.join(out).strip(), specs


_HINT = [
    '',
    '',
    '【动图】你还能把静图变成会动的 GIF 发出去（首帧可以现画，也可以用现成的图）。',
    '用法：回复末尾单独一行写',
    'VIDEO: [首帧] [尾帧] | 怎么动 | 比例 | 秒数',
    '',
    '首帧四种给法（挑一种）：',
    'A. 对方这条消息发了图、要你让它动起来 -> 首帧写 @附件（第二张写 @2）',
    '   例：VIDEO: @附件 | 她眨眨眼然后对镜头挥手 | 3秒',
    'B. 用已有的一张图 -> 首帧写 @文件名 或 @图片路径',
    '   例：VIDEO: @akari_0830_161821_00001_.png | 慢慢下雪，树枝轻摆 | 4秒',
    'C. 没有现成的图，你现画一张首帧 -> 首帧直接写画面描述（要写清主体、场景、光线、风格）',
    '   例：VIDEO: 樱花树下的粉发少女回头微笑，动漫风 | 她回头并挥手，头发被风吹起 | 3:4 | 3秒',
    'D. 首尾帧（对方发两张图，一张开头、一张结尾，中间自动过渡）',
    '   -> 首帧和尾帧写在一起用空格隔开：@附件 @2（等价于 @1 @2、@1->@2、图1和图2）',
    '   例：VIDEO: @附件 @2 | 从图1慢慢变成图2 | 4秒',
    '   首尾帧时第二段写“怎么从开头变成结尾”（睡醒、头转动、衣服换上），别只写长相。',
    '   对方说“首尾帧”“图1和图2”而你只写了一个来源，会自动拿第二张附件当尾帧。',
    '',
    '第二段只写动作（挥手、眨眼、回头、下雪、风吹），别重复长相，那是首帧的事。',
    '比例只在 C 有用（1:1、4:3、3:2、16:9、21:9、3:4、2:3、9:16）；用现成图时会自动跟原图同比例。',
    '秒数 2 到 5，不写算 3 秒。',
    '',
    '什么时候用：',
    '1. 对方明确要动图、GIF、会动的图、“让她动起来”。',
    '2. 对方发来一张图、指着它让你做成动图 —— 这时候首帧一定要写 @附件，别自己重画。',
    '3. 对方发来两张图、说“首尾帧”或“图1和图2” —— 用 D 写法，两张都要写进去，别只用第一张。',
    '4. 要表现的就是动作本身，静态图装不下。',
    '平时绝对不要用！跑一次比画图慢十倍、极占显卡。用了 VIDEO 就别再补 IMAGE 行。',
    '',
    '【原片 mp4】发出去的 GIF 是压过一遍的，原片（mp4）我默认存着，随时能要回来。',
    '要以前做过的原片：末尾单独一行写',
    'MP4: [哪一条]',
    '   空着 = 这个会话最近一条；也可以写 2（第 2 新）、最新、刚才那条睡觉的。',
    '   例：MP4: 2',
    '这次生成就想拿到原片：VIDEO 行末尾加一个字段 mp4；只要原片不要 GIF 就写 只要mp4。',
    '   例：VIDEO: @附件 | 她回头并挥手 | 4秒 | mp4',
    '对方说“mp4”“原视频”“原片”“别压成 gif”“把刚才那个视频文件发我”——就用上面两行，别说发不了。',
    '对方只问“这是 mp4 吗”这种闲聊，不要发 MP4 行。',
    '',
    '动作写英文更稳，中文也认。一条回复最多一个动图。',
    '决定要做了，正文里先跟对方说一声，这个要等一小会儿。',
]


def hint():
    return NL.join(_HINT)