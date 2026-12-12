"""P0 蜂群控制面 API 与 SSE。"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from apps.api.deps import (
    get_approval_service,
    get_control_client,
    get_principal,
    get_task_service,
)
from core.audit.events import redact_payload
from core.security.authz import ensure_permission
from core.security.models import Principal
from core.security.roles import Permission
from core.swarm.models import (
    GraphSnapshot,
    MissionCreate,
    MissionPatch,
    MissionView,
    OverrideRequest,
    ResidentRoleStatus,
    db_now,
)
from core.swarm.change import SwarmChangeService
from core.swarm.orchestrator import SwarmOrchestrator
from core.swarm.scheduler import MetricsAggregator
from core.swarm.sla import SlaReporter
from core.config import Settings, get_settings
from core.tasks.service import TaskService
from core.swarm.projector import SwarmEventStore
from database.mysql.connection import MysqlClient

router = APIRouter(prefix="/v1/swarm", tags=["swarm"])

_SSE_BATCH_MS = 150
_SSE_HEARTBEAT_S = 15.0


class RunCreate(BaseModel):
    trigger_payload: dict[str, Any] | None = None
    auto_propose: bool = False


class ReasonRequest(BaseModel):
    reason: str = Field(default="manual", max_length=512)


class QuotaUpdate(BaseModel):
    max_concurrent_runs: int = Field(default=2, ge=1, le=100)
    max_agents_per_run: int = Field(default=8, ge=1, le=32)
    max_daily_tokens: int = Field(default=500_000, ge=0)
    max_daily_cost_usd: float | None = Field(default=None, ge=0)
    max_assets: int = Field(default=20, ge=1, le=500)
    max_sse_connections: int = Field(default=10, ge=1, le=200)


class ProposeRequest(BaseModel):
    tool_name: str = Field(min_length=1, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)
    operator_note: str | None = Field(default=None, max_length=2_000)
    ttl_s: float | None = Field(default=None, gt=0)
    environment_id: str | None = Field(default=None, max_length=64)


class CompensateRequest(BaseModel):
    before: str = Field(min_length=1, max_length=64)
    after: str = Field(min_length=1, max_length=64)


class DiagnosisProposeRequest(BaseModel):
    diagnosis: dict[str, Any] = Field(default_factory=dict)


def _orchestrator(client: MysqlClient) -> SwarmOrchestrator:
    return SwarmOrchestrator(client)


def _sse_connection_limit(client: MysqlClient, tenant_id: str) -> int:
    """从配额表读取租户 SSE 上限；缺记录时回落到默认 10（与建租户默认值一致）。"""
    rows = client.fetch_all(
        "SELECT max_sse_connections FROM dg_system.swarm_tenant_quotas "
        "WHERE tenant_id = %s",
        (tenant_id,),
    )
    if not rows:
        return 10
    try:
        return max(1, int(rows[0]["max_sse_connections"]))
    except (TypeError, ValueError):
        return 10


def _sse(event: str, data: dict[str, Any], *, seq: int | None = None) -> str:
    lines = []
    if seq is not None:
        lines.append(f"id: {seq}")
    lines.append(f"event: {event}")
    lines.append("data: " + json.dumps(redact_payload(data), ensure_ascii=False, default=str))
    return "\n".join(lines) + "\n\n"


@router.post("/missions", response_model=MissionView)
def create_mission(
    body: MissionCreate,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> MissionView:
    ensure_permission(principal, Permission.SWARM_ADMIN)
    return _orchestrator(client).create_mission(principal=principal, body=body)


@router.get("/missions", response_model=list[MissionView])
def list_missions(
    limit: int = Query(50, ge=1, le=100),
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> list[MissionView]:
    ensure_permission(principal, Permission.SWARM_READ)
    return _orchestrator(client).list_missions(tenant_id=principal.tenant_id, limit=limit)


@router.get("/missions/{mission_id}", response_model=MissionView)
def get_mission(
    mission_id: str,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> MissionView:
    ensure_permission(principal, Permission.SWARM_READ)
    return _orchestrator(client).get_mission(
        tenant_id=principal.tenant_id, mission_id=mission_id
    )


class MissionPatchBody(MissionPatch):
    """API 层直接复用领域模型（字段一致，避免两处漂移）。"""


@router.patch("/missions/{mission_id}", response_model=MissionView)
def patch_mission(
    mission_id: str,
    body: MissionPatchBody,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> MissionView:
    ensure_permission(principal, Permission.SWARM_ADMIN)
    return _orchestrator(client).update_mission(
        principal=principal,
        mission_id=mission_id,
        body=MissionPatch(
            trigger=body.trigger, scope=body.scope, policy=body.policy
        ),
    )

@router.post("/missions/{mission_id}/pause", response_model=MissionView)
def pause_mission(
    mission_id: str,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> MissionView:
    ensure_permission(principal, Permission.SWARM_ADMIN)
    return _orchestrator(client).set_mission_status(
        principal=principal, mission_id=mission_id, status="PAUSED"
    )


@router.post("/missions/{mission_id}/resume", response_model=MissionView)
def resume_mission(
    mission_id: str,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> MissionView:
    ensure_permission(principal, Permission.SWARM_ADMIN)
    return _orchestrator(client).set_mission_status(
        principal=principal, mission_id=mission_id, status="ACTIVE"
    )


@router.delete("/missions/{mission_id}", response_model=MissionView)
def archive_mission(
    mission_id: str,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> MissionView:
    ensure_permission(principal, Permission.SWARM_ADMIN)
    return _orchestrator(client).set_mission_status(
        principal=principal, mission_id=mission_id, status="ARCHIVED"
    )


@router.post("/missions/{mission_id}/run")
def start_run(
    mission_id: str,
    body: RunCreate | None = None,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
    tasks: TaskService = Depends(get_task_service),
    approvals=Depends(get_approval_service),
) -> dict[str, Any]:
    ensure_permission(principal, Permission.SWARM_RUN)
    run = _orchestrator(client).start_run(
        principal=principal,
        mission_id=mission_id,
        trigger_payload=(body.trigger_payload if body else None),
    )
    if body and body.auto_propose:
        fixer = client.fetch_all(
            "SELECT swarm_task_id FROM dg_system.swarm_tasks "
            "WHERE tenant_id = %s AND run_id = %s AND node_key = 'fixer:root'",
            (principal.tenant_id, run["run_id"]),
        )
        if fixer:
            SwarmChangeService(
                client=client,
                tasks=tasks,
                approvals=approvals,
                orchestrator=_orchestrator(client),
            ).auto_propose(
                principal=principal,
                swarm_task_id=str(fixer[0]["swarm_task_id"]),
            )
    return run


@router.get("/runs")
def list_runs(
    limit: int = Query(50, ge=1, le=100),
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> list[dict[str, Any]]:
    ensure_permission(principal, Permission.SWARM_READ)
    return _orchestrator(client).list_runs(tenant_id=principal.tenant_id, limit=limit)


@router.get("/runs/{run_id}")
def get_run(
    run_id: str,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> dict[str, Any]:
    ensure_permission(principal, Permission.SWARM_READ)
    return _orchestrator(client).get_run(tenant_id=principal.tenant_id, run_id=run_id)


@router.get("/runs/{run_id}/graph", response_model=GraphSnapshot)
def get_graph(
    run_id: str,
    seq: int | None = Query(None, ge=0),
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> GraphSnapshot:
    ensure_permission(principal, Permission.SWARM_READ)
    orch = _orchestrator(client)
    orch.get_run(tenant_id=principal.tenant_id, run_id=run_id)
    if seq is None:
        return orch.graph(tenant_id=principal.tenant_id, run_id=run_id)
    return orch.projector.snapshot_at(
        tenant_id=principal.tenant_id, run_id=run_id, seq=seq
    )


@router.get("/runs/{run_id}/stream")
async def stream_run(
    run_id: str,
    request: Request,
    since_seq: int | None = Query(None, ge=0),
    last_event_id: str | None = Header(None, alias="Last-Event-ID"),
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> StreamingResponse:
    ensure_permission(principal, Permission.SWARM_READ)
    orch = _orchestrator(client)
    orch.get_run(tenant_id=principal.tenant_id, run_id=run_id)
    cursor = since_seq
    if last_event_id is not None:
        try:
            cursor = int(last_event_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Last-Event-ID 非法")
    events = SwarmEventStore(client)
    snapshot = orch.graph(tenant_id=principal.tenant_id, run_id=run_id)
    last_seq = snapshot.seq
    start_cursor = last_seq if cursor is None else cursor
    if start_cursor < last_seq - 2_000:
        start_cursor = last_seq - 2_000
        resync = True
    else:
        resync = False

    tenant_key = principal.tenant_id
    # HB-04 / G20：上限来自配额表，不再写死 10；计数读改写全程加锁。
    limit = _sse_connection_limit(client, tenant_key)
    lock = getattr(request.app.state, "swarm_sse_lock", None)
    if lock is None:
        lock = threading.Lock()
        request.app.state.swarm_sse_lock = lock
    counts: dict[str, int] = getattr(request.app.state, "swarm_sse_counts", None)
    if counts is None:
        counts = {}
        request.app.state.swarm_sse_counts = counts
    with lock:
        if counts.get(tenant_key, 0) >= limit:
            raise HTTPException(status_code=429, detail="SSE 连接数超限")
        counts[tenant_key] = counts.get(tenant_key, 0) + 1

    async def generate():
        nonlocal start_cursor
        try:
            yield _sse(
                "run.snapshot",
                {
                    "run_id": run_id,
                    "graph": snapshot.model_dump(mode="json"),
                    "last_seq": last_seq,
                    "since_seq": start_cursor,
                },
            )
            if resync:
                yield _sse("resync.required", {"last_seq": last_seq})
            last_heartbeat = time.monotonic()
            while True:
                if await request.is_disconnected():
                    break
                rows = await asyncio.to_thread(
                    events.list_after,
                    tenant_id=principal.tenant_id,
                    run_id=run_id,
                    after_seq=start_cursor,
                    limit=200,
                )
                if rows:
                    # 150ms 合并窗口：同一批事件一次写出，降低高频状态事件的扇出。
                    await asyncio.sleep(_SSE_BATCH_MS / 1000)
                    for row in rows:
                        start_cursor = max(start_cursor, int(row["seq"]))
                        yield _sse(
                            str(row["type"]),
                            {
                                "run_id": run_id,
                                "seq": int(row["seq"]),
                                "payload": row.get("payload") or {},
                                "created_at": row.get("created_at"),
                            },
                            seq=int(row["seq"]),
                        )
                if time.monotonic() - last_heartbeat >= _SSE_HEARTBEAT_S:
                    last_heartbeat = time.monotonic()
                    yield _sse("heartbeat", {"server_time": time.time()})
                if not rows:
                    await asyncio.sleep(0.5)
        finally:
            with lock:
                counts[tenant_key] = max(0, counts.get(tenant_key, 1) - 1)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.post("/runs/{run_id}/pause")
def pause_run(
    run_id: str,
    body: ReasonRequest | None = None,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> dict[str, Any]:
    ensure_permission(principal, Permission.SWARM_CONTROL)
    return _orchestrator(client).pause(
        principal=principal, run_id=run_id, reason=(body.reason if body else "manual")
    )


@router.post("/runs/{run_id}/resume")
def resume_run(
    run_id: str,
    body: ReasonRequest | None = None,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> dict[str, Any]:
    ensure_permission(principal, Permission.SWARM_CONTROL)
    return _orchestrator(client).resume(
        principal=principal, run_id=run_id, reason=(body.reason if body else "manual")
    )


@router.post("/runs/{run_id}/kill")
def kill_run(
    run_id: str,
    body: ReasonRequest,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> dict[str, Any]:
    ensure_permission(principal, Permission.SWARM_CONTROL)
    return _orchestrator(client).kill(
        principal=principal, run_id=run_id, reason=body.reason
    )


@router.get("/runs/{run_id}/events")
def list_run_events(
    run_id: str,
    after_seq: int = Query(-1, ge=-1),
    limit: int = Query(200, ge=1, le=500),
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> list[dict[str, Any]]:
    ensure_permission(principal, Permission.SWARM_READ)
    _orchestrator(client).get_run(tenant_id=principal.tenant_id, run_id=run_id)
    rows = SwarmEventStore(client).list_after(
        tenant_id=principal.tenant_id,
        run_id=run_id,
        after_seq=after_seq,
        limit=limit,
    )
    return [
        {
            "seq": int(row["seq"]),
            "type": row["type"],
            "payload": row.get("payload") or {},
            "created_at": row.get("created_at"),
            "actor_agent_id": row.get("actor_agent_id"),
        }
        for row in rows
    ]


@router.get("/metrics")
def swarm_metrics(
    days: int = Query(7, ge=1, le=90),
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> dict[str, Any]:
    ensure_permission(principal, Permission.SWARM_READ)
    rows = MetricsAggregator(client).recent(tenant_id=principal.tenant_id, days=days)
    return {"tenant_id": principal.tenant_id, "days": days, "items": rows}


@router.get("/quotas")
def get_quota(
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> dict[str, Any]:
    ensure_permission(principal, Permission.SWARM_READ)
    rows = client.fetch_all(
        "SELECT tenant_id, tier, max_concurrent_runs, max_agents_per_run, "
        "max_daily_tokens, max_daily_cost_usd, max_assets, max_sse_connections, "
        "retention_days, updated_at FROM dg_system.swarm_tenant_quotas "
        "WHERE tenant_id = %s",
        (principal.tenant_id,),
    )
    if not rows:
        return {
            "tenant_id": principal.tenant_id,
            "tier": "Assist",
            "max_concurrent_runs": 2,
            "max_agents_per_run": 8,
            "max_daily_tokens": 500_000,
            "max_daily_cost_usd": None,
            "max_assets": 20,
            "max_sse_connections": 10,
            "retention_days": 30,
        }
    return dict(rows[0])


@router.put("/quotas")
def update_quota(
    body: QuotaUpdate,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> dict[str, Any]:
    ensure_permission(principal, Permission.SWARM_ADMIN)
    from core.swarm.models import db_now

    now = db_now()
    client.execute(
        "INSERT INTO dg_system.swarm_tenant_quotas "
        "(tenant_id, tier, max_concurrent_runs, max_agents_per_run, max_daily_tokens, "
        "max_daily_cost_usd, max_assets, max_sse_connections, retention_days, updated_at) "
        "VALUES (%s,'Assist',%s,%s,%s,%s,%s,%s,30,%s) "
        "ON DUPLICATE KEY UPDATE max_concurrent_runs=VALUES(max_concurrent_runs), "
        "max_agents_per_run=VALUES(max_agents_per_run), max_daily_tokens=VALUES(max_daily_tokens), "
        "max_daily_cost_usd=VALUES(max_daily_cost_usd), max_assets=VALUES(max_assets), "
        "max_sse_connections=VALUES(max_sse_connections), updated_at=VALUES(updated_at)",
        (
            principal.tenant_id,
            body.max_concurrent_runs,
            body.max_agents_per_run,
            body.max_daily_tokens,
            body.max_daily_cost_usd,
            body.max_assets,
            body.max_sse_connections,
            now,
        ),
    )
    return get_quota(principal=principal, client=client)


@router.get("/reports/monthly")
def monthly_report(
    month: str | None = None,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Wave 4：SLA 月报（成功率/MTTR/Token/成本，缺失即 None，不估算）。"""
    ensure_permission(principal, Permission.SWARM_READ)
    selected = month or db_now().strftime("%Y-%m")
    reporter = SlaReporter(client, target=settings.swarm_sla_target)
    return reporter.monthly(tenant_id=principal.tenant_id, month=selected)


@router.get("/billing")
def billing_summary(
    days: int = 30,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> dict[str, Any]:
    """Wave 4：用量与成本汇总（成本仅在单价已配置的 Run 上求和）。"""
    ensure_permission(principal, Permission.SWARM_READ)
    reporter = SlaReporter(client)
    return reporter.billing(tenant_id=principal.tenant_id, days=days)


@router.get("/reports/daily")
def daily_report(
    day: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> dict[str, Any]:
    ensure_permission(principal, Permission.SWARM_READ)
    # HB-04：日报按 UTC 自然日统计（数据库写入均为 naive UTC），
    # 用本地 date.today() 会在跨零点时错位一天。
    day_value = day or db_now().date().isoformat()
    metrics = MetricsAggregator(client).recent(tenant_id=principal.tenant_id, days=7)
    selected = [item for item in metrics if str(item.get("day")) == day_value]
    runs = client.fetch_all(
        "SELECT run_id, status, trigger_type, started_at, ended_at, cost_used, cost_available "
        "FROM dg_system.swarm_runs WHERE tenant_id = %s "
        "AND DATE(started_at) = %s ORDER BY started_at DESC LIMIT 100",
        (principal.tenant_id, day_value),
    )
    return {
        "tenant_id": principal.tenant_id,
        "day": day_value,
        "metrics": selected,
        "runs": [dict(row) for row in runs],
        "generated_at": db_now().date().isoformat(),
    }


@router.get("/reports/daily.csv")
def daily_report_csv(
    day: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> Response:
    ensure_permission(principal, Permission.SWARM_READ)
    report = daily_report(day=day, principal=principal, client=client)
    lines = [
        "run_id,status,trigger_type,started_at,ended_at,cost_used,cost_available"
    ]
    for row in report["runs"]:
        values = [
            row.get("run_id"),
            row.get("status"),
            row.get("trigger_type"),
            row.get("started_at"),
            row.get("ended_at"),
            row.get("cost_used"),
            row.get("cost_available"),
        ]
        lines.append(",".join("" if value is None else str(value) for value in values))
    filename = f"swarm-daily-{report['day']}.csv"
    return Response(
        content="\n".join(lines) + "\n",
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/resident", response_model=list[ResidentRoleStatus])
def resident(
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> list[ResidentRoleStatus]:
    ensure_permission(principal, Permission.SWARM_READ)
    return _orchestrator(client).projector.resident_status(tenant_id=principal.tenant_id)


@router.post("/tasks/{swarm_task_id}/propose")
def propose_change(
    swarm_task_id: str,
    body: ProposeRequest,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
    tasks: TaskService = Depends(get_task_service),
    approvals=Depends(get_approval_service),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    ensure_permission(principal, Permission.SWARM_CONTROL)
    service = SwarmChangeService(
        client=client,
        tasks=tasks,
        approvals=approvals,
        orchestrator=_orchestrator(client),
        auto_approve_enabled=settings.swarm_auto_approve_enabled,
    )
    return service.propose(
        principal=principal,
        swarm_task_id=swarm_task_id,
        tool_name=body.tool_name,
        params=body.params,
        operator_note=body.operator_note,
        ttl_s=body.ttl_s,
        environment_id=body.environment_id,
    )


@router.post("/runs/{run_id}/diagnosis-propose", include_in_schema=False)
def trigger_diagnosis_proposal(
    run_id: str,
    body: DiagnosisProposeRequest,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
    tasks: TaskService = Depends(get_task_service),
    approvals=Depends(get_approval_service),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """G14：按 Mission 策略将诊断结论转为待审批提案（默认不动作，绝不自动批准）。"""
    ensure_permission(principal, Permission.SWARM_CONTROL)
    orchestrator = _orchestrator(client)
    orchestrator.get_run(tenant_id=principal.tenant_id, run_id=run_id)
    service = SwarmChangeService(
        client=client,
        tasks=tasks,
        approvals=approvals,
        orchestrator=orchestrator,
        auto_approve_enabled=settings.swarm_auto_approve_enabled,
    )
    result = service.trigger_from_diagnosis(
        principal=principal,
        run_id=run_id,
        diagnosis=body.diagnosis,
    )
    if result is None:
        return {"triggered": False, "run_id": run_id, "status": "NO_ACTION"}
    return result


@router.post("/tasks/{swarm_task_id}/compensate")
def request_compensation(
    swarm_task_id: str,
    body: CompensateRequest,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
    tasks: TaskService = Depends(get_task_service),
    approvals=Depends(get_approval_service),
) -> dict[str, Any]:
    """G04：为已确认失败的写动作发起独立补偿审批（新 approval_id，不自动回滚）。"""
    ensure_permission(principal, Permission.SWARM_CONTROL)
    service = SwarmChangeService(
        client=client,
        tasks=tasks,
        approvals=approvals,
        orchestrator=_orchestrator(client),
    )
    return service.request_compensation(
        principal=principal,
        swarm_task_id=swarm_task_id,
        before=body.before,
        after=body.after,
    )


@router.post("/tasks/{swarm_task_id}/override")
def override_task(
    swarm_task_id: str,
    body: OverrideRequest,
    principal: Principal = Depends(get_principal),
    client: MysqlClient = Depends(get_control_client),
) -> dict[str, Any]:
    ensure_permission(principal, Permission.SWARM_CONTROL)
    rows = client.fetch_all(
        "SELECT run_id FROM dg_system.swarm_tasks WHERE tenant_id = %s AND swarm_task_id = %s",
        (principal.tenant_id, swarm_task_id),
    )
    if not rows:
        from core.errors import TaskNotFoundError

        raise TaskNotFoundError(
            "蜂群任务不存在", details={"task_id": swarm_task_id, "entity": "swarm_task"}
        )
    run_id = str(rows[0]["run_id"])
    return _orchestrator(client).override_task(
        principal=principal, run_id=run_id, task_id=swarm_task_id, body=body
    )


__all__ = ["router"]
