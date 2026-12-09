"""Wave 2 集成验证（真实 MySQL）：G04 重试/死信、G13 dedup_key 落库。"""

from __future__ import annotations

from uuid import uuid4

import pytest

from core.security.models import Principal
from core.security.roles import Role
from core.swarm.models import MissionCreate
from core.swarm.orchestrator import SwarmOrchestrator
from core.swarm.projector import SwarmEventStore

_TASKS = "dg_system.swarm_tasks"


def _principal(tenant_id: str) -> Principal:
    return Principal(
        user_id="swarm_wave2_admin", tenant_id=tenant_id, roles=(Role.ADMINISTRATOR,)
    )


def _new_tenant(client, suffix: str) -> str:
    tenant_id = f"tenant_w2_{suffix}"
    client.execute(
        "INSERT IGNORE INTO dg_system.tenants (tenant_id, name, status, created_at) "
        "VALUES (%s, %s, 'ACTIVE', NOW(6))",
        (tenant_id, f"Wave2 {suffix}"),
    )
    return tenant_id


@pytest.fixture()
def orchestrator(control_client):
    return SwarmOrchestrator(control_client)


def _start_run(orchestrator, client, principal, *, dedup_key: str | None = None) -> dict:
    mission = orchestrator.create_mission(
        principal=principal,
        body=MissionCreate(
            name=f"w2-{uuid4().hex[:8]}",
            scope={"domains": ["database"], "assets": ["a1"]},
            policy={"autonomy_level": "L2", "approval_roles": ["Approver"]},
        ),
    )
    return orchestrator.start_run(
        principal=principal,
        mission_id=mission.mission_id,
        dedup_key=dedup_key,
        trigger_type="manual",
    )


def _specialist_task(client, tenant_id: str, run_id: str) -> dict:
    rows = client.fetch_all(
        f"SELECT swarm_task_id, status, attempt, max_attempts, retry_after, dlq_reason "
        f"FROM {_TASKS} WHERE tenant_id = %s AND run_id = %s AND role = 'DB_SPECIALIST'",
        (tenant_id, run_id),
    )
    assert rows
    return dict(rows[0])


def test_g04_transient_error_schedules_retry_and_blocks_spawn(
    control_client, orchestrator
) -> None:
    tenant_id = _new_tenant(control_client, uuid4().hex[:8])
    principal = _principal(tenant_id)
    run = _start_run(orchestrator, control_client, principal, dedup_key="w2-retry-key")
    run_id = run["run_id"]

    stored = control_client.fetch_all(
        "SELECT dedup_key, trigger_type FROM dg_system.swarm_runs "
        "WHERE tenant_id = %s AND run_id = %s",
        (tenant_id, run_id),
    )
    assert str(stored[0]["dedup_key"]) == "w2-retry-key"
    assert str(stored[0]["trigger_type"]) == "manual"

    assert orchestrator.tick(run_limit=100) >= 1
    task = _specialist_task(control_client, tenant_id, run_id)
    assert str(task["status"]) == "RUNNING"

    agents_before = control_client.fetch_all(
        "SELECT COUNT(*) AS n FROM dg_system.swarm_agents WHERE tenant_id = %s AND run_id = %s",
        (tenant_id, run_id),
    )

    orchestrator.finish_task(
        tenant_id=tenant_id,
        run_id=run_id,
        task_id=str(task["swarm_task_id"]),
        status="FAILED",
        error_code="MODEL_TIMEOUT",
        error_message="模型超时",
    )

    after = _specialist_task(control_client, tenant_id, run_id)
    assert str(after["status"]) == "READY", after
    assert int(after["attempt"]) == 2
    assert after["retry_after"] is not None
    assert after["dlq_reason"] is None

    # 退避期内不得被重派。退避只有 5s，测试进程本身可能已耗时数秒，
    # 因此显式把 retry_after 推到两分钟后，保证判定与机器快慢无关。
    control_client.execute(
        f"UPDATE {_TASKS} SET retry_after = NOW(6) + INTERVAL 120 SECOND "
        "WHERE tenant_id = %s AND swarm_task_id = %s",
        (tenant_id, str(after["swarm_task_id"])),
    )
    orchestrator.tick(run_limit=100)
    agents_after = control_client.fetch_all(
        "SELECT COUNT(*) AS n FROM dg_system.swarm_agents WHERE tenant_id = %s AND run_id = %s",
        (tenant_id, run_id),
    )
    assert int(agents_after[0]["n"]) == int(agents_before[0]["n"])

    events = SwarmEventStore(control_client)
    rows = events.list_after(tenant_id=tenant_id, run_id=run_id, after_seq=-1, limit=500)
    assert any(row["type"] == "task.retry_scheduled" for row in rows)
    assert events.verify_chain(tenant_id=tenant_id, run_id=run_id).ok


def test_g04_exhausted_attempts_land_in_dlq_and_block_downstream(
    control_client, orchestrator
) -> None:
    tenant_id = _new_tenant(control_client, uuid4().hex[:8])
    principal = _principal(tenant_id)
    run = _start_run(orchestrator, control_client, principal)
    run_id = run["run_id"]
    assert orchestrator.tick(run_limit=100) >= 1

    task = _specialist_task(control_client, tenant_id, run_id)
    control_client.execute(
        f"UPDATE {_TASKS} SET attempt = max_attempts WHERE tenant_id = %s AND swarm_task_id = %s",
        (tenant_id, str(task["swarm_task_id"])),
    )
    orchestrator.finish_task(
        tenant_id=tenant_id,
        run_id=run_id,
        task_id=str(task["swarm_task_id"]),
        status="FAILED",
        error_code="MODEL_TIMEOUT",
    )

    after = _specialist_task(control_client, tenant_id, run_id)
    assert str(after["status"]) == "FAILED"
    assert str(after["dlq_reason"]) == "MODEL_TIMEOUT"
    assert after["retry_after"] is None

    critic = control_client.fetch_all(
        f"SELECT status FROM {_TASKS} WHERE tenant_id = %s AND run_id = %s "
        "AND node_key = 'critic:root'",
        (tenant_id, run_id),
    )
    assert str(critic[0]["status"]) == "BLOCKED"

    rows = SwarmEventStore(control_client).list_after(
        tenant_id=tenant_id, run_id=run_id, after_seq=-1, limit=500
    )
    assert any(row["type"] == "task.dlq" for row in rows)


def test_g05_event_run_triage_handler_writes_tickets(control_client, orchestrator) -> None:
    """事件触发 Run 由 TRIAGE 处理器（非模型）真实产出工单。"""
    import threading

    from core.swarm.blackboard import BlackboardStore
    from core.swarm.bus import MessageBus
    from core.swarm.lease import LeaseManager
    from core.swarm.resident_agents import build_role_handlers
    from workers.swarmd import ReasoningWorkerLoop

    tenant_id = _new_tenant(control_client, uuid4().hex[:8])
    principal = _principal(tenant_id)
    mission = orchestrator.create_mission(
        principal=principal,
        body=MissionCreate(
            name=f"w2-triage-{uuid4().hex[:8]}",
            scope={"domains": ["database"], "assets": ["a1"]},
            policy={"autonomy_level": "L2", "approval_roles": ["Approver"]},
        ),
    )
    run = orchestrator.start_run(
        principal=principal,
        mission_id=mission.mission_id,
        trigger_payload={"symptom": "lock_wait", "asset_id": "a1"},
        trigger_type="event",
    )
    run_id = run["run_id"]
    assert orchestrator.tick(run_limit=100) >= 1

    triage_rows = control_client.fetch_all(
        f"SELECT swarm_task_id, status FROM {_TASKS} "
        "WHERE tenant_id = %s AND run_id = %s AND node_key = 'triage:root'",
        (tenant_id, run_id),
    )
    assert triage_rows, "事件触发 Run 必须有 triage:root 节点"
    assert str(triage_rows[0]["status"]) == "RUNNING"

    class _Runtime:
        """非 TRIAGE 角色才会走到这里；用桩证明分发确实按角色分流。"""

        def __init__(self) -> None:
            self.called = 0

        def run_task(self, **kwargs):
            from core.swarm.models import AgentOutcome

            self.called += 1
            return AgentOutcome(status="FAILED", summary="stub-runtime", error_code="STUB")

        def heartbeat(self, lease):
            return lease

    runtime = _Runtime()
    loop = ReasoningWorkerLoop.__new__(ReasoningWorkerLoop)
    loop._settings = None  # type: ignore[attr-defined]
    loop._worker_id = "worker-it"  # type: ignore[attr-defined]
    loop._client = control_client  # type: ignore[attr-defined]
    loop._runtime = runtime  # type: ignore[attr-defined]
    loop._orchestrator = orchestrator  # type: ignore[attr-defined]
    loop._leases = LeaseManager(control_client, events=SwarmEventStore(control_client))  # type: ignore[attr-defined]
    loop._handler_map = build_role_handlers()  # type: ignore[attr-defined]
    loop._board = BlackboardStore(control_client)  # type: ignore[attr-defined]
    loop._bus = MessageBus(control_client)  # type: ignore[attr-defined]
    loop._stop = threading.Event()  # type: ignore[attr-defined]
    loop._BATCH = 200  # type: ignore[attr-defined]

    assert loop.run_once() >= 1
    triage_agent_runs = control_client.fetch_all(
        "SELECT COUNT(*) AS n FROM dg_system.swarm_agents "
        "WHERE tenant_id = %s AND run_id = %s AND role = 'TRIAGE'",
        (tenant_id, run_id),
    )
    assert int(triage_agent_runs[0]["n"]) == 1

    triage_task = control_client.fetch_all(
        f"SELECT status FROM {_TASKS} WHERE tenant_id = %s AND swarm_task_id = %s",
        (tenant_id, str(triage_rows[0]["swarm_task_id"])),
    )
    assert str(triage_task[0]["status"]) in ("SUCCEEDED", "READY")

    board = BlackboardStore(control_client)
    tickets = board.get(tenant_id=tenant_id, run_id=run_id, key="triage.tickets")
    assert tickets is not None, "TRIAGE 必须写黑板 triage.tickets"
    value = tickets["value"]
    assert value["tickets"][0]["severity"] == "P1"
    assert value["convergence_required"] is True

    # TRIAGE 完成后专家节点应被解锁
    specialist = control_client.fetch_all(
        f"SELECT status FROM {_TASKS} WHERE tenant_id = %s AND run_id = %s "
        "AND role = 'DB_SPECIALIST'",
        (tenant_id, run_id),
    )
    assert str(specialist[0]["status"]) in ("READY", "RUNNING", "ASSIGNED", "SUCCEEDED")


def test_g14_attach_fixer_creates_ready_task_but_never_spawns(control_client, orchestrator) -> None:
    tenant_id = _new_tenant(control_client, uuid4().hex[:8])
    principal = _principal(tenant_id)
    run = _start_run(orchestrator, control_client, principal)
    run_id = run["run_id"]

    task_id = orchestrator.attach_fixer_task(
        tenant_id=tenant_id,
        run_id=run_id,
        proposal={
            "tool_name": "mysql.kill_query",
            "params": {"id": 1},
            "compensation": {"action": "mysql.kill_query"},
            "verification_plan": [{"assertion_id": "target_readback"}],
        },
    )
    assert task_id

    row = control_client.fetch_all(
        f"SELECT status, input_json FROM {_TASKS} WHERE tenant_id = %s AND swarm_task_id = %s",
        (tenant_id, task_id),
    )
    assert str(row[0]["status"]) == "READY"

    spawned = orchestrator.tick(run_limit=100)
    fixer_agents = control_client.fetch_all(
        "SELECT COUNT(*) AS n FROM dg_system.swarm_agents "
        "WHERE tenant_id = %s AND run_id = %s AND role = 'FIXER'",
        (tenant_id, run_id),
    )
    assert int(fixer_agents[0]["n"]) == 0, "FIXER 必须等审批后由执行链处理，不得自动 spawn"
