"""Wave 1 加固专项单测：HB-01~05 与 G01/G02/G03/G07/G08/G22。

这些用例全部不依赖真实 MySQL：要么直接测纯判定函数，要么用记录型 Fake client
驱动真实的编排/运行时代码路径，断言"写了什么"而不是"看起来像"。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from core.errors import ForbiddenError
from core.security.models import Principal
from core.security.roles import Role
from core.swarm.lease import LeaseHandle
from core.swarm.models import AgentOutcome, SwarmBudget
from core.swarm.orchestrator import (
    SYSTEM_SCHEDULER_USER_ID,
    SwarmOrchestrator,
    budget_violation,
    convergence_decision,
)
from core.swarm.runtime import compute_cost


# --------------------------------------------------------------------------
# 记录型 Fake：按 SQL 关键字路由，记录所有写操作
# --------------------------------------------------------------------------
class _Events:
    def __init__(self) -> None:
        self.appended: list[dict[str, Any]] = []

    def append(self, **kwargs: Any) -> dict[str, Any]:
        self.appended.append(kwargs)
        return kwargs

    def types(self) -> list[str]:
        return [str(item["type"]) for item in self.appended]


class _Client:
    """最小 SQL 路由器：只回答测试关心的查询，并记录全部 execute。"""

    def __init__(self, *, run: dict[str, Any] | None = None, tasks: Any = None) -> None:
        self.run = run or {}
        self.tasks = tasks or []
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
        if "swarm_leases" in sql:
            return []
        if "COUNT(*) AS n" in sql and "swarm_agents" in sql:
            return [{"n": 0}]
        if "FROM dg_system.swarm_runs" in sql and sql.strip().startswith("SELECT *"):
            return [dict(self.run)] if self.run else []
        if "FROM dg_system.swarm_runs" in sql:
            return [dict(self.run)] if self.run else []
        if "FROM dg_system.swarm_tasks" in sql or "FROM dg_system.swarm_tasks t" in sql:
            return self.tasks
        return []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        self.executed.append((sql, params))
        if "UPDATE dg_system.swarm_runs SET status" in sql and params:
            self.run["status"] = params[0]
        return 1

    def sql_with(self, needle: str) -> list[tuple[str, tuple[Any, ...]]]:
        return [(sql, params) for sql, params in self.executed if needle in sql]


def _orchestrator(client: _Client, events: _Events, leases: Any = None) -> SwarmOrchestrator:
    orchestrator = SwarmOrchestrator.__new__(SwarmOrchestrator)
    orchestrator._client = client  # type: ignore[attr-defined]
    orchestrator.events = events  # type: ignore[attr-defined]
    orchestrator.leases = leases  # type: ignore[attr-defined]
    return orchestrator


def _viewer() -> Principal:
    return Principal(user_id="u_viewer", tenant_id="t1", roles=(Role.VIEWER,))


def _scheduler_principal() -> Principal:
    return Principal(
        user_id=SYSTEM_SCHEDULER_USER_ID,
        tenant_id="t1",
        roles=(Role.SERVICE_WORKER,),
    )


# --------------------------------------------------------------------------
# HB-01：含变更时 DAG 必须 fixer -> verifier -> reporter
# --------------------------------------------------------------------------
def test_hb01_change_dag_orders_fixer_before_verifier_and_reporter() -> None:
    from core.swarm.models import MissionView

    now = datetime.now(timezone.utc)
    mission = MissionView(
        mission_id="m1",
        tenant_id="t1",
        name="change",
        status="ACTIVE",
        trigger={"type": "manual"},
        scope={
            "domains": ["database"],
            "change": {"tool_name": "mysql.kill_query", "params": {"id": 1}},
        },
        policy={"autonomy_level": "L2", "approval_roles": ["Approver"]},
        created_by="u1",
        created_at=now,
        updated_at=now,
    )
    orchestrator = SwarmOrchestrator.__new__(SwarmOrchestrator)
    edges = {
        spec.node_key: list(spec.depends_on)
        for spec in orchestrator._build_dag("r1", mission)
    }
    assert edges["fixer:root"] == ["critic:root"]
    assert edges["verifier:root"] == ["fixer:root"]
    assert edges["reporter:root"] == ["verifier:root"]

    # 拓扑序必须唯一：critic < fixer < verifier < reporter
    order = ["critic:root", "fixer:root", "verifier:root", "reporter:root"]
    for predecessor, node in zip(order, order[1:]):
        assert predecessor in edges[node], (predecessor, node, edges)


def test_hb01_readonly_dag_keeps_verifier_after_critic_without_fixer() -> None:
    from core.swarm.models import MissionView

    now = datetime.now(timezone.utc)
    mission = MissionView(
        mission_id="m2",
        tenant_id="t1",
        name="readonly",
        status="ACTIVE",
        trigger={"type": "manual"},
        scope={"domains": ["database"]},
        policy={},
        created_by="u1",
        created_at=now,
        updated_at=now,
    )
    orchestrator = SwarmOrchestrator.__new__(SwarmOrchestrator)
    specs = {spec.node_key: spec for spec in orchestrator._build_dag("r2", mission)}
    assert "fixer:root" not in specs
    assert list(specs["verifier:root"].depends_on) == ["critic:root"]
    assert list(specs["reporter:root"].depends_on) == ["verifier:root"]


# --------------------------------------------------------------------------
# G01：Run 收敛判定与收敛写库
# --------------------------------------------------------------------------
def test_g01_convergence_decision_matrix() -> None:
    assert convergence_decision(["SUCCEEDED", "SUCCEEDED"]) == "SUCCEEDED"
    assert convergence_decision(["SUCCEEDED", "FAILED"]) == "FAILED"
    assert convergence_decision(["SUCCEEDED", "BLOCKED"]) == "FAILED"
    assert convergence_decision(["SUCCEEDED", "CANCELLED"]) == "FAILED"
    assert convergence_decision(["SUCCEEDED", "RUNNING"]) is None
    assert convergence_decision(["SUCCEEDED", "WAITING"]) is None
    assert convergence_decision(["SUCCEEDED", "PENDING"]) is None
    assert convergence_decision(["NEEDS_RECONCILIATION", "SUCCEEDED"]) == (
        "NEEDS_RECONCILIATION"
    )
    assert convergence_decision([]) is None


def test_g01_maybe_finish_run_writes_summary_metrics_and_event() -> None:
    client = _Client(
        run={
            "status": "RUNNING",
            "started_at": datetime.now(timezone.utc).replace(tzinfo=None)
            - timedelta(seconds=12),
            "tokens_used": 321,
            "tool_calls_used": 4,
            "cost_used": 0.25,
            "cost_available": 1,
            "error_code": None,
        },
        tasks=[
            {"node_key": "critic:root", "role": "CRITIC", "status": "SUCCEEDED",
             "output_json": '{"summary": "ok"}', "error_code": None},
            {"node_key": "reporter:root", "role": "REPORTER", "status": "SUCCEEDED",
             "output_json": None, "error_code": None},
        ],
    )
    events = _Events()
    orchestrator = _orchestrator(client, events)
    assert orchestrator._maybe_finish_run("t1", "r1") is True

    import json

    updates = client.sql_with("summary_json = %s")
    assert updates, client.executed
    params = updates[0][1]
    assert params[0] == "SUCCEEDED"
    summary = json.loads(params[1])
    metrics = json.loads(params[2])
    assert summary["counts"] == {"SUCCEEDED": 2}
    assert metrics["tokens_used"] == 321
    assert metrics["tool_calls_used"] == 4
    assert metrics["cost_used"] == 0.25
    assert metrics["cost_available"] is True
    assert params[3] is not None  # ended_at 非空
    assert "run.finished" in events.types()


def test_g01_maybe_finish_run_does_not_converge_with_active_task() -> None:
    client = _Client(
        run={"status": "RUNNING", "started_at": None, "tokens_used": 0,
             "tool_calls_used": 0, "cost_used": None, "cost_available": 0,
             "error_code": None},
        tasks=[
            {"node_key": "critic:root", "role": "CRITIC", "status": "READY",
             "output_json": None, "error_code": None},
        ],
    )
    events = _Events()
    orchestrator = _orchestrator(client, events)
    assert orchestrator._maybe_finish_run("t1", "r1") is False
    assert not client.executed
    assert events.appended == []


def test_g01_terminal_run_is_not_rewritten() -> None:
    client = _Client(
        run={"status": "KILLED", "started_at": None, "tokens_used": 0,
             "tool_calls_used": 0, "cost_used": None, "cost_available": 0,
             "error_code": None},
        tasks=[{"node_key": "a", "role": "CRITIC", "status": "CANCELLED",
                "output_json": None, "error_code": None}],
    )
    orchestrator = _orchestrator(client, _Events())
    assert orchestrator._maybe_finish_run("t1", "r1") is False
    assert not client.executed


# --------------------------------------------------------------------------
# G02：预算硬门禁
# --------------------------------------------------------------------------
def test_g02_budget_violation_per_dimension() -> None:
    budget = SwarmBudget(
        max_agents=2, max_tokens=100, max_tool_calls=5, max_seconds=60, max_cost_usd=1.0
    )
    base = {
        "agents_spawned": 0,
        "tokens_used": 0,
        "tool_calls_used": 0,
        "cost_used": None,
        "cost_available": False,
        "elapsed_s": 0.0,
    }
    assert budget_violation(budget, **base) is None
    assert budget_violation(budget, **{**base, "agents_spawned": 2})["dimension"] == (
        "max_agents"
    )
    assert budget_violation(budget, **{**base, "tokens_used": 100})["dimension"] == (
        "max_tokens"
    )
    assert budget_violation(budget, **{**base, "tool_calls_used": 5})["dimension"] == (
        "max_tool_calls"
    )
    assert budget_violation(budget, **{**base, "elapsed_s": 60.0})["dimension"] == (
        "max_seconds"
    )
    # INV-06：成本未知时不得据"未知"判定超限。
    assert budget_violation(
        budget, **{**base, "cost_used": 9.0, "cost_available": False}
    ) is None
    assert budget_violation(
        budget, **{**base, "cost_used": 1.0, "cost_available": True}
    )["dimension"] == "max_cost_usd"


def test_g02_tick_terminates_run_when_agent_budget_exhausted() -> None:
    client = _Client(
        run={
            "run_id": "r1",
            "tenant_id": "t1",
            "kill_requested": 0,
            "budget_json": SwarmBudget(max_agents=2).model_dump(mode="json"),
            "tokens_used": 0,
            "tool_calls_used": 0,
            "cost_used": None,
            "cost_available": 0,
            "started_at": datetime.now(timezone.utc).replace(tzinfo=None),
        }
    )
    # 已 spawn 2 个 Agent（达到 max_agents=2）
    def fetch_all(sql, params=(), **kwargs):
        if "COUNT(*) AS n" in sql and "swarm_agents" in sql:
            return [{"n": 2}]
        if "swarm_tenant_quotas" in sql:
            return [{"max_concurrent_runs": 2, "max_agents_per_run": 8,
                     "max_sse_connections": 10}]
        if "FROM dg_system.swarm_runs" in sql:
            return [dict(client.run)]
        return []

    client.fetch_all = fetch_all  # type: ignore[assignment]
    events = _Events()
    orchestrator = _orchestrator(client, events, leases=_NoLeases())

    assert orchestrator.tick() == 0
    terminated = client.sql_with("error_code = 'BUDGET_EXCEEDED'")
    assert terminated, client.executed
    assert "budget.exceeded" in events.types()
    assert "run.killed" in events.types()
    assert not client.sql_with("INSERT INTO dg_system.swarm_agents")


class _NoLeases:
    def reap_expired(self, **kwargs: Any) -> list[Any]:
        return []


# --------------------------------------------------------------------------
# G07：Token / 成本回写（INV-06）
# --------------------------------------------------------------------------
def test_g07_compute_cost_requires_both_prices() -> None:
    usage = {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500}
    assert compute_cost(usage, input_price_per_1k=0.002, output_price_per_1k=0.004) == (
        0.004
    )
    assert compute_cost(usage, input_price_per_1k=0.002, output_price_per_1k=None) is None
    assert compute_cost(usage, input_price_per_1k=None, output_price_per_1k=0.004) is None
    assert compute_cost(None, input_price_per_1k=1, output_price_per_1k=1) is None


def test_g07_accumulate_usage_sets_cost_available_only_with_real_cost() -> None:
    client = _Client()
    orchestrator = _orchestrator(client, _Events())
    orchestrator._accumulate_usage(
        "t1", "r1", "task-1", tokens_used=120, tool_calls_used=3, cost_used=None
    )
    run_updates = client.sql_with("UPDATE dg_system.swarm_runs SET tokens_used")
    assert run_updates
    assert "cost_available = 1" not in run_updates[0][0]
    assert run_updates[0][1][:2] == (120, 3)

    client2 = _Client()
    orchestrator2 = _orchestrator(client2, _Events())
    orchestrator2._accumulate_usage(
        "t1", "r1", "task-1", tokens_used=10, tool_calls_used=1, cost_used=0.5
    )
    run_updates2 = client2.sql_with("UPDATE dg_system.swarm_runs SET tokens_used")
    assert "cost_available = 1" in run_updates2[0][0]
    assert run_updates2[0][1][:3] == (10, 1, 0.5)


def test_g07_finish_task_forwards_usage_to_both_tables() -> None:
    task_row = {"node_key": "critic:root", "role": "CRITIC", "attempt": 1, "max_attempts": 3}
    client = _Client(tasks=[task_row])
    client.fetch_all = lambda sql, params=(), **kw: (  # type: ignore[assignment]
        [task_row] if "swarm_tasks" in sql and "SELECT node_key" in sql
        else ([{"agent_id": "a1"}] if "swarm_agents" in sql else [])
    )
    events = _Events()
    orchestrator = _orchestrator(client, events)
    orchestrator._update_task_status = lambda *a, **kw: None  # type: ignore[assignment]
    orchestrator._unlock_ready = lambda *a, **kw: None  # type: ignore[assignment]
    orchestrator._maybe_finish_run = lambda *a, **kw: False  # type: ignore[assignment]

    orchestrator.finish_task(
        tenant_id="t1",
        run_id="r1",
        task_id="task-1",
        status="SUCCEEDED",
        tokens_used=77,
        tool_calls_used=2,
        cost_used=0.12,
    )
    assert client.sql_with("UPDATE dg_system.swarm_agents SET tokens_used")
    assert client.sql_with("UPDATE dg_system.swarm_runs SET tokens_used")
    assert "DONE" in [p[0] for sql, p in client.sql_with("UPDATE dg_system.swarm_agents SET status")]


# --------------------------------------------------------------------------
# G03 / HB-05：Pause 可恢复、Kill 不可逆
# --------------------------------------------------------------------------
def test_hb05_pause_raises_paused_and_keeps_task_resumable() -> None:
    from core.agent.loop import AgentLoop, _StopLoop

    saved: list[tuple[str, dict[str, Any]]] = []
    emitted: list[Any] = []

    class _Svc:
        def save_checkpoint(self, task_id, payload):
            saved.append((task_id, payload))

    loop = AgentLoop.__new__(AgentLoop)
    loop._pause_check = lambda: True  # type: ignore[attr-defined]
    loop._stop_requested = lambda: False  # type: ignore[attr-defined]
    loop._service = _Svc()  # type: ignore[attr-defined]
    loop._emit = lambda task, kind, payload: emitted.append((kind, payload))  # type: ignore[assignment]

    task = type("T", (), {"task_id": "t1", "status": type("S", (), {"value": "OBSERVING"})()})()

    with pytest.raises(_StopLoop) as paused:
        loop._check_swarm_control(task)
    assert paused.value.stop_reason == "paused"
    assert saved and saved[0][1]["resumable"] is True
    assert emitted and emitted[0][1]["reason"] == "swarm_pause_requested"


def test_hb05_kill_wins_over_pause_at_step_boundary() -> None:
    from core.agent.loop import AgentLoop, _StopLoop

    loop = AgentLoop.__new__(AgentLoop)
    loop._pause_check = lambda: True  # type: ignore[attr-defined]
    loop._stop_requested = lambda: True  # type: ignore[attr-defined]
    task = type("T", (), {"task_id": "t1", "status": type("S", (), {"value": "OBSERVING"})()})()

    with pytest.raises(_StopLoop) as stopped:
        loop._check_swarm_control(task)
    assert stopped.value.stop_reason == "cancelled"


def test_g03_kill_cascades_tasks_agents_leases_and_system_tasks() -> None:
    client = _Client(
        run={
            "run_id": "r1",
            "status": "RUNNING",
            "kill_requested": 0,
            "budget_json": {},
            "trigger_payload": {},
            "summary_json": {},
            "metrics_json": None,
            "tenant_id": "t1",
        }
    )
    task_calls: list[list[dict[str, Any]]] = [
        [
            {"swarm_task_id": "task-p", "node_key": "critic:root", "status": "PENDING"},
            {"swarm_task_id": "task-r", "node_key": "verifier:root", "status": "READY"},
        ],
        [],  # 无"RUNNING 且无活跃租约"的孤儿任务
    ]
    original_fetch = client.fetch_all

    def fetch_all(sql, params=(), **kwargs):
        if "swarm_tasks" in sql and "status IN" in sql:
            return task_calls.pop(0) if task_calls else []
        if "LEFT JOIN dg_system.swarm_leases" in sql:
            return []
        if "FROM dg_system.swarm_agents" in sql:
            return [{"agent_id": "a1"}, {"agent_id": "a2"}]
        return original_fetch(sql, params, **kwargs)

    client.fetch_all = fetch_all  # type: ignore[assignment]

    class _Leases:
        def __init__(self) -> None:
            self.revoked: list[tuple[str, str]] = []

        def revoke_for_run(self, *, tenant_id: str, run_id: str) -> int:
            self.revoked.append((tenant_id, run_id))
            return 2

    leases = _Leases()
    events = _Events()
    orchestrator = _orchestrator(client, events, leases=leases)

    run = orchestrator.kill(
        principal=Principal(user_id="u1", tenant_id="t1", roles=(Role.OPERATOR,)),
        run_id="r1",
        reason="test-kill",
    )
    assert run["status"] == "KILLED"
    assert leases.revoked == [("t1", "r1")]
    assert client.sql_with("cancel_requested = 1")
    task_update = client.sql_with("SET status = 'CANCELLED'")
    assert task_update and set(task_update[0][1][3:]) == {"task-p", "task-r"}
    agent_update = client.sql_with("UPDATE dg_system.swarm_agents SET status = 'KILLED'")
    assert agent_update, client.executed
    assert set(agent_update[0][1][3:]) == {"a1", "a2"}
    killed_event = [e for e in events.appended if e["type"] == "run.killed"][-1]
    assert killed_event["payload"]["revoked_leases"] == 2
    assert killed_event["payload"]["cancelled_tasks"] == 2


# --------------------------------------------------------------------------
# G22：系统 Principal 与外部路径的权限边界
# --------------------------------------------------------------------------
def test_g22_viewer_cannot_start_run() -> None:
    orchestrator = _orchestrator(_Client(), _Events())
    with pytest.raises(ForbiddenError):
        orchestrator._authorize_start_run(_viewer(), system_scheduler=False)


def test_g22_system_principal_cannot_be_used_from_external_path() -> None:
    orchestrator = _orchestrator(_Client(), _Events())
    with pytest.raises(ForbiddenError):
        orchestrator._authorize_start_run(_scheduler_principal(), system_scheduler=False)


def test_g22_system_scheduler_path_requires_exact_identity() -> None:
    orchestrator = _orchestrator(_Client(), _Events())
    orchestrator._authorize_start_run(_scheduler_principal(), system_scheduler=True)

    impostor = Principal(
        user_id="u_operator",
        tenant_id="t1",
        roles=(Role.SERVICE_WORKER,),
    )
    with pytest.raises(ForbiddenError):
        orchestrator._authorize_start_run(impostor, system_scheduler=True)


def test_g22_operator_with_swarm_run_is_allowed() -> None:
    orchestrator = _orchestrator(_Client(), _Events())
    orchestrator._authorize_start_run(
        Principal(user_id="u_op", tenant_id="t1", roles=(Role.OPERATOR,)),
        system_scheduler=False,
    )


# --------------------------------------------------------------------------
# G08 / HB-02：跨租户消费 + 异常必落 FAILED
# --------------------------------------------------------------------------
def _lease(task_id: str = "task-1", tenant_id: str = "tenant_a") -> LeaseHandle:
    return LeaseHandle(
        lease_id="lease-1",
        tenant_id=tenant_id,
        run_id="run-1",
        task_id=task_id,
        agent_id="agent-1",
        worker_id="worker:db_specialist",
        fencing_token=1,
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=30),
    )


def _worker(client, runtime, orchestrator, leases):
    from workers.swarmd import ReasoningWorkerLoop

    settings = type("S", (), {"default_tenant_id": "tenant_a"})()
    loop = ReasoningWorkerLoop.__new__(ReasoningWorkerLoop)
    loop._settings = settings  # type: ignore[attr-defined]
    loop._worker_id = "worker-test"  # type: ignore[attr-defined]
    loop._client = client  # type: ignore[attr-defined]
    loop._runtime = runtime  # type: ignore[attr-defined]
    loop._orchestrator = orchestrator  # type: ignore[attr-defined]
    loop._leases = leases  # type: ignore[attr-defined]
    # 该文件只验证专家角色走 AgentRuntime，因此显式清空角色处理器表；
    # 角色分发本身由 test_swarm_resident.py 与 Wave2 集成用例覆盖。
    loop._handler_map = {}  # type: ignore[attr-defined]
    import threading

    loop._stop = threading.Event()  # type: ignore[attr-defined]
    return loop


class _LeaseManager:
    def __init__(self) -> None:
        self.released: list[LeaseHandle] = []
        self.heartbeats = 0

    def get_active(self, *, tenant_id: str, task_id: str) -> LeaseHandle:
        return _lease(task_id=task_id, tenant_id=tenant_id)

    def renew(self, lease: LeaseHandle, *, ttl_s: float = 30.0) -> LeaseHandle:
        self.heartbeats += 1
        return lease

    def release(self, lease: LeaseHandle) -> None:
        self.released.append(lease)


class _OrchSpy:
    def __init__(self) -> None:
        self.finished: list[dict[str, Any]] = []

    def finish_task(self, **kwargs: Any) -> None:
        self.finished.append(kwargs)


def test_g08_worker_consumes_all_active_tenants_without_default_filter() -> None:
    rows = [
        {"swarm_task_id": "t-a", "tenant_id": "tenant_a", "run_id": "run-a",
         "node_key": "specialist:db:a", "role": "DB_SPECIALIST", "input_json": "{}",
         "linked_task_id": "lk-a", "agent_id": "ag-a", "lease_id": "l-a",
         "fencing_token": 1, "expires_at": None},
        {"swarm_task_id": "t-b", "tenant_id": "tenant_b", "run_id": "run-b",
         "node_key": "specialist:db:b", "role": "DB_SPECIALIST", "input_json": None,
         "linked_task_id": "lk-b", "agent_id": "ag-b", "lease_id": "l-b",
         "fencing_token": 2, "expires_at": None},
    ]
    client = _Client()
    seen: list[str] = []

    def fetch_all(sql, params=(), **kwargs):
        client.last_sql = sql
        client.last_params = params
        return rows

    client.fetch_all = fetch_all  # type: ignore[assignment]
    client.execute = lambda sql, params=(): 1  # type: ignore[assignment]

    class _Runtime:
        def run_task(self, *, tenant_id, run_id, agent_id, task, lease, lease_lost=None):
            seen.append(tenant_id)
            return AgentOutcome(status="SUCCEEDED", summary="ok", tokens_used=5)

    orchestrator = _OrchSpy()
    leases = _LeaseManager()
    loop = _worker(client, _Runtime(), orchestrator, leases)

    assert loop.run_once() == 2
    assert seen == ["tenant_a", "tenant_b"]
    assert "t.tenant_id = %s" not in client.last_sql
    assert client.last_params == (loop._BATCH,)
    assert len(orchestrator.finished) == 2
    assert {item["tenant_id"] for item in orchestrator.finished} == {
        "tenant_a",
        "tenant_b",
    }


def test_hb02_worker_exception_finishes_task_failed() -> None:
    rows = [
        {"swarm_task_id": "t-a", "tenant_id": "tenant_a", "run_id": "run-a",
         "node_key": "specialist:db:a", "role": "DB_SPECIALIST", "input_json": "{}",
         "linked_task_id": "lk-a", "agent_id": "ag-a", "lease_id": "l-a",
         "fencing_token": 1, "expires_at": None},
    ]
    client = _Client()
    client.fetch_all = lambda sql, params=(), **kw: rows  # type: ignore[assignment]
    client.execute = lambda sql, params=(): 1  # type: ignore[assignment]

    class _Runtime:
        def run_task(self, **kwargs):
            raise RuntimeError("model exploded")

    orchestrator = _OrchSpy()
    leases = _LeaseManager()
    loop = _worker(client, _Runtime(), orchestrator, leases)

    assert loop.run_once() == 0
    assert orchestrator.finished, "异常路径必须调用 finish_task，不能只 release 租约"
    assert orchestrator.finished[0]["status"] == "FAILED"
    assert orchestrator.finished[0]["error_code"] == "SWARM_RUNTIME_ERROR"
    assert leases.released, "租约仍必须释放"


def test_g03_worker_maps_waiting_outcome_to_waiting_task_status() -> None:
    rows = [
        {"swarm_task_id": "t-a", "tenant_id": "tenant_a", "run_id": "run-a",
         "node_key": "specialist:db:a", "role": "DB_SPECIALIST", "input_json": "{}",
         "linked_task_id": "lk-a", "agent_id": "ag-a", "lease_id": "l-a",
         "fencing_token": 1, "expires_at": None},
    ]
    client = _Client()
    client.fetch_all = lambda sql, params=(), **kw: rows  # type: ignore[assignment]
    client.execute = lambda sql, params=(): 1  # type: ignore[assignment]

    class _Runtime:
        def run_task(self, **kwargs):
            return AgentOutcome(status="WAITING", summary="paused")

    orchestrator = _OrchSpy()
    loop = _worker(client, _Runtime(), orchestrator, _LeaseManager())

    assert loop.run_once() == 1
    assert orchestrator.finished[0]["status"] == "WAITING"


# --------------------------------------------------------------------------
# HB-03：常驻状态 JSON 解码
# --------------------------------------------------------------------------
def test_hb03_resident_status_decodes_json_string_summary() -> None:
    from core.swarm.projector import SwarmProjector

    projector = SwarmProjector.__new__(SwarmProjector)

    class _Client2:
        def fetch_all(self, sql, params=(), **kwargs):
            return [
                {"role_id": "SENTINEL", "health_status": "HEALTHY",
                 "last_patrol_at": None, "watched_assets": 3, "active_incidents": 0,
                 "summary_json": '{"seeded": true, "note": "ok"}'},
                {"role_id": "TRIAGE", "health_status": "DEGRADED",
                 "last_patrol_at": None, "watched_assets": 0, "active_incidents": 1,
                 "summary_json": b'{"seeded": true}'},
            ]

    projector._client = _Client2()  # type: ignore[attr-defined]
    rows = projector.resident_status(tenant_id="t1")
    assert rows[0].summary == {"seeded": True, "note": "ok"}
    assert rows[1].summary == {"seeded": True}


# --------------------------------------------------------------------------
# HB-04：限流覆盖 /swarm、SSE 配额、日报 UTC
# --------------------------------------------------------------------------
def test_hb04_swarm_paths_are_rate_limited_except_sse_stream() -> None:
    from apps.api.main import _is_rate_limited_path

    assert _is_rate_limited_path("/v1/swarm/missions") is True
    assert _is_rate_limited_path("/v1/swarm/runs/r1/kill") is True
    assert _is_rate_limited_path("/v1/swarm/runs/r1/stream") is False
    assert _is_rate_limited_path("/healthz") is False


def test_hb04_sse_limit_reads_tenant_quota() -> None:
    from apps.api.routes.swarm import _sse_connection_limit

    class _Client3:
        def fetch_all(self, sql, params=(), **kwargs):
            return [{"max_sse_connections": 2}]

    assert _sse_connection_limit(_Client3(), "t1") == 2  # type: ignore[arg-type]
    assert _sse_connection_limit(_Client(), "t1") == 10  # type: ignore[arg-type]


def test_hb04_daily_report_defaults_to_utc_day() -> None:
    from apps.api.routes.swarm import daily_report
    from core.swarm.models import db_now

    class _Client4:
        def fetch_all(self, sql, params=(), **kwargs):
            return []

    report = daily_report(
        day=None,
        principal=Principal(user_id="u1", tenant_id="t1", roles=(Role.VIEWER,)),
        client=_Client4(),  # type: ignore[arg-type]
    )
    assert report["day"] == db_now().date().isoformat()
    assert report["generated_at"] == db_now().date().isoformat()


# --------------------------------------------------------------------------
# G07：日报成本口径（当日总和，不是平均值）
# --------------------------------------------------------------------------
def test_g07_metrics_aggregator_uses_daily_sum_not_average() -> None:
    from core.swarm.scheduler import MetricsAggregator

    executed: list[tuple[str, tuple[Any, ...]]] = []

    class _Client5:
        def fetch_all(self, sql, params=(), **kwargs):
            return [
                {"tenant_id": "t1", "runs_total": 3, "tokens_total": 900,
                 "cost_sum": 0.6, "cost_rows": 2, "avg_seconds": 10},
            ]

        def execute(self, sql, params=()):
            executed.append((sql, params))
            return 1

    MetricsAggregator(_Client5()).tick()  # type: ignore[arg-type]
    assert executed
    cost_param = executed[0][1][5]
    assert cost_param == pytest.approx(0.6), f"应为当日总和 0.6，实际 {cost_param}"
