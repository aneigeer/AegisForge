"""Wave 2 / G13：L0 确定性规则哨兵（零 LLM、零误报风暴）。

设计要点（与 `specs/蜂群缺陷解决方法与执行规格_v1.2.json` G13 对齐）：

- 只做**确定性规则探针**：经 017 只读派发队列取观测数据，不经模型、不碰目标库凭据；
- 连续 **2 个采样周期**越限（或首采即 P0）才建 Run，避免抖动误报；
- 去重键 `sha256(tenant_id + asset_id + symptom_code)`：同一症状 10 分钟内只保留一个 Run；
- 风暴熔断：单租户 1 分钟内越限 > 20 次，合并成一条批处理分诊 Run 并记告警；
- 健康基线：无越限则**零 Run、零 Token**。

口径限制（不做假）：当前实现只内建 `get_locks` 这一条规则（`lock_status='WAITING'` 且
会话存活 >= 10s 的会话数）。连接池使用率、主从延迟、Pod CrashLoop 等维度需要各自的
只读探针工具，未接入前一律返回 UNKNOWN（不越限、不建 Run），绝不用估算值冒充实测。
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Mapping

from core.security.models import Principal
from core.security.roles import Role
from core.swarm.models import MissionCreate, db_now
from core.swarm.orchestrator import SwarmOrchestrator
from database.mysql.connection import MysqlClient

_RUNS = "dg_system.swarm_runs"
_MISSIONS = "dg_system.swarm_missions"
_RESIDENT = "dg_system.swarm_resident_status"
_TENANTS = "dg_system.tenants"

#: 同一症状的去重窗口（秒）。
DEDUP_WINDOW_S = 600
#: 单租户 1 分钟内越限事件超过该值即熔断为批处理 Run。
STORM_LIMIT = 20
STORM_WINDOW_S = 60
#: 连续越限确认轮数（P0 症状可显式配 1）。
DEFAULT_CONSECUTIVE = 2


def dedup_key(tenant_id: str, asset_id: str | None, symptom_code: str) -> str:
    """去重键：同一租户 + 资产 + 症状在窗口内只允许一个活跃 Run。"""
    raw = f"{tenant_id}|{asset_id or '-'}|{symptom_code}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class SentinelRule:
    """一条确定性规则：工具 + 阈值 + 结果解析。"""

    code: str
    symptom: str
    tool_name: str
    extract: Callable[[Mapping[str, Any]], float | None]
    threshold: float = 1.0
    params: Mapping[str, Any] = field(default_factory=dict)
    consecutive: int = DEFAULT_CONSECUTIVE
    #: 该规则所依赖的只读工具是否已接入；False 时探测器直接判 UNKNOWN。
    supported: bool = True


def count_waiting_locks(data: Mapping[str, Any]) -> float | None:
    """统计"处于 WAITING 且会话已存活 >= 10s"的锁会话数。

    口径说明：`session_time_seconds` 是该会话在服务端的存活时长，不是锁等待精确时长；
    作为 L0 粗筛可用，但不能当成精确等待时间对外表述。
    """
    locks = data.get("locks")
    if not isinstance(locks, list):
        return None
    total = 0
    for row in locks:
        if not isinstance(row, Mapping):
            continue
        if str(row.get("lock_status") or "").upper() != "WAITING":
            continue
        try:
            session_time = float(row.get("session_time_seconds") or 0)
        except (TypeError, ValueError):
            continue
        if session_time >= 10:
            total += 1
    return float(total)


DEFAULT_RULES: tuple[SentinelRule, ...] = (
    SentinelRule(
        code="LOCK_WAIT_10S",
        symptom="lock_wait",
        tool_name="get_locks",
        extract=count_waiting_locks,
        threshold=1.0,
        params={"limit": 100},
    ),
)


class SentinelProbe:
    """按规则巡检；只有确认越限时才通过 Orchestrator 建 Run。"""

    def __init__(
        self,
        client: MysqlClient,
        orchestrator: SwarmOrchestrator,
        *,
        queue: Any | None = None,
        rules: Iterable[SentinelRule] = DEFAULT_RULES,
        dispatch_timeout_s: float = 10.0,
        dedup_window_s: int = DEDUP_WINDOW_S,
        storm_limit: int = STORM_LIMIT,
        storm_window_s: int = STORM_WINDOW_S,
        clock: Callable[[], datetime] = db_now,
    ) -> None:
        self._client = client
        self._orchestrator = orchestrator
        self._queue = queue
        self._rules = tuple(rules)
        self._dispatch_timeout_s = float(dispatch_timeout_s)
        self._dedup_window_s = int(dedup_window_s)
        self._storm_limit = int(storm_limit)
        self._storm_window_s = int(storm_window_s)
        self._clock = clock
        # 连续越限计数：{(tenant, asset, rule_code): 次数}
        self._streaks: dict[tuple[str, str | None, str], int] = defaultdict(int)
        # 熔断窗口内的越限时间戳：{tenant: [datetime, ...]}
        self._breaches: dict[str, list[datetime]] = defaultdict(list)
        self._mission_cache: dict[tuple[str, str | None], str] = {}
        # 已为哪个"分钟桶"建过批处理 Run（同分钟内不再重复建）。
        self._storm_runs: dict[str, str] = {}

    # ---- 观测 ----------------------------------------------------------
    def _observe(self, tenant_id: str, asset_id: str | None, rule: SentinelRule) -> float | None:
        if not rule.supported or self._queue is None:
            return None
        params = dict(rule.params)
        if asset_id:
            params.setdefault("database_name", asset_id)
        request_id = self._queue.enqueue(
            tenant_id=tenant_id,
            task_id=f"sentinel:{rule.code}",
            tool_name=rule.tool_name,
            params=params,
            engine="mysql",
            requested_by="sentinel",
        )
        result = self._queue.wait_for_response(request_id, timeout_s=self._dispatch_timeout_s)
        status = str(getattr(getattr(result, "status", None), "value", getattr(result, "status", "")))
        if status not in ("success", "partial"):
            # UNKNOWN：探针不可用/超时，不越限、不建 Run（绝不估算）。
            return None
        data = getattr(result, "data", None)
        if not isinstance(data, Mapping):
            return None
        try:
            return rule.extract(data)
        except Exception:  # noqa: BLE001 - 解析失败等同 UNKNOWN
            return None

    # ---- 去重 / 熔断 ---------------------------------------------------
    def _has_recent_run(self, tenant_id: str, key: str, now: datetime) -> bool:
        rows = self._client.fetch_all(
            f"SELECT run_id FROM {_RUNS} WHERE tenant_id = %s AND dedup_key = %s "
            "AND started_at >= %s LIMIT 1",
            (tenant_id, key, now - timedelta(seconds=self._dedup_window_s)),
        )
        return bool(rows)

    def _storm_tripped(self, tenant_id: str, now: datetime) -> bool:
        window_start = now - timedelta(seconds=self._storm_window_s)
        recent = [item for item in self._breaches[tenant_id] if item >= window_start]
        self._breaches[tenant_id] = recent
        return len(recent) > self._storm_limit

    # ---- 建 Run --------------------------------------------------------
    def _ensure_mission(self, tenant_id: str, asset_id: str | None) -> str:
        cache_key = (tenant_id, asset_id)
        if cache_key in self._mission_cache:
            return self._mission_cache[cache_key]
        name = "__sentinel__" if asset_id is None else f"__sentinel__:{asset_id}"
        rows = self._client.fetch_all(
            f"SELECT mission_id FROM {_MISSIONS} WHERE tenant_id = %s AND name = %s LIMIT 1",
            (tenant_id, name),
        )
        if rows:
            mission_id = str(rows[0]["mission_id"])
        else:
            principal = Principal(
                user_id="system:sentinel",
                tenant_id=tenant_id,
                roles=(Role.SERVICE_WORKER,),
            )
            scope: dict[str, Any] = {"domains": ["database"]}
            if asset_id:
                scope["assets"] = [asset_id]
            view = self._orchestrator.create_mission(
                principal=principal,
                body=MissionCreate(
                    name=name,
                    scope=scope,
                    policy={"autonomy_level": "L1", "approval_roles": ["Approver"]},
                ),
            )
            mission_id = view.mission_id
        self._mission_cache[cache_key] = mission_id
        return mission_id

    def _open_run(
        self,
        tenant_id: str,
        *,
        asset_id: str | None,
        rule: SentinelRule,
        observed: float,
        key: str,
        batch: bool = False,
    ) -> dict[str, Any] | None:
        mission_id = self._ensure_mission(tenant_id, asset_id)
        principal = Principal(
            user_id="system:sentinel",
            tenant_id=tenant_id,
            roles=(Role.SERVICE_WORKER,),
        )
        return self._orchestrator.start_run(
            principal=principal,
            mission_id=mission_id,
            trigger_payload={
                "source": "sentinel",
                "symptom": rule.symptom,
                "rule": rule.code,
                "asset_id": asset_id,
                "observed": observed,
                "threshold": rule.threshold,
                "batch": batch,
            },
            system_scheduler=True,
            dedup_key=key,
            trigger_type="slo" if batch else "event",
        )

    # ---- 主循环 --------------------------------------------------------
    def tick(self, *, tenants: list[str] | None = None) -> int:
        now = self._clock()
        if tenants is None:
            rows = self._client.fetch_all(
                f"SELECT tenant_id FROM {_TENANTS} WHERE status = 'ACTIVE' LIMIT 100",
                (),
                max_rows=100,
            )
            tenants = [str(row["tenant_id"]) for row in rows]
        created = 0
        for tenant_id in tenants:
            assets = self._assets_of(tenant_id)
            for asset_id in assets:
                for rule in self._rules:
                    observed = self._observe(tenant_id, asset_id, rule)
                    if observed is None or observed < rule.threshold:
                        self._streaks[(tenant_id, asset_id, rule.code)] = 0
                        continue
                    key_state = (tenant_id, asset_id, rule.code)
                    self._streaks[key_state] += 1
                    self._breaches[tenant_id].append(now)
                    if self._streaks[key_state] < max(1, int(rule.consecutive)):
                        continue
                    key = dedup_key(tenant_id, asset_id, rule.code)
                    if self._has_recent_run(tenant_id, key, now):
                        continue
                    if self._storm_tripped(tenant_id, now):
                        batch_key = f"storm:{tenant_id}:{now.strftime('%Y%m%d%H%M')}"
                        if self._storm_runs.get(tenant_id) == batch_key:
                            continue
                        self._storm_runs[tenant_id] = batch_key
                        if not self._has_recent_run(tenant_id, batch_key, now):
                            self._open_run(
                                tenant_id,
                                asset_id=None,
                                rule=rule,
                                observed=observed,
                                key=batch_key,
                                batch=True,
                            )
                            created += 1
                        # 熔断期间本分钟内所有后续越限都并入这条批处理 Run。
                        continue
                    run = self._open_run(
                        tenant_id,
                        asset_id=asset_id,
                        rule=rule,
                        observed=observed,
                        key=key,
                    )
                    if run is not None:
                        created += 1
            self._persist(tenant_id, now)
        return created

    def _assets_of(self, tenant_id: str) -> list[str | None]:
        rows = self._client.fetch_all(
            f"SELECT scope_json FROM {_MISSIONS} WHERE tenant_id = %s AND status = 'ACTIVE' "
            "AND name NOT LIKE '__sentinel__%' LIMIT 50",
            (tenant_id,),
            max_rows=50,
        )
        assets: list[str] = []
        for row in rows:
            raw = row.get("scope_json")
            if isinstance(raw, str):
                try:
                    scope = json.loads(raw)
                except json.JSONDecodeError:
                    continue
            elif isinstance(raw, Mapping):
                scope = dict(raw)
            else:
                continue
            for item in scope.get("assets") or []:
                text = str(item)
                if text and text not in assets:
                    assets.append(text)
        if not assets:
            return []
        return assets[:50]

    def _persist(self, tenant_id: str, now: datetime) -> None:
        summary = {
            "rules": [rule.code for rule in self._rules],
            "pending_streaks": {
                f"{asset or '-'}:{code}": count
                for (tenant, asset, code), count in self._streaks.items()
                if tenant == tenant_id and count > 0
            },
            "last_probe_at": now.isoformat(),
        }
        self._client.execute(
            f"UPDATE {_RESIDENT} SET last_patrol_at = %s, summary_json = %s, updated_at = %s "
            "WHERE tenant_id = %s AND role_id = 'SENTINEL'",
            (now, json.dumps(summary, ensure_ascii=False, sort_keys=True), now, tenant_id),
        )


__all__ = [
    "DEDUP_WINDOW_S",
    "DEFAULT_RULES",
    "STORM_LIMIT",
    "SentinelProbe",
    "SentinelRule",
    "count_waiting_locks",
    "dedup_key",
]
