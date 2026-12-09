"""P0 蜂群内核领域模型（严格对齐 v1.1 第五/六节）。"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.errors import StateInvalidError


def db_now() -> datetime:
    """数据库写入使用 naive UTC；读出时统一按 UTC 解释。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class RunStatus(str, Enum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    PAUSED = "PAUSED"
    # Wave 2 / G04：写任务结果不可判定时进入补偿流程（补偿是独立审批，不是回滚）。
    COMPENSATING = "COMPENSATING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    KILLED = "KILLED"
    NEEDS_RECONCILIATION = "NEEDS_RECONCILIATION"


class SwarmTaskStatus(str, Enum):
    PENDING = "PENDING"
    READY = "READY"
    ASSIGNED = "ASSIGNED"
    RUNNING = "RUNNING"
    WAITING = "WAITING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    CANCELLED = "CANCELLED"
    NEEDS_RECONCILIATION = "NEEDS_RECONCILIATION"


class AgentStatus(str, Enum):
    SPAWNING = "SPAWNING"
    IDLE = "IDLE"
    BUSY = "BUSY"
    WAITING = "WAITING"
    DONE = "DONE"
    FAILED = "FAILED"
    KILLED = "KILLED"


class LeaseStatus(str, Enum):
    ACTIVE = "ACTIVE"
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"
    # Wave 1 / G03：Kill 时吊销在途租约，旧 fencing_token 立即失效。
    REVOKED = "REVOKED"


class MessageKind(str, Enum):
    ASSIGN = "ASSIGN"
    REPORT = "REPORT"
    CHALLENGE = "CHALLENGE"
    HANDOFF = "HANDOFF"
    QUERY = "QUERY"
    ANSWER = "ANSWER"
    ALERT = "ALERT"
    APPROVAL = "APPROVAL"


class EdgeType(str, Enum):
    COMMAND = "command"
    REPORT = "report"
    CHALLENGE = "challenge"
    HANDOFF = "handoff"
    PEER_QUERY = "peer_query"


class InterventionKind(str, Enum):
    PAUSE = "PAUSE"
    RESUME = "RESUME"
    KILL = "KILL"
    TAKEOVER = "TAKEOVER"
    APPROVE = "APPROVE"
    REJECT = "REJECT"


class ResidentHealth(str, Enum):
    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    UNKNOWN = "UNKNOWN"
    OFFLINE = "OFFLINE"


RUN_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.QUEUED: frozenset({RunStatus.RUNNING, RunStatus.KILLED}),
    RunStatus.RUNNING: frozenset(
        {
            RunStatus.WAITING_APPROVAL,
            RunStatus.PAUSED,
            RunStatus.COMPENSATING,
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.KILLED,
            RunStatus.NEEDS_RECONCILIATION,
        }
    ),
    RunStatus.WAITING_APPROVAL: frozenset(
        {RunStatus.RUNNING, RunStatus.COMPENSATING, RunStatus.FAILED, RunStatus.KILLED}
    ),
    RunStatus.COMPENSATING: frozenset(
        {
            RunStatus.WAITING_APPROVAL,
            RunStatus.RUNNING,
            RunStatus.FAILED,
            RunStatus.KILLED,
        }
    ),
    RunStatus.PAUSED: frozenset({RunStatus.RUNNING, RunStatus.KILLED}),
    RunStatus.SUCCEEDED: frozenset(),
    RunStatus.FAILED: frozenset(),
    RunStatus.KILLED: frozenset(),
    RunStatus.NEEDS_RECONCILIATION: frozenset(
        {RunStatus.RUNNING, RunStatus.COMPENSATING, RunStatus.SUCCEEDED, RunStatus.FAILED}
    ),
}

TASK_TRANSITIONS: dict[SwarmTaskStatus, frozenset[SwarmTaskStatus]] = {
    SwarmTaskStatus.PENDING: frozenset(
        {
            SwarmTaskStatus.READY,
            SwarmTaskStatus.SUCCEEDED,
            SwarmTaskStatus.BLOCKED,
            SwarmTaskStatus.CANCELLED,
        }
    ),
    SwarmTaskStatus.READY: frozenset(
        {
            SwarmTaskStatus.ASSIGNED,
            SwarmTaskStatus.SUCCEEDED,
            SwarmTaskStatus.BLOCKED,
            SwarmTaskStatus.CANCELLED,
        }
    ),
    SwarmTaskStatus.ASSIGNED: frozenset(
        {SwarmTaskStatus.RUNNING, SwarmTaskStatus.READY, SwarmTaskStatus.CANCELLED}
    ),
    SwarmTaskStatus.RUNNING: frozenset(
        {
            SwarmTaskStatus.SUCCEEDED,
            SwarmTaskStatus.FAILED,
            SwarmTaskStatus.WAITING,
            SwarmTaskStatus.NEEDS_RECONCILIATION,
            SwarmTaskStatus.CANCELLED,
        }
    ),
    SwarmTaskStatus.WAITING: frozenset(
        {
            SwarmTaskStatus.RUNNING,
            # Wave 1 / G03：Pause 后 WAITING 必须能回到 READY 重新排队，
            # 否则 resume 只能靠人工 override（且旧租约已释放）。
            SwarmTaskStatus.READY,
            SwarmTaskStatus.FAILED,
            SwarmTaskStatus.CANCELLED,
        }
    ),
    SwarmTaskStatus.FAILED: frozenset(
        {SwarmTaskStatus.READY, SwarmTaskStatus.CANCELLED}
    ),
    SwarmTaskStatus.BLOCKED: frozenset({SwarmTaskStatus.PENDING, SwarmTaskStatus.CANCELLED}),
    SwarmTaskStatus.NEEDS_RECONCILIATION: frozenset(
        {SwarmTaskStatus.SUCCEEDED, SwarmTaskStatus.FAILED, SwarmTaskStatus.CANCELLED}
    ),
    SwarmTaskStatus.SUCCEEDED: frozenset(),
    SwarmTaskStatus.CANCELLED: frozenset(),
}


# Wave 1 / G01：Run 收敛判定所用的任务状态分组。
TASK_ACTIVE_STATUSES: frozenset[SwarmTaskStatus] = frozenset(
    {
        SwarmTaskStatus.PENDING,
        SwarmTaskStatus.READY,
        SwarmTaskStatus.ASSIGNED,
        SwarmTaskStatus.RUNNING,
        SwarmTaskStatus.WAITING,
    }
)
TASK_TERMINAL_STATUSES: frozenset[SwarmTaskStatus] = frozenset(
    {
        SwarmTaskStatus.SUCCEEDED,
        SwarmTaskStatus.FAILED,
        SwarmTaskStatus.BLOCKED,
        SwarmTaskStatus.CANCELLED,
        SwarmTaskStatus.NEEDS_RECONCILIATION,
    }
)


def ensure_run_transition(current: RunStatus, target: RunStatus) -> None:
    if current == target:
        return
    if target not in RUN_TRANSITIONS.get(current, frozenset()):
        raise StateInvalidError(
            "非法蜂群 Run 状态转换",
            details={"from": current.value, "to": target.value},
        )


def ensure_task_transition(current: SwarmTaskStatus, target: SwarmTaskStatus) -> None:
    if current == target:
        return
    if target not in TASK_TRANSITIONS.get(current, frozenset()):
        raise StateInvalidError(
            "非法蜂群任务状态转换",
            details={"from": current.value, "to": target.value},
        )


class SwarmBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_agents: int = Field(default=8, ge=1, le=32)
    max_tokens: int = Field(default=200_000, ge=0)
    max_cost_usd: float | None = Field(default=None, ge=0)
    max_tool_calls: int = Field(default=100, ge=1, le=1_000)
    max_seconds: float = Field(default=900.0, gt=0, le=86_400)


class MissionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    trigger: dict[str, Any] = Field(default_factory=lambda: {"type": "manual"})
    scope: dict[str, Any] = Field(default_factory=dict)
    policy: dict[str, Any] = Field(default_factory=dict)

    @field_validator("policy")
    @classmethod
    def _reject_unknown_role(cls, value: dict[str, Any]) -> dict[str, Any]:
        roles = value.get("approval_roles")
        if roles is not None:
            if (
                not isinstance(roles, list)
                or not roles
                or any(str(role) != "Approver" for role in roles)
            ):
                raise ValueError("approval_roles 至少包含 Approver，禁止 DBA/Administrator")
        return value

    @field_validator("scope")
    @classmethod
    def _scope_domains(cls, value: dict[str, Any]) -> dict[str, Any]:
        domains = value.get("domains")
        if domains is not None and (
            not isinstance(domains, list)
            or any(not isinstance(item, str) for item in domains)
        ):
            raise ValueError("scope.domains 必须是字符串数组")
        return value


class MissionView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mission_id: str
    tenant_id: str
    name: str
    status: str
    trigger: dict[str, Any]
    scope: dict[str, Any]
    policy: dict[str, Any]
    created_by: str
    created_at: datetime
    updated_at: datetime


class MissionPatch(BaseModel):
    """G12：Mission 可编辑字段（name 不可改，避免与历史 Run 的审计标签漂移）。"""

    model_config = ConfigDict(extra="forbid")

    trigger: dict[str, Any] | None = None
    scope: dict[str, Any] | None = None
    policy: dict[str, Any] | None = None


class SwarmTaskSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_key: str = Field(min_length=1, max_length=64)
    role: str = Field(min_length=1, max_length=32)
    domain: str | None = Field(default=None, max_length=32)
    asset_id: str | None = Field(default=None, max_length=64)
    depends_on: list[str] = Field(default_factory=list)
    input: dict[str, Any] = Field(default_factory=dict)
    max_attempts: int = Field(default=3, ge=1, le=10)
    idempotency_key: str | None = Field(default=None, max_length=128)


class GraphSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    seq: int
    nodes: list[dict[str, Any]] = Field(default_factory=list)
    edges: list[dict[str, Any]] = Field(default_factory=list)
    tasks: list[dict[str, Any]] = Field(default_factory=list)
    generated_at: datetime


class AgentOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # WAITING：Pause 在途语义（G03）——任务可恢复，不得落成 FAILED/CANCELLED。
    status: Literal["SUCCEEDED", "FAILED", "WAITING", "NEEDS_RECONCILIATION"]
    summary: str = ""
    evidence_refs: list[str] = Field(default_factory=list)
    tokens_used: int = 0
    tool_calls_used: int = 0
    cost_used: float | None = None
    error_code: str | None = None
    error_message: str | None = None
    deferred_to_worker_runner: bool = False


class ResidentRoleStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role_id: str
    health_status: str
    last_patrol_at: datetime | None = None
    watched_assets: int = 0
    active_incidents: int = 0
    summary: dict[str, Any] = Field(default_factory=dict)


class OverrideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["FAILED", "CANCELLED", "NEEDS_RECONCILIATION", "READY"]
    summary: str = Field(min_length=1, max_length=2_000)
    evidence_refs: list[str] = Field(default_factory=list)
    reason: str = Field(min_length=1, max_length=512)


__all__ = [
    "AgentOutcome",
    "AgentStatus",
    "EdgeType",
    "GraphSnapshot",
    "InterventionKind",
    "LeaseStatus",
    "MessageKind",
    "MissionCreate",
    "MissionPatch",
    "MissionView",
    "OverrideRequest",
    "ResidentHealth",
    "ResidentRoleStatus",
    "RunStatus",
    "SwarmBudget",
    "SwarmTaskSpec",
    "SwarmTaskStatus",
    "TASK_ACTIVE_STATUSES",
    "TASK_TERMINAL_STATUSES",
    "TASK_TRANSITIONS",
    "RUN_TRANSITIONS",
    "db_now",
    "ensure_run_transition",
    "ensure_task_transition",
]
