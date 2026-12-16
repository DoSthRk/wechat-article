"""Prepare an image note for review in the official Xiaohongshu editor."""
from publisher.channels.handoff import article_package


def execute(job):
    package = article_package(job)
    cover = package["cover"]
    package.update(label="小红书图文笔记", publisher=job.spec["creator_account_id"],
                   note_images=[cover, *(v for v in package["assets"].values() if v != cover)],
                   editor_url=package.get("edit_article_url", "https://creator.xiaohongshu.com/publish/publish?target=image"))
    job.cp.update(handoff=package)
    if job.source:
        job.cp["source_url"] = job.source
    return "awaiting_action"
