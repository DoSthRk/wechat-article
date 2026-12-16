import hashlib
import os
from urllib.error import HTTPError

from genemedi_blog.genemedi_blog import BlogConfig, BlogPublisherError, GeneMediBlogClient, build_payload
from utils.blog_assets import OssImageStore, _PublicImages, verify_public_page_images
from utils.blog_urls import blog_slug, public_blog_url, verify_public_blog_url


def verify_cms(client, uuid, payload, public):
    attrs = client.get(uuid, langcode=payload["langcode"])["data"]["attributes"]
    expected = build_payload(payload, operation="create", status_override=public)["data"]["attributes"]
    for field, value in expected.items():
        if field == "body":
            matched = all((attrs.get("body") or {}).get(k) == v for k, v in value.items())
        else:
            matched = attrs.get(field) == value
        if not matched:
            raise ValueError(f"CMS readback differs in {field}")


def execute(job):
    if job.spec["account"] == "tarmart":
        from publisher.channels import tarmart_blog
        return tarmart_blog.execute(job)
    spec, cp, copy = job.spec, job.cp, job.copy
    client = GeneMediBlogClient(BlogConfig.from_env())
    lang = copy["lang"]
    langcode = (os.getenv("GENEMEDI_BLOG_CHINESE_LANGCODE") if lang == "zh"
                else os.getenv(f"GENEMEDI_BLOG_LANGCODE_{lang.upper()}", lang))
    if not langcode:
        raise ValueError("configure GENEMEDI_BLOG_CHINESE_LANGCODE")
    # Hash suffix keeps punctuation-only and non-Latin content IDs distinct.
    seed = spec["content_id"][:90] + "-" + hashlib.sha256(spec["content_id"].encode()).hexdigest()[:16]
    public = spec["action"] == "publish"
    if "payload" not in cp:
        def upload(path):
            return OssImageStore.from_env().upload(str(path))
        def resolve(asset):
            return job.asset("image", asset, upload)
        payload = dict(title=copy["title"], body=job.html(resolve), body_format="full_html",
                       langcode=langcode, slug=blog_slug(seed, lang))
        for field in ("product_series", "source_pdf_url"):
            if field in copy:
                payload[field] = copy[field]
        if copy.get("cover_asset_id"):
            payload["cover_url"] = resolve(copy["cover_asset_id"])
        cp["payload"] = payload
    payload = cp["payload"]
    if cp.get("phase") != "cms_saved":
        bound = job.previous.get("uuid")
        if bound:
            cp["uuid"] = bound
        # Validate before journalling an outbound write.
        build_payload(payload, operation="update" if bound else "create", uuid=bound, status_override=public)
        if job.promoting_draft:
            verify_cms(client, bound, payload, False)
        job.mark("cms_intent")
        try:
            if bound:
                changes = {"langcode": payload["langcode"]} if job.promoting_draft else payload
                result = client.update(bound, changes, publish=public)
            else:
                result = client.create(payload, publish=public)
        except BlogPublisherError as exc:
            if isinstance(exc.__cause__, HTTPError) and 400 <= exc.__cause__.code < 500 and exc.__cause__.code != 408:
                cp.pop("phase", None)
            raise
        if not result.get("uuid"):
            raise ValueError("CMS did not return a UUID")
        job.mark("cms_saved", uuid=result["uuid"])
    verify_cms(client, cp["uuid"], payload, public)
    if not public:
        return "drafted"
    url = public_blog_url(seed, lang)
    verify_public_blog_url(url)
    verify_public_page_images(url, _PublicImages(payload["body"], url).urls,
                              cover_url=payload.get("cover_url", ""), allow_empty=True,
                              expected_title=payload["title"], expected_body=payload["body"])
    cp["url"] = url
    return "published"
