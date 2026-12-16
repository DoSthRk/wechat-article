"""Command line client for the publisher HTTP contract."""
import argparse
import base64
from functools import lru_cache
import html
import json
import os
from pathlib import Path
import sys
import time
from urllib import error, request
from urllib.parse import quote, unquote, urlsplit

from publisher.content import as_html, rewrite_images


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self):
        self.base = os.environ.get("PUBLISHER_URL", "").rstrip("/")
        url = urlsplit(self.base)
        self.token = os.environ.get("PUBLISHER_TOKEN")
        if (not self.token or not url.hostname or url.username or url.password or url.query or url.fragment
                or not (url.scheme == "https" or (url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost", "::1"}))):
            raise ValueError("configure PUBLISHER_URL (HTTPS or local HTTP) and PUBLISHER_TOKEN")
        self.opener = request.build_opener(NoRedirect())

    def call(self, path, data=None, key=None, binary=False):
        headers = {"Authorization": "Bearer " + self.token}
        if data is not None:
            if isinstance(data, bytes):
                headers["Content-Type"] = "application/octet-stream"
            else:
                headers["Content-Type"] = "application/json"
                data = json.dumps(data, ensure_ascii=False).encode()
        if key:
            headers["Idempotency-Key"] = key
        req = request.Request(self.base + path, data=data, headers=headers)
        try:
            with self.opener.open(req, timeout=60) as response:
                return response.read() if binary else json.load(response)
        except error.HTTPError as exc:
            try:
                reason = json.load(exc)["error"]
            except (ValueError, KeyError, TypeError):
                reason = exc.reason
            raise ValueError(f"HTTP {exc.code}: {reason}") from None

    def manifest(self, file):
        path = Path(file).resolve()
        doc = json.loads(path.read_text(encoding="utf8"))
        cache = {}
        for variant in doc["variants"].values():
            base = path.parent
            if "body_file" in variant:
                if "body" in variant:
                    raise ValueError("choose body or body_file")
                body_path = base / variant.pop("body_file")
                variant["body"] = body_path.read_text(encoding="utf8")
                base = body_path.parent
            def upload(src, directory=base):
                if src.startswith("asset_") and "/" not in src:
                    return src
                parsed = urlsplit(src)
                if parsed.scheme and parsed.scheme != "https":
                    raise ValueError("image must be a local path, asset ID or HTTPS URL")
                if parsed.scheme:
                    key = src
                else:
                    local = (directory / unquote(parsed.path)).resolve()
                    if parsed.netloc or not local.is_relative_to(directory.resolve()):
                        raise ValueError("local image must be inside the manuscript directory")
                    key = str(local)
                if key not in cache:
                    data = {"url": src} if parsed.scheme else Path(key).read_bytes()
                    cache[key] = self.call("/v1/assets", data)["asset_id"]
                return cache[key]
            if "cover_file" in variant:
                if "cover_asset_id" in variant:
                    raise ValueError("choose cover_file or cover_asset_id")
                variant["cover_asset_id"] = upload(variant.pop("cover_file"), path.parent)
            variant.setdefault("format", "markdown")
            if variant["format"] not in {"markdown", "html"}:
                raise ValueError("format must be markdown or html")
            variant["body"] = rewrite_images(as_html(variant), upload)
            variant["format"] = "html"
        return doc


def handoff(client, status, target, path):
    rows = [t for t in status["targets"] if t["id"] == target]
    package = rows[0]["receipt"].get("handoff") if rows else None
    if not package:
        raise ValueError("target has no prepared handoff")
    @lru_cache(maxsize=None)
    def embed(src):
        if src not in package["assets"].values() or not src.startswith("/v1/assets/"):
            raise ValueError("unknown handoff asset")
        data = client.call(src, binary=True)
        mime = "image/jpeg" if data.startswith(b"\xff\xd8") else "image/png" if data.startswith(b"\x89PNG") else "image/webp"
        return "data:" + mime + ";base64," + base64.b64encode(data).decode()
    body = rewrite_images(package["body_html"], embed)
    cover_src = embed(package["cover"]) if package.get("cover") else ""
    cover = f'<img alt="Cover" src="{cover_src}">' if cover_src else ""
    label = package.get("label") or package["newsletter"]
    heading = "" if "post_text" in package else f'<h1>{html.escape(package["title"])}</h1>'
    source = html.escape(package.get("source_url") or "", quote=True)
    source_label = source if "label" in package else "Original article"
    source_line = f'<p><a href="{source}">{source_label}</a></p>' if source else ""
    board = ""
    if "board" in package:
        board = f'<p>画板 · {html.escape(package["board"])}</p>'
        cover += f'<p><a href="{cover_src}" download="pin-cover">下载 Pin 图片</a></p>'
    editor = ""
    if package.get("editor_url"):
        url = html.escape(package["editor_url"], quote=True)
        caption = "打开微博分享页" if "post_text" in package else "打开知乎编辑器"
        if "board" in package:
            caption = "打开 Pinterest 编辑器"
        if "note_images" in package:
            caption = "打开小红书创作服务平台"
        if "edit_article_url" in package:
            caption = "打开已发原文"
        editor = f'<hr><p><a href="{url}">{caption}</a></p>'
    downloads = ""
    if "note_images" in package:
        links = []
        for i, src in enumerate(package["note_images"], 1):
            data = cover_src if src == package.get("cover") else embed(src)
            ext = data.partition(";")[0].split("/")[-1]
            links.append(f'<a href="{data}" download="{i:02d}.{ext}">下载第 {i} 张</a>')
        downloads = '<p>按此顺序上传：' + ' · '.join(links) + '</p>'
        if source:
            source_line = f'<p>编辑参考 · <a href="{source}">官网原文</a></p>'
    markup = ('<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" '
              'content="default-src \'none\'; img-src data:; style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'">'
              '<meta name="viewport" content="width=device-width, initial-scale=1">'
              f'<title>{html.escape(label)} · {html.escape(package["title"])}</title>'
              '<style>body{max-width:50rem;margin:2rem auto;padding:0 1rem;line-height:1.65}img{max-width:100%;height:auto}</style>'
              f'<p>{html.escape(package["publisher"])} · {html.escape(label)}</p>'
              f'{board}{cover}{heading}{body}{source_line}{downloads}{editor}')
    with Path(path).open("x", encoding="utf8") as output:
        output.write(markup)
    return {"file": str(Path(path).resolve()), "target": target}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="publisher")
    subs = parser.add_subparsers(dest="cmd", required=True)
    for cmd in ("channels", "preview", "submit", "status", "retry", "receipt", "handoff", "retry-notifications", "digest"):
        sub = subs.add_parser(cmd)
        sub.add_argument("--json", action="store_true", help="JSON output (default)")
        if cmd in {"preview", "submit"}:
            sub.add_argument("manifest")
        elif cmd == "digest":
            sub.add_argument("publications", nargs="+", help="one or more publication IDs to merge into one Feishu card")
            sub.add_argument("--title", help="optional Feishu card title")
            sub.add_argument("--route", action="append", dest="routes", help="optional target route name (repeatable)")
            sub.add_argument("--idempotency-key", help="optional deduplication key")
        elif cmd != "channels":
            sub.add_argument("publication")
        if cmd == "submit":
            sub.add_argument("--idempotency-key", required=True)
        if cmd in {"status", "submit"}:
            sub.add_argument("--wait", type=int, default=0, metavar="SECONDS")
        if cmd in {"retry", "receipt", "handoff"}:
            sub.add_argument("--target", required=True)
        if cmd == "receipt":
            sub.add_argument("--file", required=True, help="JSON receipt")
        if cmd == "handoff":
            sub.add_argument("--output", required=True, help="new HTML file with embedded images")
    args = parser.parse_args(argv)
    try:
        client = Client()
        cmd = args.cmd
        if cmd == "channels":
            result = client.call("/v1/channels")
        elif cmd == "digest":
            payload = {"publication_ids": args.publications}
            if args.title:
                payload["title"] = args.title
            if args.routes:
                payload["routes"] = args.routes
            result = client.call("/v1/notifications/digest", payload, args.idempotency_key)
        elif cmd in {"preview", "submit"}:
            doc = client.manifest(args.manifest)
            result = client.call("/v1/preview" if cmd == "preview" else "/v1/publications",
                                 doc, getattr(args, "idempotency_key", None))
        else:
            path = "/v1/publications/" + quote(args.publication, safe="")
            if cmd == "retry-notifications":
                result = client.call(path + "/notifications/retry", {})
            elif cmd in {"retry", "receipt"}:
                data = json.loads(Path(args.file).read_text()) if cmd == "receipt" else {}
                result = client.call(path + "/targets/" + quote(args.target, safe="") + "/" + cmd, data)
            elif cmd == "handoff":
                result = handoff(client, client.call(path), args.target, args.output)
            else:
                result = client.call(path)
        if getattr(args, "wait", 0) > 0:
            deadline = time.monotonic() + args.wait
            while True:
                result = client.call("/v1/publications/" + quote(result["publication_id"], safe=""))
                if not any(t["state"] in {"queued", "running", "processing"} for t in result["targets"]):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(2, remaining))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, KeyError, OSError, TypeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
