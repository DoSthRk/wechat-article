"""TarMart multilingual Blog delivery via Drupal JSON:API (dpadmin.tarmart.net)."""
import base64
import json
import os
import re
import ssl
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from utils.blog_assets import OssImageStore

DEFAULT_BASE_URL = "https://dpadmin.tarmart.net"
DEFAULT_PUBLIC_URL = "https://www.tarmart.net"
DEFAULT_LANG_MAP = {"zh": "zh-hans", "cn": "zh-hans", "jp": "ja", "kr": "ko"}
HIGHPOINTS = re.compile(r"[\U00010000-\U0010ffff]")


class TarMartBlogError(ValueError):
    """Configuration or rejected Drupal request for TarMart Blog."""


def _filter_utf8mb4(text):
    return HIGHPOINTS.sub("", text or "")


def _slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def _safe_id(value):
    return re.sub(r"-{2,}", "-", re.sub(r"[^A-Za-z0-9-]+", "-", (value or "").strip())).strip("-")


def _lang_mapping():
    raw = os.getenv("TARMART_BLOG_LANG_MAPPING", "").strip()
    if not raw:
        return dict(DEFAULT_LANG_MAP)
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {**DEFAULT_LANG_MAP, **{str(k).lower(): str(v) for k, v in parsed.items()}}
    except ValueError:
        pass
    return dict(DEFAULT_LANG_MAP)


def map_lang(lang):
    return _lang_mapping().get(lang.lower(), lang.lower())


def compose_public_url(alias, drupal_lang, public_base=None):
    base = (public_base or os.getenv("TARMART_BLOG_PUBLIC_BASE_URL", DEFAULT_PUBLIC_URL)).rstrip("/")
    if drupal_lang == "en":
        return f"{base}{alias}"
    if alias.startswith("/blog/"):
        return f"{base}/blog/{drupal_lang}/{alias[len('/blog/'):]}"
    return f"{base}/{drupal_lang}{alias}"


def request(url, method="GET", *, payload=None):
    user = os.getenv("TARMART_BLOG_USER", "").strip()
    password = os.getenv("TARMART_BLOG_PASSWORD", "")
    if not user or not password:
        raise TarMartBlogError("configure TARMART_BLOG_USER and TARMART_BLOG_PASSWORD")
    auth = base64.b64encode(f"{user}:{password}".encode("utf8")).decode("ascii")
    headers = {
        "Authorization": "Basic " + auth,
        "Accept": "application/vnd.api+json",
        "Content-Type": "application/vnd.api+json",
        "User-Agent": "TarMart-Drupal-Client/1.0",
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf8") if payload is not None else None
    verify_ssl = os.getenv("TARMART_BLOG_VERIFY_SSL", "true").strip().lower() not in {"0", "false", "no", "off"}
    ctx = None
    if not verify_ssl:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    req = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(req, timeout=45, context=ctx) as resp:
            raw = resp.read().decode("utf8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except HTTPError as exc:
        if 400 <= exc.code < 500 and exc.code != 408:
            raise TarMartBlogError(f"TarMart Drupal rejected request (HTTP {exc.code})") from None
        raise RuntimeError(f"TarMart Drupal unavailable (HTTP {exc.code})") from None
    except URLError:
        raise RuntimeError("TarMart Drupal connection failed") from None


def _endpoint(drupal_lang):
    base = os.getenv("TARMART_BLOG_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/")
    if drupal_lang == "en":
        return f"{base}/jsonapi/node/article"
    return f"{base}/{drupal_lang}/jsonapi/node/article"


def execute(job):
    spec, cp, copy = job.spec, job.cp, job.copy
    drupal_lang = map_lang(copy["lang"])
    endpoint = _endpoint(drupal_lang)
    public = spec["action"] == "publish"
    body_format = os.getenv("TARMART_BLOG_BODY_FORMAT", "markdown").strip() or "markdown"
    if "payload" not in cp:
        def upload(path):
            return OssImageStore.from_env().upload(str(path))
        def resolve(asset):
            return job.asset("image", asset, upload)
        title = _filter_utf8mb4(copy["title"])
        body_html = _filter_utf8mb4(job.html(resolve))
        target_id = (copy.get("target_id") or "").strip()
        slug = (copy.get("slug") or _slugify(title)).strip("-")
        cp["payload"] = {
            "title": title,
            "body": body_html,
            "body_format": body_format,
            "langcode": drupal_lang,
            "target_id": target_id,
            "slug": slug,
        }
    payload = cp["payload"]
    if cp.get("phase") != "cms_saved":
        bound = job.previous.get("uuid")
        if bound:
            cp["uuid"] = bound
        job.mark("cms_intent")
        try:
            if bound:
                attrs = {
                    "title": payload["title"],
                    "body": {"value": payload["body"], "format": payload["body_format"]},
                    "status": public,
                }
                if payload.get("target_id"):
                    attrs["field_target_id"] = payload["target_id"]
                _, result = request(
                    f"{endpoint}/{bound}",
                    "PATCH",
                    payload={"data": {"type": "node--article", "id": bound, "attributes": attrs}},
                )
                uid = (result.get("data") or {}).get("id") or bound
            else:
                attrs = {
                    "title": payload["title"],
                    "langcode": payload["langcode"],
                    "body": {"value": payload["body"], "format": payload["body_format"]},
                    "status": public,
                }
                if payload.get("slug"):
                    attrs["field_slug"] = payload["slug"]
                if payload.get("target_id"):
                    attrs["field_target_id"] = payload["target_id"]
                if payload.get("slug"):
                    safe_id = _safe_id(payload.get("target_id"))
                    alias = f"/blog/{safe_id}-{payload['slug']}" if safe_id else f"/blog/{payload['slug']}"
                    attrs["path"] = {"alias": alias, "pathauto": 0}
                _, result = request(
                    endpoint,
                    "POST",
                    payload={"data": {"type": "node--article", "attributes": attrs}},
                )
                uid = (result.get("data") or {}).get("id") or ""
        except TarMartBlogError:
            cp.pop("phase", None)
            raise
        if not uid or (bound and uid != bound):
            raise ValueError("missing or conflicting TarMart Drupal UUID")
        job.mark("cms_saved", uuid=uid)

    uid = cp["uuid"]
    _, fetched = request(f"{endpoint}/{uid}")
    attrs = (fetched.get("data") or {}).get("attributes") or {}
    if (attrs.get("title") != payload["title"]
            or bool(attrs.get("status")) is not public
            or (attrs.get("body") or {}).get("value") != payload["body"]):
        raise ValueError("TarMart Drupal readback differs from submitted article")
    if not public:
        return "drafted"
    path = attrs.get("path")
    alias = path.get("alias") if isinstance(path, dict) else None
    if alias:
        cp["url"] = compose_public_url(alias, drupal_lang)
    else:
        nid = attrs.get("drupal_internal__nid")
        cp["url"] = f"{os.getenv('TARMART_BLOG_BASE_URL', DEFAULT_BASE_URL).rstrip('/')}/node/{nid}" if nid else f"{endpoint}/{uid}"
    return "published"
