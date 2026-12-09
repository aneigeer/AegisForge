"""Wave 4 集成验证（真实 MySQL）：SLA 月报与计费汇总口径。"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from core.security.models import Principal
from core.security.roles import Role
from core.swarm.models import MissionCreate
from core.swarm.orchestrator import SwarmOrchestrator
from core.swarm.sla import SlaReporter


def _principal(tenant_id: str) -> Principal:
    return Principal(
        user_id="swarm_wave4_admin", tenant_id=tenant_id, roles=(Role.ADMINISTRATOR,)
    )


def _new_tenant(client, suffix: str) -> str:
    tenant_id = f"tenant_w4_{suffix}"
    client.execute(
        "INSERT IGNORE INTO dg_system.tenants (tenant_id, name, status, created_at) "
        "VALUES (%s, %s, 'ACTIVE', NOW(6))",
        (tenant_id, f"Wave4 {suffix}"),
    )
    return tenant_id


@pytest.fixture()
def orchestrator(control_client):
    return SwarmOrchestrator(control_client)


def test_sla_monthly_reflects_real_run_rows(control_client, orchestrator) -> None:
    tenant_id = _new_tenant(control_client, uuid4().hex[:8])
    principal = _principal(tenant_id)
    mission = orchestrator.create_mission(
        principal=principal,
        body=MissionCreate(name=f"w4-{uuid4().hex[:6]}", scope={"domains": ["database"]}),
    )
    run = orchestrator.start_run(principal=principal, mission_id=mission.mission_id)
    run_id = run["run_id"]
    month = datetime.now(timezone.utc).strftime("%Y-%m")

    # 一条已成功、成本已知；一条已失败、成本未知
    control_client.execute(
        "UPDATE dg_system.swarm_runs SET status = 'SUCCEEDED', "
        "started_at = NOW(6) - INTERVAL 20 SECOND, ended_at = NOW(6), "
        "tokens_used = 120, tool_calls_used = 3, cost_used = 0.5, cost_available = 1 "
        "WHERE tenant_id = %s AND run_id = %s",
        (tenant_id, run_id),
    )
    second = orchestrator.start_run(principal=principal, mission_id=mission.mission_id)
    control_client.execute(
        "UPDATE dg_system.swarm_runs SET status = 'FAILED', "
        "started_at = NOW(6) - INTERVAL 10 SECOND, ended_at = NOW(6), "
        "tokens_used = 30, tool_calls_used = 1, cost_used = NULL, cost_available = 0 "
        "WHERE tenant_id = %s AND run_id = %s",
        (tenant_id, second["run_id"]),
    )

    report = SlaReporter(control_client, target=0.9).monthly(
        tenant_id=tenant_id, month=month
    )
    assert report["runs_total"] >= 2
    assert report["by_status"].get("SUCCEEDED") == 1
    assert report["by_status"].get("FAILED") == 1
    assert report["success_rate"] is not None and report["success_rate"] < 1.0
    assert report["mttr_s"] is not None and report["mttr_s"] >= 10
    assert report["tokens_used"] >= 150
    assert report["tool_calls_used"] >= 4
    assert report["cost_usd"] is not None and report["cost_usd"] >= 0.5
    assert report["cost_known_runs"] == 1
    assert report["sla_met"] is False

    billing = SlaReporter(control_client).billing(tenant_id=tenant_id, days=7)
    assert billing["items"], billing
    assert billing["totals"]["tokens_used"] >= 150
    assert billing["totals"]["cost_usd"] is not None
    assert billing["totals"]["cost_known_runs"] == 1


def test_sla_monthly_without_runs_is_none_not_zero(control_client) -> None:
    tenant_id = _new_tenant(control_client, uuid4().hex[:8])
    report = SlaReporter(control_client).monthly(tenant_id=tenant_id, month="2020-01")
    assert report["runs_total"] == 0
    assert report["success_rate"] is None
    assert report["sla_met"] is None
    assert report["cost_usd"] is None
