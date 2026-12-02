"""多租户隔离回归测试。

覆盖的是「打标签」和「真隔离」的差别：
- 非管理员不带参数只能看到本租户；
- 非管理员显式指定别的租户 → 403，而不是悄悄返回空列表；
- 管理员默认也只看本租户，要跨租户必须显式传参（或 *）；
- 写操作不提供跨租户入口，跨租户访问按 404 处理，不泄露数据是否存在。
"""

from __future__ import annotations

import base64

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes import router
from app.core.database import Base, get_db
from app.core.security import hash_password
from app.models.entities import AlertEvent, AlertSource, Incident, UserAccount


def _auth(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'tenancy.sqlite3'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = session_factory()

    db.add_all([
        UserAccount(username="admin", display_name="默认租户管理员", password_hash=hash_password("admin123"), roles_csv="ROLE_ADMIN", tenant_id="default"),
        UserAccount(username="viewer", display_name="默认租户值班员", password_hash=hash_password("viewer123"), roles_csv="ROLE_VIEWER", tenant_id="default"),
        UserAccount(username="admin-acme", display_name="ACME 管理员", password_hash=hash_password("acme123"), roles_csv="ROLE_ADMIN", tenant_id="acme"),
        UserAccount(username="viewer-acme", display_name="ACME 值班员", password_hash=hash_password("acmeviewer"), roles_csv="ROLE_VIEWER", tenant_id="acme"),
        AlertSource(name="webhook", kind="webhook", description="测试"),
    ])
    db.flush()
    source_id = db.query(AlertSource).first().id

    for tenant, label in (("default", "默认"), ("acme", "ACME")):
        alert = AlertEvent(
            source_id=source_id, external_id="", fingerprint=f"fp-{tenant}", title=f"{label}租户告警",
            description="", labels_json="{}", annotations_json="{}", severity="P2", alert_type="PROBLEM",
            status="FIRING", raw_payload_json="{}", tenant_id=tenant,
        )
        db.add(alert)
        db.flush()
        db.add(Incident(
            incident_key=f"PROBLEM:{tenant}", severity="P2", alert_type="PROBLEM", status="OPEN",
            summary=f"{label}租户事件", impact="", root_cause_hint="", runbook_hint="", owner="未分派",
            alert_count=1, last_alert_id=alert.id, tenant_id=tenant,
        ))
    db.commit()

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as test_client:
        yield test_client
    db.close()
    engine.dispose()


def _keys(response) -> list[str]:
    assert response.status_code == 200, response.text
    return [item["incidentKey"] for item in response.json()]


def test_viewer_sees_only_own_tenant_incidents(client):
    assert _keys(client.get("/api/admin/incidents", headers=_auth("viewer", "viewer123"))) == ["PROBLEM:default"]


def test_viewer_sees_only_own_tenant_alerts(client):
    response = client.get("/api/admin/alerts", headers=_auth("viewer", "viewer123"))

    assert response.status_code == 200, response.text
    assert {item["tenantId"] for item in response.json()} == {"default"}


def test_viewer_cannot_request_other_tenant(client):
    response = client.get("/api/admin/incidents?tenant_id=acme", headers=_auth("viewer", "viewer123"))

    assert response.status_code == 403, response.text
    assert "无权访问租户 acme" in response.json()["detail"]


def test_admin_defaults_to_own_tenant(client):
    assert _keys(client.get("/api/admin/incidents", headers=_auth("admin", "admin123"))) == ["PROBLEM:default"]


def test_admin_can_query_other_tenant(client):
    assert _keys(client.get("/api/admin/incidents?tenant_id=acme", headers=_auth("admin", "admin123"))) == ["PROBLEM:acme"]


def test_admin_wildcard_returns_all_tenants(client):
    keys = _keys(client.get("/api/admin/incidents?tenant_id=*", headers=_auth("admin", "admin123")))

    assert sorted(keys) == ["PROBLEM:acme", "PROBLEM:default"]


def test_anonymous_is_rejected(client):
    assert client.get("/api/admin/incidents").status_code == 401


def test_viewer_cannot_ack_incident(client):
    response = client.post("/api/admin/incidents/1/ack", json={"actor": "viewer", "note": ""}, headers=_auth("viewer", "viewer123"))

    assert response.status_code == 403, response.text


def test_admin_cannot_touch_other_tenant_incident(client):
    """跨租户访问按 404 处理，避免用状态码差异探测数据存在性。"""

    listing = client.get("/api/admin/incidents?tenant_id=acme", headers=_auth("admin", "admin123")).json()
    acme_id = listing[0]["id"]

    response = client.post(f"/api/admin/incidents/{acme_id}/ack", json={"actor": "admin", "note": ""}, headers=_auth("admin", "admin123"))

    assert response.status_code == 404, response.text


def test_admin_can_touch_own_tenant_incident(client):
    default_id = client.get("/api/admin/incidents", headers=_auth("admin", "admin123")).json()[0]["id"]

    response = client.post(f"/api/admin/incidents/{default_id}/ack", json={"actor": "admin", "note": "接手"}, headers=_auth("admin", "admin123"))

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ACKNOWLEDGED"


def test_notes_are_scoped_by_tenant(client):
    acme_id = client.get("/api/admin/incidents?tenant_id=acme", headers=_auth("admin", "admin123")).json()[0]["id"]

    response = client.get(f"/api/admin/incidents/{acme_id}/notes", headers=_auth("viewer", "viewer123"))

    assert response.status_code == 404, response.text