"""G14：诊断结论→提案草案的规则层（纯函数，默认不动作）。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from core.security.models import Principal
from core.security.roles import Role
from core.swarm.change import SwarmChangeService, diagnosis_proposal_rule
from core.tasks.models import TaskStatus


def test_no_rule_means_no_action() -> None:
    assert diagnosis_proposal_rule({}, {"symptom": "cpu_high"}) is None
    assert diagnosis_proposal_rule({"diagnosis_proposal": {}}, {"symptom": "x"}) is None


def test_disabled_rule_means_no_action() -> None:
    policy = {"diagnosis_proposal": {"enabled": False, "tool_name": "mysql.kill_query"}}
    assert diagnosis_proposal_rule(policy, {"symptom": "cpu_high"}) is None


def test_symptom_must_match_when_configured() -> None:
    policy = {
        "diagnosis_proposal": {
            "enabled": True,
            "symptoms": ["lock_wait"],
            "tool_name": "mysql.kill_query",
        }
    }
    assert diagnosis_proposal_rule(policy, {"symptom": "cpu_high"}) is None
    assert diagnosis_proposal_rule(policy, {"symptom": "lock_wait"}) is not None


def test_matching_rule_returns_draft_without_creating_approval() -> None:
    policy = {
        "diagnosis_proposal": {
            "enabled": True,
            "tool_name": "mysql.kill_query",
            "params": {"max_affected_rows": 1},
        }
    }
    draft = diagnosis_proposal_rule(policy, {"code": "lock_wait"})
    assert draft == {
        "tool_name": "mysql.kill_query",
        "params": {"max_affected_rows": 1},
    }


def test_missing_tool_name_is_rejected() -> None:
    policy = {"diagnosis_proposal": {"enabled": True, "symptoms": []}}
    assert diagnosis_proposal_rule(policy, {"symptom": "x"}) is None


def test_params_default_to_empty_mapping() -> None:
    policy = {"diagnosis_proposal": {"enabled": True, "tool_name": "mysql.explain"}}
    draft = diagnosis_proposal_rule(policy, {"symptom": "slow_query"})
    assert draft == {"tool_name": "mysql.explain", "params": {}}

# --------------------------------------------------------------------------
# G14：显式触发点只创建待审批单，未批准前停留在 WAITING_APPROVAL
# --------------------------------------------------------------------------

class _Events:
    def __init__(self) -> None:
        self.appended: list[dict[str, Any]] = []

    def append(self, **kwargs: Any) -> dict[str, Any]:
        self.appended.append(kwargs)
        return kwargs


class _Client:
    def __init__(self, policy: dict[str, Any], input_json: dict[str, Any] | None = None):
        self.policy = policy
        self.input_json = input_json or {}
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
        if "SUM(CASE" in sql:
            return [{"failed": 0, "recon": 0}]
        if "JOIN dg_system.swarm_missions" in sql:
            return [
                {
                    "policy_json": json.dumps(self.policy),
                    "scope_json": "{}",
                }
            ]
        if sql.strip().startswith("SELECT input_json FROM"):
            return [{"input_json": json.dumps(self.input_json)}]
        if "SELECT swarm_task_id, run_id, node_key" in sql:
            return [
                {
                    "swarm_task_id": "t-fixer",
                    "run_id": "r1",
                    "node_key": "fixer:root",
                    "role": "FIXER",
                    "status": "READY",
                    "input_json": json.dumps(self.input_json),
                    "linked_task_id": None,
                }
            ]
        if "SELECT status FROM dg_system.swarm_runs" in sql:
            return [{"status": "RUNNING"}]
        return []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        self.executed.append((sql, tuple(params)))
        return 1


class _Task:
    def __init__(self, status: TaskStatus) -> None:
        self.status = status


class _Tasks:
    def __init__(self) -> None:
        self.status = TaskStatus.PENDING
        self.created: list[dict[str, Any]] = []
        self.steps: list[dict[str, Any]] = []

    def create_task(self, *args: Any, **kwargs: Any):
        self.created.append(kwargs)
        return type("Linked", (), {"task_id": "dg-linked-1"})()

    def get_task(self, task_id: str, tenant_id: str | None = None) -> _Task:
        return _Task(self.status)

    def transition(self, task_id: str, target: TaskStatus, **kwargs: Any) -> _Task:
        self.status = target
        return _Task(self.status)

    def add_step(self, *args: Any, **kwargs: Any):
        self.steps.append(kwargs)
        return type("Step", (), {"step_id": "step-1"})()


class _Approvals:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.approved: list[str] = []

    def create(self, **kwargs: Any):
        self.created.append(kwargs)
        return type(
            "Detail",
            (),
            {
                "approval_id": "apr-1",
                "status": type("S", (), {"value": "PENDING"})(),
                "expires_at": datetime.now(timezone.utc) + timedelta(minutes=10),
            },
        )()

    def approve(self, approval_id: str, **kwargs: Any) -> None:
        self.approved.append(approval_id)


class _Orchestrator:
    def __init__(self) -> None:
        self.attached: list[dict[str, Any]] = []
        self.linked: list[dict[str, Any]] = []

    def attach_fixer_task(self, **kwargs: Any) -> str:
        self.attached.append(kwargs)
        return "t-fixer"

    def link_task(self, **kwargs: Any) -> None:
        self.linked.append(kwargs)


def _service(policy: dict[str, Any], input_json: dict[str, Any] | None = None):
    client = _Client(policy, input_json)
    tasks = _Tasks()
    approvals = _Approvals()
    orchestrator = _Orchestrator()
    service = SwarmChangeService(
        client=client,  # type: ignore[arg-type]
        tasks=tasks,  # type: ignore[arg-type]
        approvals=approvals,  # type: ignore[arg-type]
        orchestrator=orchestrator,  # type: ignore[arg-type]
        auto_approve_enabled=True,
    )
    service._events = _Events()  # type: ignore[attr-defined]
    return service, tasks, approvals, orchestrator


def _operator() -> Principal:
    return Principal(user_id="u-op", tenant_id="t1", roles=(Role.OPERATOR,))


def _enabled_policy() -> dict[str, Any]:
    return {
        "diagnosis_proposal": {
            "enabled": True,
            "symptoms": ["lock_wait"],
            "tool_name": "mysql.kill_query",
            "params": {"max_affected_rows": 1, "auto_approve": True},
        }
    }


def test_g14_trigger_creates_pending_approval_and_stays_waiting() -> None:
    service, tasks, approvals, orchestrator = _service(_enabled_policy())

    result = service.trigger_from_diagnosis(
        principal=_operator(),
        run_id="r1",
        diagnosis={"symptom": "lock_wait"},
    )

    assert result is not None
    assert result["triggered"] is True
    assert result["approval_id"] == "apr-1"
    assert tasks.status is TaskStatus.WAITING_APPROVAL
    assert len(approvals.created) == 1
    assert approvals.approved == []
    assert "auto_approve" not in approvals.created[0]["params"]
    assert orchestrator.attached[0]["proposal"]["source"] == "diagnosis_proposal"
    assert orchestrator.attached[0]["proposal"]["tool_name"] == "mysql.kill_query"


def test_g14_trigger_is_noop_when_rule_absent_or_mismatched() -> None:
    for policy, diagnosis in (
        ({}, {"symptom": "lock_wait"}),
        (
            {
                "diagnosis_proposal": {
                    "enabled": True,
                    "symptoms": ["deadlock"],
                    "tool_name": "mysql.kill_query",
                }
            },
            {"symptom": "lock_wait"},
        ),
    ):
        service, tasks, approvals, orchestrator = _service(policy)
        assert (
            service.trigger_from_diagnosis(
                principal=_operator(), run_id="r1", diagnosis=diagnosis
            )
            is None
        )
        assert orchestrator.attached == []
        assert approvals.created == []
        assert tasks.status is TaskStatus.PENDING


def test_g14_trigger_is_idempotent_when_approval_already_exists() -> None:
    service, tasks, approvals, orchestrator = _service(
        _enabled_policy(), input_json={"approval_id": "apr-existing"}
    )

    result = service.trigger_from_diagnosis(
        principal=_operator(),
        run_id="r1",
        diagnosis={"symptom": "lock_wait"},
    )

    assert result == {
        "triggered": True,
        "approval_id": "apr-existing",
        "swarm_task_id": "t-fixer",
        "status": "EXISTING",
    }
    assert approvals.created == []
    assert tasks.status is TaskStatus.PENDING


def test_g14_diagnosis_propose_route_enforces_run_and_returns_no_action(
    monkeypatch,
) -> None:
    from fastapi.testclient import TestClient

    from apps.api.deps import (
        get_approval_service,
        get_control_client,
        get_principal,
        get_task_service,
    )
    from apps.api.main import create_app
    from core.config import get_settings

    monkeypatch.setenv("DG_RO_DSN", "mysql://dg_ro:p@127.0.0.1:3306/dg_lab")
    monkeypatch.setenv("DG_RW_DSN", "mysql://dg_rw:p@127.0.0.1:3306/dg_lab")
    monkeypatch.setenv("DG_RECOVER_ON_STARTUP", "false")
    monkeypatch.setenv("DG_AUTH_MODE", "dev_local")
    get_settings.cache_clear()

    class _RouteClient(_Client):
        def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
            if "SELECT * FROM dg_system.swarm_runs" in sql:
                if params == ("t1", "missing"):
                    return []
                return [
                    {
                        "run_id": "r1",
                        "mission_id": "m1",
                        "tenant_id": "t1",
                        "status": "RUNNING",
                        "budget_json": "{}",
                        "trigger_payload": "{}",
                        "summary_json": "{}",
                        "metrics_json": None,
                    }
                ]
            return super().fetch_all(sql, params, **kwargs)

    try:
        app = create_app()
        fake_client = _RouteClient({})
        app.dependency_overrides[get_principal] = _operator
        app.dependency_overrides[get_control_client] = lambda: fake_client
        app.dependency_overrides[get_task_service] = lambda: _Tasks()
        app.dependency_overrides[get_approval_service] = lambda: _Approvals()

        client = TestClient(app)
        miss = client.post(
            "/v1/swarm/runs/missing/diagnosis-propose",
            json={"diagnosis": {"symptom": "lock_wait"}},
        )
        assert miss.status_code == 404, miss.text

        noop = client.post(
            "/v1/swarm/runs/r1/diagnosis-propose",
            json={"diagnosis": {"symptom": "lock_wait"}},
        )
        assert noop.status_code == 200, noop.text
        assert noop.json() == {
            "triggered": False,
            "run_id": "r1",
            "status": "NO_ACTION",
        }
    finally:
        get_settings.cache_clear()
