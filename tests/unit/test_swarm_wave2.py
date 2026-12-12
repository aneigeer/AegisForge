"""Wave 2 专项单测：G04（重试/死信/补偿发起）与 G15（R2 门禁）。

只测纯判定与"写了什么"的代码路径，不依赖真实 MySQL。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from core.errors import PolicyDeniedError, StateConflictError
from core.security.models import Principal
from core.security.roles import Role
from core.swarm.change import (
    SwarmChangeService,
    blast_radius_allows,
    change_window_allows,
    error_budget_allows,
)
from core.swarm.orchestrator import (
    RETRYABLE_ERROR_CODES,
    SwarmOrchestrator,
    retry_decision,
)


class _Events:
    def __init__(self) -> None:
        self.appended: list[dict[str, Any]] = []

    def append(self, **kwargs: Any) -> dict[str, Any]:
        self.appended.append(kwargs)
        return kwargs

    def types(self) -> list[str]:
        return [str(item["type"]) for item in self.appended]


class _TaskOrchClient:
    """有状态的编排器 Fake：跟踪任务状态，回答 _update_task_status/_unlock_ready 的查询。"""

    def __init__(self, *, role: str, attempt: int, max_attempts: int) -> None:
        self.role = role
        self.attempt = attempt
        self.max_attempts = max_attempts
        self.status = "RUNNING"
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
        if "attempt, max_attempts" in sql:
            return [
                {
                    "node_key": "specialist:database:a1:0",
                    "role": self.role,
                    "attempt": self.attempt,
                    "max_attempts": self.max_attempts,
                }
            ]
        if "SELECT swarm_task_id, status FROM" in sql:
            return [{"swarm_task_id": "task-1", "status": self.status}]
        if "SELECT agent_id FROM" in sql:
            return []
        if "FROM dg_system.swarm_agents" in sql:
            return [{"n": 0}]
        return []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        self.executed.append((sql, params))
        if "SET status = %s" in sql and params:
            self.status = str(params[0])
        return 1

    def updates(self) -> list[tuple[str, tuple[Any, ...]]]:
        return [(sql, params) for sql, params in self.executed if sql.startswith("UPDATE")]

    def task_status_updates(self) -> list[tuple[str, tuple[Any, ...]]]:
        """只看 swarm_tasks 的状态更新（Agent 行也有 SET status，不能混算）。"""
        return [
            (sql, params)
            for sql, params in self.executed
            if sql.startswith("UPDATE dg_system.swarm_tasks SET status = %s")
        ]


def _orchestrator(client: _TaskOrchClient, events: _Events) -> SwarmOrchestrator:
    orchestrator = SwarmOrchestrator.__new__(SwarmOrchestrator)
    orchestrator._client = client  # type: ignore[attr-defined]
    orchestrator.events = events  # type: ignore[attr-defined]
    return orchestrator


# --------------------------------------------------------------------------
# G04：重试判定
# --------------------------------------------------------------------------
def test_g04_retry_decision_matrix() -> None:
    assert retry_decision(
        role="DB_SPECIALIST", attempt=1, max_attempts=3, error_code="MODEL_TIMEOUT"
    ) == (True, 5)
    assert retry_decision(
        role="DB_SPECIALIST", attempt=2, max_attempts=3, error_code="DB_UNAVAILABLE"
    ) == (True, 10)
    # 次数耗尽
    assert retry_decision(
        role="DB_SPECIALIST", attempt=3, max_attempts=3, error_code="MODEL_TIMEOUT"
    ) == (False, 0)
    # 写操作严禁自动重试
    assert retry_decision(
        role="FIXER", attempt=1, max_attempts=3, error_code="SWARM_RUNTIME_ERROR"
    ) == (False, 0)
    # 不可重试错误
    assert retry_decision(
        role="CRITIC", attempt=1, max_attempts=3, error_code="POLICY_DENIED"
    ) == (False, 0)
    assert "SWARM_RUNTIME_ERROR" in RETRYABLE_ERROR_CODES


def test_g04_transient_failure_is_requeued_with_backoff() -> None:
    client = _TaskOrchClient(role="DB_SPECIALIST", attempt=1, max_attempts=3)
    events = _Events()
    orchestrator = _orchestrator(client, events)

    orchestrator.finish_task(
        tenant_id="t1",
        run_id="r1",
        task_id="task-1",
        status="FAILED",
        error_code="MODEL_TIMEOUT",
        error_message="模型超时",
    )

    updates = client.task_status_updates()
    statuses = [params[0] for sql, params in updates]
    assert statuses == ["FAILED", "READY"], statuses
    ready_params = [params for sql, params in updates if params and params[0] == "READY"][0]
    assert 2 in ready_params, "attempt 必须递增到 2"
    assert any(isinstance(item, datetime) for item in ready_params), "必须写 retry_after"
    assert "task.retry_scheduled" in events.types()
    assert "task.dlq" not in events.types()


def test_g04_retry_exhausted_goes_to_dlq() -> None:
    client = _TaskOrchClient(role="CRITIC", attempt=3, max_attempts=3)
    events = _Events()
    orchestrator = _orchestrator(client, events)

    orchestrator.finish_task(
        tenant_id="t1",
        run_id="r1",
        task_id="task-1",
        status="FAILED",
        error_code="MODEL_TIMEOUT",
    )
    updates = client.task_status_updates()
    assert [params[0] for sql, params in updates] == ["FAILED"]
    dlq = [sql for sql, _ in updates if "dlq_reason" in sql]
    assert dlq, "达到 max_attempts 必须记录 dlq_reason"
    assert "task.dlq" in events.types()


def test_g04_fixer_unknown_outcome_needs_reconciliation_not_retry() -> None:
    client = _TaskOrchClient(role="FIXER", attempt=1, max_attempts=3)
    events = _Events()
    orchestrator = _orchestrator(client, events)

    orchestrator.finish_task(
        tenant_id="t1",
        run_id="r1",
        task_id="task-1",
        status="FAILED",
        error_code="UNKNOWN_OUTCOME",
    )
    statuses = [params[0] for sql, params in client.task_status_updates()]
    assert statuses == ["NEEDS_RECONCILIATION"], statuses
    assert "task.retry_scheduled" not in events.types()


# --------------------------------------------------------------------------
# G15：R2 门禁纯函数
# --------------------------------------------------------------------------
def test_g15_change_window_cross_midnight_and_invalid_tz() -> None:
    policy = {
        "change_window": {
            "days": ["tue"],
            "start": "23:00",
            "end": "01:00",
            "timezone": "UTC",
        }
    }
    # 周二 23:30 UTC -> 在窗口内
    inside = datetime(2026, 12, 8, 23, 30, tzinfo=timezone.utc)
    assert change_window_allows(policy, now=inside)[0] is True
    # 周二 12:00 UTC -> 窗口外
    outside = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    assert change_window_allows(policy, now=outside) == (False, "change_window_closed")
    # 时区非法 -> fail closed
    bad = {"change_window": {"timezone": "Mars/Olympus"}}
    assert change_window_allows(bad, now=inside)[0] is False
    # 未配置 -> 不限制
    assert change_window_allows({}, now=inside) == (True, "no_change_window")


def test_g15_blast_radius_defaults_and_overrides() -> None:
    assert blast_radius_allows(
        {}, estimated_rows=100, estimated_instances=1, estimated_lock_wait_ms=0
    )[0] is True
    assert blast_radius_allows(
        {}, estimated_rows=101, estimated_instances=1, estimated_lock_wait_ms=0
    )[0] is False
    assert blast_radius_allows(
        {}, estimated_rows=1, estimated_instances=2, estimated_lock_wait_ms=0
    )[0] is False
    assert blast_radius_allows(
        {}, estimated_rows=1, estimated_instances=1, estimated_lock_wait_ms=5_001
    )[0] is False
    assert blast_radius_allows(
        {"blast_radius": {"max_rows": 5000, "max_instances": 3,
                          "max_estimated_lock_wait_ms": 1000}},
        estimated_rows=4000,
        estimated_instances=3,
        estimated_lock_wait_ms=900,
    )[0] is True


def test_g15_error_budget_blocks_after_two_unhealthy_runs() -> None:
    assert error_budget_allows(0, 0)[0] is True
    assert error_budget_allows(1, 0)[0] is True
    assert error_budget_allows(2, 0) == (False, "error_budget_exhausted:2>=2")
    assert error_budget_allows(1, 1)[0] is False


# --------------------------------------------------------------------------
# G15：propose 前置门禁（窗口外必须直接拒绝，且不建立审批）
# --------------------------------------------------------------------------
class _FakeAudit:
    def emit_required(self, *args: Any, **kwargs: Any) -> None:
        return None


class _ProposeClient:
    def __init__(self, policy: dict[str, Any]) -> None:
        import json

        self.policy_json = json.dumps(policy, ensure_ascii=False)
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
        if "JOIN dg_system.swarm_missions" in sql:
            return [{"policy_json": self.policy_json, "scope_json": "{}"}]
        if "FROM dg_system.swarm_tasks" in sql:
            return [
                {
                    "swarm_task_id": "task-1",
                    "run_id": "run-1",
                    "node_key": "fixer:root",
                    "role": "FIXER",
                    "status": "READY",
                    "input_json": "{}",
                    "linked_task_id": None,
                }
            ]
        if "FROM dg_system.swarm_runs" in sql and "SUM(CASE" not in sql:
            return [{"status": "RUNNING"}]
        if "SUM(CASE WHEN status" in sql:
            return [{"failed": 0, "recon": 0}]
        return []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        self.executed.append((sql, params))
        return 1


def _change_service(client: Any, events: _Events) -> SwarmChangeService:
    service = SwarmChangeService(
        client=client,
        tasks=object(),  # type: ignore[arg-type]
        approvals=object(),  # type: ignore[arg-type]
        orchestrator=object(),  # type: ignore[arg-type]
        audit=_FakeAudit(),  # type: ignore[arg-type]
    )
    service._events = events  # type: ignore[attr-defined]
    return service


def test_g15_propose_denied_outside_change_window() -> None:
    closed = {
        "change_window": {
            "days": ["mon"],
            "start": "01:00",
            "end": "02:00",
            "timezone": "UTC",
        }
    }
    client = _ProposeClient(closed)
    events = _Events()
    service = _change_service(client, events)

    with pytest.raises(PolicyDeniedError) as denied:
        service.propose(
            principal=Principal(user_id="u1", tenant_id="t1", roles=(Role.OPERATOR,)),
            swarm_task_id="task-1",
            tool_name="mysql.kill_query",
            params={"id": 1},
        )
    assert denied.value.details["reason"] in (
        "change_window_closed",
        "change_window_day_closed",
    )
    assert "change.gate_denied" in events.types()
    assert not client.executed, "门禁拒绝后不得创建任何审批/任务"


def test_g15_propose_denied_when_error_budget_exhausted() -> None:
    client = _ProposeClient({})
    client.fetch_all = lambda sql, params=(), **kw: (  # type: ignore[assignment]
        [{"policy_json": "{}", "scope_json": "{}"}]
        if "JOIN dg_system.swarm_missions" in sql
        else (
            [{"swarm_task_id": "task-1", "run_id": "run-1", "node_key": "fixer:root",
              "role": "FIXER", "status": "READY", "input_json": "{}",
              "linked_task_id": None}]
            if "FROM dg_system.swarm_tasks" in sql
            else ([{"status": "RUNNING"}] if "FROM dg_system.swarm_runs" in sql and "SUM(CASE" not in sql
                  else ([{"failed": 2, "recon": 0}] if "SUM(CASE" in sql else []))
        )
    )
    events = _Events()
    service = _change_service(client, events)

    with pytest.raises(PolicyDeniedError) as denied:
        service.propose(
            principal=Principal(user_id="u1", tenant_id="t1", roles=(Role.OPERATOR,)),
            swarm_task_id="task-1",
            tool_name="mysql.kill_query",
            params={"id": 1},
        )
    assert denied.value.details["reason"].startswith("error_budget_exhausted")
    assert not client.executed


# --------------------------------------------------------------------------
# G04：补偿发起必须有原始审批
# --------------------------------------------------------------------------
def test_g04_request_compensation_requires_original_approval() -> None:
    client = _ProposeClient({})
    events = _Events()
    service = _change_service(client, events)

    with pytest.raises(StateConflictError) as conflict:
        service.request_compensation(
            principal=Principal(user_id="u1", tenant_id="t1", roles=(Role.OPERATOR,)),
            swarm_task_id="task-1",
            before="a",
            after="b",
        )
    assert conflict.value.details["reason"] == "COMPENSATION_ORIGINAL_MISSING"


# --------------------------------------------------------------------------
# G06：未知域必须显式失败，不得假装能诊断（四域已接入只读派发）
# --------------------------------------------------------------------------
def test_g06_unsupported_domain_fails_closed() -> None:
    from datetime import datetime, timedelta, timezone

    from core.swarm.lease import LeaseHandle
    from core.swarm.runtime import AgentRuntime

    class _C:
        def fetch_all(self, sql, params=(), **kwargs):
            return []

        def execute(self, sql, params=()):
            return 1

    class _L:
        def assert_active(self, lease):
            return None

    runtime = AgentRuntime.__new__(AgentRuntime)
    runtime._mode = "reasoning"  # type: ignore[attr-defined]
    runtime._client = _C()  # type: ignore[attr-defined]
    runtime._leases = _L()  # type: ignore[attr-defined]
    runtime._settings = type("S", (), {"agent_dispatch_timeout_s": 1.0})()  # type: ignore[attr-defined]

    lease = LeaseHandle(
        lease_id="l1",
        tenant_id="t1",
        run_id="r1",
        task_id="task-1",
        agent_id="a1",
        worker_id="w",
        fencing_token=1,
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=30),
    )
    outcome = runtime.run_task(
        tenant_id="t1",
        run_id="r1",
        agent_id="a1",
        task={
            "swarm_task_id": "task-1",
            "domain": "redis",
            "input": {"domain": "redis"},
            "linked_task_id": "lk-1",
        },
        lease=lease,
    )
    assert outcome.status == "FAILED"
    assert outcome.error_code == "SWARM_DOMAIN_UNAVAILABLE"
