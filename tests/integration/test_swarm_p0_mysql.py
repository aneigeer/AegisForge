"""P0 蜂群 MySQL 集成测试（需 020 迁移与容器/本机控制库）。"""

from __future__ import annotations

from uuid import uuid4

import pytest

from core.errors import PolicyDeniedError, StateConflictError, TaskNotFoundError
from core.security.models import Principal
from core.security.roles import Role
from core.swarm.blackboard import BlackboardStore
from core.swarm.models import MissionCreate
from core.swarm.orchestrator import SwarmOrchestrator
from core.swarm.projector import SwarmEventStore


def _principal(tenant_id: str) -> Principal:
    return Principal(
        user_id="swarm_test_admin",
        tenant_id=tenant_id,
        roles=(Role.ADMINISTRATOR,),
    )


def _new_tenant(client, suffix: str) -> str:
    tenant_id = f"tenant_swarm_{suffix}"
    client.execute(
        "INSERT IGNORE INTO dg_system.tenants (tenant_id, name, status, created_at) "
        "VALUES (%s, %s, 'ACTIVE', NOW(6))",
        (tenant_id, f"Swarm Test {suffix}"),
    )
    return tenant_id


@pytest.fixture()
def orchestrator(control_client):
    return SwarmOrchestrator(control_client)


def test_p0_parallel_four_specialists_chain_and_blackboard(control_client, orchestrator):
    suffix = uuid4().hex[:8]
    tenant_id = _new_tenant(control_client, suffix)
    principal = _principal(tenant_id)
    mission = orchestrator.create_mission(
        principal=principal,
        body=MissionCreate(
            name=f"p0-swarm-{suffix}",
            scope={"domains": ["database"], "assets": ["a1", "a2", "a3", "a4"]},
            policy={"autonomy_level": "L2", "approval_roles": ["Approver"]},
        ),
    )
    run = orchestrator.start_run(principal=principal, mission_id=mission.mission_id)
    spawned = orchestrator.tick(run_limit=100)
    assert spawned >= 4, spawned

    agents = control_client.fetch_all(
        "SELECT agent_id, role, status FROM dg_system.swarm_agents "
        "WHERE tenant_id = %s AND run_id = %s",
        (principal.tenant_id, run["run_id"]),
    )
    assert len(agents) == 4
    assert {str(item["role"]) for item in agents} == {"DB_SPECIALIST"}

    specialist_tasks = control_client.fetch_all(
        "SELECT swarm_task_id FROM dg_system.swarm_tasks "
        "WHERE tenant_id = %s AND run_id = %s AND role = 'DB_SPECIALIST'",
        (principal.tenant_id, run["run_id"]),
    )
    for task_row in specialist_tasks:
        orchestrator.finish_task(
            tenant_id=principal.tenant_id,
            run_id=run["run_id"],
            task_id=str(task_row["swarm_task_id"]),
            status="SUCCEEDED",
            output={"summary": "read-only diagnosis complete"},
        )
    critic = control_client.fetch_all(
        "SELECT status FROM dg_system.swarm_tasks "
        "WHERE tenant_id = %s AND run_id = %s AND node_key = 'critic:root'",
        (principal.tenant_id, run["run_id"]),
    )
    assert str(critic[0]["status"]) == "READY"

    events = SwarmEventStore(control_client)
    chain = events.verify_chain(tenant_id=principal.tenant_id, run_id=run["run_id"])
    assert chain.ok, chain.to_public_dict()
    assert chain.checked >= 9

    lease_rows = control_client.fetch_all(
        "SELECT lease_id, tenant_id, run_id, swarm_task_id, agent_id, worker_id, "
        "fencing_token, expires_at FROM dg_system.swarm_leases "
        "WHERE tenant_id = %s AND run_id = %s AND status = 'ACTIVE' LIMIT 1",
        (principal.tenant_id, run["run_id"]),
    )
    assert lease_rows
    lease = lease_rows[0]
    board = BlackboardStore(control_client)
    entry = board.put(
        tenant_id=principal.tenant_id,
        run_id=run["run_id"],
        key="diagnosis.lock_wait",
        value={"observed": True},
        expected_version=None,
        fencing_token=int(lease["fencing_token"]),
        updated_by="DB_SPECIALIST",
    )
    assert entry["version"] == 1
    updated = board.put(
        tenant_id=principal.tenant_id,
        run_id=run["run_id"],
        key="diagnosis.lock_wait",
        value={"observed": True, "rows": 3},
        expected_version=1,
        fencing_token=int(lease["fencing_token"]),
        updated_by="DB_SPECIALIST",
    )
    assert updated["version"] == 2
    with pytest.raises(StateConflictError):
        board.put(
            tenant_id=principal.tenant_id,
            run_id=run["run_id"],
            key="diagnosis.lock_wait",
            value={"bad": True},
            expected_version=1,
            fencing_token=int(lease["fencing_token"]),
            updated_by="DB_SPECIALIST",
        )
    with pytest.raises(PolicyDeniedError):
        board.put(
            tenant_id=principal.tenant_id,
            run_id=run["run_id"],
            key="plan.override",
            value={"bad": True},
            expected_version=None,
            fencing_token=int(lease["fencing_token"]),
            updated_by="DB_SPECIALIST",
        )

    # 租约过期：同一任务的 ACTIVE 租约置为过去时间，reap 后任务回到 READY。
    control_client.execute(
        "UPDATE dg_system.swarm_leases SET expires_at = NOW(6) - INTERVAL 1 SECOND "
        "WHERE tenant_id = %s AND lease_id = %s",
        (principal.tenant_id, str(lease["lease_id"])),
    )
    reaped = orchestrator.leases.reap_expired()
    assert any(item.lease_id == str(lease["lease_id"]) for item in reaped)
    task_row = control_client.fetch_all(
        "SELECT status FROM dg_system.swarm_tasks "
        "WHERE tenant_id = %s AND swarm_task_id = %s",
        (principal.tenant_id, str(lease["swarm_task_id"])),
    )
    assert str(task_row[0]["status"]) in ("READY", "FAILED")

    killed = orchestrator.kill(
        principal=principal, run_id=run["run_id"], reason="integration-test"
    )
    assert killed["status"] == "KILLED"
    assert events.verify_chain(tenant_id=principal.tenant_id, run_id=run["run_id"]).ok


def test_p0_cross_tenant_is_not_visible(control_client, orchestrator):
    suffix = uuid4().hex[:8]
    tenant_id = _new_tenant(control_client, suffix)
    principal = _principal(tenant_id)
    mission = orchestrator.create_mission(
        principal=principal,
        body=MissionCreate(name=f"p0-tenant-{suffix}", scope={"domains": ["database"]}),
    )
    run = orchestrator.start_run(principal=principal, mission_id=mission.mission_id)
    control_client.execute(
        "INSERT IGNORE INTO dg_system.tenants (tenant_id, name, status, created_at) "
        "VALUES ('tenant_other', 'Other', 'ACTIVE', NOW(6))"
    )
    with pytest.raises(TaskNotFoundError):
        orchestrator.get_run(tenant_id="tenant_other", run_id=run["run_id"])


def test_p2_cron_mission_and_resident_probe(control_client, orchestrator):
    from core.swarm.scheduler import MetricsAggregator, MissionScheduler, ResidentProbe

    suffix = uuid4().hex[:8]
    tenant_id = _new_tenant(control_client, suffix)
    principal = _principal(tenant_id)
    mission = orchestrator.create_mission(
        principal=principal,
        body=MissionCreate(
            name=f"p2-cron-{suffix}",
            trigger={"type": "cron", "interval_s": 60},
            scope={"domains": ["database"]},
        ),
    )
    control_client.execute(
        "UPDATE dg_system.swarm_missions SET next_run_at = NOW(6) - INTERVAL 1 SECOND "
        "WHERE tenant_id = %s AND mission_id = %s",
        (tenant_id, mission.mission_id),
    )
    started = MissionScheduler(control_client, orchestrator).tick()
    assert started >= 1
    runs = control_client.fetch_all(
        "SELECT run_id FROM dg_system.swarm_runs WHERE tenant_id = %s AND mission_id = %s",
        (tenant_id, mission.mission_id),
    )
    assert runs
    touched = ResidentProbe(control_client).tick(tenants=[tenant_id])
    assert touched >= 1
    resident = control_client.fetch_all(
        "SELECT health_status FROM dg_system.swarm_resident_status WHERE tenant_id = %s LIMIT 1",
        (tenant_id,),
    )
    assert resident and str(resident[0]["health_status"]) in ("HEALTHY", "DEGRADED")
    MetricsAggregator(control_client).tick()
    metric_rows = MetricsAggregator(control_client).recent(tenant_id=tenant_id)
    assert metric_rows
