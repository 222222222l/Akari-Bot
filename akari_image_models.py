"""Image model routing, Qwen 2.1 and MOSS graphs, and prompt refinement."""
import json
import io
import math
import os
from pathlib import Path
import re
import ssl
import urllib.request
import uuid
from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parent
MODEL_RE = re.compile(r'(?i)qwen[\s_-]*image[\s_-]*2[.．]1|qwenimage2[.．]1|krea[\s_-]*2|(?<![a-z])moss(?:[\s_-]*image(?:[\s_-]*(?:base|sft))?)?(?![a-z])')

# --- 显式出图尺寸（分辨率）参数 ---------------------------------------------
# 字段写法：1024x1536 / 1024×1024 / 1080p / 2m / 4k，可写成「尺寸：1024x1536」
_SIZE_LABEL_RE = re.compile(r'(?i)^\s*(?:尺寸|分辨率|大小|像素|size|resolution)\s*[:：=]\s*(.+?)\s*$')
_SIZE_PX_RE = re.compile(r'(?<![0-9])(\d{3,5})\s*[x×*X]\s*(\d{3,5})(?![0-9])')
_SIZE_P_RE = re.compile(r'(?<![0-9])(480|720|1080|1440|2160)[pP](?![0-9a-z])')
_SIZE_TOKEN_PX = re.compile(r'(?i)^(\d{3,5})\s*[x×*X]\s*(\d{3,5})$')
_SIZE_TOKEN_MP = re.compile(r'(?i)^(\d+(?:\.\d+)?)\s*(?:mp|mpix|mpixels?|megapixels?|百万像素|兆像素|m)$')
_SIZE_TOKEN_WAN = re.compile(r'^(\d+(?:\.\d+)?)\s*(?:万像素|万画素)$')
_SIZE_TOKEN_P = re.compile(r'(?i)^(\d{3,4})\s*[p]\s*$')
_SIZE_TOKEN_LONG = re.compile(r'(?i)^(\d(?:\.\d)?)k$')
# 口语里的分辨率档位：短边像素（480p/1080p 这类）与长边像素（2k/4k 这类）
_SIZE_WORDS = {
    '标清': ('short_side', 720), '高清': ('short_side', 1080), '超清': ('short_side', 1440),
    '2k': ('long_side', 2048), '4k': ('long_side', 4096),
}
_SIZE_MIN_SIDE = 128
_SIZE_MAX_SIDE = 8192
_SIZE_MODEL_CAPS = {'krea2': 4.2, 'qwen-image-2.1': 4.2, 'moss-image': 2.0}
_SIZE_MODEL_CAP_KEYS = {'krea2': 'krea2_image_max_pixels',
                        'qwen-image-2.1': 'qwen_image_max_pixels',
                        'moss-image': 'moss_image_max_pixels'}


def model_in(text):
    matches = list(MODEL_RE.finditer(text or ''))
    if not matches:
        return None
    name = matches[-1].group().lower()
    if name.startswith('moss'):
        return 'moss-image'
    return 'krea2' if name.startswith('krea') else 'qwen-image-2.1'


def parse_size_token(raw):
    """把一个参数字段解析成尺寸参数，例如 '1024x1536' -> dict；不是尺寸返回 None。"""
    s = (raw or '').strip().replace('：', ':').replace('，', ' ')
    if not s:
        return None
    m = _SIZE_LABEL_RE.match(s)
    if m:
        return parse_size_token(m.group(1))
    m = _SIZE_TOKEN_PX.match(s)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        if _SIZE_MIN_SIDE <= w <= _SIZE_MAX_SIDE and _SIZE_MIN_SIDE <= h <= _SIZE_MAX_SIDE:
            return dict(kind='pixels', width=w, height=h, source=s)
        return None
    m = _SIZE_TOKEN_WAN.match(s)
    if m:                                       # 中文按“万”计，200万像素只有 2MP
        return dict(kind='megapixels', value=float(m.group(1)) / 100, source=s)
    m = _SIZE_TOKEN_MP.match(s)
    if m:
        return dict(kind='megapixels', value=float(m.group(1)), source=s)
    m = _SIZE_TOKEN_P.match(s)
    if m:
        return dict(kind='short_side', value=int(m.group(1)), source=s)
    m = _SIZE_TOKEN_LONG.match(s)
    if m:
        return dict(kind='long_side', value=round(float(m.group(1)) * 1024), source=s)
    low = s.lower().replace(' ', '')
    if low in _SIZE_WORDS:
        kind, value = _SIZE_WORDS[low]
        return dict(kind=kind, value=value, source=s)
    return None


def size_in(text):
    """从自由文本里找尺寸参数（用户后说的算）。找不到返回 None。"""
    raw = text or ''
    hits = _SIZE_PX_RE.findall(raw)
    if hits:
        w, h = (int(v) for v in hits[-1])
        if _SIZE_MIN_SIDE <= w <= _SIZE_MAX_SIDE and _SIZE_MIN_SIDE <= h <= _SIZE_MAX_SIDE:
            return dict(kind='pixels', width=w, height=h, source='%dx%d' % (w, h))
    hits = _SIZE_P_RE.findall(raw)
    if hits:
        return dict(kind='short_side', value=int(hits[-1]), source=hits[-1] + 'p')
    found = None
    for word, (kind, value) in _SIZE_WORDS.items():
        for m in re.finditer(r'(?<![0-9a-z])' + re.escape(word) + r'(?![0-9a-z])', raw.lower()):
            found = (m.start(), kind, value, word)
    if found:
        return dict(kind=found[1], value=found[2], source=found[3])
    return None


def size_max_pixels(cfg, model):
    """单个模型的像素总量上限；image_size_max_pixels 是总闸，按模型的键可以单独抬高。"""
    cap = float(cfg.get('image_size_max_pixels', 4.2))
    key = _SIZE_MODEL_CAP_KEYS.get(model)
    if key and cfg.get(key) is not None:
        cap = float(cfg[key])
    elif _SIZE_MODEL_CAPS.get(model) is not None:
        cap = min(cap, float(_SIZE_MODEL_CAPS[model]))
    return max(0.05, cap)


def _ratio_sides(ratio):
    try:
        a, b = (int(v) for v in str(ratio or '').split(' ')[0].split(':')[:2])
        if a > 0 and b > 0:
            return a, b
    except (TypeError, ValueError):
        pass
    return 1, 1


def resolve_size(cfg, model, ratio, size):
    """尺寸参数 -> 最终像素 {width,height,label,...}；None 表示按比例+image_megapixels 自动。"""
    if not size or not cfg.get('image_size_enabled', True):
        return None
    mult = max(2, int(cfg.get('image_size_multiple', 16)))
    lo = max(mult, int(cfg.get('image_size_min_side', 256)))
    hi = max(lo, int(cfg.get('image_size_max_side', 4096)))
    max_px = size_max_pixels(cfg, model) * 1024 * 1024
    a, b = _ratio_sides(ratio)
    kind = size.get('kind')
    if kind == 'pixels':
        w, h = float(size['width']), float(size['height'])
    elif kind == 'megapixels':
        area = float(size['value']) * 1024 * 1024
        w = math.sqrt(area * a / b)
        h = area / w
    elif kind == 'long_side':
        scale = float(size['value']) / max(a, b)
        w, h = a * scale, b * scale
    elif kind == 'short_side':
        scale = float(size['value']) / min(a, b)
        w, h = a * scale, b * scale
    else:
        return None
    if min(w, h) < lo:                       # 太小 -> 等比放大到下限
        scale = lo / min(w, h)
        w, h = w * scale, h * scale
    if max(w, h) > hi:                        # 单边超限 -> 等比缩小
        scale = hi / max(w, h)
        w, h = w * scale, h * scale
    if w * h > max_px:                        # 总像素超限 -> 等比缩小
        scale = math.sqrt(max_px / (w * h))
        w, h = w * scale, h * scale

    def snap(v, up=True):
        step = round(v / mult) if up else math.floor(v / mult)
        return int(min(hi, max(lo, max(mult, step * mult))))

    width, height = snap(w), snap(h)
    for _ in range(4):                      # 对齐进位后超限 -> 等比退一档
        if (width * height <= max_px and max(width, height) <= hi) or min(width, height) <= mult:
            break
        scale = min(math.sqrt(max_px / (width * height)), hi / max(width, height))
        width, height = snap(width * scale, False), snap(height * scale, False)
    out = dict(width=width, height=height, kind=kind,
               source=str(size.get('source') or ''),
               exact=bool(kind == 'pixels' and width == size.get('width') and height == size.get('height')),
               label='%dx%d' % (width, height))
    if kind == 'pixels':
        want_w, want_h = int(size['width']), int(size['height'])
        out['requested'] = dict(width=want_w, height=want_h)
        # 只是为了对齐倍数被挪动过 -> 出图后可以等比还原成用户要的像素；被上限砍过就不能拉伸回去
        out['resizable'] = abs(width - want_w) <= mult and abs(height - want_h) <= mult
    return out


def size_label(size):
    return size.get('label') if size else ''


def parse_request(cfg, ev, spec):
    parts = re.split('[|｜]', spec)
    # The user's explicit choice takes priority over a generated IMAGE directive.
    model = model_in(ev.get('content', '')) or model_in(spec)
    attachments = [a for a in ev.get('attachments', []) if a.get('url') and
                   (not a.get('content_type') or a['content_type'].startswith('image/'))]
    if len(attachments) > 3:
        raise ValueError('图片编辑最多支持三张参考图，请重新上传一至三张')
    model = model or ('qwen-image-2.1' if attachments else cfg.get('image_default_model', 'krea2'))
    if model not in ('krea2', 'qwen-image-2.1', 'moss-image'):
        raise ValueError('不支持的生图模型：' + str(model))
    if attachments and model in ('krea2', 'moss-image'):
        label = 'Krea2' if model == 'krea2' else 'MOSS Image'
        raise ValueError(label + ' 当前只支持文字生图，参考图编辑请指定 Qwen Image 2.1')
    prompt = re.sub(r'^\s*(?:' + MODEL_RE.pattern.removeprefix('(?i)') + r')\s*[:：]?\s*', '', parts[0], flags=re.I)
    # 参数顺序随意：比例、尺寸、模型都能混写；尺寸优先识别，免得 1024x1024 被当成比例
    ratio = None
    size = None
    for part in parts[1:]:
        token = part.strip()
        if not token or model_in(token):
            continue
        if size is None:
            size = parse_size_token(token)
            if size:
                continue
        if ratio is None:
            ratio = token
    ratio = ratio or '1:1'
    # 用户直接说「出图 1920x1080」也算，指令里没写尺寸时以用户原文为准
    size = size or size_in(ev.get('content', '')) or size_in(spec)
    return prompt.strip(), ratio, model, attachments, size


def refine(cfg, log, text, model, reference_count, ratio='1:1', size=None):
    if not cfg.get('image_prompt_refine', True):
        return text
    try:
        base = (cfg.get('image_prompt_base') or cfg['llm_base']).rstrip('/')
        url = base + ('/chat/completions' if base.endswith('/v1') else '/v1/chat/completions')
        key = Path(cfg['llm_key_file']).read_text().strip()
        instruction = ('你是图像提示词润色器。只输出润色后的提示词，不要解释、思考或控制指令。'
                       '忠实保留用户指定的主体、数量、文字内容、风格和限制，不擅自增加角色。'
                       '适当补充构图、光线、材质。保持原语言。输出不超过1200字。'
                       f'目标模型为{model}，有{reference_count}张参考图。'
                       '有参考图时图1为编辑目标，其余为参考，按上传顺序用<image1>、<image2>、<image3>指代；'
                       '保留用户未要求改变的内容，不臆测未见的参考图内容。')
        if size:
            # 尺寸由工作流节点控制，写进提示词反而会干扰构图
            instruction += ('出图尺寸已经由参数固定为 %dx%d，不要写宽高、坐标或网格，也不要把像素数字当成画面内容。' % (size['width'], size['height']))
        if model == 'moss-image':
            from akari_moss_prompt import instruction as moss_instruction
            instruction = moss_instruction(cfg, ratio, size)
        body = {'model': cfg.get('image_prompt_model', 'Qwen3.8-27B'),
                'messages': [{'role': 'system', 'content': instruction}, {'role': 'user', 'content': text}],
                'temperature': 0.35, 'max_tokens': 8192 if model == 'moss-image' else 1600,
                'chat_template_kwargs': {'enable_thinking': False}}
        ca = cfg.get('image_prompt_ca') or os.environ.get('SSL_CERT_FILE')
        local_ca = '/mnt/data/sglang-qwen38-service/pki/server/root-ca.crt'
        if not ca and Path(local_ca).is_file():
            ca = local_ca
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
            'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=int(cfg.get('image_prompt_timeout', 45)),
                                    context=ssl.create_default_context(cafile=ca)) as response:
            result = json.load(response)
        msg = result['choices'][0]['message'].get('content') or ''
        msg = re.sub(r'<think.*?>.*?</think.*?>', '', msg, flags=re.S).strip()
        if model == 'moss-image':
            if result['choices'][0].get('finish_reason') == 'length':
                raise ValueError('truncated MOSS draft')
            from akari_moss_prompt import compile_draft
            prompt, directory = compile_draft(cfg, msg, ratio, size)
            log('image prompt enhanced skill=moss-image-prompt-enhancer model=%s artifacts=%s' % (body['model'], directory))
            return prompt
        if not msg or len(msg) > 5000 or re.search(r'(?m)^(IMAGE|VIDEO|SEARCH):', msg):
            raise ValueError('invalid refinement')
        log('image prompt refined model=%s' % body['model'])
        return msg
    except Exception as exc:
        log('image prompt refinement unavailable (%s); using original prompt' % type(exc).__name__)
        return text


def normalize_reference(data):
    """Decode only frame zero and cap area at one million pixels; preserve alpha."""
    with Image.open(io.BytesIO(data)) as source:
        source.seek(0)
        frame = ImageOps.exif_transpose(source)
        frame = frame.convert('RGBA' if 'A' in frame.getbands() or 'transparency' in frame.info else 'RGB')
        width, height = frame.size
        if width * height > 1_000_000:
            scale = math.sqrt(1_000_000 / (width * height))
            size = (max(1, math.floor(width * scale)), max(1, math.floor(height * scale)))
            frame = frame.resize(size, Image.Resampling.LANCZOS)
        output = io.BytesIO()
        frame.save(output, format='PNG')
        return output.getvalue()


def upload_references(cfg, attachments, req):
    names = []
    for attachment in attachments:
        url = attachment['url']
        if url.startswith('//'):
            url = 'https:' + url
        if not url.startswith(('https://', 'http://')):
            raise ValueError('参考图地址必须是 HTTP(S)')
        limit = int(cfg.get('image_reference_max_bytes', 20 * 1024 * 1024))
        with req(url, timeout=45) as response:
            data = response.read(limit + 1)
        if not data or len(data) > limit:
            raise ValueError('参考图为空或超过上传大小限制')
        try:
            data = normalize_reference(data)
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise ValueError('参考图无法解码，请上传有效图片') from exc
        boundary = uuid.uuid4().hex
        filename = 'akari_ref_' + uuid.uuid4().hex + '.png'
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{filename}"\r\n'
                'Content-Type: image/png\r\n\r\n').encode() + data
        body += f'\r\n--{boundary}--\r\n'.encode()
        base = cfg.get('comfy_url', 'http://127.0.0.1:8190').rstrip('/')
        with req(base + '/upload/image', body, 'multipart/form-data; boundary=' + boundary, timeout=60) as response:
            uploaded = json.load(response)
        names.append('/'.join(filter(None, [uploaded.get('subfolder'), uploaded['name']])))
    return names


def qwen_workflow(cfg, text, ratio, seed, references, size=None):
    if len(references) > 3:
        raise ValueError('最多支持三张参考图')
    mode = 'edit' if references else 't2i'
    path = cfg.get('qwen_image_workflow_' + mode) or ROOT / 'workflows' / 'qwen-image-2.1' / (mode + '.json')
    wf = json.loads(Path(path).read_text())
    encoder = wf['474' if references else '452']['inputs']
    encoder['prompt'] = text
    if references:
        # References have already been capped; avoid upscaling smaller uploads.
        encoder['resolution'] = 0
        for i, name in enumerate(references, 1):
            node = 'reference_' + str(i)
            wf[node] = {'class_type': 'LoadImage', 'inputs': {'image': name}}
            encoder['images.image_' + str(i)] = [node, 0]
    if size:
        width, height = int(size['width']), int(size['height'])
    else:
        a, b = _ratio_sides(ratio)
        pixels = float(cfg.get('image_megapixels', 1.0)) * 1024 * 1024
        width = max(32, round(math.sqrt(pixels * a / b) / 32) * 32)
        height = max(32, round(math.sqrt(pixels * b / a) / 32) * 32)
    wf['456']['inputs'].update(width=width, height=height)
    wf['458']['inputs']['seed'] = seed
    wf['461']['inputs']['filename_prefix'] = 'akari_qwen21_' + uuid.uuid4().hex[:12]
    return wf, seed


def moss_workflow(cfg, text, ratio, seed, size=None):
    path = cfg.get('moss_image_workflow') or ROOT / 'workflows' / 'moss-image' / 't2i.json'
    wf = json.loads(Path(path).read_text())
    wf['1']['inputs']['model_path'] = cfg.get('moss_image_model_path', '/mnt/Comfyui/models/MOSS-Image-SFT')
    wf['4']['inputs']['text'] = text
    from akari_moss_prompt import canvas
    width, height = canvas(cfg, ratio, size)
    wf['6']['inputs'].update(width=width, height=height)
    wf['16']['inputs']['seed'] = seed
    wf['18']['inputs']['filename_prefix'] = 'akari_moss_' + uuid.uuid4().hex[:12]
    return wf, seed
