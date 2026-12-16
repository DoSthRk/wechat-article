#!/usr/bin/env python3
"""Authorize and read-only verify Weibo Open Platform OAuth2 credentials.

Usage:
  # Step 1: generate authorization URL
  python scripts/weibo_oauth.py auth-url --client-id APP_KEY --redirect-uri https://www.genemedi.cn/oauth/weibo

  # Step 2: exchange callback URL/code for a 0600 credentials JSON
  python scripts/weibo_oauth.py exchange --app-config runtime/weibo_app.json \
    --callback-url "https://www.genemedi.cn/oauth/weibo?code=..." \
    --output runtime/weibo_credentials.json

  # Step 3: read-only check of UID and token validity
  python scripts/weibo_oauth.py verify --file runtime/weibo_credentials.json
"""
import argparse
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publisher.channels import weibo

AUTH_URL = "https://api.weibo.com/oauth2/authorize"


def cmd_auth_url(args):
    app = json.loads(Path(args.app_config).read_text(encoding="utf8")) if args.app_config else {}
    client_id = (args.client_id or app.get("client_id") or os.getenv("WEIBO_CLIENT_ID", "")).strip()
    redirect_uri = (args.redirect_uri or app.get("redirect_uri") or os.getenv("WEIBO_REDIRECT_URI", "")).strip()
    if not client_id or not redirect_uri:
        raise SystemExit("Provide client_id and redirect_uri via flags, --app-config, or env.")
    state = args.state or secrets.token_urlsafe(16)
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "state": state,
    }
    print(json.dumps({
        "authorize_url": AUTH_URL + "?" + urlencode(params),
        "state": state,
    }, ensure_ascii=False, indent=2))


def extract_code(raw):
    text = raw.strip()
    if text.startswith(("http://", "https://")):
        query = parse_qs(urlsplit(text).query)
        if "error" in query:
            raise SystemExit(f"Weibo returned OAuth error: {query.get('error', [''])[0]}")
        codes = query.get("code")
        if not codes or not codes[0].strip():
            raise SystemExit("Callback URL does not contain a code parameter.")
        return codes[0].strip()
    return text


def cmd_exchange(args):
    app = json.loads(Path(args.app_config).read_text(encoding="utf8")) if args.app_config else {}
    client_id = (args.client_id or app.get("client_id") or os.getenv("WEIBO_CLIENT_ID", "")).strip()
    client_secret = (args.client_secret or app.get("client_secret") or os.getenv("WEIBO_CLIENT_SECRET", "")).strip()
    redirect_uri = (args.redirect_uri or app.get("redirect_uri") or os.getenv("WEIBO_REDIRECT_URI", "")).strip()
    if not (client_id and client_secret and redirect_uri):
        raise SystemExit("Provide client_id, client_secret, and redirect_uri.")
    code = extract_code(args.callback_url)
    result = weibo.request(
        "",
        "POST",
        url=weibo.OAUTH_TOKEN_URL,
        form={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
        },
    )
    now = time.time()
    uid = str(result.get("uid", "")).strip()
    if not weibo.UID_RE.fullmatch(uid):
        raise SystemExit("Weibo did not return a numeric uid.")
    payload = {
        "uid": uid,
        "client_id": client_id,
        "client_secret": client_secret,
        "access_token": result["access_token"],
        "expires_at": int(now + int(result["expires_in"])),
    }
    out = Path(args.output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=out.parent, mode="w", delete=False, encoding="utf8") as handle:
        os.chmod(handle.name, 0o600)
        json.dump(payload, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(handle.name, out)
    print(json.dumps({
        "saved": str(out),
        "uid": uid,
        "expires_at": payload["expires_at"],
    }, ensure_ascii=False, indent=2))


def cmd_verify(args):
    if args.file:
        os.environ["WEIBO_CREDENTIALS_FILE"] = args.file
    uid, token = weibo.credentials()
    identity = weibo.request("account/get_uid.json", params={"access_token": token})
    user = weibo.request("users/show.json", params={"uid": uid, "access_token": token})
    print(json.dumps({
        "uid": uid,
        "verified_uid": str(identity.get("uid", "")),
        "screen_name": user.get("screen_name"),
        "verified": user.get("verified"),
        "verified_reason": user.get("verified_reason"),
    }, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description="Weibo Open Platform OAuth2 helper")
    sub = parser.add_subparsers(dest="command", required=True)

    p_auth = sub.add_parser("auth-url", help="Generate OAuth2 authorization URL")
    p_auth.add_argument("--app-config")
    p_auth.add_argument("--client-id")
    p_auth.add_argument("--redirect-uri")
    p_auth.add_argument("--state")
    p_auth.set_defaults(func=cmd_auth_url)

    p_ex = sub.add_parser("exchange", help="Exchange callback URL/code for credentials JSON")
    p_ex.add_argument("--callback-url", required=True)
    p_ex.add_argument("--output", required=True)
    p_ex.add_argument("--app-config")
    p_ex.add_argument("--client-id")
    p_ex.add_argument("--client-secret")
    p_ex.add_argument("--redirect-uri")
    p_ex.set_defaults(func=cmd_exchange)

    p_ver = sub.add_parser("verify", help="Read-only check of Weibo UID and account profile")
    p_ver.add_argument("--file")
    p_ver.set_defaults(func=cmd_verify)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
