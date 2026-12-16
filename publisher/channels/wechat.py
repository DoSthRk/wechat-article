import hashlib
import os
from pathlib import Path
import time

from utils.wechat_client import WeChatAPIError, WeChatClient
from utils.wechat_receipts import verify_wechat, wechat_public_url


def verify(expected, data):
    expected_list = expected if isinstance(expected, list) else [expected]
    items = data.get("news_item") or []
    if len(items) != len(expected_list):
        raise ValueError(f"WeChat readback returned {len(items)} articles, expected {len(expected_list)}")
    for exp, actual in zip(expected_list, items):
        verify_wechat(exp, actual)
        for field in ("author", "digest"):
            if exp[field] and actual.get(field) != exp[field]:
                raise ValueError(f"WeChat {field} differs on readback")
        if (actual.get("content_source_url") or "") != exp["content_source_url"]:
            raise ValueError("WeChat source URL differs on readback")


def _saved_payloads(cp):
    if "payloads" in cp:
        return cp["payloads"]
    if "payload" in cp:
        return [cp["payload"]]
    return None


def _previous_count(previous):
    if previous.get("article_count"):
        return int(previous["article_count"])
    saved = _saved_payloads(previous)
    return len(saved) if saved else 1


def execute(job):
    account = job.spec["account"]
    prefix = "WECHAT_" + account.upper()
    app_id, secret = os.getenv(prefix + "_APP_ID"), os.getenv(prefix + "_APP_SECRET")
    if not app_id or not secret:
        raise ValueError(f"configure credentials for WeChat account {account}")
    cache = os.getenv("PUBLISHER_WECHAT_TOKEN_DIR") or job.store.root
    client = WeChatClient(account=account, app_id=app_id, app_secret=secret,
                          token_cache_path=str(Path(cache) / f"wechat_token_{account}.json"))
    cp = job.cp
    payloads = _saved_payloads(cp)
    if payloads is None:
        def body_image(asset):
            return job.asset("image", asset, client.upload_image)
        if job.spec.get("articles"):
            entries = job.spec["articles"]
            payloads = []
            for entry in entries:
                art_copy = entry["copy"]
                art_source = entry.get("source_url") or (job.source if entry.get("source_url_from") else "") or ""
                payloads.append(dict(
                    title=art_copy["title"],
                    author=art_copy.get("author", ""),
                    digest=art_copy.get("digest", ""),
                    content=job.article_html(art_copy, body_image),
                    content_source_url=art_source,
                    thumb_media_id=job.asset("cover", art_copy["cover_asset_id"], client.add_permanent_material),
                    need_open_comment=0,
                    only_fans_can_comment=0,
                ))
        else:
            copy = job.copy
            payloads = [dict(
                title=copy["title"],
                author=copy.get("author", ""),
                digest=copy.get("digest", ""),
                content=job.html(body_image),
                content_source_url=job.source or "",
                thumb_media_id=job.asset("cover", copy["cover_asset_id"], client.add_permanent_material),
                need_open_comment=0,
                only_fans_can_comment=0,
            )]
        cp["payloads"] = payloads
        cp["article_count"] = len(payloads)
    if not cp.get("phase"):
        media = job.previous.get("media_id")
        if media:
            cp["media_id"] = media
        if not (media and job.promoting_draft):
            job.mark("draft_intent")
            try:
                if media and len(payloads) == _previous_count(job.previous):
                    for idx, item in enumerate(payloads):
                        client.update_draft(media, idx, item)
                else:
                    media = client.create_draft(payloads)
            except WeChatAPIError as exc:
                if exc.errcode:
                    cp.pop("phase", None)
                raise
        job.mark("draft_saved", media_id=media, article_count=len(payloads))
    if cp["phase"] == "draft_saved":
        verify(payloads, client.get_draft(cp["media_id"]))
        if job.spec["action"] == "draft":
            return "drafted"
        if job.spec["action"] == "mass":
            client_msg_id = cp.get("client_msg_id")
            if not client_msg_id or len(client_msg_id) > 32:
                client_msg_id = hashlib.sha256(f"{job.id}:{cp['media_id']}".encode("utf8")).hexdigest()[:32]
            job.mark("mass_intent", client_msg_id=client_msg_id)
            try:
                result = client.send_mass_all(cp["media_id"], client_msg_id=client_msg_id)
            except WeChatAPIError as exc:
                if exc.errcode:
                    cp["phase"] = "draft_saved"
                raise
            fields = {"publish_id": result["msg_id"], "mass_submitted_at": time.time()}
            if result.get("msg_data_id"):
                fields["article_id"] = result["msg_data_id"]
            job.mark("mass_submitted", **fields)
        else:
            job.mark("submit_intent")
            try:
                publish_id = client.submit_publication(cp["media_id"])
            except WeChatAPIError as exc:
                if exc.errcode:
                    cp["phase"] = "draft_saved"
                raise
            job.mark("submitted", publish_id=publish_id)
    if job.spec["action"] == "mass":
        if cp.get("url"):
            return "published"
        status = client.mass_status(cp["publish_id"])
        msg_status = str(status.get("msg_status") or "").strip()
        if msg_status == "SEND_SUCCESS":
            wait_cb = bool(os.getenv("WECHAT_CALLBACK_TOKEN", "").strip())
            submitted_at = float(cp.get("mass_submitted_at") or 0)
            if wait_cb and submitted_at and time.time() - submitted_at < 90:
                return "processing"
            return "published"
        if msg_status in {"", "SENDING"}:
            return "processing"
        raise ValueError(f"WeChat mass send status {msg_status}")
    status = client.publication_status(cp["publish_id"])
    code = status.get("publish_status")
    if code == 1:
        return "processing"
    if code != 0:
        if code in {2, 3, 4}:
            cp.update(phase="draft_saved", rejected_publish_id=cp.pop("publish_id"))
        raise ValueError(f"WeChat publication status {code}")
    article_id = status.get("article_id")
    if not article_id:
        raise ValueError("missing published article ID")
    cp["article_id"] = str(article_id)
    items = (status.get("article_detail") or {}).get("item") or []
    urls = [wechat_public_url(item.get("article_url")) for item in items] if items else [wechat_public_url("")]
    verify(payloads, client.published_article(cp["article_id"]))
    cp["url"] = urls[0]
    if len(urls) > 1:
        cp["article_urls"] = urls
    return "published"
