"""Qiita API v2 publishing (private draft and public articles) with readback verification."""
import json
import os
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from publisher.cli import NoRedirect
from utils.blog_assets import OssImageStore

API = "https://qiita.com/api/v2/"
ITEM_ID_RE = re.compile(r"[0-9a-f]{20}")
DEFAULT_TAGS = ("Biotechnology",)


class QiitaRejection(ValueError):
    """Qiita explicitly rejected the request before returning an item ID."""


def request(path, method="GET", *, token, payload=None):
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
        "User-Agent": "GeneMedi Blog Publisher/1.0",
    }
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload, ensure_ascii=False).encode("utf8")
    proxy = os.getenv("PUBLISHER_QIITA_HTTPS_PROXY", "").strip()
    opener = build_opener(ProxyHandler({"https": proxy} if proxy else {}), NoRedirect())
    req = Request(API + path, data=body, headers=headers, method=method)
    try:
        with opener.open(req, timeout=30) as response:
            raw = response.read()
            return json.loads(raw) if raw.strip() else {}
    except HTTPError as exc:
        if 400 <= exc.code < 500 and exc.code != 408:
            try:
                detail = json.load(exc)
            except (ValueError, OSError):
                detail = {}
            msg = detail.get("message") if isinstance(detail, dict) else ""
            suffix = f": {msg}" if msg else ""
            raise QiitaRejection(f"Qiita rejected request (HTTP {exc.code}{suffix})") from None
        raise RuntimeError(f"Qiita response unavailable (HTTP {exc.code})") from None


def _resolve_tags(copy):
    raw = copy.get("tags")
    if not raw:
        env_tags = [t.strip() for t in os.getenv("QIITA_DEFAULT_TAGS", "").split(",") if t.strip()]
        raw = env_tags or list(DEFAULT_TAGS)
    tags = [{"name": str(t).strip()[:50]} for t in raw if str(t).strip()][:5]
    return tags or [{"name": DEFAULT_TAGS[0]}]


def readback(token, item_id, user_id, title, private):
    item = request("items/" + item_id, token=token)
    got_user = (item.get("user") or {}).get("id")
    if (item.get("id") != item_id or got_user != user_id
            or bool(item.get("private")) is not private or item.get("title") != title):
        raise ValueError("Qiita item readback did not match the submitted article")
    link = str(item.get("url") or "").strip()
    parsed = urlsplit(link)
    expected_seg = "private" if private else "items"
    if (parsed.scheme != "https" or parsed.netloc.lower() != "qiita.com"
            or parsed.path.rstrip("/") != f"/{user_id}/{expected_seg}/{item_id}"):
        raise ValueError("unexpected Qiita article URL on readback")
    return link


def execute(job):
    token = os.getenv("QIITA_ACCESS_TOKEN", "").strip()
    if not token:
        raise ValueError("configure QIITA_ACCESS_TOKEN")
    expected_user = os.getenv("QIITA_USER_ID", "").strip()
    identity = request("authenticated_user", token=token)
    user_id = str(identity.get("id") or "").strip()
    if not user_id:
        raise ValueError("Qiita token did not return an authenticated user ID")
    if expected_user and user_id != expected_user:
        raise ValueError("Qiita token belongs to a different user")

    cp = job.cp
    if cp.get("qiita_user", user_id) != user_id or job.previous.get("qiita_user", user_id) != user_id:
        raise ValueError("configured Qiita user differs from original target")

    private = job.spec["action"] == "draft"
    if "payload" not in cp:
        def upload(path):
            return OssImageStore.from_env().upload(str(path))
        def resolve(asset):
            return job.asset("image", asset, upload)
        body = job.html(resolve)
        if job.source:
            body += f"\n\n<p>Original article: <a href=\"{job.source}\">{job.source}</a></p>"
        cp["payload"] = {
            "title": job.copy["title"],
            "body": body,
            "tags": _resolve_tags(job.copy),
            "private": private,
        }
    else:
        cp["payload"]["private"] = private

    payload = cp["payload"]
    if cp.get("phase") != "qiita_post_saved":
        old_id = job.previous.get("publish_id")
        if old_id and not ITEM_ID_RE.fullmatch(old_id):
            raise ValueError("invalid existing Qiita item ID")
        if old_id and job.promoting_draft:
            readback(token, old_id, user_id, payload["title"], True)
        if old_id:
            cp["publish_id"] = old_id
        job.mark("qiita_post_intent", qiita_user=user_id, **({"source_url": job.source} if job.source else {}))
        try:
            if old_id:
                response = request("items/" + old_id, "PATCH", token=token, payload=payload)
            else:
                response = request("items", "POST", token=token, payload=payload)
        except QiitaRejection:
            cp.pop("phase", None)
            raise
        item_id = str(response.get("id") or "").strip()
        if not ITEM_ID_RE.fullmatch(item_id) or (old_id and item_id != old_id):
            raise ValueError("missing or conflicting Qiita item ID")
        job.mark("qiita_post_saved", publish_id=item_id)

    item_id = cp["publish_id"]
    if not ITEM_ID_RE.fullmatch(item_id):
        raise ValueError("invalid Qiita item ID in receipt")
    link = readback(token, item_id, user_id, payload["title"], private)
    cp["url"] = link
    return "drafted" if private else "published"
