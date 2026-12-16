"""wechat-article dashboard —— 轻量服务端渲染（vanilla，无 React / 无前端构建）。

借鉴 target-running 的 app 结构（create_app 工厂 + 文章列表 API + markdown 预览页），
适配本项目的 article / distribution / 质量闸字段。

端点：
    GET /                  流水线看板（内容 × 投放）
    GET /api/health        健康检查
    GET /api/articles      文章 + 投放 + 质量概览（JSON）
    GET /preview/<job_id>  渲染基准正文 markdown 供人工 review

跑：python app.py  → http://127.0.0.1:5000
"""
from __future__ import annotations

import os
import re
import sys
import secrets
import time
from pathlib import Path
from datetime import timedelta
from urllib.parse import urlencode

import markdown as md_lib
from flask import Flask, abort, jsonify, make_response, redirect, render_template, request, send_file, session, url_for

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from db.database import get_db_manager
from utils.blog_urls import BlogUrlError, resolve_published_blog_url
from utils.wechat_client import WeChatClient, WeChatAPIError
from utils.wechat_template_assets import (
    TemplateAssetError,
    append_source_pdf_guide,
    contains_source_pdf_guide,
)


_MAX_UPLOAD_BYTES = 200 * 1024 * 1024  # 单次上传上限（图多的论文 PDF 可能上百 MB）
_USER_LINE_ACCESS = {
    "jhh": frozenset({"solidex"}),
    "hqq": frozenset({"aav"}),
}
_LINE_LABELS = {"solidex": "Solidex", "aav": "AAV"}
_DIRECT_LINE_USERS = {"solidex": "jhh", "aav": "hqq"}
_DIRECT_LINE_COOKIE = "gm_article_line"


def create_app(testing: bool = False) -> Flask:
    app = Flask(__name__)
    app.config["TESTING"] = testing
    app.config["MAX_CONTENT_LENGTH"] = _MAX_UPLOAD_BYTES
    from utils.editorial_runner import enabled as editorial_enabled
    app.config['EDITORIAL_WORKBENCH'] = editorial_enabled()
    from utils import lab_sso
    app.secret_key = 'article-test-session-key' if testing else lab_sso.session_secret()
    app.config.update(SESSION_COOKIE_NAME='gm_article_session', SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE='Lax', PERMANENT_SESSION_LIFETIME=timedelta(hours=1),
                      TRUST_PROXY_IDENTITY=testing)

    def _proxy_username():
        # Direct LAN clients cannot establish an audit identity by forging a header.
        if app.config['TRUST_PROXY_IDENTITY']:
            return str(request.headers.get('X-GM-LAB-Username') or '').strip().lower()
        return ''

    def _review_identity():
        return lab_sso.username(session) or _proxy_username()

    @app.before_request
    def _editorial_legacy_boundary():
        if (request.method == 'POST' and request.path in {'/api/upload', '/api/editorial/upload'}
                and os.getenv('LEGACY_PDF_INTAKE', 'enabled').lower() == 'paused'):
            return jsonify(ok=False, error='PDF 新稿入口已归档，请将已审核成稿提交至多渠道发布器。'), 409
        if (app.config['EDITORIAL_WORKBENCH'] and request.path.startswith('/api/')
                and not request.path.startswith('/api/editorial/') and request.method not in {'GET', 'HEAD', 'OPTIONS'}):
            return jsonify(ok=False, error='工作台已升级，请从新版编辑审核页面保存并发布。旧发布入口已停用。'), 409

    @app.get('/auth/start')
    def article_auth_start():
        state = secrets.token_urlsafe(32)
        session['lab_login'] = {'state': state, 'expires_at': time.time() + 300,
                                'next': lab_sso.safe_next(request.args.get('next'))}
        response = redirect(lab_sso.LAB_URL + '/sso/article?' + urlencode({'state': state}))
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    @app.get('/auth/callback')
    def article_auth_callback():
        pending = session.pop('lab_login', None)
        state, ticket = request.args.get('state', ''), request.args.get('ticket', '')
        if (not isinstance(pending, dict) or pending.get('expires_at', 0) <= time.time()
                or not secrets.compare_digest(str(pending.get('state', '')), state)
                or not 32 <= len(ticket) <= 128):
            abort(400, description='登录状态已失效，请重新从 GM-LAB 进入')
        try:
            identity = lab_sso.exchange(ticket)
        except Exception:
            abort(502, description='GM-LAB 登录核验未完成，请重新登录后重试')
        session.clear()
        session['lab_identity'] = identity
        session.permanent = True
        _line_access()
        response = redirect(lab_sso.safe_next(pending.get('next')))
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    def _direct_line() -> str:
        line_id = str(request.cookies.get(_DIRECT_LINE_COOKIE) or "").strip().lower()
        return line_id if line_id in _DIRECT_LINE_USERS else ""

    def _username() -> str:
        username = _review_identity()
        if not username:
            username = _DIRECT_LINE_USERS.get(_direct_line(), "")
        if testing and not username:
            return "admin"
        if not username:
            abort(401)
        return username

    def _admin_users() -> set[str]:
        configured = os.getenv("GM_BLOG_ADMIN_USERS", "admin")
        return {item.strip().lower() for item in configured.split(",") if item.strip()}

    def _line_access() -> set[str] | None:
        username = _username()
        if username in _admin_users():
            return None
        allowed = _USER_LINE_ACCESS.get(username)
        if not allowed:
            abort(403)
        return set(allowed)

    def _require_admin() -> None:
        if _username() not in _admin_users():
            abort(403)

    def _require_line(line_id: str) -> str:
        normalized = str(line_id or "").strip().lower()
        allowed = _line_access()
        if not normalized or (allowed is not None and normalized not in allowed):
            abort(403)
        return normalized

    def _visible_source_lines() -> list[dict]:
        from utils.panel_runner import list_sources
        lines = list_sources()
        allowed = _line_access()
        if allowed is None:
            return lines
        return [line for line in lines if line.get("line_id") in allowed]

    def _job_line_index() -> dict[str, str]:
        from utils.panel_runner import list_sources
        return {
            str(file.get("job_id") or ""): str(line.get("line_id") or "")
            for line in list_sources()
            for file in line.get("pdfs", [])
            if file.get("job_id")
        }

    def _require_job(job_id: str) -> str:
        normalized = str(job_id or "").strip()
        line_id = _job_line_index().get(normalized)
        allowed = _line_access()
        if allowed is None:
            return line_id or "admin"
        if not line_id:
            abort(404)
        if line_id not in allowed:
            abort(403)
        return line_id

    def _require_selections(selections: list) -> str:
        lines = {_require_job(str(item.get("job_id") or "")) for item in selections if isinstance(item, dict)}
        if not lines:
            abort(400)
        return next(iter(lines)) if len(lines) == 1 else "admin"

    @app.errorhandler(401)
    @app.errorhandler(403)
    def _access_denied(error):
        if request.path.startswith("/api/"):
            message = "未识别到 GM-LAB 登录用户" if error.code == 401 else "无权访问该业务线"
            return jsonify({"ok": False, "error": message}), error.code
        return render_template("access_denied.html", code=error.code), error.code

    @app.errorhandler(413)
    def _too_large(_e):
        # 超过 MAX_CONTENT_LENGTH 时 Flask 默认回 HTML；改回 JSON，前端能给出明确提示
        return jsonify({"ok": False, "error": f"文件超过 {_MAX_UPLOAD_BYTES // (1024 * 1024)}MB 上限"}), 413

    @app.get("/api/health")
    def health():
        return jsonify({"status": "ok"})

    @app.get("/")
    def index():
        if app.config['EDITORIAL_WORKBENCH']:
            return redirect(url_for('editorial_page'))
        if not _review_identity() and not _direct_line() and not testing:
            return render_template("line_select.html", lines=_LINE_LABELS)
        return redirect(url_for("operator"))

    @app.get("/select-line")
    def select_line():
        if app.config['EDITORIAL_WORKBENCH']:
            return redirect(url_for('editorial_page'))
        return render_template("line_select.html", lines=_LINE_LABELS)

    def _direct_operator(line_id: str):
        if app.config['EDITORIAL_WORKBENCH']:
            return redirect(url_for('editorial_page',line_id=line_id))
        response = make_response(render_template(
            "operator.html",
            username=_DIRECT_LINE_USERS[line_id],
            line_id=line_id,
            line_label=_LINE_LABELS[line_id],
            direct_mode=True,
        ))
        response.set_cookie(
            _DIRECT_LINE_COOKIE,
            line_id,
            max_age=30 * 24 * 60 * 60,
            httponly=True,
            samesite="Lax",
            path="/",
        )
        return response

    @app.get("/solidex")
    def direct_solidex():
        return _direct_operator("solidex")

    @app.get("/aav")
    def direct_aav():
        return _direct_operator("aav")

    @app.get("/operator")
    def operator():
        if app.config['EDITORIAL_WORKBENCH']:
            return redirect(url_for('editorial_page'))
        username = _username()
        allowed = _line_access()
        line_id = next(iter(allowed)) if allowed and len(allowed) == 1 else ""
        return render_template(
            "operator.html",
            username=username,
            line_id=line_id,
            line_label=_LINE_LABELS.get(line_id, "全部业务线"),
            direct_mode=bool(_direct_line() and not _review_identity()),
        )

    @app.get("/admin")
    def dashboard():
        _require_admin()
        return render_template("dashboard.html")

    @app.get("/api/articles")
    def api_articles():
        from utils.pricing import article_cost_cny, rate_card
        allowed = _line_access()
        page = max(1, request.args.get("page", 1, type=int))
        page_size = max(1, min(200, request.args.get("page_size", 100, type=int)))
        if allowed is None:
            items, total = get_db_manager().list_article_overview(page=page, page_size=page_size)
        else:
            visible_jobs = {job_id for job_id, line_id in _job_line_index().items() if line_id in allowed}
            all_items, _ = get_db_manager().list_article_overview(page=1, page_size=10000)
            all_items = [item for item in all_items if item.get("job_id") in visible_jobs]
            total = len(all_items)
            start = (page - 1) * page_size
            items = all_items[start:start + page_size]
        for it in items:  # 每篇估算 LLM 生成成本（CNY）
            it["cost_cny"] = round(
                article_cost_cny(it.get("model"), it.get("prompt_tokens"), it.get("completion_tokens")), 4,
            )
        stats = {
            "total": total,
            "generated": sum(1 for i in items if i.get("title")),
            "blocked": sum(1 for i in items if i.get("publish_blocked")),
            "published": sum(
                1 for i in items
                if any(d.get("publish_status") == "published" for d in i.get("distributions", []))
            ),
            "cost_cny": round(sum(i.get("cost_cny", 0.0) for i in items), 2),
            "tokens": sum(i.get("total_tokens", 0) for i in items),
        }
        return jsonify({
            "articles": items, "page": page, "page_size": page_size,
            "total": total, "stats": stats, "rates": rate_card(),
        })

    @app.post("/api/blog/translate")
    def api_blog_translate():
        from utils.blog_pipeline import BlogWorkflow, run_batch
        data = request.get_json(silent=True) or {}
        selections = data.get("selections")
        if not isinstance(selections, list) or not selections:
            return jsonify({"ok": False, "error": "请至少选择一篇英文文章"}), 400
        _require_selections(selections)
        return jsonify(run_batch(BlogWorkflow(get_db_manager()), selections, "translate"))

    @app.post("/api/blog/publish")
    def api_blog_publish():
        from utils.blog_pipeline import BlogWorkflow, run_batch
        data = request.get_json(silent=True) or {}
        selections = data.get("selections")
        if not isinstance(selections, list) or not selections:
            return jsonify({"ok": False, "error": "请至少选择一篇待发布文章"}), 400
        _require_selections(selections)
        return jsonify(run_batch(BlogWorkflow(get_db_manager()), selections, "publish"))

    @app.post("/api/workflow/<stage>/run")
    def api_workflow_run(stage: str):
        from utils.workflow_runner import start_workflow
        data = request.get_json(silent=True) or {}
        selections = data.get("selections")
        if not isinstance(selections, list) or not selections:
            return jsonify({"ok": False, "error": "请至少选择一个可处理版本"}), 400
        owner_line = _require_selections(selections)
        result = start_workflow(stage, selections, owner_line=owner_line, owner_username=_username())
        return jsonify(result), (202 if result.get("ok") else 409)

    @app.get("/api/workflow/status")
    def api_workflow_status():
        from utils.workflow_runner import workflow_status
        allowed = _line_access()
        states = workflow_status()
        if allowed is not None:
            for state in states.values():
                owner_line = str(state.get("owner_line") or "")
                if owner_line and owner_line not in allowed:
                    state.update(current=None, errors=[], other_line_running=state.get("status") == "running")
                elif not owner_line:
                    current_job = str((state.get("current") or {}).get("job_id") or "")
                    if not current_job or _job_line_index().get(current_job) not in allowed:
                        state.update(current=None, errors=[])
        from utils import auto_blog
        try:
            if not app.config['EDITORIAL_WORKBENCH']:
                auto_blog.kick()
        except Exception:
            app.logger.exception("Automatic Blog worker launch failed; queue retained")
        states["auto"] = auto_blog.status(allowed=allowed)
        return jsonify(states)

    @app.post("/api/blog-notifications/retry")
    def api_blog_notification_retry():
        from utils import auto_blog, blog_notifications
        data = request.get_json(silent=True) or {}
        job_id = str(data.get("job_id") or "").strip()
        if not job_id:
            return jsonify({"ok": False, "error": "缺少 job_id"}), 400
        _require_job(job_id)
        db = get_db_manager()
        result = blog_notifications.retry(db, job_id)
        if result.get("ok"):
            try:
                auto_blog.kick(db)
            except Exception:
                app.logger.exception("Notification retry worker launch failed; queue retained")
        return jsonify(result), (202 if result.get("ok") else 409)

    @app.post("/api/source-pdf/provision")
    def api_source_pdf_provision():
        """One-time SSH identity bootstrap; never returns private-key material."""
        _require_admin()
        from utils.source_pdf_store import SourcePdfError, provision_source_pdf_ssh
        try:
            identity = provision_source_pdf_ssh()
        except SourcePdfError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500
        return jsonify({"ok": True, **identity})

    @app.post("/api/source-pdf/publish")
    def api_source_pdf_publish():
        """Publish one existing job's original PDF without touching its draft."""
        from utils.source_pdf_store import SourcePdfError, create_source_pdf_store
        data = request.get_json(silent=True) or {}
        job_id = str(data.get("job_id") or "").strip()
        if not job_id:
            return jsonify({"ok": False, "error": "缺少 job_id"}), 400
        _require_job(job_id)
        db = get_db_manager()
        job_pk = db.find_job_pk(job_id)
        db_job = db.get_job(job_pk) if job_pk is not None else None
        if db_job is None:
            return jsonify({"ok": False, "error": f"未知 job_id：{job_id}"}), 404
        try:
            published = create_source_pdf_store().upload(db_job.pdf_path)
        except SourcePdfError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 502
        db.update_job_source_pdf(
            job_pk, url=published.url, sha256=published.sha256, size=published.size,
        )
        return jsonify({
            "ok": True, "job_id": job_id, "url": published.url,
            "sha256": published.sha256, "size": published.size,
        })

    @app.post("/api/wechat/repair-formatting")
    @app.post("/api/wechat/repair-images")
    def api_wechat_repair_images():
        from utils.wechat_draft_repair import DraftImageRepairError, repair_images, repair_formatting
        data = request.get_json(silent=True) or {}
        job_id = str(data.get("job_id") or "").strip()
        if not job_id:
            return jsonify({"ok": False, "error": "缺少 job_id"}), 400
        _require_job(job_id)
        try:
            repair = repair_formatting if request.path.endswith('repair-formatting') else repair_images
            return jsonify(repair(get_db_manager(), job_id))
        except DraftImageRepairError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 409
        except Exception:
            # Remote exceptions may contain credentials; never echo them.
            return jsonify({"ok": False, "error": "草稿修复未确认，请先核对现有草稿和备份，不要盲目重试"}), 502

    @app.post("/api/wechat/inspect-image-repair")
    def api_wechat_inspect_image_repair():
        """Read-only remote draft preflight. Writes use the durable workflow."""
        from utils.wechat_draft_repair import DraftImageRepairError, repair_existing_images
        data = request.get_json(silent=True) or {}
        job_id = str(data.get('job_id') or '').strip()
        if not job_id:
            return jsonify({'ok': False, 'error': '缺少 job_id'}), 400
        _require_job(job_id)
        try:
            return jsonify(repair_existing_images(get_db_manager(), job_id, dry_run=True,
                                                   repair_cover=data.get('repair_cover') is True))
        except DraftImageRepairError as exc:
            return jsonify({'ok': False, 'error': str(exc)}), 409
        except Exception:
            return jsonify({'ok': False, 'error': '图片检查失败，未更新草稿'}), 502

    def _review_job(job_id: str):
        from utils.blog_pipeline import _build_source_job
        owner = _require_job(job_id)
        db = get_db_manager()
        job_pk = db.find_job_pk(job_id)
        record = db.get_job(job_pk) if job_pk is not None else None
        if record is None or db.get_article(job_pk) is None:
            abort(404)
        return _build_source_job(record), job_pk, owner

    def _real_reviewer() -> str:
        # 业务线快捷 cookie 只用于查看，不能成为审批身份。
        if not testing and not _review_identity():
            abort(401)
        return _username()

    def _package_id(value) -> str:
        if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
            abort(400)
        return value

    def _review_data() -> dict:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            abort(400, description='图片审核请求须为 JSON 对象')
        return data

    def _review_assets(manifest: dict) -> dict:
        assets = {}
        source_pdf = (manifest.get('source') or {}).get('pdf') or {}
        if source_pdf.get('path'):
            assets['source-pdf'] = source_pdf
        for category in ('figures', 'pages'):
            for index, item in enumerate(manifest.get(category) or []):
                if isinstance(item, dict) and item.get('path'):
                    assets[f'{category}-{index}'] = item
        if (manifest.get('cover') or {}).get('path'):
            assets['cover'] = manifest['cover']
        return assets

    def _review_payload(job_id: str, package: dict) -> dict:
        manifest = package.get('manifest') or {}
        bundle_id = package.get('bundle_id')
        payload = {'ok': True, 'job_id': job_id, 'bundle_id': bundle_id,
                   'status': package.get('status') or 'missing', 'reason': package.get('reason') or '',
                   'can_approve': bool(_review_identity()) or testing,
                   'reviewer': _username(), 'approval': package.get('approval'),
                   'paper_scope': manifest.get('paper_scope') or {},
                   'source_binding': (manifest.get('source') or {}).get('binding'),
                   'source_sha256': ((manifest.get('source') or {}).get('pdf') or {}).get('sha256'),
                   'figures': [], 'pages': [], 'cover': None, 'source_pdf_url': None}
        if not bundle_id or not re.fullmatch(r'[0-9a-f]{64}', bundle_id):
            return payload
        assets = _review_assets(manifest)
        for asset_id, item in assets.items():
            url = url_for('image_review_asset', job_id=job_id, package_id=bundle_id, relative=item['path'])
            if asset_id == 'source-pdf':
                payload['source_pdf_url'] = url
            elif asset_id == 'cover':
                payload['cover'] = {key: item.get(key) for key in ('width', 'height', 'sha256', 'transform')}
                payload['cover']['url'] = url
            else:
                entry = {key: item.get(key) for key in ('label', 'is_extended', 'caption', 'page', 'bbox', 'width', 'height', 'sha256')}
                entry['url'] = url
                if asset_id.startswith('figures-'):
                    entry['key'] = f"{'extended' if item.get('is_extended') else 'main'}:{item.get('label')}"
                    payload['figures'].append(entry)
                else:
                    payload['pages'].append(entry)
        return payload

    def _review_failure(error):
        # 仅展示 core 的业务校验错误，远端/文件异常不直接回显。
        from utils.image_packages import ImagePackageError
        if isinstance(error, ImagePackageError):
            return jsonify({'ok': False, 'error': str(error)}), 409
        app.logger.exception('Image package review failed')
        return jsonify({'ok': False, 'error': '图片审核操作未完成，请刷新包状态后重试；原审核输入可保留。'}), 502

    def _continue_review(job_id, bundle_id, owner):
        from utils.workflow_runner import start_workflow
        return start_workflow('review_publish', [{'job_id': job_id, 'lang': 'zh',
                                                  'expected_package_id': bundle_id}],
                              owner_line=owner, owner_username=_username())

    @app.get('/image-review/<job_id>')
    def image_review(job_id: str):
        if app.config['EDITORIAL_WORKBENCH']:
            pk = get_db_manager().find_job_pk(job_id)
            if pk is None: abort(404)
            from utils.editorial_service import source_job
            line_id = source_job(get_db_manager(),pk).line
            return redirect(url_for('editorial_page',line_id=line_id) + f'#edit/{pk}')
        _review_job(job_id)
        return render_template('image_review.html', job_id=job_id, username=_username(),
                               review_login_url=url_for('article_auth_start', next=url_for('image_review', job_id=job_id)),
                               can_approve=bool(_review_identity()) or testing)

    @app.get('/api/image-review/<job_id>')
    def api_image_review(job_id: str):
        from utils.image_packages import get_package
        job, _, _ = _review_job(job_id)
        try:
            return jsonify(_review_payload(job_id, get_package(job)))
        except Exception as exc:
            return _review_failure(exc)

    @app.post('/api/image-review/<job_id>/prepare')
    def api_image_review_prepare(job_id: str):
        from utils.workflow_runner import start_workflow
        _, _, owner = _review_job(job_id)
        try:
            result = start_workflow('images', [{'job_id': job_id, 'lang': 'zh'}],
                                    owner_line=owner, owner_username=_username())
            return jsonify(result), (202 if result.get('ok') else 409)
        except Exception as exc:
            return _review_failure(exc)

    @app.get('/api/image-review/<job_id>/workflow/<run_id>')
    def api_image_review_workflow(job_id: str, run_id: str):
        from utils.workflow_runner import review_workflow_status
        _, _, owner = _review_job(job_id)
        state = review_workflow_status(job_id, run_id)
        if not state or state.get('owner_line') != owner:
            return jsonify({'ok': False, 'error': '找不到这篇文章对应的后台任务，请返回工作台核对。'}), 404
        return jsonify({key: state.get(key) for key in
                        ('run_id', 'stage', 'status', 'total', 'completed', 'failed', 'errors', 'bundle_id')})

    @app.post('/api/image-review/<job_id>/approve')
    def api_image_review_approve(job_id: str):
        from utils.image_packages import ImagePackageError, approve_package, get_package
        reviewer = _real_reviewer()
        job, job_pk, owner = _review_job(job_id)
        data = _review_data()
        bundle_id = _package_id(data.get('package_id'))
        confirmations = data.get('confirmations')
        if not isinstance(confirmations, dict) or any(confirmations.get(key) is not True
                for key in ('source', 'number', 'completeness', 'cover')):
            return jsonify({'ok': False, 'error': '请逐项确认论文来源、图号、完整性和封面。', 'field': 'confirmations'}), 400
        try:
            current = get_package(job, bundle_id)
            package_job_pk = (current.get('manifest') or {}).get('job_pk')
            if type(package_job_pk) is not int or package_job_pk != job_pk:
                raise ImagePackageError('图片包不属于当前文章记录，请重新生成候选并审核，不能复用旧任务图片包。')
            figure_keys = {f"{'extended' if item.get('is_extended') else 'main'}:{item.get('label')}"
                           for item in (current.get('manifest') or {}).get('figures', [])}
            per_figure = data.get('figure_confirmations')
            if (not figure_keys or not isinstance(per_figure, dict) or set(per_figure) != figure_keys
                    or any(value is not True for value in per_figure.values())):
                return jsonify({'ok': False, 'error': '请对照原页逐张确认所有图片。', 'field': 'figures'}), 400
            scope = data.get('paper_scope')
            if not isinstance(scope, dict):
                return jsonify({'ok': False, 'error': '请填写论文身份与核对页范围。', 'field': 'paper_scope'}), 400
            approved = approve_package(job, bundle_id, reviewer, confirmations, scope,
                                       note=str(data.get('note') or ''), figure_confirmations=per_figure)
            if approved.get('status') != 'approved':
                return jsonify({'ok': False, 'approved': False,
                                'bundle_id': approved.get('bundle_id', bundle_id),
                                'status': approved.get('status', 'blocked'),
                                'error': approved.get('reason') or '来源或图片包已变化，审核未生效；请刷新后重新核对。'}), 409
            response = {'ok': True, 'approved': True, 'bundle_id': approved['bundle_id'],
                        'status': 'approved'}
            if data.get('continue') is True:
                try:
                    response['continuation'] = _continue_review(job_id, approved['bundle_id'], owner)
                except Exception:
                    response['continuation'] = {'ok': False, 'error': '审核已保存，但后台任务未启动。可点击“继续发布”重试，无需重新审核。'}
            return jsonify(response)
        except Exception as exc:
            return _review_failure(exc)

    @app.post('/api/image-review/<job_id>/confirm')
    def api_image_review_confirm(job_id: str):
        from utils.image_packages import confirm_package, require_approved_package
        from utils.blog_task_lock import version_lock
        from utils.workflow_runner import start_review_publication
        reviewer = _real_reviewer()
        job, job_pk, owner = _review_job(job_id)
        data = _review_data()
        bundle_id = _package_id(data.get('package_id'))
        if data.get('images_correct') is not True:
            return jsonify({'ok': False, 'error': '请确认图片正确后再发布。'}), 400
        try:
            with version_lock(job_id, 'image_job'):
                approved = confirm_package(job, bundle_id, reviewer, True, expected_job_pk=job_pk)
                require_approved_package(job, bundle_id, expected_job_pk=job_pk)
                try:
                    continuation = start_review_publication(job_id, bundle_id, owner_line=owner, owner_username=reviewer)
                except Exception:
                    continuation = {'ok': False, 'error': '图片确认已保存，但发布未启动。请点击同一按钮重试。'}
            return jsonify({'ok': True, 'approved': True, 'bundle_id': approved['bundle_id'],
                            'status': 'approved', 'continuation': continuation})
        except Exception as exc:
            return _review_failure(exc)

    @app.post('/api/image-review/<job_id>/continue')
    def api_image_review_continue(job_id: str):
        from utils.image_packages import get_package, require_approved_package
        _real_reviewer()
        job, job_pk, owner = _review_job(job_id)
        data = _review_data()
        bundle_id = _package_id(data.get('package_id'))
        try:
            package = get_package(job, bundle_id)
            if package.get('status') != 'approved':
                return jsonify({'ok': False, 'error': '当前图片包尚未批准，不能继续发布。'}), 409
            require_approved_package(job, bundle_id, expected_job_pk=job_pk)
            result = _continue_review(job_id, bundle_id, owner)
            return jsonify(result), (202 if result.get('ok') else 409)
        except Exception as exc:
            return _review_failure(exc)

    @app.post('/api/image-review/<job_id>/revoke')
    def api_image_review_revoke(job_id: str):
        from utils.image_packages import revoke_package
        reviewer = _real_reviewer()
        job, _, _ = _review_job(job_id)
        data = _review_data()
        bundle_id = _package_id(data.get('package_id'))
        try:
            result = revoke_package(job, bundle_id, reviewer, note=str(data.get('reason') or '人工撤回审核'))
            return jsonify({'ok': True, 'bundle_id': result.get('bundle_id', bundle_id), 'status': result.get('status', 'revoked')})
        except Exception as exc:
            return _review_failure(exc)

    @app.get('/api/image-review/<job_id>/assets/<package_id>/<path:relative>')
    def image_review_asset(job_id: str, package_id: str, relative: str):
        from utils.image_packages import resolve_review_asset
        job, _, _ = _review_job(job_id)
        package_id = _package_id(package_id)
        try:
            # 白名单和哈希由 core 逐资产校验；不为每张预览图重复解码整个包。
            if relative == 'source.pdf':
                mimetype = 'application/pdf'
            else:
                mimetype = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp'}.get(Path(relative).suffix.lower())
                if not mimetype:
                    abort(404)
            path = resolve_review_asset(job, package_id, relative)
        except (ValueError, OSError):
            abort(404)
        response = send_file(path, mimetype=mimetype, conditional=True, max_age=0)
        response.headers['Cache-Control'] = 'private, no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @app.post("/api/source-pdf/apply-to-draft")
    def api_source_pdf_apply_to_draft():
        """Point 阅读原文 to the verified Chinese Blog and keep the footer guide."""
        from utils.wechat_client import WeChatAPIError, WeChatClient
        data = request.get_json(silent=True) or {}
        job_id = str(data.get("job_id") or "").strip()
        if not job_id:
            return jsonify({"ok": False, "error": "缺少 job_id"}), 400
        _require_job(job_id)
        db = get_db_manager()
        job_pk = db.find_job_pk(job_id)
        db_job = db.get_job(job_pk) if job_pk is not None else None
        if db_job is None:
            return jsonify({"ok": False, "error": f"未知 job_id：{job_id}"}), 404
        if not db_job.source_pdf_url:
            return jsonify({"ok": False, "error": "该任务尚未发布原文 PDF"}), 409
        try:
            blog_url = resolve_published_blog_url(
                db, job_pk, db_job.job_id, lang="zh",
            )
        except BlogUrlError as exc:
            return jsonify({"ok": False, "error": f"中文 Blog 未就绪：{exc}"}), 409
        distributions = [
            item for item in db.list_distributions(job_pk)
            if item.platform == "wechat" and item.wechat_media_id
        ]
        if not distributions:
            return jsonify({"ok": False, "error": "该任务没有可更新的公众号草稿"}), 409
        distribution = distributions[0]
        client = WeChatClient(account=distribution.account or "default")
        try:
            draft = client.get_draft(distribution.wechat_media_id)
            items = draft.get("news_item") or []
            if not items:
                raise WeChatAPIError("现有公众号草稿没有图文内容")
            current = items[0]
            allowed = (
                "title", "author", "digest", "content", "thumb_media_id",
                "show_cover_pic", "pic_crop_235_1", "pic_crop_1_1",
                "need_open_comment", "only_fans_can_comment",
            )
            payload = {key: current[key] for key in allowed if key in current}
            payload["content"], guide_url = append_source_pdf_guide(
                str(payload.get("content") or ""), client, distribution.account or "default",
            )
            payload["content_source_url"] = blog_url
            client.update_draft(distribution.wechat_media_id, 0, payload)
            verified = client.get_draft(distribution.wechat_media_id)
            verified_items = verified.get("news_item") or []
            actual_url = str((verified_items[0] if verified_items else {}).get("content_source_url") or "")
            if actual_url != blog_url:
                raise WeChatAPIError("公众号草稿回读的阅读原文链接不一致")
            actual_content = str((verified_items[0] if verified_items else {}).get("content") or "")
            if not contains_source_pdf_guide(actual_content, guide_url):
                observed = re.findall(r'https?://[^"\'\s>]+', actual_content)
                app.logger.warning(
                    "source PDF guide missing after draft readback: expected=%s observed_tail=%s",
                    guide_url,
                    observed[-5:],
                )
                raise WeChatAPIError("公众号草稿回读未发现阅读原文引导图")
        except (WeChatAPIError, TemplateAssetError) as exc:
            return jsonify({"ok": False, "error": str(exc)}), 502
        return jsonify({
            "ok": True, "job_id": job_id, "account": distribution.account,
            "media_id": distribution.wechat_media_id, "content_source_url": actual_url,
            "source_pdf_url": db_job.source_pdf_url,
            "source_pdf_guide_url": guide_url,
        })

    @app.get("/api/workflow/preflight")
    def api_workflow_preflight():
        _line_access()
        from config import asset_public_base_url, asset_storage_mode
        try:
            pdf_public_base = asset_public_base_url(os.getenv("SOURCE_PDF_PUBLIC_BASE_URL", ""))
            image_public_base = asset_public_base_url(os.getenv("ALIYUN_OSS_CDN_BASE_URL", ""))
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 503
        cms_required = (
            "GENEMEDI_BLOG_USER", "GENEMEDI_BLOG_PASSWORD",
            "GENEMEDI_BLOG_CHINESE_LANGCODE", "ALIYUN_OSS_ACCESS_KEY_ID",
            "ALIYUN_OSS_ACCESS_KEY_SECRET", "ALIYUN_OSS_ENDPOINT",
            "ALIYUN_OSS_BUCKET",
        )
        cms_missing = [name for name in cms_required if not os.getenv(name, "").strip()]
        if not image_public_base:
            cms_missing.append("ARTICLE_ASSET_PUBLIC_BASE_URL")
        source_pdf_mode = asset_storage_mode("SOURCE_PDF_STORAGE")
        if source_pdf_mode == "ssh":
            from utils.source_pdf_store import (
                DEFAULT_PUBLIC_BASE_URL, DEFAULT_SSH_HOST, DEFAULT_SSH_KNOWN_HOSTS,
                DEFAULT_SSH_PRIVATE_KEY, DEFAULT_SSH_REMOTE_DIR, DEFAULT_SSH_USER,
            )
            source_pdf_values = {
                "SOURCE_PDF_SSH_HOST": os.getenv("SOURCE_PDF_SSH_HOST", DEFAULT_SSH_HOST),
                "SOURCE_PDF_SSH_USER": os.getenv("SOURCE_PDF_SSH_USER", DEFAULT_SSH_USER),
                "SOURCE_PDF_SSH_PRIVATE_KEY": os.getenv("SOURCE_PDF_SSH_PRIVATE_KEY", DEFAULT_SSH_PRIVATE_KEY),
                "SOURCE_PDF_SSH_KNOWN_HOSTS": os.getenv("SOURCE_PDF_SSH_KNOWN_HOSTS", DEFAULT_SSH_KNOWN_HOSTS),
                "SOURCE_PDF_SSH_REMOTE_DIR": os.getenv("SOURCE_PDF_SSH_REMOTE_DIR", DEFAULT_SSH_REMOTE_DIR),
                "SOURCE_PDF_PUBLIC_BASE_URL": os.getenv("SOURCE_PDF_PUBLIC_BASE_URL", DEFAULT_PUBLIC_BASE_URL),
            }
        else:
            source_pdf_values = {
                "SOURCE_PDF_OSS_ACCESS_KEY_ID": os.getenv("SOURCE_PDF_OSS_ACCESS_KEY_ID") or os.getenv("ALIYUN_OSS_ACCESS_KEY_ID", ""),
                "SOURCE_PDF_OSS_ACCESS_KEY_SECRET": os.getenv("SOURCE_PDF_OSS_ACCESS_KEY_SECRET") or os.getenv("ALIYUN_OSS_ACCESS_KEY_SECRET", ""),
                "SOURCE_PDF_OSS_ENDPOINT": os.getenv("SOURCE_PDF_OSS_ENDPOINT") or os.getenv("ALIYUN_OSS_ENDPOINT", ""),
                "SOURCE_PDF_OSS_BUCKET": os.getenv("SOURCE_PDF_OSS_BUCKET") or os.getenv("ALIYUN_OSS_BUCKET", ""),
                "SOURCE_PDF_PUBLIC_BASE_URL": pdf_public_base,
            }
        source_pdf_missing = [name for name, value in source_pdf_values.items() if not (value or "").strip()]
        return jsonify({
            "translation": {"configured": bool(os.getenv("DEEPSEEK_API_KEY", "").strip())},
            "cms": {"configured": not cms_missing, "missing": cms_missing},
            "source_pdf": {
                "configured": source_pdf_mode in {"ssh", "oss"} and not source_pdf_missing,
                "mode": source_pdf_mode,
                "missing": source_pdf_missing,
                "public_base_url": source_pdf_values.get("SOURCE_PDF_PUBLIC_BASE_URL", ""),
            },
            "blog_images": {"mode": asset_storage_mode("BLOG_IMAGE_STORAGE"),
                            "public_base_url": image_public_base},
            "translation_languages": ["en", "ja", "ko", "ru"],
            "cms_languages": ["zh", "en", "ja", "ko", "ru"],
        })

    @app.get("/api/sources")
    def api_sources():
        return jsonify({"lines": _visible_source_lines(), "username": _username()})

    @app.post("/api/upload")
    def api_upload():
        from utils.panel_runner import save_uploaded_pdf
        line_id = _require_line(request.form.get("line_id", ""))
        files = [f for f in request.files.getlist("file") if f and f.filename]
        if not files:
            return jsonify({"ok": False, "error": "未收到文件"}), 400
        results = [save_uploaded_pdf(line_id, f.filename, f.read()) for f in files]
        return jsonify({"ok": all(r.get("ok") for r in results), "results": results})

    @app.post("/api/pdf/delete")
    def api_delete_pdf():
        from utils.panel_runner import delete_pending_pdf
        data = request.get_json(silent=True) or {}
        line_id = _require_line(str(data.get("line_id", "")))
        return jsonify(delete_pending_pdf(line_id, str(data.get("pdf", ""))))

    @app.post("/api/pdf/archive")
    def api_archive_pdf():
        from utils.panel_runner import archive_pdf
        data = request.get_json(silent=True) or {}
        line_id = _require_line(str(data.get("line_id", "")))
        return jsonify(archive_pdf(
            line_id,
            str(data.get("pdf", "")),
            str(data.get("batch", "")),
        ))

    @app.post("/api/run")
    def api_run():
        from utils.panel_runner import start_run
        data = request.get_json(silent=True) or {}
        line_id = _require_line(str(data.get("line_id", "")))
        return jsonify(start_run(line_id, list(data.get("pdfs") or [])))

    @app.post("/api/run/cancel")
    def api_cancel_run():
        from utils.panel_runner import cancel_run, runs_status
        allowed = _line_access()
        current = runs_status().get("current") or {}
        if allowed is not None and current.get("line_id") not in allowed:
            abort(403)
        return jsonify(cancel_run())

    @app.get("/api/runs")
    def api_runs():
        from utils.panel_runner import runs_status
        allowed = _line_access()
        status = runs_status()
        if allowed is not None:
            current = status.get("current")
            if current and current.get("line_id") not in allowed:
                status["current"] = None
                status["busy_other_line"] = True
            status["history"] = [item for item in status.get("history", []) if item.get("line_id") in allowed]
        return jsonify(status)

    @app.get("/preview/<job_id>")
    def preview(job_id: str):
        _require_job(job_id)
        wechat = bool(request.args.get("wechat"))
        if wechat:
            draft = get_db_manager().latest_wechat_draft(job_id)
            content = ""
            error = "尚无已提交的公众号草稿，请先查看基准正文。"
            if draft:
                try:
                    data = WeChatClient(account=draft["account"]).get_draft(draft["media_id"])
                    items = data.get("news_item") or []
                    content = items[0].get("content", "") if items else ""
                    error = "" if content else "公众号草稿正文为空，请到微信后台核对。"
                except WeChatAPIError:
                    # 不把含远端响应、配置或 token 的异常细节暴露给业务页面。
                    error = "暂时无法读取公众号草稿，草稿可能已删除或接口不可用。请稍后重试或到微信后台核对。"
            return render_template("markdown_preview.html", job_id=job_id,
                                   content=content, wechat=True, preview_error=error)
        content_dir = get_db_manager().latest_content_dir(job_id)
        if not content_dir:
            abort(404)
        md_path = Path(content_dir) / "article.md"
        if not md_path.exists():
            abort(404)
        md_text = md_path.read_text(encoding="utf-8")
        content = md_lib.markdown(md_text, extensions=["tables", "fenced_code", "sane_lists"])
        return render_template("markdown_preview.html", job_id=job_id, content=content, wechat=wechat)

    from utils.editorial_api import register as register_editorial
    register_editorial(app, _real_reviewer, _line_access, _review_identity)
    if not testing:
        from utils import auto_blog
        try:
            if app.config['EDITORIAL_WORKBENCH']:
                from utils.editorial_runner import start_watchdog
                start_watchdog()
            else:
                auto_blog.kick()
        except Exception:
            app.logger.exception("Automatic Blog recovery failed; queue retained")
    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=5000, debug=False)
