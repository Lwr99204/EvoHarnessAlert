"""流式为空时的兜底：推理型模型偶发「只思考不回答」，前端不能出现空白气泡。"""

from __future__ import annotations

import asyncio

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.database import Base
from app.models.entities import UserAccount
from app.schemas.dtos import ChatRequest
from app.services.chat import ChatService


class _FakeAi:
    """按需模拟：流式无输出 / 非流式补全成功或失败。"""

    def __init__(self, complete_text: str = "", complete_fails: bool = False):
        self.complete_text = complete_text
        self.complete_fails = complete_fails
        self.complete_calls = 0

    async def stream(self, messages):
        """模拟推理预算被思考吃光：一个 token 都不吐，也不抛异常。"""
        return
        yield  # pragma: no cover - 让函数成为异步生成器

    async def complete(self, messages) -> str:
        self.complete_calls += 1
        if self.complete_fails:
            raise RuntimeError("upstream 502")
        return self.complete_text


def _service(tmp_path):
    settings = Settings(
        ai_provider="mock",
        tool_queue_enabled=False,
        agent_runtime_mode="rules",
        chat_rag_enabled=False,
        redis_url="redis://127.0.0.1:1/0",
    )
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'fallback.sqlite3').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    user = UserAccount(username="tester", display_name="tester", password_hash="x", roles_csv="ROLE_ADMIN")
    return ChatService(db=db, settings=settings), user


def _collect(service, user) -> list[dict]:
    async def run():
        return [
            event
            async for event in service.stream_chat(user, ChatRequest(message="P1 告警：数据库连接池耗尽"))
        ]

    raw = asyncio.run(run())
    events = []
    for block in raw:
        for line in block.splitlines():
            if line.startswith("data: "):
                import json

                events.append(json.loads(line[6:]))
    return events


def test_empty_stream_falls_back_to_completion(tmp_path):
    service, user = _service(tmp_path)
    service.ai = _FakeAi(complete_text="补全后的排障建议：先扩容连接池，再查慢查询。")
    events = _collect(service, user)

    tokens = "".join(e["content"] for e in events if e["type"] == "token")
    assert "补全后的排障建议" in tokens
    assert events[-1]["type"] == "done"
    assert service.ai.complete_calls == 1


def test_empty_stream_and_failed_completion_uses_rule_candidate(tmp_path):
    service, user = _service(tmp_path)
    service.ai = _FakeAi(complete_fails=True)
    events = _collect(service, user)

    tokens = "".join(e["content"] for e in events if e["type"] == "token")
    assert tokens.strip(), "兜底后仍不应出现空白回答"
    assert events[-1]["type"] == "done"
    assert service.ai.complete_calls == 1