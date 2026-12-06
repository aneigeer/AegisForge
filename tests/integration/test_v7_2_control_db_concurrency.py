"""FIX-07B：真实 MySQL 8 控制库上的跨实例并发租约回归。

验证三件在替身上无法替代的事实：

1. 两个 ``ControlDbTaskQueue`` 实例 + 两个 ``WorkerRunner`` 并发执行时，
   队列签出的租约直接由 Worker 绑定，绝不再被 ``LeaseService.acquire()``
   判成 ``LEASE_CONFLICT`` 全量跳过（``executed >= 1, skipped == 0``）；
2. 崩溃遗留的过期 ACTIVE 行占用 ``uq_worker_leases_active_task`` 时，
   直接 INSERT 仍报 1062，但队列在同一 ``GET_LOCK`` 临界区内先置 EXPIRED
   后可无冲突接管，且 fencing_token 严格按 ``max + 1`` 递增；
3. 旧 token 的 ``queue.ack`` / ``queue.heartbeat`` / ``LeaseService.verify``
   一律被拒绝，执行完的租约真实落库为 RELEASED。

所有造数只写 ``dg_system.tasks`` / ``dg_system.worker_leases``，测试结束由
管理员连接按 task_id 精确清理；无 ``DG_ADMIN_DSN`` 时在造数之前 warning +
skip，绝不留下坏数据、不改库结构、不写任何真实凭据。
"""

from __future__ import annotations

import warnings
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from core.config import Settings
from core.errors import DBGuardianError, WorkerLeaseInvalidError
from core.gateway.leases import LeaseRepository, LeaseService
from core.tasks.models import Task, TaskStatus, new_id, utc_now
from core.tasks.repository import TaskRepository
from core.tools.contracts import ToolStatus
from core.worker.worker import Worker
from database.mysql.connection import MysqlClient
from workers.discovery import Candidate
from workers.queue import ControlDbTaskQueue, QueueTask, StaleFencingToken
from workers.runner import WorkerRunner

pytestmark = pytest.mark.integration

SIGNING_KEY = b"v72-real-mysql-test-signing-key-32b"


@pytest.fixture(scope="module")
def control_facts(settings: Settings, control_client: MysqlClient) -> dict[str, Any]:
    """只做只读探测：控制库可达 + 至少一个租户 + 两个环境。"""
    try:
        control_client.ping()
    except DBGuardianError as exc:
        pytest.skip(f"需真实 MySQL 控制库：control_client 不可用（{exc.code.value}）")

    # tasks 的外键是 (tenant_id, environment_id) 复合键：必须从同一租户下
    # 取两个真实存在的环境组合，不能随意拼不同租户的环境 id。
    pairs = control_client.fetch_all(
        "SELECT tenant_id, environment_id FROM dg_system.environments "
        "ORDER BY tenant_id, environment_id"
    )
    by_tenant: dict[str, list[str]] = {}
    for row in pairs:
        by_tenant.setdefault(str(row["tenant_id"]), []).append(str(row["environment_id"]))
    chosen = next(
        ((tenant, envs[:2]) for tenant, envs in sorted(by_tenant.items()) if len(envs) >= 2),
        None,
    )
    if chosen is None:
        pytest.skip("需真实 MySQL 控制库：同一租户下至少需要两个 environment_id")
    return {"tenant_id": chosen[0], "environments": chosen[1]}


@pytest.fixture
def admin_cleanup(
    settings: Settings, control_client: MysqlClient
) -> Iterator[tuple[MysqlClient, Any]]:
    """管理员清理器；无 DG_ADMIN_DSN 时不造数（warning + skip）。"""
    if settings.admin_dsn is None:
        warnings.warn(
            "未配置 DG_ADMIN_DSN，跳过真库并发测试清理；"
            "为避免残留坏数据，本用例在造数前整体 SKIPPED",
            UserWarning,
        )
        pytest.skip("未配置 DG_ADMIN_DSN，无法安全清理 worker_leases 测试数据")

    admin = MysqlClient(
        settings.admin_dsn,
        database_id="dg_admin",
        read_only=False,
        connect_timeout_s=settings.connect_timeout_s,
        statement_timeout_ms=settings.statement_timeout_ms,
        max_result_rows=settings.max_result_rows,
    )
    # 存在 DSN 但认证失败同样没有清理能力：必须在造数之前判定，杜绝残留。
    try:
        admin.ping()
    except DBGuardianError as exc:
        warnings.warn(
            f"DG_ADMIN_DSN 连接失败（{exc.code.value}），跳过真库并发测试；"
            "本用例在造数前整体 SKIPPED",
            UserWarning,
        )
        pytest.skip(f"DG_ADMIN_DSN 不可用（{exc.code.value}），无法安全清理测试数据")

    created: list[str] = []

    def track(task_id: str) -> None:
        created.append(task_id)

    yield admin, track

    if not created:
        return
    placeholders = ",".join(["%s"] * len(created))
    for table in ("worker_leases", "tasks"):
        try:
            admin.execute(
                f"DELETE FROM dg_system.{table} WHERE task_id IN ({placeholders})",
                tuple(created),
            )
        except DBGuardianError as exc:
            warnings.warn(
                f"清理 dg_system.{table} 失败（{exc.code.value}）；"
                f"未清理 task_id={created}，请人工核对",
                UserWarning,
            )


def _create_task(
    client: MysqlClient, *, task_id: str, tenant_id: str, environment_id: str
) -> None:
    now = utc_now().replace(tzinfo=None)
    client.execute(
        "INSERT INTO dg_system.tasks "
        "(task_id, run_id, goal, status, created_at, updated_at, tenant_id, environment_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (
            task_id,
            f"run_{task_id}",
            "V7.2 真库并发租约回归",
            TaskStatus.WAITING_APPROVAL.value,
            now,
            now,
            tenant_id,
            environment_id,
        ),
    )


class _SqlTaskService:
    """只做受控状态迁移的 UPDATE；事件仍由正式审计链负责，此处不伪造。"""

    def __init__(self, client: MysqlClient) -> None:
        self._client = client

    def transition(
        self, task_id: str, target: TaskStatus, **kwargs: Any
    ) -> Task | None:
        self._client.execute(
            "UPDATE dg_system.tasks SET status = %s, state_version = state_version + 1, "
            "updated_at = NOW(6) WHERE task_id = %s",
            (target.value, task_id),
        )
        return None


class _VerifyingGateway:
    """真实 Worker 会调用它；这里等价于 ToolGateway 的租约验签步骤。"""

    def __init__(self, lease_service: LeaseService) -> None:
        self._lease_service = lease_service

    def execute(self, envelope: Any, params: dict[str, Any]) -> Any:
        self._lease_service.verify(
            envelope.lease_id,
            envelope.task_id,
            envelope.worker_id,
            envelope.fencing_token,
        )
        return SimpleNamespace(status=ToolStatus.SUCCESS, tool_call_id=None)


class _NoHeartbeat:
    """避免测试里出现后台线程；真实心跳由用例显式调用 LeaseService 验证。"""

    lost = False

    def start(self) -> None:
        return None

    def stop(self, *, timeout_s: float = 5.0) -> None:
        return None


def _candidate(task: Task) -> Candidate:
    return Candidate(
        task=task,
        approval=SimpleNamespace(  # type: ignore[arg-type]
            approval_id=f"apr_{task.task_id}",
            task_id=task.task_id,
            requested_by="user_operator",
        ),
        tool_name="mysql_lab_update_order_note",
        params={},
        step_id=None,
    )


def _runner(
    *,
    control_client: MysqlClient,
    lease_service: LeaseService,
    repository: TaskRepository,
    queue: ControlDbTaskQueue,
    worker_id: str,
    tenant_id: str,
    candidate: Candidate,
) -> WorkerRunner:
    gateway = _VerifyingGateway(lease_service)
    settings = SimpleNamespace(
        worker_poll_interval_s=0.01,
        worker_shutdown_grace_s=5.0,
        worker_lease_ttl_s=60.0,
        worker_heartbeat_interval_s=10.0,
        gateway_envelope_ttl_s=60.0,
        worker_actor_user_id="system:worker",
        worker_max_concurrency=2,
        worker_multi_concurrency_enabled=True,
    )

    def worker_for(actor_user_id: str) -> Worker:
        return Worker(
            worker_id,
            tenant_id,
            actor_user_id,
            lease_service,
            gateway,  # type: ignore[arg-type]
            signing_key=SIGNING_KEY,
        )

    stack = SimpleNamespace(
        settings=settings,
        tenant_id=tenant_id,
        worker_id=worker_id,
        repository=repository,
        task_service=_SqlTaskService(control_client),
        lease_service=lease_service,
        audit=None,
        worker_for=worker_for,
    )
    return WorkerRunner(
        stack,  # type: ignore[arg-type]
        task_queue=queue,
        discover=lambda _stack, limit: [candidate],
        heartbeat_factory=lambda worker, *, interval_s, ttl_s: _NoHeartbeat(),
    )


def test_real_control_db_cross_instance_concurrency_executes_without_conflict(
    settings: Settings,
    control_client: MysqlClient,
    control_facts: dict[str, Any],
    admin_cleanup: tuple[MysqlClient, Any],
) -> None:
    """两个实例各领一条不同资产任务：不得出现 LEASE_CONFLICT 跳过。"""
    _admin, track = admin_cleanup
    tenant_id = control_facts["tenant_id"]
    task_ids = [new_id("task") for _ in range(2)]
    for task_id, environment_id in zip(task_ids, control_facts["environments"]):
        _create_task(
            control_client,
            task_id=task_id,
            tenant_id=tenant_id,
            environment_id=environment_id,
        )
        track(task_id)

    repository = TaskRepository(control_client)
    lease_service = LeaseService(LeaseRepository(control_client))
    candidates = [
        _candidate(repository.get_task(task_id, tenant_id=tenant_id))
        for task_id in task_ids
    ]
    runners = [
        _runner(
            control_client=control_client,
            lease_service=lease_service,
            repository=repository,
            queue=ControlDbTaskQueue(control_client),
            worker_id=f"v72_worker_{index}",
            tenant_id=tenant_id,
            candidate=candidate,
        )
        for index, candidate in enumerate(candidates)
    ]

    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(lambda runner: runner.run_once(), runners))

    assert [report.executed for report in reports] == [1, 1]
    assert [report.skipped for report in reports] == [0, 0]
    rows = control_client.fetch_all(
        "SELECT task_id, status, fencing_token FROM dg_system.worker_leases "
        "WHERE task_id IN (%s, %s)",
        tuple(task_ids),
    )
    assert len(rows) == 2
    assert {str(row["status"]) for row in rows} == {"RELEASED"}
    assert all(int(row["fencing_token"]) >= 1 for row in rows)


def test_real_control_db_expired_takeover_and_stale_token_rejection(
    settings: Settings,
    control_client: MysqlClient,
    control_facts: dict[str, Any],
    admin_cleanup: tuple[MysqlClient, Any],
) -> None:
    """过期 ACTIVE 占位：直插 1062，队列接管无冲突，旧 token 严格拒绝。"""
    _admin, track = admin_cleanup
    tenant_id = control_facts["tenant_id"]
    environment_id = control_facts["environments"][0]
    task_id = new_id("task")
    legacy_id = new_id("lease")
    _create_task(
        control_client,
        task_id=task_id,
        tenant_id=tenant_id,
        environment_id=environment_id,
    )
    track(task_id)

    control_client.execute(
        "INSERT INTO dg_system.worker_leases "
        "(lease_id, task_id, tenant_id, worker_id, environment_id, fencing_token, "
        " status, issued_at, heartbeat_at, expires_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, 'ACTIVE', "
        "DATE_SUB(NOW(6), INTERVAL 10 SECOND), DATE_SUB(NOW(6), INTERVAL 10 SECOND), "
        "DATE_SUB(NOW(6), INTERVAL 5 SECOND))",
        (legacy_id, task_id, tenant_id, "worker_old", environment_id, 1),
    )

    # 反证：不清理过期 ACTIVE 行时，唯一键确实抛 1062。
    with pytest.raises(DBGuardianError) as exc:
        control_client.execute(
            "INSERT INTO dg_system.worker_leases "
            "(lease_id, task_id, tenant_id, worker_id, environment_id, fencing_token, "
            " status, issued_at, heartbeat_at, expires_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'ACTIVE', NOW(6), NOW(6), "
            "DATE_ADD(NOW(6), INTERVAL 60 SECOND))",
            (new_id("lease"), task_id, tenant_id, "worker_direct", environment_id, 2),
        )
    assert exc.value.details.get("mysql_error_code") == 1062

    queue = ControlDbTaskQueue(control_client)
    queue.enqueue(QueueTask(task_id, environment_id, tenant_id=tenant_id))
    reservation = queue.reserve("worker_new")
    assert reservation is not None
    assert reservation.fencing_token == "2"
    lease = reservation.worker_lease
    assert lease is not None
    assert lease.lease_id.startswith("lease_")
    assert lease.fencing_token == 2

    lease_service = LeaseService(LeaseRepository(control_client))
    verified = lease_service.verify(lease.lease_id, task_id, "worker_new", 2)
    assert verified.status.value == "ACTIVE"
    heartbeat = lease_service.heartbeat(lease.lease_id, "worker_new", 2, 30.0)
    assert heartbeat.fencing_token == 2

    with pytest.raises(StaleFencingToken):
        queue.ack(task_id, fencing_token="1")
    assert queue.heartbeat(task_id, fencing_token="1") is False
    with pytest.raises(WorkerLeaseInvalidError):
        lease_service.verify(legacy_id, task_id, "worker_old", 1)

    queue.ack(task_id, fencing_token=reservation.fencing_token)
    rows = control_client.fetch_all(
        "SELECT lease_id, status FROM dg_system.worker_leases WHERE task_id = %s",
        (task_id,),
    )
    assert {row["lease_id"]: row["status"] for row in rows} == {
        legacy_id: "EXPIRED",
        lease.lease_id: "RELEASED",
    }
