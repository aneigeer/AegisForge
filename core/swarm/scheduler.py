"""P2 常驻调度：cron Mission、Sentinel 健康心跳、日报指标聚合。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from core.errors import StateConflictError
from core.security.models import Principal
from core.security.roles import Role
from core.swarm.models import db_now
from core.swarm.orchestrator import SYSTEM_SCHEDULER_USER_ID, SwarmOrchestrator
from core.swarm.projector import SwarmProjector
from database.mysql.connection import MysqlClient

_MISSIONS = "dg_system.swarm_missions"
_RESIDENT = "dg_system.swarm_resident_status"
_METRICS = "dg_system.swarm_metrics_daily"
_RUNS = "dg_system.swarm_runs"
_DEFAULT_INTERVAL_S = 300


def _interval(trigger: dict[str, Any]) -> int | None:
    if str(trigger.get("type") or "manual") != "cron":
        return None
    try:
        value = int(trigger.get("interval_s") or _DEFAULT_INTERVAL_S)
    except (TypeError, ValueError):
        value = _DEFAULT_INTERVAL_S
    return max(60, min(value, 86_400))


class MissionScheduler:
    """只读/控制库调度；不调用模型。"""

    def __init__(self, client: MysqlClient, orchestrator: SwarmOrchestrator) -> None:
        self._client = client
        self._orchestrator = orchestrator

    def next_run_at(self, trigger: dict[str, Any], now=None):
        seconds = _interval(trigger)
        if seconds is None:
            return None
        return (now or db_now()) + timedelta(seconds=seconds)

    def create_default_schedule(self, tenant_id: str, mission_id: str) -> None:
        rows = self._client.fetch_all(
            f"SELECT trigger_json FROM {_MISSIONS} "
            "WHERE tenant_id = %s AND mission_id = %s",
            (tenant_id, mission_id),
        )
        if not rows:
            return
        import json

        trigger = rows[0].get("trigger_json") or {}
        if isinstance(trigger, str):
            trigger = json.loads(trigger)
        if _interval(trigger) is None:
            return
        next_at = self.next_run_at(trigger)
        self._client.execute(
            f"UPDATE {_MISSIONS} SET next_run_at = %s, updated_at = %s "
            "WHERE tenant_id = %s AND mission_id = %s",
            (next_at, db_now(), tenant_id, mission_id),
        )

    def tick(self, *, limit: int = 20) -> int:
        now = db_now()
        rows = self._client.fetch_all(
            f"SELECT mission_id, tenant_id, trigger_json FROM {_MISSIONS} "
            "WHERE status = 'ACTIVE' AND next_run_at IS NOT NULL AND next_run_at <= %s "
            "ORDER BY next_run_at ASC LIMIT %s",
            (now, max(1, min(limit, 100))),
            max_rows=max(1, min(limit, 100)),
        )
        started = 0
        import json

        for row in rows:
            tenant_id = str(row["tenant_id"])
            mission_id = str(row["mission_id"])
            trigger = row.get("trigger_json") or {}
            if isinstance(trigger, str):
                trigger = json.loads(trigger)
            interval = _interval(trigger)
            if interval is None:
                continue
            next_at = now + timedelta(seconds=interval)
            # 先推进 next_run_at，避免同一 tick 重复触发。
            self._client.execute(
                f"UPDATE {_MISSIONS} SET last_run_at = %s, next_run_at = %s, "
                "updated_at = %s WHERE tenant_id = %s AND mission_id = %s",
                (now, next_at, now, tenant_id, mission_id),
            )
            principal = Principal(
                user_id=SYSTEM_SCHEDULER_USER_ID,
                tenant_id=tenant_id,
                roles=(Role.SERVICE_WORKER,),
            )
            try:
                self._orchestrator.start_run(
                    principal=principal,
                    mission_id=mission_id,
                    trigger_payload={"source": "cron"},
                    # Wave 1 / G22：内部调度是唯一的系统 Principal 路径；
                    # 外部 HTTP 路由不传该参数，因此无法伪造系统身份触发 Run。
                    system_scheduler=True,
                )
                started += 1
            except StateConflictError:
                # 配额/并发限制：本轮跳过，下一窗口再试。
                continue
        return started


class ResidentProbe:
    """L0 规则心跳：只更新常驻健康态，不创建 Run、不调用模型。"""

    def __init__(self, client: MysqlClient) -> None:
        self._client = client

    def tick(self, *, tenants: list[str] | None = None) -> int:
        if tenants is None:
            rows = self._client.fetch_all(
                "SELECT tenant_id FROM dg_system.tenants WHERE status = 'ACTIVE' LIMIT 100",
                (),
                max_rows=100,
            )
            tenants = [str(row["tenant_id"]) for row in rows]
        now = db_now()
        touched = 0
        for tenant_id in tenants:
            active = self._client.fetch_all(
                f"SELECT COUNT(*) AS n FROM {_RUNS} WHERE tenant_id = %s "
                "AND status IN ('RUNNING','WAITING_APPROVAL')",
                (tenant_id,),
            )
            incidents = int(active[0]["n"]) if active else 0
            health = "DEGRADED" if incidents else "HEALTHY"
            affected = self._client.execute(
                f"UPDATE {_RESIDENT} SET health_status = %s, last_patrol_at = %s, "
                "active_incidents = %s, updated_at = %s WHERE tenant_id = %s",
                (health, now, incidents, now, tenant_id),
            )
            touched += max(1, affected)
        return touched


class MetricsAggregator:
    """把当日 Run 汇总为 swarm_metrics_daily；成本未知时保留 NULL。"""

    def __init__(self, client: MysqlClient) -> None:
        self._client = client

    def tick(self) -> int:
        now = db_now()
        day = now.date()
        rows = self._client.fetch_all(
            f"SELECT tenant_id, COUNT(*) AS runs_total, "
            "SUM(tokens_used) AS tokens_total, "
            "SUM(CASE WHEN cost_available = 1 THEN cost_used ELSE 0 END) AS cost_sum, "
            "SUM(CASE WHEN cost_available = 1 THEN 1 ELSE 0 END) AS cost_rows, "
            "AVG(TIMESTAMPDIFF(SECOND, started_at, COALESCE(ended_at, %s))) AS avg_seconds "
            f"FROM {_RUNS} WHERE started_at >= %s GROUP BY tenant_id",
            (now, f"{day.isoformat()} 00:00:00"),
            max_rows=200,
        )
        imported = 0
        for row in rows:
            # Wave 1 / G07：cost_usd 是**当日总成本**，不是"平均每 Run 成本"。
            # 只有存在"成本已知"的 Run 时才给数值；全为未知时保持 NULL（INV-06）。
            cost = (
                float(row["cost_sum"])
                if int(row["cost_rows"] or 0) > 0 and row.get("cost_sum") is not None
                else None
            )
            self._client.execute(
                f"INSERT INTO {_METRICS} "
                "(day, tenant_id, runs_total, auto_fixed, approval_wait_s_p95, "
                "mttr_s_p95, tokens_total, cost_usd, false_positive_rate) "
                "VALUES (%s,%s,%s,0,0,%s,%s,%s,0) "
                "ON DUPLICATE KEY UPDATE runs_total = VALUES(runs_total), "
                "tokens_total = VALUES(tokens_total), mttr_s_p95 = VALUES(mttr_s_p95), "
                "cost_usd = VALUES(cost_usd)",
                (
                    day,
                    str(row["tenant_id"]),
                    int(row["runs_total"] or 0),
                    int(row["avg_seconds"] or 0),
                    int(row["tokens_total"] or 0),
                    cost,
                ),
            )
            imported += 1
        return imported

    def recent(self, *, tenant_id: str, days: int = 7) -> list[dict[str, Any]]:
        return self._client.fetch_all(
            f"SELECT day, runs_total, auto_fixed, approval_wait_s_p95, mttr_s_p95, "
            f"tokens_total, cost_usd, false_positive_rate FROM {_METRICS} "
            "WHERE tenant_id = %s ORDER BY day DESC LIMIT %s",
            (tenant_id, max(1, min(days, 90))),
            max_rows=max(1, min(days, 90)),
        )


__all__ = ["MetricsAggregator", "MissionScheduler", "ResidentProbe"]
