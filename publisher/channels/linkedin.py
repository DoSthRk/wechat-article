from publisher.channels.handoff import article_package
from publisher.contract import NEWSLETTER, NEWSLETTER_URL, english_blog
from utils.blog_urls import verify_public_blog_url


def execute(job):
    english_blog(job.source)
    verify_public_blog_url(job.source)
    package = article_package(job)
    package.update(publisher="Genemedi Biotech", newsletter=NEWSLETTER, newsletter_url=NEWSLETTER_URL)
    job.cp.update(handoff=package, source_url=job.source)
    return "awaiting_action"
