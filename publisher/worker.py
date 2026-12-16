import argparse
import fcntl
import os
import time
from contextlib import contextmanager
from pathlib import Path

from publisher.assets import asset_path
from publisher.channels import assisted, blog, facebook, linkedin, linkedin_post, pinterest, qiita, tumblr, wechat, weibo, xiaohongshu
from publisher.content import rewrite_images
from publisher.store import Store
from utils.wechat_html import format_wechat_html

ADAPTERS = {"blog": blog, "wechat": wechat, "linkedin": linkedin, "weibo": weibo, "zhihu": assisted, "pinterest": pinterest}
ADAPTERS["facebook"] = facebook
ADAPTERS["linkedin_post"] = linkedin_post
ADAPTERS["tumblr"] = tumblr
ADAPTERS["qiita"] = qiita
ADAPTERS["xiaohongshu"] = xiaohongshu
AMBIGUOUS = {"cms_intent", "draft_intent", "submit_intent", "mass_intent", "facebook_post_intent", "linkedin_post_intent", "tumblr_post_intent", "pinterest_pin_intent", "weibo_post_intent", "qiita_post_intent"}


def render_copy(channel, copy, resolve):
    html = rewrite_images(copy["body"], resolve)
    return format_wechat_html(html, title=copy["title"]) if channel == "wechat" else html


def render(spec, resolve):
    if spec["channel"] == "tumblr":
        return tumblr.preview(spec["copy"])
    if spec["channel"] == "facebook":
        return facebook.preview(spec["copy"])
    if spec["channel"] == "linkedin_post":
        return linkedin_post.preview(spec["copy"])
    if spec["channel"] == "pinterest":
        return pinterest.preview(spec["copy"])
    if spec["channel"] == "weibo":
        return assisted.digest_html(spec["copy"])
    return render_copy(spec["channel"], spec["copy"], resolve)


class Delivery:
    def __init__(self, store, item):
        self.store = store
        self.id = item["id"]
        self.spec = item["spec"]
        self.copy = self.spec["copy"]
        self.cp = item["cp"]
        self.previous = item["previous"]
        self.promoting_draft = item["previous_revision"] == self.spec["revision"] and self.spec["action"] in {"publish", "mass"}
        self.source = self.spec.get("source_url") or item["source"]

    def mark(self, phase, **fields):
        self.cp.update(phase=phase, **fields)
        self.store.save(self.id, self.cp)

    def html(self, resolve):
        return render(self.spec, resolve)

    def article_html(self, copy, resolve):
        return render_copy(self.spec["channel"], copy, resolve)

    def asset(self, kind, key, upload):
        return self.store.remote_asset(self.spec["channel"], self.spec["account"], kind, key,
                                       lambda: upload(str(asset_path(self.store.root, key))))


def run_one(store):
    item = store.ready()
    if not item:
        return False
    job = Delivery(store, item)
    if job.cp.get("phase") in AMBIGUOUS:
        store.save(job.id, job.cp, "uncertain", "worker interrupted during provider write; reconcile receipt")
        return True
    try:
        state = ADAPTERS[job.spec["channel"]].execute(job)
    except Exception as exc:
        state = "uncertain" if job.cp.get("phase") in AMBIGUOUS else "failed"
        # Network exception texts can contain provider URLs with credentials.
        error = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        if getattr(exc, "errcode", None):
            error += f" ({exc.errcode})"
        if getattr(exc.__cause__, "code", None):
            error += f" (HTTP {exc.__cause__.code})"
        store.save(job.id, job.cp, state, error)
    else:
        store.save(job.id, job.cp, state, delay=10 if state == "processing" else 0)
    return True


@contextmanager
def worker_lock(root):
    with (root / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def data_dir():
    return Path(os.getenv("PUBLISHER_DATA_DIR", "runtime/publisher")).resolve()


def main():
    from publisher.notices import deliver_notices
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="process currently ready targets and exit")
    args = parser.parse_args()
    store = Store(data_dir())
    with worker_lock(store.root):
        while True:
            worked = run_one(store)
            deliver_notices(store)
            if not worked:
                if args.once:
                    return
                time.sleep(2)


if __name__ == "__main__":
    main()
