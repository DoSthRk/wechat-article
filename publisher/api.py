import hashlib
import hmac
from http.client import HTTPException as TransportError
import os
from pathlib import Path
import xml.etree.ElementTree as ET

from flask import Flask, jsonify, request, send_file
from werkzeug.exceptions import HTTPException

from publisher import assets
from publisher.contract import capabilities, fields, prepare, string
from publisher.notices import retry as retry_notices, send_digest
from publisher.store import Conflict, Store
from publisher.worker import data_dir, render, render_copy
from utils.wechat_receipts import wechat_public_url

WECHAT_ACCOUNTS = {"aav", "immune", "tarmart", "cgt", "genemedi"}


def _verify_wechat_signature(token, signature, timestamp, nonce):
    if not (token and signature and timestamp and nonce):
        return False
    digest = hashlib.sha1("".join(sorted([token, timestamp, nonce])).encode("utf8")).hexdigest()
    return hmac.compare_digest(digest, signature)


def _parse_wechat_mass_event(raw_xml):
    root = ET.fromstring(raw_xml)
    if root.findtext("MsgType") != "event" or root.findtext("Event") != "MASSSENDJOBFINISH":
        return None
    msg_id = (root.findtext("MsgID") or "").strip()
    status = (root.findtext("Status") or "").strip()
    if not msg_id:
        return None
    urls = []
    for item in root.findall("./ArticleUrlResult/ResultList/item"):
        candidate = (item.findtext("ArticleUrl") or "").strip()
        if candidate:
            try:
                urls.append(wechat_public_url(candidate))
            except ValueError:
                continue
    url = urls[0] if urls else None
    return msg_id, status, url, (urls if len(urls) > 1 else None)


def create_app(root=None, token=None):
    token = os.environ.get("PUBLISHER_TOKEN") if token is None else token
    if not token:
        raise RuntimeError("PUBLISHER_TOKEN is required")
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = assets.MAX_BYTES + 1
    store = Store(data_dir() if root is None else root)

    @app.before_request
    def authenticate():
        if request.path == "/healthz" or request.path.startswith("/v1/callbacks/wechat/"):
            return None
        if not hmac.compare_digest(
                request.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()):
            return jsonify(error="invalid bearer token"), 401

    @app.errorhandler(ValueError)
    def invalid(exc):
        return jsonify(error=str(exc)), 409 if isinstance(exc, Conflict) else 422

    @app.errorhandler(KeyError)
    def missing(_exc):
        return jsonify(error="unknown publication or target"), 404

    @app.errorhandler(HTTPException)
    def http_error(exc):
        return jsonify(error=exc.description), exc.code

    @app.get("/healthz")
    def health():
        return jsonify(ok=True)

    @app.get("/v1/openapi.json")
    def schema():
        return send_file(Path(__file__).with_name("openapi.json"), mimetype="application/json")

    @app.get("/v1/channels")
    def channels():
        return jsonify(channels=capabilities())

    @app.post("/v1/assets")
    def upload():
        if request.is_json:
            doc = request.get_json()
            fields(doc, "url", "asset")
            try:
                content = assets.download_image(string(doc, "url", 4096))
            except (OSError, TransportError) as exc:
                raise ValueError("unable to retrieve HTTPS image") from exc
        else:
            content = request.get_data()
        key = assets.snapshot(store.root, content)
        return jsonify(asset_id=key, path=f"/v1/assets/{key}"), 201

    @app.get("/v1/assets/<key>")
    def image(key):
        try:
            path = assets.asset_path(store.root, key)
        except ValueError:
            return jsonify(error="unknown image"), 404
        return send_file(path)

    @app.post("/v1/preview")
    def preview():
        plan = prepare(request.get_json(), store.root, preview=True)
        results = []
        for name, spec, dep in plan:
            copy = spec["copy"]
            result = dict(id=name, title=copy["title"], channel=spec["channel"], account=spec["account"],
                          action=spec["action"], source_url=spec.get("source_url"), source_url_from=dep,
                          body_html=render(spec, lambda key: "/v1/assets/" + key),
                          cover="/v1/assets/" + copy["cover_asset_id"] if copy.get("cover_asset_id") else None)
            if spec.get("articles"):
                resolve = lambda key: "/v1/assets/" + key
                result["article_count"] = len(spec["articles"])
                result["articles"] = [
                    dict(
                        index=idx,
                        title=entry["copy"]["title"],
                        author=entry["copy"].get("author", ""),
                        digest=entry["copy"].get("digest", ""),
                        source_url=entry.get("source_url"),
                        source_url_from=entry.get("source_url_from"),
                        body_html=render_copy(spec["channel"], entry["copy"], resolve),
                        cover="/v1/assets/" + entry["copy"]["cover_asset_id"] if entry["copy"].get("cover_asset_id") else None,
                    )
                    for idx, entry in enumerate(spec["articles"])
                ]
            if spec["channel"] == "linkedin":
                from publisher.contract import NEWSLETTER, NEWSLETTER_URL
                result.update(publisher="Genemedi Biotech", newsletter=NEWSLETTER, newsletter_url=NEWSLETTER_URL)
            if spec["channel"] in {"facebook", "tumblr", "linkedin_post"}:
                result.update(cover=None, digest=copy["digest"])
            if spec["channel"] == "weibo":
                result.update(digest=copy["digest"])
                if not spec.get("weibo_api"):
                    result["cover"] = None
                else:
                    result["mode"] = "api"
            if spec["channel"] == "pinterest":
                result.update(board=spec["board"], digest=copy["digest"])
                if spec.get("pinterest_access"):
                    result["access_tier"] = spec["pinterest_access"]
                    result["environment"] = spec["pinterest_environment"]
            if spec["channel"] == "xiaohongshu":
                result["creator_account_id"] = spec["creator_account_id"] or None
                result["mode"] = "assisted"
            results.append(result)
        return jsonify(targets=results)

    @app.post("/v1/publications")
    def submit():
        key = request.headers.get("Idempotency-Key", "").strip()
        if not key or len(key) > 255:
            raise ValueError("supply an Idempotency-Key of at most 255 characters")
        doc = request.get_json()
        pub = store.submit(doc, key)
        url = "/v1/publications/" + pub
        return jsonify(publication_id=pub, status_url=url), 202, {"Location": url}

    @app.get("/v1/publications/<pub>")
    def status(pub):
        return jsonify(store.status(pub))

    @app.post("/v1/publications/<pub>/targets/<target>/retry")
    def retry(pub, target):
        store.change(pub, target)
        return jsonify(store.status(pub))

    @app.post("/v1/publications/<pub>/targets/<target>/receipt")
    def receipt(pub, target):
        doc = request.get_json()
        if not isinstance(doc, dict):
            raise ValueError("receipt must be an object")
        store.change(pub, target, doc)
        return jsonify(store.status(pub))

    @app.post("/v1/publications/<pub>/notifications/retry")
    def notifications(pub):
        retry_notices(store, pub)
        return jsonify(store.status(pub))

    @app.post("/v1/notifications/digest")
    def notifications_digest():
        doc = request.get_json()
        fields(doc, "publication_ids title routes", "digest")
        pubs = doc.get("publication_ids")
        if not isinstance(pubs, list) or not pubs or not all(isinstance(p, str) and p.strip() for p in pubs):
            raise ValueError("publication_ids must be a non-empty list of publication IDs")
        title = string(doc, "title", 120) if "title" in doc else None
        routes = None
        if "routes" in doc:
            routes = doc["routes"]
            if not isinstance(routes, list) or not routes or not all(isinstance(r, str) and r.strip() for r in routes):
                raise ValueError("routes must be a non-empty list of route names")
        idem = request.headers.get("Idempotency-Key", "").strip() or None
        return jsonify(send_digest(store, pubs, title=title, routes=routes, idempotency_key=idem))

    @app.route("/v1/callbacks/wechat/<account>", methods=["GET", "POST"])
    def wechat_callback(account):
        if account not in WECHAT_ACCOUNTS:
            return jsonify(error="unknown wechat account"), 404
        cb_token = os.getenv("WECHAT_CALLBACK_TOKEN", "").strip()
        if not cb_token:
            return jsonify(error="wechat callback token not configured"), 503
        sig = request.args.get("signature", "")
        ts = request.args.get("timestamp", "")
        nonce = request.args.get("nonce", "")
        if not _verify_wechat_signature(cb_token, sig, ts, nonce):
            return jsonify(error="invalid wechat signature"), 403
        if request.method == "GET":
            return request.args.get("echostr", ""), 200, {"Content-Type": "text/plain; charset=utf-8"}
        raw = request.get_data()
        if raw:
            try:
                parsed = _parse_wechat_mass_event(raw)
            except ET.ParseError:
                parsed = None
            if parsed:
                msg_id, status, article_url, article_urls = parsed
                store.record_wechat_mass_callback(account, msg_id, status, article_url, article_urls=article_urls)
        return "success", 200, {"Content-Type": "text/plain; charset=utf-8"}

    return app
