"""Wave 2 / G13 专项单测：L0 规则哨兵（连续确认 / 去重 / 熔断 / 零 Run 基线）。"""

from __future__ import annotations

import json
from typing import Any

from core.swarm.sentinel import SentinelProbe, count_waiting_locks, dedup_key


class _Orchestrator:
    def __init__(self) -> None:
        self.runs: list[dict[str, Any]] = []

    def create_mission(self, *, principal: Any, body: Any) -> Any:
        return type("Mission", (), {"mission_id": f"mission-{body.name}"})()

    def start_run(self, **kwargs: Any) -> dict[str, Any]:
        self.runs.append(kwargs)
        return {"run_id": f"run-{len(self.runs)}"}


class _Queue:
    def __init__(self, locks: list[dict[str, Any]] | None = None, *, status: str = "success") -> None:
        self._locks = locks or []
        self._status = status
        self.enqueued = 0

    def enqueue(self, **kwargs: Any) -> str:
        self.enqueued += 1
        return f"req-{self.enqueued}"

    def wait_for_response(self, request_id: str, *, timeout_s: float = 10.0) -> Any:
        return type(
            "Result",
            (),
            {
                "status": type("S", (), {"value": self._status})(),
                "data": {"locks": self._locks},
            },
        )()


class _Client:
    def __init__(self, *, assets: list[str], dedup_hit: bool = False) -> None:
        self._assets = assets
        self._dedup_hit = dedup_hit
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
        if "FROM dg_system.tenants" in sql:
            return [{"tenant_id": "t1"}]
        if "name NOT LIKE '__sentinel__%'" in sql:
            return [{"scope_json": json.dumps({"assets": self._assets})}]
        if "FROM dg_system.swarm_missions WHERE tenant_id = %s AND name" in sql:
            return []
        if "dedup_key" in sql:
            return [{"run_id": "existing"}] if self._dedup_hit else []
        return []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        self.executed.append((sql, params))
        return 1


def _probe(client: _Client, queue: _Queue, orch: _Orchestrator) -> SentinelProbe:
    return SentinelProbe(client, orch, queue=queue, dispatch_timeout_s=1.0)  # type: ignore[arg-type]


def _waiting_locks(count: int) -> list[dict[str, Any]]:
    return [{"lock_status": "WAITING", "session_time_seconds": 12} for _ in range(count)]


def test_count_waiting_locks_only_counts_waiting_and_old_sessions() -> None:
    data = {
        "locks": [
            {"lock_status": "WAITING", "session_time_seconds": 12},
            {"lock_status": "WAITING", "session_time_seconds": 3},
            {"lock_status": "GRANTED", "session_time_seconds": 30},
            {"lock_status": "WAITING", "session_time_seconds": None},
        ]
    }
    assert count_waiting_locks(data) == 1.0
    assert count_waiting_locks({}) is None
    assert count_waiting_locks({"locks": "not-a-list"}) is None


def test_dedup_key_is_stable_and_scoped() -> None:
    first = dedup_key("t1", "a1", "lock_wait")
    assert first == dedup_key("t1", "a1", "lock_wait")
    assert len(first) == 32
    assert first != dedup_key("t2", "a1", "lock_wait")
    assert first != dedup_key("t1", "a2", "lock_wait")


def test_g13_healthy_baseline_creates_zero_runs() -> None:
    client = _Client(assets=["a1"])
    queue = _Queue(locks=[])
    orch = _Orchestrator()
    probe = _probe(client, queue, orch)

    for _ in range(10):
        assert probe.tick(tenants=["t1"]) == 0
    assert orch.runs == []
    assert queue.enqueued == 10
    assert any("last_patrol_at" in sql for sql, _ in client.executed)


def test_g13_single_breach_waits_for_confirmation() -> None:
    client = _Client(assets=["a1"])
    queue = _Queue(locks=_waiting_locks(2))
    orch = _Orchestrator()
    probe = _probe(client, queue, orch)

    assert probe.tick(tenants=["t1"]) == 0
    assert probe.tick(tenants=["t1"]) == 1
    assert len(orch.runs) == 1
    run = orch.runs[0]
    assert run["trigger_type"] == "event"
    assert run["system_scheduler"] is True
    assert len(run["dedup_key"]) == 32
    assert run["trigger_payload"]["symptom"] == "lock_wait"
    assert run["trigger_payload"]["batch"] is False


def test_g13_dedup_suppresses_repeat_within_window() -> None:
    client = _Client(assets=["a1"], dedup_hit=True)
    queue = _Queue(locks=_waiting_locks(1))
    orch = _Orchestrator()
    probe = _probe(client, queue, orch)

    for _ in range(4):
        probe.tick(tenants=["t1"])
    assert orch.runs == []


def test_g13_unknown_probe_result_creates_nothing() -> None:
    client = _Client(assets=["a1"])
    queue = _Queue(locks=_waiting_locks(5), status="timeout")
    orch = _Orchestrator()
    probe = _probe(client, queue, orch)

    for _ in range(5):
        probe.tick(tenants=["t1"])
    assert orch.runs == []


def test_g13_no_assets_means_no_probe_at_all() -> None:
    client = _Client(assets=[])
    queue = _Queue(locks=_waiting_locks(3))
    orch = _Orchestrator()
    probe = _probe(client, queue, orch)

    assert probe.tick(tenants=["t1"]) == 0
    assert queue.enqueued == 0, "没有受管资产时不得发起任何只读派发"
    assert orch.runs == []


def test_g13_storm_breaker_merges_into_single_batch_run() -> None:
    assets = [f"a{i}" for i in range(25)]
    client = _Client(assets=assets)
    queue = _Queue(locks=_waiting_locks(1))
    orch = _Orchestrator()
    probe = SentinelProbe(client, orch, queue=queue, dispatch_timeout_s=1.0)  # type: ignore[arg-type]
    probe._storm_limit = 20  # type: ignore[attr-defined]

    probe.tick(tenants=["t1"])  # 第一轮只累计
    assert orch.runs == []
    probe.tick(tenants=["t1"])  # 第二轮连续确认 25 个 -> 触发熔断
    batch = [run for run in orch.runs if run["trigger_payload"]["batch"] is True]
    assert batch, orch.runs
    assert batch[0]["dedup_key"].startswith("storm:")
    assert batch[0]["trigger_type"] == "slo"
    assert len(orch.runs) <= 2, "熔断后不得对每个资产各建一个 Run"
