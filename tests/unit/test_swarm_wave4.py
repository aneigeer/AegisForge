"""Wave 4 专项单测：SLA/计费口径与 L3-L4 自动授信安全门。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from core.errors import PolicyDeniedError
from core.security.models import Principal
from core.security.roles import Role
from core.swarm.change import SwarmChangeService
from core.swarm.sla import compute_sla, month_bounds


class _Events:
    def __init__(self) -> None:
        self.appended: list[dict[str, Any]] = []

    def append(self, **kwargs: Any) -> dict[str, Any]:
        self.appended.append(kwargs)
        return kwargs

    def types(self) -> list[str]:
        return [str(item["type"]) for item in self.appended]


# --------------------------------------------------------------------------
# SLA / 计费口径
# --------------------------------------------------------------------------
def test_sla_empty_period_is_unknown_not_zero() -> None:
    result = compute_sla([], target=0.99)
    assert result["runs_total"] == 0
    assert result["success_rate"] is None
    assert result["sla_met"] is None
    assert result["mttr_s"] is None
    assert result["cost_usd"] is None


def test_sla_counts_only_finished_runs_for_mttr() -> None:
    start = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    rows = [
        {"status": "SUCCEEDED", "started_at": start, "ended_at": start + timedelta(seconds=10),
         "tokens_used": 100, "tool_calls_used": 2, "cost_used": None, "cost_available": 0},
        {"status": "FAILED", "started_at": start, "ended_at": start + timedelta(seconds=30),
         "tokens_used": 50, "tool_calls_used": 1, "cost_used": None, "cost_available": 0},
        {"status": "RUNNING", "started_at": start, "ended_at": None,
         "tokens_used": 10, "tool_calls_used": 0, "cost_used": None, "cost_available": 0},
    ]
    result = compute_sla(rows, target=0.9)
    assert result["runs_total"] == 3
    assert result["success_rate"] == pytest.approx(1 / 3, rel=1e-3)
    assert result["sla_met"] is False
    assert result["finished_runs"] == 2
    assert result["mttr_s"] == 20.0, "只统计已结束 Run（10s 与 30s）"
    assert result["tokens_used"] == 160
    assert result["cost_usd"] is None, "全部 Run 成本未知时必须为 None"


def test_sla_sums_cost_only_from_known_rows() -> None:
    start = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    rows = [
        {"status": "SUCCEEDED", "started_at": start, "ended_at": start,
         "cost_used": 0.25, "cost_available": 1},
        {"status": "SUCCEEDED", "started_at": start, "ended_at": start,
         "cost_used": None, "cost_available": 0},
    ]
    result = compute_sla(rows, target=0.9)
    assert result["cost_usd"] == 0.25
    assert result["cost_known_runs"] == 1
    assert result["success_rate"] == 1.0
    assert result["sla_met"] is True


def test_month_bounds_rolls_over_year() -> None:
    start, end = month_bounds("2026-12")
    assert start == datetime(2026, 12, 1)
    assert end == datetime(2027, 1, 1)
    with pytest.raises(ValueError):
        month_bounds("2026/12")


# --------------------------------------------------------------------------
# L3/L4 自动授信安全门
# --------------------------------------------------------------------------
class _GateClient:
    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        self.policy = policy or {}
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
        if "JOIN dg_system.swarm_missions" in sql:
            import json

            return [{"policy_json": json.dumps(self.policy), "scope_json": "{}"}]
        if "SUM(CASE WHEN status" in sql:
            return [{"failed": 0, "recon": 0}]
        return []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        self.executed.append((sql, params))
        return 1


def _service(client: _GateClient, *, enabled: bool) -> tuple[SwarmChangeService, _Events]:
    events = _Events()
    service = SwarmChangeService(
        client=client,  # type: ignore[arg-type]
        tasks=object(),  # type: ignore[arg-type]
        approvals=object(),  # type: ignore[arg-type]
        orchestrator=object(),  # type: ignore[arg-type]
        audit=object(),  # type: ignore[arg-type]
        auto_approve_enabled=enabled,
    )
    service._events = events  # type: ignore[attr-defined]
    return service, events


def _principal() -> Principal:
    return Principal(user_id="u", tenant_id="t1", roles=(Role.OPERATOR,))


def test_auto_approve_is_denied_by_default() -> None:
    service, events = _service(_GateClient(), enabled=False)
    with pytest.raises(PolicyDeniedError) as exc:
        service._enforce_auto_approve(
            principal=_principal(),
            run_id="r1",
            tool_name="mysql.kill_query",
            params={"auto_approve": True},
            policy={"auto_approve": {"enabled": True}},
        )
    assert exc.value.details["reason"] == "SWARM_AUTO_APPROVE_DISABLED"
    assert "change.auto_approve_denied" in events.types()


def test_auto_approve_requires_mission_policy_opt_in() -> None:
    service, events = _service(_GateClient(), enabled=True)
    with pytest.raises(PolicyDeniedError) as exc:
        service._enforce_auto_approve(
            principal=_principal(),
            run_id="r1",
            tool_name="mysql.kill_query",
            params={"auto_approve": True},
            policy={},
        )
    assert exc.value.details["reason"] == "SWARM_AUTO_APPROVE_NOT_CONFIGURED"


def test_auto_approve_respects_risk_ceiling() -> None:
    service, events = _service(_GateClient(), enabled=True)
    with pytest.raises(PolicyDeniedError) as exc:
        service._enforce_auto_approve(
            principal=_principal(),
            run_id="r1",
            tool_name="mysql.kill_query",
            params={"auto_approve": True, "risk_level": "R3"},
            policy={"auto_approve": {"enabled": True, "max_risk": ["R1"]}},
        )
    assert "SWARM_AUTO_APPROVE_RISK_NOT_ALLOWED:R3" == exc.value.details["reason"]


def test_auto_approve_authorized_does_not_bypass_approval() -> None:
    service, events = _service(_GateClient(), enabled=True)
    service._enforce_auto_approve(
        principal=_principal(),
        run_id="r1",
        tool_name="mysql.kill_query",
        params={"auto_approve": True, "risk_level": "R1"},
        policy={"auto_approve": {"enabled": True, "max_risk": ["R1"]}},
    )
    assert "change.auto_approve_authorized" in events.types()
    # 只发事件，不建审批、不改任务状态
    assert not service._client.executed  # type: ignore[attr-defined]
