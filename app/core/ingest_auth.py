"""告警接入鉴权：webhook / prometheus 是机器间入口，必须可验证调用方。

三种模式（``INGEST_AUTH_MODE``）：

- ``token``：调用方携带 ``X-Alert-Token: <共享密钥>``（或兼容旧配置的
  ``Authorization: Bearer <token>``），服务端常量时间比较。适合
  Alertmanager 的 ``http_config.authorization`` 或反向代理注入头。
- ``hmac``：调用方用共享密钥对 ``<timestamp>.<raw body>`` 计算
  HMAC-SHA256，放在 ``X-Alert-Signature: sha256=<hex>``，并携带
  ``X-Alert-Timestamp``（unix 秒）。服务端校验签名并拒绝超出
  ``INGEST_HMAC_WINDOW_SECONDS`` 窗口的请求，防止重放。
- ``none``：不鉴权，仅用于受控开发环境，必须显式配置。

安全默认：非 ``none`` 模式且共享密钥未配置时 **fail closed（503）**，
避免"以为开了鉴权其实没开"。旧版 ``WEBHOOK_AUTH_TOKEN`` 作为
``INGEST_SHARED_SECRET`` 的别名继续生效，不改变既有部署行为。

控制台的人工投递不走这里：它使用 ``/api/admin/alerts/ingest``，
由 Basic 管理员认证保护，浏览器不持有机器间共享密钥。
"""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Annotated

from fastapi import Depends, HTTPException, Request

from app.core.config import Settings, get_settings

TOKEN_HEADER = "x-alert-token"
SIGNATURE_HEADER = "x-alert-signature"
TIMESTAMP_HEADER = "x-alert-timestamp"


def _current_settings() -> Settings:
    # 间接一层：Depends 在导入期绑定的是本函数，配置在调用期解析，
    # 测试可以通过替换模块级 get_settings 注入配置
    return get_settings()


def resolve_secret(settings: Settings) -> str:
    """共享密钥解析：``INGEST_SHARED_SECRET`` 优先，``WEBHOOK_AUTH_TOKEN`` 兜底。"""
    return (settings.ingest_shared_secret or settings.webhook_auth_token or "").strip()


def expected_signature(secret: str, timestamp: str, body: bytes) -> str:
    """对 ``<timestamp>.<body>`` 计算 HMAC-SHA256 十六进制摘要。"""
    payload = f"{timestamp}.".encode("utf-8") + body
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def _provided_token(request: Request) -> str:
    """取调用方 token：优先 ``X-Alert-Token``，兼容 ``Authorization: Bearer``。"""
    explicit = request.headers.get(TOKEN_HEADER, "").strip()
    if explicit:
        return explicit
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        return authorization.split(" ", 1)[1].strip()
    return ""


async def require_ingest_auth(
    request: Request,
    settings: Annotated[Settings, Depends(_current_settings)],
) -> None:
    """FastAPI 依赖：按配置模式校验机器间调用方，失败即拒绝。"""
    mode = (settings.ingest_auth_mode or "").strip().lower()
    if mode == "none":
        return
    secret = resolve_secret(settings)
    if not secret:
        raise HTTPException(503, "已启用接入鉴权但未配置 INGEST_SHARED_SECRET")
    if mode == "token":
        provided = _provided_token(request)
        if not provided or not hmac.compare_digest(provided, secret):
            raise HTTPException(401, "缺少或错误的接入 Token")
        return
    if mode == "hmac":
        timestamp = request.headers.get(TIMESTAMP_HEADER, "")
        signature = request.headers.get(SIGNATURE_HEADER, "")
        if not timestamp or not signature:
            raise HTTPException(401, "缺少签名或时间戳头")
        try:
            issued_at = int(timestamp)
        except ValueError as exc:
            raise HTTPException(401, "时间戳格式非法") from exc
        if abs(time.time() - issued_at) > settings.ingest_hmac_window_seconds:
            raise HTTPException(401, "签名已过期")
        body = await request.body()
        expected = expected_signature(secret, timestamp, body)
        provided = signature.removeprefix("sha256=")
        if not hmac.compare_digest(provided, expected):
            raise HTTPException(401, "签名校验失败")
        return
    raise HTTPException(503, f"未知接入鉴权模式：{mode}")