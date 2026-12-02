from __future__ import annotations

import json  # JSON 编解码
import logging  # 运行日志（流式降级、空输出重试）
from typing import Iterable  # 可迭代对象

import httpx  # HTTP 客户端

from app.core.config import Settings  # 全局配置
from app.schemas.dtos import AiMessage  # 对话消息 DTO

logger = logging.getLogger(__name__)


class PromptTemplates:
    @staticmethod
    def alert_assessment(payload: str) -> list[AiMessage]:
        # 告警研判的固定提示模板：要求模型只返回 JSON 判断题干字段
        return [AiMessage(role="system", content="你是 EvoHarnessAlert 告警助手。只返回 JSON，字段包含 summary、impact、rootCauseHint、runbookHint。"), AiMessage(role="user", content=payload)]


class AiClient:
    # AI 客户端：按配置 provider 分发到 ollama / openai / mock
    def __init__(self, settings: Settings): self.settings = settings
    def _timeout(self) -> float:
        # 模型调用超时统一读配置，避免把推理型模型卡死在固定 60 秒上
        return float(getattr(self.settings, "ai_timeout_seconds", 60.0))
    def complete(self, messages: list[AiMessage]) -> str:
        provider = self.settings.ai_provider.lower()  # 取 provider 并转小写
        if provider == "ollama": return self._ollama(messages)  # 本地 Ollama
        if provider == "openai": return self._openai(messages)  # 远程 OpenAI 兼容
        return self._mock(messages)  # 测试用 mock
    async def stream(self, messages: list[AiMessage]):
        """流式输出：OpenAI 兼容 chat 走真实 SSE 增量，其余协议回退到整体生成后切片。

        推理型模型可能把 max_tokens 全花在 reasoning_content 上、正文为空；
        此时 _openai_stream_chat 不会产出任何片段，这里会自动回退到 complete()。
        """
        provider = self.settings.ai_provider.lower()
        if provider == "openai" and self.settings.openai_wire_api != "responses":
            produced = False
            try:
                async for piece in self._openai_stream_chat(messages):
                    produced = True
                    yield piece
            except Exception:  # 上游流式异常不阻断对话，退化为整段生成
                logger.warning("模型流式输出失败，回退到整段生成", exc_info=True)
            if produced:
                return
        for chunk in split_text(self.complete(messages), 24): yield chunk

    async def _openai_stream_chat(self, messages: list[AiMessage]):
        """调用 /chat/completions 的 stream=true，只透出 delta.content（忽略推理片段）。"""
        base = self.settings.openai_base_url.rstrip("/")
        headers = {**self.settings.openai_extra_headers, "Authorization": f"Bearer {self.settings.openai_api_key}"}
        payload = {
            "model": self.settings.openai_model,
            "messages": [m.model_dump() for m in messages],
            "temperature": self.settings.ai_temperature,
            "max_tokens": self.settings.ai_max_tokens,
            "stream": True,
        }
        async with httpx.AsyncClient(timeout=self._timeout(), trust_env=self.settings.ai_trust_env) as client:
            async with client.stream("POST", f"{base}/chat/completions", headers=headers, json=payload) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        return
                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    choices = event.get("choices") or []
                    if not choices:
                        continue
                    piece = (choices[0].get("delta") or {}).get("content") or ""
                    if piece:
                        yield piece
    def _ollama(self, messages: list[AiMessage]) -> str:
        # 调用本地 Ollama 的 /api/chat 接口
        response = httpx.post(f"{self.settings.ollama_base_url}/api/chat", json={"model": self.settings.ollama_model, "messages": [m.model_dump() for m in messages], "stream": False}, timeout=self._timeout()); response.raise_for_status(); return response.json()["message"]["content"]
    def _openai(self, messages: list[AiMessage]) -> str:
        headers = {**self.settings.openai_extra_headers, "Authorization": f"Bearer {self.settings.openai_api_key}"}
        base = self.settings.openai_base_url.rstrip("/")
        if self.settings.openai_wire_api == "responses":
            if self.settings.openai_responses_stream:
                return self._responses_stream(messages, base, headers)
            response = httpx.post(
                f"{base}/responses", headers=headers,
                json={"model": self.settings.openai_model, "input": [{"role": m.role, "content": [{"type": "input_text", "text": m.content}]} for m in messages],
                      "max_output_tokens": self.settings.ai_max_tokens, "stream": False, "store": False},
                timeout=self._timeout(), trust_env=self.settings.ai_trust_env,
            )
            response.raise_for_status()
            data = response.json()
            if data.get("status") != "completed":
                raise ValueError("Model response did not complete")
            text = "".join(part.get("text", "") for item in data.get("output", [])
                           if item.get("type") == "message" for part in item.get("content", [])
                           if part.get("type") == "output_text")
            if not text.strip():
                raise ValueError("Model returned empty text")
            return text
        # 调用 OpenAI 兼容的 /chat/completions 接口（可指向 Moonshot/Kimi 等）
        return self._chat_completion(messages)

    def _chat_completion(self, messages: list[AiMessage]) -> str:
        """chat/completions 调用；推理型模型可能把额度全花在思考上导致正文为空，按需加倍重试一次。"""
        base = self.settings.openai_base_url.rstrip("/")
        headers = {**self.settings.openai_extra_headers, "Authorization": f"Bearer {self.settings.openai_api_key}"}
        base_budget = max(256, int(self.settings.ai_max_tokens))
        ceiling = 6144
        budgets = tuple(dict.fromkeys((base_budget, min(base_budget * 2, ceiling), min(base_budget * 3, ceiling))))
        for attempt, max_tokens in enumerate(budgets):
            response = httpx.post(
                f"{base}/chat/completions", headers=headers,
                json={"model": self.settings.openai_model, "messages": [m.model_dump() for m in messages],
                      "temperature": self.settings.ai_temperature, "max_tokens": max_tokens},
                timeout=self._timeout(), trust_env=self.settings.ai_trust_env,
            )
            response.raise_for_status()
            choice = response.json()["choices"][0]
            text = (choice.get("message") or {}).get("content") or ""
            if text.strip():
                return text
            if choice.get("finish_reason") != "length" or attempt:
                break
            logger.warning("模型正文为空且触达 max_tokens=%s，提升预算重试（共 %s 档）", max_tokens, len(budgets))
        raise ValueError("Model returned empty text")
    def _responses_stream(self, messages, base, headers) -> str:
        chunks = []
        with httpx.Client(timeout=self._timeout(), trust_env=self.settings.ai_trust_env) as client:
            with client.stream("POST", f"{base}/responses", headers=headers, json={
                "model": self.settings.openai_model,
                "input": [{"role": m.role, "content": [{"type": "input_text", "text": m.content}]} for m in messages],
                "max_output_tokens": self.settings.ai_max_tokens, "stream": True, "store": False,
            }) as response:
                response.raise_for_status()
                for line in response.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        break
                    event = json.loads(raw)
                    kind = event.get("type")
                    if kind == "response.output_text.delta":
                        chunks.append(event.get("delta", ""))
                    elif kind in {"response.failed", "response.incomplete", "error"}:
                        raise ValueError("Model stream failed or was incomplete")
                    elif kind == "response.completed":
                        text = "".join(chunks)
                        if not text.strip():
                            raise ValueError("Model stream returned empty text")
                        return text
        raise ValueError("Model stream ended without completion")

    def _mock(self, messages: list[AiMessage]) -> str:
        # mock 模式：不调模型，返回固定 JSON 研判占位
        return json.dumps({"summary": "告警已完成基础研判", "impact": "请结合指标和日志确认影响范围", "rootCauseHint": "优先检查最近发布、依赖状态和资源水位", "runbookHint": "先止血，再定位；必要时升级给值班负责人"}, ensure_ascii=False)


def split_text(text: str, size: int) -> Iterable[str]:
    # 按固定长度切分文本，用于模拟流式输出
    for index in range(0, len(text), size): yield text[index:index + size]
