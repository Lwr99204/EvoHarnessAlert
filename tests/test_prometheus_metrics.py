"""阶段4-3：Prometheus /metrics 端点测试。

验证 GET /metrics 返回正确的 OpenMetrics 文本格式，包含所有核心业务指标。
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
    db_path = target_dir / f"test-metrics-{_make_client_counter}.sqlite3"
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
    os.environ["EXCEL_PATH"] = str((target_dir / f"test-metrics-ledger-{_make_client_counter}.xlsx").as_posix())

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


def _metrics_status(client, headers=None):
    """直接打 /metrics 并返回状态码，避免被 401 文本干扰断言。"""
    return client.get("/metrics", headers=headers or {}).status_code


class TestPrometheusMetrics:
    def test_metrics_endpoint_returns_200(self):
        client, _ = _make_client()
        resp = client.get("/metrics")
        assert resp.status_code == 200
        assert "text/plain" in resp.headers.get("content-type", "")

    def test_metrics_contains_alert_counters(self):
        client, _ = _make_client()
        resp = client.get("/metrics")
        body = resp.text
        assert "evoalert_alerts_total" in body
        assert 'severity="P0"' in body
        assert 'severity="P1"' in body
        assert 'severity="P2"' in body
        assert 'severity="P3"' in body

    def test_metrics_contains_incident_counters(self):
        client, _ = _make_client()
        resp = client.get("/metrics")
        body = resp.text
        assert "evoalert_incidents_total" in body
        assert 'status="OPEN"' in body
        assert 'status="RESOLVED"' in body

    def test_metrics_contains_tool_job_counters(self):
        client, _ = _make_client()
        resp = client.get("/metrics")
        body = resp.text
        assert "evoalert_tool_jobs_total" in body
        assert 'status="SUCCESS"' in body
        assert 'status="DEAD"' in body

    def test_metrics_contains_notification_counters(self):
        client, _ = _make_client()
        resp = client.get("/metrics")
        body = resp.text
        assert "evoalert_notifications_total" in body

    def test_metrics_contains_dead_letter_counter(self):
        client, _ = _make_client()
        resp = client.get("/metrics")
        body = resp.text
        assert "evoalert_dead_letters_total" in body

    def test_metrics_has_help_and_type_annotations(self):
        client, _ = _make_client()
        resp = client.get("/metrics")
        body = resp.text
        assert "# HELP evoalert_alerts_total" in body
        assert "# TYPE evoalert_alerts_total gauge" in body
        assert "# HELP evoalert_dead_letters_total" in body
        assert "# TYPE evoalert_dead_letters_total gauge" in body

    def test_metrics_reflects_ingested_alerts(self):
        """接入告警后 metrics 应反映变化。"""
        client, _ = _make_client()

        # 先记录初始 P0 计数
        before = client.get("/metrics").text
        p0_before = 0
        for line in before.splitlines():
            if 'evoalert_alerts_total{severity="P0"}' in line:
                p0_before = int(line.split()[-1])

        # 接入一条 P0 告警
        ingest = client.post("/api/alerts/webhook", json={
            "source": "webhook",
            "title": "metrics-test-alert",
            "severity": "P0",
            "alertType": "PROBLEM",
            "labels": {"service": "test"},
        })
        assert ingest.status_code == 200

        # 再次获取 metrics，P0 应 +1
        after = client.get("/metrics").text
        p0_after = 0
        for line in after.splitlines():
            if 'evoalert_alerts_total{severity="P0"}' in line:
                p0_after = int(line.split()[-1])
        assert p0_after == p0_before + 1

    def test_metrics_no_auth_required(self):
        """/metrics 不需要鉴权（Prometheus scrape 场景）。"""
        client, _ = _make_client()
        resp = client.get("/metrics")
        assert resp.status_code == 200


class TestMetricsTokenGuard:
    def test_requires_header_token_when_configured(self):
        client, settings = _make_client()
        os.environ["METRICS_TOKEN"] = "metrics-secret"
        from app.core.config import get_settings

        get_settings.cache_clear()
        try:
            assert _metrics_status(client) == 401
            assert _metrics_status(client, {"X-Metrics-Token": "wrong"}) == 401
            assert _metrics_status(client, {"X-Metrics-Token": "metrics-secret"}) == 200
            assert _metrics_status(client, {"Authorization": "Bearer metrics-secret"}) == 200
        finally:
            os.environ.pop("METRICS_TOKEN", None)
            get_settings.cache_clear()

    def test_open_when_token_not_configured(self):
        client, _ = _make_client()
        os.environ.pop("METRICS_TOKEN", None)
        from app.core.config import get_settings

        get_settings.cache_clear()
        assert _metrics_status(client) == 200
