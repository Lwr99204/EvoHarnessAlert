"""阶段4-4：多租户 tenant_id 隔离测试。

验证：
1. AlertEvent / Incident 实体包含 tenant_id 字段
2. 接入告警时 tenantId 正确写入
3. ReportService 按 tenant_id 过滤查询
4. API 端点支持 ?tenant_id= 参数过滤
5. 不同租户数据互不可见
6. 默认租户为 "default"
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest


_make_client_counter = 0


def _make_client():
    """创建测试客户端（每次用独立 SQLite 文件避免锁冲突）。"""
    global _make_client_counter
    _make_client_counter += 1

    from fastapi.testclient import TestClient

    target_dir = Path(__file__).resolve().parents[1] / "target" / "harness"
    target_dir.mkdir(parents=True, exist_ok=True)
    db_path = target_dir / f"test-tenant-{_make_client_counter}.sqlite3"
    for suffix in ["", "-wal", "-shm"]:
        candidate = Path(f"{db_path}{suffix}")
        if candidate.exists():
            try:
                candidate.unlink()
            except PermissionError:
                pass
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"
    os.environ["AI_PROVIDER"] = "mock"
    os.environ["TOOL_QUEUE_ENABLED"] = "false"
    os.environ["ALERT_EMAIL_DELIVERY_MODE"] = "log"
    os.environ["EXCEL_PATH"] = str((target_dir / f"test-tenant-ledger-{_make_client_counter}.xlsx").as_posix())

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


def _admin_headers() -> dict[str, str]:
    """Basic Auth admin headers (admin/admin123)."""
    import base64
    cred = base64.b64encode(b"admin:admin123").decode()
    return {"Authorization": f"Basic {cred}"}


class TestMultiTenantIsolation:
    def test_alert_event_has_tenant_id_column(self):
        """AlertEvent 模型应包含 tenant_id 字段。"""
        from app.models.entities import AlertEvent
        assert hasattr(AlertEvent, "tenant_id")

    def test_incident_has_tenant_id_column(self):
        """Incident 模型应包含 tenant_id 字段。"""
        from app.models.entities import Incident
        assert hasattr(Incident, "tenant_id")

    def test_ingest_with_default_tenant(self):
        """不传 tenantId 时默认为 'default'。"""
        client, _ = _make_client()
        resp = client.post("/api/alerts/webhook", json={
            "source": "webhook",
            "title": "default-tenant-alert",
            "severity": "P1",
            "alertType": "PROBLEM",
            "labels": {"service": "test"},
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["alertId"] > 0

        # 通过 admin API 查看，应出现在 default 租户下
        alerts_resp = client.get("/api/admin/alerts", headers=_admin_headers(), params={"tenant_id": "default"})
        assert alerts_resp.status_code == 200
        titles = [a["title"] for a in alerts_resp.json()]
        assert "default-tenant-alert" in titles

    def test_ingest_with_custom_tenant(self):
        """传入自定义 tenantId 后正确写入。"""
        client, _ = _make_client()
        resp = client.post("/api/alerts/webhook", json={
            "source": "webhook",
            "title": "tenant-a-alert",
            "severity": "P1",
            "alertType": "PROBLEM",
            "labels": {"service": "test"},
            "tenantId": "tenant-A",
        })
        assert resp.status_code == 200

        # tenant-A 下可见
        alerts_a = client.get("/api/admin/alerts", headers=_admin_headers(), params={"tenant_id": "tenant-A"})
        assert alerts_a.status_code == 200
        titles_a = [a["title"] for a in alerts_a.json()]
        assert "tenant-a-alert" in titles_a

        # default 下不可见
        alerts_default = client.get("/api/admin/alerts", headers=_admin_headers(), params={"tenant_id": "default"})
        assert alerts_default.status_code == 200
        titles_default = [a["title"] for a in alerts_default.json()]
        assert "tenant-a-alert" not in titles_default

    def test_tenants_are_isolated(self):
        """不同租户的告警互不可见。"""
        client, _ = _make_client()

        # 分别向两个租户各接入一条告警
        client.post("/api/alerts/webhook", json={
            "source": "webhook", "title": "iso-alert-X",
            "severity": "P2", "alertType": "PROBLEM",
            "labels": {"service": "x"}, "tenantId": "tenant-X",
        })
        client.post("/api/alerts/webhook", json={
            "source": "webhook", "title": "iso-alert-Y",
            "severity": "P2", "alertType": "PROBLEM",
            "labels": {"service": "y"}, "tenantId": "tenant-Y",
        })

        # tenant-X 只看到自己的
        x_alerts = client.get("/api/admin/alerts", headers=_admin_headers(), params={"tenant_id": "tenant-X"}).json()
        x_titles = [a["title"] for a in x_alerts]
        assert "iso-alert-X" in x_titles
        assert "iso-alert-Y" not in x_titles

        # tenant-Y 只看到自己的
        y_alerts = client.get("/api/admin/alerts", headers=_admin_headers(), params={"tenant_id": "tenant-Y"}).json()
        y_titles = [a["title"] for a in y_alerts]
        assert "iso-alert-Y" in y_titles
        assert "iso-alert-X" not in y_titles

    def test_incident_inherits_tenant_from_alert(self):
        """Incident 的 tenant_id 应继承自触发它的 AlertEvent。"""
        client, _ = _make_client()
        resp = client.post("/api/alerts/webhook", json={
            "source": "webhook", "title": "incident-tenant-test",
            "severity": "P0", "alertType": "PROBLEM",
            "labels": {"service": "test"}, "tenantId": "tenant-INC",
        })
        assert resp.status_code == 200
        incident_id = resp.json().get("incidentId")
        assert incident_id is not None

        # 在 tenant-INC 下能看到该 incident
        inc_resp = client.get("/api/admin/incidents", headers=_admin_headers(), params={"tenant_id": "tenant-INC"})
        assert inc_resp.status_code == 200
        inc_ids = [i["id"] for i in inc_resp.json()]
        assert incident_id in inc_ids

        # 在其他租户下看不到
        other_resp = client.get("/api/admin/incidents", headers=_admin_headers(), params={"tenant_id": "tenant-OTHER"})
        assert other_resp.status_code == 200
        other_ids = [i["id"] for i in other_resp.json()]
        assert incident_id not in other_ids

    def test_alert_response_contains_tenant_id(self):
        """AlertEventResponse DTO 应包含 tenantId 字段。"""
        client, _ = _make_client()
        client.post("/api/alerts/webhook", json={
            "source": "webhook", "title": "dto-tenant-check",
            "severity": "P2", "alertType": "PROBLEM",
            "labels": {"service": "test"}, "tenantId": "tenant-DTO",
        })
        alerts = client.get("/api/admin/alerts", headers=_admin_headers(), params={"tenant_id": "tenant-DTO"}).json()
        matching = [a for a in alerts if a["title"] == "dto-tenant-check"]
        assert len(matching) == 1
        assert matching[0]["tenantId"] == "tenant-DTO"

    def test_no_tenant_filter_returns_own_tenant_only(self):
        """不传 tenant_id 时只返回本租户数据——管理员也一样，跨租户必须显式传参。"""
        client, _ = _make_client()
        client.post("/api/alerts/webhook", json={
            "source": "webhook", "title": "all-filter-A",
            "severity": "P2", "alertType": "PROBLEM",
            "labels": {}, "tenantId": "tenant-ALL-A",
        })
        client.post("/api/alerts/webhook", json={
            "source": "webhook", "title": "all-filter-B",
            "severity": "P2", "alertType": "PROBLEM",
            "labels": {}, "tenantId": "tenant-ALL-B",
        })
        own_alerts = client.get("/api/admin/alerts", headers=_admin_headers()).json()
        titles = [a["title"] for a in own_alerts]
        assert "all-filter-A" not in titles
        assert "all-filter-B" not in titles

        everything = client.get("/api/admin/alerts", headers=_admin_headers(), params={"tenant_id": "*"}).json()
        all_titles = {a["title"] for a in everything}
        assert {"all-filter-A", "all-filter-B"} <= all_titles

    def test_empty_tenant_id_defaults_to_default(self):
        """空字符串 tenantId 应回退到 'default'。"""
        client, _ = _make_client()
        resp = client.post("/api/alerts/webhook", json={
            "source": "webhook", "title": "empty-tenant-alert",
            "severity": "P2", "alertType": "PROBLEM",
            "labels": {}, "tenantId": "",
        })
        assert resp.status_code == 200

        default_alerts = client.get("/api/admin/alerts", headers=_admin_headers(), params={"tenant_id": "default"}).json()
        titles = [a["title"] for a in default_alerts]
        assert "empty-tenant-alert" in titles
