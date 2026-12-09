"""Wave 3 专项单测：G20 配额、G12 Mission CRUD、G10 回放分页。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from core.errors import QuotaExceededError, RequestInvalidError
from core.security.models import Principal
from core.security.roles import Role
from core.swarm.models import MissionPatch, MissionView, db_now
from core.swarm.orchestrator import SwarmOrchestrator
from core.swarm.quota import SwarmDailyQuota


# --------------------------------------------------------------------------
# G20：日配额守卫
# --------------------------------------------------------------------------
class _QuotaClient:
    def __init__(self, *, tokens: int, cost: float | None, cost_rows: int) -> None:
        self.tokens = tokens
        self.cost = cost
        self.cost_rows = cost_rows
        self.queried = 0

    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
        self.queried += 1
        return [
            {"tokens": self.tokens, "cost": self.cost, "cost_rows": self.cost_rows}
        ]


def test_g20_daily_token_quota_blocks_before_call() -> None:
    client = _QuotaClient(tokens=100, cost=None, cost_rows=0)
    quota = SwarmDailyQuota(client, "t1", max_tokens=100, max_cost_usd=None)
    with pytest.raises(QuotaExceededError) as exc:
        quota.before_call()
    assert exc.value.details["reason"] == "SWARM_DAILY_TOKEN_QUOTA_EXCEEDED"
    assert client.queried == 1


def test_g20_daily_token_quota_allows_below_limit() -> None:
    SwarmDailyQuota(
        _QuotaClient(tokens=99, cost=None, cost_rows=0), "t1", max_tokens=100, max_cost_usd=None
    ).before_call()


def test_g20_cost_quota_only_when_cost_is_known() -> None:
    # 成本未知（cost_rows=0）时不得按未知值阻断（INV-06）
    SwarmDailyQuota(
        _QuotaClient(tokens=0, cost=None, cost_rows=0),
        "t1",
        max_tokens=0,
        max_cost_usd=0.01,
    ).before_call()

    client = _QuotaClient(tokens=0, cost=0.02, cost_rows=1)
    quota = SwarmDailyQuota(client, "t1", max_tokens=0, max_cost_usd=0.01)
    with pytest.raises(QuotaExceededError) as exc:
        quota.before_call()
    assert exc.value.details["reason"] == "SWARM_DAILY_COST_QUOTA_EXCEEDED"


def test_g20_record_tokens_is_noop_to_avoid_double_counting() -> None:
    client = _QuotaClient(tokens=1000, cost=None, cost_rows=0)
    quota = SwarmDailyQuota(client, "t1", max_tokens=10, max_cost_usd=None)
    quota.record_tokens(500)
    assert client.queried == 0, "记账只允许发生在 finish_task，不得在网关内二次累加"


# --------------------------------------------------------------------------
# G20 / G12：资产配额与 Mission CRUD
# --------------------------------------------------------------------------
def _mission_view(*, status: str = "ACTIVE", trigger: dict[str, Any] | None = None) -> MissionView:
    now = datetime.now(timezone.utc)
    return MissionView(
        mission_id="m1",
        tenant_id="t1",
        name="cron",
        status=status,
        trigger=trigger or {"type": "cron", "interval_s": 60},
        scope={"domains": ["database"], "assets": ["a1"]},
        policy={"autonomy_level": "L2", "approval_roles": ["Approver"]},
        created_by="u1",
        created_at=now,
        updated_at=now,
    )


class _MissionClient:
    def __init__(self, *, max_assets: int = 2, status: str = "ACTIVE") -> None:
        self.mission = _mission_view(status=status)
        self.max_assets = max_assets
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
        if "FROM dg_system.swarm_tenant_quotas" in sql:
            return [
                {
                    "max_concurrent_runs": 2,
                    "max_agents_per_run": 8,
                    "max_sse_connections": 10,
                    "max_daily_tokens": 500_000,
                    "max_daily_cost_usd": None,
                    "max_assets": self.max_assets,
                }
            ]
        if "FROM dg_system.swarm_missions" in sql and "trigger_json" in sql:
            m = self.mission
            return [
                {
                    "mission_id": m.mission_id,
                    "tenant_id": m.tenant_id,
                    "name": m.name,
                    "status": m.status,
                    "trigger_json": json.dumps(m.trigger),
                    "scope_json": json.dumps(m.scope),
                    "policy_json": json.dumps(m.policy),
                    "created_by": m.created_by,
                    "created_at": m.created_at,
                    "updated_at": m.updated_at,
                }
            ]
        if "COUNT(*) AS n" in sql:
            return [{"n": 0}]
        return []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        self.executed.append((sql, params))
        return 1


def _orch(client: _MissionClient) -> SwarmOrchestrator:
    o = SwarmOrchestrator.__new__(SwarmOrchestrator)
    o._client = client  # type: ignore[attr-defined]
    o.events = type("E", (), {"append": staticmethod(lambda **kw: kw)})()  # type: ignore[attr-defined]
    return o


def test_g20_create_mission_rejects_assets_over_quota() -> None:
    from core.swarm.models import MissionCreate

    client = _MissionClient(max_assets=1)
    orchestrator = _orch(client)
    with pytest.raises(QuotaExceededError) as exc:
        orchestrator.create_mission(
            principal=Principal(user_id="u", tenant_id="t1", roles=(Role.ADMINISTRATOR,)),
            body=MissionCreate(
                name="too-many",
                scope={"domains": ["database"], "assets": ["a1", "a2"]},
            ),
        )
    assert exc.value.details["reason"] == "SWARM_ASSET_QUOTA_EXCEEDED"
    assert exc.value.details["max_assets"] == 1


def test_g12_set_mission_status_archives_without_delete() -> None:
    client = _MissionClient()
    orchestrator = _orch(client)
    view = orchestrator.set_mission_status(
        principal=Principal(user_id="u", tenant_id="t1", roles=(Role.ADMINISTRATOR,)),
        mission_id="m1",
        status="archived",
    )
    assert view.status == "ACTIVE"  # Fake 未改行；这里只验证写入语句形态
    sqls = [sql for sql, _ in client.executed]
    assert any("SET status = %s" in sql for sql in sqls)
    assert not any("DELETE FROM" in sql for sql in sqls), "归档不得物理删除"


def test_g12_set_mission_status_rejects_unknown_status() -> None:
    orchestrator = _orch(_MissionClient())
    with pytest.raises(RequestInvalidError):
        orchestrator.set_mission_status(
            principal=Principal(user_id="u", tenant_id="t1", roles=(Role.ADMINISTRATOR,)),
            mission_id="m1",
            status="BROKEN",
        )


def test_g12_update_mission_recomputes_next_run_at_for_cron() -> None:
    client = _MissionClient()
    orchestrator = _orch(client)
    orchestrator.update_mission(
        principal=Principal(user_id="u", tenant_id="t1", roles=(Role.ADMINISTRATOR,)),
        mission_id="m1",
        body=MissionPatch(trigger={"type": "cron", "interval_s": 120}),
    )
    updates = [params for sql, params in client.executed if "next_run_at = %s" in sql]
    assert updates, client.executed
    assert updates[0][3] is not None, "cron Mission 必须重算 next_run_at"
    assert updates[0][0].count("interval_s") == 1


# --------------------------------------------------------------------------
# G10：回放分页
# --------------------------------------------------------------------------
class _PagedEvents:
    """模拟真实 list_after 语义：按 after_seq 过滤并遵守 limit。"""

    def __init__(self, total: int) -> None:
        self.rows = [
            {
                "seq": i,
                "type": "task.updated",
                "payload": {"swarm_task_id": f"t{i}", "node_key": f"n{i}", "status": "READY"},
                "created_at": "t",
            }
            for i in range(total)
        ]
        self.calls = 0

    def list_after(self, *, after_seq: int, limit: int, **kwargs: Any):
        self.calls += 1
        return [row for row in self.rows if row["seq"] > after_seq][:limit]

    def iter_after(self, **kwargs: Any):
        from core.swarm.projector import SwarmEventStore

        return SwarmEventStore.iter_after(self, **kwargs)  # type: ignore[arg-type]


def test_g10_snapshot_at_reads_beyond_two_thousand_events() -> None:
    from core.swarm.projector import SwarmProjector

    events = _PagedEvents(total=3_500)
    projector = SwarmProjector.__new__(SwarmProjector)
    projector._events = events  # type: ignore[attr-defined]

    graph = projector.snapshot_at(tenant_id="t1", run_id="r1", seq=3_200)
    assert graph.seq == 3_200
    assert len(graph.tasks) == 3_201, "必须完整重建 0..3200 的任务状态"
    assert events.calls >= 4, f"应分页读取，实际只查了 {events.calls} 次"


def test_g10_verify_chain_pages_through_all_events() -> None:
    from core.swarm.projector import SwarmProjector, ZERO_HASH, swarm_event_hash

    class _ChainEvents:
        def __init__(self, total: int) -> None:
            self.rows: list[dict[str, Any]] = []
            previous = ZERO_HASH
            created = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
            for i in range(total):
                payload = {"i": i}
                digest = swarm_event_hash(
                    tenant_id="t1",
                    run_id="r1",
                    seq=i,
                    event_type="task.updated",
                    actor_agent_id=None,
                    correlation_id=None,
                    payload=payload,
                    created_at=created,
                    previous_event_hash=previous,
                )
                self.rows.append(
                    {
                        "seq": i,
                        "type": "task.updated",
                        "payload": payload,
                        "payload_json": payload,
                        "created_at": created,
                        "previous_event_hash": previous,
                        "event_hash": digest,
                        "tenant_id": "t1",
                        "run_id": "r1",
                        "actor_agent_id": None,
                        "correlation_id": None,
                    }
                )
                previous = digest

        def list_after(self, *, after_seq: int, limit: int, **kwargs: Any):
            return [row for row in self.rows if row["seq"] > after_seq][:limit]

        def iter_after(self, **kwargs: Any):
            from core.swarm.projector import SwarmEventStore

            return SwarmEventStore.iter_after(self, **kwargs)  # type: ignore[arg-type]

    from core.swarm.projector import SwarmEventStore

    events = _ChainEvents(total=2_500)
    verification = SwarmEventStore.verify_chain(events, tenant_id="t1", run_id="r1")  # type: ignore[arg-type]
    assert verification.ok is True
    assert verification.checked == 2_500
