"""G24 蜂群短时 soak：循环 Mission Run → 图查询 → Kill，统计成功率与 P95 延迟。

用法：``python scripts/soak_swarm.py --iterations 20``
依赖：control_db 已启动、DG_ADMIN_DSN 可提升测试租户并发配额。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps.api.main import create_app
from core.config import get_settings
from database.mysql.connection import MysqlClient
from fastapi.testclient import TestClient


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(len(ordered) * p))
    return round(ordered[idx], 1)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=20)
    parser.add_argument("--tenant", default="tenant_local")
    parser.add_argument("--output", default="runs/soak_report.json")
    args = parser.parse_args()

    settings = get_settings()
    admin = (
        settings.admin_dsn.get_secret_value()
        if settings.admin_dsn
        else os.environ.get("DG_ADMIN_DSN", "")
    )
    elevated = False
    if admin:
        root = MysqlClient(admin, database_id="dg_admin", read_only=False)
        try:
            root.execute(
                "UPDATE dg_system.swarm_tenant_quotas SET max_concurrent_runs = 100 "
                "WHERE tenant_id = %s",
                (args.tenant,),
            )
            elevated = True
        finally:
            root.close()

    create_ms: list[float] = []
    graph_ms: list[float] = []
    kill_ms: list[float] = []
    failures: list[dict[str, object]] = []
    completed = 0

    with TestClient(create_app()) as client:
        suffix = uuid.uuid4().hex[:8]
        mission = client.post(
            "/v1/swarm/missions",
            json={
                "name": f"soak-{suffix}",
                "scope": {"domains": ["database"], "assets": ["a1", "a2"]},
                "policy": {"autonomy_level": "L2", "approval_roles": ["Approver"]},
            },
        )
        if mission.status_code != 200:
            print(
                json.dumps(
                    {
                        "error": "mission_create_failed",
                        "status": mission.status_code,
                        "body": mission.text[:300],
                    },
                    ensure_ascii=False,
                )
            )
            return 1
        mission_id = mission.json()["mission_id"]

        for i in range(args.iterations):
            t0 = time.perf_counter()
            created = client.post(f"/v1/swarm/missions/{mission_id}/run", json={})
            if created.status_code != 200:
                failures.append(
                    {"iter": i, "stage": "run", "status": created.status_code}
                )
                continue
            create_ms.append((time.perf_counter() - t0) * 1000)
            run_id = created.json()["run_id"]

            t0 = time.perf_counter()
            graph = client.get(f"/v1/swarm/runs/{run_id}/graph")
            if graph.status_code != 200:
                failures.append(
                    {"iter": i, "stage": "graph", "status": graph.status_code}
                )
            else:
                graph_ms.append((time.perf_counter() - t0) * 1000)

            t0 = time.perf_counter()
            killed = client.post(
                f"/v1/swarm/runs/{run_id}/kill", json={"reason": "soak"}
            )
            if killed.status_code != 200:
                failures.append(
                    {"iter": i, "stage": "kill", "status": killed.status_code}
                )
            else:
                kill_ms.append((time.perf_counter() - t0) * 1000)
            completed += 1

    report = {
        "iterations": args.iterations,
        "completed": completed,
        "failure_count": len(failures),
        "failures": failures[:20],
        "quota_elevated": elevated,
        "latency_ms": {
            "create": {"p50": _pct(create_ms, 0.5), "p95": _pct(create_ms, 0.95)},
            "graph": {"p50": _pct(graph_ms, 0.5), "p95": _pct(graph_ms, 0.95)},
            "kill": {"p50": _pct(kill_ms, 0.5), "p95": _pct(kill_ms, 0.95)},
        },
    }
    out = ROOT / args.output
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not failures else 2


if __name__ == "__main__":
    raise SystemExit(main())
