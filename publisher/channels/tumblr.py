"""Publish and verify native Tumblr link posts for the company's blog."""
import fcntl
from html import escape
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from publisher.cli import NoRedirect

BLOG = "melissazhang"
API = "https://api.tumblr.com/v2/"


class TumblrRejection(ValueError):
    pass


def request(path, method="GET", *, token=None, payload=None, form=None):
    headers = {"User-Agent": "GeneMedi Blog Publisher/1.0"}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload, ensure_ascii=False).encode()
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(form).encode()
    proxy = os.getenv("PUBLISHER_TUMBLR_HTTPS_PROXY", "").strip()
    opener = build_opener(ProxyHandler({"https": proxy} if proxy else {}), NoRedirect())
    req = Request(API + path, data=body, headers=headers, method=method)
    try:
        with opener.open(req, timeout=25) as response:
            return json.load(response)
    except HTTPError as exc:
        if 400 <= exc.code < 500 and exc.code != 408:
            try:
                detail = json.load(exc)
            except (ValueError, OSError):
                detail = {}
            if isinstance(detail, dict) and (detail.get("meta", {}).get("status") == exc.code or detail.get("error")):
                raise TumblrRejection(f"Tumblr rejected request (HTTP {exc.code})") from None
        raise RuntimeError("Tumblr response unavailable") from None


def credentials(*, refresh=False):
    path = Path(os.environ["TUMBLR_CREDENTIALS_FILE"])
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(path.read_text())
        if data["blog"] != BLOG or not re.fullmatch(r"t:[A-Za-z0-9_-]+", data["uuid"]):
            raise ValueError("unexpected Tumblr blog binding")
        if refresh or data["expires_at"] <= time.time() + 180:
            result = request("oauth2/token", "POST", form={
                "grant_type": "refresh_token", "refresh_token": data["refresh_token"],
                "client_id": data["client_id"], "client_secret": data["client_secret"]})
            data.update(access_token=result["access_token"], expires_at=time.time() + int(result["expires_in"]),
                        refresh_token=result.get("refresh_token") or data["refresh_token"])
            with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as updated:
                json.dump(data, updated)
                updated.flush()
                os.fsync(updated.fileno())
            os.replace(updated.name, path)
    return data["uuid"], data["access_token"]


def preview(copy):
    return "<p>" + escape(copy["digest"]).replace("\n", "<br>") + "</p>"


def readback(path, token, post_id, uuid, state, blocks):
    post = request(path + "/" + post_id, token=token)["response"]
    if (str(post.get("id_string") or post.get("id")) != post_id or (post.get("blog") or {}).get("uuid") != uuid
            or post.get("state") != state):
        raise ValueError("Tumblr post ID, blog or state differs on readback")
    actual = post.get("content", [])
    if len(actual) != len(blocks) or any(
        not all(got.get(key) == value for key, value in expected.items())
        for got, expected in zip(actual, blocks)
    ):
        raise ValueError("Tumblr content differs on readback")
    return post


def execute(job):
    uuid, token = credentials()
    if job.cp.get("blog_uuid", uuid) != uuid or job.previous.get("blog_uuid", uuid) != uuid:
        raise ValueError("Tumblr blog differs from the original target")
    path = "blog/" + quote(uuid, safe="") + "/posts"
    state = "draft" if job.spec["action"] == "draft" else "published"
    blocks = [{"type": "text", "subtype": "heading1", "text": job.copy["title"]},
              {"type": "text", "text": job.copy["digest"]}, {"type": "link", "url": job.source}]
    cp = job.cp
    if cp.get("phase") != "tumblr_post_saved":
        old_id = job.previous.get("publish_id")
        if old_id and not re.fullmatch(r"[0-9]+", old_id):
            raise ValueError("invalid existing Tumblr post ID")
        if old_id and job.promoting_draft:
            readback(path, token, old_id, uuid, "draft", blocks)
        if old_id:
            cp["publish_id"] = old_id
        job.mark("tumblr_post_intent", blog_uuid=uuid, source_url=job.source)
        try:
            response = request(path + "/" + old_id if old_id else path, "PUT" if old_id else "POST",
                               token=token, payload={"state": state, "content": blocks})["response"]
        except TumblrRejection:
            cp.pop("phase", None)
            raise
        post_id = str(response.get("id") or response.get("post_id") or "")
        if not re.fullmatch(r"[0-9]+", post_id) or (old_id and post_id != old_id):
            raise ValueError("missing or conflicting Tumblr post ID")
        job.mark("tumblr_post_saved", publish_id=post_id)
    post_id = cp["publish_id"]
    post = readback(path, token, post_id, uuid, state, blocks)
    if state == "draft":
        return "drafted"
    link = post.get("post_url", "")
    url = urlsplit(link)
    if not (url.scheme == "https" and (
        (url.netloc == "www.tumblr.com" and re.fullmatch(r"/(?:blog/view/)?" + BLOG + "/" + post_id + r"(?:/[^/]*)?/?", url.path))
        or (url.netloc == BLOG + ".tumblr.com" and re.fullmatch("/post/" + post_id + r"(?:/[^/]*)?/?", url.path))
    )):
        raise ValueError("unexpected Tumblr permalink")
    cp["url"] = link
    return "published"
