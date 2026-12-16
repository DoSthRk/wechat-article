import json
import os
import re
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from urllib.parse import urlsplit

from publisher.assets import asset_path
from publisher.content import as_html, rewrite_images

TARGET_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
LANGUAGES = {"en", "zh", "ja", "ko", "ru", "fr"}
NEWSLETTER = "GeneMedi articles & case study"
NEWSLETTER_URL = "https://www.linkedin.com/newsletters/genemedi-articles-case-study-7234505664935444480"


def profiles():
    path = os.getenv("PUBLISHER_PROFILES")
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf8"))
    if not isinstance(data, dict):
        raise ValueError("PUBLISHER_PROFILES must describe named profiles")
    defaults = set()
    for profile in data.values():
        fields(profile, "channel account author footer_html default", "profile")
        string(profile, "channel")
        string(profile, "account")
        if "default" in profile and not isinstance(profile["default"], bool):
            raise ValueError("profile default must be a boolean")
        if profile.get("default"):
            pair = (profile["channel"], profile["account"])
            if pair in defaults:
                raise ValueError("at most one default profile per channel/account")
            defaults.add(pair)
        for k in ("author", "footer_html"):
            if k in profile:
                string(profile, k, 256_000)
    return data


def capabilities(configured_profiles=None):
    configured_profiles = profiles() if configured_profiles is None else configured_profiles

    def info(channel, account, actions, required, env):
        missing = [k for k in env if not os.environ.get(k, "").strip()]
        return dict(channel=channel, account=account, actions=actions, required=required,
                    configured=not missing, missing_config=missing,
                    profiles=[k for k, p in configured_profiles.items()
                              if (channel, account) == (p["channel"], p["account"])],
                    mode="assisted" if channel in {"linkedin", "weibo", "zhihu", "pinterest", "xiaohongshu"} else "api")
    pin_required = ["title", "digest", "cover_asset_id", "board", "destination URL or Blog target"]
    tier = os.getenv("PINTEREST_API_TIER", "").strip()
    if tier and tier not in {"trial", "standard"}:
        raise ValueError("PINTEREST_API_TIER must be trial or standard")
    pin = info("pinterest", "genemedi", ["trial" if tier == "trial" else "publish"], pin_required,
               ["PINTEREST_SANDBOX_CREDENTIALS_FILE" if tier == "trial" else "PINTEREST_CREDENTIALS_FILE"] if tier else [])
    if tier:
        pin.update(mode="api", access_tier=tier)
    weibo_creds = os.getenv("WEIBO_CREDENTIALS_FILE", "").strip()
    weibo_info = info("weibo", "genemedi", ["publish"], ["Chinese digest", "Chinese Blog URL or target"],
                      ["WEIBO_CREDENTIALS_FILE"] if weibo_creds else [])
    if weibo_creds:
        weibo_info["mode"] = "api"
    return [
        info("blog", "genemedi", ["draft", "publish"], ["title", "body"],
             ["GENEMEDI_BLOG_USER", "GENEMEDI_BLOG_PASSWORD"]),
        info("blog", "tarmart", ["draft", "publish"], ["title", "body"],
             ["TARMART_BLOG_USER", "TARMART_BLOG_PASSWORD"]),
        *[info("wechat", acc, ["draft", "publish", "mass"], ["title", "body", "cover_asset_id"],
               [f"WECHAT_{acc.upper()}_{key}" for key in ("APP_ID", "APP_SECRET")])
          | {"max_articles": 8}
          for acc in ("aav", "immune", "tarmart", "cgt", "genemedi")],
        info("linkedin", "genemedi", ["publish"], ["English copy", "English Blog URL or target"], []),
        info("linkedin_post", "genemedi", ["publish"], ["title", "digest", "source URL or published Blog target"],
             ["LINKEDIN_CREDENTIALS_FILE"]),
        info("facebook", "genemedi", ["publish"], ["digest", "source URL or published Blog target"],
             ["FACEBOOK_PAGE_ID", "FACEBOOK_PAGE_TOKEN"]),
        info("tumblr", "genemedi", ["draft", "publish"], ["title", "digest", "source URL or published Blog target"],
             ["TUMBLR_CREDENTIALS_FILE"]),
        weibo_info,
        info("xiaohongshu", "genemedi", ["publish"], ["title", "body", "cover_asset_id"], ["XIAOHONGSHU_ACCOUNT_ID"])
        | {"creator_account_id": os.getenv("XIAOHONGSHU_ACCOUNT_ID", "").strip() or None},
        info("zhihu", "genemedi", ["publish"], ["Chinese article", "Chinese Blog URL or target"], []),
        info("qiita", "genemedi", ["draft", "publish"], ["title", "body"], ["QIITA_ACCESS_TOKEN"]),
        pin,
    ]


def fields(data, allowed, name):
    if not isinstance(data, dict):
        raise ValueError(f"{name} must be an object")
    unknown = data.keys() - set(allowed.split())
    if unknown:
        raise ValueError(f"unsupported {name} fields: {', '.join(sorted(unknown))}")


def string(data, name, limit=512):
    value = data.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"invalid {name}")
    return value


def https(value):
    if not isinstance(value, str):
        raise ValueError("expected an HTTPS URL")
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("expected an HTTPS URL")
    return parts


def english_blog(url):
    from utils.blog_urls import public_blog_url
    host = urlsplit(public_blog_url("sample", "en")).netloc
    parts = https(url)
    if parts.netloc.lower() not in {host.lower(), "www." + host.lower()} or not parts.path.startswith("/blog/"):
        raise ValueError("expected the published GeneMedi English Blog article URL")


def chinese_blog(url):
    from utils.blog_urls import public_blog_url
    host = urlsplit(public_blog_url("sample", "zh")).netloc.lower().removeprefix("www.")
    parts = https(url)
    if (parts.netloc.lower() not in {host, "www." + host}
            or not re.fullmatch(r"/blog/[\w-]+/?", parts.path)
            or parts.path.rstrip("/") in {"/blog/aav", "/blog/solidex"}):
        raise ValueError("expected the published GeneMedi Chinese Blog article URL")


def prepare_variants(variants, check_asset):
    if not isinstance(variants, dict) or not variants:
        raise ValueError("variants must be a nonempty object")
    copies = {}
    for name, variant in variants.items():
        fields(variant, "title body lang format cover_asset_id digest author product_series source_pdf_url target_id slug tags", "variant")
        title = string(variant, "title")
        string(variant, "body", 4_000_000)
        fmt = variant.get("format", "markdown")
        lang = variant.get("lang", name)
        if fmt not in ("markdown", "html") or not isinstance(lang, str) or not re.fullmatch(r"[a-z]{2}(?:-[A-Za-z0-9]+)*", lang):
            raise ValueError("invalid variant format or language")
        for k in ("author", "product_series", "target_id", "slug"):
            if k in variant:
                string(variant, k)
        if "digest" in variant:
            string(variant, "digest", 3000)
        if "tags" in variant:
            raw_tags = variant["tags"]
            if not isinstance(raw_tags, list) or not 1 <= len(raw_tags) <= 5 or not all(isinstance(t, str) and t.strip() and len(t) <= 50 for t in raw_tags):
                raise ValueError("tags must be a list of 1 to 5 non-empty strings")
        if "source_pdf_url" in variant:
            https(variant["source_pdf_url"])
        if "cover_asset_id" in variant:
            check_asset(variant["cover_asset_id"])
        html = rewrite_images(as_html({**variant, "format": fmt}), check_asset)
        copies[name] = {**variant, "body": html, "title": title, "format": "html", "lang": lang}
    return copies


def prepare(doc, root, *, preview=False):
    fields(doc, "content_id revision variants targets notify", "publication")
    string(doc, "content_id")
    string(doc, "revision", 128)
    if doc.get("notify", []) not in ([], ["feishu"]):
        raise ValueError("notify accepts [\"feishu\"]")

    def check_asset(key):
        asset_path(root, key)
        return key

    copies = prepare_variants(doc.get("variants"), check_asset)
    targets = doc.get("targets")
    if not isinstance(targets, list) or not 1 <= len(targets) <= 64:
        raise ValueError("provide between 1 and 64 targets")
    configured_profiles = profiles()
    options = {(c["channel"], c["account"]): c for c in capabilities(configured_profiles)}
    specs, graph, identities = {}, {}, set()
    for target in targets:
        fields(target, "id channel account action variant articles source_url source_url_from profile board", "target")
        key = string(target, "id")
        if not TARGET_ID.fullmatch(key) or key in specs:
            raise ValueError("invalid or duplicate target id")
        channel, action = (string(target, k) for k in ("channel", "action"))
        has_variant, has_articles = "variant" in target, "articles" in target
        if has_variant == has_articles:
            raise ValueError(f"specify either variant or articles for {key}")
        if has_articles and channel != "wechat":
            raise ValueError("multi-article bundles are supported only for WeChat targets")
        profile = {}
        if "profile" in target:
            profile_name = string(target, "profile")
            if profile_name != "none":
                profile = configured_profiles.get(profile_name)
                if not profile or channel != profile["channel"] or target.get("account", profile["account"]) != profile["account"]:
                    raise ValueError(f"unknown or incompatible profile for {key}")
        account = string({**profile, **target}, "account")
        if "profile" not in target:
            profile = next(
                (p for p in configured_profiles.values()
                 if p.get("default") and p["channel"] == channel and p["account"] == account),
                {},
            )
        option = options.get((channel, account))
        if not option or action not in option["actions"]:
            raise ValueError(f"unknown channel, account, action or variant for {key}")

        def apply_profile(raw_copy):
            merged = raw_copy.copy()
            if profile.get("author"):
                merged.setdefault("author", profile["author"])
            if profile.get("footer_html"):
                merged["body"] += "\n" + rewrite_images(profile["footer_html"], check_asset)
            return merged

        articles = None
        if has_articles:
            if "source_url" in target or "source_url_from" in target:
                raise ValueError("specify source_url or source_url_from on each article inside articles")
            raw_articles = target["articles"]
            if not isinstance(raw_articles, list) or not 1 <= len(raw_articles) <= 8:
                raise ValueError("WeChat articles must contain between 1 and 8 items")
            articles, seen_variants, deps = [], set(), []
            for idx, entry in enumerate(raw_articles):
                fields(entry, "variant source_url source_url_from", f"{key}.articles[{idx}]")
                vname = string(entry, "variant")
                if vname not in copies:
                    raise ValueError(f"unknown channel, account, action or variant for {key}")
                if vname in seen_variants:
                    raise ValueError(f"duplicate variant {vname} in {key}.articles")
                seen_variants.add(vname)
                art_copy = apply_profile(copies[vname])
                if not art_copy.get("cover_asset_id"):
                    raise ValueError("WeChat requires cover_asset_id")
                art_dep, art_source = entry.get("source_url_from"), entry.get("source_url")
                if "source_url_from" in entry:
                    string(entry, "source_url_from")
                if "source_url" in entry:
                    https(art_source)
                if art_dep and art_source:
                    raise ValueError("invalid source link selection")
                art_spec = {"copy": art_copy}
                if art_source:
                    art_spec["source_url"] = art_source
                if art_dep:
                    art_spec["source_url_from"] = art_dep
                    if art_dep not in deps:
                        deps.append(art_dep)
                articles.append(art_spec)
            if len(deps) > 1:
                raise ValueError("a multi-article WeChat target can reference at most one source_url_from target; use explicit source_url for additional articles")
            copy = articles[0]["copy"]
            dep = deps[0] if deps else None
            source = articles[0].get("source_url")
        else:
            variant = string(target, "variant")
            if variant not in copies:
                raise ValueError(f"unknown channel, account, action or variant for {key}")
            copy = apply_profile(copies[variant])
            dep, source = target.get("source_url_from"), target.get("source_url")
            if "source_url_from" in target:
                string(target, "source_url_from")
            if "source_url" in target:
                https(source)
            if (dep and source) or ((dep or source) and channel == "blog"):
                raise ValueError("invalid source link selection")
        identity = channel, account, copy["lang"]
        if identity in identities:
            raise ValueError("a publication can request only one action per channel/account/language")
        identities.add(identity)
        if channel == "blog" and copy["lang"] not in LANGUAGES:
            raise ValueError("unsupported Blog language")
        if channel == "wechat" and not copy.get("cover_asset_id"):
            raise ValueError("WeChat requires cover_asset_id")
        if channel == "xiaohongshu" and not copy.get("cover_asset_id"):
            raise ValueError("Xiaohongshu image notes require a cover")
        if channel in {"facebook", "tumblr", "linkedin_post"}:
            string(copy, "digest", 3000)
            if not (dep or source):
                raise ValueError(f"{channel} link posts require a source URL or published Blog target")
        if "board" in target and channel != "pinterest":
            raise ValueError("board applies only to Pinterest")
        if channel == "pinterest":
            string(target, "board")
            string(copy, "digest")
            string(copy, "title", 100)
            if not copy.get("cover_asset_id") or not (source or dep):
                raise ValueError("Pinterest requires a cover and destination URL or Blog target")
        if channel == "linkedin":
            if copy["lang"] != "en" or not (dep or source):
                raise ValueError("LinkedIn requires English copy and an English Blog source")
            if source:
                english_blog(source)
        if channel in {"weibo", "zhihu"}:
            if copy["lang"] != "zh" or not (dep or source):
                raise ValueError(f"{channel} requires Chinese copy and a Chinese Blog source")
            if source:
                chinese_blog(source)
            if channel == "weibo":
                string(copy, "digest")
        specs[key] = {"content_id": doc["content_id"], "revision": doc["revision"],
                      "channel": channel, "account": account, "action": action, "copy": copy}
        if articles is not None:
            specs[key]["articles"] = articles
        if source:
            specs[key]["source_url"] = source
        if channel == "weibo" and option["mode"] == "api":
            specs[key]["weibo_api"] = True
        if channel == "xiaohongshu":
            creator_id = os.getenv("XIAOHONGSHU_ACCOUNT_ID", "").strip()
            if not preview and not creator_id:
                raise ValueError("configure the verified Xiaohongshu account ID before submission")
            specs[key]["creator_account_id"] = creator_id
        if channel == "pinterest":
            specs[key]["board"] = target["board"]
            if option.get("access_tier"):
                specs[key]["pinterest_access"] = option["access_tier"]
                specs[key]["pinterest_environment"] = "sandbox" if option["access_tier"] == "trial" else "production"
        graph[key] = [dep] if dep else []
    for key, deps in graph.items():
        for dep in deps:
            src = specs.get(dep, {})
            if src.get("channel") != "blog" or src.get("action") != "publish":
                raise ValueError(f"{key} requires a published Blog target")
            if specs[key]["channel"] == "linkedin" and src["copy"]["lang"] != "en":
                raise ValueError("LinkedIn source target must publish English copy")
            if specs[key]["channel"] in {"weibo", "zhihu"} and src["copy"]["lang"] != "zh":
                raise ValueError(f"{key} source target must publish Chinese copy")
    try:
        order = list(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise ValueError("cyclic source dependency") from exc
    return [(k, specs[k], next(iter(graph[k]), None)) for k in order]
