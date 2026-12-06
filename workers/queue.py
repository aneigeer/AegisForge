"""V7-06A：分布式任务队列端口与受控多并发 Worker（纯标准库默认实现）。

设计口径：

- :class:`TaskQueuePort` 是唯一队列端口；默认 :class:`MysqlPollingQueue` 使用
  内存租约与注入的 ``TaskRepository`` 轮询补充候选，无任何额外依赖；
- :class:`ControlDbTaskQueue` 以 ``dg_system.worker_leases`` + ``GET_LOCK`` 实现
  跨进程同资产互斥，fencing_token 单调定位，旧 token 一律拒绝；
- :class:`RedisStreamsQueue` 是可选的 ``aegisforge[queue]`` 适配器，未安装 Redis
  SDK 时显式抛 :class:`QueueUnavailable`，绝不静默降级；心跳/确认/退回均走
  Lua 原子 CAS，避免 DELETE 与非持有者覆盖；
- 每个任务使用独立 ``fencing_token``；同一 ``asset_id`` 在租约有效期内只允许
  一个 Worker 持有，保证同资产写操作严格互斥，不同资产可并行推进；
- :class:`ConcurrentWorkerPool` 以线程池消费队列，仅用于受控多并发开关打开时。
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Mapping,
    Protocol,
    Sequence,
    runtime_checkable,
)

from core.tasks.queue_support import (
    ACQUIRE_ASSET_LOCK_SQL,
    CONTROL_EXPIRE_STALE_SQL,
    CONTROL_FETCH_LEASE_SQL,
    CONTROL_HEARTBEAT_SQL,
    CONTROL_INSERT_SQL,
    CONTROL_MAX_TOKEN_SQL,
    CONTROL_RELEASE_SQL,
    RELEASE_ASSET_LOCK_SQL,
    rethrow_db_error,
    scalar,
    token_value,
)

if TYPE_CHECKING:
    from core.security.models import WorkerLease


_REDIS_RELEASE_LUA = """
local current = redis.call('GET', KEYS[1])
if current ~= ARGV[1] then
    return 0
end
redis.call('DEL', KEYS[1])
return 1
"""

_REDIS_HEARTBEAT_LUA = """
local current = redis.call('GET', KEYS[1])
if current ~= ARGV[1] then
    return 0
end
redis.call('PEXPIRE', KEYS[1], ARGV[2])
return 1
"""


class TaskQueueError(RuntimeError):
    """任务队列错误基类。"""


class QueueUnavailable(TaskQueueError):
    """队列后端不可用（可选依赖缺失或服务不可达）。"""


class StaleFencingToken(TaskQueueError):
    """fencing_token 过期/不匹配：旧 Worker 不得再写任务。"""


@dataclass(frozen=True)
class QueueTask:
    """一条待执行任务；``asset_id`` 是资产级写锁的互斥键。"""

    task_id: str
    asset_id: str
    tenant_id: str = ""
    priority: str = "P2"
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Reservation:
    """一次成功租约：fencing_token 与到期时间用于防止脑裂写。

    ``worker_lease`` 只在写控制库的队列（当前为 :class:`ControlDbTaskQueue`）
    上填充；内存/Redis 队列保持 ``None``，既有调用方零改动。
    """

    task: QueueTask
    worker_id: str
    fencing_token: str
    expires_at: float
    worker_lease: "WorkerLease | None" = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task.task_id,
            "asset_id": self.task.asset_id,
            "worker_id": self.worker_id,
            "fencing_token": self.fencing_token,
            "expires_at": self.expires_at,
        }


# CONTROL_FETCH_LEASE_SQL 的列顺序（兼容 DictCursor 与普通 tuple cursor）。
_LEASE_COLUMNS = (
    "lease_id",
    "task_id",
    "tenant_id",
    "worker_id",
    "environment_id",
    "fencing_token",
    "status",
    "issued_at",
    "heartbeat_at",
    "expires_at",
    "released_at",
)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


def _lease_from_row(row: Any) -> "WorkerLease":
    """把控制库回读行转成与 ``LeaseService`` 完全同构的 ``WorkerLease``。

    延迟导入 ``core.security.models``：队列模块本身仍可在无 pydantic 的零依赖
    解释器里导入，只有真正走控制库租约路径时才需要共享安全模型。
    """
    from core.security.models import LeaseStatus, WorkerLease

    data = dict(row) if hasattr(row, "keys") else dict(zip(_LEASE_COLUMNS, row))
    return WorkerLease(
        lease_id=str(data["lease_id"]),
        worker_id=str(data["worker_id"]),
        task_id=str(data["task_id"]),
        tenant_id=str(data["tenant_id"]),
        environment_id=str(data["environment_id"]),
        fencing_token=int(data["fencing_token"]),
        status=LeaseStatus(str(data["status"])),
        issued_at=_as_utc(data["issued_at"]),  # type: ignore[arg-type]
        heartbeat_at=_as_utc(data["heartbeat_at"]),  # type: ignore[arg-type]
        expires_at=_as_utc(data["expires_at"]),  # type: ignore[arg-type]
        released_at=_as_utc(data["released_at"]),
    )


@runtime_checkable
class TaskQueuePort(Protocol):
    """任务队列端口：入队、租约预留、确认/退回与心跳。"""

    def enqueue(self, task: QueueTask) -> str:
        ...

    def reserve(
        self, worker_id: str, *, lease_ttl_s: float | None = None
    ) -> Reservation | None:
        ...

    def ack(self, task_id: str, *, fencing_token: str) -> None:
        ...

    def nack(
        self, task_id: str, *, fencing_token: str, reason: str = ""
    ) -> None:
        ...

    def heartbeat(
        self, task_id: str, *, fencing_token: str, lease_ttl_s: float | None = None
    ) -> bool:
        ...

    def stats(self) -> dict[str, Any]:
        ...



class InMemoryTaskQueue:
    """零依赖默认队列：线程安全、带资产级互斥与 fencing_token。"""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        lease_ttl_s: float = 60.0,
    ) -> None:
        self._clock = clock
        self._lease_ttl_s = max(1.0, float(lease_ttl_s))
        self._lock = threading.RLock()
        self._pending: list[QueueTask] = []
        self._leased: dict[str, Reservation] = {}
        self._asset_leases: dict[str, str] = {}
        self._fencing_counter = 0
        self._completed = 0
        self._failed = 0
        self._last_nack_reason = ""

    # -- 入队 ----------------------------------------------------------
    def enqueue(self, task: QueueTask) -> str:
        if not task.task_id or not task.asset_id:
            raise TaskQueueError("task_id 与 asset_id 不能为空")
        with self._lock:
            existing = task.task_id in self._leased or any(
                item.task_id == task.task_id for item in self._pending
            )
            if existing:
                raise TaskQueueError(f"任务已存在：{task.task_id}")
            self._pending.append(task)
        return task.task_id

    # -- 租约 ----------------------------------------------------------
    def _expire_locked(self) -> None:
        now = self._clock()
        for task_id, reservation in list(self._leased.items()):
            if reservation.expires_at <= now:
                self._leased.pop(task_id, None)
                self._asset_leases.pop(reservation.task.asset_id, None)
                self._pending.append(reservation.task)

    def reserve(
        self, worker_id: str, *, lease_ttl_s: float | None = None
    ) -> Reservation | None:
        ttl = self._lease_ttl_s if lease_ttl_s is None else max(1.0, float(lease_ttl_s))
        with self._lock:
            self._expire_locked()
            for index, task in enumerate(self._pending):
                if task.asset_id in self._asset_leases:
                    continue
                self._pending.pop(index)
                self._fencing_counter += 1
                token = f"{task.task_id}:{self._fencing_counter}:{uuid.uuid4().hex[:8]}"
                reservation = Reservation(
                    task=task,
                    worker_id=worker_id,
                    fencing_token=token,
                    expires_at=self._clock() + ttl,
                )
                self._leased[task.task_id] = reservation
                self._asset_leases[task.asset_id] = task.task_id
                return reservation
        return None

    def _require_token_locked(self, task_id: str, fencing_token: str) -> Reservation:
        reservation = self._leased.get(task_id)
        if reservation is None:
            raise StaleFencingToken(f"任务 {task_id} 没有有效租约")
        if reservation.fencing_token != fencing_token:
            raise StaleFencingToken(
                f"任务 {task_id} 的 fencing_token 已过期（旧 Worker 禁止写入）"
            )
        return reservation

    def ack(self, task_id: str, *, fencing_token: str) -> None:
        with self._lock:
            reservation = self._require_token_locked(task_id, fencing_token)
            self._leased.pop(task_id, None)
            self._asset_leases.pop(reservation.task.asset_id, None)
            self._completed += 1

    def nack(
        self, task_id: str, *, fencing_token: str, reason: str = ""
    ) -> None:
        with self._lock:
            reservation = self._require_token_locked(task_id, fencing_token)
            self._leased.pop(task_id, None)
            self._asset_leases.pop(reservation.task.asset_id, None)
            self._pending.append(reservation.task)
            self._failed += 1
            self._last_nack_reason = str(reason or "")

    def heartbeat(
        self, task_id: str, *, fencing_token: str, lease_ttl_s: float | None = None
    ) -> bool:
        ttl = self._lease_ttl_s if lease_ttl_s is None else max(1.0, float(lease_ttl_s))
        with self._lock:
            reservation = self._leased.get(task_id)
            if reservation is None or reservation.fencing_token != fencing_token:
                return False
            self._leased[task_id] = Reservation(
                task=reservation.task,
                worker_id=reservation.worker_id,
                fencing_token=reservation.fencing_token,
                expires_at=self._clock() + ttl,
            )
            return True

    # -- 观测 ----------------------------------------------------------
    def asset_locks(self) -> dict[str, str]:
        with self._lock:
            return dict(self._asset_leases)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "pending": len(self._pending),
                "leased": len(self._leased),
                "completed": self._completed,
                "failed": self._failed,
                "assets_locked": len(self._asset_leases),
                "last_nack_reason": self._last_nack_reason,
            }


class MysqlPollingQueue(InMemoryTaskQueue):
    """默认零依赖实现：内存租约 + 从 ``TaskRepository`` 轮询候选补充队列。

    ``repository`` 只需实现 ``list_tasks(status=..., limit=..., tenant_id=...)``；
    轮询到的任务使用 ``environment_id`` 作为资产级写锁键（同一环境串行）。
    """

    def __init__(
        self,
        repository: Any | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        lease_ttl_s: float = 60.0,
    ) -> None:
        super().__init__(clock=clock, lease_ttl_s=lease_ttl_s)
        self._repository = repository

    def poll(
        self,
        *,
        status: Any = None,
        limit: int = 20,
        tenant_id: str | None = None,
    ) -> int:
        if self._repository is None:
            return 0
        if status is None:
            from core.tasks.models import TaskStatus

            status = TaskStatus.WAITING_APPROVAL
        tasks = self._repository.list_tasks(
            status=status, limit=max(1, int(limit)), tenant_id=tenant_id
        )
        added = 0
        for task in tasks:
            asset_id = str(
                getattr(task, "environment_id", "")
                or getattr(task, "asset_id", "")
                or "unknown"
            )
            task_id = str(getattr(task, "task_id", ""))
            if not task_id:
                continue
            try:
                self.enqueue(
                    QueueTask(
                        task_id=task_id,
                        asset_id=asset_id,
                        tenant_id=str(getattr(task, "tenant_id", "") or ""),
                        priority=str(getattr(task, "risk_level", "P2") or "P2"),
                        payload={"goal": str(getattr(task, "goal", "") or "")},
                    )
                )
            except TaskQueueError:
                continue
            added += 1
        return added


class ControlDbTaskQueue(TaskQueuePort):
    """跨进程持久化队列：``dg_system.worker_leases`` + ``GET_LOCK`` 资产互斥。"""

    def __init__(
        self,
        control_client: Any,
        *,
        repository: Any | None = None,
        clock: Callable[[], float] = time.monotonic,
        lease_ttl_s: float = 60.0,
    ) -> None:
        self._control_client = control_client
        self._repository = repository
        self._clock = clock
        self._lease_ttl_s = max(1.0, float(lease_ttl_s))
        self._lock = threading.RLock()
        self._pending: list[QueueTask] = []
        self._leased: dict[str, Reservation] = {}
        self._leased_assets: dict[str, str] = {}
        self._completed = 0
        self._failed = 0
        self._last_nack_reason = ""

    # -- 入队 ----------------------------------------------------------
    def enqueue(self, task: QueueTask) -> str:
        if not task.task_id or not task.asset_id:
            raise TaskQueueError("task_id 与 asset_id 不能为空")
        with self._lock:
            existing = task.task_id in self._leased or any(
                item.task_id == task.task_id for item in self._pending
            )
            if existing:
                raise TaskQueueError(f"任务已存在：{task.task_id}")
            self._pending.append(task)
        return task.task_id

    def poll(
        self,
        *,
        status: Any = None,
        limit: int = 20,
        tenant_id: str | None = None,
    ) -> int:
        if self._repository is None or not hasattr(self._repository, "list_tasks"):
            return 0
        if status is None:
            from core.tasks.models import TaskStatus

            status = TaskStatus.WAITING_APPROVAL
        tasks = self._repository.list_tasks(
            status=status, limit=max(1, int(limit)), tenant_id=tenant_id
        )
        added = 0
        for task in tasks:
            asset_id = str(
                getattr(task, "environment_id", "")
                or getattr(task, "asset_id", "")
                or "unknown"
            )
            task_id = str(getattr(task, "task_id", ""))
            if not task_id:
                continue
            try:
                self.enqueue(
                    QueueTask(
                        task_id=task_id,
                        asset_id=asset_id,
                        tenant_id=str(getattr(task, "tenant_id", "") or ""),
                        priority=str(getattr(task, "risk_level", "P2") or "P2"),
                        payload={"goal": str(getattr(task, "goal", "") or "")},
                    )
                )
            except TaskQueueError:
                continue
            added += 1
        return added

    # -- 租约 ----------------------------------------------------------
    def _expire_local_locked(self) -> None:
        now = self._clock()
        for task_id, reservation in list(self._leased.items()):
            if reservation.expires_at <= now:
                self._leased.pop(task_id, None)
                self._leased_assets.pop(reservation.task.asset_id, None)
                if not any(item.task_id == task_id for item in self._pending):
                    self._pending.append(reservation.task)

    def _try_lease(
        self, task: QueueTask, worker_id: str, ttl_s: float
    ) -> Reservation | None:
        # FIX-07：租约 id 与 fencing_token 必须与 LeaseService.acquire() 同语义：
        # 规范前缀 + 当前 task 历史最大 token + 1（禁止 time.time_ns()）。
        from core.tasks.models import new_id

        lock_name = f"aegisforge:asset-lock:{task.asset_id}"
        lease_id = new_id("lease")
        token = 0
        ttl_us = int(max(1.0, ttl_s) * 1_000_000)
        inserted = 0
        worker_lease: "WorkerLease | None" = None
        try:
            with self._control_client.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(ACQUIRE_ASSET_LOCK_SQL, (lock_name,))
                    if scalar(cur.fetchone()) != 1:
                        return None
                    try:
                        # 同一 GET_LOCK 临界区内先清掉过期 ACTIVE 占位行，
                        # 根除 uq_worker_leases_active_task 的 1062 冲突。
                        cur.execute(
                            CONTROL_EXPIRE_STALE_SQL, (task.asset_id, task.task_id)
                        )
                        cur.execute(CONTROL_MAX_TOKEN_SQL, (task.task_id,))
                        token = int(scalar(cur.fetchone()) or 0) + 1
                        cur.execute(
                            CONTROL_INSERT_SQL,
                            (
                                lease_id,
                                task.task_id,
                                task.tenant_id,
                                worker_id,
                                task.asset_id,
                                token,
                                ttl_us,
                                task.asset_id,
                            ),
                        )
                        inserted = int(cur.rowcount or 0)
                        if inserted > 0:
                            cur.execute(CONTROL_FETCH_LEASE_SQL, (lease_id,))
                            row = cur.fetchone()
                            if row is not None:
                                worker_lease = _lease_from_row(row)
                    finally:
                        cur.execute(RELEASE_ASSET_LOCK_SQL, (lock_name,))
                        cur.fetchone()
        except Exception as exc:  # noqa: BLE001 - 统一归一化为数据库结构化错误
            rethrow_db_error(exc)
        if inserted <= 0:
            return None
        if worker_lease is None:
            raise TaskQueueError(f"租约 {lease_id} 已写入但无法回读")
        return Reservation(
            task=task,
            worker_id=worker_id,
            fencing_token=str(token),
            expires_at=self._clock() + ttl_s,
            worker_lease=worker_lease,
        )

    def reserve(
        self, worker_id: str, *, lease_ttl_s: float | None = None
    ) -> Reservation | None:
        ttl = self._lease_ttl_s if lease_ttl_s is None else max(1.0, float(lease_ttl_s))
        with self._lock:
            self._expire_local_locked()
            if not self._pending:
                self.poll()
            for task in list(self._pending):
                if task.asset_id in self._leased_assets:
                    continue
                reservation = self._try_lease(task, worker_id, ttl)
                if reservation is None:
                    continue
                self._pending.remove(task)
                self._leased[task.task_id] = reservation
                self._leased_assets[task.asset_id] = task.task_id
                return reservation
        return None

    def _release_row(self, task_id: str, fencing_token: str) -> int:
        try:
            return int(
                self._control_client.execute(
                    CONTROL_RELEASE_SQL, (task_id, token_value(fencing_token))
                )
                or 0
            )
        except Exception as exc:  # noqa: BLE001
            rethrow_db_error(exc)
        raise AssertionError("unreachable")

    def _forget_locked(self, task_id: str) -> Reservation | None:
        reservation = self._leased.pop(task_id, None)
        if reservation is not None:
            self._leased_assets.pop(reservation.task.asset_id, None)
        return reservation

    def ack(self, task_id: str, *, fencing_token: str) -> None:
        with self._lock:
            if self._release_row(task_id, fencing_token) <= 0:
                raise StaleFencingToken(f"任务 {task_id} 的 fencing_token 已过期")
            self._forget_locked(task_id)
            self._completed += 1

    def nack(
        self, task_id: str, *, fencing_token: str, reason: str = ""
    ) -> None:
        with self._lock:
            if self._release_row(task_id, fencing_token) <= 0:
                raise StaleFencingToken(f"任务 {task_id} 的 fencing_token 已过期")
            reservation = self._forget_locked(task_id)
            if reservation is not None and not any(
                item.task_id == task_id for item in self._pending
            ):
                self._pending.append(reservation.task)
            self._failed += 1
            self._last_nack_reason = str(reason or "")

    def heartbeat(
        self, task_id: str, *, fencing_token: str, lease_ttl_s: float | None = None
    ) -> bool:
        ttl = self._lease_ttl_s if lease_ttl_s is None else max(1.0, float(lease_ttl_s))
        ttl_us = int(ttl * 1_000_000)
        try:
            affected = self._control_client.execute(
                CONTROL_HEARTBEAT_SQL,
                (ttl_us, task_id, token_value(fencing_token)),
            )
        except Exception as exc:  # noqa: BLE001
            rethrow_db_error(exc)
        return int(affected or 0) > 0

    # -- 观测 ----------------------------------------------------------
    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "backend": "control_db",
                "pending": len(self._pending),
                "leased": len(self._leased),
                "completed": self._completed,
                "failed": self._failed,
                "assets_locked": len(self._leased_assets),
                "last_nack_reason": self._last_nack_reason,
            }


class RedisStreamsQueue:
    """可选 Redis Streams 队列适配器（需 ``aegisforge[queue]``）。

    未安装 ``redis`` 依赖时构造期显式失败，避免"看起来支持但实际不工作"。
    心跳/确认/退回均通过 Lua 原子 CAS 校验 ``fencing_token``，旧 token 一律
    抛 :class:`StaleFencingToken`。
    """

    def __init__(
        self,
        url: str | None = None,
        *,
        _redis: Any | None = None,
        stream: str = "aegisforge:tasks",
        group: str = "aegisforge-workers",
        consumer: str = "worker",
        lease_ttl_ms: int = 60_000,
    ) -> None:
        if _redis is None:
            try:
                import redis  # type: ignore[import-not-found]
            except ImportError as exc:  # pragma: no cover - 可选依赖分支
                raise QueueUnavailable(
                    "RedisStreamsQueue 需要安装可选依赖 aegisforge[queue]"
                ) from exc
            if not url:
                raise QueueUnavailable("RedisStreamsQueue 需要 url 或注入的 redis 客户端")
            _redis = redis.Redis.from_url(url, decode_responses=True)
        self._redis = _redis
        self._stream = stream
        self._group = group
        self._consumer = consumer
        self._lease_ttl_ms = int(lease_ttl_ms)
        self._reserved: dict[str, tuple[QueueTask, dict[str, str]]] = {}
        self._skipped = 0
        try:
            self._redis.xgroup_create(stream, group, id="0", mkstream=True)
        except Exception:  # noqa: BLE001 - BUSYGROUP 表示组已存在
            pass

    # -- 内部 ----------------------------------------------------------
    @staticmethod
    def _lock_key(asset_id: str) -> str:
        return f"aegisforge:asset-lock:{asset_id}"

    @staticmethod
    def _message_id(fencing_token: str) -> str:
        return str(fencing_token).rsplit(":", 1)[-1]

    @staticmethod
    def _parse_task(fields: Mapping[str, Any]) -> QueueTask:
        raw_payload = fields.get("payload", "")
        payload: dict[str, Any] = {}
        if raw_payload:
            try:
                parsed = json.loads(str(raw_payload))
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                payload = parsed
        return QueueTask(
            task_id=str(fields.get("task_id", "")),
            asset_id=str(fields.get("asset_id", "")),
            tenant_id=str(fields.get("tenant_id", "")),
            priority=str(fields.get("priority", "P2")),
            payload=payload,
        )

    def _read_message(self, message_id: str) -> dict[str, str] | None:
        rows = self._redis.xrange(self._stream, min=message_id, max=message_id, count=1)
        if not rows:
            return None
        _mid, fields = rows[0]
        return dict(fields)

    def _resolve(
        self, task_id: str, fencing_token: str
    ) -> tuple[QueueTask, dict[str, str]] | None:
        cached = self._reserved.get(task_id)
        if cached is not None:
            return cached
        fields = self._read_message(self._message_id(fencing_token))
        if fields is None:
            return None
        return self._parse_task(fields), fields

    # -- 队列端口 ------------------------------------------------------
    def enqueue(self, task: QueueTask) -> str:
        return str(
            self._redis.xadd(
                self._stream,
                {
                    "task_id": task.task_id,
                    "asset_id": task.asset_id,
                    "tenant_id": task.tenant_id,
                    "priority": task.priority,
                    "payload": json.dumps(
                        task.payload, ensure_ascii=False, sort_keys=True
                    ),
                },
            )
        )

    def _claim_idle(
        self, consumer: str, min_idle_ms: int
    ) -> list[tuple[str, dict[str, Any]]]:
        """用 ``XAUTOCLAIM`` 接管其它 Worker 超时未确认的消息。

        资产锁冲突时消息会留在当前消费者的 PEL 中（绝不 ``xdel`` 丢弃），
        下一次 ``reserve`` 通过本方法在租约空闲后把消息收回，避免永久卡死。
        低版本客户端/替身缺少该命令时降级为空列表（不改变既有行为）。
        """
        claim = getattr(self._redis, "xautoclaim", None)
        if claim is None:
            return []
        try:
            result = claim(
                self._stream,
                self._group,
                consumer,
                int(min_idle_ms),
                start_id="0-0",
                count=10,
            )
        except Exception:  # noqa: BLE001 - 旧版本/不支持的实现降级
            return []
        if not result or len(result) < 2:
            return []
        return [(mid, dict(fields)) for mid, fields in result[1] or () if fields]

    def reserve(
        self, worker_id: str, *, lease_ttl_s: float | None = None
    ) -> Reservation | None:
        ttl_s = (
            self._lease_ttl_ms / 1000.0
            if lease_ttl_s is None
            else max(1.0, float(lease_ttl_s))
        )
        ttl_ms = int(max(1.0, ttl_s) * 1000)
        consumer = f"{self._consumer}:{worker_id}"
        candidates = self._claim_idle(consumer, ttl_ms)
        if not candidates:
            batch = self._redis.xreadgroup(
                self._group,
                consumer,
                {self._stream: ">"},
                count=10,
            )
            for _stream, messages in batch or ():
                candidates.extend((mid, dict(fields)) for mid, fields in messages)
        for message_id, fields in candidates:
            task = self._parse_task(fields)
            if not task.task_id or not task.asset_id:
                continue
            token = f"{task.task_id}:{message_id}"
            if self._redis.set(
                self._lock_key(task.asset_id),
                token,
                nx=True,
                px=ttl_ms,
            ):
                self._reserved[task.task_id] = (task, dict(fields))
                return Reservation(
                    task=task,
                    worker_id=worker_id,
                    fencing_token=token,
                    expires_at=time.monotonic() + ttl_s,
                )
            # 同资产锁被其它 Worker 持有：消息保留在 PEL（不 xdel、不丢任务），
            # 记录跳过计数，交由后续 XAUTOCLAIM 在租约空闲后接管。
            self._skipped += 1
        return None

    def _release(self, task_id: str, fencing_token: str) -> tuple[str, str]:
        resolved = self._resolve(task_id, fencing_token)
        if resolved is None:
            raise StaleFencingToken(f"任务 {task_id} 没有可校验的租约锁")
        task, _fields = resolved
        lock_key = self._lock_key(task.asset_id)
        result = self._redis.eval(_REDIS_RELEASE_LUA, 1, lock_key, fencing_token)
        if int(result or 0) == 0:
            raise StaleFencingToken(f"任务 {task_id} 的 fencing_token 已过期")
        return task.asset_id, self._message_id(fencing_token)

    def ack(self, task_id: str, *, fencing_token: str) -> None:
        _asset_id, message_id = self._release(task_id, fencing_token)
        self._redis.xack(self._stream, self._group, message_id)
        self._reserved.pop(task_id, None)

    def nack(
        self, task_id: str, *, fencing_token: str, reason: str = ""
    ) -> None:
        _asset_id, message_id = self._release(task_id, fencing_token)
        resolved = self._resolve(task_id, fencing_token)
        fields = resolved[1] if resolved is not None else {"task_id": task_id}
        self._redis.xadd(self._stream, fields)
        self._redis.xack(self._stream, self._group, message_id)
        self._reserved.pop(task_id, None)

    def heartbeat(
        self, task_id: str, *, fencing_token: str, lease_ttl_s: float | None = None
    ) -> bool:
        resolved = self._resolve(task_id, fencing_token)
        if resolved is None:
            raise StaleFencingToken(f"任务 {task_id} 没有可校验的租约锁")
        task, _fields = resolved
        ttl_ms = (
            self._lease_ttl_ms
            if lease_ttl_s is None
            else int(max(1.0, float(lease_ttl_s)) * 1000)
        )
        result = self._redis.eval(
            _REDIS_HEARTBEAT_LUA,
            1,
            self._lock_key(task.asset_id),
            fencing_token,
            ttl_ms,
        )
        if int(result or 0) == 0:
            raise StaleFencingToken(f"任务 {task_id} 的 fencing_token 已过期")
        return True

    def stats(self) -> dict[str, Any]:
        return {
            "backend": "redis-streams",
            "stream": self._stream,
            "group": self._group,
            "consumer": self._consumer,
            "reserved": len(self._reserved),
            "assets_locked": len(self._reserved),
            "skipped": self._skipped,
        }


class ConcurrentWorkerPool:
    """受控多并发消费器：不同资产并行，同资产由队列租约互斥。"""

    def __init__(
        self,
        queue: TaskQueuePort,
        handler: Callable[[Reservation], Any],
        *,
        max_workers: int = 4,
        lease_ttl_s: float | None = None,
        max_tasks: int | None = None,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers 至少为 1")
        self._queue = queue
        self._handler = handler
        self._max_workers = int(max_workers)
        self._lease_ttl_s = lease_ttl_s
        self._max_tasks = max_tasks

    def _execute(self, reservation: Reservation) -> Any:
        try:
            result = self._handler(reservation)
        except Exception as exc:  # noqa: BLE001 - 失败必须退回队列（nack）
            self._queue.nack(
                reservation.task.task_id,
                fencing_token=reservation.fencing_token,
                reason=str(exc),
            )
            raise
        self._queue.ack(
            reservation.task.task_id, fencing_token=reservation.fencing_token
        )
        return result

    def run_once(self, worker_id: str = "pool") -> list[Any]:
        results: list[Any] = []
        futures: dict[Future, Reservation] = {}
        with ThreadPoolExecutor(max_workers=self._max_workers) as pool:
            while True:
                while len(futures) < self._max_workers:
                    if self._max_tasks is not None and len(results) + len(futures) >= self._max_tasks:
                        break
                    reservation = self._queue.reserve(
                        worker_id, lease_ttl_s=self._lease_ttl_s
                    )
                    if reservation is None:
                        break
                    futures[pool.submit(self._execute, reservation)] = reservation
                if not futures:
                    break
                done, _ = wait(futures, return_when=FIRST_COMPLETED)
                for future in done:
                    futures.pop(future, None)
                    results.append(future.result())
        return results


__all__ = [
    "ConcurrentWorkerPool",
    "ControlDbTaskQueue",
    "InMemoryTaskQueue",
    "MysqlPollingQueue",
    "QueueTask",
    "QueueUnavailable",
    "RedisStreamsQueue",
    "Reservation",
    "StaleFencingToken",
    "TaskQueueError",
    "TaskQueuePort",
]