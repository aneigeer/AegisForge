"""蜂群事件链与图投影（P0）。

事件链是画布/回放的唯一真相：
- 每个 run 的 seq 从 0 开始，无 AUTO_INCREMENT；
- previous_event_hash 唯一，天然阻止同前驱叉链；
- 追加时锁 swarm_runs 行串行化，避免并发 seq 冲突。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
import json

import pymysql

from core.audit.events import redact_payload
from core.audit.integrity import (
    REASON_EVENT_HASH_MISMATCH,
    REASON_EVENT_HASH_MISSING,
    REASON_PREVIOUS_HASH_MISMATCH,
    REASON_SEQ_GAP,
    ChainVerification,
)
from core.errors import DatabaseQueryError, StateConflictError, TaskNotFoundError
from core.security.canonical import canonical_digest
from core.swarm.models import GraphSnapshot, ResidentRoleStatus, db_now
from core.swarm.registry import RESIDENT_ROLE_IDS
from core.tasks.models import new_id
from database.mysql.connection import MysqlClient

ZERO_HASH = "0" * 64
_EVENTS = "dg_system.swarm_events"
_RUNS = "dg_system.swarm_runs"
_AGENTS = "dg_system.swarm_agents"
_EDGES = "dg_system.swarm_edges"
_TASKS = "dg_system.swarm_tasks"
_RESIDENT = "dg_system.swarm_resident_status"


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _loads(value: Any, default: Any) -> Any:
    """兼容 dict / str / bytes 的 JSON 解码（PyMySQL JSON 列可能返回 str）。"""
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode("utf-8", errors="replace")
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def swarm_event_hash(
    *,
    tenant_id: str,
    run_id: str,
    seq: int,
    event_type: str,
    actor_agent_id: str | None,
    correlation_id: str | None,
    payload: dict[str, Any],
    created_at: datetime,
    previous_event_hash: str,
) -> str:
    return canonical_digest(
        {
            "tenant_id": tenant_id,
            "run_id": run_id,
            "seq": int(seq),
            "type": event_type,
            "actor_agent_id": actor_agent_id,
            "correlation_id": correlation_id,
            "payload": payload,
            "created_at": _iso(created_at),
            "previous_event_hash": previous_event_hash,
        }
    )


class SwarmEventStore:
    """按 run 连续 seq + previous_event_hash 的 append-only 事件仓储。"""

    def __init__(self, client: MysqlClient) -> None:
        self._client = client

    def append(
        self,
        *,
        tenant_id: str,
        run_id: str,
        type: str,
        payload: dict[str, Any],
        actor_agent_id: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        safe_payload = redact_payload(payload)
        event_id = new_id("swe")
        created = db_now()
        try:
            with self._client.connection() as conn:
                conn.begin()
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT state_version FROM {_RUNS} "
                        "WHERE run_id = %s AND tenant_id = %s FOR UPDATE",
                        (run_id, tenant_id),
                    )
                    if cur.fetchone() is None:
                        conn.rollback()
                        raise TaskNotFoundError(
                            "蜂群运行不存在",
                            details={"run_id": run_id, "entity": "swarm_run"},
                        )
                    cur.execute(
                        f"SELECT seq, event_hash FROM {_EVENTS} "
                        "WHERE tenant_id = %s AND run_id = %s "
                        "ORDER BY seq DESC LIMIT 1",
                        (tenant_id, run_id),
                    )
                    row = cur.fetchone()
                    if row is None:
                        seq = 0
                        previous = ZERO_HASH
                    else:
                        seq = int(row["seq"]) + 1
                        previous = str(row["event_hash"])
                    event_hash = swarm_event_hash(
                        tenant_id=tenant_id,
                        run_id=run_id,
                        seq=seq,
                        event_type=type,
                        actor_agent_id=actor_agent_id,
                        correlation_id=correlation_id,
                        payload=safe_payload,
                        created_at=created,
                        previous_event_hash=previous,
                    )
                    cur.execute(
                        f"INSERT INTO {_EVENTS} "
                        "(event_id, tenant_id, run_id, seq, type, actor_agent_id, "
                        "correlation_id, payload_json, previous_event_hash, event_hash, created_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (
                            event_id,
                            tenant_id,
                            run_id,
                            seq,
                            type,
                            actor_agent_id,
                            correlation_id,
                            json.dumps(safe_payload, ensure_ascii=False, sort_keys=True),
                            previous,
                            event_hash,
                            created,
                        ),
                    )
                conn.commit()
        except TaskNotFoundError:
            raise
        except pymysql.MySQLError as exc:
            raise DatabaseQueryError(
                "蜂群事件写入失败",
                details={
                    "run_id": run_id,
                    "mysql_error_code": exc.args[0] if exc.args else None,
                    "mysql_error": str(exc),
                },
            ) from None
        return {
            "event_id": event_id,
            "tenant_id": tenant_id,
            "run_id": run_id,
            "seq": seq,
            "type": type,
            "actor_agent_id": actor_agent_id,
            "correlation_id": correlation_id,
            "payload": safe_payload,
            "previous_event_hash": previous,
            "event_hash": event_hash,
            "created_at": created,
        }

    def append_batch(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """在同一个数据库连接/事务内按输入顺序批量追加事件。

        每条事件需包含 ``tenant_id`` / ``run_id`` / ``type`` / ``payload``，可选
        ``actor_agent_id`` / ``correlation_id``。同一 run 的事件按输入顺序推进
        ``seq`` 与 ``previous_event_hash``，最终以多行 INSERT 落库；投影
        （``SwarmProjector.snapshot``）直接读取事件/状态表，无需额外物化步骤。
        """
        if not events:
            return []
        captured: list[dict[str, Any]] = []
        try:
            with self._client.connection() as conn:
                conn.begin()
                try:
                    with conn.cursor() as cur:
                        chains: dict[tuple[str, str], tuple[int, str]] = {}
                        prepared: list[tuple[Any, ...]] = []
                        for item in events:
                            tenant_id = str(item["tenant_id"])
                            run_id = str(item["run_id"])
                            key = (tenant_id, run_id)
                            if key not in chains:
                                cur.execute(
                                    f"SELECT state_version FROM {_RUNS} "
                                    "WHERE run_id = %s AND tenant_id = %s FOR UPDATE",
                                    (run_id, tenant_id),
                                )
                                if cur.fetchone() is None:
                                    raise TaskNotFoundError(
                                        "蜂群运行不存在",
                                        details={
                                            "run_id": run_id,
                                            "entity": "swarm_run",
                                        },
                                    )
                                cur.execute(
                                    f"SELECT seq, event_hash FROM {_EVENTS} "
                                    "WHERE tenant_id = %s AND run_id = %s "
                                    "ORDER BY seq DESC LIMIT 1",
                                    (tenant_id, run_id),
                                )
                                row = cur.fetchone()
                                if row is None:
                                    chains[key] = (0, ZERO_HASH)
                                else:
                                    chains[key] = (
                                        int(row["seq"]) + 1,
                                        str(row["event_hash"]),
                                    )
                            seq, previous = chains[key]
                            safe_payload = redact_payload(item.get("payload") or {})
                            created = db_now()
                            event_id = new_id("swe")
                            event_hash = swarm_event_hash(
                                tenant_id=tenant_id,
                                run_id=run_id,
                                seq=seq,
                                event_type=str(item["type"]),
                                actor_agent_id=item.get("actor_agent_id"),
                                correlation_id=item.get("correlation_id"),
                                payload=safe_payload,
                                created_at=created,
                                previous_event_hash=previous,
                            )
                            chains[key] = (seq + 1, event_hash)
                            prepared.append(
                                (
                                    event_id,
                                    tenant_id,
                                    run_id,
                                    seq,
                                    str(item["type"]),
                                    item.get("actor_agent_id"),
                                    item.get("correlation_id"),
                                    json.dumps(
                                        safe_payload, ensure_ascii=False, sort_keys=True
                                    ),
                                    previous,
                                    event_hash,
                                    created,
                                )
                            )
                            captured.append(
                                {
                                    "event_id": event_id,
                                    "tenant_id": tenant_id,
                                    "run_id": run_id,
                                    "seq": seq,
                                    "type": str(item["type"]),
                                    "actor_agent_id": item.get("actor_agent_id"),
                                    "correlation_id": item.get("correlation_id"),
                                    "payload": safe_payload,
                                    "previous_event_hash": previous,
                                    "event_hash": event_hash,
                                    "created_at": created,
                                }
                            )
                        # 单条多行 INSERT 消除逐事件往返；分块避免单包过大。
                        chunk_size = 100
                        for start in range(0, len(prepared), chunk_size):
                            chunk = prepared[start : start + chunk_size]
                            values = ",".join(
                                ["(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"] * len(chunk)
                            )
                            params: list[Any] = []
                            for row in chunk:
                                params.extend(row)
                            cur.execute(
                                f"INSERT INTO {_EVENTS} "
                                "(event_id, tenant_id, run_id, seq, type, actor_agent_id, "
                                "correlation_id, payload_json, previous_event_hash, "
                                "event_hash, created_at) "
                                f"VALUES {values}",
                                tuple(params),
                            )
                    conn.commit()
                except TaskNotFoundError:
                    conn.rollback()
                    raise
                except pymysql.MySQLError:
                    conn.rollback()
                    raise
        except TaskNotFoundError:
            raise
        except pymysql.MySQLError as exc:
            raise DatabaseQueryError(
                "蜂群事件写入失败",
                details={
                    "run_id": str(events[0].get("run_id")),
                    "mysql_error_code": exc.args[0] if exc.args else None,
                    "mysql_error": str(exc),
                },
            ) from None
        return captured

    def list_after(
        self,
        *,
        tenant_id: str,
        run_id: str,
        after_seq: int,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        rows = self._client.fetch_all(
            f"SELECT event_id, tenant_id, run_id, seq, type, actor_agent_id, "
            f"correlation_id, payload_json, previous_event_hash, event_hash, created_at "
            f"FROM {_EVENTS} WHERE tenant_id = %s AND run_id = %s AND seq > %s "
            "ORDER BY seq ASC LIMIT %s",
            (tenant_id, run_id, after_seq, max(1, min(limit, 2_000))),
            max_rows=max(1, min(limit, 2_000)),
        )
        parsed: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            raw = item.get("payload_json")
            if isinstance(raw, (bytes, bytearray, memoryview)):
                raw = bytes(raw).decode("utf-8")
            if isinstance(raw, str):
                try:
                    item["payload"] = json.loads(raw)
                except json.JSONDecodeError:
                    item["payload"] = {}
            elif isinstance(raw, dict):
                item["payload"] = raw
            else:
                item["payload"] = {}
            parsed.append(item)
        return parsed

    def last_seq(self, *, tenant_id: str, run_id: str) -> int:
        rows = self._client.fetch_all(
            f"SELECT seq FROM {_EVENTS} WHERE tenant_id = %s AND run_id = %s "
            "ORDER BY seq DESC LIMIT 1",
            (tenant_id, run_id),
        )
        return int(rows[0]["seq"]) if rows else -1

    def iter_after(
        self,
        *,
        tenant_id: str,
        run_id: str,
        after_seq: int = -1,
        page_size: int = 500,
        max_events: int = 200_000,
        until_seq: int | None = None,
    ):
        """G10：按页游标读取事件，解除单次 2000 条上限。

        `list_after` 仍是单页原语；这里负责翻页与终止条件，供超长 Run 回放/校验使用。
        """
        cursor = int(after_seq)
        fetched = 0
        size = max(1, min(int(page_size), 2_000))
        while fetched < max_events:
            rows = self.list_after(
                tenant_id=tenant_id, run_id=run_id, after_seq=cursor, limit=size
            )
            if not rows:
                return
            for row in rows:
                seq = int(row["seq"])
                if until_seq is not None and seq > int(until_seq):
                    return
                yield row
                fetched += 1
                cursor = seq
            if len(rows) < size:
                return

    def verify_chain(self, *, tenant_id: str, run_id: str) -> ChainVerification:
        rows = list(
            self.iter_after(
                tenant_id=tenant_id, run_id=run_id, after_seq=-1, page_size=1_000
            )
        )
        events = [
            {
                **row,
                "payload": row.get("payload")
                or (
                    row.get("payload_json")
                    if isinstance(row.get("payload_json"), dict)
                    else {}
                ),
            }
            for row in rows
        ]
        return verify_event_chain(events)


def verify_event_chain(events: list[dict[str, Any]]) -> ChainVerification:
    if not events:
        return ChainVerification(ok=True, checked=0)
    ordered = sorted(events, key=lambda item: int(item["seq"]))
    tail = int(ordered[-1]["seq"])
    expected = 0
    previous = ZERO_HASH
    checked = 0
    for event in ordered:
        seq = int(event["seq"])
        if seq != expected:
            return ChainVerification(
                ok=False,
                checked=checked,
                broken_at_seq=expected,
                affected_range=(expected - 1, tail),
                reason=REASON_SEQ_GAP,
            )
        if str(event.get("previous_event_hash")) != previous:
            return ChainVerification(
                ok=False,
                checked=checked,
                broken_at_seq=seq,
                affected_range=(seq - 1, tail),
                reason=REASON_PREVIOUS_HASH_MISMATCH,
            )
        if not event.get("event_hash"):
            return ChainVerification(
                ok=False,
                checked=checked,
                broken_at_seq=seq,
                affected_range=(seq - 1, tail),
                reason=REASON_EVENT_HASH_MISSING,
            )
        created = event.get("created_at")
        if not isinstance(created, datetime):
            created = datetime.fromisoformat(str(created))
        recomputed = swarm_event_hash(
            tenant_id=str(event["tenant_id"]),
            run_id=str(event["run_id"]),
            seq=seq,
            event_type=str(event["type"]),
            actor_agent_id=event.get("actor_agent_id"),
            correlation_id=event.get("correlation_id"),
            payload=event.get("payload") or {},
            created_at=created,
            previous_event_hash=previous,
        )
        if recomputed != str(event["event_hash"]):
            return ChainVerification(
                ok=False,
                checked=checked,
                broken_at_seq=seq,
                affected_range=(seq - 1, tail),
                reason=REASON_EVENT_HASH_MISMATCH,
            )
        checked += 1
        expected += 1
        previous = str(event["event_hash"])
    return ChainVerification(ok=True, checked=checked)


class SwarmProjector:
    """从控制库表/事件投影图快照；P0 的 snapshot 读状态表，rebuild 校验事件链。"""

    def __init__(self, client: MysqlClient) -> None:
        self._client = client
        self._events = SwarmEventStore(client)

    def snapshot(self, *, tenant_id: str, run_id: str) -> GraphSnapshot:
        agents = self._client.fetch_all(
            f"SELECT agent_id, role, parent_agent_id, status, current_task_id, "
            f"tokens_used, cost_used, created_at FROM {_AGENTS} "
            "WHERE tenant_id = %s AND run_id = %s ORDER BY created_at",
            (tenant_id, run_id),
            max_rows=500,
        )
        edges = self._client.fetch_all(
            f"SELECT edge_id, from_agent_id, to_agent_id, type, correlation_id, created_at "
            f"FROM {_EDGES} WHERE tenant_id = %s AND run_id = %s ORDER BY created_at",
            (tenant_id, run_id),
            max_rows=1_000,
        )
        tasks = self._client.fetch_all(
            f"SELECT swarm_task_id, node_key, role, domain, asset_id, status, attempt, "
            f"active_agent_id, depends_on_json, created_at, updated_at FROM {_TASKS} "
            "WHERE tenant_id = %s AND run_id = %s ORDER BY created_at",
            (tenant_id, run_id),
            max_rows=500,
        )
        return GraphSnapshot(
            run_id=run_id,
            seq=self._events.last_seq(tenant_id=tenant_id, run_id=run_id),
            nodes=[dict(row) for row in agents],
            edges=[dict(row) for row in edges],
            tasks=[dict(row) for row in tasks],
            generated_at=datetime.now(timezone.utc),
        )

    def snapshot_at(self, *, tenant_id: str, run_id: str, seq: int) -> GraphSnapshot:
        """从事件流重建 seq 时刻的图；分页读取，超长 Run 也不被 2000 条截断。"""
        nodes: dict[str, dict[str, Any]] = {}
        edges: dict[str, dict[str, Any]] = {}
        tasks: dict[str, dict[str, Any]] = {}
        for row in self._events.iter_after(
            tenant_id=tenant_id,
            run_id=run_id,
            after_seq=-1,
            page_size=1_000,
            until_seq=int(seq),
        ):
            if int(row["seq"]) > int(seq):
                # 双保险：即使事件源忽略 until_seq，也绝不过界应用后续事件。
                break
            payload = row.get("payload") or {}
            event_type = str(row["type"])
            if event_type == "agent.spawned":
                agent_id = str(payload.get("agent_id") or "")
                if agent_id:
                    nodes[agent_id] = {
                        "agent_id": agent_id,
                        "role": payload.get("role"),
                        "parent_agent_id": payload.get("parent_agent_id"),
                        "status": "SPAWNING",
                        "current_task_id": payload.get("task_id"),
                        "tokens_used": 0,
                        "cost_used": None,
                    }
            elif event_type == "agent.status":
                agent_id = str(payload.get("agent_id") or "")
                if agent_id in nodes:
                    nodes[agent_id]["status"] = payload.get("status")
            elif event_type == "edge.created":
                edge_id = str(payload.get("edge_id") or "")
                if edge_id:
                    edges[edge_id] = {
                        "edge_id": edge_id,
                        "from_agent_id": payload.get("from_agent_id"),
                        "to_agent_id": payload.get("to_agent_id"),
                        "type": payload.get("type") or "command",
                        "created_at": row.get("created_at"),
                    }
            elif event_type == "task.updated":
                task_id = str(payload.get("swarm_task_id") or payload.get("node_key") or "")
                if task_id:
                    tasks[task_id] = {
                        "swarm_task_id": task_id,
                        "node_key": payload.get("node_key"),
                        "status": payload.get("status"),
                    }
        return GraphSnapshot(
            run_id=run_id,
            seq=int(seq),
            nodes=list(nodes.values()),
            edges=list(edges.values()),
            tasks=list(tasks.values()),
            generated_at=datetime.now(timezone.utc),
        )

    def rebuild(self, *, tenant_id: str, run_id: str) -> GraphSnapshot:
        verification = self._events.verify_chain(tenant_id=tenant_id, run_id=run_id)
        if not verification.ok:
            raise StateConflictError(
                "蜂群事件链不完整，拒绝回放",
                details=verification.to_public_dict(),
            )
        return self.snapshot(tenant_id=tenant_id, run_id=run_id)

    def resident_status(self, *, tenant_id: str) -> list[ResidentRoleStatus]:
        rows = self._client.fetch_all(
            f"SELECT role_id, health_status, last_patrol_at, watched_assets, "
            f"active_incidents, summary_json FROM {_RESIDENT} WHERE tenant_id = %s",
            (tenant_id,),
            max_rows=50,
        )
        if not rows:
            return [
                ResidentRoleStatus(
                    role_id=role_id,
                    health_status="UNKNOWN",
                    summary={"seeded": False},
                )
                for role_id in RESIDENT_ROLE_IDS
            ]
        return [
            ResidentRoleStatus(
                role_id=str(row["role_id"]),
                health_status=str(row["health_status"]),
                last_patrol_at=row.get("last_patrol_at"),
                watched_assets=int(row.get("watched_assets") or 0),
                active_incidents=int(row.get("active_incidents") or 0),
                # Wave 1 / HB-03：PyMySQL 从真实 MySQL 读 JSON 列返回 str，
                # 直接塞进 Pydantic dict 字段必然 ValidationError，必须解码。
                summary=_loads(row.get("summary_json"), {}),
            )
            for row in rows
        ]

    def seed_resident(self, *, tenant_id: str) -> None:
        now = db_now()
        for role_id in RESIDENT_ROLE_IDS:
            self._client.execute(
                f"INSERT IGNORE INTO {_RESIDENT} "
                "(tenant_id, role_id, health_status, watched_assets, active_incidents, "
                "summary_json, updated_at) VALUES (%s,%s,'UNKNOWN',0,0,%s,%s)",
                (tenant_id, role_id, json.dumps({"seeded": True}), now),
            )


__all__ = [
    "SwarmEventStore",
    "SwarmProjector",
    "ZERO_HASH",
    "swarm_event_hash",
    "verify_event_chain",
]
