"""Pinterest v5 image Pins for the authenticated GeneMedi business account."""
import base64
import fcntl
from html import escape
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from publisher.assets import asset_path
from publisher.cli import NoRedirect

ACCOUNT = "xiaoyanzhang490"
APP = "1647487"
API = "https://api.pinterest.com/v5/"
SANDBOX_API = "https://api-sandbox.pinterest.com/v5/"


class Rejected(ValueError):
    pass


def request(path, *, token=None, payload=None, form=None, secret=None):
    headers = {"Accept": "application/json", "User-Agent": "GeneMedi Blog Publisher/1.0"}
    body = None
    if token:
        headers["Authorization"] = "Bearer " + token
    if form is not None:
        headers["Authorization"] = "Basic " + base64.b64encode((APP + ":" + secret).encode()).decode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(form).encode()
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload, ensure_ascii=False).encode()
    proxy = os.getenv("PUBLISHER_PINTEREST_HTTPS_PROXY", "").strip()
    opener = build_opener(ProxyHandler({"https": proxy} if proxy else {}), NoRedirect())
    try:
        base = SANDBOX_API if os.environ["PINTEREST_API_TIER"] == "trial" else API
        with opener.open(Request(base + path, data=body, headers=headers), timeout=35) as response:
            return json.load(response)
    except HTTPError as exc:
        try:
            data = json.load(exc)
        except (ValueError, OSError):
            data = {}
        if 400 <= exc.code < 500 and exc.code != 408 and isinstance(data, dict) and isinstance(data.get("code"), int):
            raise Rejected(f"Pinterest rejected request (HTTP {exc.code}, code {data['code']})") from None
        raise RuntimeError(f"Pinterest response unavailable (HTTP {exc.code})") from None


def access_token(*, refresh=False):
    sandbox = os.environ["PINTEREST_API_TIER"] == "trial"
    path = Path(os.environ["PINTEREST_SANDBOX_CREDENTIALS_FILE" if sandbox else "PINTEREST_CREDENTIALS_FILE"])
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(path.read_text())
        if data.get("account", "").casefold() != ACCOUNT or data.get("client_id") != APP:
            raise ValueError("unexpected Pinterest app or account binding")
        if data.get("environment", "production") != ("sandbox" if sandbox else "production"):
            raise ValueError("Pinterest token environment differs from access tier")
        if refresh or data["expires_at"] < time.time() + 180:
            out = request("oauth/token", secret=data["client_secret"], form={
                "grant_type": "refresh_token", "refresh_token": data["refresh_token"]})
            data.update(access_token=out["access_token"], expires_at=time.time() + int(out["expires_in"]),
                        refresh_token=out.get("refresh_token") or data["refresh_token"])
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(f.name, path)
    return data["access_token"]


def board_id(token, name):
    label = " ".join(name.casefold().split())
    matches, seen = [], set()
    params = {"page_size": 100}
    while True:
        page = request("boards?" + urlencode(params), token=token)
        for board in page["items"]:
            if (board.get("privacy") == "PUBLIC" and " ".join(board["name"].casefold().split()) == label
                    and (board.get("owner") or {}).get("username", "").casefold() == ACCOUNT):
                matches.append(board["id"])
        bookmark = page.get("bookmark")
        if not bookmark:
            break
        if bookmark in seen:
            raise ValueError("Pinterest returned a repeated board-list bookmark")
        seen.add(bookmark)
        params["bookmark"] = bookmark
    if len(matches) != 1 or not re.fullmatch(r"[0-9]+", matches[0]):
        raise ValueError("expected exactly one owned public Pinterest board matching the target")
    return matches[0]


def preview(copy):
    return "<p>" + escape(copy["digest"]).replace("\n", "<br>") + "</p>"


def execute(job):
    tier = job.spec.get("pinterest_access")
    if tier is None:
        from publisher.channels.assisted import execute as handoff
        return handoff(job)
    if (tier != os.getenv("PINTEREST_API_TIER") or (tier, job.spec["action"]) not in {
            ("trial", "trial"), ("standard", "publish")}
            or job.spec.get("pinterest_environment", "production") != ("sandbox" if tier == "trial" else "production")):
        raise ValueError("Pinterest environment changed; review the requested action")
    token = access_token()
    cp = job.cp
    if not cp.get("publish_id"):
        if request("user_account", token=token).get("username", "").casefold() != ACCOUNT:
            raise ValueError("Pinterest OAuth account differs from target")
        board = board_id(token, job.spec["board"])
        image = asset_path(job.store.root, job.copy["cover_asset_id"])
        mime = {".jpg": "image/jpeg", ".png": "image/png"}.get(image.suffix.lower())
        if not mime:
            raise ValueError("Pinterest image Pins require JPEG or PNG")
        payload = {"title": job.copy["title"], "description": job.copy["digest"], "link": job.source, "board_id": board,
                   "media_source": {"source_type": "image_base64", "content_type": mime,
                                    "data": base64.b64encode(image.read_bytes()).decode()}}
        if cp.get("board_id", board) != board:
            raise ValueError("Pinterest board binding changed")
        job.mark("pinterest_pin_intent", board_id=board, source_url=job.source)
        try:
            pin = request("pins", token=token, payload=payload)
        except Rejected:
            cp.pop("phase", None)
            raise
        key = pin.get("id", "")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9]+", key):
            raise ValueError("Pinterest did not return a Pin ID")
        job.mark("pinterest_pin_saved", publish_id=key)
    key = cp["publish_id"]
    pin = request("pins/" + key, token=token)
    expected = {"id": key, "board_id": cp["board_id"], "title": job.copy["title"],
                "description": job.copy["digest"], "link": job.source}
    if any(pin.get(k) != v for k, v in expected.items()) or not pin.get("media"):
        raise ValueError("Pinterest Pin content, image or board differs on readback")
    cp["url"] = f"https://www.pinterest.com/pin/{key}/"
    return "trial_created" if tier == "trial" else "published"
