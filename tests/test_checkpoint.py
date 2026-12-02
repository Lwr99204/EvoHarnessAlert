"""断点续跑（checkpoint）测试。

要证明三件事：
1. 黑板能原样存下来、原样装回去（枚举、frozenset、tuple 都不丢）；
2. 中途崩溃时现场是 FAILED，不会当成可续跑状态；
3. 从第 N 轮续跑时，前面跑完的任务不会被重做（不重复发产物、不重复调模型）。
"""

from __future__ import annotations

import json

import pytest

from app.agents.autonomous import build_agent_services, run_autonomous_turn
from app.agents.events import (
    AgentArtifact,
    AgentEvent,
    AgentEventType,
    AgentMessage,
    AgentTask,
    CollaborationBlackboard,
    TaskPriority,
    TaskStatus,
)
from app.agents.snapshot import board_from_dict, board_to_dict
from app.core.config import Settings
from app.models.entities import RuntimeCheckpoint
from app.services.checkpoint import CheckpointStore


def _db(tmp_path, name="checkpoint.sqlite3"):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.core.database import Base

    engine = create_engine(f"sqlite:///{(tmp_path / name).as_posix()}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def _settings(**overrides) -> Settings:
    values = {
        "ai_provider": "mock",
        "tool_queue_enabled": False,
        "agent_runtime_mode": "autonomous",
        "knowledge_vector_enabled": False,
        "database_url": "sqlite://",
    }
    values.update(overrides)
    return Settings(**values)


def _board() -> CollaborationBlackboard:
    board = CollaborationBlackboard(turn_id="turn-1", user_id=7, session_id="alert:1", user_input="输入", model_input="输入")
    board = board.add_task(
        AgentTask(
            id="root",
            title="根任务",
            priority=TaskPriority.HIGH,
            required_capabilities=frozenset({"CONTEXT", "RESPONSE"}),
            claimed_by=("AlertContextAgent",),
            depends_on=("x",),
            metadata={"intent": "ALERT"},
        )
    )
    board = board.add_artifact(
        AgentArtifact(id="a1", owner="AlertContextAgent", kind="context", payload={"retrievedKnowledge": []}, confidence=0.8)
    )
    board = board.send_message(AgentMessage(id="m1", sender="AlertContextAgent", recipient="CoordinatorAgent", content="hi"))
    return board


def test_board_snapshot_roundtrip():
    """黑板序列化后必须能一比一还原。"""

    board = _board()
    restored = board_from_dict(json.loads(json.dumps(board_to_dict(board))))

    assert restored.turn_id == board.turn_id
    assert restored.user_id == 7
    assert restored.tasks["root"].priority is TaskPriority.HIGH
    assert restored.tasks["root"].status is TaskStatus.OPEN
    assert restored.tasks["root"].required_capabilities == frozenset({"CONTEXT", "RESPONSE"})
    assert restored.tasks["root"].claimed_by == ("AlertContextAgent",)
    assert restored.tasks["root"].metadata == {"intent": "ALERT"}
    assert [item.id for item in restored.artifacts] == ["a1"]
    assert restored.artifacts[0].confidence == 0.8
    assert [item.content for item in restored.messages] == ["hi"]
    assert AgentEventType.MESSAGE_SENT in {event.type for event in restored.events}


def test_store_lifecycle(tmp_path):
    db = _db(tmp_path)
    store = CheckpointStore(db)
    board = _board()

    store.save("alert:1", 1, board)
    loaded = store.load("alert:1")
    assert loaded is not None
    assert loaded["rounds"] == 1
    assert loaded["board"].turn_id == "turn-1"

    store.complete("alert:1", 2)
    assert store.load("alert:1") is None, "已结束的现场不应被当成可续跑状态"

    store.save("alert:2", 1, board)
    store.fail("alert:2", "RuntimeError: boom")
    row = db.query(RuntimeCheckpoint).filter(RuntimeCheckpoint.run_key == "alert:2").one()
    assert row.status == "FAILED"
    assert "boom" in row.error
    assert store.load("alert:2") is None

    assert store.reset("alert:2") is True
    assert store.load("alert:2") is None
    assert store.reset("missing") is False


def test_resume_from_accepted_board_adds_nothing(tmp_path):
    """现场已经是「已采纳」状态时，续跑必须立刻返回，不能再产出任何东西。"""

    db = _db(tmp_path)
    full = run_autonomous_turn(
        build_agent_services(_settings(), session_id="alert:resume", db=db),
        '{"title": "数据库连接池耗尽", "severity": "P1"}',
    )
    assert full.final_artifact_id
    before = {item.id for item in full.artifacts}

    resumed = run_autonomous_turn(
        build_agent_services(_settings(), session_id="alert:resume2", db=db),
        "ignored",
        resume={"rounds": 3, "board": full},
    )

    assert resumed.final_artifact_id == full.final_artifact_id
    assert {item.id for item in resumed.artifacts} == before


def test_closed_task_is_not_reopened_on_resume():
    """续跑语义的核心：已关闭任务不得被「派生缺失工作」复活。"""

    from app.agents.autonomous import _ensure_open_task
    from app.agents.registry import AgentCapability

    board = _board().add_task(
        AgentTask(
            id="task_response",
            title="生成候选研判方案",
            status=TaskStatus.CLOSED,
            required_capabilities=frozenset({"RESPONSE"}),
        )
    )

    kept = _ensure_open_task(board, "task_response", "生成候选研判方案", AgentCapability.RESPONSE, TaskPriority.NORMAL, allow_reopen=False)
    reopened = _ensure_open_task(board, "task_response", "生成候选研判方案", AgentCapability.RESPONSE, TaskPriority.NORMAL)

    assert kept.tasks["task_response"].status is TaskStatus.CLOSED, "续跑时不能复活已完成任务"
    assert reopened.tasks["task_response"].status is TaskStatus.OPEN, "普通链路仍可重新打开任务"


def test_resume_starts_after_stored_round(tmp_path):
    """resume 传了第 3 轮，就不能再从第 1 轮算起。"""

    db = _db(tmp_path)
    services = build_agent_services(_settings(), session_id="alert:rounds", db=db)
    first = run_autonomous_turn(services, '{"title": "发布后错误率上升", "severity": "P2"}')
    seen: list[int] = []
    run_autonomous_turn(
        build_agent_services(_settings(), session_id="alert:rounds", db=db),
        "ignored",
        resume={"rounds": 3, "board": first},
        on_round=lambda round_no, board: seen.append(round_no),
    )

    assert all(round_no > 3 for round_no in seen), f"续跑轮次应从 3 之后开始：{seen}"

def test_collaboration_retries_once_after_crash(tmp_path, monkeypatch):
    """协作中途崩溃一次：自动重试并从断点接着跑，最终仍是 DONE。"""

    from app.models.entities import RuntimeCheckpoint
    from app.schemas.dtos import AlertWebhookRequest
    from app.services import alerting
    from app.services.alerting import AlertIngestService

    db = _db(tmp_path)
    real_run = alerting.run_autonomous_turn
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("模拟协作崩溃")
        return real_run(*args, **kwargs)

    monkeypatch.setattr(alerting, "run_autonomous_turn", flaky)
    result = AlertIngestService(db, _settings()).ingest_webhook(
        AlertWebhookRequest(title="连接池耗尽", severity="P1", source="manual")
    )

    assert calls["n"] == 2, "崩溃后应自动重试一次"
    row = db.query(RuntimeCheckpoint).filter_by(run_key=f"alert:{result.alert.id}").one()
    assert row.status == "DONE"
    assert row.error == ""


def test_reassess_recovers_failed_checkpoint(tmp_path):
    """崩溃被标 FAILED 后，重新研判会从头跑完并回到 DONE。"""

    from app.models.entities import AlertEvent, RuntimeCheckpoint
    from app.schemas.dtos import AlertWebhookRequest
    from app.services.alerting import AlertIngestService

    db = _db(tmp_path)
    service = AlertIngestService(db, _settings())
    result = service.ingest_webhook(
        AlertWebhookRequest(title="连接池耗尽", severity="P1", source="manual")
    )
    run_key = f"alert:{result.alert.id}"

    CheckpointStore(db).fail(run_key, "模拟上一轮崩溃")
    # 每个 HTTP 请求都是新 service，缓存不跨请求（这里显式模拟这一点）
    out = AlertIngestService(db, _settings()).reassess(db.get(AlertEvent, result.alert.id))

    assert out["alertId"] == result.alert.id
    assert out["collaboration"]["enabled"] is True, "mock 下也该真实跑过协作"
    row = db.query(RuntimeCheckpoint).filter_by(run_key=run_key).one()
    assert row.status == "DONE"
