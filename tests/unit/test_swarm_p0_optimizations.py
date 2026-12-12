"""V8.1 OPT-P0-02 回归：批量事件、批量任务写入与单查询 Mission 列表。

全部使用记录型 Fake client，不依赖真实 MySQL；断言"发了哪些 SQL / 事件链是否等价"。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from core.security.models import Principal
from core.security.roles import Role
from core.swarm.models import SwarmTaskSpec
from core.swarm.orchestrator import SwarmOrchestrator
from core.swarm.projector import SwarmEventStore, verify_event_chain


class _Cursor:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self._last_sql = ""

    def __enter__(self) -> "_Cursor":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        self.executed.append((sql, tuple(params)))
        self._last_sql = sql
        if "INSERT INTO dg_system.swarm_events" in sql:
            rows = [tuple(params)[i : i + 11] for i in range(0, len(params), 11)]
            self.state["inserts"].append((sql, tuple(params)))
            self.state["tail"] = {
                "seq": rows[-1][3],
                "event_hash": rows[-1][9],
            }
        return 1

    def fetchone(self) -> Any:
        if "SELECT state_version" in self._last_sql:
            return {"state_version": 1}
        if "SELECT seq, event_hash" in self._last_sql:
            return self.state.get("tail")
        return None


class _Conn:
    def __init__(self, cursor: _Cursor) -> None:
        self.cursor_obj = cursor
        self.begins = 0
        self.commits = 0
        self.rollbacks = 0

    def __enter__(self) -> "_Conn":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def begin(self) -> None:
        self.begins += 1

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def cursor(self) -> _Cursor:
        return self.cursor_obj


class _EventClient:
    def __init__(self) -> None:
        self.state: dict[str, Any] = {"inserts": [], "tail": None}
        self.cursor = _Cursor(self.state)
        self.conn = _Conn(self.cursor)
        self.connections = 0

    def connection(self) -> _Conn:
        self.connections += 1
        return self.conn


def _event(tenant_id: str, run_id: str, seq_type: str) -> dict[str, Any]:
    return {
        "tenant_id": tenant_id,
        "run_id": run_id,
        "type": seq_type,
        "payload": {"n": seq_type},
    }


def test_event_store_append_batch_advances_hash_chain_across_calls() -> None:
    client = _EventClient()
    store = SwarmEventStore(client)  # type: ignore[arg-type]

    first = store.append_batch(
        [_event("t1", "r1", "run.started"), _event("t1", "r1", "task.updated")]
    )
    second = store.append_batch([_event("t1", "r1", "run.finished")])

    assert [item["seq"] for item in first] == [0, 1]
    assert second[0]["seq"] == 2
    assert second[0]["previous_event_hash"] == first[1]["event_hash"]
    assert verify_event_chain(first + second).ok is True

    # 每次 append_batch 只开一个连接/事务，插入是单条多行 INSERT。
    assert client.connections == 2
    assert client.conn.begins == 2
    assert client.conn.commits == 2
    assert client.conn.rollbacks == 0
    multi_row_sql, multi_row_params = client.state["inserts"][0]
    assert "),(" in multi_row_sql
    assert len(multi_row_params) == 22
    assert "single_row" not in multi_row_sql


class _MissionClient:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
        self.calls.append((sql, tuple(params)))
        return self.rows


def test_list_missions_uses_single_select_without_n_plus_one() -> None:
    now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    rows = [
        {
            "mission_id": "m1",
            "tenant_id": "t1",
            "name": "巡检",
            "status": "ACTIVE",
            "trigger_json": '{"type":"cron","interval_s":300}',
            "scope_json": '{"domains":["database"]}',
            "policy_json": '{"autonomy_level":"L2"}',
            "created_by": "u1",
            "created_at": now,
            "updated_at": now,
        },
        {
            "mission_id": "m2",
            "tenant_id": "t1",
            "name": "事件巡检",
            "status": "PAUSED",
            "trigger_json": {"type": "event"},
            "scope_json": {"domains": ["k8s"]},
            "policy_json": {"autonomy_level": "L1"},
            "created_by": "u2",
            "created_at": now,
            "updated_at": now,
        },
    ]
    client = _MissionClient(rows)
    orchestrator = SwarmOrchestrator.__new__(SwarmOrchestrator)
    orchestrator._client = client  # type: ignore[attr-defined]

    views = orchestrator.list_missions(tenant_id="t1", limit=20)

    assert [view.mission_id for view in views] == ["m1", "m2"]
    assert views[0].trigger == {"type": "cron", "interval_s": 300}
    assert views[1].scope == {"domains": ["k8s"]}
    assert len(client.calls) == 1
    assert "mission_id" in client.calls[0][0]
    assert client.calls[0][1] == ("t1", 20)


class _ExecuteClient:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        self.executed.append((sql, tuple(params)))
        return 1


class _BatchEvents:
    def __init__(self) -> None:
        self.batches: list[list[dict[str, Any]]] = []

    def append_batch(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self.batches.append(events)
        return events


def test_insert_tasks_batch_uses_one_multi_row_insert() -> None:
    client = _ExecuteClient()
    orchestrator = SwarmOrchestrator.__new__(SwarmOrchestrator)
    orchestrator._client = client  # type: ignore[attr-defined]

    specs = [
        SwarmTaskSpec(node_key="root", role="ORCHESTRATOR"),
        SwarmTaskSpec(node_key="db", role="DB_SPECIALIST", depends_on=["root"]),
    ]
    orchestrator._insert_tasks_batch("t1", "r1", specs)

    assert len(client.executed) == 1
    sql, params = client.executed[0]
    assert "INSERT INTO dg_system.swarm_tasks" in sql
    assert sql.count("(%s") == 2
    assert len(params) == 26
    assert params[0] != params[13]  # 每个节点独立 swarm_task_id
    assert params[3] == "root" and params[16] == "db"
    assert params[8] == 3  # max_attempts 默认值


def test_unlock_ready_batches_updates_and_events() -> None:
    client = _ExecuteClient()
    task_rows = [
        {
            "swarm_task_id": "t-root",
            "node_key": "root",
            "status": "SUCCEEDED",
            "depends_on_json": [],
        },
        {
            "swarm_task_id": "t-db",
            "node_key": "db",
            "status": "PENDING",
            "depends_on_json": '["root"]',
        },
        {
            "swarm_task_id": "t-orphan",
            "node_key": "orphan",
            "status": "PENDING",
            "depends_on_json": '["failed-node"]',
        },
        {
            "swarm_task_id": "t-failed",
            "node_key": "failed-node",
            "status": "FAILED",
            "depends_on_json": [],
        },
    ]
    client.fetch_all = lambda sql, params=(), **kw: task_rows  # type: ignore[attr-defined]
    events = _BatchEvents()
    orchestrator = SwarmOrchestrator.__new__(SwarmOrchestrator)
    orchestrator._client = client  # type: ignore[attr-defined]
    orchestrator.events = events  # type: ignore[attr-defined]

    orchestrator._unlock_ready("t1", "r1")

    assert len(client.executed) == 2
    ready_sql, ready_params = client.executed[0]
    blocked_sql, blocked_params = client.executed[1]
    assert "SET status = %s" in ready_sql and ready_params[0] == "READY"
    assert ready_params[-1] == "t-db"
    assert "SET status = %s" in blocked_sql and blocked_params[0] == "BLOCKED"
    assert blocked_params[-1] == "t-orphan"
    assert events.batches
    assert len(events.batches[0]) == 2
    assert [item["payload"]["status"] for item in events.batches[0]] == [
        "READY",
        "BLOCKED",
    ]
    assert [item["payload"]["node_key"] for item in events.batches[0]] == [
        "db",
        "orphan",
    ]


class _StartRunClient:
    """覆盖 start_run 真实路径的最小 SQL 路由器。"""

    def __init__(self, mission_row: dict[str, Any]) -> None:
        self.mission_row = mission_row
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.fetched: list[str] = []

    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
        self.fetched.append(sql)
        if "swarm_missions" in sql:
            return [dict(self.mission_row)]
        if "swarm_tenant_quotas" in sql:
            return [{"max_concurrent_runs": 2, "max_agents_per_run": 8, "max_assets": 20}]
        if "COUNT(*) AS n" in sql:
            return [{"n": 0}]
        if "depends_on_json" in sql and "swarm_tasks" in sql:
            return []
        if "swarm_tasks" in sql:
            return [{"swarm_task_id": "t-root", "status": "PENDING"}]
        if sql.strip().startswith("SELECT * FROM dg_system.swarm_runs"):
            return [
                {
                    "run_id": "run-1",
                    "tenant_id": "t1",
                    "status": "RUNNING",
                    "budget_json": "{}",
                    "trigger_payload": "{}",
                    "summary_json": None,
                    "metrics_json": None,
                }
            ]
        if "FROM dg_system.swarm_runs" in sql:
            return [{"status": "QUEUED"}]
        return []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        self.executed.append((sql, tuple(params)))
        return 1


class _Events:
    def __init__(self) -> None:
        self.appended: list[dict[str, Any]] = []

    def append(self, **kwargs: Any) -> dict[str, Any]:
        self.appended.append(kwargs)
        return kwargs


def test_start_run_inserts_all_dag_tasks_in_one_statement() -> None:
    now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    mission_row = {
        "mission_id": "m1",
        "tenant_id": "t1",
        "name": "巡检",
        "status": "ACTIVE",
        "trigger_json": {"type": "manual"},
        "scope_json": {"domains": ["database"]},
        "policy_json": {},
        "created_by": "u1",
        "created_at": now,
        "updated_at": now,
    }
    client = _StartRunClient(mission_row)
    events = _Events()
    orchestrator = SwarmOrchestrator.__new__(SwarmOrchestrator)
    orchestrator._client = client  # type: ignore[attr-defined]
    orchestrator.events = events  # type: ignore[attr-defined]
    orchestrator.registry = None  # type: ignore[attr-defined]

    orchestrator.start_run(
        principal=Principal(user_id="u1", tenant_id="t1", roles=(Role.OPERATOR,)),
        mission_id="m1",
    )

    task_inserts = [
        (sql, params)
        for sql, params in client.executed
        if "INSERT INTO dg_system.swarm_tasks" in sql
    ]
    assert len(task_inserts) == 1
    insert_sql, insert_params = task_inserts[0]
    # 默认数据库域 DAG：root + specialist + critic + verifier + reporter。
    assert insert_sql.count("(%s") == 5
    assert len(insert_params) == 5 * 13
    assert "run.started" in [item["type"] for item in events.appended]