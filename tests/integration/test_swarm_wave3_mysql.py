"""Wave 3 集成验证（真实 MySQL）：G12 Mission CRUD、G20 资产/日 Token 配额。"""

from __future__ import annotations

from uuid import uuid4

import pytest

from core.errors import QuotaExceededError
from core.security.models import Principal
from core.security.roles import Role
from core.swarm.models import MissionCreate, MissionPatch, db_now
from core.swarm.orchestrator import SwarmOrchestrator
from core.swarm.quota import SwarmDailyQuota
from core.swarm.scheduler import MissionScheduler


def _principal(tenant_id: str) -> Principal:
    return Principal(
        user_id="swarm_wave3_admin", tenant_id=tenant_id, roles=(Role.ADMINISTRATOR,)
    )


def _new_tenant(client, suffix: str) -> str:
    tenant_id = f"tenant_w3_{suffix}"
    client.execute(
        "INSERT IGNORE INTO dg_system.tenants (tenant_id, name, status, created_at) "
        "VALUES (%s, %s, 'ACTIVE', NOW(6))",
        (tenant_id, f"Wave3 {suffix}"),
    )
    return tenant_id


@pytest.fixture()
def orchestrator(control_client):
    return SwarmOrchestrator(control_client)


def test_g12_mission_pause_resume_archive_lifecycle(control_client, orchestrator) -> None:
    tenant_id = _new_tenant(control_client, uuid4().hex[:8])
    principal = _principal(tenant_id)
    mission = orchestrator.create_mission(
        principal=principal,
        body=MissionCreate(
            name=f"w3-{uuid4().hex[:8]}",
            trigger={"type": "cron", "interval_s": 60},
            scope={"domains": ["database"], "assets": ["a1"]},
            policy={"autonomy_level": "L2", "approval_roles": ["Approver"]},
        ),
    )
    mission_id = mission.mission_id

    # 到期后应先被暂停拦住
    control_client.execute(
        "UPDATE dg_system.swarm_missions SET next_run_at = NOW(6) - INTERVAL 1 SECOND "
        "WHERE tenant_id = %s AND mission_id = %s",
        (tenant_id, mission_id),
    )
    paused = orchestrator.set_mission_status(
        principal=principal, mission_id=mission_id, status="PAUSED"
    )
    assert paused.status == "PAUSED"
    assert int(MissionScheduler(control_client, orchestrator).tick()) >= 0
    runs = control_client.fetch_all(
        "SELECT COUNT(*) AS n FROM dg_system.swarm_runs "
        "WHERE tenant_id = %s AND mission_id = %s",
        (tenant_id, mission_id),
    )
    assert int(runs[0]["n"]) == 0, "PAUSED 的 Mission 不得被调度拉起"

    resumed = orchestrator.set_mission_status(
        principal=principal, mission_id=mission_id, status="ACTIVE"
    )
    assert resumed.status == "ACTIVE"
    row = control_client.fetch_all(
        "SELECT next_run_at FROM dg_system.swarm_missions "
        "WHERE tenant_id = %s AND mission_id = %s",
        (tenant_id, mission_id),
    )
    assert row[0]["next_run_at"] is not None

    archived = orchestrator.set_mission_status(
        principal=principal, mission_id=mission_id, status="ARCHIVED"
    )
    assert archived.status == "ARCHIVED"
    history = control_client.fetch_all(
        "SELECT status FROM dg_system.swarm_missions "
        "WHERE tenant_id = %s AND mission_id = %s",
        (tenant_id, mission_id),
    )
    assert str(history[0]["status"]) == "ARCHIVED", "归档必须保留行，不得物理删除"

    patched = orchestrator.update_mission(
        principal=principal,
        mission_id=mission_id,
        body=MissionPatch(scope={"domains": ["database"], "assets": ["a1", "a2"]}),
    )
    assert list(patched.scope.get("assets")) == ["a1", "a2"]


def test_g20_asset_quota_is_enforced_on_create_and_patch(control_client, orchestrator) -> None:
    tenant_id = _new_tenant(control_client, uuid4().hex[:8])
    principal = _principal(tenant_id)
    control_client.execute(
        "INSERT INTO dg_system.swarm_tenant_quotas "
        "(tenant_id, tier, max_concurrent_runs, max_agents_per_run, max_daily_tokens, "
        "max_daily_cost_usd, max_assets, max_sse_connections, retention_days, updated_at) "
        "VALUES (%s,'Assist',2,8,500000,NULL,1,10,30,%s) "
        "ON DUPLICATE KEY UPDATE max_assets = 1",
        (tenant_id, db_now()),
    )

    with pytest.raises(QuotaExceededError) as exc:
        orchestrator.create_mission(
            principal=principal,
            body=MissionCreate(
                name=f"w3-over-{uuid4().hex[:6]}",
                scope={"domains": ["database"], "assets": ["a1", "a2"]},
            ),
        )
    assert exc.value.details["reason"] == "SWARM_ASSET_QUOTA_EXCEEDED"

    mission = orchestrator.create_mission(
        principal=principal,
        body=MissionCreate(
            name=f"w3-ok-{uuid4().hex[:6]}",
            scope={"domains": ["database"], "assets": ["a1"]},
        ),
    )
    with pytest.raises(QuotaExceededError):
        orchestrator.update_mission(
            principal=principal,
            mission_id=mission.mission_id,
            body=MissionPatch(scope={"domains": ["database"], "assets": ["a1", "a2"]}),
        )


def test_g20_daily_token_quota_reads_real_run_usage(control_client, orchestrator) -> None:
    tenant_id = _new_tenant(control_client, uuid4().hex[:8])
    principal = _principal(tenant_id)
    mission = orchestrator.create_mission(
        principal=principal,
        body=MissionCreate(name=f"w3-q-{uuid4().hex[:6]}", scope={"domains": ["database"]}),
    )
    run = orchestrator.start_run(principal=principal, mission_id=mission.mission_id)
    control_client.execute(
        "UPDATE dg_system.swarm_runs SET tokens_used = 50, started_at = NOW(6) "
        "WHERE tenant_id = %s AND run_id = %s",
        (tenant_id, run["run_id"]),
    )
    quota = SwarmDailyQuota(
        control_client, tenant_id, max_tokens=50, max_cost_usd=None
    )
    tokens, cost = quota.usage_today()
    assert tokens >= 50
    assert cost is None
    with pytest.raises(QuotaExceededError) as exc:
        quota.before_call()
    assert exc.value.details["reason"] == "SWARM_DAILY_TOKEN_QUOTA_EXCEEDED"
