"""Readback checks shared by WeChat publishing paths."""
import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urlsplit


class _Body(HTMLParser):
    def __init__(self, content):
        super().__init__(convert_charrefs=True)
        self.text, self.images = [], []
        self.feed(content)

    def handle_data(self, data):
        self.text.append(data)

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            attrs = dict(attrs)
            self.images.append(attrs.get("data-src") or attrs.get("src") or "")


def _text(content):
    return "".join("".join(_Body(content).text).split())


def _image_key(url):
    parsed = urlsplit(unescape(url))
    # WeChat rewrites /0 to /640 and adds query parameters after draft updates.
    return parsed.hostname, re.sub(r"/\d+$", "", parsed.path)


def verify_wechat(expected, actual):
    wanted, content = expected['content'], str(actual.get('content') or '')
    if (_text(wanted) != _text(content) or actual.get('title') != expected['title'] or
            actual.get('thumb_media_id') != expected['thumb_media_id'] or
            [_image_key(x) for x in _Body(wanted).images] != [_image_key(x) for x in _Body(content).images]):
        raise ValueError('公众号回读的正文、图片、标题或封面与审核版本不一致')


def wechat_public_url(value):
    # 微信成功回执也会使用 http；只规范化官方文章地址，保留签名查询参数。
    url = str(value or '')
    try:
        parts = urlsplit(url)
        if (not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)
                and parts.scheme in {'http', 'https'}
                and parts.netloc.lower() == 'mp.weixin.qq.com'
                and (parts.path == '/s' or parts.path.startswith('/s/'))):
            return parts._replace(scheme='https').geturl()
    except ValueError:
        pass
    raise ValueError('微信已确认发布，但公开链接待核对；不会重复发文')
