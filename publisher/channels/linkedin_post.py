"""LinkedIn Organization link posts via Posts API, with durable receipts and readback."""
import fcntl
from html import escape
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import ProxyHandler, Request, build_opener

from publisher.cli import NoRedirect

REST_API = "https://api.linkedin.com/rest/"
OAUTH_TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
DEFAULT_API_VERSION = "202611"
ORG_URN = re.compile(r"urn:li:organization:([0-9]+)")
POST_URN = re.compile(r"urn:li:(?:share|ugcPost):[0-9]+")


class LinkedInRejection(ValueError):
    """LinkedIn explicitly rejected the request before returning a post URN."""


def api_version():
    version = os.getenv("LINKEDIN_API_VERSION", DEFAULT_API_VERSION).strip() or DEFAULT_API_VERSION
    if not re.fullmatch(r"[0-9]{6}", version):
        raise ValueError("LINKEDIN_API_VERSION must be YYYYMM")
    return version


def request(url, method="GET", *, token=None, payload=None, form=None):
    headers = {"User-Agent": "GeneMedi Blog Publisher/1.0"}
    if token:
        headers["Authorization"] = "Bearer " + token
        headers["LinkedIn-Version"] = api_version()
        headers["X-Restli-Protocol-Version"] = "2.0.0"
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload, ensure_ascii=False).encode()
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(form).encode()
    proxy = os.getenv("PUBLISHER_LINKEDIN_HTTPS_PROXY", "").strip()
    opener = build_opener(ProxyHandler({"https": proxy} if proxy else {}), NoRedirect())
    req = Request(url, data=body, headers=headers, method=method)
    try:
        with opener.open(req, timeout=25) as response:
            raw = response.read()
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
            data = json.loads(raw) if raw.strip() else {}
            return data, resp_headers
    except HTTPError as exc:
        if 400 <= exc.code < 500 and exc.code != 408:
            try:
                detail = json.load(exc)
            except (ValueError, OSError):
                detail = {}
            if isinstance(detail, dict) and (detail.get("status") == exc.code or detail.get("message") or detail.get("error")):
                raise LinkedInRejection(f"LinkedIn rejected request (HTTP {exc.code})") from None
        raise RuntimeError("LinkedIn response unavailable") from None


def credentials(*, refresh=False):
    raw_path = os.getenv("LINKEDIN_CREDENTIALS_FILE", "").strip()
    if not raw_path:
        raise ValueError("configure LINKEDIN_CREDENTIALS_FILE")
    path = Path(raw_path)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(path.read_text(encoding="utf8"))
        org_urn = data.get("organization_urn", "")
        if not isinstance(org_urn, str) or not ORG_URN.fullmatch(org_urn):
            raise ValueError("unexpected LinkedIn organization URN binding")
        if not isinstance(data.get("access_token"), str) or not data["access_token"].strip():
            raise ValueError("missing LinkedIn access_token")
        expires_at = float(data.get("expires_at", 0))
        if refresh or expires_at <= time.time() + 180:
            refresh_token = (data.get("refresh_token") or "").strip()
            client_id = (data.get("client_id") or "").strip()
            client_secret = (data.get("client_secret") or "").strip()
            if not (refresh_token and client_id and client_secret):
                raise ValueError("LinkedIn access token expired and refresh credentials are not configured")
            result, _ = request(OAUTH_TOKEN_URL, "POST", form={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
            })
            data.update(
                access_token=result["access_token"],
                expires_at=time.time() + int(result["expires_in"]),
                refresh_token=result.get("refresh_token") or refresh_token,
            )
            with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False, encoding="utf8") as updated:
                os.chmod(updated.name, 0o600)
                json.dump(data, updated)
                updated.flush()
                os.fsync(updated.fileno())
            os.replace(updated.name, path)
    return org_urn, data["access_token"]


def preview(copy):
    return "<p>" + escape(copy["digest"]).replace("\n", "<br>") + "</p>"


def readback(org_urn, token, post_urn, commentary, source_url):
    post, _ = request(REST_API + "posts/" + quote(post_urn, safe=""), token=token)
    article = (post.get("content") or {}).get("article") or {}
    if (post.get("id") != post_urn or post.get("author") != org_urn
            or post.get("lifecycleState") != "PUBLISHED"
            or post.get("commentary") != commentary
            or article.get("source") != source_url):
        raise ValueError("LinkedIn post readback did not match the submitted post")
    return post


def execute(job):
    org_urn, token = credentials()
    org_id = ORG_URN.fullmatch(org_urn).group(1)
    cp = job.cp
    if cp.get("organization_urn", org_urn) != org_urn or job.previous.get("organization_urn", org_urn) != org_urn:
        raise ValueError("configured LinkedIn organization differs from original target")
    if not cp.get("publish_id"):
        org, _ = request(REST_API + "organizations/" + org_id, token=token)
        if str(org.get("id", "")) != org_id:
            raise ValueError("LinkedIn token cannot verify the bound organization")
        job.mark("linkedin_post_intent", organization_urn=org_urn, source_url=job.source)
        payload = {
            "author": org_urn,
            "commentary": job.copy["digest"],
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "content": {
                "article": {
                    "source": job.source,
                    "title": job.copy["title"],
                }
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        try:
            body, resp_headers = request(REST_API + "posts", "POST", token=token, payload=payload)
        except LinkedInRejection:
            cp.pop("phase", None)
            raise
        post_urn = (resp_headers.get("x-restli-id") or body.get("id") or "").strip()
        if not POST_URN.fullmatch(post_urn):
            raise ValueError("LinkedIn did not return a valid post URN")
        job.mark("linkedin_post_saved", publish_id=post_urn)
    post_urn = cp["publish_id"]
    if not POST_URN.fullmatch(post_urn):
        raise ValueError("invalid LinkedIn post URN in receipt")
    readback(org_urn, token, post_urn, job.copy["digest"], job.source)
    cp["url"] = f"https://www.linkedin.com/feed/update/{post_urn}/"
    return "published"
