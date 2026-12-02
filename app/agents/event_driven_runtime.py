from __future__ import annotations

import logging  # 记录降级原因
import uuid  # 生成唯一 ID
from typing import Any  # 任意类型

from app.agents.events import AgentEvent, AgentEventType, AgentTask, CollaborationBlackboard, TaskPriority
from app.agents.coordinator import EventDrivenCoordinator
from app.agents.result import AgentRunResult, AgentStep
from app.core.config import Settings, get_settings
from app.core.enums import AlertType, Severity
from app.schemas.dtos import AiMessage
from app.services.alerting import normalize_alert_type, normalize_severity
from app.services.knowledge import KnowledgeService, SearchResult
from app.services.memory import RedisShortTermMemoryStore, compact_history_for_prompt
from app.services.privacy import PrivacySanitizer

logger = logging.getLogger(__name__)  # 运行时日志


class EventDrivenAgentRuntimeService:
    # 事件驱动运行时：告警对话 / 排障的统一入口
    def __init__(self, db: Any = None, settings: Settings | None = None):
        self.db = db                             # 数据库会话（可为空）
        self.settings = settings or get_settings()  # 全局配置
        self.sanitizer = PrivacySanitizer()      # 输入脱敏器
        self.coordinator = EventDrivenCoordinator(self.settings)  # 协调器
        self.memory_store = RedisShortTermMemoryStore(self.settings)  # Redis 短期记忆

    def run(
        self,
        user_input: str,
        *,
        user_id: int | None = None,
        session_id: str = "",
        owner: str = "",
        labels: dict[str, Any] | None = None,
        annotations: dict[str, Any] | None = None,
    ) -> AgentRunResult:
        labels = labels or {}            # 标签缺省为空
        annotations = annotations or {}  # 注解缺省为空
        model_input = self.sanitizer.sanitize(user_input)  # 输入脱敏
        explicit_priority = labels.get("severity") or annotations.get("severity")  # 显式优先级
        priority = normalize_severity(explicit_priority or _guess_priority(model_input))  # 归一优先级
        alert_type = normalize_alert_type(labels.get("alert_type") or labels.get("type") or annotations.get("alert_type") or _guess_alert_type(model_input))  # 归一告警类型
        intent = "ALERT" if explicit_priority or _looks_like_alert(model_input) else "CHAT"  # 判定意图
        risk_level = _risk_from_priority(priority)  # 由优先级推风险

        # 阶段2-1：从 Redis 加载近期记忆并压缩后注入黑板 metadata
        memory_brief = ""
        recent_messages = []
        if session_id and owner:
            try:
                recent_messages = self.memory_store.load_recent(owner, session_id)
            except Exception:
                recent_messages = []  # Redis 不可用时静默降级
            if recent_messages:
                compressed = compact_history_for_prompt(recent_messages, current_input=model_input)
                memory_brief = "\n".join(
                    f"[{m['role']}] {m['content']}" for m in compressed if m.get("role") != "system"
                )[:500]  # 截断防止过长

        knowledge, rag_note = self._retrieve_knowledge(model_input, intent, risk_level)  # 对话链路 RAG：仅告警语义触发

        board = self._new_board(user_id, session_id, user_input, model_input, intent, priority, alert_type)  # 建黑板
        # 把记忆摘要与召回证据写入根任务 metadata，供 ContextAgent / ResponseAgent 使用
        root = board.tasks.get("root")
        if root and (memory_brief or knowledge):
            updated_meta = dict(root.metadata)
            if memory_brief:
                updated_meta["memoryBrief"] = memory_brief
            if knowledge:  # 存成可 JSON 序列化的形态（黑板快照会落盘）
                updated_meta["retrievedKnowledge"] = [
                    {"source": item.source, "quote": item.content[:200], "score": round(item.score, 4)}
                    for item in knowledge
                ]
            from dataclasses import replace as dc_replace
            board = board.update_task(dc_replace(root, metadata=updated_meta))

        coordinator_run = self.coordinator.run_board(board)  # 运行异步协调
        accepted = coordinator_run.board.accepted_artifact()  # 取采纳产物
        steps = [  # 记录确定性执行步骤
            AgentStep(1, "CoordinatorAgent", "输入脱敏并做确定性归一（正则/规则提取优先级、告警类型、意图）", f"intent={intent}, alert_type={alert_type.value}, priority={priority.value}"),
            AgentStep(2, "CoordinatorAgent", "发布确定性事实 artifact 到黑板（不占用 Agent 认领预算）", f"risk={risk_level}, normalizedBy=rule"),
            AgentStep(3, "ContextAgent", "加载 Redis 短期记忆并压缩注入上下文", f"recentMessages={len(recent_messages)}, memoryBriefLen={len(memory_brief)}"),
            AgentStep(4, "ContextAgent", "按告警语义检索知识库（BM25 + 可选向量，异常自动降级）", rag_note or "未触发检索"),
            AgentStep(5, "ContextAgent / ResponseAgent", "按能力认领上下文准备与候选回复生成任务", f"rounds={coordinator_run.rounds}"),
            AgentStep(6, "SafetyAgent", "审查候选回复，通过后由 Coordinator 采纳", f"final={bool(accepted)}, minConfidence={self.settings.agent_final_accept_min_confidence}"),
        ]
        response = accepted.payload.get("content", "") if accepted else (  # 无采纳则用兜底文案
            f"已识别为 {priority.value}/{alert_type.value} 告警，请结合日志、Trace、指标和 Runbook 补齐证据链。"
            if intent == "ALERT"
            else "这是普通对话请求，当前不会触发 RAG、Incident 或工具队列。"
        )

        # 阶段2-1：将本轮用户输入回填到 Redis（助手回复由 ChatService 在流式结束后回填）
        if session_id and owner:
            try:
                self.memory_store.append(owner, session_id, "user", user_input)
            except Exception:
                pass  # Redis 不可用时静默降级

        response_messages = self._with_knowledge_prompt(response, knowledge)  # 命中的 Runbook 作为 system 证据带给模型
        return AgentRunResult(  # 组装运行结果
            intent=intent,  # 意图
            priority=priority,  # 级别
            alert_type=alert_type,  # 类型
            risk_level=risk_level,  # 风险
            assessment={"confidence": 0.8, "finalAcceptMinConfidence": self.settings.agent_final_accept_min_confidence},  # 结论
            retrieved_knowledge=knowledge,  # RAG 证据（真实召回，无召回则为空）
            response_messages=response_messages,  # 用户回复（有证据时前置 system）
            steps=steps,  # 执行步骤
            memory_brief=memory_brief,  # 记忆摘要
            collaboration_events=list(coordinator_run.board.events),  # 事件流
            collaboration_tasks=list(coordinator_run.board.tasks.values()),  # 任务表
            collaboration_artifacts=list(coordinator_run.board.artifacts),  # 产物流
        )

    def _retrieve_knowledge(self, model_input: str, intent: str, risk_level: str) -> tuple[list[SearchResult], str]:
        """按 README 口径召回知识：只有告警语义 + 中高风险才检索，普通 Chat 不进 RAG。

        返回 (命中列表, 一句话备注)；任何异常都降级为空，不阻断对话。
        """
        if not self.settings.chat_rag_enabled:
            return [], "对话 RAG 已关闭"
        if intent != "ALERT" or risk_level not in {"MEDIUM", "HIGH"}:
            return [], "非告警/低风险，跳过检索"
        if self.db is None:
            return [], "未注入数据库会话，跳过检索"
        query = _chat_query(model_input)
        if not query:
            return [], "提问过短，跳过检索"
        try:
            hits = KnowledgeService(self.db, self.settings).retrieve(query)
        except Exception as exc:  # 检索失败不能影响对话本身
            logger.warning("对话 RAG 检索失败，已降级: %s", exc, exc_info=True)
            return [], f"检索失败已降级（{type(exc).__name__}）"
        if not hits:
            return [], f"query=「{query}」无召回"
        sources = "、".join(sorted({item.source for item in hits}))
        return hits, f"query=「{query}」命中 {len(hits)} 条，来源：{sources}"

    @staticmethod
    def _with_knowledge_prompt(content: str, knowledge: list[SearchResult]) -> list[AiMessage]:
        """把召回片段编号后放进 system，要求模型按 [n] 标注依据；无召回则原样返回。"""
        if not knowledge:
            return [AiMessage(role="assistant", content=content)]
        excerpt = "\n".join(
            f"[{index}] {item.source}：{item.content[:400]}" for index, item in enumerate(knowledge, start=1)
        )
        system = AiMessage(
            role="system",
            content="以下是知识库召回的 Runbook 片段，请在草稿基础上补全，并用 [n] 标注依据；没有依据的内容不要编造。\n" + excerpt,
        )
        return [system, AiMessage(role="user", content="请补全上面的候选研判"), AiMessage(role="assistant", content=content)]

    def _new_board(
        self,
        user_id: int | None,
        session_id: str,
        user_input: str,
        model_input: str,
        intent: str,
        priority: Severity,
        alert_type: AlertType,
    ) -> CollaborationBlackboard:
        root = AgentTask(  # 根任务：承载归一化结果
            id="root",
            title="告警研判 Root Task",
            description="识别意图、优先级、告警类型，并决定是否进入上下文链路。",
            priority=TaskPriority.CRITICAL if priority in {Severity.P0, Severity.P1} else TaskPriority.NORMAL,  # P0/P1 为紧急
            metadata={"intent": intent, "priority": priority.value, "alertType": alert_type.value},  # 归一结果
        )
        board = CollaborationBlackboard(  # 初始化黑板
            turn_id=uuid.uuid4().hex,
            user_id=user_id,
            session_id=session_id,
            user_input=user_input,
            model_input=model_input,
        )
        return board.add_task(root).append_event(  # 加入根任务并登记创建事件
            AgentEvent(
                type=AgentEventType.TASK_CREATED,  # 任务创建事件
                actor="CoordinatorAgent",
                task_id=root.id,
                message=root.title,
                metadata=root.metadata,
            )
        )


def _chat_query(text: str, limit: int = 80) -> str:
    """把对话输入压成检索词：去 URL/长串噪声，取首行，过短视为寒暄不检索。"""
    first_line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    compact = " ".join(first_line.replace("http://", " ").replace("https://", " ").split())
    compact = compact[:limit].strip()
    return compact if len(compact) >= 6 else ""


def _looks_like_alert(text: str) -> bool:
    lowered = text.lower()  # 转小写
    return any(  # 命中任一告警关键词即判定为告警
        word in lowered
        for word in ["告警", "报警", "异常", "错误率", "超时", "不可用", "p0", "p1", "p2", "incident", "alert"]
    )


def _guess_priority(text: str) -> str:
    lowered = text.lower()  # 转小写
    if any(word in lowered for word in ["p0", "全站", "核心链路中断", "资损"]):  # P0 信号
        return "P0"
    if any(word in lowered for word in ["p1", "critical", "不可用", "失败率"]):  # P1 信号
        return "P1"
    if any(word in lowered for word in ["p3", "info", "恢复", "观察"]):  # P3 信号
        return "P3"
    return "P3"  # 默认 P3


def _risk_from_priority(priority: Severity) -> str:
    if priority == Severity.P0:  # P0 -> 高风险
        return "HIGH"
    if priority in {Severity.P1, Severity.P2}:  # P1/P2 -> 中风险
        return "MEDIUM"
    return "LOW"  # 其余低风险


def _guess_alert_type(text: str) -> str:
    lowered = text.lower()  # 转小写
    if any(word in lowered for word in ["发布", "变更", "deploy", "release"]):  # 变更类
        return "event"
    if any(word in lowered for word in ["cpu", "内存", "磁盘", "主机", "容器", "node"]):  # 主机类
        return "host"
    if any(word in lowered for word in ["订单", "支付", "核销率", "成功率", "业务"]):  # 业务类
        return "business"
    return "problem"  # 默认问题类


def status() -> dict:
    settings = get_settings()  # 读取配置
    return {
        "status": "READY",  # 运行时就绪
        "domain": "alerting",  # 领域
        "runtime": "event_driven_multi_agent",  # 运行时类型
        "maxSteps": settings.agent_runtime_max_steps,  # 最大轮数
        "maxClaimsPerRound": settings.agent_runtime_max_claims_per_round,  # 每轮最大认领数
        "maxClaimsPerAgent": settings.agent_runtime_max_claims_per_agent,  # 每 Agent 最大认领数
        "finalAcceptMinConfidence": settings.agent_final_accept_min_confidence,  # 采纳最小置信度
    }