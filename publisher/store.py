"""Durable target identities, checkpoints, and per-request views of shared deliveries."""
from contextlib import contextmanager
import hashlib
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path

from publisher.contract import NEWSLETTER, fields, https, prepare, string


class Conflict(ValueError):
    pass


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fingerprint(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def check_assisted_receipt(channel, receipt):
    allowed = "url verified_by newsletter" if channel == "linkedin" else "url verified_by"
    if channel == "xiaohongshu":
        allowed += " account_id"
    fields(receipt, allowed, f"{channel} receipt")
    string(receipt, "verified_by")
    url = https(string(receipt, "url", 2048))
    host = url.netloc.lower()
    if channel == "linkedin":
        valid = (host in {"www.linkedin.com", "linkedin.com"} and re.fullmatch(r"/pulse/[^/]+/?", url.path)
                 and receipt.get("newsletter") == NEWSLETTER)
    elif channel == "weibo":
        valid = ((host in {"weibo.com", "www.weibo.com"} and re.fullmatch(r"/[0-9]+/[A-Za-z0-9]+/?", url.path))
                 or (host == "m.weibo.cn" and re.fullmatch(r"/(?:detail|status)/[0-9]+/?", url.path)))
    elif channel == "xiaohongshu":
        string(receipt, "account_id")
        valid = host in {"www.xiaohongshu.com", "xiaohongshu.com"} and re.fullmatch(r"/(?:explore|discovery/item)/[0-9a-fA-F]{24}/?", url.path)
    elif channel == "pinterest":
        valid = host in {"www.pinterest.com", "pinterest.com"} and re.fullmatch(r"/pin/[0-9]+/?", url.path)
    else:
        valid = host == "zhuanlan.zhihu.com" and re.fullmatch(r"/p/[0-9]+/?", url.path)
    if not valid:
        raise ValueError(f"supply the verified native {channel} publication URL and required fields")


SCHEMA = """
CREATE TABLE IF NOT EXISTS publications (
    id TEXT PRIMARY KEY, digest TEXT UNIQUE, notify INTEGER NOT NULL, dirty INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS request_keys (
    key TEXT PRIMARY KEY, pub TEXT NOT NULL REFERENCES publications(id));
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY, object TEXT NOT NULL, revision TEXT NOT NULL, action TEXT NOT NULL,
    spec TEXT NOT NULL, dependency INTEGER REFERENCES deliveries(id),
    state TEXT NOT NULL DEFAULT 'queued', checkpoint TEXT NOT NULL DEFAULT '{}',
    error TEXT, due REAL NOT NULL DEFAULT 0, UNIQUE(object,revision,action));
CREATE INDEX IF NOT EXISTS ready ON deliveries(state,due);
CREATE TABLE IF NOT EXISTS members (
    pub TEXT REFERENCES publications(id), name TEXT NOT NULL, delivery INTEGER REFERENCES deliveries(id),
    PRIMARY KEY(pub,name));
CREATE TABLE IF NOT EXISTS assets_remote (
    channel TEXT, account TEXT, kind TEXT, asset TEXT, remote TEXT NOT NULL,
    PRIMARY KEY(channel,account,kind,asset));
CREATE TABLE IF NOT EXISTS notices (
    pub TEXT REFERENCES publications(id), stage TEXT, recipient TEXT, uuid TEXT NOT NULL,
    status TEXT NOT NULL, first_attempt REAL, attempts INTEGER DEFAULT 0,
    due REAL DEFAULT 0, receipt TEXT, text TEXT NOT NULL, PRIMARY KEY(pub,stage,recipient));
"""
ACTIVE = {"queued", "running", "processing", "uncertain", "awaiting_action"}


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def db(self, write=False):
        conn = sqlite3.connect(self.root / "publisher.sqlite3", timeout=20, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE" if write else "PRAGMA busy_timeout=20000")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def submit(self, doc, key):
        digest = fingerprint(doc)
        with self.db(True) as db:
            old = db.execute("SELECT p.* FROM request_keys k JOIN publications p ON k.pub=p.id WHERE k.key=?", (key,)).fetchone()
            if old and old["digest"] != digest:
                raise Conflict("Idempotency-Key is already bound to another payload")
            pub = db.execute("SELECT id FROM publications WHERE digest=?", (digest,)).fetchone()
            if pub:
                db.execute("INSERT OR IGNORE INTO request_keys VALUES (?,?)", (key, pub["id"]))
                return pub["id"]
            plan = prepare(doc, self.root)
            pub_id = "pub_" + uuid.uuid4().hex
            from publisher.notices import auto_notify_enabled
            notify_flag = bool(doc.get("notify")) or auto_notify_enabled()
            db.execute("INSERT INTO publications(id,digest,notify) VALUES (?,?,?)", (pub_id, digest, notify_flag))
            db.execute("INSERT INTO request_keys VALUES (?,?)", (key, pub_id))
            ids = {}
            for name, spec, dependency in plan:
                dep = ids[dependency] if dependency else None
                ids[name] = self._delivery(db, spec, dep)
                db.execute("INSERT INTO members VALUES (?,?,?)", (pub_id, name, ids[name]))
            return pub_id

    def _delivery(self, db, spec, dep):
        channel = spec["channel"]
        obj = encode([spec["content_id"], channel, spec["account"], spec["copy"]["lang"]])
        revision, action = spec["revision"], spec["action"]
        frozen = encode(spec)
        old = db.execute("SELECT * FROM deliveries WHERE object=? AND revision=? AND action=?",
                         (obj, revision, action)).fetchone()
        if old:
            if old["spec"] != frozen or old["dependency"] != dep:
                raise Conflict("target already bound to different content or options; use a new revision")
            return old["id"]
        previous = db.execute("SELECT * FROM deliveries WHERE object=? ORDER BY id DESC LIMIT 1", (obj,)).fetchone()
        if previous:
            checkpoint = json.loads(previous["checkpoint"])
            if channel == "xiaohongshu" and json.loads(previous["spec"])["creator_account_id"] != spec["creator_account_id"]:
                raise Conflict("previous note belongs to a different Xiaohongshu account")
            reusable_draft = checkpoint.get("phase") == "draft_saved" and checkpoint.get("media_id")
            if previous["state"] in ACTIVE or (previous["state"] == "failed" and checkpoint.get("phase") and not reusable_draft):
                raise Conflict("previous delivery must be resolved first")
            if revision == previous["revision"]:
                before = json.loads(previous["spec"])
                if (before["copy"] != spec["copy"] or before.get("articles") != spec.get("articles")
                        or before.get("source_url") != spec.get("source_url") or previous["dependency"] != dep):
                    raise Conflict("content or source changed within revision")
            elif db.execute("SELECT 1 FROM deliveries WHERE object=? AND revision=?", (obj, revision)).fetchone():
                raise Conflict("revision superseded")
            published = db.execute("SELECT 1 FROM deliveries WHERE object=? AND state='published'", (obj,)).fetchone()
            if published and channel == "facebook":
                raise Conflict("revision of a published Facebook post is not supported")
            if published and channel == "linkedin_post":
                raise Conflict("revision of a published LinkedIn post is not supported")
            if published and channel == "weibo" and spec.get("weibo_api"):
                raise Conflict("revision of a published Weibo API post is not supported")
            if channel == "pinterest" and spec.get("pinterest_access") and db.execute(
                    "SELECT 1 FROM deliveries WHERE object=? AND (state='published' OR (state='trial_created' AND action=?))",
                    (obj, action)).fetchone():
                raise Conflict("revision of an existing API-created Pinterest Pin is not supported")
            if published and (channel == "wechat" or action == "draft"):
                raise Conflict("cannot change a public article to a draft or revise a published WeChat article")
            if previous["state"] == "failed":
                blocked = db.execute("SELECT id FROM deliveries WHERE dependency=? AND state='queued'",
                                     (previous["id"],)).fetchall()
                for row in blocked:
                    db.execute("UPDATE deliveries SET state='superseded',error='source revision superseded' WHERE id=?", (row["id"],))
                    self.dirty(db, row["id"])
        return db.execute("INSERT INTO deliveries(object,revision,action,spec,dependency) VALUES (?,?,?,?,?)",
                          (obj, revision, action, frozen, dep)).lastrowid

    def status(self, pub):
        with self.db() as db:
            if not db.execute("SELECT 1 FROM publications WHERE id=?", (pub,)).fetchone():
                raise KeyError(pub)
            rows = db.execute("""SELECT m.name,d.*,s.state AS source_state,
                EXISTS(SELECT 1 FROM deliveries newer WHERE newer.object=d.object AND newer.id>d.id) AS superseded FROM members m
                JOIN deliveries d ON d.id=m.delivery LEFT JOIN deliveries s ON s.id=d.dependency
                WHERE m.pub=? ORDER BY d.id""", (pub,)).fetchall()
            notices = [dict(row) for row in db.execute(
                "SELECT recipient,status,receipt FROM notices WHERE pub=? ORDER BY rowid", (pub,))]
        targets = []
        for row in rows:
            spec, cp = json.loads(row["spec"]), json.loads(row["checkpoint"])
            state = row["state"]
            if state == "queued" and row["source_state"] in {"uncertain", "failed"}:
                state = "blocked"
            next_action = {"awaiting_action": "publish_in_editor_and_record_receipt",
                           "uncertain": "reconcile_provider_receipt", "failed": "retry_target",
                           "blocked": "resolve_source_target", "processing": "poll_status"}.get(state)
            retryable = state == "failed" and not row["superseded"]
            if state == "failed" and row["superseded"]:
                next_action = "view_newer_revision"
            receipt = {k: cp[k] for k in ("uuid", "media_id", "publish_id", "article_id", "article_count",
                                          "url", "article_urls", "handoff", "verification", "source_url") if k in cp}
            targets.append(dict(id=row["name"], channel=spec["channel"], account=spec["account"],
                                lang=spec["copy"]["lang"], action=spec["action"], state=state,
                                retryable=retryable, next_action=next_action, receipt=receipt,
                                error=row["error"]))
        return dict(publication_id=pub, targets=targets, notifications=notices)

    def ready(self):
        with self.db(True) as db:
            row = db.execute("""SELECT d.*,s.checkpoint AS source_cp FROM deliveries d
                LEFT JOIN deliveries s ON s.id=d.dependency
                WHERE d.state IN ('queued','running','processing') AND d.due<=?
                AND (d.dependency IS NULL OR s.state='published') ORDER BY d.due,d.id LIMIT 1""", (time.time(),)).fetchone()
            if not row:
                return None
            db.execute("UPDATE deliveries SET state='running' WHERE id=?", (row["id"],))
            previous = db.execute("""SELECT revision,checkpoint FROM deliveries WHERE object=? AND id<?
                AND (state IN ('drafted','published') OR (state='failed' AND json_extract(checkpoint,'$.phase')='draft_saved'))
                ORDER BY id DESC LIMIT 1""", (row["object"], row["id"])).fetchone()
            return dict(id=row["id"], spec=json.loads(row["spec"]), cp=json.loads(row["checkpoint"]),
                        previous=json.loads(previous["checkpoint"]) if previous else {},
                        previous_revision=previous["revision"] if previous else None,
                        source=json.loads(row["source_cp"] or "{}").get("url"))

    def save(self, delivery, cp, state="running", error=None, delay=0):
        with self.db(True) as db:
            db.execute("UPDATE deliveries SET checkpoint=?,state=?,error=?,due=? WHERE id=?",
                       (encode(cp), state, error, time.time() + delay, delivery))
            self.dirty(db, delivery)

    @staticmethod
    def dirty(db, delivery):
        db.execute("UPDATE publications SET dirty=1 WHERE notify=1 AND id IN (SELECT pub FROM members WHERE delivery=?)", (delivery,))

    def remote_asset(self, channel, account, kind, asset, upload):
        key = (channel, account, kind, asset)
        with self.db() as db:
            saved = db.execute("SELECT remote FROM assets_remote WHERE channel=? AND account=? AND kind=? AND asset=?", key).fetchone()
        if saved:
            return saved[0]
        remote = upload()
        if not remote:
            raise ValueError("platform did not return an asset receipt")
        with self.db(True) as db:
            db.execute("INSERT OR REPLACE INTO assets_remote VALUES (?,?,?,?,?)", (*key, remote))
        return remote

    def change(self, pub, target, receipt=None):
        with self.db(True) as db:
            row = db.execute("""SELECT d.* FROM members m JOIN deliveries d ON m.delivery=d.id
                                WHERE m.pub=? AND m.name=?""", (pub, target)).fetchone()
            if not row:
                raise KeyError(target)
            if db.execute("SELECT 1 FROM deliveries WHERE object=? AND id>?", (row["object"], row["id"])).fetchone():
                raise Conflict("target has been superseded")
            state = row["state"]
            cp = json.loads(row["checkpoint"])
            if receipt is None:
                if state != "failed":
                    raise Conflict("only a failed target can be retried")
                new_state = "queued"
            elif state == "awaiting_action" or (state == "published" and "handoff" in cp):
                spec = json.loads(row["spec"])
                check_assisted_receipt(spec["channel"], receipt)
                if spec["channel"] == "xiaohongshu" and receipt["account_id"] != spec["creator_account_id"]:
                    raise ValueError("Xiaohongshu receipt account differs from the target")
                bound_url = cp["handoff"].get("edit_article_url")
                if bound_url and bound_url.rstrip("/") != receipt["url"].rstrip("/"):
                    raise Conflict("record the revision on the existing native article")
                if state == "published" and receipt != cp["verification"]:
                    raise Conflict("existing receipt differs")
                cp.update(verification=receipt, url=receipt["url"])
                new_state = "published"
            elif state == "published" and row["action"] == "mass" and json.loads(row["spec"]).get("channel") == "wechat" and not cp.get("url"):
                from utils.wechat_receipts import wechat_public_url
                fields(receipt, "url verified_by", "wechat mass receipt")
                string(receipt, "verified_by")
                url = wechat_public_url(string(receipt, "url", 2048))
                cp.update(url=url, verification=receipt)
                new_state = "published"
            elif state == "uncertain" and receipt.get("outcome") == "not_written":
                fields(receipt, "verified_by evidence outcome", "reconciliation")
                string(receipt, "verified_by")
                string(receipt, "evidence", 4096)
                # Re-open only the step the operator established was never accepted.
                phase = cp.pop("phase")
                if phase in {"submit_intent", "mass_intent"}:
                    cp["phase"] = "draft_saved"
                cp["verification"] = receipt
                new_state = "failed"
            elif state == "uncertain":
                phase = cp.get("phase")
                key, after = {"pinterest_pin_intent": ("publish_id", "pinterest_pin_saved"),
                              "tumblr_post_intent": ("publish_id", "tumblr_post_saved"),
                              "facebook_post_intent": ("publish_id", "facebook_post_saved"),
                              "linkedin_post_intent": ("publish_id", "linkedin_post_saved"),
                              "weibo_post_intent": ("publish_id", "weibo_post_saved"),
                              "qiita_post_intent": ("publish_id", "qiita_post_saved"),
                              "cms_intent": ("uuid", "cms_saved"), "draft_intent": ("media_id", "draft_saved"),
                              "submit_intent": ("publish_id", "submitted"),
                              "mass_intent": ("publish_id", "mass_submitted")}[phase]
                fields(receipt, key + " verified_by", "reconciliation")
                value = string(receipt, key)
                string(receipt, "verified_by")
                if key == "uuid":
                    value = str(uuid.UUID(value))
                if phase == "facebook_post_intent" and not re.fullmatch(re.escape(cp["page_id"]) + r"_[0-9]+", value):
                    raise ValueError("expected a composite post ID for the bound Facebook Page")
                if phase == "linkedin_post_intent" and not re.fullmatch(r"urn:li:(?:share|ugcPost):[0-9]+", value):
                    raise ValueError("expected a LinkedIn share or ugcPost URN")
                if phase == "weibo_post_intent" and not re.fullmatch(r"[0-9]+", value):
                    raise ValueError("expected a numeric Weibo post ID")
                if phase == "qiita_post_intent" and not re.fullmatch(r"[0-9a-f]{20}", value):
                    raise ValueError("expected a 20-char hex Qiita item ID")
                if phase == "tumblr_post_intent" and not re.fullmatch(r"[0-9]+", value):
                    raise ValueError("expected a numeric Tumblr post ID")
                if phase == "pinterest_pin_intent" and not re.fullmatch(r"[0-9]+", value):
                    raise ValueError("expected a numeric Pinterest Pin ID")
                if cp.get(key) and cp[key] != value:
                    raise Conflict("receipt differs from the bound provider object")
                cp.update({key: value, "phase": after, "verification": receipt})
                new_state = "queued"
            else:
                raise Conflict("target does not require a receipt")
            db.execute("UPDATE deliveries SET checkpoint=?,state=?,error=NULL,due=0 WHERE id=?",
                       (encode(cp), new_state, row["id"]))
            self.dirty(db, row["id"])

    def record_wechat_mass_callback(self, account, msg_id, status, article_url=None, *, article_urls=None):
        with self.db(True) as db:
            row = db.execute("""SELECT id, state, checkpoint FROM deliveries
                WHERE json_extract(spec, '$.channel')='wechat'
                  AND json_extract(spec, '$.account')=?
                  AND action='mass'
                  AND json_extract(checkpoint, '$.publish_id')=?
                ORDER BY id DESC LIMIT 1""", (account, str(msg_id))).fetchone()
            if not row:
                return False
            cp = json.loads(row["checkpoint"])
            changed = False
            if article_url and cp.get("url") != article_url:
                cp["url"] = article_url
                changed = True
            if article_urls and cp.get("article_urls") != article_urls:
                cp["article_urls"] = article_urls
                changed = True
            cp["mass_callback_status"] = status
            new_state = row["state"]
            error = None
            if status == "send success":
                if row["state"] in {"queued", "running", "processing"}:
                    new_state = "published"
                    changed = True
            elif row["state"] in {"queued", "running", "processing"}:
                new_state = "failed"
                error = f"WeChat mass send status {status}"
                changed = True
            if changed:
                db.execute("UPDATE deliveries SET checkpoint=?,state=?,error=?,due=0 WHERE id=?",
                           (encode(cp), new_state, error, row["id"]))
                self.dirty(db, row["id"])
            return True
