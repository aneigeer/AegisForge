"""P0 蜂群 API 烟测（使用 dev_local 管理员 + 已迁移控制库）。"""

from __future__ import annotations

from uuid import uuid4

from fastapi.testclient import TestClient

from apps.api.main import create_app
from core.config import get_settings
from database.mysql.connection import MysqlClient
import os
import pytest


def test_swarm_mission_run_graph_kill(monkeypatch) -> None:
    monkeypatch.setenv("DG_AUTH_MODE", "dev_local")
    get_settings.cache_clear()
    try:
        _run_swarm_mission_run_graph_kill()
    finally:
        get_settings.cache_clear()


def _run_swarm_mission_run_graph_kill() -> None:
    settings = get_settings()
    dsn = (
        os.environ.get("DG_ADMIN_DSN", "").strip()
        or (settings.admin_dsn.get_secret_value() if settings.admin_dsn else "")
    )
    if not dsn:
        pytest.skip("需要 DG_ADMIN_DSN 提升测试租户配额")
    root = MysqlClient(dsn, database_id="dg_admin", read_only=False)
    root.execute(
        "UPDATE dg_system.swarm_tenant_quotas SET max_concurrent_runs = 100 "
        "WHERE tenant_id = 'tenant_local'"
    )
    root.close()
    with TestClient(create_app()) as client:
        suffix = uuid4().hex[:8]
        created = client.post(
            "/v1/swarm/missions",
            json={
                "name": f"api-{suffix}",
                "scope": {"domains": ["database"], "assets": ["a1", "a2"]},
                "policy": {"autonomy_level": "L2", "approval_roles": ["Approver"]},
            },
        )
        assert created.status_code == 200, created.text
        mission_id = created.json()["mission_id"]
        run = client.post(f"/v1/swarm/missions/{mission_id}/run", json={})
        assert run.status_code == 200, run.text
        run_id = run.json()["run_id"]
        graph = client.get(f"/v1/swarm/runs/{run_id}/graph")
        assert graph.status_code == 200, graph.text
        assert graph.json()["run_id"] == run_id
        assert len(graph.json()["tasks"]) >= 5
        replay = client.get(f"/v1/swarm/runs/{run_id}/graph?seq=0")
        assert replay.status_code == 200, replay.text
        assert replay.json()["seq"] == 0
        metrics = client.get("/v1/swarm/metrics?days=7")
        assert metrics.status_code == 200, metrics.text
        event_rows = client.get(f"/v1/swarm/runs/{run_id}/events?limit=200")
        assert event_rows.status_code == 200, event_rows.text
        assert event_rows.json() and event_rows.json()[0]["seq"] == 0
        with client.stream(
            "GET", f"/v1/swarm/runs/{run_id}/stream?since_seq=0"
        ) as response:
            assert response.status_code == 200
            first_lines = []
            for line in response.iter_lines():
                first_lines.append(line)
                if len(first_lines) >= 3:
                    break
            assert any("run.snapshot" in line for line in first_lines)
        killed = client.post(
            f"/v1/swarm/runs/{run_id}/kill", json={"reason": "api-test"}
        )
        assert killed.status_code == 200, killed.text
        assert killed.json()["status"] == "KILLED"
