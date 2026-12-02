"""对话链路 RAG：召回要真实生效、要能降级、且普通 Chat 不硬查。"""

from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agents.event_driven_runtime import EventDrivenAgentRuntimeService
from app.core.config import Settings
from app.core.database import Base
from app.models.entities import KnowledgeChunk


# ---------------------------------------------------------------- 测试脚手架


def _settings(**overrides):
    base = {
        "ai_provider": "mock",
        "tool_queue_enabled": False,
        "agent_runtime_mode": "autonomous",
        "knowledge_vector_enabled": False,
        "chat_rag_enabled": True,
        "redis_url": "redis://127.0.0.1:1/0",  # 端口故意不可用：记忆走熔断降级
    }
    base.update(overrides)
    return Settings(**base)


def _db(tmp_path):
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'chat-rag.sqlite3').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _seed(db, content: str = "数据库连接池耗尽 时先扩容连接池，再排查慢查询与长事务。", source: str = "db-runbook.md"):
    chunk = KnowledgeChunk(source=source, source_index=0, content=content)
    db.add(chunk)
    db.commit()
    return chunk


def _run(db, text="P1 告警：数据库连接池耗尽", **settings_kwargs):
    return EventDrivenAgentRuntimeService(db=db, settings=_settings(**settings_kwargs)).run(
        text, session_id="chat-rag", owner="tester"
    )


def _context_artifact(result):
    return next((item for item in result.collaboration_artifacts if item.kind == "context"), None)


# ---------------------------------------------------------------- 用例


def test_alert_chat_retrieves_knowledge_and_grounds_prompt(tmp_path):
    db = _db(tmp_path)
    _seed(db)

    result = _run(db)

    assert result.intent == "ALERT"
    assert [item.source for item in result.retrieved_knowledge] == ["db-runbook.md"]
    assert "连接池" in result.retrieved_knowledge[0].content
    assert "命中 1 条" in result.steps[3].observation, "第 4 步要写清命中数量与来源"
    assert "db-runbook.md" in result.steps[3].observation
    # 证据进了 system，且带编号，模型才会引用
    assert result.response_messages[0].role == "system"
    assert "[1] db-runbook.md" in result.response_messages[0].content
    # ContextAgent 产物不再恒空
    context = _context_artifact(result)
    assert context is not None
    assert context.payload["retrievedKnowledge"][0]["source"] == "db-runbook.md"


def test_no_knowledge_degrades_without_faking(tmp_path):
    db = _db(tmp_path)

    result = _run(db)

    assert result.retrieved_knowledge == []
    assert "无召回" in result.steps[3].observation
    assert result.response_messages[0].role == "assistant", "没召回就不要塞 system 证据"
    context = _context_artifact(result)
    assert context is not None and context.payload["retrievedKnowledge"] == []


def test_missing_db_does_not_break_chat(tmp_path):
    result = _run(None)

    assert result.retrieved_knowledge == []
    assert "未注入数据库会话" in result.steps[3].observation
    assert result.response_messages[-1].content, "对话仍要有回复"


def test_retrieval_error_degrades_and_chat_still_answers(tmp_path, monkeypatch):
    db = _db(tmp_path)
    _seed(db)

    def _boom(self, query, top_k=None):
        raise RuntimeError("index broken")

    monkeypatch.setattr("app.services.knowledge.KnowledgeService.retrieve", _boom)

    result = _run(db)

    assert result.retrieved_knowledge == []
    assert "检索失败已降级（RuntimeError）" in result.steps[3].observation
    assert result.response_messages[-1].content


def test_casual_chat_never_hits_rag(tmp_path, monkeypatch):
    db = _db(tmp_path)
    calls = {"n": 0}

    def _counting(self, query, top_k=None):
        calls["n"] += 1
        return []

    monkeypatch.setattr("app.services.knowledge.KnowledgeService.retrieve", _counting)

    result = _run(db, text="你好", session_id="chat-rag", owner="tester")

    assert result.intent == "CHAT"
    assert calls["n"] == 0, "普通 Chat 不应触发 RAG"
    assert "跳过检索" in result.steps[3].observation


def test_switch_off_skips_retrieval(tmp_path, monkeypatch):
    db = _db(tmp_path)
    _seed(db)
    calls = {"n": 0}

    def _counting(self, query, top_k=None):
        calls["n"] += 1
        return []

    monkeypatch.setattr("app.services.knowledge.KnowledgeService.retrieve", _counting)

    result = _run(db, chat_rag_enabled=False)

    assert calls["n"] == 0
    assert "对话 RAG 已关闭" in result.steps[3].observation
    assert result.retrieved_knowledge == []