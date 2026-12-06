"""V7.2 / C-RUNNER-CONCURRENCY@1：WorkerRunner 受控多并发路径单元测试。

覆盖三件事：

- **同资产串行**：同一 ``environment_id`` 的候选由队列资产级互斥键串行化，
  任意时刻只有一个任务在执行；
- **不同资产并发**：不同 ``environment_id`` 的候选可真正并行推进；
- **StaleFencingToken**：租约过期后旧 ``fencing_token`` 的 ack 必须被拒绝，
  防止旧 Worker 的滞后写入穿透到共享资产。

全部离线：用假仓储/假 Worker/内存队列，不连任何数据库。
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from core.gateway.leases import LeaseRepository, LeaseService
from core.tasks.models import Task, TaskStatus, TaskStep, utc_now
from core.tools.contracts import ToolStatus
from core.worker.worker import Worker
from test_v7_2_queue import FakeControlDb, FakeMysqlClient
from workers.discovery import Candidate
from workers.queue import (
    ControlDbTaskQueue,
    InMemoryTaskQueue,
    QueueTask,
    StaleFencingToken,
)
from workers.runner import WorkerRunner

TENANT = "tenant_local"


def _task(
    task_id: str,
    *,
    environment_id: str,
    status: TaskStatus = TaskStatus.WAITING_APPROVAL,
    state_version: int = 1,
) -> Task:
    now = utc_now()
    return Task(
        task_id=task_id,
        run_id=f"run_{task_id}",
        goal=f"goal {task_id}",
        status=status,
        created_at=now,
        updated_at=now,
        tenant_id=TENANT,
        environment_id=environment_id,
        state_version=state_version,
    )


def _candidate(task: Task) -> Candidate:
    approval = SimpleNamespace(
        approval_id=f"apr_{task.task_id}",
        task_id=task.task_id,
        tool_name="mysql_lab_update_order_note",
        step_id=f"step_{task.task_id}",
        requested_by="user_operator",
    )
    return Candidate(
        task=task,
        approval=approval,  # type: ignore[arg-type]
        tool_name="mysql_lab_update_order_note",
        params={"order_id": 2001},
        step_id=f"step_{task.task_id}",
    )


class _Repo:
    """线程安全的假任务仓储；只提供执行路径真正读取的方法。"""

    def __init__(self, tasks: list[Task]) -> None:
        self._lock = threading.Lock()
        self._tasks: dict[str, Task] = {task.task_id: task for task in tasks}

    def get_task(self, task_id: str, *, tenant_id: str | None = None) -> Task:
        with self._lock:
            return self._tasks[task_id]

    def list_tasks(
        self,
        status: TaskStatus | None = None,
        limit: int = 50,
        *,
        tenant_id: str | None = None,
    ) -> list[Task]:
        with self._lock:
            rows = [
                task
                for task in self._tasks.values()
                if status is None or task.status is status
            ]
        return rows[:limit]

    def list_steps(self, task_id: str) -> list[TaskStep]:
        return []

    def replace(self, task: Task) -> None:
        with self._lock:
            self._tasks[task.task_id] = task


class _TaskService:
    def __init__(self, repository: _Repo) -> None:
        self._repository = repository

    def transition(self, task_id: str, target: TaskStatus, **kwargs: Any) -> Task:
        task = self._repository.get_task(task_id)
        if task.status is target:
            return task
        updated = task.model_copy(
            update={"status": target, "state_version": task.state_version + 1}
        )
        self._repository.replace(updated)
        return updated


class _Probe:
    """观察在途执行并发度；可选 barrier 用于强制并发任务彼此等待。"""

    def __init__(
        self, *, barrier: threading.Barrier | None = None, hold_s: float = 0.0
    ) -> None:
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self._barrier = barrier
        self._hold_s = hold_s

    def enter(self) -> None:
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        if self._barrier is not None:
            self._barrier.wait(timeout=5.0)
        if self._hold_s:
            time.sleep(self._hold_s)

    def exit(self) -> None:
        with self._lock:
            self.active -= 1


class _Worker:
    def __init__(self, probe: _Probe) -> None:
        self.worker_id = "worker_test_01"
        self._probe = probe

    def acquire_lease(self, task_id: str, environment_id: str, ttl_s: float) -> Any:
        return SimpleNamespace(lease_id=f"lease_{task_id}", task_id=task_id)

    def heartbeat(self, ttl_s: float) -> Any:
        return SimpleNamespace(ttl_s=ttl_s)

    def submit(
        self,
        tool_name: str,
        params: dict[str, Any],
        *,
        step_id: str | None,
        state_version: int,
        tool_version: str | None = None,
        ttl_s: float = 60,
        approval_id: str | None = None,
    ) -> Any:
        self._probe.enter()
        try:
            return SimpleNamespace(status=ToolStatus.SUCCESS)
        finally:
            self._probe.exit()

    def release(self) -> Any:
        return SimpleNamespace(lease_id="lease_test")


class _NullHeartbeat:
    """不启动线程的心跳替身（避免测试里出现真实后台线程）。"""

    lost = False

    def start(self) -> None:
        pass

    def stop(self, *, timeout_s: float = 5.0) -> None:
        pass


class _Stack:
    def __init__(
        self, tasks: list[Task], *, probe: _Probe, settings: SimpleNamespace
    ) -> None:
        self.tenant_id = TENANT
        self.worker_id = "worker_test_01"
        self.repository = _Repo(tasks)
        self.task_service = _TaskService(self.repository)
        self.audit = None
        self.settings = settings
        self._probe = probe
        self.lease_service = SimpleNamespace(
            repository=SimpleNamespace(get_active=lambda task_id: None)
        )

    def worker_for(self, actor_user_id: str) -> Any:
        return _Worker(self._probe)


def _settings(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "worker_poll_interval_s": 0.01,
        "worker_shutdown_grace_s": 5.0,
        "worker_lease_ttl_s": 30.0,
        "worker_heartbeat_interval_s": 10.0,
        "gateway_envelope_ttl_s": 60.0,
        "worker_actor_user_id": "system:worker",
        "worker_max_concurrency": 2,
        "worker_multi_concurrency_enabled": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _runner(
    stack: _Stack,
    candidates: list[Candidate],
    settings: SimpleNamespace,
    queue: InMemoryTaskQueue,
) -> WorkerRunner:
    return WorkerRunner(
        stack,
        task_queue=queue,
        discover=lambda _stack, limit: list(candidates),
        heartbeat_factory=lambda worker, *, interval_s, ttl_s, name="x": _NullHeartbeat(),
    )


def test_concurrent_same_asset_is_serialized() -> None:
    tasks = [
        _task("task_shared_1", environment_id="asset_shared"),
        _task("task_shared_2", environment_id="asset_shared"),
    ]
    candidates = [_candidate(task) for task in tasks]
    probe = _Probe(hold_s=0.05)
    settings = _settings(worker_max_concurrency=2)
    stack = _Stack(tasks, probe=probe, settings=settings)
    queue = InMemoryTaskQueue()

    report = _runner(stack, candidates, settings, queue).run_once()

    assert report.executed == 2
    assert report.clean is True
    assert probe.max_active == 1, "同资产候选必须在资产级写锁下串行执行"


def test_concurrent_different_assets_run_in_parallel() -> None:
    tasks = [
        _task("task_asset_a", environment_id="asset_a"),
        _task("task_asset_b", environment_id="asset_b"),
    ]
    candidates = [_candidate(task) for task in tasks]
    # 两个任务必须同时到达屏障才能通过：串行实现会超时并退化为 FAILED。
    probe = _Probe(barrier=threading.Barrier(2))
    settings = _settings(worker_max_concurrency=2)
    stack = _Stack(tasks, probe=probe, settings=settings)
    queue = InMemoryTaskQueue()

    report = _runner(stack, candidates, settings, queue).run_once()

    assert report.executed == 2
    assert probe.max_active == 2, "不同资产候选应真正并行推进"


def test_stale_fencing_token_is_rejected() -> None:
    clock = {"now": 1000.0}
    queue = InMemoryTaskQueue(clock=lambda: clock["now"], lease_ttl_s=10.0)
    queue.enqueue(QueueTask(task_id="task_lock", asset_id="asset_a"))

    first = queue.reserve("worker_a")
    assert first is not None
    stale_token = first.fencing_token

    # 租约过期后由另一 Worker 抢占同资产；旧 token 必须被拒绝。
    clock["now"] += 20.0
    second = queue.reserve("worker_b")
    assert second is not None
    assert second.fencing_token != stale_token

    with pytest.raises(StaleFencingToken):
        queue.ack("task_lock", fencing_token=stale_token)

    # 新 token 的确认必须成功，且仅一次。
    queue.ack("task_lock", fencing_token=second.fencing_token)
    assert queue.stats()["completed"] == 1


def test_control_db_queue_leases_are_attached_not_reacquired() -> None:
    """FIX-07 防回归：真实 ControlDbTaskQueue + LeaseService + 并发 WorkerRunner。

    旧实现会在队列 `reserve()` 已插入 ACTIVE 行后再 `acquire_lease()`，从而被
    `LeaseService` 判成 LEASE_CONFLICT 并全量跳过。这里用共享状态替身强制走
    真实现路径，并要求 Gateway 侧以同一 `LeaseService.verify()` 验签通过。
    """
    db = FakeControlDb()
    client = FakeMysqlClient(db)
    queue = ControlDbTaskQueue(client)
    lease_service = LeaseService(LeaseRepository(client))
    tasks = [
        _task("task_control_a", environment_id="asset_control_a"),
        _task("task_control_b", environment_id="asset_control_b"),
    ]
    candidates = [_candidate(task) for task in tasks]
    probe = _Probe(barrier=threading.Barrier(2))
    settings = _settings(worker_max_concurrency=2)
    stack = _Stack(tasks, probe=probe, settings=settings)

    class _VerifyingGateway:
        def execute(self, envelope: Any, params: dict[str, Any]) -> Any:
            # 等价于 ToolGateway 的租约校验：队列签出的租约必须能通过 verify。
            lease_service.verify(
                envelope.lease_id,
                envelope.task_id,
                envelope.worker_id,
                envelope.fencing_token,
            )
            probe.enter()
            try:
                return SimpleNamespace(status=ToolStatus.SUCCESS)
            finally:
                probe.exit()

    gateway = _VerifyingGateway()

    def worker_for(actor_user_id: str) -> Worker:
        return Worker(
            "worker_test_01",
            TENANT,
            actor_user_id,
            lease_service,
            gateway,  # type: ignore[arg-type]
            signing_key=b"v72-unit-test-signing-key-32bytes",
        )

    stack.worker_for = worker_for  # type: ignore[method-assign]
    stack.lease_service = lease_service

    runner = WorkerRunner(
        stack,
        task_queue=queue,
        discover=lambda _stack, limit: list(candidates),
        heartbeat_factory=lambda worker, *, interval_s, ttl_s: _NullHeartbeat(),
    )
    report = runner.run_once()

    assert report.executed == 2
    assert report.skipped == 0
    assert report.clean is True
    assert probe.max_active == 2, "两个不同资产应真正并行执行"
    assert queue.stats()["completed"] == 2
    assert len(db.rows) == 2
    assert all(row["status"] == "RELEASED" for row in db.rows), (
        "数据库 RELEASED 应由外层 queue.ack() 统一写入"
    )