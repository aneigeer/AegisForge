"""Wave 4：SLA 月报与用量计费汇总（只报实测值，不估算）。

口径纪律：
- 成功率只在有 Run 时分母非零时给出；无 Run 返回 `None`，不写 0.0 冒充"全失败"；
- MTTR 只统计**已结束**的 Run（`ended_at` 非空），未结束的不计入；
- 成本只在 `cost_available=1` 的 Run 上求和；全为未知时返回 `None`（INV-06）；
- 不产出"可用性/uptime"这类需要持续探测才能得到的数据。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

from core.swarm.models import db_now

_RUNS = "dg_system.swarm_runs"
_TERMINAL = ("SUCCEEDED", "FAILED", "KILLED", "NEEDS_RECONCILIATION")


def _as_dict(row: Any) -> dict[str, Any]:
    return dict(row) if not isinstance(row, dict) else row


def compute_sla(runs: Iterable[Mapping[str, Any]], *, target: float = 0.99) -> dict[str, Any]:
    """按 Run 行计算 SLA 指标（纯函数，便于单测）。"""
    rows = [_as_dict(row) for row in runs]
    by_status: dict[str, int] = {}
    durations: list[float] = []
    tokens = 0
    tool_calls = 0
    cost_sum = 0.0
    cost_known = 0
    for row in rows:
        status = str(row.get("status") or "UNKNOWN")
        by_status[status] = by_status.get(status, 0) + 1
        tokens += int(row.get("tokens_used") or 0)
        tool_calls += int(row.get("tool_calls_used") or 0)
        if int(row.get("cost_available") or 0) == 1 and row.get("cost_used") is not None:
            cost_sum += float(row["cost_used"])
            cost_known += 1
        started = row.get("started_at")
        ended = row.get("ended_at")
        if isinstance(started, datetime) and isinstance(ended, datetime):
            durations.append(max(0.0, (ended - started).total_seconds()))
    total = len(rows)
    succeeded = by_status.get("SUCCEEDED", 0)
    success_rate = (succeeded / total) if total else None
    return {
        "runs_total": total,
        "by_status": by_status,
        "success_rate": None if success_rate is None else round(success_rate, 4),
        "mttr_s": round(sum(durations) / len(durations), 1) if durations else None,
        "finished_runs": len(durations),
        "tokens_used": tokens,
        "tool_calls_used": tool_calls,
        "cost_usd": round(cost_sum, 4) if cost_known else None,
        "cost_known_runs": cost_known,
        "sla_target": float(target),
        "sla_met": (
            None
            if success_rate is None
            else bool(success_rate >= float(target))
        ),
    }


def month_bounds(month: str) -> tuple[datetime, datetime]:
    """`YYYY-MM` -> [当月 00:00, 次月 00:00)（naive UTC，与控制库写入口径一致）。"""
    try:
        first = datetime.strptime(month, "%Y-%m")
    except ValueError as exc:
        raise ValueError("month 必须形如 YYYY-MM") from exc
    if first.month == 12:
        following = first.replace(year=first.year + 1, month=1)
    else:
        following = first.replace(month=first.month + 1)
    return first, following


class SlaReporter:
    """SLA 月报与用量汇总查询。"""

    def __init__(self, client: Any, *, target: float = 0.99) -> None:
        self._client = client
        self._target = float(target)

    def monthly(self, *, tenant_id: str, month: str) -> dict[str, Any]:
        start, end = month_bounds(month)
        rows = self._client.fetch_all(
            f"SELECT status, started_at, ended_at, tokens_used, tool_calls_used, "
            f"cost_used, cost_available FROM {_RUNS} "
            "WHERE tenant_id = %s AND started_at >= %s AND started_at < %s "
            "ORDER BY started_at ASC",
            (tenant_id, start, end),
            max_rows=5_000,
        )
        summary = compute_sla(rows, target=self._target)
        summary.update(
            {
                "tenant_id": tenant_id,
                "month": month,
                "period_start": start.isoformat(),
                "period_end": end.isoformat(),
                "generated_at": db_now().isoformat(),
            }
        )
        return summary

    def billing(self, *, tenant_id: str, days: int = 30) -> dict[str, Any]:
        window = max(1, min(int(days), 366))
        since = db_now() - timedelta(days=window)
        rows = self._client.fetch_all(
            f"SELECT DATE(started_at) AS day, COUNT(*) AS runs, "
            "SUM(tokens_used) AS tokens, SUM(tool_calls_used) AS tool_calls, "
            "SUM(CASE WHEN cost_available = 1 THEN cost_used ELSE 0 END) AS cost, "
            "SUM(CASE WHEN cost_available = 1 THEN 1 ELSE 0 END) AS cost_rows "
            f"FROM {_RUNS} WHERE tenant_id = %s AND started_at >= %s "
            "GROUP BY DATE(started_at) ORDER BY day ASC",
            (tenant_id, since),
            max_rows=window,
        )
        items: list[dict[str, Any]] = []
        total_tokens = 0
        total_calls = 0
        total_cost = 0.0
        known_rows = 0
        for row in rows:
            item = dict(row)
            tokens = int(item.get("tokens") or 0)
            calls = int(item.get("tool_calls") or 0)
            cost_rows = int(item.get("cost_rows") or 0)
            cost = float(item["cost"]) if cost_rows and item.get("cost") is not None else None
            items.append(
                {
                    "day": str(item["day"]),
                    "runs": int(item.get("runs") or 0),
                    "tokens_used": tokens,
                    "tool_calls_used": calls,
                    "cost_usd": cost,
                }
            )
            total_tokens += tokens
            total_calls += calls
            known_rows += cost_rows
            if cost is not None:
                total_cost += cost
        return {
            "tenant_id": tenant_id,
            "window_days": window,
            "items": items,
            "totals": {
                "runs": sum(item["runs"] for item in items),
                "tokens_used": total_tokens,
                "tool_calls_used": total_calls,
                "cost_usd": round(total_cost, 4) if known_rows else None,
                "cost_known_runs": known_rows,
            },
            "generated_at": db_now().isoformat(),
        }


__all__ = ["SlaReporter", "compute_sla", "month_bounds"]
