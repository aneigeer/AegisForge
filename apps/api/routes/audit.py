"""审计 API（P0-13/P1）：按任务/审批/时间查询事件，并触发完整性校验。

- 两个端点都要求 `audit:read`；
- 完整性校验返回**同一结构**（`ok`/`checked`/`broken_at_seq`/`affected_range`/`reason`），
  绝不只返回"失败"两个字；
- 链的边界是 `task_id`；跨任务查询只能按时间排序，不是一条可校验的链。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from apps.api.deps import get_audit_service, get_control_client, get_principal
from core.audit.security import SecurityAuditService, SecurityEventType
from core.audit.service import AuditService
from core.config import Settings, get_settings
from core.security.authz import ensure_permission
from core.security.models import Principal
from core.security.roles import Permission

router = APIRouter(prefix="/v1/audit", tags=["audit"])


class IntegrityVerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=64)


@router.get("/events")
def list_audit_events(
    task_id: str | None = None,
    approval_id: str | None = None,
    event_type: list[str] | None = Query(default=None),
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    cursor: str | None = None,
    principal: Principal = Depends(get_principal),
    service: AuditService = Depends(get_audit_service),
) -> dict[str, Any]:
    ensure_permission(principal, Permission.AUDIT_READ)
    events, next_cursor = service.query(
        tenant_id=principal.tenant_id,
        task_id=task_id,
        approval_id=approval_id,
        event_types=event_type,
        since=since,
        until=until,
        limit=limit,
        cursor=cursor,
    )
    return {
        "items": [
            {
                "event_id": event.event_id,
                "task_id": event.task_id,
                "run_id": event.run_id,
                "tool_call_id": event.tool_call_id,
                "event_type": event.event_type,
                "payload": event.payload,
                "created_at": event.created_at.isoformat(),
                "seq": event.seq,
                "previous_event_hash": event.previous_event_hash,
                "event_hash": event.event_hash,
                "trace_id": event.trace_id,
            }
            for event in events
        ],
        "next_cursor": next_cursor,
        # 明确告知调用方：跨任务查询不是单链，不能链式校验。
        "chain_scope": "per-task" if task_id else "cross-task(by-created_at)",
    }


@router.post("/integrity/verify")
def verify_integrity(
    request: IntegrityVerifyRequest,
    principal: Principal = Depends(get_principal),
    service: AuditService = Depends(get_audit_service),
) -> dict[str, Any]:
    ensure_permission(principal, Permission.AUDIT_READ)
    result = service.verify(tenant_id=principal.tenant_id, task_id=request.task_id)
    payload = result.to_public_dict()
    payload["task_id"] = request.task_id
    return payload


@router.get("/security-events")
def list_security_events(
    event_type: str | None = None,
    before_seq: int | None = Query(default=None, ge=1),
    limit: int = Query(default=100, ge=1, le=500),
    principal: Principal = Depends(get_principal),
    control_client: Any = Depends(get_control_client),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """认证/账号/权限/配置/审计读取事件（全局单链，按 tenant 过滤）。

    默认不返回 `tenant_id IS NULL` 的全局事件（配置快照、未知用户登录失败），
    避免租户审计员看到其它租户的账号探测；全局事件由 DBA/离线导出查看。
    """
    ensure_permission(principal, Permission.AUDIT_READ)
    service = SecurityAuditService(
        control_client, fail_closed=bool(settings.security_audit_required)
    )
    items = service.list_events(
        tenant_id=principal.tenant_id,
        limit=limit,
        before_seq=before_seq,
        event_type=event_type,
    )
    # 读取审计本身也要留痕；写入失败不阻断本次读取（避免审计自锁）。
    SecurityAuditService(control_client, fail_closed=False).emit(
        SecurityEventType.AUDIT_QUERY,
        actor_user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        details={
            "scope": "security-events",
            "event_type": event_type,
            "before_seq": before_seq,
            "limit": limit,
            "returned": len(items),
        },
    )
    return {
        "items": items,
        "next_before_seq": items[0]["seq"] if items else None,
        "chain_scope": "global",
    }


@router.post("/security-events/integrity/verify")
def verify_security_event_chain(
    principal: Principal = Depends(get_principal),
    control_client: Any = Depends(get_control_client),
) -> dict[str, Any]:
    ensure_permission(principal, Permission.AUDIT_READ)
    service = SecurityAuditService(control_client, fail_closed=False)
    result = service.verify_chain()
    service.emit(
        SecurityEventType.AUDIT_QUERY,
        actor_user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        details={"scope": "security-events-integrity", "ok": result["ok"]},
    )
    return result


__all__ = ["router"]
