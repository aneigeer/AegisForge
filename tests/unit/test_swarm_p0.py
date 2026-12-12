"""P0 蜂群纯逻辑测试：权限、角色、DAG、预算。"""

from __future__ import annotations

import pytest

from core.errors import PolicyDeniedError, RequestInvalidError
from core.security.roles import Permission, Role, ROLE_PERMISSIONS
from core.swarm.models import MissionCreate, SwarmBudget, SwarmTaskSpec
from core.swarm.orchestrator import SwarmDAG
from core.swarm.registry import AgentRegistry, ROLE_SPECS


def test_swarm_permissions_follow_segregation_of_duty() -> None:
    assert Permission.SWARM_APPROVE in ROLE_PERMISSIONS[Role.APPROVER]
    assert Permission.SWARM_APPROVE not in ROLE_PERMISSIONS[Role.ADMINISTRATOR]
    assert Permission.SWARM_ADMIN in ROLE_PERMISSIONS[Role.ADMINISTRATOR]
    assert Permission.SWARM_ADMIN not in ROLE_PERMISSIONS[Role.OPERATOR]
    assert Permission.SWARM_LEASE in ROLE_PERMISSIONS[Role.SERVICE_WORKER]
    assert Permission.SWARM_LEASE not in ROLE_PERMISSIONS[Role.VIEWER]


def test_registry_has_no_dba_role_and_blocks_non_fixer_write() -> None:
    registry = AgentRegistry()
    role_ids = {spec.role_id for spec in ROLE_SPECS}
    assert "DBA" not in role_ids
    assert registry.get("DB_SPECIALIST").network_mode == "reasoning"
    assert registry.get("FIXER").network_mode == "execution"
    with pytest.raises(PolicyDeniedError):
        registry.assert_tool_allowed("DB_SPECIALIST", "mysql.kill_query", side_effect="write")
    registry.assert_tool_allowed("FIXER", "mysql.kill_query", side_effect="write")


def test_dag_rejects_cycle_and_missing_dependency() -> None:
    with pytest.raises(RequestInvalidError):
        SwarmDAG(
            [
                SwarmTaskSpec(node_key="a", role="TRIAGE", depends_on=["b"]),
                SwarmTaskSpec(node_key="b", role="CRITIC", depends_on=["a"]),
            ]
        )
    with pytest.raises(RequestInvalidError):
        SwarmDAG([SwarmTaskSpec(node_key="a", role="TRIAGE", depends_on=["missing"])])


def test_dag_accepts_generator_without_false_duplicate_error() -> None:
    def _specs():
        yield SwarmTaskSpec(node_key="root", role="ORCHESTRATOR")
        yield SwarmTaskSpec(node_key="db", role="DB_SPECIALIST", depends_on=["root"])

    dag = SwarmDAG(_specs())
    assert [spec.node_key for spec in dag.specs] == ["root", "db"]
    assert [spec.node_key for spec in dag.ready({"root"})] == ["db"]


def test_dag_generator_still_rejects_real_duplicate_node_key() -> None:
    def _specs():
        yield SwarmTaskSpec(node_key="root", role="ORCHESTRATOR")
        yield SwarmTaskSpec(node_key="root", role="CRITIC")

    with pytest.raises(RequestInvalidError) as excinfo:
        SwarmDAG(_specs())
    assert excinfo.value.details["reason"] == "SWARM_DAG_DUPLICATE_NODE"


def test_dag_ready_respects_dependencies() -> None:
    dag = SwarmDAG(
        [
            SwarmTaskSpec(node_key="root", role="ORCHESTRATOR"),
            SwarmTaskSpec(node_key="db", role="DB_SPECIALIST", depends_on=["root"]),
        ]
    )
    assert [spec.node_key for spec in dag.ready(set())] == ["root"]
    assert [spec.node_key for spec in dag.ready({"root"})] == ["db"]


def test_mission_rejects_dba_or_admin_approval_role() -> None:
    with pytest.raises(ValueError):
        MissionCreate(name="bad", policy={"approval_roles": ["Administrator", "DBA"]})
    with pytest.raises(ValueError):
        MissionCreate(name="bad", policy={"approval_roles": ["Administrator"]})
    MissionCreate(name="ok", policy={"approval_roles": ["Approver"]})


def test_budget_defaults_match_v11_p0() -> None:
    budget = SwarmBudget()
    assert budget.max_agents == 8
    assert budget.max_tokens == 200_000
    assert budget.max_cost_usd is None


def test_agent_runtime_refuses_execution_role_with_model_enabled() -> None:
    from core.config import Settings
    from core.errors import RequestInvalidError
    from core.swarm.runtime import AgentRuntime

    settings = Settings(
        ro_dsn="mysql://dg_ro:p@127.0.0.1:3306/dg_lab",
        rw_dsn="mysql://dg_rw:p@127.0.0.1:3306/dg_lab",
    )
    with pytest.raises(RequestInvalidError):
        AgentRuntime(
            settings=settings,
            client=object(),  # type: ignore[arg-type]
            orchestrator=object(),  # type: ignore[arg-type]
            leases=object(),  # type: ignore[arg-type]
            mode="execution",
        )


def test_swarm_event_chain_detects_payload_tamper() -> None:
    from datetime import datetime, timezone

    from core.swarm.projector import ZERO_HASH, swarm_event_hash, verify_event_chain

    created = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
    payload0 = {"mission_id": "m1"}
    hash0 = swarm_event_hash(
        tenant_id="t1", run_id="r1", seq=0, event_type="run.started",
        actor_agent_id=None, correlation_id=None, payload=payload0,
        created_at=created, previous_event_hash=ZERO_HASH,
    )
    payload1 = {"node_key": "db", "status": "READY"}
    hash1 = swarm_event_hash(
        tenant_id="t1", run_id="r1", seq=1, event_type="task.updated",
        actor_agent_id=None, correlation_id=None, payload=payload1,
        created_at=created, previous_event_hash=hash0,
    )
    events = [
        {"tenant_id": "t1", "run_id": "r1", "seq": 0, "type": "run.started",
         "actor_agent_id": None, "correlation_id": None, "payload": payload0,
         "created_at": created, "previous_event_hash": ZERO_HASH, "event_hash": hash0},
        {"tenant_id": "t1", "run_id": "r1", "seq": 1, "type": "task.updated",
         "actor_agent_id": None, "correlation_id": None, "payload": payload1,
         "created_at": created, "previous_event_hash": hash0, "event_hash": hash1},
    ]
    assert verify_event_chain(events).ok is True
    events[1]["payload"] = {"node_key": "db", "status": "SUCCEEDED"}
    result = verify_event_chain(events)
    assert result.ok is False
    assert result.reason == "EVENT_HASH_MISMATCH"
    assert result.broken_at_seq == 1


def test_projector_snapshot_at_replays_events_without_db() -> None:
    from core.swarm.projector import SwarmProjector

    class _Events:
        # G10：投影改为分页读取（iter_after），保留 list_after 作为单页原语。
        def iter_after(self, **kwargs):
            return iter(self.list_after(**kwargs))

        def list_after(self, **kwargs):
            return [
                {"seq": 0, "type": "run.started", "payload": {}, "created_at": "t0"},
                {"seq": 1, "type": "agent.spawned", "payload": {
                    "agent_id": "a1", "role": "DB_SPECIALIST", "task_id": "t1",
                }, "created_at": "t1"},
                {"seq": 2, "type": "edge.created", "payload": {
                    "edge_id": "e1", "from_agent_id": "ORCHESTRATOR",
                    "to_agent_id": "a1", "type": "command",
                }, "created_at": "t2"},
                {"seq": 3, "type": "task.updated", "payload": {
                    "swarm_task_id": "t1", "node_key": "db", "status": "READY",
                }, "created_at": "t3"},
                {"seq": 4, "type": "agent.status", "payload": {
                    "agent_id": "a1", "status": "BUSY",
                }, "created_at": "t4"},
            ]

    projector = SwarmProjector.__new__(SwarmProjector)
    projector._events = _Events()  # type: ignore[attr-defined]
    graph = projector.snapshot_at(tenant_id="t", run_id="r", seq=3)
    assert graph.seq == 3
    assert graph.nodes[0]["agent_id"] == "a1"
    assert graph.nodes[0]["status"] == "SPAWNING"
    assert graph.edges[0]["edge_id"] == "e1"
    assert graph.tasks[0]["status"] == "READY"


def test_swarm_change_refuses_terminal_task_before_approval() -> None:
    from core.errors import StateConflictError
    from core.swarm.change import SwarmChangeService

    class _Client:
        def fetch_all(self, sql, params=(), **kwargs):
            if "swarm_tasks" in sql:
                return [{
                    "swarm_task_id": "t1", "run_id": "r1", "node_key": "db",
                    "role": "FIXER", "status": "SUCCEEDED", "input_json": {},
                    "linked_task_id": None,
                }]
            return [{"status": "RUNNING"}]

    service = SwarmChangeService(
        client=_Client(),  # type: ignore[arg-type]
        tasks=object(),  # type: ignore[arg-type]
        approvals=object(),  # type: ignore[arg-type]
        orchestrator=object(),  # type: ignore[arg-type]
    )
    from core.security.models import Principal
    from core.security.roles import Role

    with pytest.raises(StateConflictError):
        service.propose(
            principal=Principal(user_id="u", tenant_id="t", roles=(Role.OPERATOR,)),
            swarm_task_id="t1",
            tool_name="mysql.kill_query",
            params={},
        )


def test_dag_adds_fixer_only_when_change_scope_present() -> None:
    from datetime import datetime, timezone
    from core.swarm.models import MissionView
    from core.swarm.orchestrator import SwarmOrchestrator

    mission = MissionView(
        mission_id="m1", tenant_id="t1", name="change", status="ACTIVE",
        trigger={"type": "manual"}, scope={"domains": ["database"], "change": {
            "tool_name": "mysql.kill_query", "params": {"id": 1},
        }},
        policy={"autonomy_level": "L2", "approval_roles": ["Approver"]},
        created_by="u1", created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    orchestrator = SwarmOrchestrator.__new__(SwarmOrchestrator)
    specs = orchestrator._build_dag("r1", mission)
    assert any(spec.role == "FIXER" and spec.node_key == "fixer:root" for spec in specs)
    # HB-01：存在变更时依赖必须是 critic -> fixer -> verifier -> reporter，
    # 否则 VERIFIER/REPORTER 会在 FIXER 之前用旧状态"验证通过"。
    by_key = {spec.node_key: spec for spec in specs}
    assert list(by_key["fixer:root"].depends_on) == ["critic:root"]
    assert list(by_key["verifier:root"].depends_on) == ["fixer:root"]
    assert list(by_key["reporter:root"].depends_on) == ["verifier:root"]

    mission.scope = {"domains": ["database"]}
    specs = orchestrator._build_dag("r2", mission)
    assert not any(spec.role == "FIXER" for spec in specs)
    by_key = {spec.node_key: spec for spec in specs}
    assert list(by_key["verifier:root"].depends_on) == ["critic:root"]
    assert list(by_key["reporter:root"].depends_on) == ["verifier:root"]
