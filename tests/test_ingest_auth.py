"""告警接入鉴权测试：token / hmac / none 三种模式与管理端人工投递入口。

webhook 与 prometheus 是机器间入口，默认 token 模式；密钥未配置时
fail closed（503）。控制台人工投递走 /api/admin/alerts/ingest，由
Basic 管理员认证保护，不占用机器间共享密钥。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.core.ingest_auth import expected_signature
from app.core.security import hash_password
from app.models.entities import UserAccount

PAYLOAD = {
    "source": "manual",
    "title": "CPU 使用率过高",
    "severity": "P2",
    "alertType": "problem",
    "labels": {"service": "api"},
}


def make_settings(tmp_path, **overrides):
    from app.core.config import Settings

    base = {
        "_env_file": None,
        "ai_provider": "mock",
        "tool_queue_enabled": False,
        # 显式指定模式与密钥：环境变量（如测试期的 INGEST_AUTH_MODE=none）
        # 只影响未显式传值的字段，这里全部显式化，避免夹具与环境互相污染
        "ingest_auth_mode": "token",
        "ingest_shared_secret": "s3cret",
        "excel_path": str(tmp_path / "ledger.xlsx"),
    }
    base.update(overrides)
    return Settings(**base)


@pytest.fixture()
def env(monkeypatch, tmp_path):
    import app.models.entities  # noqa: F401  注册全部模型类
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    admin = UserAccount(username="admin", display_name="管理员", password_hash=hash_password("admin123"))
    admin.roles = {"ROLE_ADMIN"}
    session.add(admin)
    session.commit()

    state = {"settings": make_settings(tmp_path)}
    monkeypatch.setattr("app.api.routes.get_settings", lambda: state["settings"])
    monkeypatch.setattr("app.core.ingest_auth.get_settings", lambda: state["settings"])

    # 手工组装应用：只挂路由不挂 startup，避免测试连默认 MySQL/起队列线程
    from app.api.routes import router

    test_app = FastAPI(title="ingest-auth-test")
    test_app.include_router(router)
    test_app.mount("/", StaticFiles(directory="app/static", html=True), name="static")
    test_app.dependency_overrides[get_db] = lambda: session

    class Env:
        client = TestClient(test_app)

        @staticmethod
        def configure(**overrides):
            state["settings"] = make_settings(tmp_path, **overrides)

    yield Env
    test_app.dependency_overrides.clear()
    session.close()
    engine.dispose()


def test_token_mode_rejects_missing_and_wrong_header(env):
    assert env.client.post("/api/alerts/webhook", json=PAYLOAD).status_code == 401
    assert env.client.post("/api/alerts/webhook", json=PAYLOAD, headers={"X-Alert-Token": "nope"}).status_code == 401


def test_token_mode_accepts_correct_header(env):
    response = env.client.post("/api/alerts/webhook", json=PAYLOAD, headers={"X-Alert-Token": "s3cret"})
    assert response.status_code == 200
    assert response.json()["severity"] == "P2"


def test_prometheus_requires_ingest_auth(env):
    payload = {"status": "firing", "alerts": [{"status": "firing", "labels": {"alertname": "X", "severity": "P1"}, "annotations": {"summary": "x"}}]}
    assert env.client.post("/api/alerts/prometheus", json=payload).status_code == 401
    response = env.client.post("/api/alerts/prometheus", json=payload, headers={"X-Alert-Token": "s3cret"})
    assert response.status_code == 200


def test_hmac_mode_verifies_signature_window_and_body(env):
    env.configure(ingest_auth_mode="hmac")
    body = json.dumps(PAYLOAD, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}

    timestamp = str(int(time.time()))
    signature = expected_signature("s3cret", timestamp, body)
    ok = env.client.post("/api/alerts/webhook", content=body, headers={**headers, "X-Alert-Timestamp": timestamp, "X-Alert-Signature": f"sha256={signature}"})
    assert ok.status_code == 200

    expired = str(int(time.time()) - 3600)
    old_sig = expected_signature("s3cret", expired, body)
    old = env.client.post("/api/alerts/webhook", content=body, headers={**headers, "X-Alert-Timestamp": expired, "X-Alert-Signature": f"sha256={old_sig}"})
    assert old.status_code == 401

    tampered = env.client.post("/api/alerts/webhook", content=body + b" ", headers={**headers, "X-Alert-Timestamp": timestamp, "X-Alert-Signature": f"sha256={signature}"})
    assert tampered.status_code == 401


def test_none_mode_allows_open_access(env):
    env.configure(ingest_auth_mode="none")
    assert env.client.post("/api/alerts/webhook", json=PAYLOAD).status_code == 200


def test_missing_secret_fails_closed(env):
    env.configure(ingest_shared_secret="")
    assert env.client.post("/api/alerts/webhook", json=PAYLOAD).status_code == 503


def test_manual_ingest_requires_admin_and_bypasses_machine_auth(env):
    anonymous = env.client.post("/api/admin/alerts/ingest", json=PAYLOAD)
    assert anonymous.status_code == 401
    token = base64.b64encode(b"admin:admin123").decode("utf-8")
    response = env.client.post("/api/admin/alerts/ingest", json=PAYLOAD, headers={"Authorization": f"Basic {token}"})
    assert response.status_code == 200
    assert response.json()["queuedJobs"]


def test_expected_signature_is_stable():
    body = b'{"a": 1}'
    first = expected_signature("k", "1700000000", body)
    second = hmac.new(b"k", b"1700000000." + body, hashlib.sha256).hexdigest()
    assert first == second
