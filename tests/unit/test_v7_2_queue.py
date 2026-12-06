"""FIX-03A/B：Redis Lua CAS 与跨进程控制库队列的契约测试。"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import pytest

from core.errors import FencingTokenStaleError, WorkerLeaseInvalidError
from core.gateway.leases import LeaseRepository, LeaseService
from core.tasks.models import utc_now
from workers.queue import (
    ControlDbTaskQueue,
    QueueTask,
    RedisStreamsQueue,
    StaleFencingToken,
)


class _FakeDbError(Exception):
    """模拟 pymysql 错误：``args[0]`` 为 MySQL 错误码（用于 1062 语义）。"""


class FakeControlDb:
    """共享 worker_leases 表的最小内存控制库。

    FIX-07：强制实现 ``uq_worker_leases_active_task``（同 task_id 至多一条
    ACTIVE）与 ``LeaseService`` 共用的 fencing_token 历史状态；过期 ACTIVE
    行若未先置 EXPIRED 就 INSERT，抛 1062 语义的替身异常。
    """

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.locks: dict[str, int] = {}
        # 仅供历史遗留用例把 token 基线抬高，不新增行、不改变既有断言。
        self.token_floor = 0

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    @staticmethod
    def _utc(value: datetime) -> datetime:
        return (
            value.replace(tzinfo=timezone.utc)
            if value.tzinfo is None
            else value.astimezone(timezone.utc)
        )

    def get_lock(self, name: str) -> int:
        if name in self.locks:
            return 0
        self.locks[name] = 1
        return 1

    def release_lock(self, name: str) -> int:
        self.locks.pop(name, None)
        return 1

    def task_has_active(self, task_id: str, *, unexpired_only: bool) -> bool:
        now = self._now()
        return any(
            row["task_id"] == task_id
            and row["status"] == "ACTIVE"
            and (not unexpired_only or self._utc(row["expires_at"]) > self._utc(now))
            for row in self.rows
        )

    def active_for_environment(self, environment_id: str) -> bool:
        now = self._now()
        return any(
            row["environment_id"] == environment_id
            and row["status"] == "ACTIVE"
            and self._utc(row["expires_at"]) > self._utc(now)
            for row in self.rows
        )

    def expire_stale(self, environment_id: str, task_id: str) -> int:
        now = self._now()
        affected = 0
        for row in self.rows:
            if (
                row["status"] == "ACTIVE"
                and self._utc(row["expires_at"]) <= self._utc(now)
                and (row["environment_id"] == environment_id or row["task_id"] == task_id)
            ):
                row["status"] = "EXPIRED"
                row["released_at"] = now
                affected += 1
        return affected

    def max_token(self, task_id: str) -> int:
        return max(
            [int(row["fencing_token"]) for row in self.rows if row["task_id"] == task_id]
            + [self.token_floor]
        )

    def insert_lease(self, row: dict[str, Any]) -> int:
        # SQL 的 WHERE NOT EXISTS 守卫：同任务/同环境的未过期 ACTIVE 行 → 返回 0。
        if self.task_has_active(row["task_id"], unexpired_only=True):
            return 0
        if self.active_for_environment(row["environment_id"]):
            return 0
        # 守卫放行但生成列唯一键仍被过期 ACTIVE 行占用 → 1062。
        if self.task_has_active(row["task_id"], unexpired_only=False):
            raise _FakeDbError(
                1062,
                "Duplicate entry for key 'dg_system.worker_leases.uq_worker_leases_active_task'",
            )
        self.rows.append(dict(row))
        return 1

    def fetch_lease(self, lease_id: str) -> dict[str, Any] | None:
        for row in self.rows:
            if row["lease_id"] == lease_id:
                return dict(row)
        return None

    def get_active(self, task_id: str) -> dict[str, Any] | None:
        for row in self.rows:
            if row["task_id"] == task_id and row["status"] == "ACTIVE":
                return dict(row)
        return None

    def mark_expired(self, lease_id: str, now: datetime) -> int:
        for row in self.rows:
            if row["lease_id"] == lease_id and row["status"] == "ACTIVE":
                row["status"] = "EXPIRED"
                row["released_at"] = now
                return 1
        return 0

    def touch(
        self,
        lease_id: str,
        worker_id: str,
        fencing_token: int,
        heartbeat_at: datetime,
        expires_at: datetime,
        now: datetime,
    ) -> int:
        for row in self.rows:
            if (
                row["lease_id"] == lease_id
                and row["status"] == "ACTIVE"
                and row["worker_id"] == worker_id
                and int(row["fencing_token"]) == int(fencing_token)
                and self._utc(row["expires_at"]) > self._utc(now)
            ):
                row["heartbeat_at"] = heartbeat_at
                row["expires_at"] = expires_at
                row["heartbeats"] = int(row.get("heartbeats", 0)) + 1
                return 1
        return 0

    def mark_released(
        self, lease_id: str, worker_id: str, fencing_token: int, now: datetime
    ) -> int:
        for row in self.rows:
            if (
                row["lease_id"] == lease_id
                and row["status"] == "ACTIVE"
                and row["worker_id"] == worker_id
                and int(row["fencing_token"]) == int(fencing_token)
            ):
                row["status"] = "RELEASED"
                row["released_at"] = now
                return 1
        return 0

    def release_task(self, task_id: str, fencing_token: int) -> int:
        for row in self.rows:
            if (
                row["task_id"] == task_id
                and int(row["fencing_token"]) == int(fencing_token)
                and row["status"] == "ACTIVE"
            ):
                row["status"] = "RELEASED"
                row["released_at"] = self._now()
                return 1
        return 0

    def heartbeat_task(self, task_id: str, fencing_token: int) -> int:
        for row in self.rows:
            if (
                row["task_id"] == task_id
                and int(row["fencing_token"]) == int(fencing_token)
                and row["status"] == "ACTIVE"
                and self._utc(row["expires_at"]) > self._utc(self._now())
            ):
                row["heartbeats"] = int(row.get("heartbeats", 0)) + 1
                return 1
        return 0


class FakeCursor:
    def __init__(self, db: FakeControlDb) -> None:
        self._db = db
        self.rowcount = -1
        self._row: dict[str, Any] | None = None

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def execute(self, sql: str, params: Any = None) -> int:
        normalized = " ".join(sql.split())
        values = tuple(params or ())
        if "GET_LOCK" in normalized:
            self._row = {"locked": self._db.get_lock(values[0])}
            self.rowcount = 1
            return self.rowcount
        if "RELEASE_LOCK" in normalized:
            self._row = {"released": self._db.release_lock(values[0])}
            self.rowcount = 1
            return self.rowcount
        if normalized.startswith("SELECT COALESCE(MAX(fencing_token)"):
            self._row = {"max_token": self._db.max_token(values[0])}
            self.rowcount = 1
            return self.rowcount
        if normalized.startswith("SELECT") and "worker_leases" in normalized:
            if "lease_id = %s" in normalized:
                self._row = self._db.fetch_lease(values[0])
            elif "task_id = %s" in normalized:
                self._row = self._db.get_active(values[0])
            else:
                raise AssertionError(f"未预期的 SELECT：{normalized}")
            self.rowcount = 1 if self._row is not None else 0
            return self.rowcount
        if normalized.startswith("INSERT") and "worker_leases" in normalized:
            (
                lease_id,
                task_id,
                tenant_id,
                worker_id,
                env,
                token,
                ttl_us,
                _env,
            ) = values
            now = datetime.now(timezone.utc)
            self.rowcount = self._db.insert_lease(
                {
                    "lease_id": lease_id,
                    "task_id": task_id,
                    "tenant_id": tenant_id,
                    "worker_id": worker_id,
                    "environment_id": env,
                    "fencing_token": int(token),
                    "status": "ACTIVE",
                    "issued_at": now,
                    "heartbeat_at": now,
                    "expires_at": now + timedelta(microseconds=int(ttl_us)),
                    "released_at": None,
                }
            )
            return self.rowcount
        if "status = 'EXPIRED'" in normalized:
            if "expires_at <= NOW(6)" in normalized:
                self.rowcount = self._db.expire_stale(values[0], values[1])
            else:
                # LeaseRepository.mark_expired(released_at, lease_id)
                self.rowcount = self._db.mark_expired(values[1], values[0])
            return self.rowcount
        if "status = 'RELEASED'" in normalized:
            if "released_at = NOW(6)" in normalized:
                self.rowcount = self._db.release_task(values[0], values[1])
            else:
                # LeaseRepository.mark_released(released_at, lease_id, worker_id, token)
                self.rowcount = self._db.mark_released(
                    values[1], values[2], values[3], values[0]
                )
            return self.rowcount
        if "heartbeat_at = %s" in normalized:
            # LeaseRepository.touch(heartbeat_at, expires_at, lease_id, worker, token, now)
            self.rowcount = self._db.touch(
                values[2], values[3], values[4], values[0], values[1], values[5]
            )
            return self.rowcount
        if "heartbeat_at = NOW(6)" in normalized:
            self.rowcount = self._db.heartbeat_task(values[1], values[2])
            return self.rowcount
        raise AssertionError(f"未预期的 SQL：{normalized}")

    def fetchone(self) -> dict[str, Any] | None:
        return self._row

    def fetchall(self) -> list[dict[str, Any]]:
        return [self._row] if self._row is not None else []


class FakeConnection:
    def __init__(self, db: FakeControlDb) -> None:
        self._db = db

    def __enter__(self) -> FakeConnection:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self._db)


class FakeMysqlClient:
    def __init__(self, db: FakeControlDb) -> None:
        self._db = db

    @contextmanager
    def connection(self) -> Iterator[FakeConnection]:
        yield FakeConnection(self._db)

    def execute(self, sql: str, params: Any = None) -> int:
        return FakeCursor(self._db).execute(sql, params)

    def fetch_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        cur = FakeCursor(self._db)
        cur.execute(sql, params)
        return cur.fetchall()


def _seed_expired_lease(
    db: FakeControlDb, *, task_id: str = "task-1", environment_id: str = "env-1", token: int = 1
) -> None:
    """构造崩溃遗留的过期 ACTIVE 行（占用 uq_worker_leases_active_task）。"""
    now = datetime.now(timezone.utc)
    db.rows.append(
        {
            "lease_id": "lease_expired_legacy",
            "task_id": task_id,
            "tenant_id": "tenant-1",
            "worker_id": "worker_old",
            "environment_id": environment_id,
            "fencing_token": token,
            "status": "ACTIVE",
            "issued_at": now - timedelta(seconds=10),
            "heartbeat_at": now - timedelta(seconds=10),
            "expires_at": now - timedelta(seconds=5),
            "released_at": None,
        }
    )


def _queue(client: FakeMysqlClient, clock: Any = lambda: 1_000.0) -> ControlDbTaskQueue:
    return ControlDbTaskQueue(client, clock=clock)


def test_control_db_queue_serializes_same_asset_across_instances() -> None:
    db = FakeControlDb()
    first = _queue(FakeMysqlClient(db))
    second = _queue(FakeMysqlClient(db))

    first.enqueue(QueueTask("task-1", "env-1"))
    first.enqueue(QueueTask("task-2", "env-1"))
    second.enqueue(QueueTask("task-2", "env-1"))

    reservation = first.reserve("worker-a")
    assert reservation is not None
    assert reservation.task.task_id == "task-1"
    assert reservation.fencing_token.isdigit()

    assert second.reserve("worker-b") is None
    assert first.reserve("worker-a") is None

    third = _queue(FakeMysqlClient(db))
    third.enqueue(QueueTask("task-3", "env-2"))
    other_asset = third.reserve("worker-c")
    assert other_asset is not None
    assert other_asset.task.task_id == "task-3"


def test_control_db_queue_ack_rejects_stale_token() -> None:
    db = FakeControlDb()
    db.token_floor = 100  # 历史 token 基线：新建租约 token=101，"1" 必然是旧 token
    queue = _queue(FakeMysqlClient(db))
    queue.enqueue(QueueTask("task-1", "env-1"))

    reservation = queue.reserve("worker-a")
    assert reservation is not None

    with pytest.raises(StaleFencingToken):
        queue.ack("task-1", fencing_token="1")

    queue.ack("task-1", fencing_token=reservation.fencing_token)
    assert queue.stats()["completed"] == 1
    with pytest.raises(StaleFencingToken):
        queue.ack("task-1", fencing_token=reservation.fencing_token)


def test_control_db_queue_nack_requeues_and_records_reason() -> None:
    db = FakeControlDb()
    queue = _queue(FakeMysqlClient(db))
    queue.enqueue(QueueTask("task-1", "env-1"))

    reservation = queue.reserve("worker-a")
    assert reservation is not None
    queue.nack(
        "task-1", fencing_token=reservation.fencing_token, reason="handler boom"
    )

    assert queue.stats()["failed"] == 1
    assert queue.stats()["last_nack_reason"] == "handler boom"
    assert queue.stats()["pending"] == 1

    again = queue.reserve("worker-a")
    assert again is not None
    assert again.task.task_id == "task-1"


def test_control_db_queue_heartbeat_only_refreshes_active_lease() -> None:
    db = FakeControlDb()
    db.token_floor = 100  # 同上：让 "1" 保持为过期 token，断言逐字不变
    queue = _queue(FakeMysqlClient(db))
    queue.enqueue(QueueTask("task-1", "env-1"))

    reservation = queue.reserve("worker-a")
    assert reservation is not None
    assert queue.heartbeat(
        "task-1", fencing_token=reservation.fencing_token, lease_ttl_s=30.0
    )
    assert not queue.heartbeat("task-1", fencing_token="1")
    assert db.rows[0]["heartbeats"] == 1


def test_expired_active_lease_blocks_insert_with_1062_unless_cleaned() -> None:
    """防盲测：替身必须真的模拟生成列唯一键，过期未清理就是 1062。"""
    db = FakeControlDb()
    _seed_expired_lease(db)
    with pytest.raises(_FakeDbError) as exc:
        db.insert_lease(
            {
                "task_id": "task-1",
                "environment_id": "env-1",
                "fencing_token": 2,
                "status": "ACTIVE",
            }
        )
    assert exc.value.args[0] == 1062


def test_control_db_queue_takes_over_expired_lease_and_rejects_stale_token() -> None:
    """FIX-07：GET_LOCK 内先过期旧行 → 接管无 1062；旧 token 严格拒绝。"""
    db = FakeControlDb()
    _seed_expired_lease(db)
    queue = _queue(FakeMysqlClient(db))
    queue.enqueue(QueueTask("task-1", "env-1"))

    reservation = queue.reserve("worker-new")
    assert reservation is not None
    assert reservation.fencing_token == "2"  # max(1) + 1，与 LeaseService 同语义
    assert reservation.worker_lease is not None
    assert db.rows[0]["status"] == "EXPIRED"
    assert db.rows[1]["status"] == "ACTIVE"

    with pytest.raises(StaleFencingToken):
        queue.ack("task-1", fencing_token="1")
    assert queue.heartbeat("task-1", fencing_token="1") is False

    queue.ack("task-1", fencing_token=reservation.fencing_token)
    assert queue.stats()["completed"] == 1
    assert db.rows[1]["status"] == "RELEASED"


def test_control_db_queue_lease_is_accepted_by_lease_service() -> None:
    """队列签出的规范 WorkerLease 必须可直接通过 verify / heartbeat。"""
    db = FakeControlDb()
    client = FakeMysqlClient(db)
    queue = _queue(client)
    queue.enqueue(QueueTask("task-1", "env-1", tenant_id="tenant-1"))

    reservation = queue.reserve("worker-a")
    assert reservation is not None
    lease = reservation.worker_lease
    assert lease is not None
    assert lease.lease_id.startswith("lease_")
    assert lease.status.value == "ACTIVE"
    assert lease.fencing_token == int(reservation.fencing_token)

    service = LeaseService(LeaseRepository(client))
    verified = service.verify(
        lease.lease_id, lease.task_id, lease.worker_id, lease.fencing_token
    )
    assert verified.lease_id == lease.lease_id
    updated = service.heartbeat(
        lease.lease_id, lease.worker_id, lease.fencing_token, 30.0
    )
    assert updated.fencing_token == lease.fencing_token

    with pytest.raises(FencingTokenStaleError):
        service.verify(
            lease.lease_id, lease.task_id, lease.worker_id, lease.fencing_token - 1
        )

    queue.ack(lease.task_id, fencing_token=reservation.fencing_token)
    with pytest.raises(WorkerLeaseInvalidError):
        service.verify(
            lease.lease_id, lease.task_id, lease.worker_id, lease.fencing_token
        )


class FakeLuaRedis:
    """最小 Redis 替身：只实现队列使用的命令与 Lua CAS 语义。"""

    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, str]]] = []
        self.locks: dict[str, str] = {}
        self.expires: dict[str, int] = {}
        self.acked: list[str] = []
        self.deleted: list[str] = []
        self.idle_pending: list[tuple[str, dict[str, str]]] = []
        self.xadd_count = 0
        self._seq = 0

    def xgroup_create(self, stream: str, group: str, id: str = "0", mkstream: bool = False) -> bool:
        return True

    def xadd(self, stream: str, fields: dict[str, str]) -> str:
        self._seq += 1
        self.xadd_count += 1
        message_id = f"{self._seq}-0"
        self.messages.append((message_id, dict(fields)))
        return message_id

    def xreadgroup(
        self,
        group: str,
        consumer: str,
        streams: dict[str, str],
        count: int = 10,
    ) -> list[tuple[str, list[tuple[str, dict[str, str]]]]]:
        pending = [
            (message_id, dict(fields))
            for message_id, fields in self.messages
            if message_id not in self.acked
            and message_id not in {mid for mid, _f in self.idle_pending}
        ]
        if not pending:
            return []
        return [(next(iter(streams)), pending[:count])]

    def xautoclaim(
        self,
        stream: str,
        group: str,
        consumer: str,
        min_idle_time: int,
        start_id: str = "0-0",
        count: int = 10,
    ) -> list[Any]:
        claimed = self.idle_pending[:count]
        self.idle_pending = self.idle_pending[count:]
        return ["0-0", claimed, []]

    def xack(self, stream: str, group: str, message_id: str) -> int:
        self.acked.append(message_id)
        return 1

    def xrange(
        self,
        stream: str,
        min: str | None = None,
        max: str | None = None,
        count: int | None = None,
    ) -> list[tuple[str, dict[str, str]]]:
        return [(message_id, dict(fields)) for message_id, fields in self.messages if message_id == min]

    def xdel(self, *_args: Any) -> None:
        raise AssertionError("禁止 xdel：nack 必须重投递而非丢弃")

    def set(self, key: str, value: str, nx: bool = False, px: int | None = None) -> Any:
        if nx and key in self.locks:
            return None
        self.locks[key] = value
        if px is not None:
            self.expires[key] = int(px)
        return True

    def eval(self, script: str, numkeys: int, key: str, *args: Any) -> int:
        current = self.locks.get(key)
        if "PEXPIRE" in script:
            if current != args[0]:
                return 0
            self.expires[key] = int(args[1])
            return 1
        if "DEL" in script:
            if current != args[0]:
                return 0
            self.locks.pop(key, None)
            self.expires.pop(key, None)
            self.deleted.append(key)
            return 1
        raise AssertionError(f"未预期的 Lua 脚本：{script}")


def _redis_queue(redis: FakeLuaRedis, **kwargs: Any) -> RedisStreamsQueue:
    return RedisStreamsQueue(_redis=redis, **kwargs)


def test_redis_queue_roundtrips_payload_and_rejects_stale_ack() -> None:
    redis = FakeLuaRedis()
    queue = _redis_queue(redis)
    queue.enqueue(
        QueueTask(
            "task-1",
            "env-1",
            tenant_id="tenant-1",
            payload={"tool_name": "nmap", "step_id": "step-1"},
        )
    )

    reservation = queue.reserve("worker-a")
    assert reservation is not None
    assert reservation.task.task_id == "task-1"
    assert reservation.task.payload == {"tool_name": "nmap", "step_id": "step-1"}

    queue.ack("task-1", fencing_token=reservation.fencing_token)
    assert redis.acked == ["1-0"]
    assert "aegisforge:asset-lock:env-1" in redis.deleted

    with pytest.raises(StaleFencingToken):
        queue.ack("task-1", fencing_token=reservation.fencing_token)


def test_redis_queue_nack_redelivers_without_dropping_message() -> None:
    redis = FakeLuaRedis()
    queue = _redis_queue(redis)
    queue.enqueue(
        QueueTask("task-1", "env-1", payload={"tool_name": "nikto", "step_id": "s1"})
    )

    reservation = queue.reserve("worker-a")
    assert reservation is not None
    queue.nack(
        "task-1", fencing_token=reservation.fencing_token, reason="transient"
    )

    assert redis.xadd_count == 2
    assert redis.acked == ["1-0"]
    redelivered = queue.reserve("worker-a")
    assert redelivered is not None
    assert redelivered.task.task_id == "task-1"
    assert redelivered.task.payload == {"tool_name": "nikto", "step_id": "s1"}


def test_redis_queue_heartbeat_is_atomic_and_stale_token_raises() -> None:
    redis = FakeLuaRedis()
    queue = _redis_queue(redis, lease_ttl_ms=60_000)
    queue.enqueue(QueueTask("task-1", "env-1"))

    reservation = queue.reserve("worker-a")
    assert reservation is not None
    assert queue.heartbeat(
        "task-1", fencing_token=reservation.fencing_token, lease_ttl_s=2.0
    )
    assert redis.expires["aegisforge:asset-lock:env-1"] == 2_000

    with pytest.raises(StaleFencingToken):
        queue.heartbeat("task-1", fencing_token="task-1:999-0")


def test_redis_queue_injected_client_skips_import() -> None:
    redis = FakeLuaRedis()
    queue = RedisStreamsQueue(_redis=redis)
    assert queue._redis is redis
    assert queue.stats()["backend"] == "redis-streams"


def test_redis_queue_asset_conflict_skips_without_dropping_message() -> None:
    """同资产锁被他进程持有时：不 xdel、不丢任务，且记录跳过计数。"""
    redis = FakeLuaRedis()
    first = _redis_queue(redis)
    second = _redis_queue(redis)
    first.enqueue(QueueTask("task-1", "env-1"))
    second.enqueue(QueueTask("task-2", "env-1"))

    reservation = first.reserve("worker-a")
    assert reservation is not None
    assert reservation.task.task_id == "task-1"

    assert second.reserve("worker-b") is None
    assert second.stats()["skipped"] >= 1

    first.ack("task-1", fencing_token=reservation.fencing_token)
    follow_up = second.reserve("worker-b")
    assert follow_up is not None
    assert follow_up.task.task_id == "task-2"


def test_redis_queue_reclaims_idle_pending_message() -> None:
    """崩溃 Worker 遗留的 PEL 消息可被 XAUTOCLAIM 接管，不会永久卡死。"""
    redis = FakeLuaRedis()
    queue = _redis_queue(redis, lease_ttl_ms=1_000)
    queue.enqueue(QueueTask("task-1", "env-1", payload={"k": "v"}))

    message_id, fields = redis.messages.pop()
    redis.idle_pending.append((message_id, dict(fields)))

    claimed = queue.reserve("worker-b")
    assert claimed is not None
    assert claimed.task.task_id == "task-1"
    assert claimed.task.payload == {"k": "v"}