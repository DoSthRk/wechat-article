#!/usr/bin/env python3
"""Authorize and read-only verify LinkedIn Organization OAuth credentials.

Usage:
  # Step 1: print the authorization URL
  LINKEDIN_CLIENT_ID=... LINKEDIN_REDIRECT_URI=http://localhost:8765/callback \
    python scripts/linkedin_oauth.py auth-url

  # Step 2: exchange the callback URL (or code) and write a 0600 credentials JSON
  LINKEDIN_CLIENT_ID=... LINKEDIN_CLIENT_SECRET=... LINKEDIN_ORG_URN=urn:li:organization:... \
    LINKEDIN_REDIRECT_URI=http://localhost:8765/callback \
    python scripts/linkedin_oauth.py exchange --callback-url "http://localhost:8765/callback?code=..." \
      --output runtime/linkedin_credentials.json

  # Step 3: read-only check of organization identity and posts read permission
  LINKEDIN_CREDENTIALS_FILE=runtime/linkedin_credentials.json \
    python scripts/linkedin_oauth.py verify
"""
import argparse
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
from urllib.parse import parse_qs, quote, urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publisher.channels import linkedin_post

AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
DEFAULT_SCOPES = "w_organization_social r_organization_social rw_organization_admin"


def cmd_auth_url(args):
    client_id = (args.client_id or os.getenv("LINKEDIN_CLIENT_ID", "")).strip()
    redirect_uri = (args.redirect_uri or os.getenv("LINKEDIN_REDIRECT_URI", "")).strip()
    if not client_id or not redirect_uri:
        raise SystemExit("Set LINKEDIN_CLIENT_ID and LINKEDIN_REDIRECT_URI (or pass --client-id / --redirect-uri).")
    state = args.state or secrets.token_urlsafe(16)
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "scope": args.scope,
    }
    print(json.dumps({
        "authorize_url": AUTH_URL + "?" + urlencode(params),
        "state": state,
        "scope": args.scope,
    }, ensure_ascii=False, indent=2))


def extract_code(raw):
    text = raw.strip()
    if text.startswith(("http://", "https://")):
        query = parse_qs(urlsplit(text).query)
        if "error" in query:
            raise SystemExit(f"LinkedIn returned OAuth error: {query.get('error', [''])[0]} ({query.get('error_description', [''])[0]})")
        codes = query.get("code")
        if not codes or not codes[0].strip():
            raise SystemExit("Callback URL does not contain a code parameter.")
        return codes[0].strip()
    return text


def cmd_exchange(args):
    app = json.loads(Path(args.app_config).read_text(encoding="utf8")) if args.app_config else {}
    client_id = (args.client_id or app.get("client_id") or os.getenv("LINKEDIN_CLIENT_ID", "")).strip()
    client_secret = (args.client_secret or app.get("client_secret") or os.getenv("LINKEDIN_CLIENT_SECRET", "")).strip()
    redirect_uri = (args.redirect_uri or app.get("redirect_uri") or os.getenv("LINKEDIN_REDIRECT_URI", "")).strip()
    org_urn = (args.org_urn or app.get("organization_urn") or os.getenv("LINKEDIN_ORG_URN", "")).strip()
    if not (client_id and client_secret and redirect_uri and org_urn):
        raise SystemExit("Provide client_id, client_secret, redirect_uri, and org_urn via env or flags.")
    if not linkedin_post.ORG_URN.fullmatch(org_urn):
        raise SystemExit("org_urn must match urn:li:organization:<numeric_id>.")
    code = extract_code(args.callback_url)
    result, _ = linkedin_post.request(
        linkedin_post.OAUTH_TOKEN_URL,
        "POST",
        form={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "client_secret": client_secret,
        },
    )
    now = time.time()
    payload = {
        "organization_urn": org_urn,
        "client_id": client_id,
        "client_secret": client_secret,
        "access_token": result["access_token"],
        "expires_at": int(now + int(result["expires_in"])),
        "scope": result.get("scope", ""),
    }
    if result.get("refresh_token"):
        payload["refresh_token"] = result["refresh_token"]
        if result.get("refresh_token_expires_in"):
            payload["refresh_token_expires_at"] = int(now + int(result["refresh_token_expires_in"]))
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
        "organization_urn": org_urn,
        "scope": payload["scope"],
        "has_refresh_token": bool(payload.get("refresh_token")),
        "expires_at": payload["expires_at"],
    }, ensure_ascii=False, indent=2))


def cmd_verify(args):
    if args.file:
        os.environ["LINKEDIN_CREDENTIALS_FILE"] = args.file
    org_urn, token = linkedin_post.credentials()
    org_id = linkedin_post.ORG_URN.fullmatch(org_urn).group(1)
    org, _ = linkedin_post.request(linkedin_post.REST_API + "organizations/" + org_id, token=token)
    posts, _ = linkedin_post.request(
        linkedin_post.REST_API + "posts?q=author&author=" + quote(org_urn, safe="") + "&count=1",
        token=token,
    )
    elements = posts.get("elements") or []
    print(json.dumps({
        "organization_urn": org_urn,
        "organization_id": org.get("id"),
        "organization_name": org.get("localizedName") or org.get("vanityName"),
        "vanity_name": org.get("vanityName"),
        "api_version": linkedin_post.api_version(),
        "recent_posts_readable": True,
        "sample_post_id": elements[0].get("id") if elements else None,
    }, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description="LinkedIn Organization OAuth helper")
    sub = parser.add_subparsers(dest="command", required=True)

    p_auth = sub.add_parser("auth-url", help="Generate OAuth2 authorization URL")
    p_auth.add_argument("--client-id")
    p_auth.add_argument("--redirect-uri")
    p_auth.add_argument("--scope", default=DEFAULT_SCOPES)
    p_auth.add_argument("--state")
    p_auth.set_defaults(func=cmd_auth_url)

    p_ex = sub.add_parser("exchange", help="Exchange callback URL/code for credentials JSON")
    p_ex.add_argument("--callback-url", required=True)
    p_ex.add_argument("--output", required=True)
    p_ex.add_argument("--app-config")
    p_ex.add_argument("--client-id")
    p_ex.add_argument("--client-secret")
    p_ex.add_argument("--redirect-uri")
    p_ex.add_argument("--org-urn")
    p_ex.set_defaults(func=cmd_exchange)

    p_ver = sub.add_parser("verify", help="Read-only check of organization identity and posts API")
    p_ver.add_argument("--file")
    p_ver.set_defaults(func=cmd_verify)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
