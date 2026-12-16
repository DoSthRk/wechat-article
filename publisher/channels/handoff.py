"""Freeze an article and its assets for an editor handoff."""


def article_package(job):
    files = {}

    def reference(asset):
        files[asset] = "/v1/assets/" + asset
        return files[asset]

    package = dict(title=job.copy["title"], body_html=job.html(reference), source_url=job.source, assets=files)
    if job.spec["channel"] != "weibo" and job.copy.get("cover_asset_id"):
        package["cover"] = reference(job.copy["cover_asset_id"])
    if job.previous.get("url"):
        package["edit_article_url"] = job.previous["url"]
    return package
