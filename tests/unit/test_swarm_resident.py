"""Wave 2 / G14 + G05 专项单测：角色处理器、CRITIC 红队、VERIFIER 最差法、REPORTER/LIBRARIAN。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from core.swarm.lease import LeaseHandle
from core.swarm.resident_agents import (
    CRITIC_MAX_ATTEMPTS,
    CriticHandler,
    LibrarianHandler,
    ReporterHandler,
    RoleContext,
    TriageHandler,
    VerifierHandler,
    build_role_handlers,
)


class _Board:
    def __init__(self, initial: dict[str, dict[str, Any]] | None = None) -> None:
        self.store: dict[str, dict[str, Any]] = dict(initial or {})

    def put(
        self,
        *,
        tenant_id: str,
        run_id: str,
        key: str,
        value: dict[str, Any],
        expected_version: int | None,
        fencing_token: int,
        updated_by: str,
    ) -> dict[str, Any]:
        self.store[key] = dict(value)
        return {"key": key, "version": 1}

    def get(self, *, tenant_id: str, run_id: str, key: str):
        if key not in self.store:
            return None
        return {"key": key, "value": dict(self.store[key])}

    def list_prefix(self, *, tenant_id: str, run_id: str, prefix: str, limit: int = 200):
        return [
            {"key": key, "value": dict(value)}
            for key, value in self.store.items()
            if key.startswith(prefix)
        ]


class _Bus:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send(self, **kwargs: Any) -> str:
        self.sent.append(kwargs)
        return "msg-1"


class _Events:
    def __init__(self) -> None:
        self.appended: list[dict[str, Any]] = []

    def append(self, **kwargs: Any) -> dict[str, Any]:
        self.appended.append(kwargs)
        return kwargs

    def types(self) -> list[str]:
        return [str(item["type"]) for item in self.appended]


class _Client:
    def __init__(self, *, specialist_agent: str | None = "agent-spec") -> None:
        self._specialist = specialist_agent
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
        if "role LIKE" in sql:
            return [{"agent_id": self._specialist}] if self._specialist else []
        return []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        self.executed.append((sql, params))
        return 1


class _Orchestrator:
    def __init__(self) -> None:
        self.escalated: list[dict[str, Any]] = []
        self.attached: list[dict[str, Any]] = []

    def escalate_run(self, **kwargs: Any) -> dict[str, Any]:
        self.escalated.append(kwargs)
        return {}

    def attach_fixer_task(self, **kwargs: Any) -> str:
        self.attached.append(kwargs)
        return "task-fixer"


def _ctx(
    board: _Board,
    *,
    role: str,
    payload: dict[str, Any] | None = None,
    client: _Client | None = None,
    events: _Events | None = None,
    orchestrator: _Orchestrator | None = None,
) -> RoleContext:
    lease = LeaseHandle(
        lease_id="lease-1",
        tenant_id="t1",
        run_id="r1",
        task_id="task-1",
        agent_id="agent-1",
        worker_id="worker-test",
        fencing_token=7,
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=30),
    )
    return RoleContext(
        tenant_id="t1",
        run_id="r1",
        role=role,
        agent_id="agent-1",
        task={"swarm_task_id": "task-1", "input": payload or {}},
        lease=lease,
        client=client or _Client(),
        board=board,  # type: ignore[arg-type]
        bus=_Bus(),  # type: ignore[arg-type]
        events=events or _Events(),
        orchestrator=orchestrator or _Orchestrator(),
    )


def test_role_handlers_cover_all_resident_roles() -> None:
    handlers = build_role_handlers()
    assert set(handlers) == {"TRIAGE", "CRITIC", "VERIFIER", "REPORTER", "LIBRARIAN"}
    assert handlers["TRIAGE"].role == "TRIAGE"


# --------------------------------------------------------------------------
# TRIAGE
# --------------------------------------------------------------------------
def test_triage_writes_structured_tickets_with_rule_severity() -> None:
    board = _Board()
    ctx = _ctx(board, role="TRIAGE", payload={"symptom": "lock_wait", "asset_id": "a1"})
    outcome = TriageHandler().run(ctx)

    assert outcome.status == "SUCCEEDED"
    tickets = board.store["triage.tickets"]
    assert tickets["tickets"][0]["severity"] == "P1"
    assert tickets["tickets"][0]["asset_id"] == "a1"
    assert tickets["convergence_required"] is True


def test_triage_defaults_to_p3_for_unknown_symptom() -> None:
    board = _Board()
    ctx = _ctx(board, role="TRIAGE", payload={"symptom": "mystery"})
    TriageHandler().run(ctx)
    assert board.store["triage.tickets"]["tickets"][0]["severity"] == "P3"
    assert board.store["triage.tickets"]["convergence_required"] is False


# --------------------------------------------------------------------------
# CRITIC
# --------------------------------------------------------------------------
def test_critic_rejects_without_diagnosis_and_emits_challenge_edge() -> None:
    board = _Board()
    events = _Events()
    client = _Client()
    ctx = _ctx(board, role="CRITIC", client=client, events=events)
    outcome = CriticHandler().run(ctx)

    assert outcome.status == "FAILED"
    assert outcome.error_code == "SWARM_CRITIC_REJECTED"
    reject = board.store["verdict.reject"]
    assert "DIAGNOSIS_MISSING" in reject["reasons"]
    assert reject["attempts"] == 1
    assert any("challenge" in sql.lower() for sql, _ in client.executed)
    assert ctx.bus.sent and ctx.bus.sent[0]["kind"] == "CHALLENGE"
    assert "edge.created" in events.types()


def test_critic_escalates_after_max_attempts() -> None:
    board = _Board({"verdict.reject": {"reasons": ["X"], "attempts": CRITIC_MAX_ATTEMPTS - 1}})
    orch = _Orchestrator()
    ctx = _ctx(board, role="CRITIC", orchestrator=orch)
    outcome = CriticHandler().run(ctx)

    assert outcome.status == "NEEDS_RECONCILIATION"
    assert outcome.error_code == "SWARM_CRITIC_ESCALATED"
    assert orch.escalated and orch.escalated[0]["reason"] == "CRITIC_ATTEMPTS_EXCEEDED"


def test_critic_rejects_lock_wait_over_thirty_seconds() -> None:
    board = _Board(
        {
            "diagnosis.lock_wait": {"observed": True},
            "change.proposal": {
                "tool_name": "mysql.kill_query",
                "compensation": {"action": "mysql.kill_query"},
                "verification_plan": [{"assertion_id": "target_readback"}],
                "estimated_lock_wait_ms": 31_000,
            },
        }
    )
    ctx = _ctx(board, role="CRITIC")
    outcome = CriticHandler().run(ctx)
    assert outcome.status == "FAILED"
    assert "LOCK_WAIT_OVER_30S" in board.store["verdict.reject"]["reasons"]


def test_critic_passes_and_attaches_fixer_for_qualified_proposal() -> None:
    board = _Board(
        {
            "diagnosis.lock_wait": {"observed": True},
            "plan.policy": {
                "change_window": {
                    "days": ["tue"],
                    "start": "00:00",
                    "end": "23:59",
                    "timezone": "UTC",
                }
            },
            "change.proposal": {
                "tool_name": "mysql.kill_query",
                "compensation": {"action": "mysql.kill_query"},
                "verification_plan": [{"assertion_id": "target_readback"}],
                "estimated_lock_wait_ms": 1_000,
            },
        }
    )
    orch = _Orchestrator()
    ctx = _ctx(board, role="CRITIC", orchestrator=orch)
    outcome = CriticHandler().run(ctx)

    assert outcome.status == "SUCCEEDED", outcome
    assert "verdict.pass" in board.store
    assert orch.attached, "CRITIC 通过后必须动态挂载 fixer 任务"
    assert orch.attached[0]["proposal"]["tool_name"] == "mysql.kill_query"


def test_critic_attaches_fixer_via_g14_rule_when_no_change_proposal() -> None:
    board = _Board(
        {
            "diagnosis.sqli": {"symptom": "sql_injection", "severity": "P0"},
            "plan.policy": {
                "diagnosis_proposal": {
                    "enabled": True,
                    "symptoms": ["sql_injection"],
                    "tool_name": "mysql.kill_query",
                    "params": {"max_affected_rows": 1},
                }
            },
        }
    )
    orch = _Orchestrator()
    ctx = _ctx(board, role="CRITIC", orchestrator=orch)
    outcome = CriticHandler().run(ctx)

    assert outcome.status == "SUCCEEDED", outcome
    assert "G14_RULE_ATTACHED" in board.store["verdict.pass"]["decisions"]
    assert len(orch.attached) == 1
    assert orch.attached[0]["proposal"] == {
        "tool_name": "mysql.kill_query",
        "params": {"max_affected_rows": 1},
    }


def test_critic_g14_rule_does_not_attach_when_symptom_mismatched() -> None:
    board = _Board(
        {
            "diagnosis.cpu": {"symptom": "cpu_high"},
            "plan.policy": {
                "diagnosis_proposal": {
                    "enabled": True,
                    "symptoms": ["sql_injection"],
                    "tool_name": "mysql.kill_query",
                }
            },
        }
    )
    orch = _Orchestrator()
    ctx = _ctx(board, role="CRITIC", orchestrator=orch)
    outcome = CriticHandler().run(ctx)

    assert outcome.status == "SUCCEEDED", outcome
    assert "G14_RULE_ATTACHED" not in board.store["verdict.pass"]["decisions"]
    assert orch.attached == []


def test_critic_reads_g14_policy_from_task_input_fallback() -> None:
    board = _Board({"diagnosis.sqli": {"code": "sql_injection"}})
    orch = _Orchestrator()
    ctx = RoleContext(
        tenant_id="t1",
        run_id="r1",
        role="CRITIC",
        agent_id="a-critic",
        task={
            "swarm_task_id": "t-critic",
            "input": {
                "policy": {
                    "diagnosis_proposal": {
                        "enabled": True,
                        "tool_name": "mysql.explain",
                    }
                }
            },
        },
        lease=LeaseHandle(
            lease_id="l1",
            tenant_id="t1",
            run_id="r1",
            task_id="t-critic",
            agent_id="a-critic",
            worker_id="w",
            fencing_token=1,
            expires_at=datetime.now(timezone.utc).replace(tzinfo=None)
            + timedelta(seconds=30),
        ),
        board=board,  # type: ignore[arg-type]
        bus=_Bus(),  # type: ignore[arg-type]
        events=_Events(),  # type: ignore[arg-type]
        client=_Client(),  # type: ignore[arg-type]
        orchestrator=orch,
    )
    outcome = CriticHandler().run(ctx)

    assert outcome.status == "SUCCEEDED", outcome
    assert orch.attached and orch.attached[0]["proposal"]["tool_name"] == "mysql.explain"


# --------------------------------------------------------------------------
# VERIFIER
# --------------------------------------------------------------------------
def test_verifier_passes_only_when_readback_matches_after() -> None:
    board = _Board(
        {
            "diagnosis.lock_wait": {"observed": True},
            "change.proposal": {"before": "3", "after": "0", "readback": "0"},
        }
    )
    ctx = _ctx(board, role="VERIFIER")
    outcome = VerifierHandler().run(ctx)
    assert outcome.status == "SUCCEEDED"
    result = board.store["verify.result"]
    assert result["verdict"] == "PASS"
    assert all(item["pass"] for item in result["assertions"])


def test_verifier_fails_when_readback_mismatches() -> None:
    board = _Board({"change.proposal": {"before": "3", "after": "0", "readback": "2"}})
    VerifierHandler().run(_ctx(board, role="VERIFIER"))
    assert board.store["verify.result"]["verdict"] == "FAIL"


def test_verifier_is_unknown_without_readback() -> None:
    board = _Board({"change.proposal": {"before": "3", "after": "0"}})
    VerifierHandler().run(_ctx(board, role="VERIFIER"))
    result = board.store["verify.result"]
    assert result["verdict"] == "UNKNOWN"
    assert result["unknown_reason"] == "READBACK_MISSING"


def test_verifier_read_only_mode_requires_diagnosis() -> None:
    board = _Board()
    VerifierHandler().run(_ctx(board, role="VERIFIER"))
    assert board.store["verify.result"]["verdict"] == "UNKNOWN"

    board2 = _Board({"diagnosis.lock_wait": {"observed": True}})
    VerifierHandler().run(_ctx(board2, role="VERIFIER"))
    assert board2.store["verify.result"]["verdict"] == "PASS"


# --------------------------------------------------------------------------
# REPORTER / LIBRARIAN
# --------------------------------------------------------------------------
def test_reporter_aggregates_and_marks_degraded_without_verification() -> None:
    board = _Board({"diagnosis.lock_wait": {"observed": True}, "verdict.pass": {"decisions": ["X"]}})
    events = _Events()
    ctx = _ctx(board, role="REPORTER", events=events)
    outcome = ReporterHandler().run(ctx)

    assert outcome.status == "SUCCEEDED"
    summary = board.store["report.summary"]
    assert summary["counts"]["diagnosis_keys"] == 1
    assert summary["degraded"] is True
    assert summary["degrade_reason"] == "NO_VERIFICATION"
    assert "report.ready" in events.types()


def test_librarian_writes_candidate_but_never_knowledge_entries() -> None:
    board = _Board({"report.summary": {"run_id": "r1"}})
    client = _Client()
    ctx = _ctx(board, role="LIBRARIAN", client=client)
    outcome = LibrarianHandler().run(ctx)

    assert outcome.status == "SUCCEEDED"
    candidate = board.store["memory.candidate"]
    assert candidate["status"] == "PROPOSED_UNVERIFIED"
    assert candidate["shadow_score"] is None
    assert not any("knowledge_entries" in sql for sql, _ in client.executed)


def test_librarian_refuses_without_report() -> None:
    board = _Board()
    outcome = LibrarianHandler().run(_ctx(board, role="LIBRARIAN"))
    assert outcome.status == "FAILED"
    assert outcome.error_code == "SWARM_LIBRARIAN_NO_REPORT"


# --------------------------------------------------------------------------
# G05 / G14：DAG 分支与 fixer 动态挂载
# --------------------------------------------------------------------------
def _mission(policy: dict[str, Any] | None = None) -> Any:
    from core.swarm.models import MissionView

    now = datetime.now(timezone.utc)
    return MissionView(
        mission_id="m1",
        tenant_id="t1",
        name="dag",
        status="ACTIVE",
        trigger={},
        scope={"domains": ["database"], "assets": ["a1"]},
        policy=policy or {},
        created_by="u1",
        created_at=now,
        updated_at=now,
    )


def test_dag_adds_triage_only_for_event_or_slo_triggers() -> None:
    from core.swarm.orchestrator import SwarmOrchestrator

    orchestrator = SwarmOrchestrator.__new__(SwarmOrchestrator)
    manual = {spec.node_key: spec for spec in orchestrator._build_dag("r1", _mission(), "manual")}
    assert "triage:root" not in manual
    assert list(manual["specialist:database:a1:0"].depends_on) == [
        "control:orchestrator:root"
    ]

    event = {spec.node_key: spec for spec in orchestrator._build_dag("r2", _mission(), "event")}
    assert list(event["triage:root"].depends_on) == ["control:orchestrator:root"]
    assert list(event["specialist:database:a1:0"].depends_on) == ["triage:root"]


def test_dag_adds_librarian_only_when_knowledge_sink_enabled() -> None:
    from core.swarm.orchestrator import SwarmOrchestrator

    orchestrator = SwarmOrchestrator.__new__(SwarmOrchestrator)
    off = {spec.node_key for spec in orchestrator._build_dag("r1", _mission(), "manual")}
    assert "librarian:root" not in off

    on = {
        spec.node_key: spec
        for spec in orchestrator._build_dag("r2", _mission({"knowledge_sink": True}), "manual")
    }
    assert list(on["librarian:root"].depends_on) == ["reporter:root"]


def test_attach_fixer_task_is_idempotent_and_writes_ready_node() -> None:
    from core.swarm.orchestrator import SwarmOrchestrator

    created: list[Any] = []
    executed: list[tuple[str, tuple[Any, ...]]] = []

    class _C:
        def fetch_all(self, sql, params=(), **kwargs):
            if "node_key = 'fixer:root'" in sql and created:
                return [{"swarm_task_id": "task-fixer"}]
            if "FROM dg_system.swarm_tasks" in sql:
                return []
            return []

        def execute(self, sql, params=()):
            executed.append((sql, params))
            if "INSERT INTO dg_system.swarm_tasks" in sql:
                created.append(params)
            return 1

    orchestrator = SwarmOrchestrator.__new__(SwarmOrchestrator)
    orchestrator._client = _C()  # type: ignore[attr-defined]
    orchestrator.events = _Events()  # type: ignore[attr-defined]
    orchestrator._update_task_status = lambda *a, **kw: None  # type: ignore[attr-defined]
    orchestrator._unlock_ready = lambda *a, **kw: None  # type: ignore[attr-defined]
    orchestrator._insert_task_real = None  # placeholder to keep attr surface explicit

    # 用真实 _insert_task 会走 SQL 拼装，这里只验证插入与幂等分支
    def _insert(tenant_id, run_id, spec):
        created.append((tenant_id, run_id, spec.node_key))
        executed.append(("INSERT INTO dg_system.swarm_tasks", (tenant_id, run_id, spec.node_key)))

    orchestrator._insert_task = _insert  # type: ignore[assignment]

    task_id = orchestrator.attach_fixer_task(
        tenant_id="t1", run_id="r1", proposal={"tool_name": "mysql.kill_query"}
    )
    assert created and created[0][2] == "fixer:root"
    again = orchestrator.attach_fixer_task(
        tenant_id="t1", run_id="r1", proposal={"tool_name": "mysql.kill_query"}
    )
    assert again == "task-fixer"
    assert len([item for item in created if item[2] == "fixer:root"]) == 1
