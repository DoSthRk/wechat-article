"""Content-addressed OSS images and public page readback."""
import hashlib
import io
import math
import os
import re
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib import request as urllib_request
from urllib.parse import urljoin

from config import asset_public_base_url


class BlogPipelineError(Exception):
    """A recoverable translation, asset, configuration, or publish failure."""


class OssImageStore:
    """Content-addressed OSS uploader, initialized only for real publishing."""

    def __init__(self, bucket: Any, prefix: str, cdn_base_url: str) -> None:
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.cdn_base_url = cdn_base_url.rstrip("/")

    @classmethod
    def from_env(cls) -> "OssImageStore":
        try:
            public_base = asset_public_base_url(os.getenv("ALIYUN_OSS_CDN_BASE_URL", ""))
        except ValueError as exc:
            raise BlogPipelineError(str(exc)) from exc
        required = {
            "ALIYUN_OSS_ACCESS_KEY_ID": os.getenv("ALIYUN_OSS_ACCESS_KEY_ID", "").strip(),
            "ALIYUN_OSS_ACCESS_KEY_SECRET": os.getenv("ALIYUN_OSS_ACCESS_KEY_SECRET", "").strip(),
            "ALIYUN_OSS_ENDPOINT": os.getenv("ALIYUN_OSS_ENDPOINT", "").strip(),
            "ALIYUN_OSS_BUCKET": os.getenv("ALIYUN_OSS_BUCKET", "").strip(),
            "ALIYUN_OSS_CDN_BASE_URL": public_base,
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise BlogPipelineError("Missing OSS configuration: " + ", ".join(missing))
        try:
            import oss2
        except ImportError as exc:
            raise BlogPipelineError("oss2 is required for Blog image publishing") from exc
        bucket = oss2.Bucket(
            oss2.Auth(required["ALIYUN_OSS_ACCESS_KEY_ID"], required["ALIYUN_OSS_ACCESS_KEY_SECRET"]),
            required["ALIYUN_OSS_ENDPOINT"], required["ALIYUN_OSS_BUCKET"],
        )
        return cls(bucket, os.getenv("ALIYUN_OSS_PREFIX", "article-assets/blog"), required["ALIYUN_OSS_CDN_BASE_URL"])

    def upload(self, local_path: str) -> str:
        path = Path(local_path)
        if not path.is_file():
            raise BlogPipelineError(f"Figure file not found: {path}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        suffix = path.suffix.lower() if path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"} else ".png"
        key = "/".join(part for part in (self.prefix, f"{digest}{suffix}") if part)
        try:
            self.bucket.put_object_from_file(key, str(path), headers={
                "Content-Type": {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                                 ".png": "image/png", ".webp": "image/webp"}[suffix],
                "Cache-Control": "public, max-age=31536000, immutable",
                "x-oss-meta-sha256": digest,
            })
        except Exception as exc:
            raise BlogPipelineError(f"OSS upload failed for {path.name}: {exc}") from exc
        return verify_public_image(f"{self.cdn_base_url}/{key}", expected_path=path)


def verify_public_image(url: str, timeout: float = 30.0, *, expected_path=None) -> str:
    """Decode the whole public image and verify dimensions, permitting CDN re-encoding."""
    from PIL import Image, ImageChops, ImageStat
    limit = 50 * 1024 * 1024
    request = urllib_request.Request(
        url,
        headers={"User-Agent": "GeneMedi-Blog-Image-Verify/2.0"},
    )
    try:
        with urllib_request.urlopen(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200) or 200)
            content_type = (response.headers.get_content_type() or "").lower()
            polished = response.headers.get('CF-Polished', '')
            content = response.read(limit + 1)
    except Exception as exc:
        raise BlogPipelineError(f"Blog image is not publicly reachable: {url}: {exc}") from exc
    if status != 200 or not content_type.startswith("image/") or not content or len(content) > limit:
        raise BlogPipelineError(
            f"Blog image public response is invalid: HTTP {status}, {content_type or 'missing type'}"
        )
    try:
        with Image.open(io.BytesIO(content)) as image:
            image.load()
            actual_size = image.size
        if expected_path is not None:
            with Image.open(expected_path) as expected:
                expected.load()
                if actual_size != expected.size:
                    raise ValueError(f"尺寸不匹配：{actual_size} != {expected.size}")
                if hashlib.sha256(content).hexdigest() != hashlib.sha256(Path(expected_path).read_bytes()).hexdigest():
                    if not re.fullmatch(r'\s*ok\s*,\s*orig_size=\d+\s*', str(polished), re.IGNORECASE):
                        raise ValueError('图片内容哈希不匹配，且不是已知 CDN 重编码')
                    with Image.open(io.BytesIO(content)) as actual:
                        diff = ImageChops.difference(actual.convert('RGB'), expected.convert('RGB'))
                        rms = math.sqrt(sum(value * value for value in ImageStat.Stat(diff).rms) / 3)
                    if rms >= 6:
                        raise ValueError(f'CDN 重编码差异过大：RGB RMS={rms:.3f}')
    except Exception as exc:
        raise BlogPipelineError(f"Blog image is incomplete or differs from approved dimensions: {url}: {exc}") from exc
    return url


class _PublicImages(HTMLParser):
    def __init__(self, html, page_url, *, collect_text=False):
        super().__init__(convert_charrefs=True)
        self.urls, self.cover_urls, self.page_url = set(), set(), page_url
        self.collect_text = collect_text
        self.text = []
        self.hidden = set()
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head"} and self.collect_text:
            self.hidden.add(tag)
        attributes = dict(attrs)
        if tag == 'meta':
            identity = (attributes.get('property') or attributes.get('name') or '').lower()
            if identity in {'og:image', 'twitter:image'} and attributes.get('content'):
                self.cover_urls.add(urljoin(self.page_url, unescape(attributes['content'])))
        if tag != 'img':
            return
        for key in ('src', 'data-src'):
            if attributes.get(key):
                self.urls.add(urljoin(self.page_url, unescape(attributes[key])))
        for key in ('srcset', 'data-srcset'):
            for candidate in attributes.get(key, '').split(','):
                if candidate.strip():
                    self.urls.add(urljoin(self.page_url, unescape(candidate.strip().split()[0])))

    def handle_endtag(self, tag):
        self.hidden.discard(tag)

    def handle_data(self, data):
        if self.collect_text and not self.hidden:
            self.text.append(data)

    def visible_text(self):
        return "".join("".join(self.text).split())


def verify_public_page_images(url, expected_urls, *, cover_url='', timeout=10.0, allow_empty=False,
                             expected_title=None, expected_body=None):
    """Body figures must be images; the cover may be the page's sharing image.

    GeneMedi article pages expose the cover through og:image rather than a
    duplicate body image. Metadata must never substitute for a body figure.
    CMS fields and the full cover bytes are verified separately by callers.
    """
    expected = {str(value) for value in expected_urls if value}
    if not expected and not allow_empty:
        raise BlogPipelineError('公开页面没有预期的已批准图片')
    body = _PublicImages(expected_body, url, collect_text=True).visible_text() if expected_body else ""
    title = "".join((expected_title or "").split())
    error = None
    for _attempt in range(3):
        try:
            request = urllib_request.Request(url, headers={'User-Agent': 'GeneMedi-Blog-Page-Verify/1.0'})
            with urllib_request.urlopen(request, timeout=timeout) as response:
                content = response.read(5 * 1024 * 1024 + 1)
                if int(getattr(response, 'status', 200) or 200) != 200 or len(content) > 5 * 1024 * 1024:
                    raise ValueError('公开页面响应状态或大小异常')
            actual = _PublicImages(content.decode('utf-8'), url, collect_text=bool(title or body))
            visible = actual.visible_text()
            if (title and title not in visible) or (body and body not in visible):
                raise ValueError('公开页面尚未展示提交版本的标题或正文')
            if not expected <= actual.urls:
                raise ValueError('公开页面尚未包含全部已批准正文图片地址')
            if cover_url and cover_url not in actual.urls | actual.cover_urls:
                raise ValueError('公开页面封面或分享图片与已批准封面不一致')
            return url
        except Exception as exc:
            error = exc
    raise BlogPipelineError(f'公开 Blog 图片尚未验证，保留 CMS ID 等待重试：{error}') from error
