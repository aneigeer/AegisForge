"""P0 蜂群确定性 DAG 编排器。"""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from typing import Any, Iterable

from core.errors import (
    ForbiddenError,
    RequestInvalidError,
    StateConflictError,
    TaskNotFoundError,
)
from core.security.authz import ensure_permission
from core.security.models import Principal
from core.security.roles import Permission, Role
from core.swarm.bus import MessageBus
from core.swarm.lease import LeaseManager, SchedulerLease
from core.swarm.models import (
    GraphSnapshot,
    MissionCreate,
    MissionPatch,
    MissionView,
    OverrideRequest,
    RunStatus,
    SwarmBudget,
    SwarmTaskSpec,
    SwarmTaskStatus,
    db_now,
    ensure_run_transition,
    ensure_task_transition,
)
from core.swarm.projector import SwarmEventStore, SwarmProjector
from core.swarm.registry import AgentRegistry
from core.tasks.models import new_id
from database.mysql.connection import MysqlClient

_MISSIONS = "dg_system.swarm_missions"
_RUNS = "dg_system.swarm_runs"
_TASKS = "dg_system.swarm_tasks"
_AGENTS = "dg_system.swarm_agents"
_EDGES = "dg_system.swarm_edges"
_INTERV = "dg_system.swarm_interventions"
_QUOTAS = "dg_system.swarm_tenant_quotas"
_RESIDENT = "dg_system.swarm_resident_status"

_DEFAULT_QUOTA_RUNS = 2

# Wave 1 / G22：内部调度器 Principal 的唯一标识。该 user_id 只能由
# `MissionScheduler.tick()` 以 `system_scheduler=True` 显式传入，外部 API 永不构造。
SYSTEM_SCHEDULER_USER_ID = "system:scheduler"
# Wave 2 / G13：哨兵同样是内部系统主体，走同一条 `system_scheduler` 受控通道。
SYSTEM_SENTINEL_USER_ID = "system:sentinel"
SYSTEM_PRINCIPALS: frozenset[str] = frozenset(
    {SYSTEM_SCHEDULER_USER_ID, SYSTEM_SENTINEL_USER_ID}
)

# Wave 1 / G01：Run 收敛判定的任务状态分组。
_TASK_ACTIVE = ("PENDING", "READY", "ASSIGNED", "RUNNING", "WAITING")
_TASK_TERMINAL = ("SUCCEEDED", "FAILED", "BLOCKED", "CANCELLED", "NEEDS_RECONCILIATION")


def budget_violation(
    budget: SwarmBudget,
    *,
    agents_spawned: int,
    tokens_used: int,
    tool_calls_used: int,
    cost_used: float | None,
    cost_available: bool,
    elapsed_s: float,
) -> dict[str, Any] | None:
    """Wave 1 / G02：预算硬门禁的纯判定（不访问数据库，便于单测）。

    返回 `{"dimension", "limit", "observed"}`；未越限返回 `None`。
    严格遵守 INV-06：`max_cost_usd` 仅在 `cost_available` 为真时才参与判定，
    未配置单价（成本未知）时绝不估算、也不能被"未知"误判为超限。
    """
    if agents_spawned >= int(budget.max_agents):
        return {
            "dimension": "max_agents",
            "limit": int(budget.max_agents),
            "observed": int(agents_spawned),
        }
    if int(budget.max_seconds) > 0 and elapsed_s >= float(budget.max_seconds):
        return {
            "dimension": "max_seconds",
            "limit": float(budget.max_seconds),
            "observed": round(float(elapsed_s), 3),
        }
    if int(budget.max_tokens) > 0 and tokens_used >= int(budget.max_tokens):
        return {
            "dimension": "max_tokens",
            "limit": int(budget.max_tokens),
            "observed": int(tokens_used),
        }
    if int(budget.max_tool_calls) > 0 and tool_calls_used >= int(budget.max_tool_calls):
        return {
            "dimension": "max_tool_calls",
            "limit": int(budget.max_tool_calls),
            "observed": int(tool_calls_used),
        }
    if (
        budget.max_cost_usd is not None
        and cost_available
        and cost_used is not None
        and float(cost_used) >= float(budget.max_cost_usd)
    ):
        return {
            "dimension": "max_cost_usd",
            "limit": float(budget.max_cost_usd),
            "observed": float(cost_used),
        }
    return None


#: Wave 2 / G04：可重试的**瞬态**错误码。不在集合内一律视为不可重试（fail closed）。
RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "MODEL_TIMEOUT",
        "MODEL_UNAVAILABLE",
        "MODEL_CALL_FAILED",
        "DB_UNAVAILABLE",
        "DB_TIMEOUT",
        "SWARM_RUNTIME_ERROR",
        "WORKER_DISPATCH_TIMEOUT",
        # Wave 2 / G05：CRITIC 驳回属于"可自愈重做"（<=3 轮），交给退避重试；
        # 超过上限时处理器会先升级人工再返回不可重试状态。
        "SWARM_CRITIC_REJECTED",
    }
)
#: 写操作（FIXER）严禁自动重试：结果可能已落库，重试等于二次写。
NON_RETRYABLE_ROLES: frozenset[str] = frozenset({"FIXER"})
#: 写任务"结果不可判定"的终态映射（不得自动重试，交 Reconciler/补偿流程）。
UNKNOWN_OUTCOME_CODES: frozenset[str] = frozenset({"UNKNOWN_OUTCOME", "SWARM_WRITE_UNKNOWN"})


def retry_decision(
    *, role: str, attempt: int, max_attempts: int, error_code: str | None
) -> tuple[bool, int]:
    """G04 纯判定：返回 `(是否重试, 退避秒数)`。

    退避为 `min(5 * 2^(attempt-1), 300)`，attempt 从 1 起算。
    """
    if str(role) in NON_RETRYABLE_ROLES:
        return False, 0
    if str(error_code or "") not in RETRYABLE_ERROR_CODES:
        return False, 0
    current = max(1, int(attempt))
    if current >= int(max_attempts):
        return False, 0
    return True, min(5 * (2 ** (current - 1)), 300)


def convergence_decision(statuses: Iterable[str]) -> str | None:
    """Wave 1 / G01：根据全部任务状态决定 Run 是否收敛。

    - 仍有活跃任务 → `None`（不收敛）；
    - 存在 NEEDS_RECONCILIATION（且无活跃任务）→ `NEEDS_RECONCILIATION`；
    - 存在 FAILED / BLOCKED / CANCELLED → `FAILED`；
    - 全部 SUCCEEDED → `SUCCEEDED`。
    """
    values = [str(item) for item in statuses]
    if not values:
        return None
    if any(status in _TASK_ACTIVE for status in values):
        return None
    if any(status == "NEEDS_RECONCILIATION" for status in values):
        return "NEEDS_RECONCILIATION"
    if any(status in ("FAILED", "BLOCKED", "CANCELLED") for status in values):
        return "FAILED"
    if all(status == "SUCCEEDED" for status in values):
        return "SUCCEEDED"
    # 出现未知状态时 fail closed：不擅自判成功。
    return "FAILED"



def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _event_payload(value: Any) -> Any:
    """把 payload 规约成事件哈希链能接受的形状。

    `canonical_digest` **拒绝浮点数**（要求十进制字符串或整数，避免二进制浮点误差
    破坏可复算性），而预算/指标里天然有 `duration_s`、`cost_used` 这类浮点。
    这里只影响**事件副本**，写库的 `metrics_json` 仍保留数值。
    """
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float):
        return f"{value:.6f}".rstrip("0").rstrip(".")
    if isinstance(value, dict):
        return {str(key): _event_payload(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_event_payload(item) for item in value]
    return value


def _loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


class SwarmDAG:
    """只做纯逻辑校验/就绪计算，不访问数据库。"""

    def __init__(self, specs: Iterable[SwarmTaskSpec]) -> None:
        # 先物化一次：specs 可能是生成器/一次性迭代器，重复遍历会把第二次读成空序列，
        # 从而把正常 DAG 误判为重复 node_key。
        items = list(specs)
        self._specs = {spec.node_key: spec for spec in items}
        if len(self._specs) != len(items):
            raise RequestInvalidError(
                "蜂群 DAG 存在重复 node_key",
                details={"reason": "SWARM_DAG_DUPLICATE_NODE"},
            )
        self.validate()

    @property
    def specs(self) -> list[SwarmTaskSpec]:
        return list(self._specs.values())

    def validate(self) -> None:
        for spec in self._specs.values():
            for dependency in spec.depends_on:
                if dependency not in self._specs:
                    raise RequestInvalidError(
                        "蜂群 DAG 依赖不存在",
                        details={
                            "node_key": spec.node_key,
                            "dependency": dependency,
                            "reason": "SWARM_DAG_MISSING_DEPENDENCY",
                        },
                    )
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(node: str) -> None:
            if node in visiting:
                raise RequestInvalidError(
                    "蜂群 DAG 存在环",
                    details={"node_key": node, "reason": "SWARM_DAG_CYCLE"},
                )
            if node in visited:
                return
            visiting.add(node)
            for dependency in self._specs[node].depends_on:
                visit(dependency)
            visiting.remove(node)
            visited.add(node)

        for node in self._specs:
            visit(node)

    def ready(self, completed: set[str]) -> list[SwarmTaskSpec]:
        return [
            spec
            for spec in self._specs.values()
            if spec.node_key not in completed
            and all(dependency in completed for dependency in spec.depends_on)
        ]


class SwarmOrchestrator:
    """确定性计划 + 并行 spawn；不调用模型、不执行工具。"""

    def __init__(
        self,
        client: MysqlClient,
        *,
        registry: AgentRegistry | None = None,
        events: SwarmEventStore | None = None,
        projector: SwarmProjector | None = None,
        leases: LeaseManager | None = None,
        bus: MessageBus | None = None,
        scheduler: SchedulerLease | None = None,
    ) -> None:
        self._client = client
        self.registry = registry or AgentRegistry()
        self.events = events or SwarmEventStore(client)
        self.projector = projector or SwarmProjector(client)
        self.leases = leases or LeaseManager(client, events=self.events)
        self.bus = bus or MessageBus(client)
        self.scheduler = scheduler or SchedulerLease(client)

    # ---- mission ------------------------------------------------------
    def create_mission(
        self, *, principal: Principal, body: MissionCreate
    ) -> MissionView:
        now = db_now()
        mission_id = new_id("swm")
        policy = dict(body.policy or {})
        policy.setdefault("autonomy_level", "L2")
        policy.setdefault("approval_roles", ["Approver"])
        if "DBA" in policy.get("approval_roles", []):
            raise RequestInvalidError("禁止 DBA 角色", details={"reason": "DBA_FORBIDDEN"})
        budget = SwarmBudget.model_validate(policy.get("budget") or {})
        policy["budget"] = budget.model_dump(mode="json")
        trigger_type = str((body.trigger or {}).get("type") or "manual")
        next_run_at = None
        if trigger_type == "cron":
            try:
                interval = int((body.trigger or {}).get("interval_s") or 300)
            except (TypeError, ValueError):
                interval = 300
            next_run_at = now + timedelta(seconds=max(60, min(interval, 86_400)))
        self._client.execute(
            f"INSERT INTO {_MISSIONS} "
            "(mission_id, tenant_id, name, trigger_json, scope_json, policy_json, "
            "status, last_run_at, next_run_at, created_by, created_at, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,'ACTIVE',NULL,%s,%s,%s,%s)",
            (
                mission_id,
                principal.tenant_id,
                body.name,
                _json(body.trigger),
                _json(body.scope),
                _json(policy),
                next_run_at,
                principal.user_id,
                now,
                now,
            ),
        )
        self._ensure_quota(principal.tenant_id)
        # G20：绑定资产总数不得超过租户配额（否则资产范围可以无限扩张）。
        quota = self._quota(principal.tenant_id)
        assets = list((body.scope or {}).get("assets") or [])
        max_assets = int(quota.get("max_assets") or 0)
        if max_assets > 0 and len(assets) > max_assets:
            from core.errors import QuotaExceededError

            raise QuotaExceededError(
                "绑定资产数超过租户配额",
                details={
                    "reason": "SWARM_ASSET_QUOTA_EXCEEDED",
                    "tenant_id": principal.tenant_id,
                    "max_assets": max_assets,
                    "requested": len(assets),
                },
            )
        self.projector.seed_resident(tenant_id=principal.tenant_id)
        return self._mission_view(principal.tenant_id, mission_id)

    def _ensure_quota(self, tenant_id: str) -> None:
        now = db_now()
        self._client.execute(
            f"INSERT IGNORE INTO {_QUOTAS} "
            "(tenant_id, tier, max_concurrent_runs, max_agents_per_run, "
            "max_daily_tokens, max_daily_cost_usd, max_assets, max_sse_connections, "
            "retention_days, updated_at) "
            "VALUES (%s,'Assist',%s,8,500000,NULL,20,10,30,%s)",
            (tenant_id, _DEFAULT_QUOTA_RUNS, now),
        )

    def _quota(self, tenant_id: str) -> dict[str, Any]:
        rows = self._client.fetch_all(
            f"SELECT max_concurrent_runs, max_agents_per_run, max_sse_connections, "
            f"max_daily_tokens, max_daily_cost_usd, max_assets "
            f"FROM {_QUOTAS} WHERE tenant_id = %s",
            (tenant_id,),
        )
        return (
            dict(rows[0])
            if rows
            else {
                "max_concurrent_runs": _DEFAULT_QUOTA_RUNS,
                "max_agents_per_run": 8,
                "max_sse_connections": 10,
                "max_daily_tokens": 500_000,
                "max_daily_cost_usd": None,
                "max_assets": 20,
            }
        )

    def _mission_from_row(self, row: dict[str, Any]) -> MissionView:
        return MissionView(
            mission_id=str(row["mission_id"]),
            tenant_id=str(row["tenant_id"]),
            name=str(row["name"]),
            status=str(row["status"]),
            trigger=_loads(row.get("trigger_json"), {}),
            scope=_loads(row.get("scope_json"), {}),
            policy=_loads(row.get("policy_json"), {}),
            created_by=str(row["created_by"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _mission_view(self, tenant_id: str, mission_id: str) -> MissionView:
        rows = self._client.fetch_all(
            f"SELECT mission_id, tenant_id, name, status, trigger_json, scope_json, "
            f"policy_json, created_by, created_at, updated_at FROM {_MISSIONS} "
            "WHERE tenant_id = %s AND mission_id = %s",
            (tenant_id, mission_id),
        )
        if not rows:
            raise TaskNotFoundError(
                "蜂群 Mission 不存在",
                details={"mission_id": mission_id, "entity": "swarm_mission"},
            )
        return self._mission_from_row(dict(rows[0]))

    def list_missions(self, *, tenant_id: str, limit: int = 50) -> list[MissionView]:
        # 单条 SELECT 直接取回全部字段，消除原先 1+N 的逐条 _mission_view 查询。
        safe_limit = max(1, min(limit, 100))
        rows = self._client.fetch_all(
            f"SELECT mission_id, tenant_id, name, status, trigger_json, scope_json, "
            f"policy_json, created_by, created_at, updated_at FROM {_MISSIONS} "
            "WHERE tenant_id = %s ORDER BY updated_at DESC LIMIT %s",
            (tenant_id, safe_limit),
            max_rows=safe_limit,
        )
        return [self._mission_from_row(dict(row)) for row in rows]

    def get_mission(self, *, tenant_id: str, mission_id: str) -> MissionView:
        return self._mission_view(tenant_id, mission_id)

    def update_mission(
        self, *, principal: Principal, mission_id: str, body: MissionPatch
    ) -> MissionView:
        """G12：编辑触发周期/资产范围/策略；重算 next_run_at，历史 Run 不受影响。"""
        mission = self._mission_view(principal.tenant_id, mission_id)
        merged_trigger = dict(mission.trigger)
        if body.trigger is not None:
            merged_trigger = dict(body.trigger)
        merged_scope = dict(mission.scope)
        if body.scope is not None:
            merged_scope = dict(body.scope)
        merged_policy = dict(mission.policy)
        if body.policy is not None:
            merged_policy = dict(body.policy)
        # 复用 MissionCreate 的校验（审批角色/资产域类型/budget 结构）
        validated = MissionCreate(
            name=mission.name,
            trigger=merged_trigger,
            scope=merged_scope,
            policy=merged_policy,
        )
        policy = dict(validated.policy or {})
        policy.setdefault("autonomy_level", "L2")
        policy.setdefault("approval_roles", ["Approver"])
        budget = SwarmBudget.model_validate(policy.get("budget") or {})
        policy["budget"] = budget.model_dump(mode="json")
        quota = self._quota(principal.tenant_id)
        max_assets = int(quota.get("max_assets") or 0)
        assets = list(validated.scope.get("assets") or [])
        if max_assets > 0 and len(assets) > max_assets:
            from core.errors import QuotaExceededError

            raise QuotaExceededError(
                "绑定资产数超过租户配额",
                details={
                    "reason": "SWARM_ASSET_QUOTA_EXCEEDED",
                    "tenant_id": principal.tenant_id,
                    "max_assets": max_assets,
                    "requested": len(assets),
                },
            )
        next_run_at = None
        if str(validated.trigger.get("type") or "manual") == "cron":
            try:
                interval = int(validated.trigger.get("interval_s") or 300)
            except (TypeError, ValueError):
                interval = 300
            next_run_at = db_now() + timedelta(
                seconds=max(60, min(interval, 86_400))
            )
        now = db_now()
        self._client.execute(
            f"UPDATE {_MISSIONS} SET trigger_json = %s, scope_json = %s, "
            "policy_json = %s, next_run_at = %s, updated_at = %s "
            "WHERE tenant_id = %s AND mission_id = %s",
            (
                _json(validated.trigger),
                _json(validated.scope),
                _json(policy),
                next_run_at,
                now,
                principal.tenant_id,
                mission_id,
            ),
        )
        return self._mission_view(principal.tenant_id, mission_id)

    def set_mission_status(
        self, *, principal: Principal, mission_id: str, status: str
    ) -> MissionView:
        """G12：暂停/恢复/归档。归档只改状态，不物理删除（保留历史 Run 关联）。"""
        target = str(status).upper()
        if target not in ("ACTIVE", "PAUSED", "ARCHIVED"):
            raise RequestInvalidError(
                "不支持的 Mission 状态",
                details={"status": target, "reason": "SWARM_MISSION_STATUS_INVALID"},
            )
        mission = self._mission_view(principal.tenant_id, mission_id)
        now = db_now()
        next_run_at = None
        if target == "ACTIVE":
            trigger = mission.trigger or {}
            if str(trigger.get("type") or "manual") == "cron":
                try:
                    interval = int(trigger.get("interval_s") or 300)
                except (TypeError, ValueError):
                    interval = 300
                next_run_at = now + timedelta(
                    seconds=max(60, min(interval, 86_400))
                )
        self._client.execute(
            f"UPDATE {_MISSIONS} SET status = %s, next_run_at = %s, updated_at = %s "
            "WHERE tenant_id = %s AND mission_id = %s",
            (target, next_run_at, now, principal.tenant_id, mission_id),
        )
        return self._mission_view(principal.tenant_id, mission_id)

    # ---- run ----------------------------------------------------------
    def _authorize_start_run(
        self, principal: Principal, *, system_scheduler: bool
    ) -> None:
        """Wave 1 / G22：区分内部调度路径与外部 API 路径的权限校验。

        - `system_scheduler=True` 只允许 `MissionScheduler` 构造的
          `system:scheduler` + ServiceWorker Principal 使用；
        - 外部路径（含 HTTP 路由）必须持有 `swarm:run`，且**禁止**冒用系统 Principal，
          因此不存在"前端伪造 user_id 触发系统 Run"的提权面。
        """
        if system_scheduler:
            if principal.user_id not in SYSTEM_PRINCIPALS or not principal.has_role(
                Role.SERVICE_WORKER
            ):
                raise ForbiddenError(
                    "仅内部调度器可使用系统 Principal 触发 Run",
                    details={
                        "user_id": principal.user_id,
                        "reason": "SWARM_SYSTEM_PRINCIPAL_REQUIRED",
                    },
                )
            return
        if principal.user_id in SYSTEM_PRINCIPALS:
            raise ForbiddenError(
                "系统调度 Principal 禁止从外部路径触发 Run",
                details={"reason": "SWARM_SYSTEM_PRINCIPAL_EXTERNAL_FORBIDDEN"},
            )
        ensure_permission(principal, Permission.SWARM_RUN)

    def start_run(
        self,
        *,
        principal: Principal,
        mission_id: str,
        trigger_payload: dict[str, Any] | None = None,
        system_scheduler: bool = False,
        dedup_key: str | None = None,
        trigger_type: str | None = None,
    ) -> dict[str, Any]:
        self._authorize_start_run(principal, system_scheduler=system_scheduler)
        mission = self._mission_view(principal.tenant_id, mission_id)
        quota = self._quota(principal.tenant_id)
        active = self._client.fetch_all(
            f"SELECT COUNT(*) AS n FROM {_RUNS} WHERE tenant_id = %s "
            "AND status IN ('QUEUED','RUNNING','WAITING_APPROVAL','PAUSED')",
            (principal.tenant_id,),
        )
        if int(active[0]["n"]) >= int(quota["max_concurrent_runs"]):
            raise StateConflictError(
                "租户并发 Run 已达配额",
                details={
                    "tenant_id": principal.tenant_id,
                    "max_concurrent_runs": int(quota["max_concurrent_runs"]),
                    "reason": "SWARM_TENANT_QUOTA_EXCEEDED",
                },
            )
        now = db_now()
        run_id = new_id("swr")
        trigger = _loads(mission.trigger, {})
        trigger_kind = str(trigger_type or trigger.get("type") or "manual")
        budget = SwarmBudget.model_validate((mission.policy or {}).get("budget") or {})
        self._client.execute(
            f"INSERT INTO {_RUNS} "
            "(run_id, mission_id, tenant_id, correlation_id, dedup_key, trigger_type, "
            "trigger_payload, status, state_version, kill_requested, budget_json, "
            "started_at) VALUES (%s,%s,%s,%s,%s,%s,%s,'QUEUED',1,0,%s,%s)",
            (
                run_id,
                mission_id,
                principal.tenant_id,
                new_id("corr"),
                (dedup_key or None),
                trigger_kind,
                _json(trigger_payload or {}),
                _json(budget.model_dump(mode="json")),
                now,
            ),
        )
        specs = self._build_dag(run_id, mission, trigger_kind, trigger_payload)
        dag = SwarmDAG(specs)
        # 单条多行 INSERT 落全部 DAG 节点，避免逐节点一次数据库往返。
        self._insert_tasks_batch(principal.tenant_id, run_id, dag.specs)
        self._set_run_status(principal.tenant_id, run_id, RunStatus.RUNNING)
        self.events.append(
            tenant_id=principal.tenant_id,
            run_id=run_id,
            type="run.started",
            payload={
                "mission_id": mission_id,
                "trigger_type": trigger_kind,
                "dedup_key": dedup_key,
            },
        )
        # P0 根节点直接视为已完成，解锁专家分支；不产生额外 Agent。
        self._update_task_status(
            principal.tenant_id, run_id, "control:orchestrator:root", "SUCCEEDED"
        )
        self._unlock_ready(principal.tenant_id, run_id)
        return self.get_run(tenant_id=principal.tenant_id, run_id=run_id)

    def _build_dag(
        self,
        run_id: str,
        mission: MissionView,
        trigger_type: str = "manual",
        trigger_payload: dict[str, Any] | None = None,
    ) -> list[SwarmTaskSpec]:
        scope = mission.scope or {}
        policy = mission.policy or {}
        domains = [str(item) for item in scope.get("domains") or ["database"]]
        assets = [str(item) for item in scope.get("assets") or []]
        specs = [
            SwarmTaskSpec(
                node_key="control:orchestrator:root",
                role="ORCHESTRATOR",
                input={"mission_id": mission.mission_id, "run_id": run_id},
            )
        ]
        # G05：事件/阈值触发的 Run 先过 TRIAGE（定级工单）；手工与 cron 不插节点，
        # 保持既有 DAG 形态与既有用例稳定。
        specialist_dep = "control:orchestrator:root"
        if trigger_type in ("event", "slo"):
            specs.append(
                SwarmTaskSpec(
                    node_key="triage:root",
                    role="TRIAGE",
                    depends_on=["control:orchestrator:root"],
                    input={
                        "mission_id": mission.mission_id,
                        "run_id": run_id,
                        # 事件负载必须带给 TRIAGE，否则无法定级（工单会退化成 P3）。
                        "trigger_payload": dict(trigger_payload or {}),
                    },
                )
            )
            specialist_dep = "triage:root"
        specialist_nodes: list[str] = []
        for domain in domains[:4]:
            role = {
                "database": "DB_SPECIALIST",
                "k8s": "K8S_SPECIALIST",
                "host": "HOST_SPECIALIST",
                "appsec": "APPSEC_SPECIALIST",
            }.get(domain)
            if role is None:
                continue
            targets = assets[:4] if assets else [None]
            for index, asset in enumerate(targets):
                node_key = f"specialist:{domain}:{asset or index}:{index}"
                specialist_nodes.append(node_key)
                specs.append(
                    SwarmTaskSpec(
                        node_key=node_key,
                        role=role,
                        domain=domain,
                        asset_id=asset,
                        depends_on=[specialist_dep],
                        input={
                            "mission_id": mission.mission_id,
                            "run_id": run_id,
                            "domain": domain,
                            "asset_id": asset,
                        },
                    )
                )
        specs.append(
            SwarmTaskSpec(
                node_key="critic:root",
                role="CRITIC",
                depends_on=specialist_nodes or [specialist_dep],
                input={
                    "mission_id": mission.mission_id,
                    "run_id": run_id,
                    "policy": dict(policy),
                },
            )
        )
        change = scope.get("change") if isinstance(scope, dict) else None
        has_change = isinstance(change, dict) and bool(change.get("tool_name"))
        # Wave 1 / HB-01：闭环顺序必须是 诊断 -> Critic -> Fixer -> Verifier -> Reporter。
        # 只有存在变更提案时才插入 fixer，且 verifier 必须等 fixer 完成后再回读验证；
        # 无变更时 verifier 只做只读校验，直接挂在 critic 之后。
        if has_change:
            specs.append(
                SwarmTaskSpec(
                    node_key="fixer:root",
                    role="FIXER",
                    depends_on=["critic:root"],
                    input={
                        "mission_id": mission.mission_id,
                        "run_id": run_id,
                        "change": change,
                    },
                )
            )
            verifier_dep = "fixer:root"
        else:
            verifier_dep = "critic:root"
        specs.append(
            SwarmTaskSpec(
                node_key="verifier:root",
                role="VERIFIER",
                depends_on=[verifier_dep],
                input={"mission_id": mission.mission_id, "run_id": run_id},
            )
        )
        specs.append(
            SwarmTaskSpec(
                node_key="reporter:root",
                role="REPORTER",
                depends_on=["verifier:root"],
                input={"mission_id": mission.mission_id, "run_id": run_id},
            )
        )
        # G05：只有显式开启知识沉淀的 Mission 才追加 LIBRARIAN（默认关闭，
        # 避免把未经影子评测的结论灌进知识库）。
        if bool(policy.get("knowledge_sink")):
            specs.append(
                SwarmTaskSpec(
                    node_key="librarian:root",
                    role="LIBRARIAN",
                    depends_on=["reporter:root"],
                    input={"mission_id": mission.mission_id, "run_id": run_id},
                )
            )
        return specs

    def _insert_task(self, tenant_id: str, run_id: str, spec: SwarmTaskSpec) -> None:
        now = db_now()
        self._client.execute(
            f"INSERT INTO {_TASKS} "
            "(swarm_task_id, tenant_id, run_id, node_key, role, domain, asset_id, "
            "depends_on_json, status, attempt, max_attempts, idempotency_key, "
            "input_json, created_at, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'PENDING',1,%s,%s,%s,%s,%s)",
            (
                new_id("swt"),
                tenant_id,
                run_id,
                spec.node_key,
                spec.role,
                spec.domain,
                spec.asset_id,
                _json(spec.depends_on),
                spec.max_attempts,
                spec.idempotency_key or f"{run_id}:{spec.node_key}:1",
                _json(spec.input),
                now,
                now,
            ),
        )

    def _insert_tasks_batch(
        self, tenant_id: str, run_id: str, specs: list[SwarmTaskSpec]
    ) -> None:
        """批量插入 DAG 节点：一条多行 INSERT 取代逐节点往返。"""
        if not specs:
            return
        now = db_now()
        values: list[str] = []
        params: list[Any] = []
        for spec in specs:
            values.append("(%s,%s,%s,%s,%s,%s,%s,%s,'PENDING',1,%s,%s,%s,%s,%s)")
            params.extend(
                [
                    new_id("swt"),
                    tenant_id,
                    run_id,
                    spec.node_key,
                    spec.role,
                    spec.domain,
                    spec.asset_id,
                    _json(spec.depends_on),
                    spec.max_attempts,
                    spec.idempotency_key or f"{run_id}:{spec.node_key}:1",
                    _json(spec.input),
                    now,
                    now,
                ]
            )
        self._client.execute(
            f"INSERT INTO {_TASKS} "
            "(swarm_task_id, tenant_id, run_id, node_key, role, domain, asset_id, "
            "depends_on_json, status, attempt, max_attempts, idempotency_key, "
            "input_json, created_at, updated_at) "
            f"VALUES {','.join(values)}",
            tuple(params),
        )

    def _append_events(self, events: list[dict[str, Any]]) -> None:
        """批量写事件；测试桩仅实现 append() 时逐条回退，保持兼容。"""
        if not events:
            return
        batch = getattr(self.events, "append_batch", None)
        if callable(batch):
            batch(events)
            return
        for item in events:
            self.events.append(**item)

    def _set_run_status(
        self, tenant_id: str, run_id: str, target: RunStatus
    ) -> None:
        rows = self._client.fetch_all(
            f"SELECT status FROM {_RUNS} WHERE tenant_id = %s AND run_id = %s",
            (tenant_id, run_id),
        )
        if not rows:
            raise TaskNotFoundError(
                "蜂群运行不存在", details={"run_id": run_id, "entity": "swarm_run"}
            )
        current = RunStatus(str(rows[0]["status"]))
        ensure_run_transition(current, target)
        self._client.execute(
            f"UPDATE {_RUNS} SET status = %s, state_version = state_version + 1, "
            "ended_at = CASE WHEN %s IN ('SUCCEEDED','FAILED','KILLED') THEN %s ELSE ended_at END "
            "WHERE tenant_id = %s AND run_id = %s",
            (target.value, target.value, db_now(), tenant_id, run_id),
        )

    def _update_task_status(
        self, tenant_id: str, run_id: str, node_key: str, target: str, **fields: Any
    ) -> None:
        rows = self._client.fetch_all(
            f"SELECT swarm_task_id, status FROM {_TASKS} "
            "WHERE tenant_id = %s AND run_id = %s AND node_key = %s",
            (tenant_id, run_id, node_key),
        )
        if not rows:
            raise TaskNotFoundError(
                "蜂群任务不存在", details={"node_key": node_key}
            )
        current = SwarmTaskStatus(str(rows[0]["status"]))
        ensure_task_transition(current, SwarmTaskStatus(target))
        assignments = ["status = %s", "updated_at = %s"]
        params: list[Any] = [target, db_now()]
        for key, value in fields.items():
            assignments.append(f"{key} = %s")
            params.append(value)
        params.extend([tenant_id, run_id, node_key])
        self._client.execute(
            f"UPDATE {_TASKS} SET {', '.join(assignments)} "
            "WHERE tenant_id = %s AND run_id = %s AND node_key = %s",
            tuple(params),
        )
        self.events.append(
            tenant_id=tenant_id,
            run_id=run_id,
            type="task.updated",
            payload={
                "swarm_task_id": str(rows[0]["swarm_task_id"]),
                "node_key": node_key,
                "status": target,
            },
        )

    def _unlock_ready(self, tenant_id: str, run_id: str) -> None:
        rows = self._client.fetch_all(
            f"SELECT swarm_task_id, node_key, status, depends_on_json FROM {_TASKS} "
            "WHERE tenant_id = %s AND run_id = %s",
            (tenant_id, run_id),
            max_rows=500,
        )
        by_key = {str(row["node_key"]): row for row in rows}
        completed = {
            key for key, row in by_key.items() if str(row["status"]) == "SUCCEEDED"
        }
        changed = True
        rounds = 0
        while changed and rounds < 20:
            changed = False
            rounds += 1
            # 先按依赖状态收集（保持原逐节点判定的顺序），再按目标状态合并 UPDATE。
            transitions: list[tuple[str, str, str]] = []
            for key, row in by_key.items():
                if str(row["status"]) != "PENDING":
                    continue
                deps = _loads(row.get("depends_on_json"), [])
                if any(
                    str(by_key.get(dep, {}).get("status")) in ("FAILED", "CANCELLED")
                    for dep in deps
                ):
                    transitions.append(
                        (key, str(row["swarm_task_id"]), "BLOCKED")
                    )
                elif all(dep in completed for dep in deps):
                    transitions.append((key, str(row["swarm_task_id"]), "READY"))
            if not transitions:
                continue
            changed = True
            now = db_now()
            for target in ("READY", "BLOCKED"):
                task_ids = [
                    task_id
                    for _, task_id, status in transitions
                    if status == target
                ]
                if not task_ids:
                    continue
                placeholders = ",".join(["%s"] * len(task_ids))
                self._client.execute(
                    f"UPDATE {_TASKS} SET status = %s, updated_at = %s "
                    "WHERE tenant_id = %s AND run_id = %s AND status = 'PENDING' "
                    f"AND swarm_task_id IN ({placeholders})",
                    (target, now, tenant_id, run_id, *task_ids),
                )
            events: list[dict[str, Any]] = []
            for key, task_id, target in transitions:
                by_key[key]["status"] = target
                events.append(
                    {
                        "tenant_id": tenant_id,
                        "run_id": run_id,
                        "type": "task.updated",
                        "payload": {
                            "swarm_task_id": task_id,
                            "node_key": key,
                            "status": target,
                        },
                    }
                )
            self._append_events(events)

    def tick(self, *, run_limit: int = 20) -> int:
        """执行一轮：回收过期租约、预算门禁、按 READY 任务并行 spawn。返回新 spawn 数。"""
        self.leases.reap_expired()
        runs = self._client.fetch_all(
            f"SELECT run_id, tenant_id, kill_requested, budget_json, tokens_used, "
            f"tool_calls_used, cost_used, cost_available, started_at FROM {_RUNS} "
            "WHERE status = 'RUNNING' ORDER BY started_at ASC LIMIT %s",
            (max(1, min(run_limit, 100)),),
            max_rows=max(1, min(run_limit, 100)),
        )
        spawned = 0
        for run in runs:
            tenant_id = str(run["tenant_id"])
            run_id = str(run["run_id"])
            if int(run["kill_requested"] or 0) == 1:
                self._set_run_status(tenant_id, run_id, RunStatus.KILLED)
                self.events.append(
                    tenant_id=tenant_id,
                    run_id=run_id,
                    type="run.killed",
                    payload={"reason": "kill_requested"},
                )
                continue
            quota = self._quota(tenant_id)
            max_agents = int(quota["max_agents_per_run"])
            active_agents = self._client.fetch_all(
                f"SELECT COUNT(*) AS n FROM {_AGENTS} WHERE tenant_id = %s AND run_id = %s "
                "AND status IN ('SPAWNING','IDLE','BUSY','WAITING')",
                (tenant_id, run_id),
            )
            # G02：pre-spawn 预算门禁（任一维度越限立即终止 Run，绝不继续 spawn）。
            violation = self._budget_violation_for_run(
                tenant_id, run_id, run, max_agents_per_run=max_agents
            )
            if violation is not None:
                self._terminate_run_for_budget(tenant_id, run_id, violation)
                continue
            # G01：兜底收敛（上次 finish_task 之后可能已无活跃任务）。
            if self._maybe_finish_run(tenant_id, run_id):
                continue
            # G02：单轮 spawn 数同样受 budget.max_agents 约束，不能靠"下一轮再拦"
            # 让第 3 个专家在 max_agents=2 的 Run 里被起起来。
            budget = SwarmBudget.model_validate(_loads(run.get("budget_json"), {}))
            spawn_cap = min(max_agents, int(budget.max_agents))
            if int(active_agents[0]["n"]) >= spawn_cap:
                continue
            tasks = self._client.fetch_all(
                f"SELECT swarm_task_id, node_key, role, domain, asset_id, input_json "
                f"FROM {_TASKS} WHERE tenant_id = %s AND run_id = %s AND status = 'READY' "
                "AND role <> 'FIXER' "
                "AND (retry_after IS NULL OR retry_after <= %s) "
                "ORDER BY created_at ASC LIMIT %s",
                (tenant_id, run_id, db_now(), spawn_cap),
                max_rows=spawn_cap,
            )
            run_spawned = 0
            for task in tasks:
                if int(active_agents[0]["n"]) + run_spawned >= spawn_cap:
                    break
                run_spawned += self._spawn(tenant_id, run_id, task)
                spawned += 1
        return spawned

    def _budget_violation_for_run(
        self,
        tenant_id: str,
        run_id: str,
        run_row: dict[str, Any],
        *,
        max_agents_per_run: int,
    ) -> dict[str, Any] | None:
        """按 Run 的真实用量判定预算（只读；不写库）。"""
        budget = SwarmBudget.model_validate(_loads(run_row.get("budget_json"), {}))
        effective = budget.model_copy(
            update={"max_agents": min(int(budget.max_agents), int(max_agents_per_run))}
        )
        spawned = self._client.fetch_all(
            f"SELECT COUNT(*) AS n FROM {_AGENTS} WHERE tenant_id = %s AND run_id = %s",
            (tenant_id, run_id),
        )
        started_at = run_row.get("started_at")
        elapsed = 0.0
        if started_at is not None:
            elapsed = max(0.0, (db_now() - started_at).total_seconds())
        return budget_violation(
            effective,
            agents_spawned=int(spawned[0]["n"]) if spawned else 0,
            tokens_used=int(run_row.get("tokens_used") or 0),
            tool_calls_used=int(run_row.get("tool_calls_used") or 0),
            cost_used=(
                float(run_row["cost_used"]) if run_row.get("cost_used") is not None else None
            ),
            cost_available=bool(int(run_row.get("cost_available") or 0)),
            elapsed_s=elapsed,
        )

    def _terminate_run_for_budget(
        self, tenant_id: str, run_id: str, violation: dict[str, Any]
    ) -> None:
        """G02：预算越限 → Run 立即 FAILED(BUDGET_EXCEEDED) 并停止后续 spawn。"""
        now = db_now()
        affected = self._client.execute(
            f"UPDATE {_RUNS} SET status = 'FAILED', error_code = 'BUDGET_EXCEEDED', "
            "error_message = %s, kill_requested = 1, ended_at = %s, "
            "state_version = state_version + 1 "
            "WHERE tenant_id = %s AND run_id = %s AND status = 'RUNNING'",
            (
                f"预算越限：{violation['dimension']}={violation['observed']}"
                f" >= {violation['limit']}",
                now,
                tenant_id,
                run_id,
            ),
        )
        if affected != 1:
            return
        self.events.append(
            tenant_id=tenant_id,
            run_id=run_id,
            type="budget.exceeded",
            payload=_event_payload(
                {
                    "dimension": violation["dimension"],
                    "limit": violation["limit"],
                    "observed": violation["observed"],
                    "reason": "BUDGET_EXCEEDED",
                }
            ),
        )
        self.events.append(
            tenant_id=tenant_id,
            run_id=run_id,
            type="run.killed",
            payload={"reason": "BUDGET_EXCEEDED", "dimension": violation["dimension"]},
        )
        self._cancel_tasks(
            tenant_id,
            run_id,
            statuses=("PENDING", "READY", "ASSIGNED", "WAITING"),
            reason="BUDGET_EXCEEDED",
        )

    def _cancel_tasks(
        self,
        tenant_id: str,
        run_id: str,
        *,
        statuses: tuple[str, ...],
        reason: str,
        include_running_without_lease: bool = False,
    ) -> list[str]:
        """把指定状态的未终态任务批量置为 CANCELLED，并逐条发 task.updated 事件。

        `RUNNING` 任务默认留给 Worker（它会在步骤边界看到 kill_requested 自行收敛）；
        只有显式要求且当前没有 ACTIVE 租约时才一并取消，避免抢占在途执行的归属。
        """
        rows = self._client.fetch_all(
            f"SELECT swarm_task_id, node_key, status FROM {_TASKS} "
            "WHERE tenant_id = %s AND run_id = %s "
            f"AND status IN ({','.join(['%s'] * len(statuses))})",
            (tenant_id, run_id, *statuses),
            max_rows=500,
        )
        targets = [dict(row) for row in rows]
        if include_running_without_lease:
            orphan = self._client.fetch_all(
                f"SELECT t.swarm_task_id, t.node_key, t.status FROM {_TASKS} t "
                "LEFT JOIN dg_system.swarm_leases l ON l.tenant_id = t.tenant_id "
                "AND l.swarm_task_id = t.swarm_task_id AND l.status = 'ACTIVE' "
                "WHERE t.tenant_id = %s AND t.run_id = %s AND t.status = 'RUNNING' "
                "AND l.lease_id IS NULL",
                (tenant_id, run_id),
                max_rows=500,
            )
            targets.extend(dict(row) for row in orphan)
        if not targets:
            return []
        now = db_now()
        task_ids = [str(item["swarm_task_id"]) for item in targets]
        placeholders = ",".join(["%s"] * len(task_ids))
        self._client.execute(
            f"UPDATE {_TASKS} SET status = 'CANCELLED', active_agent_id = NULL, "
            f"updated_at = %s WHERE tenant_id = %s AND run_id = %s "
            f"AND swarm_task_id IN ({placeholders})",
            (now, tenant_id, run_id, *task_ids),
        )

        self._append_events(
            [
                {
                    "tenant_id": tenant_id,
                    "run_id": run_id,
                    "type": "task.updated",
                    "payload": {
                        "swarm_task_id": str(item["swarm_task_id"]),
                        "node_key": str(item["node_key"]),
                        "status": "CANCELLED",
                        "reason": reason,
                    },
                }
                for item in targets
            ]
        )
        return task_ids

    def _kill_agents(self, tenant_id: str, run_id: str) -> list[str]:
        """G03：把所有非终态 Agent 置 KILLED 并落 agent.status 事件。"""
        rows = self._client.fetch_all(
            f"SELECT agent_id FROM {_AGENTS} WHERE tenant_id = %s AND run_id = %s "
            "AND status IN ('SPAWNING','IDLE','BUSY','WAITING')",
            (tenant_id, run_id),
            max_rows=500,
        )
        agent_ids = [str(row["agent_id"]) for row in rows]
        if not agent_ids:
            return []
        now = db_now()
        placeholders = ",".join(["%s"] * len(agent_ids))
        self._client.execute(
            f"UPDATE {_AGENTS} SET status = 'KILLED', ended_at = %s "
            f"WHERE tenant_id = %s AND run_id = %s AND agent_id IN ({placeholders})",
            (now, tenant_id, run_id, *agent_ids),
        )
        self._append_events(
            [
                {
                    "tenant_id": tenant_id,
                    "run_id": run_id,
                    "type": "agent.status",
                    "payload": {"agent_id": agent_id, "status": "KILLED"},
                }
                for agent_id in agent_ids
            ]
        )
        return agent_ids


    def _spawn(self, tenant_id: str, run_id: str, task: dict[str, Any]) -> int:
        role = str(task["role"])
        spec = self.registry.get(role)
        agent_id = new_id("swa")
        now = db_now()
        self._client.execute(
            f"INSERT INTO {_AGENTS} "
            "(agent_id, tenant_id, run_id, role, status, current_task_id, "
            "capabilities_json, model_json, spawned_by, created_at) "
            "VALUES (%s,%s,%s,%s,'SPAWNING',%s,%s,%s,%s,%s)",
            (
                agent_id,
                tenant_id,
                run_id,
                role,
                str(task["swarm_task_id"]),
                _json(sorted(spec.capabilities)),
                _json({"requires_model": spec.requires_model, "network_mode": spec.network_mode}),
                "ORCHESTRATOR",
                now,
            ),
        )
        lease = self.leases.acquire(
            tenant_id=tenant_id,
            run_id=run_id,
            task_id=str(task["swarm_task_id"]),
            agent_id=agent_id,
            worker_id=f"worker:{role.lower()}",
        )
        self.bus.send(
            tenant_id=tenant_id,
            run_id=run_id,
            from_agent_id="ORCHESTRATOR",
            to_agent_id=agent_id,
            kind="ASSIGN",
            payload={"task_id": str(task["swarm_task_id"]), "node_key": str(task["node_key"])},
            correlation_id=new_id("corr"),
        )
        self._client.execute(
            f"UPDATE {_AGENTS} SET status = 'BUSY' WHERE tenant_id = %s AND agent_id = %s",
            (tenant_id, agent_id),
        )
        self._update_task_status(
            tenant_id, run_id, str(task["node_key"]), "RUNNING", active_agent_id=agent_id
        )
        edge_id = new_id("swe")
        self._client.execute(
            f"INSERT INTO {_EDGES} "
            "(edge_id, tenant_id, run_id, from_agent_id, to_agent_id, type, "
            "correlation_id, payload_json, created_at) "
            "VALUES (%s,%s,%s,'ORCHESTRATOR',%s,'command',%s,%s,%s)",
            (
                edge_id,
                tenant_id,
                run_id,
                agent_id,
                lease.lease_id,
                _json({"task_id": str(task["swarm_task_id"])}),
                now,
            ),
        )
        self.events.append(
            tenant_id=tenant_id,
            run_id=run_id,
            type="agent.spawned",
            payload={
                "agent_id": agent_id,
                "role": role,
                "parent_agent_id": "ORCHESTRATOR",
                "task_id": str(task["swarm_task_id"]),
            },
            actor_agent_id="ORCHESTRATOR",
        )
        self.events.append(
            tenant_id=tenant_id,
            run_id=run_id,
            type="edge.created",
            payload={
                "edge_id": edge_id,
                "from_agent_id": "ORCHESTRATOR",
                "to_agent_id": agent_id,
                "type": "command",
            },
            actor_agent_id="ORCHESTRATOR",
        )
        self.events.append(
            tenant_id=tenant_id,
            run_id=run_id,
            type="agent.status",
            payload={"agent_id": agent_id, "status": "BUSY"},
            actor_agent_id="ORCHESTRATOR",
        )
        return 1

    # ---- task/run views ----------------------------------------------
    def get_run(self, *, tenant_id: str, run_id: str) -> dict[str, Any]:
        rows = self._client.fetch_all(
            f"SELECT * FROM {_RUNS} WHERE tenant_id = %s AND run_id = %s",
            (tenant_id, run_id),
        )
        if not rows:
            raise TaskNotFoundError(
                "蜂群运行不存在", details={"run_id": run_id, "entity": "swarm_run"}
            )
        row = dict(rows[0])
        for key in ("budget_json", "trigger_payload", "summary_json", "metrics_json"):
            row[key] = _loads(row.get(key), {} if key != "metrics_json" else None)
        return row

    def list_runs(self, *, tenant_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """一次查询取回列表（原实现是 1+N 次查询，20 条要建 21 条连接）。"""
        safe_limit = max(1, min(limit, 100))
        rows = self._client.fetch_all(
            f"SELECT * FROM {_RUNS} WHERE tenant_id = %s "
            "ORDER BY started_at DESC LIMIT %s",
            (tenant_id, safe_limit),
            max_rows=safe_limit,
        )
        items: list[dict[str, Any]] = []
        for raw in rows:
            row = dict(raw)
            for key in ("budget_json", "trigger_payload", "summary_json", "metrics_json"):
                row[key] = _loads(row.get(key), {} if key != "metrics_json" else None)
            items.append(row)
        return items

    def graph(self, *, tenant_id: str, run_id: str) -> GraphSnapshot:
        self.get_run(tenant_id=tenant_id, run_id=run_id)
        return self.projector.snapshot(tenant_id=tenant_id, run_id=run_id)

    def pause(self, *, principal: Principal, run_id: str, reason: str = "manual") -> dict[str, Any]:
        return self._intervene(principal, run_id, "PAUSE", reason)

    def resume(self, *, principal: Principal, run_id: str, reason: str = "manual") -> dict[str, Any]:
        return self._intervene(principal, run_id, "RESUME", reason)

    def kill(self, *, principal: Principal, run_id: str, reason: str) -> dict[str, Any]:
        return self._intervene(principal, run_id, "KILL", reason)

    def _intervene(
        self, principal: Principal, run_id: str, kind: str, reason: str
    ) -> dict[str, Any]:
        run = self.get_run(tenant_id=principal.tenant_id, run_id=run_id)
        target = {
            "PAUSE": RunStatus.PAUSED,
            "RESUME": RunStatus.RUNNING,
            "KILL": RunStatus.KILLED,
        }[kind]
        ensure_run_transition(RunStatus(str(run["status"])), target)
        now = db_now()
        self._client.execute(
            f"UPDATE {_RUNS} SET status = %s, kill_requested = %s, "
            "state_version = state_version + 1, ended_at = CASE WHEN %s = 'KILLED' "
            "THEN %s ELSE ended_at END WHERE tenant_id = %s AND run_id = %s",
            (
                target.value,
                1 if kind == "KILL" else int(run.get("kill_requested") or 0),
                target.value,
                now,
                principal.tenant_id,
                run_id,
            ),
        )
        self._client.execute(
            f"INSERT INTO {_INTERV} "
            "(intervention_id, tenant_id, run_id, kind, actor_user_id, reason, "
            "payload_json, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                new_id("swi"),
                principal.tenant_id,
                run_id,
                kind,
                principal.user_id,
                reason[:512],
                _json({"status": target.value}),
                now,
            ),
        )
        self.events.append(
            tenant_id=principal.tenant_id,
            run_id=run_id,
            type="intervention.applied",
            payload={"kind": kind, "reason": reason, "status": target.value},
            actor_agent_id=principal.user_id,
        )
        if kind == "KILL":
            # Wave 1 / G03：Kill 必须在途生效，而不是只改 Run 状态。
            cancelled = self._cancel_tasks(
                principal.tenant_id,
                run_id,
                statuses=("PENDING", "READY", "ASSIGNED", "WAITING"),
                reason="KILL",
                include_running_without_lease=True,
            )
            killed_agents = self._kill_agents(principal.tenant_id, run_id)
            revoked = self.leases.revoke_for_run(
                tenant_id=principal.tenant_id, run_id=run_id
            )
            # 关联的普通任务（dg_system.tasks）同样标记取消；不强杀目标库在途事务，
            # R2 写任务若已进入 UNKNOWN_OUTCOME 交由 Reconciler 收敛。
            self._client.execute(
                "UPDATE dg_system.tasks SET cancel_requested = 1, updated_at = %s "
                "WHERE tenant_id = %s AND swarm_run_id = %s AND cancel_requested = 0",
                (now, principal.tenant_id, run_id),
            )
            self.events.append(
                tenant_id=principal.tenant_id,
                run_id=run_id,
                type="run.killed",
                payload={
                    "reason": reason,
                    "actor": principal.user_id,
                    "cancelled_tasks": len(cancelled),
                    "killed_agents": len(killed_agents),
                    "revoked_leases": int(revoked),
                },
                actor_agent_id=principal.user_id,
            )
        elif kind == "RESUME":
            # Wave 1 / G03：Pause 时挂起的任务回到 READY 重新排队，挂起的 Agent 就地收尾。
            self._client.execute(
                f"UPDATE {_TASKS} SET status = 'READY', active_agent_id = NULL, "
                "updated_at = %s WHERE tenant_id = %s AND run_id = %s AND status = 'WAITING'",
                (now, principal.tenant_id, run_id),
            )
            self._client.execute(
                f"UPDATE {_AGENTS} SET status = 'DONE', ended_at = %s "
                "WHERE tenant_id = %s AND run_id = %s AND status = 'WAITING'",
                (now, principal.tenant_id, run_id),
            )
            self._unlock_ready(principal.tenant_id, run_id)
        return self.get_run(tenant_id=principal.tenant_id, run_id=run_id)

    def override_task(
        self, *, principal: Principal, run_id: str, task_id: str, body: OverrideRequest
    ) -> dict[str, Any]:
        run = self.get_run(tenant_id=principal.tenant_id, run_id=run_id)
        if str(run["status"]) in ("KILLED", "SUCCEEDED", "FAILED"):
            raise StateConflictError(
                "Run 已结束，不能覆盖任务",
                details={"run_id": run_id, "status": str(run["status"])},
            )
        rows = self._client.fetch_all(
            f"SELECT node_key, status FROM {_TASKS} "
            "WHERE tenant_id = %s AND run_id = %s AND swarm_task_id = %s",
            (principal.tenant_id, run_id, task_id),
        )
        if not rows:
            raise TaskNotFoundError("蜂群任务不存在", details={"task_id": task_id})
        node_key = str(rows[0]["node_key"])
        current = SwarmTaskStatus(str(rows[0]["status"]))
        ensure_task_transition(current, SwarmTaskStatus(body.status))
        self._update_task_status(
            principal.tenant_id,
            run_id,
            node_key,
            body.status,
            output_json=_json({"summary": body.summary, "evidence_refs": body.evidence_refs}),
        )
        self._client.execute(
            f"INSERT INTO {_INTERV} "
            "(intervention_id, tenant_id, run_id, target_agent_id, kind, actor_user_id, "
            "reason, payload_json, created_at) VALUES (%s,%s,%s,NULL,'TAKEOVER',%s,%s,%s,%s)",
            (
                new_id("swi"),
                principal.tenant_id,
                run_id,
                principal.user_id,
                body.reason[:512],
                _json({"task_id": task_id, "status": body.status}),
                db_now(),
            ),
        )
        self._unlock_ready(principal.tenant_id, run_id)
        # G01：人工覆盖后同样可能已是"全部终态"，需要收敛。
        self._maybe_finish_run(principal.tenant_id, run_id)
        return {"task_id": task_id, "node_key": node_key, "status": body.status}


    def mark_compensation(
        self,
        *,
        tenant_id: str,
        run_id: str,
        approval_id: str,
        reason: str = "UNKNOWN_OUTCOME",
    ) -> None:
        """Wave 2 / G04：写任务结果不可判定时把 Run 迁入补偿流程。

        顺序固定为 `COMPENSATING -> WAITING_APPROVAL`：补偿单是**独立审批**，
        批准后才会被执行链消费（绝不做自动回滚）。
        """
        run = self.get_run(tenant_id=tenant_id, run_id=run_id)
        current = RunStatus(str(run["status"]))
        if current not in (RunStatus.COMPENSATING, RunStatus.WAITING_APPROVAL):
            self._set_run_status(tenant_id, run_id, RunStatus.COMPENSATING)
        if current is not RunStatus.WAITING_APPROVAL:
            self._set_run_status(tenant_id, run_id, RunStatus.WAITING_APPROVAL)
        self.events.append(
            tenant_id=tenant_id,
            run_id=run_id,
            type="compensation.requested",
            payload={"approval_id": approval_id, "reason": reason},
        )

    def escalate_run(self, *, tenant_id: str, run_id: str, reason: str) -> dict[str, Any]:
        """G05：CRITIC 连续驳回超限后升级人工（Run 进入 WAITING_APPROVAL）。"""
        run = self.get_run(tenant_id=tenant_id, run_id=run_id)
        current = RunStatus(str(run["status"]))
        if current is RunStatus.RUNNING:
            self._set_run_status(tenant_id, run_id, RunStatus.WAITING_APPROVAL)
            self.events.append(
                tenant_id=tenant_id,
                run_id=run_id,
                type="run.escalated",
                payload={"reason": reason},
            )
        return self.get_run(tenant_id=tenant_id, run_id=run_id)

    def attach_fixer_task(
        self, *, tenant_id: str, run_id: str, proposal: dict[str, Any]
    ) -> str | None:
        """G14：CRITIC 通过后动态挂载 `fixer:root`（诊断驱动的自动提案入口）。

        FIXER **不会被 reasoning/tick 自动 spawn**：它等 Operator/Administrator 通过
        `POST /v1/swarm/tasks/{id}/propose` 建立一次性审批，再由执行链消费。
        这样就不需要在 Worker 内伪造高权限 Principal 去创建审批。
        """
        rows = self._client.fetch_all(
            f"SELECT swarm_task_id FROM {_TASKS} "
            "WHERE tenant_id = %s AND run_id = %s AND node_key = 'fixer:root'",
            (tenant_id, run_id),
        )
        if rows:
            return str(rows[0]["swarm_task_id"])
        spec = SwarmTaskSpec(
            node_key="fixer:root",
            role="FIXER",
            depends_on=[],
            input={"run_id": run_id, "change": proposal, "proposal": proposal},
        )
        self._insert_task(tenant_id, run_id, spec)
        self._unlock_ready(tenant_id, run_id)
        self.events.append(
            tenant_id=tenant_id,
            run_id=run_id,
            type="change.attached",
            payload={
                "tool_name": proposal.get("tool_name"),
                "reason": "CRITIC_PASS",
            },
            actor_agent_id="CRITIC",
        )
        rows = self._client.fetch_all(
            f"SELECT swarm_task_id FROM {_TASKS} "
            "WHERE tenant_id = %s AND run_id = %s AND node_key = 'fixer:root'",
            (tenant_id, run_id),
        )
        return str(rows[0]["swarm_task_id"]) if rows else None

    def link_task(
        self,
        *,
        tenant_id: str,
        run_id: str,
        task_id: str,
        linked_task_id: str,
    ) -> None:
        self._client.execute(
            f"UPDATE {_TASKS} SET linked_task_id = %s, updated_at = %s "
            "WHERE tenant_id = %s AND run_id = %s AND swarm_task_id = %s",
            (linked_task_id, db_now(), tenant_id, run_id, task_id),
        )

    def finish_task(
        self,
        *,
        tenant_id: str,
        run_id: str,
        task_id: str,
        status: str,
        output: dict[str, Any] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        tokens_used: int = 0,
        tool_calls_used: int = 0,
        cost_used: float | None = None,
    ) -> None:
        rows = self._client.fetch_all(
            f"SELECT node_key, role, attempt, max_attempts FROM {_TASKS} "
            "WHERE tenant_id = %s AND run_id = %s AND swarm_task_id = %s",
            (tenant_id, run_id, task_id),
        )
        if not rows:
            raise TaskNotFoundError("蜂群任务不存在", details={"task_id": task_id})
        node_key = str(rows[0]["node_key"])
        role = str(rows[0]["role"])
        attempt = int(rows[0]["attempt"] or 1)
        max_attempts = int(rows[0]["max_attempts"] or 1)
        payload = dict(output or {})
        if error_message:
            payload.setdefault("error_message", error_message)

        final_status = status
        retry_scheduled = False
        retry_delay = 0
        if status == "FAILED":
            if role in NON_RETRYABLE_ROLES and str(error_code or "") in UNKNOWN_OUTCOME_CODES:
                # G04：写任务结果不可判定 -> 交人工/Reconciler 核对，绝不自动重试。
                final_status = "NEEDS_RECONCILIATION"
            else:
                retry_scheduled, retry_delay = retry_decision(
                    role=role,
                    attempt=attempt,
                    max_attempts=max_attempts,
                    error_code=error_code,
                )
        self._update_task_status(
            tenant_id,
            run_id,
            node_key,
            final_status,
            output_json=_json(payload),
            error_code=error_code,
            **({"dlq_reason": (error_code or "FAILED")[:128]} if not retry_scheduled and final_status == "FAILED" else {}),
        )
        if retry_scheduled:
            next_attempt = attempt + 1
            retry_at = db_now() + timedelta(seconds=retry_delay)
            self._update_task_status(
                tenant_id,
                run_id,
                node_key,
                "READY",
                attempt=next_attempt,
                retry_after=retry_at,
                active_agent_id=None,
            )
            self.events.append(
                tenant_id=tenant_id,
                run_id=run_id,
                type="task.retry_scheduled",
                payload={
                    "swarm_task_id": task_id,
                    "node_key": node_key,
                    "attempt": next_attempt,
                    "delay_s": retry_delay,
                    "error_code": error_code,
                },
            )
        elif final_status == "FAILED":
            self.events.append(
                tenant_id=tenant_id,
                run_id=run_id,
                type="task.dlq",
                payload={
                    "swarm_task_id": task_id,
                    "node_key": node_key,
                    "attempt": attempt,
                    "max_attempts": max_attempts,
                    "error_code": error_code,
                },
            )
        # Wave 1 / G07：先回写真实用量，再决定 Agent 终态与 Run 收敛。
        self._accumulate_usage(
            tenant_id,
            run_id,
            task_id,
            tokens_used=int(tokens_used or 0),
            tool_calls_used=int(tool_calls_used or 0),
            cost_used=cost_used,
        )
        if final_status == "WAITING":
            # Wave 1 / G03：Pause 挂起——Agent 保持可恢复，不写 ended_at。
            agent_rows = self._client.fetch_all(
                f"SELECT agent_id FROM {_AGENTS} "
                "WHERE tenant_id = %s AND run_id = %s AND current_task_id = %s",
                (tenant_id, run_id, task_id),
            )
            self._client.execute(
                f"UPDATE {_AGENTS} SET status = 'WAITING' "
                "WHERE tenant_id = %s AND run_id = %s AND current_task_id = %s",
                (tenant_id, run_id, task_id),
            )
            for agent_row in agent_rows:
                self.events.append(
                    tenant_id=tenant_id,
                    run_id=run_id,
                    type="agent.status",
                    payload={
                        "agent_id": str(agent_row["agent_id"]),
                        "status": "WAITING",
                    },
                )
        elif final_status in ("SUCCEEDED", "FAILED", "NEEDS_RECONCILIATION"):
            agent_status = "DONE" if status == "SUCCEEDED" else "FAILED"
            agent_rows = self._client.fetch_all(
                f"SELECT agent_id FROM {_AGENTS} "
                "WHERE tenant_id = %s AND run_id = %s AND current_task_id = %s",
                (tenant_id, run_id, task_id),
            )
            self._client.execute(
                f"UPDATE {_AGENTS} SET status = %s, ended_at = %s "
                "WHERE tenant_id = %s AND run_id = %s AND current_task_id = %s",
                (
                    agent_status,
                    db_now(),
                    tenant_id,
                    run_id,
                    task_id,
                ),
            )
            for agent_row in agent_rows:
                self.events.append(
                    tenant_id=tenant_id,
                    run_id=run_id,
                    type="agent.status",
                    payload={
                        "agent_id": str(agent_row["agent_id"]),
                        "status": agent_status,
                    },
                )
        self._unlock_ready(tenant_id, run_id)
        # Wave 2 / G04：重派前必须收回 ACTIVE 租约，否则唯一键会挡住下一次 spawn。
        # 终态不清租约：由执行侧 Worker 在 finally 释放（保持既有契约不变）。
        if retry_scheduled:
            self._release_task_lease(tenant_id, task_id)
        # Wave 1 / G01：全部任务终态后收敛 Run（写 summary/metrics + run.finished）。
        self._maybe_finish_run(tenant_id, run_id)

    def _release_task_lease(self, tenant_id: str, task_id: str) -> None:
        leases = getattr(self, "leases", None)
        release = getattr(leases, "release_for_task", None)
        if callable(release):
            release(tenant_id=tenant_id, task_id=task_id)

    def _accumulate_usage(
        self,
        tenant_id: str,
        run_id: str,
        task_id: str,
        *,
        tokens_used: int,
        tool_calls_used: int,
        cost_used: float | None,
    ) -> None:
        """G07：把本次真实用量原子累加回 swarm_agents 与 swarm_runs。

        `cost_used is None`（未配置单价，INV-06）时**不**触碰 cost 列，
        也**不**把 `cost_available` 置 1，避免把"未知成本"伪装成 0。
        """
        if tokens_used <= 0 and tool_calls_used <= 0 and cost_used is None:
            return
        agent_sql = (
            f"UPDATE {_AGENTS} SET tokens_used = tokens_used + %s, "
            "tool_calls_used = tool_calls_used + %s"
        )
        agent_params: list[Any] = [max(0, tokens_used), max(0, tool_calls_used)]
        if cost_used is not None:
            agent_sql += ", cost_used = COALESCE(cost_used, 0) + %s"
            agent_params.append(float(cost_used))
        agent_sql += (
            " WHERE tenant_id = %s AND run_id = %s AND current_task_id = %s"
        )
        agent_params.extend([tenant_id, run_id, task_id])
        self._client.execute(agent_sql, tuple(agent_params))

        run_sql = (
            f"UPDATE {_RUNS} SET tokens_used = tokens_used + %s, "
            "tool_calls_used = tool_calls_used + %s"
        )
        run_params: list[Any] = [max(0, tokens_used), max(0, tool_calls_used)]
        if cost_used is not None:
            run_sql += ", cost_used = COALESCE(cost_used, 0) + %s, cost_available = 1"
            run_params.append(float(cost_used))
        run_sql += " WHERE tenant_id = %s AND run_id = %s"
        run_params.extend([tenant_id, run_id])
        self._client.execute(run_sql, tuple(run_params))

    def _maybe_finish_run(self, tenant_id: str, run_id: str) -> bool:
        """G01：所有任务终态后把 Run 收敛到 SUCCEEDED/FAILED/NEEDS_RECONCILIATION。

        判定与写库分离：`convergence_decision` 是纯函数，便于单测覆盖；
        这里只负责快照、汇总、迁移与 `run.finished` 事件。
        """
        rows = self._client.fetch_all(
            f"SELECT status, started_at, tokens_used, tool_calls_used, cost_used, "
            f"cost_available, error_code FROM {_RUNS} "
            "WHERE tenant_id = %s AND run_id = %s",
            (tenant_id, run_id),
        )
        if not rows:
            return False
        run_row = dict(rows[0])
        current = str(run_row["status"])
        if current not in ("RUNNING", "NEEDS_RECONCILIATION"):
            return False
        task_rows = self._client.fetch_all(
            f"SELECT node_key, role, status, output_json, error_code FROM {_TASKS} "
            "WHERE tenant_id = %s AND run_id = %s ORDER BY created_at ASC",
            (tenant_id, run_id),
            max_rows=500,
        )
        if not task_rows:
            return False
        decision = convergence_decision(str(row["status"]) for row in task_rows)
        if decision is None or decision == current:
            return False
        target = RunStatus(decision)
        ensure_run_transition(RunStatus(current), target)
        counts: dict[str, int] = {}
        task_summaries: list[dict[str, Any]] = []
        for row in task_rows:
            status_value = str(row["status"])
            counts[status_value] = counts.get(status_value, 0) + 1
            output = _loads(row.get("output_json"), {})
            task_summaries.append(
                {
                    "node_key": str(row["node_key"]),
                    "role": str(row["role"]),
                    "status": status_value,
                    "summary": str(output.get("summary") or "")[:500],
                    "error_code": row.get("error_code"),
                }
            )
        started_at = run_row.get("started_at")
        duration_s = (
            max(0.0, (db_now() - started_at).total_seconds())
            if started_at is not None
            else 0.0
        )
        summary = {
            "status": target.value,
            "tasks": task_summaries,
            "counts": counts,
        }
        metrics = {
            "tasks_total": len(task_summaries),
            "tasks_succeeded": counts.get("SUCCEEDED", 0),
            "tasks_failed": counts.get("FAILED", 0),
            "tasks_blocked": counts.get("BLOCKED", 0),
            "tasks_cancelled": counts.get("CANCELLED", 0),
            "tasks_needs_reconciliation": counts.get("NEEDS_RECONCILIATION", 0),
            "tokens_used": int(run_row.get("tokens_used") or 0),
            "tool_calls_used": int(run_row.get("tool_calls_used") or 0),
            "cost_used": (
                float(run_row["cost_used"])
                if run_row.get("cost_used") is not None
                else None
            ),
            "cost_available": bool(int(run_row.get("cost_available") or 0)),
            "duration_s": round(duration_s, 3),
        }
        now = db_now()
        ended = now if target in (RunStatus.SUCCEEDED, RunStatus.FAILED) else None
        error_code = (
            "SWARM_RUN_FAILED"
            if target is RunStatus.FAILED and not run_row.get("error_code")
            else run_row.get("error_code")
        )
        self._client.execute(
            f"UPDATE {_RUNS} SET status = %s, summary_json = %s, metrics_json = %s, "
            "ended_at = COALESCE(%s, ended_at), error_code = %s, "
            "state_version = state_version + 1 "
            "WHERE tenant_id = %s AND run_id = %s",
            (
                target.value,
                _json(summary),
                _json(metrics),
                ended,
                error_code,
                tenant_id,
                run_id,
            ),
        )
        self.events.append(
            tenant_id=tenant_id,
            run_id=run_id,
            type="run.finished",
            payload=_event_payload(
                {"status": target.value, "summary": summary, "metrics": metrics}
            ),
        )
        return True


    def set_agent_status(
        self, *, tenant_id: str, agent_id: str, status: str
    ) -> None:
        self._client.execute(
            f"UPDATE {_AGENTS} SET status = %s WHERE tenant_id = %s AND agent_id = %s",
            (status, tenant_id, agent_id),
        )


__all__ = [
    "NON_RETRYABLE_ROLES",
    "RETRYABLE_ERROR_CODES",
    "SYSTEM_PRINCIPALS",
    "SYSTEM_SCHEDULER_USER_ID",
    "SYSTEM_SENTINEL_USER_ID",
    "SwarmDAG",
    "SwarmOrchestrator",
    "budget_violation",
    "convergence_decision",
    "retry_decision",
]
