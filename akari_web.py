# akari_web.py - 搜索 + QQ发图助手（放在 akari_bot.py 同目录）
import base64
from html.parser import HTMLParser
import gzip
import io
import json
from pathlib import Path
import urllib.error
import re
import urllib.parse
import urllib.request
import akari_delivery
import akari_errors
import akari_upload

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/124.0 Safari/537.36')


def _fetch(url, timeout=15):
    req = urllib.request.Request(url, headers={
        'User-Agent': UA,
        'Accept-Language': 'zh-CN,zh;q=0.9,ja;q=0.6',
        'Accept-Encoding': 'gzip'})
    resp = urllib.request.urlopen(req, timeout=timeout)
    raw = resp.read()
    if resp.headers.get('Content-Encoding') == 'gzip':
        try:
            raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
        except Exception:
            pass
    return raw.decode('utf-8', 'replace')


def strip_tags(html):
    html = re.sub(r'(?is)<(script|style).*?</\1>', ' ', html)
    html = re.sub(r'(?s)<[^>]+>', ' ', html)
    for a, b in (('&amp;', '&'), ('"', '"'), ('&#39;', "'"),
                 ('&nbsp;', ' '), ('&lt;', '<'), ('&gt;', '>'),
                 ('&#x27;', "'")):
        html = html.replace(a, b)
    return re.sub(r'\s+', ' ', html).strip()


def fetch_page(url, limit=2400, timeout=8):
    try:
        html = _fetch(url, timeout=timeout)
    except Exception:
        return ''
    m = re.search(r'(?is)<body.*?>(.*)</body>', html)
    return strip_tags(m.group(1) if m else html)[:limit]


class SearchLinks(HTMLParser):
    def __init__(self, engine):
        super().__init__(convert_charrefs=True)
        self.engine=engine;self.heading=0;self.link=None;self.items=[]
    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        if tag=='h2':self.heading+=1
        if tag=='a' and ((self.engine=='ddg' and 'result__a' in attrs.get('class','').split()) or (self.engine=='bing' and self.heading)):
            self.link=[attrs.get('href',''),[]]
    def handle_data(self,data):
        if self.link is not None:self.link[1].append(data)
    def handle_endtag(self,tag):
        if tag=='a' and self.link is not None:
            url,text=self.link;self.link=None
            title=' '.join(''.join(text).split())
            if self.engine=='ddg':
                url=urllib.parse.urljoin('https://duckduckgo.com/',url)
                url=urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get('uddg',[url])[0]
            elif urllib.parse.urlsplit(url).hostname in ('www.bing.com','bing.com'):
                encoded=urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get('u',[''])[0]
                if encoded.startswith('a1'):
                    try:url=base64.urlsafe_b64decode(encoded[2:]+'='*((-len(encoded[2:]))%4)).decode()
                    except (ValueError,UnicodeError):pass
            if title and url.startswith(('https://','http://')):
                self.items.append(dict(title=title[:160],url=url[:2048],snippet=''))
        if tag=='h2':self.heading=max(0,self.heading-1)


def parse_search(html,engine):
    parser=SearchLinks(engine);parser.feed(html)
    return parser.items


def search(query, limit=5, logger=None, cfg=None):
    cfg = cfg or {}
    limit = min(10, max(1, int(limit)))
    timeout = min(30, max(1, int(cfg.get('search_timeout', 10))))
    out = []
    endpoint = str(cfg.get('searxng_url', '')).strip().rstrip('/')
    if endpoint:
        try:
            if urllib.parse.urlsplit(endpoint).scheme not in ('http', 'https'):
                raise ValueError('SearXNG URL must use HTTP or HTTPS')
            payload = json.loads(_fetch(endpoint + '/search?' + urllib.parse.urlencode(
                {'q': query, 'format': 'json'}), timeout=timeout))
            seen = set()
            for item in payload.get('results', []):
                if not isinstance(item, dict):
                    continue
                url, title = str(item.get('url') or ''), str(item.get('title') or '')
                if not title or not url.startswith(('https://', 'http://')) or url in seen:
                    continue
                seen.add(url)
                out.append(dict(title=strip_tags(title)[:160], url=url[:2048],
                                snippet=strip_tags(str(item.get('content') or ''))[:1200]))
                if len(out) >= limit:
                    break
            if logger:
                logger('search engine=searxng results=%d unavailable=%s' %
                       (len(out), str(payload.get('unresponsive_engines', []))[:500]))
        except Exception as exc:
            if logger:
                logger('search engine=searxng failed=%s' % type(exc).__name__)
    q = urllib.parse.quote(query)
    for engine, base in [('ddg', 'https://html.duckduckgo.com/html/?q='),
                         ('bing', 'https://www.bing.com/search?q=')]:
        if out:
            break
        try:
            html = _fetch(base + q, timeout=timeout)
            out = parse_search(html, engine)[:limit]
            if logger:
                challenge = any(word in html.lower() for word in
                                ('anomaly.js', 'verify you are human', 'captcha'))
                logger('search engine=%s results=%d challenge=%s' % (engine, len(out), challenge))
        except Exception as exc:
            if logger:
                logger('search engine=%s failed=%s' % (engine, type(exc).__name__))
            out = []
    for item in out[:2]:
        if not item.get('snippet'):
            body = fetch_page(item['url'], timeout=min(timeout, 8))
            if body:
                item['page'] = body
    return out


def format_results(query, items):
    if not items:
        return '【搜索失败】这次什么都没查到，老实说不知道吧。'
    lines = ['【查到的内容】关于「' + query + '」：']
    for i, it in enumerate(items, 1):
        seg = str(i) + '. ' + it['title']
        if it.get('snippet'):
            seg += ' —— ' + it['snippet']
        lines.append(seg)
        if it.get('page'):
            lines.append('   （该网页正文节选）' + it['page'][:900])
    lines.append('（请根据上面的正文节选，用地道的QQ聊天口吻回答，别念链接、别照抄大段原文，'
                 '70字以内。如果正文里确实没有答案，就老实说没查到，不要编。）')
    return '\n'.join(lines)[:6000]


def qq_upload_image(api_base, app_id, token, target, data, scene='group'):
    """上传本地图片，返回 (file_uuid, file_info)。data 可以是字节或文件路径。"""
    if isinstance(data, str):
        with open(data, 'rb') as f:
            data = f.read()
    body = {'file_type': 1,
            'file_data': base64.b64encode(data).decode(),
            'srv_send_msg': False}
    seg = 'groups' if scene == 'group' else 'users'
    url = api_base + '/v2/' + seg + '/' + target + '/files'
    d = _qq_post(url, body, token, app_id, timeout=60)
    if not d.get('file_info'):
        raise RuntimeError('upload no file_info: ' + json.dumps(d, ensure_ascii=False)[:200])
    return d.get('file_uuid'), d['file_info']


def _qq_post(url, body, token, app_id, timeout=60):
    """POST 一个 QQ 接口；失败抓出 code/message，让上层能区分能不能重试。"""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method='POST',
                                 headers={'Authorization': 'QQBot ' + token,
                                          'X-Union-Appid': str(app_id),
                                          'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status, data = response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            data = json.loads(exc.read(4096))
        except (ValueError, OSError):
            data = {}
    except Exception as exc:
        raise akari_errors.DeliveryError('QQ 请求异常：%s' % type(exc).__name__, retryable=True) from exc
    code = str(data.get('code') or '')
    if not (200 <= status < 300 and code in ('', '0')):
        message = str(data.get('message') or '接口拒绝请求')[:240]
        raise akari_errors.DeliveryError('QQ HTTP %s code=%s：%s' % (status, code, message),
                                         retryable=(status == 429 or status >= 500),
                                         code=code or str(status))
    return data


def qq_upload_file(api_base, app_id, token, target, path, scene='group', cfg=None, log=None,
                   file_type=None):
    """上传本地视频/音频/文件，返回 file_info。file_type 不传就按后缀认。

    1MB 以内直接 base64；大的走官方 prepare → COS 分片 → finish → files，
    任务附件那条路用的同一套协议，不会把凭据送到 COS。"""
    cfg = cfg or {}
    path = Path(path)
    size = path.stat().st_size
    seg = 'groups' if scene == 'group' else 'users'
    route = api_base.rstrip('/') + '/v2/' + seg + '/' + target
    file_type = file_type or akari_delivery.media_type(path)
    post = lambda url, body, timeout=60: _qq_post(url, body, token, app_id, timeout)
    if size <= 1024 * 1024:
        with path.open('rb') as stream:
            raw = stream.read()
        uploaded = post(route + '/files', dict(file_type=file_type,
            file_data=base64.b64encode(raw).decode('ascii'), file_name=path.name, srv_send_msg=False))
    else:
        uploaded = akari_upload.ChunkedUploader(post, cfg).upload(route, path, file_type, {}, lambda r: None)
    if log:
        log('qq upload %s type=%d %.2f MB' % (path.name, file_type, size / 1048576))
    return uploaded.get('file_info') or uploaded.get('file_uuid')


def qq_send_media(api_base, app_id, token, target, file_info, msg_id='', scene='group', _log=None):
    """发一条富媒体消息（图、视频、文件都是 msg_type=7）。"""
    seg = 'groups' if scene == 'group' else 'users'
    url = api_base + '/v2/' + seg + '/' + target + '/messages'
    body = {'msg_type': 7, 'media': {'file_info': file_info}}
    if msg_id:
        body.update(akari_delivery.reply_fields(dict(scene=scene, msg_id=msg_id,
                    group_openid=target if scene == 'group' else '', user_openid=target)))
    try:
        d = _qq_post(url, body, token, app_id, timeout=40)
    except akari_errors.DeliveryError as exc:
        raise RuntimeError(str(exc)) from exc
    out = json.dumps(d, ensure_ascii=False)[:200]
    if _log:
        _log('media send resp ' + out)
    return bool(d.get('id')), out


def qq_send_image(api_base, app_id, token, target, file_info, msg_id='', scene='group', _log=None):
    return qq_send_media(api_base, app_id, token, target, file_info, msg_id, scene, _log)
