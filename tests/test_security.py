"""安全加固测试：口令加盐、Webhook 鉴权、人工投递、脱敏增强。

覆盖：
- PBKDF2 加盐哈希生成与验证
- 同一密码两次哈希结果不同（salt 随机）
- 旧版裸 SHA-256 向后兼容验证
- viewer 种子账号不再拥有 ROLE_ADMIN
- Webhook/Prometheus 接入鉴权（默认 token 模式，密钥缺失 fail closed 503）
- /api/admin/alerts/ingest 仅 admin 可调用
- 敏感字段脱敏增强（银行卡、API Key、AWS Key 等）
"""
from __future__ import annotations

import base64
import hashlib

import pytest


# ---------------------------------------------------------------- PBKDF2 加盐

def test_hash_password_produces_salted_format():
    from app.core.security import hash_password

    hashed = hash_password("admin123")
    assert "$" in hashed, "加盐哈希应包含 $ 分隔符"
    salt_hex, dk_hex = hashed.split("$", 1)
    assert len(salt_hex) == 32, "salt 应为 16 字节（32 hex）"
    assert len(dk_hex) == 64, "PBKDF2-SHA256 输出应为 32 字节（64 hex）"


def test_same_password_produces_different_hashes():
    from app.core.security import hash_password

    h1 = hash_password("admin123")
    h2 = hash_password("admin123")
    assert h1 != h2, "随机 salt 应使同一密码产生不同哈希"


def test_verify_password_matches_correct_password():
    from app.core.security import hash_password, verify_password

    hashed = hash_password("viewer123")
    assert verify_password("viewer123", hashed) is True
    assert verify_password("wrong-password", hashed) is False


# ---------------------------------------------------------------- 向后兼容

def test_verify_password_accepts_legacy_sha256():
    """旧版裸 SHA-256 哈希仍可通过验证，确保平滑迁移。"""
    from app.core.security import verify_password

    legacy_hash = hashlib.sha256("admin123".encode("utf-8")).hexdigest()
    assert verify_password("admin123", legacy_hash) is True
    assert verify_password("wrong", legacy_hash) is False


# ---------------------------------------------------------------- 种子账号权限

def test_seed_viewer_has_no_admin_role():
    """viewer 种子账号只应有 ROLE_VIEWER，不应有 ROLE_ADMIN。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import app.models.entities  # noqa: F401
    import app.core.database as database
    from app.core.bootstrap import seed_data

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=__import__("sqlalchemy.pool", fromlist=["StaticPool"]).StaticPool,
    )
    database.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = Session()
    try:
        seed_data(db)
        from app.models.entities import UserAccount
        viewer = db.query(UserAccount).filter(UserAccount.username == "viewer").first()
        assert viewer is not None, "viewer 种子账号应存在"
        assert "ROLE_VIEWER" in viewer.roles, "viewer 应有 ROLE_VIEWER"
        assert "ROLE_ADMIN" not in viewer.roles, "viewer 不应有 ROLE_ADMIN"

        admin = db.query(UserAccount).filter(UserAccount.username == "admin").first()
        assert admin is not None, "admin 种子账号应存在"
        assert "ROLE_ADMIN" in admin.roles, "admin 应有 ROLE_ADMIN"
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------- Webhook 鉴权

_make_client_counter = 0


def _make_client():
    """创建测试客户端（每次用独立 SQLite 文件避免锁冲突）。"""
    global _make_client_counter
    _make_client_counter += 1
    import os
    from pathlib import Path

    from fastapi.testclient import TestClient

    # 每次调用使用独立的数据库文件，避免多测试间文件锁冲突
    target_dir = Path(__file__).resolve().parents[1] / "target" / "harness"
    target_dir.mkdir(parents=True, exist_ok=True)
    db_path = target_dir / f"test-security-{_make_client_counter}.sqlite3"
    for suffix in ["", "-wal", "-shm"]:
        candidate = Path(f"{db_path}{suffix}")
        if candidate.exists():
            try:
                candidate.unlink()
            except PermissionError:
                pass  # 上次连接未完全释放，跳过清理
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"
    os.environ["AI_PROVIDER"] = "mock"
    os.environ["TOOL_QUEUE_ENABLED"] = "false"
    os.environ["ALERT_EMAIL_DELIVERY_MODE"] = "log"
    os.environ["EXCEL_PATH"] = str((target_dir / f"test-security-ledger-{_make_client_counter}.xlsx").as_posix())

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import app.core.database as database
    from app.core.config import get_settings
    from app.core.bootstrap import seed_data
    from app.main import create_app

    get_settings.cache_clear()
    settings = get_settings()
    if getattr(database, "engine", None) is not None:
        database.engine.dispose()
    database.engine = create_engine(settings.database_url, connect_args={"check_same_thread": False})
    database.SessionLocal = sessionmaker(bind=database.engine, autoflush=False, autocommit=False)
    database.Base.metadata.create_all(bind=database.engine)
    db = database.SessionLocal()
    seed_data(db)
    db.close()

    app = create_app()
    return TestClient(app), settings


def test_webhook_ingest_fails_closed_when_secret_missing():
    """已启用 token 模式但未配置密钥时必须 503，而不是放行。

    这是安全契约：默认部署不能"以为开了鉴权其实没开"。
    """
    import os
    os.environ["INGEST_AUTH_MODE"] = "token"
    os.environ.pop("INGEST_SHARED_SECRET", None)
    os.environ.pop("WEBHOOK_AUTH_TOKEN", None)
    try:
        from app.core.config import get_settings
        get_settings.cache_clear()
        client, _ = _make_client()
        resp = client.post("/api/alerts/webhook", json={
            "source": "webhook", "title": "测试告警", "severity": "P2", "alertType": "problem",
        })
        assert resp.status_code == 503, f"密钥缺失应 fail closed（503）：{resp.status_code} {resp.text}"
    finally:
        os.environ.pop("INGEST_AUTH_MODE", None)
        from app.core.config import get_settings
        get_settings.cache_clear()


def test_webhook_ingest_requires_token_when_configured():
    """配置共享密钥后，缺少/错误 Token 应被拒绝，正确 Token 放行。"""
    import os
    os.environ["INGEST_AUTH_MODE"] = "token"
    os.environ["INGEST_SHARED_SECRET"] = "test-secret-token-123"
    try:
        from app.core.config import get_settings
        get_settings.cache_clear()
        client, _ = _make_client()
        body = {"source": "webhook", "title": "测试告警", "severity": "P2", "alertType": "problem"}
        # 无 token
        assert client.post("/api/alerts/webhook", json=body).status_code == 401
        # 错误 token
        assert client.post("/api/alerts/webhook", json=body, headers={"X-Alert-Token": "wrong"}).status_code == 401
        # 正确 token（X-Alert-Token 头）
        assert client.post("/api/alerts/webhook", json=body, headers={"X-Alert-Token": "test-secret-token-123"}).status_code == 200
        # 兼容旧配置的 Authorization: Bearer 头
        assert client.post("/api/alerts/webhook", json=body, headers={"Authorization": "Bearer test-secret-token-123"}).status_code == 200
    finally:
        os.environ.pop("INGEST_AUTH_MODE", None)
        os.environ.pop("INGEST_SHARED_SECRET", None)
        from app.core.config import get_settings
        get_settings.cache_clear()


def test_prometheus_ingest_requires_token_when_configured():
    """Prometheus 接口同样受接入鉴权保护。"""
    import os
    os.environ["INGEST_AUTH_MODE"] = "token"
    os.environ["INGEST_SHARED_SECRET"] = "prom-token-456"
    try:
        from app.core.config import get_settings
        get_settings.cache_clear()
        client, _ = _make_client()
        payload = {
            "alerts": [{
                "status": "firing",
                "labels": {"alertname": "Test", "severity": "P2", "alert_type": "problem", "service": "test"},
                "annotations": {"summary": "测试"},
            }],
        }
        assert client.post("/api/alerts/prometheus", json=payload).status_code == 401
        ok = client.post("/api/alerts/prometheus", json=payload, headers={"X-Alert-Token": "prom-token-456"})
        assert ok.status_code == 200, f"正确 token 应正常接入：{ok.text}"
    finally:
        os.environ.pop("INGEST_AUTH_MODE", None)
        os.environ.pop("INGEST_SHARED_SECRET", None)
        from app.core.config import get_settings
        get_settings.cache_clear()


# ---------------------------------------------------------------- 人工投递接口

def _admin_auth():
    token = base64.b64encode(b"admin:admin123").decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _viewer_auth():
    token = base64.b64encode(b"viewer:viewer123").decode("ascii")
    return {"Authorization": f"Basic {token}"}


def test_admin_ingest_endpoint_accepts_admin():
    """/api/admin/alerts/ingest 仅管理员可调用。"""
    import os
    os.environ.pop("WEBHOOK_AUTH_TOKEN", None)
    client, _ = _make_client()
    resp = client.post("/api/admin/alerts/ingest", json={
        "source": "manual", "title": "人工补录告警", "severity": "P1", "alertType": "problem",
    }, headers=_admin_auth())
    assert resp.status_code == 200, f"admin 应能人工投递：{resp.text}"
    body = resp.json()
    assert body["message"] == "人工告警已接收"


def test_admin_ingest_endpoint_rejects_viewer():
    """viewer 不应能调用 /api/admin/alerts/ingest。"""
    import os
    os.environ.pop("WEBHOOK_AUTH_TOKEN", None)
    client, _ = _make_client()
    resp = client.post("/api/admin/alerts/ingest", json={
        "source": "manual", "title": "越权投递", "severity": "P1", "alertType": "problem",
    }, headers=_viewer_auth())
    assert resp.status_code == 403, f"viewer 应被拒绝：{resp.status_code}"


def test_admin_ingest_endpoint_rejects_anonymous():
    """未登录不应能调用 /api/admin/alerts/ingest。"""
    import os
    os.environ.pop("WEBHOOK_AUTH_TOKEN", None)
    client, _ = _make_client()
    resp = client.post("/api/admin/alerts/ingest", json={
        "source": "manual", "title": "匿名投递", "severity": "P1", "alertType": "problem",
    })
    assert resp.status_code in {401, 403}, f"匿名应被拒绝：{resp.status_code}"


# ---------------------------------------------------------------- 脱敏增强

def test_privacy_sanitizer_masks_bank_card_numbers():
    from app.services.privacy import PrivacySanitizer
    s = PrivacySanitizer()
    text = "用户银行卡 6222021234567890123 已被盗刷"
    result = s.sanitize(text)
    assert "6222021234567890123" not in result
    assert "[已脱敏]" in result


def test_privacy_sanitizer_masks_api_secret_keys():
    from app.services.privacy import PrivacySanitizer
    s = PrivacySanitizer()
    text = "使用 sk-abcdef1234567890abcdef1234567890 调用接口"
    result = s.sanitize(text)
    assert "sk-abcdef1234567890" not in result
    assert "[已脱敏]" in result


def test_privacy_sanitizer_masks_aws_access_key():
    from app.services.privacy import PrivacySanitizer
    s = PrivacySanitizer()
    text = "AWS key AKIAIOSFODNN7EXAMPLE found in config"
    result = s.sanitize(text)
    assert "AKIAIOSFODNN7EXAMPLE" not in result
    assert "[已脱敏]" in result


def test_privacy_sanitizer_masks_github_token():
    from app.services.privacy import PrivacySanitizer
    s = PrivacySanitizer()
    text = "token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij leaked"
    result = s.sanitize(text)
    assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij" not in result
    assert "[已脱敏]" in result


def test_privacy_sanitizer_masks_15_digit_id_card():
    from app.services.privacy import PrivacySanitizer
    s = PrivacySanitizer()
    text = "旧版身份证 110101850101001 需要升级"
    result = s.sanitize(text)
    assert "110101850101001" not in result
    assert "[已脱敏]" in result
