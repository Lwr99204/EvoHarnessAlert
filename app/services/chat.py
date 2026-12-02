"""对话式排障服务：SSE 流式输出一轮告警问答。

参考 mindbridge-py 的 app/services/chat.py 移植。

流程：
1. AlertAgentHarness.run() 完成业务编排（脱敏/运行时/记忆/轨迹）；
2. 先给客户端发 meta 事件（带回 sessionId，客户端后续轮次要带上）；
3. 用模型流式接口逐 token 输出回复；
4. 输出完毕把完整回复写回会话记忆，发 done 事件。

事件格式（SSE）：
    event: meta\ndata: {"type":"meta","sessionId":"..."}\n\n
    event: token\ndata: {"type":"token","content":"..."}\n\n
    event: done\ndata: {"type":"done"}\n\n
"""

from __future__ import annotations

import asyncio
import json
import logging

from sqlalchemy.orm import Session

from app.agents.harness import AlertAgentHarness
from app.core.config import Settings
from app.models.entities import UserAccount
from app.schemas.dtos import ChatRequest, ChatStreamEvent
from app.services.ai import AiClient, split_text

logger = logging.getLogger(__name__)


class ChatService:
    def __init__(self, db: Session, settings: Settings):
        self.db = db
        self.settings = settings
        self.ai = AiClient(settings)
        self.agent_harness = AlertAgentHarness(db, settings)

    async def stream_chat(self, user: UserAccount, request: ChatRequest):
        """流式对话主循环；任何一步失败都不应中断 SSE，而是记录后发 done。

        阶段2-4增强：在 meta 之后、token 之前发送 trace 事件，携带
        intent/severity/traceId/assessment 摘要，使前端可在流式输出
        开始前就展示研判元数据（严重级别、意图、轨迹链接）。
        """
        # 0) 先给一个状态事件：多 Agent 研判需要若干秒，避免前端长时间空白
        yield sse("status", {"type": "status", "content": "正在检索知识库并完成多 Agent 研判…"})

        # 1) 业务编排：脱敏、运行时研判、记忆、轨迹。
        # 放线程里跑，事件循环才能及时把上面的状态事件刷给客户端。
        outcome = await asyncio.to_thread(self.agent_harness.run, user, request)

        yield sse("status", {"type": "status", "content": "研判完成，正在生成回答…"})

        # 2) meta 事件：告知客户端会话 ID（多轮对话要回传）
        yield sse("meta", ChatStreamEvent(type="meta", sessionId=outcome.session_id).model_dump())

        # 2.5) trace 事件：研判元数据快照（前端可立即展示级别/意图/轨迹ID）
        yield sse("trace", ChatStreamEvent(
            type="trace",
            sessionId=outcome.session_id,
            intent=outcome.intent,
            severity=outcome.severity,
            traceId=outcome.trace_id,
            assessment=outcome.assessment,
            knowledge=[
                {"source": item.source, "quote": item.content[:200], "score": round(item.score, 4)}
                for item in outcome.retrieved_knowledge
            ],
        ).model_dump())

        # 3) 流式输出回复内容
        assistant: list[str] = []
        try:
            async for token in self.ai.stream(outcome.response_messages):
                if not token:
                    continue
                assistant.append(token)
                yield sse("token", ChatStreamEvent(type="token", sessionId=outcome.session_id, content=token).model_dump())
        except Exception as exc:  # 流式失败：记录日志，稍后走兜底
            logger.warning("对话流式输出失败 session=%s: %s", outcome.session_id, exc, exc_info=True)

        # 3.5) 兜底：推理型模型可能把预算全花在思考上导致一个 token 都没有。
        # 先试非流式补一次（内部自带预算阶梯），再退到规则候选文案，保证前端不空白。
        if not assistant:
            fallback = await self._fallback_reply(outcome)
            for piece in split_text(fallback, 24):
                assistant.append(piece)
                yield sse("token", ChatStreamEvent(type="token", sessionId=outcome.session_id, content=piece).model_dump())

        # 4) 完整回复写回会话记忆（空回复不写，避免污染历史）
        if assistant:
            self.agent_harness.save_assistant_message(user, outcome.session_id, "".join(assistant))

        yield sse("done", ChatStreamEvent(type="done", sessionId=outcome.session_id).model_dump())

    async def _fallback_reply(self, outcome) -> str:
        """流式为空时的兜底文本：优先非流式补一次，其次规则候选，最后给可读提示。"""
        try:
            text = await self.ai.complete(outcome.response_messages)
            if text.strip():
                return text
        except Exception as exc:  # noqa: BLE001 - 兜底失败不应中断 SSE
            logger.warning("流式兜底补全失败 session=%s: %s", outcome.session_id, exc)
        messages = outcome.response_messages or []
        if messages and messages[-1].role == "assistant" and messages[-1].content.strip():
            return messages[-1].content
        return "AI 服务暂时没有返回内容，请稍后重试；初步研判已记录在左侧轨迹里。"




def sse(event: str, data: dict) -> str:
    """格式化一条 SSE 事件；ensure_ascii=False 保证中文原样输出。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"
