"""dashboard API 测试：/api/health 与 /api/articles（含质量 + 投放概览）+ /api/upload。

用临时库注入 db.database 单例 + Flask test client。
"""
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db.database as dbmod
from db.database import DatabaseManager, JobStatus

import app as appmod
from utils import panel_runner as pr
from utils.source_pdf_store import PublishedSourcePdf


class TestDashboardApi(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_instance = dbmod._instance
        db = DatabaseManager(database_url=f"sqlite:///{(Path(self._tmp.name) / 't.db').as_posix()}")
        dbmod._instance = db   # 让 get_db_manager() 返回这个临时库
        task = db.get_or_create_task("t")
        jpk = db.upsert_job(
            task.id, "job1", pdf_path="p", template_id="aav_x", product_id="purprox",
            status=JobStatus.GENERATED,
        ).id
        db.upsert_article(
            jpk, title="测试标题", content_dir="x",
            markdown_health_score=100, tonal_score=100, publish_blocked=False,
            model="deepseek-chat", prompt_tokens=1_000_000, completion_tokens=0,
        )
        db.upsert_distribution(
            jpk, "wechat", account="aav", lang="zh",
            publish_status="published", wechat_media_id="m1",
        )
        self.db = db
        self.client = appmod.create_app(testing=True).test_client()

    def tearDown(self):
        self.db.engine.dispose()
        dbmod._instance = self._orig_instance
        self._tmp.cleanup()

    def test_archive_switch_pauses_both_input_routes(self):
        with patch.dict(os.environ, {"LEGACY_PDF_INTAKE": "paused"}):
            for route in ("/api/upload", "/api/editorial/upload"):
                self.assertEqual(self.client.post(route).status_code, 409)
            self.assertEqual(self.client.get("/api/health").status_code, 200)

    def test_health(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["status"], "ok")

    def test_image_repair_checks_business_line_before_writing(self):
        with patch("utils.panel_runner.list_sources", return_value=self._access_lines()), patch(
                "utils.wechat_draft_repair.repair_images", return_value={"ok": True, "verified": True}) as repair:
            denied = self.client.post("/api/wechat/repair-images", json={"job_id": "solidex-job"},
                                      headers={"X-GM-LAB-Username": "hqq"})
            self.assertEqual(denied.status_code, 403)
            repair.assert_not_called()
            allowed = self.client.post("/api/wechat/repair-images", json={"job_id": "aav-job"},
                                       headers={"X-GM-LAB-Username": "hqq"})
        self.assertEqual(allowed.status_code, 200)
        repair.assert_called_once_with(self.db, "aav-job")

    def test_image_repair_does_not_expose_remote_credentials(self):
        with patch("utils.wechat_draft_repair.repair_images", side_effect=RuntimeError("secret-token")):
            response = self.client.post("/api/wechat/repair-images", json={"job_id": "job1"})
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("secret-token", response.get_data(as_text=True))

    def test_inspect_existing_images_is_read_only_and_line_scoped(self):
        with patch('utils.panel_runner.list_sources', return_value=self._access_lines()), patch(
                'utils.wechat_draft_repair.repair_existing_images', return_value={'ok': True}) as inspect:
            denied = self.client.post('/api/wechat/inspect-image-repair', json={'job_id': 'solidex-job'},
                                      headers={'X-GM-LAB-Username': 'hqq'})
            self.assertEqual(denied.status_code, 403)
            inspect.assert_not_called()
            allowed = self.client.post('/api/wechat/inspect-image-repair',
                json={'job_id': 'aav-job', 'dry_run': False, 'repair_cover': True},
                headers={'X-GM-LAB-Username': 'hqq'})
            self.assertEqual(allowed.status_code, 200)
            inspect.assert_called_once_with(self.db, 'aav-job', dry_run=True, repair_cover=True)

    def test_formatting_repair_uses_same_business_line_guard(self):
        with patch('utils.panel_runner.list_sources', return_value=self._access_lines()), patch(
                'utils.wechat_draft_repair.repair_formatting', return_value={'ok': True, 'body_h1': False}) as repair:
            denied = self.client.post('/api/wechat/repair-formatting', json={'job_id': 'solidex-job'},
                                      headers={'X-GM-LAB-Username': 'hqq'})
            self.assertEqual(denied.status_code, 403)
            repair.assert_not_called()
            allowed = self.client.post('/api/wechat/repair-formatting', json={'job_id': 'aav-job'},
                                       headers={'X-GM-LAB-Username': 'hqq'})
            self.assertEqual(allowed.status_code, 200)
            self.assertFalse(allowed.get_json()['body_h1'])
            repair.assert_called_once_with(self.db, 'aav-job')

    def test_notice_retry_enforces_business_line_and_kicks_only_success(self):
        with patch("utils.panel_runner.list_sources", return_value=self._access_lines()), patch(
                "utils.blog_notifications.retry", return_value={"ok": True}) as retry, patch(
                "utils.auto_blog.kick") as kick:
            denied = self.client.post("/api/blog-notifications/retry", json={"job_id": "solidex-job"},
                                      headers={"X-GM-LAB-Username": "hqq"})
            self.assertEqual(denied.status_code, 403)
            retry.assert_not_called()
            kick.assert_not_called()
            allowed = self.client.post("/api/blog-notifications/retry", json={"job_id": "aav-job"},
                                       headers={"X-GM-LAB-Username": "hqq"})
        self.assertEqual(allowed.status_code, 202)
        retry.assert_called_once_with(self.db, "aav-job")
        kick.assert_called_once_with(self.db)

    def test_automatic_workflow_status_is_line_scoped(self):
        from db.database import AutoBlogTask
        with self.db.get_session() as session:
            for job_id, owner_line in (("aav-paper", "aav"), ("private-paper", "solidex")):
                session.add(AutoBlogTask(job_pk=self.db.find_job_pk("job1"), job_id=job_id,
                    lang="en", source_sha256=job_id, owner_line=owner_line, error=f"{job_id} error"))
            session.commit()
        with patch("utils.auto_blog.kick") as kick:
            response = self.client.get("/api/workflow/status", headers={"X-GM-LAB-Username": "hqq"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["auto"]["total"], 1)
        self.assertNotIn("private-paper", response.get_data(as_text=True))
        kick.assert_called_once()

    def test_wechat_preview_reads_actual_draft_without_local_markdown(self):
        with patch("app.WeChatClient") as factory:
            factory.return_value.get_draft.return_value = {"news_item": [{
                "content": '<p>微信后台修改后的内容</p><img src="https://example.com/figure.png"><section>产品模块</section>',
            }]}
            response = self.client.get("/preview/job1?wechat=1")
        self.assertEqual(response.status_code, 200)
        factory.assert_called_once_with(account="aav")
        factory.return_value.get_draft.assert_called_once_with("m1")
        text = response.get_data(as_text=True)
        self.assertIn("微信后台修改后的内容", text)
        self.assertIn("https://example.com/figure.png", text)
        self.assertIn("产品模块", text)
        factory.return_value.update_draft.assert_not_called()
        factory.return_value.create_draft.assert_not_called()

    def test_wechat_preview_failure_is_explicit_and_hides_remote_error(self):
        from utils.wechat_client import WeChatAPIError
        with patch("app.WeChatClient", side_effect=WeChatAPIError("sensitive-remote-response")):
            response = self.client.get("/preview/job1?wechat=1")
        text = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("暂时无法读取公众号草稿", text)
        self.assertNotIn("sensitive-remote-response", text)
        self.assertNotIn("[图片:", text)

    def test_wechat_preview_missing_draft_does_not_call_wechat(self):
        with patch.object(self.db, "latest_wechat_draft", return_value=None), patch("app.WeChatClient") as factory:
            response = self.client.get("/preview/job1?wechat=1")
        self.assertIn("尚无已提交的公众号草稿", response.get_data(as_text=True))
        factory.assert_not_called()

    def test_wechat_preview_empty_remote_content_is_explicit(self):
        with patch("app.WeChatClient") as factory:
            factory.return_value.get_draft.return_value = {"news_item": []}
            response = self.client.get("/preview/job1?wechat=1")
        self.assertIn("公众号草稿正文为空", response.get_data(as_text=True))

    def test_root_redirects_to_operator_page(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/operator"))

    def test_operator_page_is_minimal(self):
        r = self.client.get("/operator")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("operator.js", html)
        self.assertIn('href="https://lab.genemedi.cn/"', html)
        self.assertIn("返回 GM-LAB", html)
        self.assertNotIn("/admin", html)
        self.assertNotIn("管理员版", html)
        self.assertNotIn("文章 × 投放", html)
        self.assertNotIn("成本", html)

        js = self.client.get("/static/operator.js").get_data(as_text=True)
        self.assertIn('aav: "AAV"', js)
        self.assertIn('solidex: "Solidex"', js)
        self.assertIn("上传 PDF", js)
        self.assertIn("生成待审核内容", js)
        self.assertIn("row-pick", js)
        self.assertIn("needsAction", js)
        self.assertNotIn("confirm(", js)
        self.assertIn("/api/pdf/delete", js)
        self.assertIn("/api/workflow/${stage}/run", js)
        self.assertIn("TRANSLATION_LANGS", js)
        self.assertIn("expandedLanguageJobs", js)
        self.assertIn("details.open = expandedLanguageJobs.has(file.job_id)", js)
        self.assertIn("forceSources || active || wasActive", js)
        self.assertNotIn("const validKeys", js)

        self.assertIn("生成中文文章", html)
        self.assertIn("人工确认配图", html)
        self.assertNotIn("翻译选中内容", html)
        self.assertNotIn("发布选中内容", html)
        self.assertNotIn('id="status"', html)

    @staticmethod
    def _access_lines():
        return [
            {"line_id": "aav", "name": "AAV", "pdfs": [{"job_id": "aav-job", "pdf": "inputs/pdfs/AAVTx/aav.pdf"}]},
            {"line_id": "solidex", "name": "Solidex", "pdfs": [{"job_id": "solidex-job", "pdf": "inputs/pdfs/免疫客/solidex.pdf"}]},
        ]

    def test_operator_is_scoped_to_logged_in_business_user(self):
        with patch("utils.panel_runner.list_sources", return_value=self._access_lines()):
            solidex = self.client.get("/api/sources", headers={"X-GM-LAB-Username": "jhh"})
            aav = self.client.get("/api/sources", headers={"X-GM-LAB-Username": "hqq"})

        self.assertEqual([line["line_id"] for line in solidex.get_json()["lines"]], ["solidex"])
        self.assertEqual([line["line_id"] for line in aav.get_json()["lines"]], ["aav"])
        page = self.client.get("/operator", headers={"X-GM-LAB-Username": "jhh"}).get_data(as_text=True)
        self.assertIn("Solidex 内容工作台", page)
        self.assertIn("当前用户：jhh", page)

    def test_direct_line_entry_scopes_followup_requests_without_gm_lab_header(self):
        app = appmod.create_app(testing=False)
        client = app.test_client()
        with patch("utils.panel_runner.list_sources", return_value=self._access_lines()):
            entry = client.get("/solidex")
            sources = client.get("/api/sources")

        self.assertEqual(entry.status_code, 200)
        self.assertIn("Solidex 内容工作台", entry.get_data(as_text=True))
        self.assertIn("gm_article_line=solidex", entry.headers["Set-Cookie"])
        self.assertEqual(sources.status_code, 200)
        self.assertEqual(sources.get_json()["username"], "jhh")
        self.assertEqual(
            [line["line_id"] for line in sources.get_json()["lines"]],
            ["solidex"],
        )

    def test_direct_line_cookie_cannot_operate_other_line(self):
        app = appmod.create_app(testing=False)
        client = app.test_client()
        client.get("/solidex")
        with patch("utils.panel_runner.list_sources", return_value=self._access_lines()), patch(
            "utils.panel_runner.start_run"
        ) as start_run:
            response = client.post(
                "/api/run",
                json={"line_id": "aav", "pdfs": ["inputs/pdfs/AAVTx/aav.pdf"]},
            )

        self.assertEqual(response.status_code, 403)
        start_run.assert_not_called()

    def test_direct_ip_root_offers_line_selection(self):
        app = appmod.create_app(testing=False)
        response = app.test_client().get("/")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('href="/solidex"', html)
        self.assertIn('href="/aav"', html)

    def test_unknown_user_is_denied(self):
        response = self.client.get("/api/sources", headers={"X-GM-LAB-Username": "someone-else"})
        self.assertEqual(response.status_code, 403)
        self.assertIn("无权访问", response.get_json()["error"])

    def test_cross_line_generation_is_denied_before_runner(self):
        with patch("utils.panel_runner.list_sources", return_value=self._access_lines()), patch(
            "utils.panel_runner.start_run"
        ) as start_run:
            response = self.client.post(
                "/api/run",
                headers={"X-GM-LAB-Username": "jhh"},
                json={"line_id": "aav", "pdfs": ["inputs/pdfs/AAVTx/aav.pdf"]},
            )

        self.assertEqual(response.status_code, 403)
        start_run.assert_not_called()

    def test_cross_line_translation_is_denied_before_worker(self):
        with patch("utils.panel_runner.list_sources", return_value=self._access_lines()), patch(
            "utils.workflow_runner.start_workflow"
        ) as start_workflow:
            response = self.client.post(
                "/api/workflow/translate/run",
                headers={"X-GM-LAB-Username": "jhh"},
                json={"selections": [{"job_id": "aav-job", "lang": "en"}]},
            )

        self.assertEqual(response.status_code, 403)
        start_workflow.assert_not_called()

    def test_same_line_workflow_records_business_owner(self):
        with patch("utils.panel_runner.list_sources", return_value=self._access_lines()), patch(
            "utils.workflow_runner.start_workflow", return_value={"ok": True}
        ) as start_workflow:
            response = self.client.post(
                "/api/workflow/translate/run",
                headers={"X-GM-LAB-Username": "hqq"},
                json={"selections": [{"job_id": "aav-job", "lang": "en"}]},
            )

        self.assertEqual(response.status_code, 202)
        start_workflow.assert_called_once_with(
            "translate",
            [{"job_id": "aav-job", "lang": "en"}],
            owner_line="aav",
            owner_username="hqq",
        )

    def test_cross_line_preview_is_denied(self):
        with patch("utils.panel_runner.list_sources", return_value=self._access_lines()):
            response = self.client.get(
                "/preview/solidex-job",
                headers={"X-GM-LAB-Username": "hqq"},
            )

        self.assertEqual(response.status_code, 403)

    def test_admin_page_keeps_full_dashboard(self):
        r = self.client.get("/admin")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn('href="https://lab.genemedi.cn/"', html)
        self.assertIn("返回 GM-LAB", html)
        self.assertIn("内容发布流水线", html)
        self.assertIn("CMS 发布", html)

    def test_articles_overview(self):
        r = self.client.get("/api/articles")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["total"], 1)
        art = data["articles"][0]
        self.assertEqual(art["job_id"], "job1")
        self.assertEqual(art["markdown_health_score"], 100)
        self.assertFalse(art["publish_blocked"])
        self.assertEqual(len(art["distributions"]), 1)
        self.assertEqual(art["distributions"][0]["publish_status"], "published")
        self.assertEqual(data["stats"]["published"], 1)
        self.assertEqual(data["stats"]["blocked"], 0)
        # 成本：1M 输入 token × 默认 ¥2/M = ¥2.0（无 env 覆盖时）
        self.assertAlmostEqual(art["cost_cny"], 2.0, places=4)
        self.assertAlmostEqual(data["stats"]["cost_cny"], 2.0, places=2)
        self.assertIn("deepseek-chat", data["rates"])

    def test_blog_actions_reject_empty_selection(self):
        for path in ("/api/blog/translate", "/api/blog/publish"):
            response = self.client.post(path, json={"selections": []})
            self.assertEqual(response.status_code, 400)
            self.assertFalse(response.get_json()["ok"])

    def test_workflow_actions_reject_empty_selection(self):
        for path in ("/api/workflow/translate/run", "/api/workflow/publish/run"):
            response = self.client.post(path, json={"selections": []})
            self.assertEqual(response.status_code, 400)
            self.assertFalse(response.get_json()["ok"])

    def test_workflow_preflight_does_not_expose_secrets(self):
        configured = {
            "DEEPSEEK_API_KEY": "translation-secret",
            "GENEMEDI_BLOG_USER": "cms-user",
            "GENEMEDI_BLOG_PASSWORD": "cms-secret",
            "GENEMEDI_BLOG_CHINESE_LANGCODE": "zh-hans",
            "ALIYUN_OSS_ACCESS_KEY_ID": "oss-key",
            "ALIYUN_OSS_ACCESS_KEY_SECRET": "oss-secret",
            "ALIYUN_OSS_ENDPOINT": "oss-cn-shanghai.aliyuncs.com",
            "ALIYUN_OSS_BUCKET": "bucket",
            "ALIYUN_OSS_CDN_BASE_URL": "https://img.example.com",
            "SOURCE_PDF_STORAGE": "ssh",
            "SOURCE_PDF_SSH_HOST": "example.com",
            "SOURCE_PDF_SSH_USER": "uploader",
            "SOURCE_PDF_SSH_PRIVATE_KEY": "/secure/key",
            "SOURCE_PDF_SSH_KNOWN_HOSTS": "/secure/known_hosts",
            "SOURCE_PDF_SSH_REMOTE_DIR": "/srv/papers",
            "SOURCE_PDF_PUBLIC_BASE_URL": "https://pdf.genemedi.net",
        }
        with patch.dict(os.environ, configured, clear=True):
            response = self.client.get("/api/workflow/preflight")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["translation"]["configured"])
        self.assertTrue(data["cms"]["configured"])
        self.assertEqual(data["cms"]["missing"], [])
        self.assertTrue(data["source_pdf"]["configured"])
        self.assertEqual(data["source_pdf"]["mode"], "ssh")
        self.assertEqual(data["translation_languages"], ["en", "ja", "ko", "ru"])
        body = response.get_data(as_text=True)
        self.assertNotIn("translation-secret", body)
        self.assertNotIn("cms-secret", body)
        self.assertNotIn("oss-secret", body)

    def test_workflow_preflight_lists_missing_variable_names_only(self):
        with patch.dict(os.environ, {}, clear=True):
            response = self.client.get("/api/workflow/preflight")
        data = response.get_json()
        self.assertFalse(data["cms"]["configured"])
        self.assertIn("GENEMEDI_BLOG_USER", data["cms"]["missing"])
        self.assertNotIn("cms-secret", response.get_data(as_text=True))

    def test_source_pdf_provision_returns_public_identity_only(self):
        with patch(
            "utils.source_pdf_store.provision_source_pdf_ssh",
            return_value={"public_key": "ssh-ed25519 PUBLIC", "fingerprint": "SHA256:test"},
        ):
            response = self.client.post("/api/source-pdf/provision")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["public_key"], "ssh-ed25519 PUBLIC")
        self.assertNotIn("private", response.get_data(as_text=True).lower())

    def test_source_pdf_publish_persists_verified_url_without_drafting(self):
        class Store:
            def upload(self, path):
                self.path = path
                return PublishedSourcePdf(
                    "https://www.genemedi.net/uploads/papers/ab/hash.pdf", "a" * 64, 123,
                )

        store = Store()
        with patch("utils.source_pdf_store.create_source_pdf_store", return_value=store):
            response = self.client.post("/api/source-pdf/publish", json={"job_id": "job1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["url"], "https://www.genemedi.net/uploads/papers/ab/hash.pdf")
        job = self.db.get_job(self.db.find_job_pk("job1"))
        self.assertEqual(job.source_pdf_sha256, "a" * 64)
        self.assertEqual(job.source_pdf_size, 123)

    def test_source_pdf_link_can_patch_existing_draft_and_append_guide(self):
        job_pk = self.db.find_job_pk("job1")
        self.db.update_job_source_pdf(
            job_pk,
            url="https://www.genemedi.net/uploads/papers/ab/hash.pdf",
            sha256="a" * 64,
            size=123,
        )

        class FakeClient:
            updated = []

            def __init__(self, account):
                self.account = account

            def get_draft(self, _media_id):
                source = self.updated[-1][2]["content_source_url"] if self.updated else ""
                content = self.updated[-1][2]["content"] if self.updated else "<p>原正文</p>"
                return {"news_item": [{
                    "title": "原题", "author": "免疫客", "digest": "摘要",
                    "content": content, "thumb_media_id": "thumb",
                    "show_cover_pic": 1, "need_open_comment": 0,
                    "only_fans_can_comment": 0, "content_source_url": source,
                }]}

            def update_draft(self, media_id, index, payload):
                self.updated.append((media_id, index, payload))

        FakeClient.updated = []
        def append_guide(html, _client, _account):
            return html + '<img src="https://img.test/guide.png">', "https://img.test/guide.png"

        with patch("utils.wechat_client.WeChatClient", FakeClient), patch.object(
            appmod, "append_source_pdf_guide", side_effect=append_guide,
        ), patch.object(
            appmod, "resolve_published_blog_url",
            return_value="https://genemedi.cn/blog/job1-zh",
        ):
            response = self.client.post(
                "/api/source-pdf/apply-to-draft", json={"job_id": "job1"},
            )
        self.assertEqual(response.status_code, 200)
        payload = FakeClient.updated[0][2]
        self.assertEqual(
            payload["content"],
            '<p>原正文</p><img src="https://img.test/guide.png">',
        )
        self.assertEqual(payload["thumb_media_id"], "thumb")
        self.assertEqual(
            payload["content_source_url"],
            "https://genemedi.cn/blog/job1-zh",
        )
        self.assertEqual(
            response.get_json()["source_pdf_url"],
            "https://www.genemedi.net/uploads/papers/ab/hash.pdf",
        )
        self.assertEqual(response.get_json()["source_pdf_guide_url"], "https://img.test/guide.png")

    def test_source_pdf_apply_requires_published_chinese_blog(self):
        job_pk = self.db.find_job_pk("job1")
        self.db.update_job_source_pdf(
            job_pk,
            url="https://www.genemedi.net/uploads/papers/ab/hash.pdf",
            sha256="a" * 64,
            size=123,
        )
        response = self.client.post(
            "/api/source-pdf/apply-to-draft", json={"job_id": "job1"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("中文 Blog 未就绪", response.get_json()["error"])


class TestUploadApi(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved_pdfs, pr.PDFS_DIR = pr.PDFS_DIR, Path(self._tmp.name)
        self._saved_archived_pdfs, pr.ARCHIVED_PDFS_DIR = (
            pr.ARCHIVED_PDFS_DIR,
            Path(self._tmp.name) / "archived_pdfs",
        )
        self.client = appmod.create_app(testing=True).test_client()

    def tearDown(self):
        pr.PDFS_DIR = self._saved_pdfs
        pr.ARCHIVED_PDFS_DIR = self._saved_archived_pdfs
        self._tmp.cleanup()

    def test_upload_ok(self):
        r = self.client.post("/api/upload", data={
            "line_id": "solidex",
            "file": (io.BytesIO(b"%PDF-1.7\n%x\n"), "新文章.pdf"),
        }, content_type="multipart/form-data")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["results"][0]["name"], "新文章.pdf")
        self.assertTrue((pr.PDFS_DIR / "免疫客" / "新文章.pdf").exists())

    def test_delete_pending_pdf_ok(self):
        upload = self.client.post("/api/upload", data={
            "line_id": "solidex",
            "file": (io.BytesIO(b"%PDF-1.7\n%x\n"), "待删.pdf"),
        }, content_type="multipart/form-data").get_json()

        r = self.client.post("/api/pdf/delete", json={
            "line_id": "solidex",
            "pdf": upload["results"][0]["pdf"],
        })

        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["ok"], body)
        self.assertFalse((pr.PDFS_DIR / "免疫客" / "待删.pdf").exists())

    def test_archive_pdf_ok(self):
        upload = self.client.post("/api/upload", data={
            "line_id": "solidex",
            "file": (io.BytesIO(b"%PDF-1.7\n%x\n"), "待归档.pdf"),
        }, content_type="multipart/form-data").get_json()

        r = self.client.post("/api/pdf/archive", json={
            "line_id": "solidex",
            "pdf": upload["results"][0]["pdf"],
            "batch": "20260904-pending-clear",
        })

        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["ok"], body)
        self.assertFalse((pr.PDFS_DIR / "免疫客" / "待归档.pdf").exists())
        self.assertTrue(
            (pr.ARCHIVED_PDFS_DIR / "20260904-pending-clear" /
             "solidex" / "待归档.pdf").exists()
        )

    def test_upload_bad_content_is_json_error(self):
        r = self.client.post("/api/upload", data={
            "line_id": "solidex",
            "file": (io.BytesIO(b"not a pdf"), "x.pdf"),
        }, content_type="multipart/form-data")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertFalse(body["ok"])
        self.assertIn("PDF", body["results"][0]["error"])

    def test_upload_no_file_400(self):
        r = self.client.post("/api/upload", data={"line_id": "solidex"},
                             content_type="multipart/form-data")
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.get_json()["ok"])

    def test_too_large_returns_json(self):
        app = appmod.create_app(testing=True)
        app.config["MAX_CONTENT_LENGTH"] = 16  # 强制触发 413
        client = app.test_client()
        r = client.post("/api/upload", data={
            "line_id": "solidex",
            "file": (io.BytesIO(b"%PDF-1.7\n" + b"0" * 100), "big.pdf"),
        }, content_type="multipart/form-data")
        self.assertEqual(r.status_code, 413)
        body = r.get_json()  # 关键：413 也回 JSON（前端能给明确提示）
        self.assertIsNotNone(body)
        self.assertFalse(body["ok"])

    def test_cancel_run_endpoint_returns_json_when_idle(self):
        r = self.client.post("/api/run/cancel")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertIsNotNone(body)
        self.assertFalse(body["ok"])
        self.assertIn("没有", body["error"])


if __name__ == "__main__":
    unittest.main()
