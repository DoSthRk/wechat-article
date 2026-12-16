import copy
import io
import json
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from PIL import Image

from publisher import notices
from publisher.api import create_app
from publisher.channels import assisted, blog, facebook, linkedin, linkedin_post, pinterest, tumblr, wechat, weibo
from publisher.cli import handoff
from publisher.contract import NEWSLETTER
from publisher.store import Store
from publisher.worker import run_one


AUTH = {"Authorization": "Bearer example"}
UUID = "13bb0b36-abd8-4f61-8186-54193ae268ee"


@pytest.fixture
def service(tmp_path):
    api = create_app(tmp_path, "example").test_client()
    store = Store(tmp_path)
    png = io.BytesIO()
    Image.new("RGB", (12, 8), "blue").save(png, "PNG")
    img = api.post("/v1/assets", data=png.getvalue(), headers=AUTH).json["asset_id"]
    return api, store, img


def manifest(image=None):
    variant = {"title": "Research update", "body": "A **new** article."}
    if image:
        variant.update(body=f"First\n\n![Figure one]({image})\n\nFigure 1.", cover_asset_id=image)
    return {"content_id": "research/one", "revision": "1", "variants": {"en": variant},
            "targets": [target("site", "blog", "publish")]}


def target(name, channel, action, **opts):
    return dict(id=name, channel=channel, action=action, variant="en",
                account="immune" if channel == "wechat" else "genemedi") | opts


def submit(api, doc, key, status=202):
    response = api.post("/v1/publications", json=doc, headers={**AUTH, "Idempotency-Key": key})
    assert response.status_code == status, response.json
    return response.json.get("status_url")


def drain(store):
    for attempt in range(20):
        if not run_one(store):
            return
    pytest.fail("worker did not become idle")


@pytest.fixture
def cms(monkeypatch):
    client = Mock()
    attrs = {}
    def write(payload, publish):
        attrs.update(blog.build_payload(payload, operation="create", status_override=publish)["data"]["attributes"])
        return {"uuid": UUID}
    client.create.side_effect = write
    def update(key, payload, publish):
        attrs.update(blog.build_payload(payload, operation="update", uuid=key, status_override=publish)["data"]["attributes"])
        return {"uuid": key}
    client.update.side_effect = update
    client.get.return_value = {"data": {"attributes": attrs}}
    monkeypatch.setattr(blog.BlogConfig, "from_env", lambda: None)
    monkeypatch.setattr(blog, "GeneMediBlogClient", lambda _: client)
    monkeypatch.setattr(blog, "verify_public_blog_url", lambda url: url)
    monkeypatch.setattr(blog, "verify_public_page_images", lambda *a, **kw: None)
    monkeypatch.setattr(blog.OssImageStore, "from_env", lambda: Mock(upload=lambda p: "https://img.test/" + Path(p).name))
    return client


@pytest.fixture
def wx(monkeypatch):
    for account in ("AAV", "IMMUNE", "TARMART", "CGT", "GENEMEDI"):
        monkeypatch.setenv("WECHAT_" + account + "_APP_ID", account)
        monkeypatch.setenv("WECHAT_" + account + "_APP_SECRET", "test")
    clients = {}
    def client(**kwargs):
        account = kwargs["account"]
        if account not in clients:
            remote = Mock()
            state_items = []
            def write(payload):
                state_items[:] = list(payload)
                remote.get_draft.return_value = remote.published_article.return_value = {"news_item": list(state_items)}
                return "media-" + account
            def update(key, index, payload):
                while len(state_items) <= index:
                    state_items.append({})
                state_items[index] = payload
                remote.get_draft.return_value = remote.published_article.return_value = {"news_item": list(state_items)}
            remote.create_draft.side_effect = write
            remote.update_draft.side_effect = update
            remote.upload_image.return_value = "https://mmbiz.qpic.cn/example/" + account
            remote.add_permanent_material.return_value = "cover-" + account
            remote.submit_publication.return_value = "publish-" + account
            remote.publication_status.return_value = {"publish_status": 1}
            remote.send_mass_all.return_value = {"msg_id": "3147494172", "msg_data_id": "2652648566"}
            remote.mass_status.return_value = {"msg_status": "SEND_SUCCESS"}
            clients[account] = remote
        return clients[account]
    monkeypatch.setattr(wechat, "WeChatClient", client)
    return clients


def test_contract_assets_and_preview(service):
    api, store, img = service
    assert api.get("/v1/channels").status_code == 401
    assert api.get("/healthz").json["ok"]
    spec = api.get("/v1/openapi.json", headers=AUTH).json
    assert spec["openapi"] == "3.1.0"
    for path in spec["paths"]:
        assert "{" in path or any(str(r) == path for r in api.application.url_map.iter_rules())
    data = api.get("/v1/assets/" + img, headers=AUTH).data
    assert api.post("/v1/assets", data=data, headers=AUTH).json["asset_id"] == img
    assert api.post("/v1/assets", data=b"not an image", headers=AUTH).status_code == 422
    doc = manifest(img)
    response = api.post("/v1/preview", json=doc, headers=AUTH)
    assert "/v1/assets/" + img in response.json["targets"][0]["body_html"]
    assert store.ready() is None
    doc["variants"]["en"]["cover_asset_id"] = "../../file"
    submit(api, doc, "bad", 422)
    doc = manifest()
    doc["targets"].append(target("news", "linkedin", "publish", source_url_from="missing"))
    submit(api, doc, "dep", 422)
    assert api.post("/v1/publications", json=manifest(), headers=AUTH).status_code == 422


def test_chinese_social_handoffs(service, monkeypatch, tmp_path):
    api, store, img = service
    source = "https://www.genemedi.cn/blog/research-zh"
    doc = manifest(img)
    digest = "问题 A & B <研究摘要>"
    doc["variants"]["en"].update(lang="zh", digest=digest)
    doc["targets"] = [target(name, name, "publish", source_url=source) for name in ("weibo", "zhihu")]
    preview = api.post("/v1/preview", json=doc, headers=AUTH).json["targets"]
    assert preview[0]["digest"] == digest and "Figure 1." not in preview[0]["body_html"]
    assert preview[0]["cover"] is None and "&lt;研究摘要&gt;" in preview[0]["body_html"]
    assert "Figure 1." in preview[1]["body_html"] and store.ready() is None

    pub = submit(api, doc, "social")
    assert submit(api, doc, "same-copy") == pub
    monkeypatch.setattr(assisted, "verify_public_blog_url", Mock(return_value=source))
    drain(store)
    status = api.get(pub, headers=AUTH).json
    weibo, zhihu = status["targets"]
    assert weibo["state"] == zhihu["state"] == "awaiting_action"
    package = weibo["receipt"]["handoff"]
    assert package["post_text"] == digest + "\n" + source
    assert parse_qs(urlsplit(package["editor_url"]).query) == {"title": [digest], "url": [source]}
    assert not package["assets"] and "cover" not in package
    client = Mock(call=lambda path, binary: api.get(path, headers=AUTH).data)
    for row in status["targets"]:
        outfile = tmp_path / (row["id"] + ".html")
        handoff(client, status, row["id"], outfile)
        assert source in outfile.read_text()
        assert ("data:image/png;base64," in outfile.read_text()) == (row["channel"] == "zhihu")

    links = {"weibo": "https://weibo.com/1234567890/Q1abcDE", "zhihu": "https://zhuanlan.zhihu.com/p/1234567890"}
    for channel, url in links.items():
        path = pub + "/targets/" + channel + "/receipt"
        assert api.post(path, json={"url": source, "verified_by": "editor"}, headers=AUTH).status_code == 422
        receipt = {"url": url, "verified_by": "editor"}
        assert api.post(path, json=receipt, headers=AUTH).status_code == 200
        assert api.post(path, json=receipt, headers=AUTH).status_code == 200
    doc["revision"] = "2"
    revised = submit(api, doc, "social-edits")
    drain(store)
    for item in api.get(revised, headers=AUTH).json["targets"]:
        assert item["receipt"]["handoff"]["editor_url"] == links[item["channel"]]


def test_xiaohongshu_image_order_account_binding_and_receipt(service, monkeypatch, tmp_path):
    api, store, cover = service
    raw = io.BytesIO()
    Image.new("RGB", (6, 9), "red").save(raw, "PNG")
    figure = api.post("/v1/assets", data=raw.getvalue(), headers=AUTH).json["asset_id"]
    doc = manifest(cover)
    doc["variants"]["en"].update(lang="zh", title="读研究，先问分母是谁",
                                 body=f"笔记正文\n\n![读图]({figure})")
    doc["targets"] = [target("note", "xiaohongshu", "publish")]
    monkeypatch.delenv("XIAOHONGSHU_ACCOUNT_ID", raising=False)
    preview = api.post("/v1/preview", json=doc, headers=AUTH).json["targets"][0]
    assert preview["creator_account_id"] is None and preview["cover"].endswith(cover)
    assert submit(api, doc, "unbound", 422) is None
    monkeypatch.setenv("XIAOHONGSHU_ACCOUNT_ID", "test-account")
    path = submit(api, doc, "xhs")
    drain(store)
    status = api.get(path, headers=AUTH).json
    result = status["targets"][0]
    assert result["state"] == "awaiting_action"
    package = result["receipt"]["handoff"]
    assert package["note_images"] == ["/v1/assets/" + cover, "/v1/assets/" + figure]
    assert package["publisher"] == "test-account"
    assert package["editor_url"] == "https://creator.xiaohongshu.com/publish/publish?target=image"
    client = Mock(call=lambda url, binary: api.get(url, headers=AUTH).data)
    outfile = tmp_path / "note.html"
    handoff(client, status, "note", outfile)
    assert all(s in outfile.read_text() for s in ("下载第 1 张", "下载第 2 张", 'download="01.png"', "笔记正文"))
    receipt_path = path + "/targets/note/receipt"
    receipt = {"url":"https://www.xiaohongshu.com/explore/0123456789abcdef01234567",
               "verified_by":"editor","account_id":"other"}
    assert api.post(receipt_path, json=receipt, headers=AUTH).status_code == 422
    receipt["account_id"] = "test-account"
    assert api.post(receipt_path, json=receipt | {"url":"https://creator.xiaohongshu.com/"},
                    headers=AUTH).status_code == 422
    assert api.post(receipt_path, json=receipt, headers=AUTH).json["targets"][0]["state"] == "published"
    monkeypatch.setenv("XIAOHONGSHU_ACCOUNT_ID", "other")
    doc["revision"] = "changed"
    submit(api, doc, "different-account", 409)


def test_pinterest_pin_handoff(service, tmp_path):
    api, store, img = service
    doc = manifest(img)
    doc["variants"]["en"]["digest"] = "An image & a source."
    dest = "https://www.genemedi.net/blog/research-brief"
    pin = target("pin", "pinterest", "publish", source_url=dest)
    doc["targets"] = [pin]
    assert api.post("/v1/preview", json=doc, headers=AUTH).status_code == 422
    pin["board"] = "drug discovery"
    preview = api.post("/v1/preview", json=doc, headers=AUTH).json["targets"][0]
    assert preview["board"] == pin["board"] and preview["cover"].endswith(img)
    assert preview["body_html"] == "<p>An image &amp; a source.</p>"
    pub = submit(api, doc, "first-pin")
    drain(store)
    status = api.get(pub, headers=AUTH).json
    assert status["targets"][0]["state"] == "awaiting_action"
    client = Mock(call=lambda path, binary: api.get(path, headers=AUTH).data)
    out = tmp_path / "pin.html"
    handoff(client, status, "pin", out)
    assert all(s in out.read_text() for s in (pin["board"], "/pin-creation-tool/", dest, "data:image/png;base64,"))
    path = pub + "/targets/pin/receipt"
    receipt = {"url":"https://www.pinterest.com/xiaoyanzhang490/", "verified_by":"editor"}
    assert api.post(path, json=receipt, headers=AUTH).status_code == 422
    receipt["url"] = "https://www.pinterest.com/pin/123456789/"
    assert api.post(path, json=receipt, headers=AUTH).json["targets"][0]["state"] == "published"


@pytest.mark.parametrize(("tier", "action", "result_state"), [
    ("trial", "trial", "trial_created"), ("standard", "publish", "published")
])
def test_pinterest_api_tier_and_verified_pin(service, monkeypatch, tier, action, result_state):
    api, store, image = service
    monkeypatch.setenv("PINTEREST_API_TIER", tier)
    monkeypatch.setenv("PINTEREST_CREDENTIALS_FILE", "/protected/example")
    monkeypatch.setenv("PINTEREST_SANDBOX_CREDENTIALS_FILE", "/protected/sandbox")
    monkeypatch.setattr(pinterest, "access_token", lambda: "test")
    doc = manifest(image)
    doc["variants"]["en"]["digest"] = "Research update."
    target_pin = target("pin", "pinterest", action, board="drug discovery", source_url="https://www.genemedi.net/blog/pin")
    doc["targets"] = [target_pin]
    wrong = copy.deepcopy(doc)
    wrong["targets"][0]["action"] = "publish" if action == "trial" else "trial"
    assert api.post("/v1/preview", json=wrong, headers=AUTH).status_code == 422
    preview = api.post("/v1/preview", json=doc, headers=AUTH).json["targets"][0]
    assert preview["access_tier"] == tier
    assert preview["environment"] == ("sandbox" if tier == "trial" else "production")
    payloads = []

    def provider(path, *, token, payload=None):
        if path == "user_account":
            return {"username": pinterest.ACCOUNT}
        if path.startswith("boards?"):
            if "bookmark" not in path:
                return {"items": [], "bookmark": "next"}
            return {"items":[{"name":"drug\u00a0discovery","id":"246","privacy":"PUBLIC","owner":{"username":pinterest.ACCOUNT}}]}
        if payload is not None:
            payloads.append(payload)
            return {"id":"123"}
        assert path == "pins/123"
        return {**payloads[0], "id":"123", "media":{"media_type":"image"}}

    monkeypatch.setattr(pinterest, "request", provider)
    job = submit(api, doc, "create-pin")
    drain(store)
    row = api.get(job, headers=AUTH).json["targets"][0]
    assert row["state"] == result_state and row["receipt"]["url"].endswith("/pin/123/")
    assert len(payloads) == 1 and payloads[0]["board_id"] == "246"
    assert payloads[0]["media_source"]["content_type"] == "image/png"
    assert submit(api, doc, "same-pin") == job
    doc["revision"] = "2"
    submit(api, doc, "another-version", 409)


def test_pinterest_unknown_write_can_only_be_reconciled(service, monkeypatch):
    api, store, img = service
    monkeypatch.setenv("PINTEREST_API_TIER","trial")
    monkeypatch.setenv("PINTEREST_CREDENTIALS_FILE","/protected/example")
    monkeypatch.setenv("PINTEREST_SANDBOX_CREDENTIALS_FILE","/protected/sandbox")
    monkeypatch.setattr(pinterest,"access_token",lambda: "test")
    monkeypatch.setattr(pinterest,"board_id",lambda token, name: "246")
    call=Mock(side_effect=[{"username":pinterest.ACCOUNT}, TimeoutError()])
    monkeypatch.setattr(pinterest,"request",call)
    doc=manifest(img)
    doc["variants"]["en"]["digest"]="Summary"
    doc["targets"]=[target("pin","pinterest","trial",board="Research",source_url="https://www.genemedi.net/blog/example")]
    job=submit(api,doc,"uncertain-pin")
    drain(store)
    assert api.get(job,headers=AUTH).json["targets"][0]["state"]=="uncertain"
    assert api.post(job+"/targets/pin/retry",headers=AUTH).status_code==409
    receipt={"verified_by":"editor","publish_id":"../other"}
    assert api.post(job+"/targets/pin/receipt",headers=AUTH,json=receipt).status_code==422
    receipt["publish_id"]="123"
    assert api.post(job+"/targets/pin/receipt",headers=AUTH,json=receipt).status_code==200
    call.side_effect=None
    call.return_value={**call.call_args.kwargs["payload"], "id":"123","media":{"media_type":"image"}}
    drain(store)
    assert api.get(job,headers=AUTH).json["targets"][0]["state"]=="trial_created"
    assert call.call_args.args==("pins/123",)


def test_pinterest_separates_credentials_and_api_hosts(tmp_path, monkeypatch):
    import time
    base = {"account": pinterest.ACCOUNT, "client_id": pinterest.APP, "expires_at": time.time()+3600}
    prod, sandbox = tmp_path/"prod.json", tmp_path/"sandbox.json"
    prod.write_text(json.dumps({**base, "access_token":"prod"}))
    sandbox.write_text(json.dumps({**base, "environment":"sandbox", "access_token":"sandbox"}))
    monkeypatch.setenv("PINTEREST_CREDENTIALS_FILE",str(prod))
    monkeypatch.setenv("PINTEREST_SANDBOX_CREDENTIALS_FILE",str(sandbox))
    opener=Mock()
    monkeypatch.setattr(pinterest,"build_opener",Mock(return_value=opener))
    for tier, host, expected in (("trial","api-sandbox.pinterest.com","sandbox"), ("standard","api.pinterest.com","prod")):
        monkeypatch.setenv("PINTEREST_API_TIER",tier)
        assert pinterest.access_token()==expected
        opener.open.return_value=io.BytesIO(b"{}")
        pinterest.request("user_account",token=expected)
        assert urlsplit(opener.open.call_args.args[0].full_url).hostname==host
    monkeypatch.setenv("PINTEREST_API_TIER","trial")
    monkeypatch.setenv("PINTEREST_SANDBOX_CREDENTIALS_FILE",str(prod))
    with pytest.raises(ValueError,match="environment"):
        pinterest.access_token()


def test_tumblr_draft_promotes_original_and_checks_content(service, monkeypatch):
    api, store, _ = service
    uuid = "t:example"
    monkeypatch.setattr(tumblr, "credentials", lambda: (uuid, "access"))
    data = {"id": "123456", "blog": {"uuid": uuid},
            "post_url": "https://www.tumblr.com/blog/view/melissazhang/123456"}
    writes = []

    def fake(path, method="GET", *, token, payload=None):
        if method == "GET":
            return {"response": copy.deepcopy(data)}
        writes.append((method, path))
        data.update(payload)
        return {"response": {"id": data["id"]}}

    monkeypatch.setattr(tumblr, "request", fake)
    doc = manifest()
    doc["variants"]["en"]["digest"] = "A & B"
    t = target("tm", "tumblr", "draft", source_url="https://www.genemedi.net/blog/update-en")
    doc["targets"] = [t]
    assert api.post("/v1/preview", json=doc, headers=AUTH).json["targets"][0]["body_html"] == "<p>A &amp; B</p>"
    path = submit(api, doc, "tumblr-draft")
    drain(store)
    draft = api.get(path, headers=AUTH).json["targets"][0]
    assert draft["state"] == "drafted" and draft["receipt"]["publish_id"] == data["id"]
    assert "url" not in draft["receipt"] and data["content"][-1]["url"] == t["source_url"]
    t["action"] = "publish"
    path = submit(api, doc, "tumblr-publish")
    data["content"][1]["text"] = "Manually edited"
    drain(store)
    assert api.get(path, headers=AUTH).json["targets"][0]["state"] == "failed" and len(writes) == 1
    data["content"][1]["text"] = "A & B"
    assert api.post(path+"/targets/tm/retry", headers=AUTH).status_code==200
    drain(store)
    pub = api.get(path, headers=AUTH).json["targets"][0]
    assert pub["state"] == "published" and pub["receipt"]["url"] == data["post_url"]
    assert [method for method, _ in writes] == ["POST", "PUT"] and writes[-1][1].endswith("/123456")


def test_tumblr_uncertain_write_resumes_by_checked_receipt(service, monkeypatch):
    api, store, _ = service
    monkeypatch.setattr(tumblr, "credentials", lambda: ("t:example", "access"))
    doc = manifest()
    doc["variants"]["en"]["digest"] = "A brief."
    doc["targets"] = [target("tm", "tumblr", "publish", source_url="https://www.genemedi.net/blog/update-en")]
    call = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(tumblr, "request", call)
    path = submit(api, doc, "uncertain-tumblr")
    drain(store)
    assert api.get(path, headers=AUTH).json["targets"][0]["state"]=="uncertain"
    checkpoint = path+"/targets/tm/receipt"
    receipt = {"publish_id":"../123","verified_by":"editor"}
    assert api.post(checkpoint,json=receipt,headers=AUTH).status_code==422
    receipt["publish_id"] = "123"
    assert api.post(checkpoint,json=receipt,headers=AUTH).status_code==200
    blocks=call.call_args.kwargs["payload"]["content"]
    call.side_effect = None
    call.return_value = {"response":{"id_string":"123","id":123,"state":"published","blog":{"uuid":"t:example"},
                                      "content":blocks, "post_url":"https://www.tumblr.com/melissazhang/123/title"}}
    drain(store)
    assert api.get(path,headers=AUTH).json["targets"][0]["state"]=="published" and call.call_count==2


def test_tumblr_rotating_refresh_token(monkeypatch, tmp_path):
    path = tmp_path / "credentials.json"
    path.write_text(json.dumps(dict(blog="melissazhang",uuid="t:example",client_id="key",client_secret="secret",
                                    access_token="expired",expires_at=0,refresh_token="original")))
    monkeypatch.setenv("TUMBLR_CREDENTIALS_FILE",str(path))
    refresh=Mock(return_value={"access_token":"fresh","refresh_token":"rotated","expires_in":3600})
    monkeypatch.setattr(tumblr,"request",refresh)
    assert tumblr.credentials()==tumblr.credentials()==("t:example","fresh")
    assert refresh.call_count==1 and refresh.call_args.kwargs["form"]["refresh_token"]=="original"
    assert json.loads(path.read_text())["refresh_token"]=="rotated" and path.stat().st_mode & 0o777==0o600


def test_facebook_page_publish_and_reconcile(service, monkeypatch):
    api, store, _ = service
    monkeypatch.setenv("FACEBOOK_PAGE_ID", "123")
    monkeypatch.setenv("FACEBOOK_PAGE_TOKEN", "testing")
    doc = manifest()
    doc["variants"]["en"]["digest"] = "An update & link"
    doc["targets"] = [target("fb", "facebook", "publish", source_url="https://www.genemedi.net/blog/update-en")]
    preview = api.post("/v1/preview", json=doc, headers=AUTH).json["targets"][0]
    assert preview["body_html"] == "<p>An update &amp; link</p>" and preview["cover"] is None
    post = {"id":"123_456","from":{"id":"123"},"message":doc["variants"]["en"]["digest"],
            "is_published":True,"permalink_url":"https://www.facebook.com/123/posts/456/"}
    call = Mock(side_effect=[{"id":"123"}, TimeoutError(), post])
    monkeypatch.setattr(facebook, "graph", call)
    pub = submit(api, doc, "page-post")
    drain(store)
    assert api.get(pub, headers=AUTH).json["targets"][0]["state"] == "uncertain"
    path = pub + "/targets/fb"
    assert api.post(path + "/retry", headers=AUTH).status_code == 409
    receipt = {"publish_id":"999_456","verified_by":"editor"}
    assert api.post(path + "/receipt", json=receipt, headers=AUTH).status_code == 422
    receipt["publish_id"] = post["id"]
    assert api.post(path + "/receipt", json=receipt, headers=AUTH).status_code == 200
    drain(store)
    result = api.get(pub, headers=AUTH).json["targets"][0]
    assert result["state"] == "published" and result["receipt"]["url"] == post["permalink_url"]
    assert [c.args[0] for c in call.call_args_list] == ["me","123/feed","123_456"]
    assert submit(api, doc, "same-page-post") == pub
    doc["revision"] = "2"
    submit(api, doc, "new-revision", 409)


def test_facebook_readback_retry_does_not_post_again(service, monkeypatch):
    api, store, _ = service
    monkeypatch.setenv("FACEBOOK_PAGE_ID", "123")
    monkeypatch.setenv("FACEBOOK_PAGE_TOKEN", "testing")
    doc = manifest()
    doc["variants"]["en"]["digest"] = "An update"
    doc["targets"] = [target("fb", "facebook", "publish", source_url="https://www.genemedi.net/blog/update-en")]
    call = Mock(side_effect=[{"id":"123"}, {"id":"123_456"}, {},
                             {"id":"123_456","from":{"id":"123"},"message":"An update","is_published":True,
                              "permalink_url":"https://www.facebook.com/123/posts/456/"}])
    monkeypatch.setattr(facebook, "graph", call)
    pub = submit(api, doc, "readback")
    drain(store)
    assert api.get(pub, headers=AUTH).json["targets"][0]["state"] == "failed"
    assert api.post(pub + "/targets/fb/retry", headers=AUTH).status_code == 200
    drain(store)
    assert api.get(pub, headers=AUTH).json["targets"][0]["state"] == "published"
    assert [c.args[0] for c in call.call_args_list] == ["me","123/feed","123_456","123_456"]


def test_linkedin_post_rotating_refresh_token(monkeypatch, tmp_path):
    path = tmp_path / "linkedin_credentials.json"
    path.write_text(json.dumps(dict(
        organization_urn="urn:li:organization:123456",
        client_id="key", client_secret="secret",
        access_token="expired", expires_at=0, refresh_token="original",
    )), encoding="utf8")
    monkeypatch.setenv("LINKEDIN_CREDENTIALS_FILE", str(path))
    refresh = Mock(return_value=({"access_token": "fresh", "refresh_token": "rotated", "expires_in": 3600}, {}))
    monkeypatch.setattr(linkedin_post, "request", refresh)
    assert linkedin_post.credentials() == linkedin_post.credentials() == ("urn:li:organization:123456", "fresh")
    assert refresh.call_count == 1 and refresh.call_args.kwargs["form"]["refresh_token"] == "original"
    assert json.loads(path.read_text())["refresh_token"] == "rotated" and path.stat().st_mode & 0o777 == 0o600


def test_linkedin_post_publish_and_reconcile(service, monkeypatch, tmp_path):
    api, store, _ = service
    creds = tmp_path / "linkedin.json"
    creds.write_text(json.dumps(dict(
        organization_urn="urn:li:organization:123456",
        access_token="valid-token", expires_at=9_999_999_999,
    )), encoding="utf8")
    monkeypatch.setenv("LINKEDIN_CREDENTIALS_FILE", str(creds))
    channels = {c["channel"]: c for c in api.get("/v1/channels", headers=AUTH).json["channels"]}
    assert channels["linkedin_post"]["mode"] == "api" and channels["linkedin_post"]["configured"] is True
    source = "https://www.genemedi.net/blog/update-en"
    doc = manifest()
    doc["variants"]["en"]["digest"] = "An update & link"
    doc["targets"] = [target("li-post", "linkedin_post", "publish", source_url=source)]
    preview = api.post("/v1/preview", json=doc, headers=AUTH).json["targets"][0]
    assert preview["body_html"] == "<p>An update &amp; link</p>" and preview["cover"] is None
    post_urn = "urn:li:share:987654321"
    post = {
        "id": post_urn, "author": "urn:li:organization:123456",
        "lifecycleState": "PUBLISHED", "commentary": doc["variants"]["en"]["digest"],
        "content": {"article": {"source": source, "title": doc["variants"]["en"]["title"]}},
    }
    call = Mock(side_effect=[({"id": 123456}, {}), TimeoutError(), (post, {})])
    monkeypatch.setattr(linkedin_post, "request", call)
    pub = submit(api, doc, "li-page-post")
    drain(store)
    assert api.get(pub, headers=AUTH).json["targets"][0]["state"] == "uncertain"
    path = pub + "/targets/li-post"
    assert api.post(path + "/retry", headers=AUTH).status_code == 409
    receipt = {"publish_id": "invalid-id", "verified_by": "editor"}
    assert api.post(path + "/receipt", json=receipt, headers=AUTH).status_code == 422
    receipt["publish_id"] = post_urn
    assert api.post(path + "/receipt", json=receipt, headers=AUTH).status_code == 200
    drain(store)
    result = api.get(pub, headers=AUTH).json["targets"][0]
    assert result["state"] == "published"
    assert result["receipt"]["url"] == f"https://www.linkedin.com/feed/update/{post_urn}/"
    assert [c.args[0] for c in call.call_args_list] == [
        "https://api.linkedin.com/rest/organizations/123456",
        "https://api.linkedin.com/rest/posts",
        "https://api.linkedin.com/rest/posts/urn%3Ali%3Ashare%3A987654321",
    ]
    assert submit(api, doc, "same-li-page-post") == pub
    doc["revision"] = "2"
    submit(api, doc, "new-li-revision", 409)


def test_linkedin_post_readback_retry_does_not_post_again(service, monkeypatch, tmp_path):
    api, store, _ = service
    creds = tmp_path / "linkedin.json"
    creds.write_text(json.dumps(dict(
        organization_urn="urn:li:organization:123456",
        access_token="valid-token", expires_at=9_999_999_999,
    )), encoding="utf8")
    monkeypatch.setenv("LINKEDIN_CREDENTIALS_FILE", str(creds))
    source = "https://www.genemedi.net/blog/update-en"
    doc = manifest()
    doc["variants"]["en"]["digest"] = "An update"
    doc["targets"] = [target("li-post", "linkedin_post", "publish", source_url=source)]
    post_urn = "urn:li:ugcPost:555666777"
    post = {
        "id": post_urn, "author": "urn:li:organization:123456",
        "lifecycleState": "PUBLISHED", "commentary": "An update",
        "content": {"article": {"source": source, "title": doc["variants"]["en"]["title"]}},
    }
    call = Mock(side_effect=[
        ({"id": 123456}, {}),
        linkedin_post.LinkedInRejection("LinkedIn rejected request (HTTP 422)"),
        ({"id": 123456}, {}),
        ({}, {"x-restli-id": post_urn}),
        ({}, {}),
        (post, {}),
    ])
    monkeypatch.setattr(linkedin_post, "request", call)
    pub = submit(api, doc, "li-readback")
    drain(store)
    # 4xx rejection clears write intent and lands in failed (retryable), not uncertain.
    assert api.get(pub, headers=AUTH).json["targets"][0]["state"] == "failed"
    assert api.post(pub + "/targets/li-post/retry", headers=AUTH).status_code == 200
    drain(store)
    # First readback returned empty object -> failed, but publish_id is saved.
    assert api.get(pub, headers=AUTH).json["targets"][0]["state"] == "failed"
    assert api.post(pub + "/targets/li-post/retry", headers=AUTH).status_code == 200
    drain(store)
    result = api.get(pub, headers=AUTH).json["targets"][0]
    assert result["state"] == "published"
    assert result["receipt"]["url"] == f"https://www.linkedin.com/feed/update/{post_urn}/"
    assert [c.args[0] for c in call.call_args_list] == [
        "https://api.linkedin.com/rest/organizations/123456",
        "https://api.linkedin.com/rest/posts",
        "https://api.linkedin.com/rest/organizations/123456",
        "https://api.linkedin.com/rest/posts",
        "https://api.linkedin.com/rest/posts/urn%3Ali%3AugcPost%3A555666777",
        "https://api.linkedin.com/rest/posts/urn%3Ali%3AugcPost%3A555666777",
    ]


def test_weibo_api_publish_reconcile_and_cover(service, monkeypatch, tmp_path):
    api, store, img = service
    creds = tmp_path / "weibo.json"
    creds.write_text(json.dumps(dict(
        uid="7890123456", access_token="wb-token", expires_at=9_999_999_999,
    )), encoding="utf8")
    monkeypatch.setenv("WEIBO_CREDENTIALS_FILE", str(creds))
    monkeypatch.setattr(weibo, "verify_public_blog_url", lambda url: url)
    channels = {c["channel"]: c for c in api.get("/v1/channels", headers=AUTH).json["channels"]}
    assert channels["weibo"]["mode"] == "api" and channels["weibo"]["configured"] is True
    source = "https://www.genemedi.cn/blog/update-zh"
    doc = manifest()
    doc["variants"]["zh"] = {"title": "研究简报", "body": "正文", "digest": "最新中文研究进展", "cover_asset_id": img}
    doc["targets"] = [target("wb", "weibo", "publish", variant="zh", source_url=source)]
    preview = api.post("/v1/preview", json=doc, headers=AUTH).json["targets"][0]
    assert preview["mode"] == "api" and preview["cover"] == "/v1/assets/" + img
    post = {"id": 501234567890, "idstr": "501234567890", "mblogid": "AbCdEf123",
            "user": {"id": 7890123456}, "text": "最新中文研究进展 http://t.cn/abc"}
    call = Mock(side_effect=[{"uid": 7890123456}, TimeoutError(), post])
    monkeypatch.setattr(weibo, "request", call)
    pub = submit(api, doc, "wb-post")
    drain(store)
    assert api.get(pub, headers=AUTH).json["targets"][0]["state"] == "uncertain"
    path = pub + "/targets/wb"
    assert api.post(path + "/retry", headers=AUTH).status_code == 409
    assert api.post(path + "/receipt", json={"publish_id": "bad", "verified_by": "editor"}, headers=AUTH).status_code == 422
    assert api.post(path + "/receipt", json={"publish_id": "501234567890", "verified_by": "editor"}, headers=AUTH).status_code == 200
    drain(store)
    result = api.get(pub, headers=AUTH).json["targets"][0]
    assert result["state"] == "published" and result["receipt"]["url"] == "https://weibo.com/7890123456/AbCdEf123"
    assert [c.args[0] for c in call.call_args_list] == ["account/get_uid.json", "statuses/share.json", "statuses/show.json"]
    assert call.call_args_list[1].kwargs["file_upload"][0] == "pic"
    doc["revision"] = "2"
    submit(api, doc, "wb-rev2", 409)


def test_weibo_api_rejection_hashtag_and_readback_retry(service, monkeypatch, tmp_path):
    api, store, _ = service
    creds = tmp_path / "weibo.json"
    creds.write_text(json.dumps(dict(
        uid="7890123456", access_token="wb-token", expires_at=9_999_999_999,
    )), encoding="utf8")
    monkeypatch.setenv("WEIBO_CREDENTIALS_FILE", str(creds))
    monkeypatch.setattr(weibo, "verify_public_blog_url", lambda url: url)
    source = "https://www.genemedi.cn/blog/update-zh"
    doc = manifest()
    doc["variants"]["zh"] = {"title": "研究简报", "body": "正文", "digest": "不能带 #话题# 标签"}
    doc["targets"] = [target("wb", "weibo", "publish", variant="zh", source_url=source)]
    bad_pub = submit(api, doc, "wb-hashtag")
    drain(store)
    assert api.get(bad_pub, headers=AUTH).json["targets"][0]["state"] == "failed"

    doc["content_id"] = "research/weibo-ok"
    doc["variants"]["zh"]["digest"] = "正常中文短帖"
    post = {"idstr": "501234567891", "user": {"idstr": "7890123456"}, "text": "正常中文短帖 http://t.cn/xyz"}
    call = Mock(side_effect=[
        {"uid": 7890123456},
        weibo.WeiboRejection("Weibo rejected request (HTTP 400, code 10017)"),
        {"uid": 7890123456},
        {"idstr": "501234567891"},
        {},
        post,
    ])
    monkeypatch.setattr(weibo, "request", call)
    pub = submit(api, doc, "wb-retry")
    drain(store)
    assert api.get(pub, headers=AUTH).json["targets"][0]["state"] == "failed"
    assert api.post(pub + "/targets/wb/retry", headers=AUTH).status_code == 200
    drain(store)
    assert api.get(pub, headers=AUTH).json["targets"][0]["state"] == "failed"
    assert api.post(pub + "/targets/wb/retry", headers=AUTH).status_code == 200
    drain(store)
    result = api.get(pub, headers=AUTH).json["targets"][0]
    assert result["state"] == "published" and result["receipt"]["url"] == "https://m.weibo.cn/detail/501234567891"
    assert [c.args[0] for c in call.call_args_list] == [
        "account/get_uid.json", "statuses/share.json",
        "account/get_uid.json", "statuses/share.json",
        "statuses/show.json", "statuses/show.json",
    ]


def test_wechat_mass_send_poll_and_reconcile(service, wx, monkeypatch):
    api, store, img = service
    doc = manifest()
    doc["variants"]["en"]["cover_asset_id"] = img
    doc["targets"] = [target("wx-mass", "wechat", "mass", account="tarmart")]
    orig = wechat.WeChatClient
    configured = set()
    def custom_client(**kwargs):
        c = orig(**kwargs)
        if kwargs["account"] not in configured:
            configured.add(kwargs["account"])
            c.send_mass_all.side_effect = [TimeoutError()]
            c.mass_status.side_effect = [{"msg_status": "SENDING"}, {"msg_status": "SEND_SUCCESS"}]
        return c
    monkeypatch.setattr(wechat, "WeChatClient", custom_client)
    pub = submit(api, doc, "wx-mass-1")
    drain(store)
    assert api.get(pub, headers=AUTH).json["targets"][0]["state"] == "uncertain"
    path = pub + "/targets/wx-mass"
    assert api.post(path + "/retry", headers=AUTH).status_code == 409
    assert api.post(path + "/receipt", json={"publish_id": "3147494172", "verified_by": "editor"}, headers=AUTH).status_code == 200
    assert run_one(store)
    assert api.get(pub, headers=AUTH).json["targets"][0]["state"] == "processing"
    with store.db(True) as db:
        db.execute("UPDATE deliveries SET due=0")
    drain(store)
    result = api.get(pub, headers=AUTH).json["targets"][0]
    assert result["state"] == "published" and result["receipt"]["publish_id"] == "3147494172"
    assert wx["tarmart"].send_mass_all.call_count == 1
    assert len(wx["tarmart"].send_mass_all.call_args.kwargs["client_msg_id"]) == 32
    doc["revision"] = "2"
    submit(api, doc, "wx-mass-rev2", 409)


def test_default_profile_applies_silently_and_can_opt_out(service, wx, tmp_path, monkeypatch):
    api, _, img = service
    cfg = tmp_path / "profiles.json"
    cfg.write_text(json.dumps({
        "aav-default": {
            "channel": "wechat", "account": "aav", "default": True,
            "author": "AAV编辑部", "footer_html": f"<p>相关产品推荐</p><img src=\"{img}\">",
        }
    }), encoding="utf8")
    monkeypatch.setenv("PUBLISHER_PROFILES", str(cfg))
    doc = manifest()
    doc["variants"]["en"]["cover_asset_id"] = img
    doc["targets"] = [target("wx", "wechat", "draft", account="aav")]
    preview = api.post("/v1/preview", json=doc, headers=AUTH).json["targets"][0]
    assert "相关产品推荐" in preview["body_html"] and "/v1/assets/" + img in preview["body_html"]
    doc["targets"][0]["profile"] = "none"
    opt_out = api.post("/v1/preview", json=doc, headers=AUTH).json["targets"][0]
    assert "相关产品推荐" not in opt_out["body_html"]


def test_notify_routes_auto_and_channel_filtering(service, cms, wx, tmp_path, monkeypatch):
    api, store, img = service
    routes_file = tmp_path / "notify_routes.json"
    routes_file.write_text(json.dumps({
        "auto_notify": True,
        "routes": [
            {"name": "self", "recipient_type": "self", "match": [{"channel": "*", "account": "*"}]},
            {"name": "gm-marketing", "recipient_type": "chat_id",
             "recipient_id": "oc_f1e4080518d96a6d48f3cb390ed4b6c0",
             "match": [{"channel": "wechat", "account": "aav"}, {"channel": "facebook", "account": "*"}]},
        ],
    }), encoding="utf8")
    monkeypatch.setenv("PUBLISHER_NOTIFY_ROUTES", str(routes_file))
    monkeypatch.setenv("FEISHU_BLOG_COPY_RECIPIENT_OPEN_ID", "ou_self_test")
    sent = []
    monkeypatch.setattr(notices, "send_notice", lambda row, text: sent.append((row.recipient_id, row.recipient_type, text)) or "om_ok")

    doc = manifest()
    doc["variants"]["en"]["cover_asset_id"] = img
    doc["targets"] = [
        target("site", "blog", "draft"),
        target("wx-aav", "wechat", "draft", account="aav"),
        target("wx-tm", "wechat", "draft", account="tarmart"),
    ]
    submit(api, doc, "route-mixed")
    drain(store)
    notices.deliver_notices(store)
    by_dest = {(rid, rtype): text for rid, rtype, text in sent}
    assert ("ou_self_test", "open_id") in by_dest
    assert ("oc_f1e4080518d96a6d48f3cb390ed4b6c0", "chat_id") in by_dest
    self_msg = by_dest[("ou_self_test", "open_id")]
    grp_msg = by_dest[("oc_f1e4080518d96a6d48f3cb390ed4b6c0", "chat_id")]
    assert "【内容发布通知（草稿箱）】" in self_msg and "时间：" in self_msg and "（北京时间）" in self_msg
    assert "GeneMedi 官网 Blog（英文）（草稿箱）" in self_msg
    assert "微信公众号 · AAV（草稿箱）" in self_msg
    assert "微信公众号 · TarMart（草稿箱）" in self_msg
    assert "微信公众号 · AAV（草稿箱）" in grp_msg
    assert "GeneMedi 官网 Blog" not in grp_msg and "TarMart" not in grp_msg

    sent.clear()
    tm_only = manifest()
    tm_only["content_id"] = "tarmart/only-1"
    tm_only["variants"]["en"]["cover_asset_id"] = img
    tm_only["targets"] = [target("wx-tm", "wechat", "draft", account="tarmart")]
    submit(api, tm_only, "route-tm-only")
    drain(store)
    notices.deliver_notices(store)
    assert [(rid, rtype) for rid, rtype, _ in sent] == [("ou_self_test", "open_id")]


def test_tarmart_blog_draft_publish_and_multilingual_url(service, tmp_path, monkeypatch):
    from publisher.channels import tarmart_blog
    api, store, _ = service
    monkeypatch.setenv("TARMART_BLOG_USER", "tm-user")
    monkeypatch.setenv("TARMART_BLOG_PASSWORD", "tm-pass")
    monkeypatch.setenv("TARMART_BLOG_PUBLIC_BASE_URL", "https://www.tarmart.net")
    channels = {(c["channel"], c["account"]): c for c in api.get("/v1/channels", headers=AUTH).json["channels"]}
    assert channels[("blog", "tarmart")]["configured"] is True

    nodes = {}
    calls = []
    def fake_request(url, method="GET", *, payload=None):
        calls.append((method, url, payload))
        if method == "POST":
            uid = "13bb0b36-abd8-4f61-8186-54193ae268ee" if "/zh-hans/" not in url else "24cc1c47-bce9-5072-9297-652a4bf379ff"
            attrs = dict(payload["data"]["attributes"])
            attrs["drupal_internal__nid"] = 101
            nodes[uid] = attrs
            return 201, {"data": {"id": uid, "attributes": attrs}}
        if method == "PATCH":
            uid = payload["data"]["id"]
            nodes[uid].update(payload["data"]["attributes"])
            return 200, {"data": {"id": uid, "attributes": nodes[uid]}}
        uid = url.rsplit("/", 1)[-1]
        return 200, {"data": {"id": uid, "attributes": nodes[uid]}}
    monkeypatch.setattr(tarmart_blog, "request", fake_request)

    doc = {
        "content_id": "tarmart/gm-t32060",
        "revision": "1",
        "variants": {
            "en": {"title": "HLA-G Assay Solutions", "body": "English body", "target_id": "GM-T32060"},
            "zh": {"title": "HLA-G 检测方案", "body": "中文正文", "target_id": "GM-T32060", "slug": "hla-g-assay-solutions"},
        },
        "targets": [
            {"id": "tm-en", "channel": "blog", "account": "tarmart", "variant": "en", "action": "draft"},
            {"id": "tm-zh", "channel": "blog", "account": "tarmart", "variant": "zh", "action": "publish"},
        ],
    }
    pub1 = submit(api, doc, "tm-1")
    drain(store)
    res1 = {t["id"]: t for t in api.get(pub1, headers=AUTH).json["targets"]}
    assert res1["tm-en"]["state"] == "drafted" and res1["tm-en"]["receipt"]["uuid"] == "13bb0b36-abd8-4f61-8186-54193ae268ee"
    assert res1["tm-zh"]["state"] == "published"
    assert res1["tm-zh"]["receipt"]["url"] == "https://www.tarmart.net/blog/zh-hans/GM-T32060-hla-g-assay-solutions"

    # Promote English draft to publish -> PATCH same UUID, no langcode/field_slug overwrite
    doc["targets"] = [{"id": "tm-en", "channel": "blog", "account": "tarmart", "variant": "en", "action": "publish"}]
    pub2 = submit(api, doc, "tm-2")
    drain(store)
    res2 = api.get(pub2, headers=AUTH).json["targets"][0]
    assert res2["state"] == "published"
    assert res2["receipt"]["uuid"] == "13bb0b36-abd8-4f61-8186-54193ae268ee"
    assert res2["receipt"]["url"] == "https://www.tarmart.net/blog/GM-T32060-hla-g-assay-solutions"
    patch_calls = [p for m, _, p in calls if m == "PATCH"]
    assert len(patch_calls) == 1 and "langcode" not in patch_calls[0]["data"]["attributes"]


def test_wechat_mass_callback_captures_article_url_and_notifies(service, wx, monkeypatch):
    import hashlib
    api, store, img = service
    cb_token = "gm_cb_secret_token"
    monkeypatch.setenv("WECHAT_CALLBACK_TOKEN", cb_token)
    ts, nonce = "1796880000", "abc123"
    sig = hashlib.sha1("".join(sorted([cb_token, ts, nonce])).encode()).hexdigest()

    assert api.get(f"/v1/callbacks/wechat/cgt?signature=bad&timestamp={ts}&nonce={nonce}&echostr=ok").status_code == 403
    echo = api.get(f"/v1/callbacks/wechat/cgt?signature={sig}&timestamp={ts}&nonce={nonce}&echostr=hello_wx")
    assert echo.status_code == 200 and echo.data.decode() == "hello_wx"

    doc = manifest()
    doc["variants"]["en"]["cover_asset_id"] = img
    doc["targets"] = [target("wx-cgt", "wechat", "mass", account="cgt", source_url="https://www.genemedi.cn/blog/test")]
    doc["notify"] = ["feishu"]
    pub = submit(api, doc, "wx-cb-1")
    assert run_one(store)
    # Waiting for callback within 90s window even though mass_status returns SEND_SUCCESS.
    assert api.get(pub, headers=AUTH).json["targets"][0]["state"] == "processing"

    xml_body = """<xml>
      <ToUserName><![CDATA[gh_test]]></ToUserName>
      <FromUserName><![CDATA[mphelper]]></FromUserName>
      <CreateTime>1796880010</CreateTime>
      <MsgType><![CDATA[event]]></MsgType>
      <Event><![CDATA[MASSSENDJOBFINISH]]></Event>
      <MsgID>3147494172</MsgID>
      <Status><![CDATA[send success]]></Status>
      <ArticleUrlResult>
        <Count>1</Count>
        <ResultList>
          <item>
            <ArticleIdx>1</ArticleIdx>
            <ArticleUrl><![CDATA[http://mp.weixin.qq.com/s?__biz=MzY5ODUzMDM0Ng==&mid=2247483672&idx=1&sn=abcd1234#rd]]></ArticleUrl>
          </item>
        </ResultList>
      </ArticleUrlResult>
    </xml>"""
    cb_resp = api.post(f"/v1/callbacks/wechat/cgt?signature={sig}&timestamp={ts}&nonce={nonce}",
                       data=xml_body.encode("utf8"), content_type="application/xml")
    assert cb_resp.status_code == 200 and cb_resp.data.decode() == "success"

    status = api.get(pub, headers=AUTH).json["targets"][0]
    expected_url = "https://mp.weixin.qq.com/s?__biz=MzY5ODUzMDM0Ng==&mid=2247483672&idx=1&sn=abcd1234#rd"
    assert status["state"] == "published" and status["receipt"]["url"] == expected_url

    sent = []
    monkeypatch.setattr(notices, "recipient_keys", lambda: ["self"])
    monkeypatch.setattr(notices, "recipient", lambda k: ("ou_test", "open_id"))
    monkeypatch.setattr(notices, "send_notice", lambda row, text: sent.append(text) or "om_1")
    notices.deliver_notices(store)
    assert len(sent) == 1
    assert "微信公众号 · CGT纵深" in sent[0]
    assert f"公众号链接：{expected_url}" in sent[0]
    assert "genemedi.cn/blog/test" not in sent[0]


def test_digest_merges_multiple_publications_into_routed_feishu_cards(service, cms, wx, tmp_path, monkeypatch):
    api, store, img = service
    routes_file = tmp_path / "notify_routes.json"
    routes_file.write_text(json.dumps({
        "auto_notify": False,
        "routes": [
            {"name": "self", "recipient_type": "self", "match": [{"channel": "*", "account": "*"}]},
            {"name": "gm-marketing", "recipient_type": "chat_id",
             "recipient_id": "oc_2b2007e9d623765f83afeceb3c459e1a",
             "match": [{"channel": "wechat", "account": "aav"}]},
        ],
    }), encoding="utf8")
    monkeypatch.setenv("PUBLISHER_NOTIFY_ROUTES", str(routes_file))
    monkeypatch.setenv("FEISHU_BLOG_COPY_RECIPIENT_OPEN_ID", "ou_self_test")
    sent = []
    monkeypatch.setattr(notices, "send_notice", lambda row, text: sent.append((row.recipient_id, row.recipient_type, text)) or "om_text_1")
    wx_url = "https://mp.weixin.qq.com/s?__biz=MzcwNjMxOTIwOQ==&mid=2652648566&idx=1&sn=abcd1234#rd"
    monkeypatch.setattr(notices, "_lookup_wechat_url", lambda st, sp, cp: wx_url if sp["account"] == "aav" else "")

    doc1 = manifest()
    doc1["targets"] = [target("site", "blog", "publish")]
    pub1 = submit(api, doc1, "dig-1").rsplit("/", 1)[-1]

    doc2 = manifest()
    doc2["content_id"] = "research/dig-2"
    doc2["variants"]["en"]["cover_asset_id"] = img
    doc2["targets"] = [
        target("wx-aav", "wechat", "mass", account="aav"),
        target("wx-tm", "wechat", "draft", account="tarmart"),
    ]
    pub2 = submit(api, doc2, "dig-2").rsplit("/", 1)[-1]
    drain(store)
    # Before digest, mass target has no url yet.
    assert "url" not in api.get("/v1/publications/" + pub2, headers=AUTH).json["targets"][0]["receipt"]

    assert api.post("/v1/notifications/digest", json={"publication_ids": ["pub_missing"]}, headers=AUTH).status_code == 404
    resp = api.post("/v1/notifications/digest",
                    json={"publication_ids": [pub1, pub2], "title": "今日多渠道汇总"},
                    headers=AUTH)
    assert resp.status_code == 200
    assert len(resp.json["deliveries"]) == 2
    by_dest = {(rid, rtype): text for rid, rtype, text in sent}
    self_text = by_dest[("ou_self_test", "open_id")]
    grp_text = by_dest[("oc_2b2007e9d623765f83afeceb3c459e1a", "chat_id")]
    assert "【今日多渠道汇总】" in self_text
    assert "GeneMedi 官网 Blog" in self_text and "微信公众号 · AAV" in self_text and "微信公众号 · TarMart（草稿箱）" in self_text
    assert self_text.index("微信公众号 · AAV") < self_text.index("GeneMedi 官网 Blog")
    assert f"公众号链接：{wx_url}" in grp_text and "[查看公众号文章]" not in grp_text
    assert "GeneMedi 官网 Blog" not in grp_text and "TarMart" not in grp_text
    # Backfilled URL is persisted to delivery receipt.
    assert api.get("/v1/publications/" + pub2, headers=AUTH).json["targets"][0]["receipt"]["url"] == wx_url

    # Operator can also backfill a missing URL on a published wechat mass target via /receipt.
    doc3 = manifest()
    doc3["content_id"] = "research/dig-3"
    doc3["variants"]["en"]["cover_asset_id"] = img
    doc3["targets"] = [target("wx-imm", "wechat", "mass", account="immune")]
    pub3 = submit(api, doc3, "dig-3")
    drain(store)
    imm_url = "https://mp.weixin.qq.com/s/cGpjo_08XU8Qc8292l5jXg"
    assert api.post(pub3 + "/targets/wx-imm/receipt", json={"url": imm_url, "verified_by": "ops"}, headers=AUTH).status_code == 200
    assert api.get(pub3, headers=AUTH).json["targets"][0]["receipt"]["url"] == imm_url


def test_qiita_draft_promote_publish_and_reconcile(service, monkeypatch):
    from publisher.channels import qiita
    api, store, img = service
    monkeypatch.setenv("QIITA_ACCESS_TOKEN", "qiita-tok")
    monkeypatch.setenv("QIITA_USER_ID", "genemedi_jp")
    monkeypatch.setattr(qiita.OssImageStore, "from_env", lambda: Mock(upload=lambda p: "https://img.test/" + Path(p).name))

    channels = {(c["channel"], c["account"]): c for c in api.get("/v1/channels", headers=AUTH).json["channels"]}
    assert channels[("qiita", "genemedi")]["mode"] == "api" and channels[("qiita", "genemedi")]["configured"] is True

    item_id = "0123456789abcdef0123"
    items = {}
    calls = []
    def fake_request(path, method="GET", *, token, payload=None):
        calls.append((method, path, payload))
        if path == "authenticated_user":
            return {"id": "genemedi_jp"}
        if method == "POST" and path == "items":
            seg = "private" if payload["private"] else "items"
            items[item_id] = {
                "id": item_id, "title": payload["title"], "private": payload["private"],
                "user": {"id": "genemedi_jp"}, "url": f"https://qiita.com/genemedi_jp/{seg}/{item_id}",
            }
            return items[item_id]
        if method == "PATCH" and path == "items/" + item_id:
            seg = "private" if payload["private"] else "items"
            items[item_id].update(title=payload["title"], private=payload["private"],
                                  url=f"https://qiita.com/genemedi_jp/{seg}/{item_id}")
            return items[item_id]
        if method == "GET" and path == "items/" + item_id:
            return items[item_id]
        raise AssertionError(f"unexpected {method} {path}")
    monkeypatch.setattr(qiita, "request", fake_request)

    doc = {
        "content_id": "research/qiita-jp-1",
        "revision": "1",
        "variants": {"ja": {
            "title": "AAV精製プロセスの最新動向",
            "body": f"![図1]({img})\n\n日本語本文。",
            "tags": ["AAV", "GeneTherapy"],
        }},
        "targets": [{"id": "q-ja", "channel": "qiita", "account": "genemedi", "variant": "ja",
                     "action": "draft", "source_url": "https://www.genemedi.net/blog/aav-ja"}],
    }
    pub1 = submit(api, doc, "qiita-draft")
    drain(store)
    res1 = api.get(pub1, headers=AUTH).json["targets"][0]
    assert res1["state"] == "drafted" and res1["receipt"]["url"] == f"https://qiita.com/genemedi_jp/private/{item_id}"

    # Promote draft to public -> PATCH same item_id
    doc["targets"][0]["action"] = "publish"
    pub2 = submit(api, doc, "qiita-pub")
    drain(store)
    res2 = api.get(pub2, headers=AUTH).json["targets"][0]
    assert res2["state"] == "published" and res2["receipt"]["url"] == f"https://qiita.com/genemedi_jp/items/{item_id}"
    assert any(m == "PATCH" and p == "items/" + item_id for m, p, _ in calls)


def test_chinese_social_sources_and_digest(service):
    api, _, _ = service
    doc = manifest()
    doc["targets"].append(target("short", "weibo", "publish", source_url_from="site"))
    doc["variants"]["short-zh"] = {"lang":"zh", "title":"简讯", "body":"全文", "digest":"摘要"}
    doc["targets"][1]["variant"] = "short-zh"
    preview = lambda: api.post("/v1/preview", json=doc, headers=AUTH)
    assert preview().status_code == 422
    doc["variants"]["en"]["lang"] = "zh"
    assert preview().status_code == 200
    del doc["variants"]["short-zh"]["digest"]
    assert preview().status_code == 422
    doc["targets"][1].update(channel="zhihu", source_url="https://example.com/blog/test")
    del doc["targets"][1]["source_url_from"]
    assert preview().status_code == 422


def test_draft_publish_revision_and_readback_restart(service, cms, monkeypatch):
    api, store, _ = service
    doc = manifest()
    doc["targets"][0]["action"] = "draft"
    draft = submit(api, doc, "one")
    assert submit(api, doc, "two") == draft
    drain(store)
    assert api.get(draft, headers=AUTH).json["targets"][0]["state"] == "drafted"
    doc["targets"][0]["action"] = "publish"
    submit(api, doc, "one", 409)
    pub = submit(api, doc, "publish-one")
    monkeypatch.setattr(blog, "verify_public_blog_url", Mock(side_effect=ValueError("CDN not ready")))
    drain(store)
    t = api.get(pub, headers=AUTH).json["targets"][0]
    assert t["state"] == "failed" and t["receipt"]["uuid"] == UUID
    assert api.post(pub + "/targets/site/retry", headers=AUTH).status_code == 200
    monkeypatch.setattr(blog, "verify_public_blog_url", lambda url: url)
    drain(Store(store.root))
    t = api.get(pub, headers=AUTH).json["targets"][0]
    assert t["state"] == "published" and t["receipt"]["url"].startswith("https://genemedi.net/blog/")
    assert cms.create.call_count == cms.update.call_count == 1
    doc["revision"] = "2"
    doc["variants"]["en"]["title"] = "Updated"
    submit(api, doc, "revision")
    drain(store)
    assert cms.create.call_count == 1 and cms.update.call_args.args[0] == UUID
    assert api.post(pub + "/targets/site/retry", headers=AUTH).status_code == 409


def test_three_channels_partial_handoff_notifications(service, cms, wx, monkeypatch, tmp_path):
    api, store, img = service
    doc = manifest(img)
    doc["notify"] = ["feishu"]
    doc["targets"] = [target("news", "linkedin", "publish", source_url_from="site"),
                      target("wechat", "wechat", "draft", source_url_from="site"), doc["targets"][0]]
    pub = submit(api, doc, "three")
    monkeypatch.setattr(linkedin, "verify_public_blog_url", lambda url: url)
    drain(store)
    status = api.get(pub, headers=AUTH).json
    ts = {t["id"]: t for t in status["targets"]}
    assert {k: t["state"] for k, t in ts.items()} == {"site": "published", "wechat": "drafted", "news": "awaiting_action"}
    assert wx["immune"].create_draft.call_args.args[0][0]["content_source_url"] == ts["site"]["receipt"]["url"]
    assert wx["immune"].submit_publication.call_count == 0
    body = ts["news"]["receipt"]["handoff"]["body_html"]
    assert "Figure 1." in body and "/v1/assets/" in body
    client = Mock(call=lambda path, binary: api.get(path, headers=AUTH).data)
    output = tmp_path / "issue.html"
    handoff(client, status, "news", output)
    assert "data:image/png;base64," in output.read_text()
    send = Mock(return_value="feishu-1")
    monkeypatch.setattr(notices, "send_notice", send)
    monkeypatch.setattr(notices, "recipient_keys", lambda: ["primary"])
    notices.deliver_notices(store)
    notices.deliver_notices(store)
    assert send.call_count == 1 and "待人工发布" in send.call_args.args[1] and "LinkedIn Newsletter" in send.call_args.args[1]
    path = pub + "/targets/news/receipt"
    receipt = dict(url="https://www.linkedin.com/feed/update/1", newsletter=NEWSLETTER, verified_by="editor")
    assert api.post(path, json=receipt, headers=AUTH).status_code == 422
    receipt["url"] = "https://www.linkedin.com/pulse/research-update-123/"
    assert api.post(path, json=receipt, headers=AUTH).status_code == 200
    assert api.post(path, json=receipt, headers=AUTH).status_code == 200
    notices.deliver_notices(store)
    assert send.call_count == 2 and cms.create.call_count == 1
    assert "待人工发布" not in send.call_args.args[1] and receipt["url"] in send.call_args.args[1]


def test_uncertain_reconciliation_and_blocked_dependency(service, cms, wx):
    api, store, img = service
    doc = manifest(img)
    doc["targets"].append(target("wc", "wechat", "draft", source_url_from="site"))
    pub = submit(api, doc, "test")
    original = cms.create.side_effect
    def ambiguous(payload, publish):
        original(payload, publish)
        raise TimeoutError()
    cms.create.side_effect = ambiguous
    drain(store)
    assert [t["state"] for t in api.get(pub, headers=AUTH).json["targets"]] == ["uncertain", "blocked"]
    assert not wx
    assert api.post(pub + "/targets/site/retry", headers=AUTH).status_code == 409
    doc["revision"] = "2"
    submit(api, doc, "unclear", 409)
    assert api.post(pub + "/targets/site/receipt", json={"uuid": UUID, "verified_by": "editor"}, headers=AUTH).status_code == 200
    drain(store)
    assert [t["state"] for t in api.get(pub, headers=AUTH).json["targets"]] == ["published", "drafted"]
    assert cms.create.call_count == 1


def test_wechat_accounts_and_resume_poll(service, wx):
    api, store, img = service
    doc = manifest(img)
    doc["targets"] = [target("wc", "wechat", "publish"), target("aav", "wechat", "draft", account="aav"),
                      target("tarmart", "wechat", "draft", account="tarmart"),
                      target("cgt", "wechat", "draft", account="cgt"),
                      target("genemedi", "wechat", "draft", account="genemedi")]
    pub = submit(api, doc, "five-wechat-accounts")
    drain(store)
    assert wx["immune"].submit_publication.call_count == 1
    assert wx["aav"].add_permanent_material.call_count == wx["immune"].add_permanent_material.call_count == 1
    targets = api.get(pub, headers=AUTH).json["targets"]
    assert [t["state"] for t in targets] == ["processing", "drafted", "drafted", "drafted", "drafted"]
    for receipt, account in zip(targets[2:], ("tarmart", "cgt", "genemedi"), strict=True):
        assert receipt["receipt"]["media_id"] == "media-" + account
        assert wx[account].create_draft.call_args.args[0][0]["thumb_media_id"] == "cover-" + account
        wx[account].submit_publication.assert_not_called()
    wx["immune"].publication_status.return_value = dict(publish_status=0, article_id="article", article_detail={
        "item": [{"article_url": "http://mp.weixin.qq.com/s/example"}]})
    with store.db(True) as db:
        db.execute("UPDATE deliveries SET due=0")
    drain(Store(store.root))
    t = api.get(pub, headers=AUTH).json["targets"][0]
    assert t["receipt"]["url"] == "https://mp.weixin.qq.com/s/example" and t["state"] == "published"
    assert wx["immune"].submit_publication.call_count == 1
    doc["revision"] = "2"
    submit(api, doc, "unsupported", 409)


def test_recover_persisted_write_intent(service, cms):
    api, store, _ = service
    pub = submit(api, manifest(), "crash")
    row = store.ready()
    store.save(row["id"], {"phase": "cms_intent"})
    drain(Store(store.root))
    assert api.get(pub, headers=AUTH).json["targets"][0]["state"] == "uncertain"
    cms.create.assert_not_called()


def test_only_selected_and_shared_deliveries(service, wx, cms):
    api, store, img = service
    doc = manifest(img)
    pub1 = submit(api, doc, "one")
    doc["targets"].append(target("wc", "wechat", "draft"))
    pub2 = submit(api, doc, "two")
    assert pub1 != pub2
    drain(store)
    assert cms.create.call_count == wx["immune"].create_draft.call_count == 1
    other = copy.deepcopy(doc)
    other["variants"]["en"]["body"] = "conflicting version"
    submit(api, other, "conflict", 409)
    doc["targets"] = [target("wc", "wechat", "publish")]
    submit(api, doc, "promote")
    drain(store)
    assert wx["immune"].create_draft.call_count == 1
    wx["immune"].update_draft.assert_not_called()
    assert wx["immune"].submit_publication.call_args.args == ("media-immune",)


def test_draft_edited_on_platform_is_not_overwritten(service, cms, wx):
    api, store, img = service
    doc = manifest(img)
    doc["targets"] = [target("site", "blog", "draft"), target("wc", "wechat", "draft")]
    submit(api, doc, "draft")
    drain(store)
    cms.get.return_value["data"]["attributes"]["title"] = "Changed in CMS"
    wx["immune"].get_draft.return_value["news_item"][0]["title"] = "Changed in WeChat"
    for item in doc["targets"]:
        item["action"] = "publish"
    pub = submit(api, doc, "go")
    drain(store)
    assert [t["state"] for t in api.get(pub, headers=AUTH).json["targets"]] == ["failed", "failed"]
    cms.update.assert_not_called()
    wx["immune"].update_draft.assert_not_called()
    wx["immune"].submit_publication.assert_not_called()


def test_never_accepted_write_requires_evidence_and_explicit_retry(service, cms):
    api, store, _ = service
    pub = submit(api, manifest(), "intent")
    row = store.ready()
    store.save(row["id"], {"phase": "cms_intent"})
    drain(store)
    receipt = pub + "/targets/site/receipt"
    evidence = {"outcome": "not_written", "verified_by": "operator"}
    assert api.post(receipt, json=evidence, headers=AUTH).status_code == 422
    evidence["evidence"] = "No accepted write in provider request log."
    assert api.post(receipt, json=evidence, headers=AUTH).status_code == 200
    drain(store)
    cms.create.assert_not_called()
    assert api.post(pub + "/targets/site/retry", headers=AUTH).status_code == 200
    drain(store)
    assert cms.create.call_count == 1


def test_configured_profile_is_opt_in_and_frozen(service, wx, tmp_path, monkeypatch):
    api, store, img = service
    profile = tmp_path / "profiles.json"
    profile.write_text(json.dumps({"desk": {"account": "immune", "channel": "wechat",
                                            "footer_html": "<p>Desk footer</p>", "author": "Editor"}}))
    monkeypatch.setenv("PUBLISHER_PROFILES", str(profile))
    doc = manifest(img)
    doc["variants"]["en"]["body"] += "\n\n# Methods"
    doc["targets"] = [target("wc", "wechat", "draft", profile="desk"), target("other", "wechat", "draft", account="aav")]
    del doc["targets"][0]["account"]
    pub = submit(api, doc, "profile")
    profile.write_text("{}")
    assert submit(api, doc, "profile") == pub
    drain(store)
    immune = wx["immune"].create_draft.call_args.args[0][0]
    assert "Methods" in immune["content"] and "Desk footer" in immune["content"] and immune["author"] == "Editor"
    assert "Desk footer" not in wx["aav"].create_draft.call_args.args[0][0]["content"]


def test_concurrent_submissions_and_worker_exclusion(service):
    from concurrent.futures import ThreadPoolExecutor
    from publisher.worker import worker_lock
    api, store, _ = service
    def create(i):
        return submit(api.application.test_client(), manifest(), str(i))
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(create, range(10)))) == 1
    with store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 1
    with worker_lock(store.root), pytest.raises(BlockingIOError), worker_lock(store.root):
        pass


def test_cli_manuscript_files_and_receipts_over_http(service, cms, tmp_path, monkeypatch, capsys):
    import threading
    from werkzeug.serving import make_server
    from publisher.cli import main
    api, store, image = service
    server = make_server("127.0.0.1", 0, api.application)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("PUBLISHER_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("PUBLISHER_TOKEN", "example")
    try:
        file = tmp_path / "manifest.json"
        doc = manifest()
        doc["variants"]["en"] = dict(title="CLI smoke", body_file="body.md", cover_file="fig.png")
        doc["targets"][0]["action"] = "draft"
        file.write_text(json.dumps(doc))
        (tmp_path / "body.md").write_text("![Figure](fig.png)\n\nFrom file")
        (tmp_path / "fig.png").write_bytes(api.get("/v1/assets/" + image, headers=AUTH).data)
        assert main(["preview", str(file)]) == 0
        assert image in json.loads(capsys.readouterr().out)["targets"][0]["body_html"]
        assert main(["submit", str(file), "--idempotency-key", "cli"]) == 0
        pub = json.loads(capsys.readouterr().out)["publication_id"]
        drain(store)
        assert main(["status", pub, "--wait", "1"]) == 0
        assert json.loads(capsys.readouterr().out)["targets"][0]["state"] == "drafted"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_failed_source_can_be_superseded_with_its_blocked_targets(service, cms, wx, monkeypatch):
    api, store, image = service
    doc = manifest(image)
    doc["targets"].append(target("wc", "wechat", "draft", source_url_from="site"))
    pub = submit(api, doc, "old")
    with monkeypatch.context() as m:
        m.setattr(blog.BlogConfig, "from_env", Mock(side_effect=ValueError("configuration missing")))
        drain(store)
    assert api.get(pub, headers=AUTH).json["targets"][1]["state"] == "blocked"
    doc["revision"] = "next"
    new = submit(api, doc, "new")
    drain(store)
    assert api.get(pub, headers=AUTH).json["targets"][1]["state"] == "superseded"
    assert api.get(new, headers=AUTH).json["targets"][1]["state"] == "drafted"


def test_text_only_blog_requires_public_revision(monkeypatch):
    from utils import blog_assets
    from email.message import Message
    def serve(page):
        response = io.BytesIO(page.encode())
        response.status = 200
        response.headers = Message()
        return response
    url = "https://example.test/blog/update"
    monkeypatch.setattr(blog_assets.urllib_request, "urlopen",
                        lambda *a, **kw: serve("<html><h1>Title</h1><p>Old</p><script>New copy</script></html>"))
    with pytest.raises(blog_assets.BlogPipelineError):
        blog_assets.verify_public_page_images(url, [], allow_empty=True, expected_title="Title", expected_body="<p>New copy</p>")
    monkeypatch.setattr(blog_assets.urllib_request, "urlopen",
                        lambda *a, **kw: serve("<html><h1>Title</h1><p>New <em>copy</em></p></html>"))
    assert blog_assets.verify_public_page_images(url, [], allow_empty=True, expected_title="Title", expected_body="<p>New copy</p>") == url


def test_wechat_multi_article_contract_preview_and_validation(service, wx, tmp_path, monkeypatch):
    api, _, img = service
    channels = {(c["channel"], c["account"]): c for c in api.get("/v1/channels", headers=AUTH).json["channels"]}
    for acc in ("aav", "immune", "tarmart", "cgt", "genemedi"):
        assert channels[("wechat", acc)]["max_articles"] == 8

    cfg = tmp_path / "profiles.json"
    cfg.write_text(json.dumps({
        "aav-default": {
            "channel": "wechat", "account": "aav", "default": True,
            "author": "AAV编辑部", "footer_html": "<p>底部引导</p>",
        }
    }), encoding="utf8")
    monkeypatch.setenv("PUBLISHER_PROFILES", str(cfg))

    def bundle_doc(n=3):
        variants = {
            f"a{i}": {"lang": "zh", "title": f"第{i}篇标题", "body": f"正文 {i}", "cover_asset_id": img}
            for i in range(1, n + 1)
        }
        return {
            "content_id": "bundle/day-1",
            "revision": "1",
            "variants": variants,
            "targets": [{
                "id": "wx-bundle",
                "channel": "wechat",
                "account": "aav",
                "action": "mass",
                "articles": [
                    {"variant": f"a{i}", "source_url": f"https://www.genemedi.cn/blog/p{i}"}
                    for i in range(1, n + 1)
                ],
            }],
        }

    # Valid 3-article preview applies profile author & footer to every article
    res = api.post("/v1/preview", json=bundle_doc(3), headers=AUTH)
    assert res.status_code == 200
    t = res.json["targets"][0]
    assert t["title"] == "第1篇标题" and t["article_count"] == 3 and len(t["articles"]) == 3
    for i, item in enumerate(t["articles"], 1):
        assert item["index"] == i - 1
        assert item["title"] == f"第{i}篇标题"
        assert item["author"] == "AAV编辑部"
        assert item["source_url"] == f"https://www.genemedi.cn/blog/p{i}"
        assert "底部引导" in item["body_html"]

    # Max 8 allowed, 9 rejected, 0 rejected
    assert api.post("/v1/preview", json=bundle_doc(8), headers=AUTH).status_code == 200
    assert api.post("/v1/preview", json=bundle_doc(9), headers=AUTH).status_code == 422
    empty = bundle_doc(1)
    empty["targets"][0]["articles"] = []
    assert api.post("/v1/preview", json=empty, headers=AUTH).status_code == 422

    # Duplicate variant rejected
    dup = bundle_doc(2)
    dup["targets"][0]["articles"][1]["variant"] = "a1"
    assert api.post("/v1/preview", json=dup, headers=AUTH).status_code == 422

    # Both variant and articles rejected; target-level source_url with articles rejected
    both = bundle_doc(2)
    both["targets"][0]["variant"] = "a1"
    assert api.post("/v1/preview", json=both, headers=AUTH).status_code == 422
    top_src = bundle_doc(2)
    top_src["targets"][0]["source_url"] = "https://www.genemedi.cn/blog/x"
    assert api.post("/v1/preview", json=top_src, headers=AUTH).status_code == 422

    # Articles on non-wechat channel rejected
    non_wx = bundle_doc(2)
    non_wx["targets"][0].update(channel="blog", account="genemedi", action="draft")
    assert api.post("/v1/preview", json=non_wx, headers=AUTH).status_code == 422

    # Missing cover on sub-article rejected
    no_cov = bundle_doc(2)
    del no_cov["variants"]["a2"]["cover_asset_id"]
    assert api.post("/v1/preview", json=no_cov, headers=AUTH).status_code == 422


def test_wechat_multi_article_draft_revise_promote_mass_and_callback(service, wx, monkeypatch):
    import hashlib as _hashlib
    api, store, img = service
    monkeypatch.setenv("WECHAT_CALLBACK_TOKEN", "cb-secret-multi")

    def doc_for(revision, action, n, suffix=""):
        return {
            "content_id": "bundle/2026-12-16",
            "revision": revision,
            "variants": {
                f"a{i}": {"lang": "zh", "title": f"多图文第{i}篇{suffix}", "author": "GeneMedi",
                          "digest": f"摘要{i}", "body": f"内容 {i} ![图]({img})", "cover_asset_id": img}
                for i in range(1, n + 1)
            },
            "targets": [{
                "id": "wx-multi",
                "channel": "wechat",
                "account": "genemedi",
                "action": action,
                "articles": [
                    {"variant": f"a{i}", "source_url": f"https://www.genemedi.cn/blog/m{i}"}
                    for i in range(1, n + 1)
                ],
            }],
        }

    # 1. Create 3-article draft
    pub1 = submit(api, doc_for("1", "draft", 3), "multi-r1-draft")
    drain(store)
    t1 = api.get(pub1, headers=AUTH).json["targets"][0]
    assert t1["state"] == "drafted" and t1["receipt"]["article_count"] == 3
    assert wx["genemedi"].create_draft.call_count == 1
    assert len(wx["genemedi"].create_draft.call_args[0][0]) == 3

    # 2. Revise same count (3 articles) -> updates indices 0, 1, 2 in place
    pub2 = submit(api, doc_for("2", "draft", 3, suffix="修订"), "multi-r2-draft")
    drain(store)
    assert api.get(pub2, headers=AUTH).json["targets"][0]["state"] == "drafted"
    assert wx["genemedi"].create_draft.call_count == 1
    assert wx["genemedi"].update_draft.call_count == 3
    assert [c[0][1] for c in wx["genemedi"].update_draft.call_args_list] == [0, 1, 2]

    # 3. Revise different count (2 articles) -> creates fresh draft
    pub3 = submit(api, doc_for("3", "draft", 2), "multi-r3-draft")
    drain(store)
    t3 = api.get(pub3, headers=AUTH).json["targets"][0]
    assert t3["state"] == "drafted" and t3["receipt"]["article_count"] == 2
    assert wx["genemedi"].create_draft.call_count == 2
    assert len(wx["genemedi"].create_draft.call_args[0][0]) == 2

    # 4. Promote same revision draft -> mass (reuses media_id, no extra create_draft)
    pub4 = submit(api, doc_for("3", "mass", 2), "multi-r3-mass")
    drain(store)
    assert wx["genemedi"].create_draft.call_count == 2
    assert wx["genemedi"].send_mass_all.call_count == 1
    assert api.get(pub4, headers=AUTH).json["targets"][0]["state"] == "processing"

    # 5. MASSSENDJOBFINISH callback with 2 article URLs completes target with both URLs
    ts, nonce = "1733999000", "n999"
    sig = _hashlib.sha1("".join(sorted(["cb-secret-multi", ts, nonce])).encode()).hexdigest()
    xml_body = (
        "<xml><MsgType><![CDATA[event]]></MsgType>"
        "<Event><![CDATA[MASSSENDJOBFINISH]]></Event>"
        "<MsgID>3147494172</MsgID><Status><![CDATA[send success]]></Status>"
        "<ArticleUrlResult><Count>2</Count><ResultList>"
        "<item><ArticleIdx>1</ArticleIdx><ArticleUrl><![CDATA[http://mp.weixin.qq.com/s/head1]]></ArticleUrl></item>"
        "<item><ArticleIdx>2</ArticleIdx><ArticleUrl><![CDATA[http://mp.weixin.qq.com/s/sub2]]></ArticleUrl></item>"
        "</ResultList></ArticleUrlResult></xml>"
    )
    cb = api.post(f"/v1/callbacks/wechat/genemedi?signature={sig}&timestamp={ts}&nonce={nonce}", data=xml_body)
    assert cb.status_code == 200
    t4 = api.get(pub4, headers=AUTH).json["targets"][0]
    assert t4["state"] == "published"
    assert t4["receipt"]["url"] == "https://mp.weixin.qq.com/s/head1"
    assert t4["receipt"]["article_urls"] == ["https://mp.weixin.qq.com/s/head1", "https://mp.weixin.qq.com/s/sub2"]
    assert t4["receipt"]["article_count"] == 2

    # 6. Notice / digest card labels multi-article bundle cleanly
    entries = [(doc_for("3", "mass", 2)["targets"][0] | {"copy": {"title": "多图文第1篇"}, "articles": [{}, {}]},
                "wx-multi", "published", t4["receipt"]["url"], None, None)]
    assert "多图文共 2 篇" in notices.format_notice(entries)
    card = notices.build_digest_card(entries)
    assert any("多图文共 2 篇" in str(el) for el in card["elements"])


def test_wechat_multi_article_freepublish_collects_all_urls(service, wx):
    api, store, img = service
    doc = {
        "content_id": "bundle/free-1",
        "revision": "1",
        "variants": {
            "a1": {"lang": "zh", "title": "头条", "body": "正文1", "cover_asset_id": img},
            "a2": {"lang": "zh", "title": "次条", "body": "正文2", "cover_asset_id": img},
        },
        "targets": [{
            "id": "wx-pub",
            "channel": "wechat",
            "account": "tarmart",
            "action": "publish",
            "articles": [{"variant": "a1"}, {"variant": "a2"}],
        }],
    }
    pub = submit(api, doc, "multi-free-1")
    run_one(store)
    wx["tarmart"].publication_status.return_value = {
        "publish_status": 0,
        "article_id": "art-multi-1",
        "article_detail": {"item": [
            {"idx": 1, "article_url": "http://mp.weixin.qq.com/s/free1"},
            {"idx": 2, "article_url": "http://mp.weixin.qq.com/s/free2"},
        ]},
    }
    with store.db(True) as db:
        db.execute("UPDATE deliveries SET due=0")
    drain(store)
    t = api.get(pub, headers=AUTH).json["targets"][0]
    assert t["state"] == "published"
    assert t["receipt"]["url"] == "https://mp.weixin.qq.com/s/free1"
    assert t["receipt"]["article_urls"] == ["https://mp.weixin.qq.com/s/free1", "https://mp.weixin.qq.com/s/free2"]
    assert t["receipt"]["article_count"] == 2
