"""多租户范围解析。

把「当前用户 + 请求里的 tenant_id」折算成一个查询过滤值，避免每个接口各写一遍
权限判断。规则刻意保守：

- 不传 tenant_id：一律看自己所属租户（管理员也一样，默认不越权）
- 传自己的租户：正常
- 传其他租户：只有 ROLE_ADMIN 允许，其余 403
- 管理员传 `*` 或 `all`：不限制（跨租户巡检用）

写操作（确认/解决/备注）不提供跨租户入口：管理员只能改自己租户的事件，
越权访问一律按「不存在」处理，避免用 404/403 的差异探测其他租户的数据。
"""

from __future__ import annotations

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.models.entities import Incident, UserAccount

DEFAULT_TENANT = "default"
ALL_TENANTS = frozenset({"*", "all"})


def user_tenant(user: UserAccount) -> str:
    """用户所属租户；历史账号没有该字段时回落到 default。"""

    return (getattr(user, "tenant_id", None) or DEFAULT_TENANT).strip() or DEFAULT_TENANT


def is_admin(user: UserAccount) -> bool:
    return "ROLE_ADMIN" in (user.roles or [])


def tenant_scope(user: UserAccount, requested: str | None) -> str | None:
    """返回查询应使用的租户过滤值；None 表示不限租户（仅管理员显式请求）。"""

    own = user_tenant(user)
    candidate = (requested or "").strip()
    if not candidate or candidate == own:
        return own
    if not is_admin(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"无权访问租户 {candidate} 的数据")
    if candidate in ALL_TENANTS:
        return None
    return candidate


def incident_in_scope(db: Session, user: UserAccount, incident_id: int) -> Incident:
    """取本租户的事件；不存在或跨租户都按 404 处理。"""

    incident = db.get(Incident, incident_id)
    if incident is None or (incident.tenant_id or DEFAULT_TENANT).strip() != user_tenant(user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "事件不存在或无权访问")
    return incident