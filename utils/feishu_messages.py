"""Feishu bot direct messages and configured recipients."""
import json
import os
from urllib import error as urllib_error, request as urllib_request


class NotificationError(Exception):
    def __init__(self, message, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


def recipient(key="primary"):
    prefix = "FEISHU_BLOG_COPY_RECIPIENT" if key == "self" else "FEISHU_BLOG_RECIPIENT"
    open_id = os.getenv(prefix + "_OPEN_ID", "").strip()
    email = os.getenv(prefix + "_EMAIL", "" if key == "self" else "zxy@genemedi.net").strip()
    if key == "self" and not open_id and not email:
        # Reuse the existing gm-notify personal default in the same Feishu app.
        open_id = os.getenv("FEISHU_RECIPIENT_EDM_OPS_OPEN_ID", "").strip()
    if open_id:
        return open_id, "open_id"
    if email:
        return email, "email"
    raise NotificationError("本人的飞书收件人尚未配置" if key == "self" else "张晓妍的飞书收件人尚未配置")


def recipient_keys():
    keys = ["primary"]
    try:
        copy = recipient("self")
    except NotificationError:
        return keys
    try:
        primary = recipient()
    except NotificationError:
        primary = None
    if copy != primary:
        keys.append("self")
    return keys


def _post(path, payload, token=""):
    request = urllib_request.Request(
        "https://open.feishu.cn/open-apis/" + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8",
                 **({"Authorization": f"Bearer {token}"} if token else {})},
        method="POST",
    )
    try:
        with urllib_request.urlopen(request, timeout=15) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib_error.HTTPError as exc:
        try:
            code = json.loads(exc.read().decode("utf-8")).get("code")
        except (OSError, ValueError, AttributeError):
            code = None
        detail = f"（code={code}）" if isinstance(code, int) else ""
        raise NotificationError(f"飞书 HTTP {exc.code}{detail}", retryable=exc.code == 429 or exc.code >= 500) from None
    except (OSError, ValueError) as exc:
        # Do not leak credentials, URLs, remote response bodies, or article text.
        raise NotificationError(f"飞书请求未确认：{type(exc).__name__}", retryable=True) from None
    if not isinstance(body, dict) or body.get("code") != 0:
        code = body.get("code") if isinstance(body, dict) else "invalid_response"
        raise NotificationError(f"飞书接口未接受通知（code={code}）")
    return body


def _send_message(row, msg_type, content_obj):
    app_id = os.getenv("FEISHU_APP_ID", "").strip()
    secret = os.getenv("FEISHU_APP_SECRET", "").strip()
    if not app_id or not secret:
        raise NotificationError("飞书应用凭据尚未配置")
    auth = _post("auth/v3/tenant_access_token/internal", {"app_id": app_id, "app_secret": secret})
    token = auth.get("tenant_access_token")
    if not token:
        raise NotificationError("飞书未返回可用访问令牌")
    result = _post(f"im/v1/messages?receive_id_type={row.recipient_type}", {
        "receive_id": row.recipient_id, "msg_type": msg_type,
        "content": json.dumps(content_obj, ensure_ascii=False), "uuid": row.delivery_uuid,
    }, token)
    message_id = str((result.get("data") or {}).get("message_id") or "")
    if not message_id:
        raise NotificationError("飞书未返回消息回执", retryable=True)
    return message_id


def send_notice(row, text):
    return _send_message(row, "text", {"text": text})


def send_card(row, card):
    return _send_message(row, "interactive", card)
