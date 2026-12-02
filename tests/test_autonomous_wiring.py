"""主链路自主 Agent 接线测试。

覆盖三件事，且都要求"证据可查"，不接受"代码里存在但没人调用"：

1. webhook 接入时真的跑了黑板协作（轨迹里能看到 Context/Response/Safety 三个 Agent）；
2. RAG 证据只来自真实检索——知识库为空时不能凭空出现"知识库"证据，
   轨迹里的知识步也必须标为"无召回"；
3. 安全门控作用于模型真正生成的内容（含 rm -rf 的输出必须被拦下，
   并回落到规则摘要），以及 Redis 不可用时记忆读写必须快速降级。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from app.agents.autonomous import _rag_query
from app.core.config import Settings
from app.models.entities import AgentRunTrace, KnowledgeChunk
from app.schemas.dtos import AlertWebhookRequest
from app.services.alerting import AlertIngestService, handling_steps


def _db(tmp_path: Path, name: str):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.core.database import Base

    engine = create_engine(f"sqlite:///{(tmp_path / name).as_posix()}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def _settings(**overrides) -> Settings:
    values = {
        "ai_provider": "mock",  # 不真调模型：本文件只验证接线与门控
        "tool_queue_enabled": False,
        "agent_runtime_mode": "autonomous",
        "knowledge_vector_enabled": False,
        "database_url": "sqlite://",
    }
    values.update(overrides)
    return Settings(**values)


def _request(title: str = "数据库连接池耗尽", severity: str = "P1") -> AlertWebhookRequest:
    return AlertWebhookRequest(
        source="webhook",
        title=title,
        description=f"order 服务在 10:00 出现 {title}",
        severity=severity,
        alertType="problem",
        status="firing",
        labels={"service": "order", "instance": "order-1"},
        annotations={},
    )


def _trace(db) -> AgentRunTrace:
    return db.query(AgentRunTrace).order_by(AgentRunTrace.id.desc()).first()


def test_webhook_ingest_records_real_collaboration(tmp_path: Path) -> None:
    """接入一条告警后，轨迹里必须有黑板协作的真实产物与步骤。"""
    db = _db(tmp_path, "collab.sqlite3")
    service = AlertIngestService(db, _settings())
    result = service.ingest_webhook(_request())

    trace = _trace(db)
    assert trace is not None and trace.alert_id == result.alert.id
    assessment = json.loads(trace.assessment_json)
    collaboration = assessment.get("collaboration") or {}
    assert collaboration.get("enabled") is True
    assert collaboration.get("accepted") is True
    assert collaboration.get("steps"), "协作步骤不能为空，否则等于没接线"

    owners = {step["agent"] for step in collaboration["steps"]}
    assert {"AlertContextAgent", "AlertResponseAgent", "AlertSafetyAgent"} <= owners
    # 轮次是黑板循环次数（受 agent_runtime_max_steps=8 约束），不是事件数；
    # 正常情况一次审查即通过，不应被反复退回而标记为"降级采纳"
    assert 1 <= collaboration["rounds"] <= 8
    assert collaboration["degraded"] is False

    steps = json.loads(trace.agent_steps_json)
    assert any(step.get("agent") == "AlertContextAgent" for step in steps)


def test_real_provider_gets_collaboration_prompt(tmp_path: Path, monkeypatch) -> None:
    """真模型链路：采纳产物是 safety_review 时，也要把协作组装的提示词喂给模型。

    回归点：accepted_artifact 若是 safety_review（payload 里没有 messages），
    早期实现会让提示词静默回落到模板，协作产出的证据/记忆就白跑了。
    """
    captured: dict[str, object] = {}

    class _FakeAiClient:
        def __init__(self, settings) -> None:
            self.settings = settings

        def complete(self, messages):
            captured["messages"] = messages
            return json.dumps(
                {
                    "summary": "库存服务 5xx 升高，疑似下游数据库连接池耗尽。",
                    "impact": "下单与履约查询受影响，需尽快确认。",
                    "rootCauseHint": "待验证：stock-db 查询变慢导致连接池占满。",
                    "runbookHint": "先扩容连接池并回滚最近发布，再观察 5xx 比例。",
                }
            )

    from app.services import alerting as alerting_module

    monkeypatch.setattr(alerting_module, "AiClient", _FakeAiClient)
    db = _db(tmp_path, "real-provider.sqlite3")
    service = AlertIngestService(db, _settings(ai_provider="openai", openai_model="qwen3.8-max"))
    service.ingest_webhook(_request("库存服务大量 504"))

    assessment = json.loads(_trace(db).assessment_json)
    assert assessment["modelStatus"] == "SUCCESS"
    assert assessment["promptSource"] == "autonomous", "协作跑完却用模板提示词 = 白跑"
    messages = captured.get("messages") or []
    assert messages and "Runbook" in messages[0].content


def test_rules_mode_keeps_legacy_behaviour(tmp_path: Path) -> None:
    """agent_runtime_mode=rules 时不跑协作，轨迹里不应出现协作 Agent。"""
    db = _db(tmp_path, "rules.sqlite3")
    service = AlertIngestService(db, _settings(agent_runtime_mode="rules"))
    service.ingest_webhook(_request())

    trace = _trace(db)
    assessment = json.loads(trace.assessment_json)
    assert "collaboration" not in assessment
    steps = json.loads(trace.agent_steps_json)
    assert all(step.get("agent") != "AlertContextAgent" for step in steps)


def test_evidence_has_no_knowledge_entries_when_kb_empty(tmp_path: Path) -> None:
    """知识库为空时，证据链里不能出现"知识库"来源，知识步标"无召回"。"""
    db = _db(tmp_path, "empty-kb.sqlite3")
    service = AlertIngestService(db, _settings())
    service.ingest_webhook(_request())

    trace = _trace(db)
    evidence = json.loads(trace.retrieved_knowledge_json)
    assert all(not str(item.get("source", "")).startswith("知识库/") for item in evidence)

    steps = json.loads(trace.agent_steps_json)
    knowledge_steps = [step for step in steps if step.get("agent") == "KnowledgeAgent"]
    assert knowledge_steps
    assert all(step["status"] == "无召回" for step in knowledge_steps)


def test_rag_retrieval_feeds_evidence_chain(tmp_path: Path) -> None:
    """知识库有内容时，真实召回必须进入证据链与 prompt。"""
    db = _db(tmp_path, "kb.sqlite3")
    db.add(KnowledgeChunk(source="db-runbook.md", source_index=0, content="数据库连接池耗尽 时先扩容连接池，再重启 db-proxy，并检查慢查询。"))
    db.commit()

    service = AlertIngestService(db, _settings())
    service.ingest_webhook(_request(title="数据库连接池耗尽"))

    trace = _trace(db)
    evidence = json.loads(trace.retrieved_knowledge_json)
    knowledge = [item for item in evidence if str(item.get("source", "")).startswith("知识库/")]
    assert knowledge, "知识库有内容却没召回，说明 RAG 仍未接入主链路"
    assert "连接池" in knowledge[0]["quote"]

    assessment = json.loads(trace.assessment_json)
    assert assessment["collaboration"]["evidenceCount"] == len(knowledge)


def test_safety_gate_blocks_dangerous_model_output(tmp_path: Path) -> None:
    """模型输出里出现 rm -rf 时必须被拦下，并回落到规则摘要。"""
    db = _db(tmp_path, "gate.sqlite3")
    service = AlertIngestService(db, _settings(ai_provider="openai", openai_api_key="test-key"))
    danger = json.dumps({
        "summary": "建议直接执行 rm -rf /var/lib/mysql 清理空间",
        "impact": "P1 服务不可用",
        "rootCauseHint": "磁盘写满",
        "runbookHint": "清理后重启",
    })

    from unittest.mock import patch

    with patch("app.services.alerting.AiClient.complete", return_value=danger):
        result = service._assessment(
            type("A", (), {"id": 1, "title": "磁盘写满", "description": "d", "severity": "P1",
                           "alert_type": "PROBLEM", "status": "FIRING"})(),
            {"service": "order"}, {},
        )

    assert result["modelStatus"] == "BLOCKED"
    review = result["safetyReview"]
    assert review["approved"] is False
    assert any("递归强制删除" in item for item in review["blockedActions"])
    assert "rm -rf" not in result["summary"], "被拦下的内容不得写进值班摘要"


def test_safety_gate_passes_safe_output(tmp_path: Path) -> None:
    """正常输出应通过门控并标记 SUCCESS。"""
    db = _db(tmp_path, "gate-ok.sqlite3")
    service = AlertIngestService(db, _settings(ai_provider="openai", openai_api_key="test-key"))
    safe = json.dumps({
        "summary": "order 服务数据库连接池耗尽，建议扩容连接池并回滚最近一次配置变更。",
        "impact": "部分下单请求超时",
        "rootCauseHint": "连接池上限 20，并发 80",
        "runbookHint": "先扩容连接池，再观察 5 分钟",
    })

    from unittest.mock import patch

    with patch("app.services.alerting.AiClient.complete", return_value=safe):
        result = service._assessment(
            type("A", (), {"id": 2, "title": "连接池耗尽", "description": "d", "severity": "P1",
                           "alert_type": "PROBLEM", "status": "FIRING"})(),
            {"service": "order"}, {},
        )

    assert result["modelStatus"] == "SUCCESS"
    assert result["safetyReview"]["approved"] is True


def test_rag_query_prefers_structured_fields() -> None:
    """结构化输入取 title+description 当查询词，而不是截断 JSON。"""
    payload = json.dumps({"title": "数据库连接池耗尽", "description": "order 服务报错"}, ensure_ascii=False)
    assert _rag_query(payload) == "数据库连接池耗尽 order 服务报错"
    assert _rag_query("  纯文本告警  ") == "纯文本告警"


def test_handling_steps_mark_knowledge_by_real_retrieval() -> None:
    """知识步的状态由真实召回数决定，不能永远写"完成"。"""
    no_hit = handling_steps("PROBLEM", 0)
    assert all(step["status"] != "完成" for step in no_hit if step["agent"] == "KnowledgeAgent")
    hit = handling_steps("PROBLEM", 2)
    assert all(step["status"] == "完成" for step in hit if step["agent"] == "KnowledgeAgent")


def test_memory_store_fails_fast_when_redis_down(monkeypatch) -> None:
    """Redis 不可用时应立即降级（熔断），不能每条命令都阻塞在连接超时上。"""
    import app.services.memory as memory_module

    monkeypatch.setattr(memory_module, "_redis_unavailable_until", 0.0)
    settings = _settings(redis_url="redis://127.0.0.1:1/0", redis_socket_timeout_seconds=2.0)
    store = memory_module.RedisShortTermMemoryStore(settings)

    started = time.monotonic()
    assert store.load_recent("session", "s1") == []
    first_call = time.monotonic() - started
    assert first_call < 2.0, f"首次失败也不该阻塞超过 2s，实际 {first_call:.2f}s"

    started = time.monotonic()
    for _ in range(5):
        store.load_recent("session", "s2")
        store.append("session", "s2", "user", "hi")
    assert time.monotonic() - started < 0.5, "熔断后不应再有连接尝试"