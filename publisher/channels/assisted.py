from html import escape
from urllib.parse import urlencode

from publisher.channels.handoff import article_package
from publisher.contract import chinese_blog
from utils.blog_urls import verify_public_blog_url


def digest_html(copy):
    return "<p>" + escape(copy["digest"]).replace("\n", "<br>") + "</p>"


def execute(job):
    if job.spec["channel"] == "pinterest":
        package = article_package(job)
        package.update(publisher="Genemedi (@xiaoyanzhang490)", label="Pinterest Pin",
                       board=job.spec["board"], editor_url=package.get("edit_article_url",
                       "https://www.pinterest.com/pin-creation-tool/"))
        job.cp.update(handoff=package, source_url=job.source)
        return "awaiting_action"
    chinese_blog(job.source)
    verify_public_blog_url(job.source)
    package = article_package(job)
    if job.spec["channel"] == "weibo":
        query = urlencode({"title": job.copy["digest"], "url": job.source})
        editor = "https://service.weibo.com/share/share.php?" + query
        package.update(label="微博短帖", post_text=job.copy["digest"] + "\n" + job.source)
    else:
        editor = "https://zhuanlan.zhihu.com/write"
        package["label"] = "知乎文章"
    package.update(publisher="GeneMedi", editor_url=package.get("edit_article_url", editor))
    job.cp.update(handoff=package, source_url=job.source)
    return "awaiting_action"
