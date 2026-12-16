"""Facebook Page link posts, with durable write receipts and readback."""
import json
import os
import re
from html import escape
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

GRAPH = "https://graph.facebook.com/v27.0/"
POST_ID = re.compile(r"[0-9]+_[0-9]+")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GraphRejection(ValueError):
    """The provider explicitly rejected a request before returning a post ID."""


def preview(copy):
    return "<p>" + escape(copy["digest"]).replace("\n", "<br>") + "</p>"


def graph(path, token, params=None, *, write=False):
    proxy = os.getenv("PUBLISHER_FACEBOOK_HTTPS_PROXY", "").strip()
    opener = build_opener(ProxyHandler({"https": proxy} if proxy else {}), NoRedirect())
    encoded = urlencode(params or {})
    url = GRAPH + path
    if encoded and not write:
        url += "?" + encoded
    req = Request(url, data=encoded.encode() if write else None,
                  headers={"Authorization": "Bearer " + token})
    try:
        with opener.open(req, timeout=20) as response:
            return json.load(response)
    except HTTPError as exc:
        try:
            code = json.load(exc).get("error", {}).get("code")
        except (ValueError, AttributeError):
            code = None
        if 400 <= exc.code < 500 and exc.code != 408 and isinstance(code, int):
            raise GraphRejection(f"Facebook rejected request (Graph {code}, HTTP {exc.code})") from None
        raise RuntimeError("Facebook response unavailable") from None


def execute(job):
    page = os.getenv("FACEBOOK_PAGE_ID", "").strip()
    token = os.getenv("FACEBOOK_PAGE_TOKEN", "").strip()
    if not token or not re.fullmatch(r"[0-9]+", page):
        raise ValueError("configure the Facebook Page ID and token")
    cp = job.cp
    if cp.get("page_id", page) != page:
        raise ValueError("configured Facebook Page differs from original target")
    if not cp.get("publish_id"):
        identity = graph("me", token, {"fields": "id"})
        if identity.get("id") != page:
            raise ValueError("Facebook token belongs to a different Page")
        job.mark("facebook_post_intent", page_id=page, source_url=job.source)
        try:
            response = graph(page + "/feed", token, {"message": job.copy["digest"],
                             "link": job.source, "published": "true"}, write=True)
        except GraphRejection:
            cp.pop("phase", None)
            raise
        key = response.get("id")
        if not isinstance(key, str) or not POST_ID.fullmatch(key) or not key.startswith(page + "_"):
            raise ValueError("Facebook did not return a post ID for the selected Page")
        job.mark("facebook_post_saved", publish_id=key)
    key = cp["publish_id"]
    if not POST_ID.fullmatch(key) or not key.startswith(page + "_"):
        raise ValueError("Facebook receipt does not belong to the selected Page")
    post = graph(key, token, {"fields": "id,from,message,permalink_url,is_published"})
    link = post.get("permalink_url") or ""
    url = urlsplit(link)
    if (post.get("id") != key or (post.get("from") or {}).get("id") != page
            or post.get("is_published") is not True or post.get("message") != job.copy["digest"]
            or url.scheme != "https" or url.netloc.lower() not in {"www.facebook.com", "facebook.com"}
            or url.path in {"", "/"}):
        raise ValueError("Facebook post readback did not match the submitted post")
    cp["url"] = link
    return "published"
