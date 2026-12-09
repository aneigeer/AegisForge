"""Wave 1 集成验证（真实 MySQL）：G01 收敛 / G02 预算硬门禁 / G03 Kill 在途。

前置条件：
- 控制库已应用 `020_swarm_runtime` 与 `021_swarm_hardening`；
- 使用 `control_client` 夹具（`dg_ctl`，对 swarm 状态表有白名单 UPDATE、无 DDL）。
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from core.errors import PolicyDeniedError
from core.security.models import Principal
from core.security.roles import Role
from core.swarm.blackboard import BlackboardStore
from core.swarm.models import MissionCreate
from core.swarm.orchestrator import SwarmOrchestrator
from core.swarm.projector import SwarmEventStore

_TASKS = "dg_system.swarm_tasks"


def _principal(tenant_id: str) -> Principal:
    return Principal(
        user_id="swarm_wave1_admin", tenant_id=tenant_id, roles=(Role.ADMINISTRATOR,)
    )


def _new_tenant(client, suffix: str) -> str:
    tenant_id = f"tenant_w1_{suffix}"
    client.execute(
        "INSERT IGNORE INTO dg_system.tenants (tenant_id, name, status, created_at) "
        "VALUES (%s, %s, 'ACTIVE', NOW(6))",
        (tenant_id, f"Wave1 {suffix}"),
    )
    return tenant_id


@pytest.fixture()
def orchestrator(control_client):
    return SwarmOrchestrator(control_client)


def _start_run(orchestrator, principal, *, assets, budget=None) -> dict:
    policy: dict = {"autonomy_level": "L2", "approval_roles": ["Approver"]}
    if budget is not None:
        policy["budget"] = budget
    mission = orchestrator.create_mission(
        principal=principal,
        body=MissionCreate(
            name=f"w1-{uuid4().hex[:8]}",
            scope={"domains": ["database"], "assets": list(assets)},
            policy=policy,
        ),
    )
    return orchestrator.start_run(principal=principal, mission_id=mission.mission_id)


def test_g01_full_chain_converges_run_to_succeeded(control_client, orchestrator) -> None:
    tenant_id = _new_tenant(control_client, uuid4().hex[:8])
    principal = _principal(tenant_id)
    run = _start_run(orchestrator, principal, assets=["a1"])
    run_id = run["run_id"]

    finished = 0
    for _ in range(12):
        ready = control_client.fetch_all(
            f"SELECT swarm_task_id, node_key FROM {_TASKS} "
            "WHERE tenant_id = %s AND run_id = %s AND status = 'READY' "
            "ORDER BY created_at ASC",
            (tenant_id, run_id),
        )
        if not ready:
            break
        for row in ready:
            orchestrator.finish_task(
                tenant_id=tenant_id,
                run_id=run_id,
                task_id=str(row["swarm_task_id"]),
                status="SUCCEEDED",
                output={"summary": f"{row['node_key']} ok"},
                tokens_used=10,
                tool_calls_used=1,
                # 未配置模型单价：成本必须保持未知（INV-06）
                cost_used=None,
            )
            finished += 1

    final = orchestrator.get_run(tenant_id=tenant_id, run_id=run_id)
    assert final["status"] == "SUCCEEDED", final
    assert final["ended_at"] is not None
    assert final["summary_json"]["status"] == "SUCCEEDED"
    assert final["metrics_json"]["tasks_total"] == finished + 1  # + control:orchestrator:root
    assert final["metrics_json"]["tasks_succeeded"] == finished + 1
    # G07：真实累加（root 未产生用量）
    assert int(final["tokens_used"]) == 10 * finished
    assert int(final["tool_calls_used"]) == finished
    assert final["cost_used"] is None
    assert int(final["cost_available"]) == 0

    events = SwarmEventStore(control_client)
    rows = events.list_after(tenant_id=tenant_id, run_id=run_id, after_seq=-1, limit=500)
    assert any(row["type"] == "run.finished" for row in rows)
    assert events.verify_chain(tenant_id=tenant_id, run_id=run_id).ok


def test_g02_third_agent_refused_and_run_fails_budget(control_client, orchestrator) -> None:
    tenant_id = _new_tenant(control_client, uuid4().hex[:8])
    principal = _principal(tenant_id)
    run = _start_run(
        orchestrator,
        principal,
        assets=["a1", "a2", "a3"],
        budget={"max_agents": 2},
    )
    run_id = run["run_id"]

    orchestrator.tick(run_limit=100)
    spawned = control_client.fetch_all(
        "SELECT COUNT(*) AS n FROM dg_system.swarm_agents WHERE tenant_id = %s AND run_id = %s",
        (tenant_id, run_id),
    )
    assert int(spawned[0]["n"]) == 2, spawned

    # 第二轮：已 spawn 2 个 = max_agents，必须终止 Run 且不再 spawn 第 3 个。
    orchestrator.tick(run_limit=100)
    again = control_client.fetch_all(
        "SELECT COUNT(*) AS n FROM dg_system.swarm_agents WHERE tenant_id = %s AND run_id = %s",
        (tenant_id, run_id),
    )
    assert int(again[0]["n"]) == 2

    final = orchestrator.get_run(tenant_id=tenant_id, run_id=run_id)
    assert final["status"] == "FAILED", final
    assert final["error_code"] == "BUDGET_EXCEEDED"
    assert int(final["kill_requested"]) == 1

    pending = control_client.fetch_all(
        f"SELECT status FROM {_TASKS} WHERE tenant_id = %s AND run_id = %s "
        "AND status IN ('PENDING','READY','WAITING')",
        (tenant_id, run_id),
    )
    assert pending == [], pending

    events = SwarmEventStore(control_client)
    rows = events.list_after(tenant_id=tenant_id, run_id=run_id, after_seq=-1, limit=500)
    assert any(row["type"] == "budget.exceeded" for row in rows)
    assert events.verify_chain(tenant_id=tenant_id, run_id=run_id).ok


def test_g03_kill_revokes_lease_and_stale_fencing_is_rejected(
    control_client, orchestrator
) -> None:
    tenant_id = _new_tenant(control_client, uuid4().hex[:8])
    principal = _principal(tenant_id)
    run = _start_run(orchestrator, principal, assets=["a1"])
    run_id = run["run_id"]

    assert orchestrator.tick(run_limit=100) >= 1
    lease = control_client.fetch_all(
        "SELECT lease_id, swarm_task_id, fencing_token FROM dg_system.swarm_leases "
        "WHERE tenant_id = %s AND run_id = %s AND status = 'ACTIVE'",
        (tenant_id, run_id),
    )
    assert lease, "tick 后应存在 ACTIVE 租约"
    fencing = int(lease[0]["fencing_token"])

    killed = orchestrator.kill(principal=principal, run_id=run_id, reason="wave1-test")
    assert killed["status"] == "KILLED"

    revoked = control_client.fetch_all(
        "SELECT status FROM dg_system.swarm_leases WHERE tenant_id = %s AND lease_id = %s",
        (tenant_id, str(lease[0]["lease_id"])),
    )
    assert str(revoked[0]["status"]) == "REVOKED"

    agents = control_client.fetch_all(
        "SELECT status FROM dg_system.swarm_agents WHERE tenant_id = %s AND run_id = %s",
        (tenant_id, run_id),
    )
    assert agents and all(str(row["status"]) == "KILLED" for row in agents), agents

    # 旧 fencing_token 立刻失效：黑板写入必须被拒绝。
    board = BlackboardStore(control_client)
    with pytest.raises(PolicyDeniedError):
        board.put(
            tenant_id=tenant_id,
            run_id=run_id,
            key="diagnosis.after_kill",
            value={"should": "fail"},
            expected_version=None,
            fencing_token=fencing,
            updated_by="DB_SPECIALIST",
        )

    # Kill 后的 Run 不再被调度器推进（不会新 spawn）。
    control_client.execute(
        "UPDATE dg_system.swarm_runs SET kill_requested = 0 WHERE tenant_id = %s AND run_id = %s",
        (tenant_id, run_id),
    )
    orchestrator.tick(run_limit=100)
    agents_after = control_client.fetch_all(
        "SELECT COUNT(*) AS n FROM dg_system.swarm_agents WHERE tenant_id = %s AND run_id = %s",
        (tenant_id, run_id),
    )
    assert int(agents_after[0]["n"]) == len(agents)
