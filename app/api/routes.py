import hmac
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, StreamingResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.ingest_auth import require_ingest_auth
from app.core.security import current_user, require_admin
from app.core.tenancy import incident_in_scope, tenant_scope
from app.models.entities import AlertEvent, DeadLetterRecord, Incident, NotificationRecord, ToolJob, UserAccount
from app.schemas.dtos import AckRequest, AlertIngestResponse, AlertWebhookRequest, ChatRequest, IncidentNoteRequest, KnowledgeIngestRequest, KnowledgeIngestResponse, ResolveRequest, authority
from app.services.alerting import AlertIngestService, IncidentService
from app.services.chat import ChatService
from app.services.checkpoint import CheckpointStore
from app.services.knowledge import KnowledgeService
from app.services.model_assets import finetuned_model_status
from app.services.report import ReportService
from app.services.skills import AlertSkillLibrary

router = APIRouter()


@router.get("/actuator/health")
def health():
    return {"status": "UP", "service": "EvoHarnessAlert"}


@router.get("/api/profile")
def profile(user: Annotated[UserAccount, Depends(current_user)]):
    return {"id": user.id, "username": user.username, "displayName": user.display_name, "roles": [authority(role) for role in user.roles]}


@router.post("/api/alerts/webhook")
async def ingest_webhook(
    request: AlertWebhookRequest,
    raw_request: Request,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[None, Depends(require_ingest_auth)] = None,
):
    result = AlertIngestService(db, get_settings()).ingest_webhook(request)
    return AlertIngestResponse(alertId=result.alert.id, incidentId=result.incident.id if result.incident else None, severity=result.alert.severity, alertType=result.alert.alert_type, status=result.alert.status, fingerprint=result.alert.fingerprint, queuedJobs=result.queued_jobs, message="告警已接收")


@router.post("/api/alerts/prometheus")
async def ingest_prometheus(
    payload: dict[str, Any],
    raw_request: Request,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[None, Depends(require_ingest_auth)] = None,
):
    try:
        results = AlertIngestService(db, get_settings()).ingest_prometheus(payload)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"message": f"已接收 {len(results)} 条 Prometheus 告警", "items": [AlertIngestResponse(alertId=item.alert.id, incidentId=item.incident.id if item.incident else None, severity=item.alert.severity, alertType=item.alert.alert_type, status=item.alert.status, fingerprint=item.alert.fingerprint, queuedJobs=item.queued_jobs, message="告警已接收").model_dump() for item in results]}


@router.get("/api/agent/status")
def agent_status(user: Annotated[UserAccount, Depends(current_user)]):
    settings = get_settings()
    provider = settings.ai_provider.lower()
    model = settings.ollama_model if provider == "ollama" else settings.openai_model if provider == "openai" else "mock"
    if provider == "mock":
        warning = "AI_PROVIDER=mock：研判结果来自模板文案，不会调用大模型。设置 AI_PROVIDER=openai 与 OPENAI_* 后重启即可接入真实模型。"
    elif provider == "openai" and not settings.openai_api_key.strip():
        warning = "AI_PROVIDER=openai 但未配置 OPENAI_API_KEY，研判会降级为模板并在轨迹里记录失败原因。"
    else:
        warning = ""
    return {
        "provider": provider,
        "model": model,
        "realModelEnabled": provider in {"ollama", "openai"},
        "warning": warning,
        # 微调模型资产自检：GGUF/Modelfile 是否就绪、多大、怎么注册进 Ollama
        "finetunedModel": finetuned_model_status(settings),
        "agentFramework": {"requested": settings.agent_framework, "active": "event_driven_multi_agent", "available": ["event_driven_multi_agent"], "fallback": False},
        "agents": [
            {"name": "CoordinatorAgent", "status": "READY", "description": "确定性归一、任务板调度与最终采纳"},
            {"name": "ContextAgent", "status": "READY", "description": "检索 runbook、知识库和会话记忆"},
            {"name": "ResponseAgent", "status": "READY", "description": "生成摘要、影响判断和处置建议"},
            {"name": "SafetyAgent", "status": "READY", "description": "审查候选回复的安全性与止血建议"},
        ],
        "skills": AlertSkillLibrary.status_items(),
        "loop": {
            "type": "event-driven-multi-agent",
            "maxSteps": settings.agent_runtime_max_steps,
            "maxClaimsPerRound": settings.agent_runtime_max_claims_per_round,
            "maxClaimsPerAgent": settings.agent_runtime_max_claims_per_agent,
            "finalAcceptMinConfidence": settings.agent_final_accept_min_confidence,
            "scheduler": "claim-based-actor-runtime",
        },
    }


@router.post("/api/chat/stream")
def chat_stream(request: ChatRequest, user: Annotated[UserAccount, Depends(current_user)], db: Annotated[Session, Depends(get_db)]):
    """对话式排障（SSE 流式）：值班人员贴告警原文或追问根因。"""
    service = ChatService(db, get_settings())
    return StreamingResponse(service.stream_chat(user, request), media_type="text/event-stream")


@router.get("/api/admin/alerts")
def admin_alerts(
    user: Annotated[UserAccount, Depends(current_user)],
    db: Annotated[Session, Depends(get_db)],
    tenant_id: str | None = None,
):
    """查询告警列表：默认只返回本租户；管理员可传 ?tenant_id=<其它租户> 或 * 跨租户。"""
    return ReportService(db).alerts(tenant_id=tenant_scope(user, tenant_id))


@router.get("/api/admin/incidents")
def admin_incidents(
    user: Annotated[UserAccount, Depends(current_user)],
    db: Annotated[Session, Depends(get_db)],
    tenant_id: str | None = None,
):
    """查询事件列表：默认只返回本租户；管理员可传 ?tenant_id=<其它租户> 或 * 跨租户。"""
    return ReportService(db).incidents(tenant_id=tenant_scope(user, tenant_id))


@router.post("/api/admin/incidents/{incident_id}/ack")
def ack_incident(incident_id: int, request: AckRequest, user: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    incident_in_scope(db, user, incident_id)
    try:
        return ReportService(db)._incident(IncidentService(db).acknowledge(incident_id, request.actor, request.note))
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/api/admin/incidents/{incident_id}/resolve")
def resolve_incident(incident_id: int, request: ResolveRequest, user: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    incident_in_scope(db, user, incident_id)
    try:
        return ReportService(db)._incident(IncidentService(db).resolve(incident_id, request.actor, request.note))
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/api/admin/incidents/{incident_id}/notes")
def add_incident_note(incident_id: int, request: IncidentNoteRequest, user: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    incident_in_scope(db, user, incident_id)
    try:
        row = IncidentService(db).add_note(incident_id, request.actor, request.note)
        return {"id": row.id, "incidentId": row.incident_id, "actor": row.actor, "note": row.note, "createdAt": row.created_at}
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/api/admin/incidents/{incident_id}/notes")
def incident_notes(incident_id: int, user: Annotated[UserAccount, Depends(current_user)], db: Annotated[Session, Depends(get_db)]):
    incident_in_scope(db, user, incident_id)
    return ReportService(db).incident_notes(incident_id)


@router.post("/api/admin/alerts/{alert_id}/reassess")
def reassess_alert(alert_id: int, _: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    """重新研判一条告警：崩溃现场会被续跑，不会把已经跑完的轮次重做。"""
    alert = db.get(AlertEvent, alert_id)
    if alert is None:
        raise HTTPException(status_code=404, detail="告警不存在")
    return AlertIngestService(db, get_settings()).reassess(alert)


@router.get("/api/admin/checkpoints")
def admin_checkpoints(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)], limit: int = 50):
    """查看最近运行态现场：RUNNING 表示可续跑，FAILED 表示上一轮崩在这里。"""
    rows = CheckpointStore(db).list_recent(limit=max(1, min(limit, 200)))
    return [
        {
            "runKey": row.run_key,
            "rounds": row.rounds,
            "status": row.status,
            "error": row.error,
            "updatedAt": row.updated_at,
        }
        for row in rows
    ]


@router.delete("/api/admin/checkpoints/{run_key}")
def reset_checkpoint(run_key: str, _: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    """手动作废现场，强制该告警下次重新跑一遍协作。"""
    return {"deleted": CheckpointStore(db).reset(run_key), "runKey": run_key}


@router.get("/api/admin/ledger-records")
def admin_ledger(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).ledger_records()


@router.get("/api/admin/notifications")
def admin_notifications(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).notification_records()


@router.get("/api/admin/tool-jobs")
def admin_tool_jobs(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).tool_jobs()


@router.get("/api/admin/dead-letters")
def admin_dead_letters(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).dead_letters()


@router.get("/api/admin/agent-traces")
def admin_agent_traces(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).agent_run_traces()


@router.get("/api/admin/tool-audits")
def admin_tool_audits(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).tool_audits()


@router.post("/api/admin/knowledge")
def ingest_knowledge(request: KnowledgeIngestRequest, _: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    chunks = KnowledgeService(db, get_settings()).ingest(request.source, request.content)
    return KnowledgeIngestResponse(source=request.source, chunks=chunks)


@router.get("/api/admin/knowledge/status")
def knowledge_status(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return KnowledgeService(db, get_settings()).status()


@router.post("/api/admin/knowledge/file")
async def ingest_file(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)], file: UploadFile = File(...)):
    chunks = KnowledgeService(db, get_settings()).ingest_file(file.filename or "uploaded-file", await file.read())
    return KnowledgeIngestResponse(source=file.filename or "uploaded-file", chunks=chunks)


@router.post("/api/admin/alerts/ingest")
def admin_ingest_alert(
    request: AlertWebhookRequest,
    _: Annotated[UserAccount, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """人工投递告警入口：仅管理员可通过此接口手动创建告警。

    与 webhook/prometheus 的区别：
    - 走 Basic Auth + ROLE_ADMIN 鉴权，不走 Bearer Token
    - 用于值班人员在控制台手动补录或测试告警
    """
    result = AlertIngestService(db, get_settings()).ingest_webhook(request)
    return AlertIngestResponse(
        alertId=result.alert.id,
        incidentId=result.incident.id if result.incident else None,
        severity=result.alert.severity,
        alertType=result.alert.alert_type,
        status=result.alert.status,
        fingerprint=result.alert.fingerprint,
        queuedJobs=result.queued_jobs,
        message="人工告警已接收",
    )


@router.get("/metrics")
def prometheus_metrics(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """Prometheus 抓取端点：暴露核心业务指标（text/plain OpenMetrics 格式）。

    配置了 ``METRICS_TOKEN`` 时要求 ``X-Metrics-Token`` 或 ``Authorization: Bearer``；
    未配置时不校验（只在显式设置后才 fail closed，避免破坏本地演示与默认 scrape 配置）。
    """
    expected = (settings.metrics_token or "").strip()
    if expected:
        provided = (request.headers.get("x-metrics-token") or "").strip()
        if not provided:
            authorization = (request.headers.get("authorization") or "").strip()
            if authorization.lower().startswith("bearer "):
                provided = authorization[7:].strip()
        if not provided or not hmac.compare_digest(provided, expected):
            raise HTTPException(401, "Prometheus 抓取需要有效的 METRICS_TOKEN")
    # 告警计数按 severity 分组
    alert_counts = dict(
        db.query(AlertEvent.severity, func.count(AlertEvent.id))
        .group_by(AlertEvent.severity).all()
    )
    # 事件计数按状态分组
    incident_counts = dict(
        db.query(Incident.status, func.count(Incident.id))
        .group_by(Incident.status).all()
    )
    # 工具任务计数按状态分组
    job_counts = dict(
        db.query(ToolJob.status, func.count(ToolJob.id))
        .group_by(ToolJob.status).all()
    )
    # 通知记录计数按状态分组
    notification_counts = dict(
        db.query(NotificationRecord.status, func.count(NotificationRecord.id))
        .group_by(NotificationRecord.status).all()
    )
    # 死信总数
    dead_letter_total = db.query(func.count(DeadLetterRecord.id)).scalar() or 0

    lines = [
        "# HELP evoalert_alerts_total Total alerts by severity.",
        "# TYPE evoalert_alerts_total gauge",
    ]
    for sev in ["P0", "P1", "P2", "P3"]:
        lines.append(f'evoalert_alerts_total{{severity="{sev}"}} {alert_counts.get(sev, 0)}')

    lines += [
        "# HELP evoalert_incidents_total Total incidents by status.",
        "# TYPE evoalert_incidents_total gauge",
    ]
    for status in ["OPEN", "ACKNOWLEDGED", "RESOLVED"]:
        lines.append(f'evoalert_incidents_total{{status="{status}"}} {incident_counts.get(status, 0)}')

    lines += [
        "# HELP evoalert_tool_jobs_total Total tool jobs by status.",
        "# TYPE evoalert_tool_jobs_total gauge",
    ]
    for status in ["PENDING", "RUNNING", "SUCCESS", "FAILED", "DEAD"]:
        lines.append(f'evoalert_tool_jobs_total{{status="{status}"}} {job_counts.get(status, 0)}')

    lines += [
        "# HELP evoalert_notifications_total Total notifications by status.",
        "# TYPE evoalert_notifications_total gauge",
    ]
    for status in ["SUCCESS", "FAILED"]:
        lines.append(f'evoalert_notifications_total{{status="{status}"}} {notification_counts.get(status, 0)}')

    lines += [
        "# HELP evoalert_dead_letters_total Total dead letter records.",
        "# TYPE evoalert_dead_letters_total gauge",
        f"evoalert_dead_letters_total {dead_letter_total}",
    ]

    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4; charset=utf-8")
