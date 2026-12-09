"""蜂群守护进程入口：scheduler / reasoning / execution 三权分立。

- scheduler：只连 control_net，选主 + DAG 调度，不调用模型、不连 lab_net；
- reasoning：只连 control_net + model_net，只读工具经 017 派发队列；
- execution：只连 control_net + lab_net，DG_MODEL_PROVIDER=disabled，
  复用既有 WorkerRunner/ToolGateway 唯一写链。
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
import time
from typing import Any, Sequence

from core.config import Settings, get_settings
from core.errors import DBGuardianError
from core.logging import configure_logging, get_logger
from core.execution.dispatch_queue import ReadonlyDispatchQueue
from core.swarm.blackboard import BlackboardStore
from core.swarm.bus import MessageBus
from core.swarm.lease import LeaseHandle, LeaseManager, SchedulerLease
from core.swarm.orchestrator import SwarmOrchestrator
from core.swarm.projector import SwarmEventStore
from core.swarm.resident_agents import RoleContext, build_role_handlers
from core.swarm.scheduler import MetricsAggregator, MissionScheduler, ResidentProbe
from core.swarm.sentinel import SentinelProbe
from core.swarm.runtime import AgentRuntime
from database.mysql.connection import MysqlClient
from workers.heartbeat import ALERT_LEASE_HEARTBEAT_LOST, LeaseHeartbeat
from workers.stack import build_worker_stack
from workers.runner import WorkerRunner

logger = get_logger(__name__)

#: AgentOutcome.status -> swarm_tasks.status。WAITING 是 Pause 的可恢复挂起态，
#: 绝不能退化成 FAILED/CANCELLED。
_TASK_STATUS = {
    "SUCCEEDED": "SUCCEEDED",
    "FAILED": "FAILED",
    "WAITING": "WAITING",
    "NEEDS_RECONCILIATION": "NEEDS_RECONCILIATION",
}


def _json_payload(value: Any) -> dict[str, Any]:
    """把 JSON 列（dict / str / bytes）统一解成 dict。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _client(settings: Settings) -> MysqlClient:
    return MysqlClient(
        settings.control_mysql_dsn(),
        database_id="dg_system",
        read_only=False,
        connect_timeout_s=settings.connect_timeout_s,
        statement_timeout_ms=settings.statement_timeout_ms,
        max_result_rows=settings.max_result_rows,
        pool_max_size=settings.db_pool_max_size,
        pool_idle_timeout_s=settings.db_pool_idle_timeout_s,
    )


class SchedulerLoop:
    def __init__(self, settings: Settings, *, holder_id: str) -> None:
        self._settings = settings
        self._holder_id = holder_id
        self._stop = threading.Event()
        self._client = _client(settings)
        self._orchestrator = SwarmOrchestrator(self._client)
        self._lease = SchedulerLease(self._client)
        self._missions = MissionScheduler(self._client, self._orchestrator)
        self._resident = ResidentProbe(self._client)
        self._metrics = MetricsAggregator(self._client)
        # G13：L0 规则哨兵通过 017 只读派发队列取观测数据，本进程不直连 lab_net。
        self._sentinel = SentinelProbe(
            self._client,
            self._orchestrator,
            queue=ReadonlyDispatchQueue(self._client),
            dispatch_timeout_s=float(settings.agent_dispatch_timeout_s),
        )
        self._last_probe = 0.0
        self._last_metrics = 0.0
        self._last_sentinel = 0.0

    def run_once(self) -> int:
        handle = self._lease.acquire(
            lock_name="swarmd:scheduler",
            holder_id=self._holder_id,
            ttl_s=15.0,
        )
        if handle is None:
            return 0
        try:
            started = self._missions.tick()
            spawned = self._orchestrator.tick()
            now = time.monotonic()
            if now - self._last_probe >= 60:
                self._resident.tick()
                self._last_probe = now
            if now - self._last_metrics >= 60:
                self._metrics.tick()
                self._last_metrics = now
            if now - self._last_sentinel >= 60:
                self._sentinel.tick()
                self._last_sentinel = now
            return started + spawned
        finally:
            self._lease.release(handle)

    def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except DBGuardianError as exc:
                logger.warning("scheduler tick failed", extra={"code": exc.code.value})
            self._stop.wait(2.0)

    def request_stop(self, signum: int | None = None) -> None:
        self._stop.set()


class _LeaseRenewer:
    """把 `LeaseManager.renew` 适配成 `LeaseHeartbeat` 需要的 worker 端口。"""

    def __init__(
        self, leases: LeaseManager, lease: LeaseHandle, worker_id: str
    ) -> None:
        self._leases = leases
        self._lease = lease
        self._worker_id = worker_id

    @property
    def worker_id(self) -> str:
        return self._worker_id

    def heartbeat(self, ttl_s: float) -> LeaseHandle:
        return self._leases.renew(self._lease, ttl_s=ttl_s)


class ReasoningWorkerLoop:
    #: 单次领取上限。跨租户共享同一队列，按 created_at 先进先出保证公平。
    _BATCH = 4
    #: 续约间隔 / 租约 TTL（秒）。10s < 30s，留 2~3 次重试余量。
    _HEARTBEAT_INTERVAL_S = 10.0
    _LEASE_TTL_S = 30.0

    def __init__(self, settings: Settings, *, worker_id: str) -> None:
        self._settings = settings
        self._worker_id = worker_id
        self._stop = threading.Event()
        self._client = _client(settings)
        self._orchestrator = SwarmOrchestrator(self._client)
        self._leases = LeaseManager(
            self._client, events=SwarmEventStore(self._client)
        )
        self._runtime = AgentRuntime(
            settings=settings,
            client=self._client,
            orchestrator=self._orchestrator,
            leases=self._leases,
            mode="reasoning",
        )
        # G05：常驻/协作角色走各自的确定性处理器；专家仍走模型驱动的 AgentLoop。
        self._handler_map = build_role_handlers()
        self._board = BlackboardStore(self._client)
        self._bus = MessageBus(self._client)

    def _claimable_sql(self) -> str:
        """G08：不在 SQL 里写死 tenant_id，改为消费所有 ACTIVE 租户的待运行任务。

        仍然只领取 `run.status='RUNNING'` 的任务：PAUSED/KILLED 的 Run 不得继续推进；
        每行的 `tenant_id` 由下游（BYOK 网关、只读派发队列、落库）原样使用，绝不回退到
        配置里的 `default_tenant_id`，避免跨租户串号。
        """
        return (
            "SELECT t.swarm_task_id, t.tenant_id, t.run_id, t.node_key, t.role, "
            "t.input_json, t.linked_task_id, a.agent_id, l.lease_id, l.fencing_token, "
            "l.expires_at "
            "FROM dg_system.swarm_tasks t "
            "JOIN dg_system.swarm_runs r ON r.tenant_id = t.tenant_id "
            "AND r.run_id = t.run_id "
            "JOIN dg_system.swarm_agents a ON a.tenant_id = t.tenant_id "
            "AND a.agent_id = t.active_agent_id "
            "JOIN dg_system.swarm_leases l ON l.tenant_id = t.tenant_id "
            "AND l.swarm_task_id = t.swarm_task_id AND l.status = 'ACTIVE' "
            "WHERE t.status = 'RUNNING' AND r.status = 'RUNNING' "
            "AND t.role <> 'FIXER' AND l.expires_at > NOW(6) "
            "ORDER BY t.created_at ASC LIMIT %s"
        )

    def run_once(self) -> int:
        rows = self._client.fetch_all(
            self._claimable_sql(),
            (self._BATCH,),
            max_rows=self._BATCH,
        )
        handled = 0
        for row in rows:
            if self._stop.is_set():
                break
            tenant_id = str(row["tenant_id"])
            run_id = str(row["run_id"])
            task_id = str(row["swarm_task_id"])
            agent_id = str(row["agent_id"])
            lease = self._leases.get_active(tenant_id=tenant_id, task_id=task_id)
            if lease is None:
                continue
            task = dict(row)
            task["input"] = _json_payload(row.get("input_json"))
            heartbeat = LeaseHeartbeat(
                _LeaseRenewer(self._leases, lease, self._worker_id),
                interval_s=self._HEARTBEAT_INTERVAL_S,
                ttl_s=self._LEASE_TTL_S,
                name=f"dg-swarm-lease-{task_id}",
            )
            heartbeat.start()
            try:
                handler = self._handler_map.get(str(task.get("role") or row.get("role") or ""))
                if handler is not None:
                    context = RoleContext(
                        tenant_id=tenant_id,
                        run_id=run_id,
                        role=str(task.get("role") or row.get("role")),
                        agent_id=agent_id,
                        task=task,
                        lease=lease,
                        client=self._client,
                        board=self._board,
                        bus=self._bus,
                        events=self._orchestrator.events,
                        orchestrator=self._orchestrator,
                    )
                    outcome = handler.run(context)
                else:
                    outcome = self._runtime.run_task(
                        tenant_id=tenant_id,
                        run_id=run_id,
                        agent_id=agent_id,
                        task=task,
                        lease=lease,
                        lease_lost=lambda: heartbeat.lost,
                    )
                if heartbeat.lost:
                    # 租约已不可信：不写任何终态，交给调度器按过期回收重派。
                    logger.warning(
                        "租约丢失，跳过终态写回",
                        extra={
                            "task_id": task_id,
                            "tenant_id": tenant_id,
                            "alert": ALERT_LEASE_HEARTBEAT_LOST,
                        },
                    )
                    continue
                self._orchestrator.finish_task(
                    tenant_id=tenant_id,
                    run_id=run_id,
                    task_id=task_id,
                    status=_TASK_STATUS[outcome.status],
                    output={
                        "summary": outcome.summary,
                        "evidence_refs": outcome.evidence_refs,
                    },
                    error_code=outcome.error_code,
                    error_message=outcome.error_message,
                    tokens_used=outcome.tokens_used,
                    tool_calls_used=outcome.tool_calls_used,
                    cost_used=outcome.cost_used,
                )
                handled += 1
            except Exception as exc:  # noqa: BLE001 - 单任务失败不终止守护进程
                logger.exception("reasoning task failed", extra={"task_id": task_id})
                # HB-02：异常必须落 FAILED，绝不能只释放租约把任务留在 RUNNING。
                try:
                    self._orchestrator.finish_task(
                        tenant_id=tenant_id,
                        run_id=run_id,
                        task_id=task_id,
                        status="FAILED",
                        output={"summary": "Worker 执行异常"},
                        error_code="SWARM_RUNTIME_ERROR",
                        error_message=type(exc).__name__,
                    )
                except Exception:  # noqa: BLE001 - 终态写回失败留给租约回收兜底
                    logger.exception(
                        "任务终态写回失败，交由租约过期回收",
                        extra={"task_id": task_id},
                    )
            finally:
                heartbeat.stop()
                self._leases.release(lease)
        return handled

    def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                if self.run_once() == 0:
                    # G03：Kill SLA <= 5s 要求轮询间隔 <= 1s。
                    self._stop.wait(0.5)
            except DBGuardianError as exc:
                logger.warning("reasoning tick failed", extra={"code": exc.code.value})
                self._stop.wait(1.0)

    def request_stop(self, signum: int | None = None) -> None:
        self._stop.set()


class ExecutionWorkerLoop:
    def __init__(self, settings: Settings) -> None:
        self._stack = build_worker_stack(settings)
        self._runner = WorkerRunner(self._stack)

    def run_once(self) -> Any:
        return self._runner.run_once()

    def run_forever(self) -> None:
        self._runner.run_forever()

    def request_stop(self, signum: int | None = None) -> None:
        self._runner.request_stop(signum)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m workers.swarmd")
    parser.add_argument(
        "--role",
        choices=("scheduler", "reasoning", "execution"),
        default="scheduler",
    )
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--worker-id", default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level, json_format=settings.log_json)
    worker_id = args.worker_id or settings.worker_id
    loop: Any
    if args.role == "scheduler":
        loop = SchedulerLoop(settings, holder_id=worker_id)
    elif args.role == "reasoning":
        loop = ReasoningWorkerLoop(settings, worker_id=worker_id)
    else:
        loop = ExecutionWorkerLoop(settings)

    def _stop(signum, _frame):
        loop.request_stop(signum)

    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(signum, _stop)
        except (ValueError, OSError):
            pass
    if args.once:
        loop.run_once()
    else:
        loop.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
