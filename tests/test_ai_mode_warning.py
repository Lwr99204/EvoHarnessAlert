"""模型模式可见性：mock 模式必须显式告警，避免“以为接了真模型”。"""

from app.api.routes import agent_status
from app.core.config import Settings
import app.api.routes as routes_module


def _status(monkeypatch, **overrides):
    settings = Settings(**overrides)
    monkeypatch.setattr(routes_module, "get_settings", lambda: settings)
    return agent_status(None)


def test_mock_mode_exposes_warning(monkeypatch):
    payload = _status(monkeypatch, ai_provider="mock")
    assert payload["realModelEnabled"] is False
    assert "mock" in payload["warning"]
    assert "模板" in payload["warning"]


def test_openai_without_key_exposes_warning(monkeypatch):
    payload = _status(monkeypatch, ai_provider="openai", openai_api_key="")
    assert payload["realModelEnabled"] is True
    assert "OPENAI_API_KEY" in payload["warning"]


def test_openai_with_key_has_no_warning(monkeypatch):
    payload = _status(monkeypatch, ai_provider="openai", openai_api_key="sk-test")
    assert payload["warning"] == ""
    assert payload["model"]
