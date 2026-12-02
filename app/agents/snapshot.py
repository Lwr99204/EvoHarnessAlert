"""黑板序列化。

断点续跑需要一个「能把运行到一半的协作状态原样存下来、再原样装回去」的表示。
这里只做纯数据转换，不碰数据库，方便单测和复用：

- 枚举按 value 存（`TaskStatus.CLAIMED` -> `"CLAIMED"`），读取时按 value 还原；
- frozenset / tuple 统一存成 list（JSON 没有集合类型）；
- 未知枚举值直接报错，而不是悄悄退回默认值——能存进去的东西一定能装回来。
"""

from __future__ import annotations

from typing import Any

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


def _task_to_dict(task: AgentTask) -> dict[str, Any]:
    return {
        "id": task.id,
        "title": task.title,
        "description": task.description,
        "priority": task.priority.value,
        "status": task.status.value,
        "required_capabilities": sorted(task.required_capabilities),
        "created_by": task.created_by,
        "claimed_by": list(task.claimed_by),
        "depends_on": list(task.depends_on),
        "metadata": task.metadata,
    }


def _task_from_dict(data: dict[str, Any]) -> AgentTask:
    return AgentTask(
        id=data["id"],
        title=data["title"],
        description=data.get("description", ""),
        priority=TaskPriority(data.get("priority", TaskPriority.NORMAL.value)),
        status=TaskStatus(data.get("status", TaskStatus.OPEN.value)),
        required_capabilities=frozenset(data.get("required_capabilities", ())),
        created_by=data.get("created_by", "CoordinatorAgent"),
        claimed_by=tuple(data.get("claimed_by", ())),
        depends_on=tuple(data.get("depends_on", ())),
        metadata=dict(data.get("metadata", {})),
    )


def _message_to_dict(message: AgentMessage) -> dict[str, Any]:
    return {
        "id": message.id,
        "sender": message.sender,
        "recipient": message.recipient,
        "content": message.content,
        "task_id": message.task_id,
        "kind": message.kind,
        "metadata": message.metadata,
    }


def _message_from_dict(data: dict[str, Any]) -> AgentMessage:
    return AgentMessage(
        id=data["id"],
        sender=data["sender"],
        recipient=data["recipient"],
        content=data["content"],
        task_id=data.get("task_id", ""),
        kind=data.get("kind", "REQUEST"),
        metadata=dict(data.get("metadata", {})),
    )


def _artifact_to_dict(artifact: AgentArtifact) -> dict[str, Any]:
    return {
        "id": artifact.id,
        "owner": artifact.owner,
        "kind": artifact.kind,
        "payload": artifact.payload,
        "confidence": artifact.confidence,
        "task_id": artifact.task_id,
        "metadata": artifact.metadata,
    }


def _artifact_from_dict(data: dict[str, Any]) -> AgentArtifact:
    return AgentArtifact(
        id=data["id"],
        owner=data["owner"],
        kind=data["kind"],
        payload=dict(data.get("payload", {})),
        confidence=data.get("confidence", 1.0),
        task_id=data.get("task_id", ""),
        metadata=dict(data.get("metadata", {})),
    )


def _event_to_dict(event: AgentEvent) -> dict[str, Any]:
    return {
        "type": event.type.value,
        "actor": event.actor,
        "task_id": event.task_id,
        "artifact_id": event.artifact_id,
        "message": event.message,
        "metadata": event.metadata,
    }


def _event_from_dict(data: dict[str, Any]) -> AgentEvent:
    return AgentEvent(
        type=AgentEventType(data["type"]),
        actor=data["actor"],
        task_id=data.get("task_id", ""),
        artifact_id=data.get("artifact_id", ""),
        message=data.get("message", ""),
        metadata=dict(data.get("metadata", {})),
    )


def board_to_dict(board: CollaborationBlackboard) -> dict[str, Any]:
    """把黑板序列化成可 JSON 化的 dict。"""

    return {
        "turn_id": board.turn_id,
        "user_id": board.user_id,
        "session_id": board.session_id,
        "user_input": board.user_input,
        "model_input": board.model_input,
        "tasks": {task_id: _task_to_dict(task) for task_id, task in board.tasks.items()},
        "messages": [_message_to_dict(item) for item in board.messages],
        "artifacts": [_artifact_to_dict(item) for item in board.artifacts],
        "events": [_event_to_dict(item) for item in board.events],
        "final_artifact_id": board.final_artifact_id,
    }


def board_from_dict(data: dict[str, Any]) -> CollaborationBlackboard:
    """还原黑板。序列化格式变了会直接抛 KeyError/ValueError，不静默降级。"""

    return CollaborationBlackboard(
        turn_id=data["turn_id"],
        user_id=data.get("user_id"),
        session_id=data.get("session_id", ""),
        user_input=data.get("user_input", ""),
        model_input=data.get("model_input", ""),
        tasks={task_id: _task_from_dict(item) for task_id, item in data.get("tasks", {}).items()},
        messages=tuple(_message_from_dict(item) for item in data.get("messages", [])),
        artifacts=tuple(_artifact_from_dict(item) for item in data.get("artifacts", [])),
        events=tuple(_event_from_dict(item) for item in data.get("events", [])),
        final_artifact_id=data.get("final_artifact_id", ""),
    )