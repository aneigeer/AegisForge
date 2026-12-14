"""AgentRuntime：把蜂群任务适配到既有 AgentLoop；reasoning 不直连目标库。"""

from __future__ import annotations

import json
from typing import Any, Callable, Literal

from core.agent.budget import AgentBudget
from core.agent.loop import AgentLoop
from core.agent.planner import Planner
from core.agent.trajectory import TrajectoryStore
from core.config import Settings
from core.context.builder import ContextBuilder
from core.errors import DBGuardianError, RequestInvalidError
from core.execution.dispatch_queue import (
    ReadonlyDispatchQueue,
    build_remote_readonly_registry,
)
from core.models.factory import build_model_gateway
from core.redaction.engine import DataRedactionEngine
from core.redaction.gate import RedactionGate
from core.swarm.lease import LeaseHandle, LeaseManager
from core.swarm.models import AgentOutcome, SwarmBudget, db_now
from core.swarm.orchestrator import SwarmOrchestrator
from core.swarm.quota import SwarmDailyQuota
from core.tasks.repository import TaskRepository
from core.tasks.service import TaskService
from core.tools.contracts import ToolContext
from core.plugins.appsec.observer_tools import build_appsec_observer_registry
from core.plugins.host.observer_tools import build_host_observer_registry
from core.plugins.k8s.observer_tools import build_k8s_observer_registry
from database.mysql.connection import MysqlClient, MysqlIdentity
from database.observers import build_observer_registry

_RUNS = "dg_system.swarm_runs"


def _loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def compute_cost(
    usage: dict[str, Any] | None,
    *,
    input_price_per_1k: float | None,
    output_price_per_1k: float | None,
) -> float | None:
    """G07 / INV-06：仅当输入与输出单价**都**已配置时才计算成本。

    任一单价缺失即返回 `None`（数据库落 NULL），绝不按 token 数估算。
    """
    if input_price_per_1k is None or output_price_per_1k is None:
        return None
    if not usage:
        return None
    try:
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        return None
    return round(
        prompt / 1000.0 * float(input_price_per_1k)
        + completion / 1000.0 * float(output_price_per_1k),
        4,
    )


#: 只读诊断支持的四域 + 数据库引擎分支（未知域 fail closed）。
_SUPPORTED_DOMAINS = ("database", "postgresql", "appsec", "k8s", "host")


def _domain_unavailable_outcome(domain: str) -> AgentOutcome:
    return AgentOutcome(
        status="FAILED",
        error_code="SWARM_DOMAIN_UNAVAILABLE",
        error_message=f"域 {domain} 的只读探针尚未接入派发队列",
        summary=f"{domain} 域诊断未接入，未发起任何调用",
    )


def _domain_observers(domain: str, input_payload: dict[str, Any]) -> tuple[str, Any]:
    """按资产域选择观测工具注册表；未知域由调用方先行拦截。"""
    if domain == "appsec":
        return "appsec", build_appsec_observer_registry()
    if domain == "k8s":
        return "kubernetes", build_k8s_observer_registry()
    if domain == "host":
        return "host", build_host_observer_registry()
    engine = (
        "postgresql"
        if domain == "postgresql"
        else str(input_payload.get("engine") or "mysql")
    )
    return engine, build_observer_registry()


class _IdentityOnlyClient:
    """只携带"环境身份"的哑客户端：供远端模式下的上下文与合成结果使用。

    故意**不**实现 `fetch_all/execute`：任何试图在推理侧直连目标库的调用都会
    立刻 AttributeError（fail closed），而不是悄悄拿到错误数据。
    """

    def __init__(self, identity: MysqlIdentity) -> None:
        self._identity = identity
        self.read_only = True

    @property
    def database_id(self) -> str:
        return self._identity.database_id

    def identity(self) -> MysqlIdentity:
        return self._identity


class AgentRuntime:
    """P0 只读诊断运行时；写执行仍由既有 WorkerRunner/ToolGateway 唯一链负责。"""

    def __init__(
        self,
        *,
        settings: Settings,
        client: MysqlClient,
        orchestrator: SwarmOrchestrator,
        leases: LeaseManager,
        mode: Literal["reasoning", "execution"] = "reasoning",
    ) -> None:
        self._settings = settings
        self._client = client
        self._orchestrator = orchestrator
        self._leases = leases
        self._mode = mode
        if mode == "reasoning" and settings.model_provider == "disabled":
            raise RequestInvalidError(
                "reasoning 角色必须配置模型",
                details={"reason": "SWARM_REASONING_MODEL_DISABLED"},
            )
        if mode == "execution" and settings.model_provider != "disabled":
            raise RequestInvalidError(
                "execution 角色禁止配置模型",
                details={"reason": "SWARM_EXECUTION_MODEL_ENABLED"},
            )

    # ---- control-plane gates -------------------------------------------
    def _run_state(self, tenant_id: str, run_id: str) -> dict[str, Any]:
        rows = self._client.fetch_all(
            f"SELECT status, kill_requested, budget_json, tokens_used, tool_calls_used, "
            f"cost_used, cost_available, started_at FROM {_RUNS} "
            "WHERE tenant_id = %s AND run_id = %s",
            (tenant_id, run_id),
        )
        return dict(rows[0]) if rows else {}

    def _kill_requested(self, tenant_id: str, run_id: str) -> bool:
        state = self._run_state(tenant_id, run_id)
        return bool(int(state.get("kill_requested") or 0) == 1)

    def _pause_requested(self, tenant_id: str, run_id: str) -> bool:
        state = self._run_state(tenant_id, run_id)
        return str(state.get("status") or "") == "PAUSED"

    def _remaining_budget(
        self, tenant_id: str, run_id: str, state: dict[str, Any]
    ) -> AgentBudget | None:
        """G02 in-loop gate：把本次 Agent 预算裁剪到 Run 剩余额度。

        返回 `None` 表示 Run 预算已耗尽，调用方必须直接终止（不得再发起模型调用）。
        """
        budget = SwarmBudget.model_validate(_loads(state.get("budget_json"), {}))
        # max_tokens=0 表示该维度不限（与 budget_violation 的 `> 0` 判定保持一致），
        # 不能当成"剩余 0 token"直接把 Run 判死。
        token_cap = (
            int(budget.max_tokens)
            if int(budget.max_tokens) > 0
            else int(self._settings.agent_max_tokens)
        )
        remaining_tokens = token_cap - int(state.get("tokens_used") or 0)
        remaining_calls = int(budget.max_tool_calls) - int(
            state.get("tool_calls_used") or 0
        )
        started_at = state.get("started_at")
        elapsed = (
            max(0.0, (db_now() - started_at).total_seconds())
            if started_at is not None
            else 0.0
        )
        remaining_seconds = float(budget.max_seconds) - elapsed
        if remaining_tokens <= 0 or remaining_calls <= 0 or remaining_seconds <= 0:
            return None
        return AgentBudget(
            max_steps=self._settings.agent_max_steps,
            max_tool_calls=max(
                1, min(self._settings.agent_max_tool_calls, remaining_calls)
            ),
            max_model_calls=self._settings.agent_max_model_calls,
            max_tokens=max(1, min(self._settings.agent_max_tokens, remaining_tokens)),
            max_seconds=max(1.0, min(self._settings.agent_max_seconds, remaining_seconds)),
        )

    def _context_factory(
        self, *, tenant_id: str, environment_id: str, domain: str
    ) -> Callable[[str], ToolContext]:
        """远端模式下构造上下文：**不伪造连接**，用控制库里的环境事实做身份。

        `AgentLoop._build_context()` 会无条件调用 `ToolContext.identity()`；此前传
        `client=None` 会直接 AttributeError（真跑必崩）。这里把环境行里的
        `db_engine/db_version` 作为声明事实注入，`user=remote_worker` 明确表示
        "真正的执行身份在 Worker 一侧"，避免把 dg_ctl 冒充成 LAB 账号。
        """
        engine, version = "", ""
        if environment_id:
            rows = self._client.fetch_all(
                "SELECT db_engine, db_version FROM dg_system.environments "
                "WHERE tenant_id = %s AND environment_id = %s",
                (tenant_id, environment_id),
            )
            if rows:
                engine = str(rows[0].get("db_engine") or "")
                version = str(rows[0].get("db_version") or "")
        if not engine:
            if domain == "postgresql":
                engine = "postgresql"
            elif domain == "appsec":
                engine = "appsec"
            elif domain == "k8s":
                engine = "kubernetes"
            elif domain == "host":
                engine = "host"
            else:
                engine = "mysql"

        def build(task_id: str) -> ToolContext:
            identity = MysqlIdentity(
                database_id=f"env:{environment_id or engine}",
                user="remote_worker",
                database="",
                server_version=version,
                version_comment="",
                transaction_read_only=1,
                collected_at=db_now().isoformat(),
            )
            context = ToolContext(
                client=_IdentityOnlyClient(identity),  # type: ignore[arg-type]
                task_id=task_id,
            )
            context._identity = identity  # type: ignore[attr-defined]
            return context

        return build

    def _daily_quota(self, tenant_id: str) -> SwarmDailyQuota | None:
        """G20：把租户日配额接到模型网关（每次模型调用前 fail closed）。"""
        rows = self._client.fetch_all(
            "SELECT max_daily_tokens, max_daily_cost_usd "
            "FROM dg_system.swarm_tenant_quotas WHERE tenant_id = %s",
            (tenant_id,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        max_tokens = int(row.get("max_daily_tokens") or 0)
        raw_cost = row.get("max_daily_cost_usd")
        max_cost = None if raw_cost is None else float(raw_cost)
        if max_tokens <= 0 and max_cost is None:
            return None
        return SwarmDailyQuota(
            self._client,
            tenant_id,
            max_tokens=max_tokens,
            max_cost_usd=max_cost,
        )

    def _usage_of(self, result: Any) -> tuple[int, int, float | None]:
        usage = getattr(result, "usage", None) or {}
        if not isinstance(usage, dict):
            usage = {}
        tokens = int(usage.get("total_tokens") or 0)
        tool_calls = int(usage.get("tool_calls") or 0)
        cost = compute_cost(
            usage,
            input_price_per_1k=getattr(
                self._settings, "model_input_price_per_1k", None
            ),
            output_price_per_1k=getattr(
                self._settings, "model_output_price_per_1k", None
            ),
        )
        return tokens, tool_calls, cost

    def run_task(
        self,
        *,
        tenant_id: str,
        run_id: str,
        agent_id: str,
        task: dict[str, Any],
        lease: LeaseHandle,
        lease_lost: Callable[[], bool] | None = None,
    ) -> AgentOutcome:
        if self._mode != "reasoning":
            raise RequestInvalidError(
                "P0 execution 角色由 WorkerRunner 执行，不进入 AgentLoop",
                details={"reason": "SWARM_EXECUTION_DEFERRED"},
            )
        self._leases.assert_active(lease)
        state = self._run_state(tenant_id, run_id)
        if int(state.get("kill_requested") or 0) == 1:
            return AgentOutcome(status="FAILED", error_code="SWARM_KILLED", summary="Run 已终止")
        task_id = str(task["swarm_task_id"])
        linked_task_id = task.get("linked_task_id")
        # Wave 2 / G06：四域只读路由。database/postgresql/appsec/k8s/host 均走
        # 017 只读派发链；未知域仍 fail closed。k8s/host 只消费离线事实，外部
        # 集群/主机不可达时由观察工具返回结构化降级（FACTS_UNAVAILABLE）。
        input_payload = task.get("input") if isinstance(task.get("input"), dict) else {}
        domain = str(task.get("domain") or input_payload.get("domain") or "database")
        if domain not in _SUPPORTED_DOMAINS:
            return _domain_unavailable_outcome(domain)
        engine, base = _domain_observers(domain, input_payload)
        queue = ReadonlyDispatchQueue(self._client)
        remote = build_remote_readonly_registry(
            queue,
            base,
            tenant_id=tenant_id,
            engine=engine,
            requested_by="swarm_reasoning",
            timeout_s=float(self._settings.agent_dispatch_timeout_s),
        )
        repository = TaskRepository(self._client)
        service = TaskService(repository, remote)
        linked_task_id, linked_early = self._ensure_linked_task(
            tenant_id=tenant_id,
            run_id=run_id,
            swarm_task_id=task_id,
            agent_id=agent_id,
            task=task,
            linked_task_id=linked_task_id,
            repository=repository,
            service=service,
        )
        if linked_early is not None:
            return linked_early
        budget = self._remaining_budget(tenant_id, run_id, state)
        if budget is None:
            # G02：Run 预算已耗尽，立即终止，且不再发起任何模型/工具调用。
            return AgentOutcome(
                status="FAILED",
                error_code="BUDGET_EXCEEDED",
                error_message="Run 预算已耗尽",
                summary="预算越限，未发起诊断",
            )
        loop = self._build_agent_loop(
            tenant_id=tenant_id,
            run_id=run_id,
            domain=domain,
            remote=remote,
            service=service,
            budget=budget,
            task=task,
            lease_lost=lease_lost,
        )
        try:
            result = loop.run(str(linked_task_id))
        finally:
            loop.close()
        return self._outcome_from_result(
            result,
            tenant_id=tenant_id,
            run_id=run_id,
            lease_lost=lease_lost,
        )

    def _ensure_linked_task(
        self,
        *,
        tenant_id: str,
        run_id: str,
        swarm_task_id: str,
        agent_id: str,
        task: dict[str, Any],
        linked_task_id: str | None,
        repository: TaskRepository,
        service: TaskService,
    ) -> tuple[str | None, AgentOutcome | None]:
        """复用可用的关联 dg 任务，或在缺失/已终态时新建 attempt 并回链。"""
        if linked_task_id:
            # G04 重试：上一次尝试的 dg 任务可能已终态，绝不能复用它再跑 AgentLoop
            # （会抛 "任务已结束"）。终态则本轮新建一个 attempt 级任务并重新关联。
            try:
                existing = repository.get_task(str(linked_task_id))
            except DBGuardianError:
                existing = None
            if existing is not None and str(
                getattr(existing.status, "value", existing.status)
            ) in ("SUCCEEDED", "FAILED", "CANCELLED"):
                linked_task_id = None
        if not linked_task_id:
            environment_id = str(
                task.get("input", {}).get("environment_id")
                or self._settings.default_environment_id
            )
            if repository.get_environment(environment_id, tenant_id=tenant_id) is None:
                return None, AgentOutcome(
                    status="FAILED",
                    error_code="STATE_INVALID",
                    error_message="蜂群任务环境不存在",
                    summary="环境不存在，未发起只读诊断",
                )
            linked = service.create_task(
                f"蜂群只读诊断：{task.get('node_key')}",
                tenant_id=tenant_id,
                environment_id=environment_id,
                created_by=f"swarm:{agent_id}",
                max_steps=self._settings.agent_max_steps,
                max_tool_calls=self._settings.agent_max_tool_calls,
                max_tokens=self._settings.agent_max_tokens,
            )
            linked_task_id = linked.task_id
            self._orchestrator.link_task(
                tenant_id=tenant_id,
                run_id=run_id,
                task_id=swarm_task_id,
                linked_task_id=linked_task_id,
            )
        return linked_task_id, None

    def _build_agent_loop(
        self,
        *,
        tenant_id: str,
        run_id: str,
        domain: str,
        remote: Any,
        service: TaskService,
        budget: AgentBudget,
        task: dict[str, Any],
        lease_lost: Callable[[], bool] | None,
    ) -> AgentLoop:
        """装配推理侧 AgentLoop（模型网关、规划器、上下文与脱敏门控）。"""
        gateway = build_model_gateway(
            self._settings, quota=self._daily_quota(tenant_id)
        )
        context_factory = self._context_factory(
            tenant_id=tenant_id,
            environment_id=str(task.get("input", {}).get("environment_id") or ""),
            domain=domain,
        )
        planner = Planner(
            gateway,
            remote,
            max_steps=budget.max_steps,
            max_tool_calls=budget.max_tool_calls,
            cross_domain_min_observations=int(
                getattr(
                    self._settings,
                    "agent_planner_cross_domain_min_observations",
                    0,
                )
            ),
        )

        def _kill() -> bool:
            return self._kill_requested(tenant_id, run_id)

        def _lease_lost() -> bool:
            return lease_lost() if lease_lost is not None else False

        return AgentLoop(
            service,
            remote,
            gateway,
            planner,
            ContextBuilder(remote),
            context_factory=context_factory,
            budget=budget,
            trajectory_store=TrajectoryStore(self._settings.trajectory_dir),
            max_duplicate_calls=self._settings.agent_max_duplicate_calls,
            no_progress_threshold=self._settings.agent_no_progress_threshold,
            redaction_gate=RedactionGate(DataRedactionEngine()),
            stop_requested=lambda: _kill() or _lease_lost(),
            # Wave 1 / HB-05：Pause 独立于 Kill，只挂起不取消。
            pause_check=lambda: self._pause_requested(tenant_id, run_id),
        )

    def _outcome_from_result(
        self,
        result: Any,
        *,
        tenant_id: str,
        run_id: str,
        lease_lost: Callable[[], bool] | None,
    ) -> AgentOutcome:
        """把 AgentLoop 结果映射为蜂群 AgentOutcome（租约/暂停/完成/终止/失败）。"""
        tokens, tool_calls, cost = self._usage_of(result)
        task_status = getattr(result.task, "status", None)
        status_value = getattr(task_status, "value", str(task_status))
        lease_is_lost = lease_lost() if lease_lost is not None else False
        if lease_is_lost:
            return AgentOutcome(
                status="FAILED",
                summary="租约丢失，任务交回调度器重派",
                error_code="SWARM_LEASE_LOST",
                error_message="LeaseHeartbeat lost",
                tokens_used=tokens,
                tool_calls_used=tool_calls,
                cost_used=cost,
            )
        if str(getattr(result, "stop_reason", "")) == "paused" or self._pause_requested(
            tenant_id, run_id
        ):
            return AgentOutcome(
                status="WAITING",
                summary="Run 已暂停，任务可恢复",
                tokens_used=tokens,
                tool_calls_used=tool_calls,
                cost_used=cost,
            )
        if status_value == "COMPLETED":
            return AgentOutcome(
                status="SUCCEEDED",
                summary=getattr(result, "conclusion", "") or "",
                tokens_used=tokens,
                tool_calls_used=tool_calls,
                cost_used=cost,
            )
        if status_value == "CANCELLED":
            return AgentOutcome(
                status="FAILED",
                summary="运行已终止",
                error_code="SWARM_KILLED",
                error_message="Kill Switch",
                tokens_used=tokens,
                tool_calls_used=tool_calls,
                cost_used=cost,
            )
        return AgentOutcome(
            status="FAILED",
            summary=str(getattr(result, "stop_reason", "failed")),
            error_code=getattr(result.task, "error_code", None),
            error_message=getattr(result.task, "error_message", None),
            tokens_used=tokens,
            tool_calls_used=tool_calls,
            cost_used=cost,
        )

    def heartbeat(self, lease: LeaseHandle) -> LeaseHandle:
        return self._leases.renew(lease)


__all__ = ["AgentRuntime", "compute_cost"]
