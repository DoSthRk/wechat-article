"""Outbox independent of channel execution. Feishu deduplicates the persisted UUID."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import time
from urllib.parse import parse_qs, urlsplit
import uuid
from types import SimpleNamespace

from publisher.store import Conflict, encode, fingerprint
from utils.feishu_messages import NotificationError, recipient, recipient_keys, send_card, send_notice
from utils.wechat_receipts import wechat_public_url

CST = timezone(timedelta(hours=8))

WECHAT_NAMES = {
    "aav": "AAV",
    "immune": "免疫客",
    "tarmart": "TarMart",
    "cgt": "CGT纵深",
    "genemedi": "GeneMedi",
}
BLOG_NAMES = {
    "genemedi": "GeneMedi 官网 Blog",
    "tarmart": "TarMart 官网 Blog",
}
LANG_NAMES = {
    "zh": "中文",
    "en": "英文",
    "ja": "日文",
    "ko": "韩文",
    "ru": "俄文",
    "fr": "法文",
}
CHANNEL_NAMES = {
    "linkedin": "LinkedIn Newsletter",
    "linkedin_post": "LinkedIn 公司主页短帖",
    "facebook": "Facebook 主页",
    "tumblr": "Tumblr 博客",
    "weibo": "微博",
    "xiaohongshu": "小红书",
    "zhihu": "知乎",
    "qiita": "Qiita（日本）",
    "pinterest": "Pinterest",
}


def channel_label(spec):
    channel = spec["channel"]
    account = spec["account"]
    lang = (spec.get("copy") or {}).get("lang", "")
    if channel == "wechat":
        return f"微信公众号 · {WECHAT_NAMES.get(account, account)}"
    if channel == "blog":
        site = BLOG_NAMES.get(account, f"{account} Blog")
        lang_text = LANG_NAMES.get(lang, lang)
        return f"{site}（{lang_text}）" if lang_text else site
    return CHANNEL_NAMES.get(channel, f"{channel}/{account}")


def state_label(spec, state):
    if state == "drafted":
        return "已存入草稿箱（未公开发布）"
    if state == "published":
        if spec["channel"] == "wechat" and spec.get("action") == "mass":
            return "已群发（公众号主页可见）"
        return "已公开发布"
    if state == "trial_created":
        return "已创建测试 Pin（仅内部可见）"
    if state == "awaiting_action":
        return "待人工发布"
    if state == "failed":
        return "发布失败"
    if state == "uncertain":
        return "结果待核对"
    if state == "blocked":
        return "等待前置渠道完成"
    return state


def _display_title(spec):
    title = (spec.get("copy") or {}).get("title") or "未命名文章"
    articles = spec.get("articles") or []
    if len(articles) > 1:
        return f"{title}（多图文共 {len(articles)} 篇）"
    return title


def format_notice(entries, *, now=None):
    ts = datetime.fromtimestamp(time.time() if now is None else now, tz=CST).strftime("%Y-%m-%d %H:%M")
    all_draft = bool(entries) and all(state == "drafted" for _, _, state, _, _, _ in entries)
    header = "【内容发布通知（草稿箱）】" if all_draft else "【内容发布通知】"
    lines = [header, f"时间：{ts}（北京时间）", ""]
    for spec, _name, state, url, source_url, error in entries:
        label = channel_label(spec)
        if state == "drafted":
            label += "（草稿箱）"
        title = _display_title(spec)
        lines.append(f"• 渠道：{label}")
        lines.append(f"  标题：{title}")
        lines.append(f"  状态：{state_label(spec, state)}")
        if url:
            link_label = "公众号链接" if spec["channel"] == "wechat" else "链接"
            lines.append(f"  {link_label}：{url}")
        elif state == "drafted" and spec["channel"] == "wechat":
            lines.append("  说明：已推送至公众号后台草稿箱，请确认后发布")
        elif state == "published" and spec["channel"] == "wechat" and spec.get("action") == "mass":
            lines.append("  说明：已群发至公众号主页（微信群发接口不返回单篇链接，请在公众号主页查看）")
        if source_url and source_url != url and state == "awaiting_action":
            lines.append(f"  参考原文：{source_url}")
        if error:
            lines.append(f"  原因：{error}")
        lines.append("")
    return "\n".join(lines).rstrip()


def load_routes():
    raw = os.getenv("PUBLISHER_NOTIFY_ROUTES", "").strip()
    if not raw:
        return None
    data = json.loads(Path(raw).read_text(encoding="utf8"))
    if not isinstance(data, dict) or not isinstance(data.get("routes"), list):
        raise ValueError("PUBLISHER_NOTIFY_ROUTES must contain a routes list")
    return data


def auto_notify_enabled():
    cfg = load_routes()
    return bool(cfg and cfg.get("auto_notify"))


def _matches_rule(spec, rule):
    channel = rule.get("channel", "*")
    account = rule.get("account", "*")
    prefix = rule.get("content_id_prefix", "")
    if channel != "*" and spec["channel"] != channel:
        return False
    if account != "*" and spec["account"] != account:
        return False
    if prefix and not str(spec.get("content_id") or "").startswith(prefix):
        return False
    return True


def _resolve_recipient(key):
    cfg = load_routes()
    if cfg:
        for route in cfg["routes"]:
            if route["name"] == key:
                kind = route["recipient_type"]
                if kind in {"self", "primary"}:
                    return recipient(kind)
                target_id = str(route.get("recipient_id") or "").strip()
                if not target_id or kind not in {"open_id", "chat_id", "email"}:
                    raise NotificationError(f"通知路由 {key} 收件人配置无效")
                return target_id, kind
    return recipient(key)


def schedule(store):
    cfg = load_routes()
    with store.db() as db:
        pubs = db.execute("SELECT id FROM publications WHERE notify=1 AND dirty=1").fetchall()
    for pub, in pubs:
        # Clear first so any concurrent receipt change marks this publication dirty again.
        with store.db(True) as db:
            db.execute("UPDATE publications SET dirty=0 WHERE id=?", (pub,))
            # Read the target snapshot in the same transaction as the outbox insert.
            rows = db.execute("""SELECT m.name,d.state,d.spec,d.checkpoint,d.error,s.state AS source_state,
                s.checkpoint AS source_cp
                FROM members m JOIN deliveries d ON m.delivery=d.id
                LEFT JOIN deliveries s ON d.dependency=s.id WHERE m.pub=? ORDER BY m.name""", (pub,)).fetchall()
            items = []
            for row in rows:
                state = row["state"]
                if state == "queued" and row["source_state"] in {"uncertain", "failed"}:
                    state = "blocked"
                if state in {"queued", "running", "processing"}:
                    break
                spec, cp = json.loads(row["spec"]), json.loads(row["checkpoint"])
                src_cp = json.loads(row["source_cp"] or "{}")
                url = cp.get("url") or ""
                source_url = cp.get("source_url") or spec.get("source_url") or src_cp.get("url") or ""
                error = row["error"] or ""
                items.append((spec, row["name"], state, url, source_url, error))
            else:
                if cfg:
                    for route in cfg["routes"]:
                        rules = route.get("match") or []
                        matched = [
                            item for item in items
                            if any(_matches_rule(item[0], rule) for rule in rules)
                        ]
                        if not matched:
                            continue
                        stage = fingerprint([(s["copy"]["title"], n, st, u or err) for s, n, st, u, _, err in matched])
                        message = format_notice(matched)
                        db.execute("""INSERT OR IGNORE INTO notices(pub,stage,recipient,uuid,status,text)
                                      VALUES (?,?,?,?,'pending',?)""",
                                   (pub, stage, route["name"], str(uuid.uuid4()), message))
                else:
                    stage = fingerprint([(s["copy"]["title"], n, st, u or err) for s, n, st, u, _, err in items])
                    message = format_notice(items)
                    for key in recipient_keys():
                        db.execute("""INSERT OR IGNORE INTO notices(pub,stage,recipient,uuid,status,text)
                                      VALUES (?,?,?,?,'pending',?)""", (pub, stage, key, str(uuid.uuid4()), message))


def deliver_notices(store):
    schedule(store)
    with store.db() as db:
        rows = db.execute("SELECT * FROM notices WHERE status IN ('sending','pending') AND due<=? ORDER BY rowid LIMIT 10",
                          (time.time(),)).fetchall()
    for row in rows:
        now = time.time()
        first = row["first_attempt"] or now
        with store.db(True) as db:
            db.execute("UPDATE notices SET first_attempt=?,attempts=attempts+1,status='sending' WHERE uuid=?", (first, row["uuid"]))
        if now - first > 3300:
            state, receipt = "uncertain", "Feishu deduplication window elapsed"
        else:
            try:
                address, kind = _resolve_recipient(row["recipient"])
                receipt = send_notice(SimpleNamespace(recipient_id=address, recipient_type=kind,
                                                      delivery_uuid=row["uuid"]), row["text"])
                state = "sent"
            except NotificationError as exc:
                receipt = str(exc)
                if exc.retryable:
                    state = "pending" if row["attempts"] < 4 else "uncertain"
                else:
                    state = "failed"
        with store.db(True) as db:
            db.execute("UPDATE notices SET status=?,receipt=?,due=? WHERE uuid=?",
                       (state, receipt, now + 60, row["uuid"]))


def retry(store, pub):
    with store.db(True) as db:
        if not db.execute("SELECT 1 FROM publications WHERE id=?", (pub,)).fetchone():
            raise KeyError(pub)
        updated = db.execute("""UPDATE notices SET status='pending',due=0,attempts=0,first_attempt=NULL
                               WHERE pub=? AND status='failed'""", (pub,))
        if not updated.rowcount:
            raise Conflict("no definitively failed notifications")


def _state_badge(spec, state):
    if state == "published":
        return "✅ " + state_label(spec, state)
    if state == "drafted":
        return "📝 " + state_label(spec, state)
    if state in {"awaiting_action", "trial_created", "processing", "queued", "running"}:
        return "⏳ " + state_label(spec, state)
    return "❌ " + state_label(spec, state)


def build_digest_card(entries, *, title=None, now=None):
    ts = datetime.fromtimestamp(time.time() if now is None else now, tz=CST).strftime("%Y-%m-%d %H:%M")
    all_draft = bool(entries) and all(st == "drafted" for _, _, st, _, _, _ in entries)
    has_failure = any(st in {"failed", "uncertain", "blocked"} for _, _, st, _, _, _ in entries)
    has_pending = any(st in {"drafted", "awaiting_action", "processing", "queued", "running", "trial_created"}
                      for _, _, st, _, _, _ in entries)
    template = "orange" if has_failure else ("blue" if has_pending else "green")
    default_title = "多渠道发布汇总（草稿箱）" if all_draft else "多渠道发布汇总"
    card_title = (title or default_title).strip()
    elements = [
        {"tag": "markdown", "content": f"**发布时间**：{ts}（北京时间） · 共 **{len(entries)}** 个渠道"},
        {"tag": "hr"},
    ]
    for spec, _name, state, url, source_url, error in entries:
        label = channel_label(spec)
        if state == "drafted":
            label += "（草稿箱）"
        article_title = _display_title(spec)
        lines = [
            f"**{label}**  |  {_state_badge(spec, state)}",
            f"标题：{article_title}",
        ]
        if url:
            link_label = "公众号链接" if spec["channel"] == "wechat" else "链接"
            lines.append(f"{link_label}：{url}")
        elif state == "drafted" and spec["channel"] == "wechat":
            lines.append("说明：已推送至公众号后台草稿箱，请确认后发布")
        elif state == "published" and spec["channel"] == "wechat" and spec.get("action") == "mass":
            lines.append("说明：已群发至公众号主页（可在公众号主页查看）")
        if source_url and source_url != url and state == "awaiting_action":
            lines.append(f"参考原文：[打开原文]({source_url})")
        if error:
            lines.append(f"原因：{error}")
        elements.append({"tag": "markdown", "content": "\n".join(lines)})
    published_n = sum(1 for _, _, st, _, _, _ in entries if st == "published")
    draft_n = sum(1 for _, _, st, _, _, _ in entries if st == "drafted")
    other_n = len(entries) - published_n - draft_n
    summary_parts = []
    if published_n:
        summary_parts.append(f"已发布 {published_n}")
    if draft_n:
        summary_parts.append(f"草稿箱 {draft_n}")
    if other_n:
        summary_parts.append(f"其他/待处理 {other_n}")
    elements.append({"tag": "hr"})
    elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": "汇总：" + " · ".join(summary_parts)}]})
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": card_title}, "template": template},
        "elements": elements,
    }


def format_digest_text(entries, *, title=None, now=None):
    ts = datetime.fromtimestamp(time.time() if now is None else now, tz=CST).strftime("%Y-%m-%d %H:%M")
    # Put WeChat items with a public URL first so Feishu auto-expands the rich WeChat preview card.
    ordered = sorted(entries, key=lambda item: 0 if (item[0]["channel"] == "wechat" and item[3]) else 1)
    all_draft = bool(ordered) and all(st == "drafted" for _, _, st, _, _, _ in ordered)
    default_title = "【多渠道发布汇总（草稿箱）】" if all_draft else "【多渠道发布汇总】"
    header = f"【{title.strip()}】" if (title and title.strip()) else default_title
    lines = [header, f"时间：{ts}（北京时间） · 共 {len(ordered)} 个渠道", ""]
    for spec, _name, state, url, source_url, error in ordered:
        label = channel_label(spec)
        if state == "drafted":
            label += "（草稿箱）"
        article_title = _display_title(spec)
        lines.append(f"• {label} | {_state_badge(spec, state)}")
        lines.append(f"  标题：{article_title}")
        if url:
            link_label = "公众号链接" if spec["channel"] == "wechat" else "链接"
            lines.append(f"  {link_label}：{url}")
        elif state == "drafted" and spec["channel"] == "wechat":
            lines.append("  说明：已推送至公众号后台草稿箱，请确认后发布")
        elif state == "published" and spec["channel"] == "wechat" and spec.get("action") == "mass":
            lines.append("  说明：已群发至公众号主页（请在公众号主页查看）")
        if source_url and source_url != url and state == "awaiting_action":
            lines.append(f"  参考原文：{source_url}")
        if error:
            lines.append(f"  原因：{error}")
        lines.append("")
    published_n = sum(1 for _, _, st, _, _, _ in entries if st == "published")
    draft_n = sum(1 for _, _, st, _, _, _ in entries if st == "drafted")
    other_n = len(entries) - published_n - draft_n
    summary_parts = []
    if published_n:
        summary_parts.append(f"已发布 {published_n}")
    if draft_n:
        summary_parts.append(f"草稿箱 {draft_n}")
    if other_n:
        summary_parts.append(f"其他/待处理 {other_n}")
    lines.append("汇总：" + " · ".join(summary_parts))
    return "\n".join(lines).rstrip()


def _lookup_wechat_url(store, spec, cp):
    """Best-effort backfill of a missing WeChat article URL via WeChat APIs."""
    from utils.wechat_client import WeChatClient

    account = spec["account"]
    prefix = "WECHAT_" + account.upper()
    app_id = os.getenv(prefix + "_APP_ID", "").strip()
    secret = os.getenv(prefix + "_APP_SECRET", "").strip()
    if not app_id or not secret:
        return ""
    cache = os.getenv("PUBLISHER_WECHAT_TOKEN_DIR") or store.root
    client = WeChatClient(
        account=account,
        app_id=app_id,
        app_secret=secret,
        token_cache_path=str(Path(cache) / f"wechat_token_{account}.json"),
    )
    article_id = str(cp.get("article_id") or "").strip()
    publish_id = str(cp.get("publish_id") or "").strip()
    expected_title = ((spec.get("copy") or {}).get("title") or "").strip()

    # 1. If publish_id came from freepublish, check publication_status directly.
    if publish_id and spec.get("action") == "publish":
        try:
            st = client.publication_status(publish_id)
            items = (st.get("article_detail") or {}).get("item") or []
            if items and items[0].get("article_url"):
                return wechat_public_url(items[0]["article_url"])
        except Exception:
            pass

    # 2. If article_id is a freepublish article_id (non-numeric), query getarticle directly.
    if article_id and not article_id.isdigit():
        try:
            res = client.published_article(article_id)
            items = res.get("news_item") or []
            if items and items[0].get("url"):
                return wechat_public_url(items[0]["url"])
        except Exception:
            pass

    # 3. Scan recent published items (freepublish/batchget) matching mid == article_id or exact title.
    try:
        res = client._public_post("batchget", {"offset": 0, "count": 20, "no_content": 1})
        for entry in res.get("item") or []:
            for news in (entry.get("content") or {}).get("news_item") or []:
                candidate = (news.get("url") or "").strip()
                if not candidate:
                    continue
                mids = parse_qs(urlsplit(candidate).query).get("mid") or []
                if article_id and article_id in mids:
                    return wechat_public_url(candidate)
                if expected_title and (news.get("title") or "").strip() == expected_title:
                    return wechat_public_url(candidate)
    except Exception:
        pass
    return ""


def _collect_entries(store, publication_ids):
    entries = []
    seen_deliveries = set()
    backfilled = []
    with store.db() as db:
        for pub in publication_ids:
            if not db.execute("SELECT 1 FROM publications WHERE id=?", (pub,)).fetchone():
                raise KeyError(pub)
            rows = db.execute("""SELECT m.name,d.id AS delivery_id,d.state,d.spec,d.checkpoint,d.error,
                s.state AS source_state,s.checkpoint AS source_cp
                FROM members m JOIN deliveries d ON m.delivery=d.id
                LEFT JOIN deliveries s ON d.dependency=s.id
                WHERE m.pub=? ORDER BY d.id""", (pub,)).fetchall()
            for row in rows:
                if row["delivery_id"] in seen_deliveries:
                    continue
                seen_deliveries.add(row["delivery_id"])
                state = row["state"]
                if state == "queued" and row["source_state"] in {"uncertain", "failed"}:
                    state = "blocked"
                spec, cp = json.loads(row["spec"]), json.loads(row["checkpoint"])
                src_cp = json.loads(row["source_cp"] or "{}")
                url = cp.get("url") or ""
                if (not url and spec["channel"] == "wechat" and state == "published"
                        and (cp.get("article_id") or cp.get("publish_id"))):
                    found = _lookup_wechat_url(store, spec, cp)
                    if found:
                        url = found
                        cp["url"] = found
                        backfilled.append((row["delivery_id"], cp))
                source_url = cp.get("source_url") or spec.get("source_url") or src_cp.get("url") or ""
                error = row["error"] or ""
                entries.append((spec, row["name"], state, url, source_url, error))
    if backfilled:
        with store.db(True) as db:
            for delivery_id, cp in backfilled:
                db.execute("UPDATE deliveries SET checkpoint=? WHERE id=?", (encode(cp), delivery_id))
    return entries


def send_digest(store, publication_ids, *, title=None, routes=None, idempotency_key=None):
    unique_pubs = list(dict.fromkeys(publication_ids))
    if not unique_pubs or len(unique_pubs) > 64:
        raise ValueError("provide between 1 and 64 publication_ids")
    entries = _collect_entries(store, unique_pubs)
    if not entries:
        raise ValueError("no targets found for the supplied publication_ids")
    cfg = load_routes()
    deliveries = []
    if cfg:
        selected = cfg["routes"]
        if routes is not None:
            wanted = set(routes)
            known = {r["name"] for r in cfg["routes"]}
            unknown = wanted - known
            if unknown:
                raise ValueError(f"unknown notification routes: {', '.join(sorted(unknown))}")
            selected = [r for r in cfg["routes"] if r["name"] in wanted]
        for route in selected:
            rules = route.get("match") or []
            matched = [item for item in entries if any(_matches_rule(item[0], rule) for rule in rules)]
            if matched:
                deliveries.append((route["name"], matched))
    else:
        keys = list(routes) if routes is not None else recipient_keys()
        for key in keys:
            deliveries.append((key, entries))

    results = []
    for key, matched in deliveries:
        text = format_digest_text(matched, title=title)
        address, kind = _resolve_recipient(key)
        dedupe_seed = idempotency_key or fingerprint([unique_pubs, key, [(s["copy"]["title"], n, st, u) for s, n, st, u, _, _ in matched]])
        delivery_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"gm-digest:{key}:{dedupe_seed}"))
        try:
            message_id = send_notice(SimpleNamespace(recipient_id=address, recipient_type=kind, delivery_uuid=delivery_uuid), text)
            results.append({"recipient": key, "status": "sent", "message_id": message_id, "target_count": len(matched)})
        except NotificationError as exc:
            results.append({"recipient": key, "status": "failed", "error": str(exc), "target_count": len(matched)})
    return {"publication_ids": unique_pubs, "deliveries": results}
