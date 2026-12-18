"""Wave 3 / G20：租户日配额守卫（模型调用前 fail closed）。

与 `core/models/quota.py` 的 BYOK 计数配额不同：这里读的是 **蜂群 Run 的真实用量**
（`swarm_runs.tokens_used` / `cost_used`），因为蜂群的成本/Token 记账发生在
`finish_task`，不在网关内部累加。

纪律：
- 只在 `before_call()` 判定，超限直接抛 `QuotaExceededError`（429 / QUOTA_EXCEEDED）；
- `record_tokens()` 故意不记账：记账唯一入口是 `SwarmOrchestrator.finish_task`，
  避免同一笔用量被重复累加；
- 未配置成本上限（NULL）时不判成本；当日成本未知（cost_available=0）时也不判，
  绝不用估算值触发阻断（INV-06）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

from core.errors import QuotaExceededError
from core.primitives import QuotaGuardProtocol
from core.swarm.models import db_now

_RUNS = "dg_system.swarm_runs"


def _day_start(now: datetime) -> datetime:
    """当日 00:00:00（naive UTC，与控制库写入口径一致）。"""
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


class SwarmDailyQuota(QuotaGuardProtocol):
    """按租户当日累计用量阻断模型调用。"""

    def __init__(
        self,
        client: Any,
        tenant_id: str,
        *,
        max_tokens: int,
        max_cost_usd: float | None,
        clock: Callable[[], datetime] = db_now,
    ) -> None:
        self._client = client
        self._tenant_id = tenant_id
        self._max_tokens = int(max_tokens or 0)
        self._max_cost_usd = max_cost_usd
        self._clock = clock

    def usage_today(self) -> tuple[int, float | None]:
        now = self._clock()
        rows = self._client.fetch_all(
            f"SELECT SUM(tokens_used) AS tokens, "
            "SUM(CASE WHEN cost_available = 1 THEN cost_used ELSE 0 END) AS cost, "
            "SUM(CASE WHEN cost_available = 1 THEN 1 ELSE 0 END) AS cost_rows "
            f"FROM {_RUNS} WHERE tenant_id = %s AND started_at >= %s",
            (self._tenant_id, _day_start(now)),
            max_rows=1,
        )
        if not rows:
            return 0, None
        row = dict(rows[0])
        tokens = int(row.get("tokens") or 0)
        cost: float | None = None
        if int(row.get("cost_rows") or 0) > 0 and row.get("cost") is not None:
            cost = float(row["cost"])
        return tokens, cost

    def before_call(self) -> None:
        tokens, cost = self.usage_today()
        if self._max_tokens > 0 and tokens >= self._max_tokens:
            raise QuotaExceededError(
                "租户当日 Token 配额已耗尽",
                details={
                    "reason": "SWARM_DAILY_TOKEN_QUOTA_EXCEEDED",
                    "tenant_id": self._tenant_id,
                    "max_daily_tokens": self._max_tokens,
                    "tokens_used_today": tokens,
                },
            )
        if (
            self._max_cost_usd is not None
            and cost is not None
            and float(cost) >= float(self._max_cost_usd)
        ):
            raise QuotaExceededError(
                "租户当日成本配额已耗尽",
                details={
                    "reason": "SWARM_DAILY_COST_QUOTA_EXCEEDED",
                    "tenant_id": self._tenant_id,
                    "max_daily_cost_usd": float(self._max_cost_usd),
                    "cost_used_today": float(cost),
                },
            )

    def record_tokens(self, tokens: int) -> None:
        """记账由 `finish_task` 统一完成；此处不累加（防重复计费）。"""
        return None


def utc_today_start() -> datetime:
    return _day_start(datetime.now(timezone.utc).replace(tzinfo=None))


__all__ = ["SwarmDailyQuota", "utc_today_start"]
