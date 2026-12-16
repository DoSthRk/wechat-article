"""Weibo link posts via Open Platform statuses/share API, with assisted fallback."""
import fcntl
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener
import uuid

from publisher.assets import asset_path
from publisher.channels import assisted
from publisher.cli import NoRedirect
from publisher.contract import chinese_blog
from utils.blog_urls import verify_public_blog_url

API = "https://api.weibo.com/2/"
OAUTH_TOKEN_URL = "https://api.weibo.com/oauth2/access_token"
UID_RE = re.compile(r"[0-9]+")
MID_RE = re.compile(r"[0-9]+")
HASHTAG_RE = re.compile(r"#[^#\s][^#]*#")


class WeiboRejection(ValueError):
    """Weibo explicitly rejected the request before returning a post ID."""


def _multipart(fields, file_field, filename, content_type, data):
    boundary = "----GeneMediWeibo" + uuid.uuid4().hex
    chunks = []
    for key, value in fields.items():
        chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode("utf8"))
    chunks.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; filename=\"{filename}\"\r\n"
        f"Content-Type: {content_type}\r\n\r\n".encode("utf8") + data + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode("utf8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def request(path, method="GET", *, params=None, form=None, file_upload=None, url=None):
    headers = {"User-Agent": "GeneMedi Blog Publisher/1.0"}
    target = url or (API + path)
    if params:
        target += ("&" if "?" in target else "?") + urlencode(params)
    body = None
    if file_upload is not None:
        field_name, filename, content_type, raw = file_upload
        body, headers["Content-Type"] = _multipart(form or {}, field_name, filename, content_type, raw)
    elif form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(form).encode("utf8")
    proxy = os.getenv("PUBLISHER_WEIBO_HTTPS_PROXY", "").strip()
    opener = build_opener(ProxyHandler({"https": proxy} if proxy else {}), NoRedirect())
    req = Request(target, data=body, headers=headers, method=method)
    try:
        with opener.open(req, timeout=25) as response:
            return json.load(response)
    except HTTPError as exc:
        if 400 <= exc.code < 500 and exc.code != 408:
            try:
                detail = json.load(exc)
            except (ValueError, OSError):
                detail = {}
            if isinstance(detail, dict) and isinstance(detail.get("error_code"), int):
                raise WeiboRejection(f"Weibo rejected request (HTTP {exc.code}, code {detail['error_code']})") from None
        raise RuntimeError("Weibo response unavailable") from None


def credentials():
    raw_path = os.getenv("WEIBO_CREDENTIALS_FILE", "").strip()
    if not raw_path:
        raise ValueError("configure WEIBO_CREDENTIALS_FILE")
    path = Path(raw_path)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(path.read_text(encoding="utf8"))
    uid = str(data.get("uid", "")).strip()
    token = (data.get("access_token") or "").strip()
    if not UID_RE.fullmatch(uid) or not token:
        raise ValueError("unexpected Weibo uid or missing access_token")
    expires_at = float(data.get("expires_at", 0))
    if expires_at and expires_at <= time.time() + 180:
        raise ValueError("Weibo access token expired; re-authorize via scripts/weibo_oauth.py")
    return uid, token


def readback(uid, token, mid):
    post = request("statuses/show.json", params={"id": mid, "access_token": token})
    got_id = str(post.get("idstr") or post.get("id") or "")
    user = post.get("user") or {}
    got_uid = str(user.get("idstr") or user.get("id") or "")
    text = post.get("text") or ""
    if got_id != mid or got_uid != uid or str(post.get("deleted") or "") == "1" or not text.strip():
        raise ValueError("Weibo post readback did not match the submitted post")
    mblogid = (post.get("mblogid") or "").strip()
    if mblogid and re.fullmatch(r"[A-Za-z0-9]+", mblogid):
        return f"https://weibo.com/{uid}/{mblogid}"
    return f"https://m.weibo.cn/detail/{mid}"


def execute(job):
    if not job.spec.get("weibo_api"):
        return assisted.execute(job)
    chinese_blog(job.source)
    verify_public_blog_url(job.source)
    digest = job.copy["digest"].strip()
    if HASHTAG_RE.search(digest):
        raise ValueError("Weibo statuses/share digest must not contain #hashtag# topics")
    uid, token = credentials()
    cp = job.cp
    if cp.get("weibo_uid", uid) != uid or job.previous.get("weibo_uid", uid) != uid:
        raise ValueError("configured Weibo UID differs from original target")
    if not cp.get("publish_id"):
        identity = request("account/get_uid.json", params={"access_token": token})
        if str(identity.get("uid", "")) != uid:
            raise ValueError("Weibo token belongs to a different account")
        job.mark("weibo_post_intent", weibo_uid=uid, source_url=job.source)
        form = {"access_token": token, "status": f"{digest} {job.source}"}
        file_upload = None
        cover_id = job.copy.get("cover_asset_id")
        if cover_id:
            raw = asset_path(job.store.root, cover_id).read_bytes()
            if raw.startswith(b"\xff\xd8"):
                ext, mime = "jpg", "image/jpeg"
            elif raw.startswith(b"\x89PNG"):
                ext, mime = "png", "image/png"
            else:
                ext, mime = "bin", "application/octet-stream"
            file_upload = ("pic", f"cover.{ext}", mime, raw)
        try:
            response = request("statuses/share.json", "POST", form=form, file_upload=file_upload)
        except WeiboRejection:
            cp.pop("phase", None)
            raise
        mid = str(response.get("idstr") or response.get("id") or "").strip()
        if not MID_RE.fullmatch(mid):
            raise ValueError("Weibo did not return a valid post ID")
        job.mark("weibo_post_saved", publish_id=mid)
    mid = cp["publish_id"]
    if not MID_RE.fullmatch(mid):
        raise ValueError("invalid Weibo post ID in receipt")
    cp["url"] = readback(uid, token, mid)
    return "published"
