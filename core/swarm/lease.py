"""蜂群任务租约与调度器选主（MySQL 租约 + fencing token）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import pymysql

from core.errors import FencingTokenStaleError, StateConflictError, TaskNotFoundError
from core.primitives import FencingLeaseProtocol, is_lease_expired
from core.swarm.models import db_now
from core.tasks.models import new_id
from database.mysql.connection import MysqlClient

_LEASES = "dg_system.swarm_leases"
_TASKS = "dg_system.swarm_tasks"
_RUNS = "dg_system.swarm_runs"
_SCHED = "dg_system.swarm_scheduler_leases"


@dataclass(frozen=True)
class LeaseHandle(FencingLeaseProtocol):
    lease_id: str
    tenant_id: str
    run_id: str
    task_id: str
    agent_id: str
    worker_id: str
    fencing_token: int
    expires_at: datetime


@dataclass(frozen=True)
class SchedulerLeaseHandle:
    lock_name: str
    holder_id: str
    fencing_gen: int
    expires_at: datetime


class LeaseManager:
    def __init__(self, client: MysqlClient, *, events=None) -> None:
        self._client = client
        self._events = events

    def acquire(
        self,
        *,
        tenant_id: str,
        run_id: str,
        task_id: str,
        agent_id: str,
        worker_id: str,
        ttl_s: float = 30.0,
    ) -> LeaseHandle:
        now = db_now()
        expires = now + timedelta(seconds=max(1.0, float(ttl_s)))
        lease_id = new_id("swl")
        try:
            with self._client.connection() as conn:
                conn.begin()
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT status, attempt, max_attempts FROM {_TASKS} "
                        "WHERE tenant_id = %s AND run_id = %s AND swarm_task_id = %s "
                        "FOR UPDATE",
                        (tenant_id, run_id, task_id),
                    )
                    task = cur.fetchone()
                    if task is None:
                        conn.rollback()
                        raise TaskNotFoundError(
                            "蜂群任务不存在",
                            details={"task_id": task_id, "entity": "swarm_task"},
                        )
                    if str(task["status"]) not in ("READY", "PENDING", "ASSIGNED"):
                        conn.rollback()
                        raise StateConflictError(
                            "任务当前状态不可领取租约",
                            details={"task_id": task_id, "status": str(task["status"])},
                        )
                    cur.execute(
                        f"SELECT COALESCE(MAX(fencing_token), 0) + 1 AS next_token "
                        f"FROM {_LEASES} WHERE tenant_id = %s AND swarm_task_id = %s",
                        (tenant_id, task_id),
                    )
                    token = int(cur.fetchone()["next_token"])
                    cur.execute(
                        f"INSERT INTO {_LEASES} "
                        "(lease_id, tenant_id, run_id, swarm_task_id, agent_id, worker_id, "
                        "fencing_token, status, heartbeat_interval_s, max_missed, "
                        "reassign_policy, issued_at, heartbeat_at, expires_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,'ACTIVE',10,3,'RETRY',%s,%s,%s)",
                        (
                            lease_id,
                            tenant_id,
                            run_id,
                            task_id,
                            agent_id,
                            worker_id,
                            token,
                            now,
                            now,
                            expires,
                        ),
                    )
                    cur.execute(
                        f"UPDATE {_TASKS} SET status = 'ASSIGNED', active_agent_id = %s, "
                        f"updated_at = %s WHERE tenant_id = %s AND swarm_task_id = %s",
                        (agent_id, now, tenant_id, task_id),
                    )
                conn.commit()
        except (TaskNotFoundError, StateConflictError, FencingTokenStaleError):
            raise
        except pymysql.MySQLError as exc:
            # 唯一键 uq_swarm_leases_active_task 冲突 = 该任务已有活跃租约。
            # 必须翻译成领域错误，不能让 pymysql 异常泄漏到编排层。
            code = exc.args[0] if exc.args else None
            if code == 1062:
                raise StateConflictError(
                    "任务已有活跃租约",
                    details={
                        "task_id": task_id,
                        "reason": "SWARM_LEASE_ALREADY_ACTIVE",
                    },
                ) from None
            raise
        return LeaseHandle(
            lease_id=lease_id,
            tenant_id=tenant_id,
            run_id=run_id,
            task_id=task_id,
            agent_id=agent_id,
            worker_id=worker_id,
            fencing_token=token,
            expires_at=expires,
        )

    def get_active(self, *, tenant_id: str, task_id: str) -> LeaseHandle | None:
        rows = self._client.fetch_all(
            f"SELECT lease_id, tenant_id, run_id, swarm_task_id, agent_id, worker_id, "
            f"fencing_token, expires_at FROM {_LEASES} "
            "WHERE tenant_id = %s AND swarm_task_id = %s AND status = 'ACTIVE' "
            "AND expires_at > NOW(6) ORDER BY fencing_token DESC LIMIT 1",
            (tenant_id, task_id),
        )
        if not rows:
            return None
        row = rows[0]
        return LeaseHandle(
            lease_id=str(row["lease_id"]),
            tenant_id=str(row["tenant_id"]),
            run_id=str(row["run_id"]),
            task_id=str(row["swarm_task_id"]),
            agent_id=str(row["agent_id"]),
            worker_id=str(row["worker_id"]),
            fencing_token=int(row["fencing_token"]),
            expires_at=row["expires_at"],
        )

    def renew(self, lease: LeaseHandle, *, ttl_s: float = 30.0) -> LeaseHandle:
        now = db_now()
        expires = now + timedelta(seconds=max(1.0, float(ttl_s)))
        affected = self._client.execute(
            f"UPDATE {_LEASES} SET heartbeat_at = %s, expires_at = %s "
            "WHERE tenant_id = %s AND lease_id = %s AND fencing_token = %s "
            "AND status = 'ACTIVE'",
            (now, expires, lease.tenant_id, lease.lease_id, lease.fencing_token),
        )
        if affected != 1:
            raise FencingTokenStaleError(
                "租约已失效或 fencing token 过期",
                details={"lease_id": lease.lease_id, "fencing_token": lease.fencing_token},
            )
        return LeaseHandle(
            lease_id=lease.lease_id,
            tenant_id=lease.tenant_id,
            run_id=lease.run_id,
            task_id=lease.task_id,
            agent_id=lease.agent_id,
            worker_id=lease.worker_id,
            fencing_token=lease.fencing_token,
            expires_at=expires,
        )

    def release(self, lease: LeaseHandle) -> None:
        self._client.execute(
            f"UPDATE {_LEASES} SET status = 'RELEASED', released_at = %s "
            "WHERE tenant_id = %s AND lease_id = %s AND fencing_token = %s "
            "AND status = 'ACTIVE'",
            (db_now(), lease.tenant_id, lease.lease_id, lease.fencing_token),
        )

    def release_for_task(self, *, tenant_id: str, task_id: str) -> int:
        """Wave 2 / G04：任务终态或重派前，必须收回该任务上的 ACTIVE 租约。

        否则 `uq_swarm_leases_active_task` 唯一键会阻止下一次 spawn
        （集成测试直接调 `finish_task` 时踩到过 1062）。
        """
        return self._client.execute(
            f"UPDATE {_LEASES} SET status = 'RELEASED', released_at = %s "
            "WHERE tenant_id = %s AND swarm_task_id = %s AND status = 'ACTIVE'",
            (db_now(), tenant_id, task_id),
        )

    def revoke_for_run(self, *, tenant_id: str, run_id: str) -> int:
        """Wave 1 / G03：Kill 时吊销该 Run 下全部 ACTIVE 租约。

        置 `REVOKED`（而非 `EXPIRED`）以区分"自然过期被重派"与"被终止"；
        之后任何持有旧 fencing_token 的黑板/消息写入都会被 `assert_active` 拒绝。
        """
        return self._client.execute(
            f"UPDATE {_LEASES} SET status = 'REVOKED', released_at = %s "
            "WHERE tenant_id = %s AND run_id = %s AND status = 'ACTIVE'",
            (db_now(), tenant_id, run_id),
        )

    def assert_active(self, lease: LeaseHandle) -> None:
        rows = self._client.fetch_all(
            f"SELECT 1 FROM {_LEASES} WHERE tenant_id = %s AND lease_id = %s "
            "AND fencing_token = %s AND status = 'ACTIVE' AND expires_at > NOW(6)",
            (lease.tenant_id, lease.lease_id, lease.fencing_token),
        )
        if not rows:
            raise FencingTokenStaleError(
                "租约已过期或被回收",
                details={"lease_id": lease.lease_id, "fencing_token": lease.fencing_token},
            )

    def reap_expired(self, *, limit: int = 50) -> list[LeaseHandle]:
        now = db_now()
        rows = self._client.fetch_all(
            f"SELECT lease_id, tenant_id, run_id, swarm_task_id, agent_id, worker_id, "
            f"fencing_token, expires_at FROM {_LEASES} "
            "WHERE status = 'ACTIVE' AND expires_at <= %s ORDER BY expires_at LIMIT %s",
            (now, max(1, min(limit, 200))),
            max_rows=max(1, min(limit, 200)),
        )
        reaped: list[LeaseHandle] = []
        for row in rows:
            handle = LeaseHandle(
                lease_id=str(row["lease_id"]),
                tenant_id=str(row["tenant_id"]),
                run_id=str(row["run_id"]),
                task_id=str(row["swarm_task_id"]),
                agent_id=str(row["agent_id"]),
                worker_id=str(row["worker_id"]),
                fencing_token=int(row["fencing_token"]),
                expires_at=row["expires_at"],
            )
            self._client.execute(
                f"UPDATE {_LEASES} SET status = 'EXPIRED', released_at = %s "
                "WHERE lease_id = %s AND status = 'ACTIVE'",
                (now, handle.lease_id),
            )
            task = self._client.fetch_all(
                f"SELECT attempt, max_attempts FROM {_TASKS} "
                "WHERE tenant_id = %s AND swarm_task_id = %s",
                (handle.tenant_id, handle.task_id),
            )
            if task:
                attempt = int(task[0]["attempt"]) + 1
                max_attempts = int(task[0]["max_attempts"])
                next_status = "READY" if attempt <= max_attempts else "FAILED"
                self._client.execute(
                    f"UPDATE {_TASKS} SET attempt = %s, status = %s, active_agent_id = NULL, "
                    "updated_at = %s WHERE tenant_id = %s AND swarm_task_id = %s",
                    (attempt, next_status, now, handle.tenant_id, handle.task_id),
                )
            if self._events is not None:
                self._events.append(
                    tenant_id=handle.tenant_id,
                    run_id=handle.run_id,
                    type="lease.reassigned",
                    payload={
                        "task_id": handle.task_id,
                        "agent_id": handle.agent_id,
                        "fencing_token": handle.fencing_token,
                    },
                    actor_agent_id=handle.agent_id,
                )
            reaped.append(handle)
        return reaped


class SchedulerLease:
    """全局 scheduler 选主；fencing_gen 单调递增，避免双主。"""

    def __init__(self, client: MysqlClient) -> None:
        self._client = client

    def acquire(
        self, *, lock_name: str, holder_id: str, ttl_s: float = 15.0
    ) -> SchedulerLeaseHandle | None:
        now = db_now()
        expires = now + timedelta(seconds=max(1.0, float(ttl_s)))
        with self._client.connection() as conn:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT holder_id, fencing_gen, expires_at FROM {_SCHED} "
                    "WHERE lock_name = %s FOR UPDATE",
                    (lock_name,),
                )
                row = cur.fetchone()
                if row is None:
                    cur.execute(
                        f"INSERT INTO {_SCHED} (lock_name, holder_id, fencing_gen, "
                        "expires_at, updated_at) VALUES (%s,%s,1,%s,%s)",
                        (lock_name, holder_id, expires, now),
                    )
                    conn.commit()
                    return SchedulerLeaseHandle(lock_name, holder_id, 1, expires)
                if str(row["holder_id"]) != holder_id and not is_lease_expired(
                    row["expires_at"], now
                ):
                    conn.rollback()
                    return None
                generation = int(row["fencing_gen"]) + 1
                cur.execute(
                    f"UPDATE {_SCHED} SET holder_id = %s, fencing_gen = %s, "
                    "expires_at = %s, updated_at = %s WHERE lock_name = %s",
                    (holder_id, generation, expires, now, lock_name),
                )
            conn.commit()
        return SchedulerLeaseHandle(lock_name, holder_id, generation, expires)

    def renew(self, handle: SchedulerLeaseHandle, *, ttl_s: float = 15.0) -> bool:
        now = db_now()
        expires = now + timedelta(seconds=max(1.0, float(ttl_s)))
        affected = self._client.execute(
            f"UPDATE {_SCHED} SET expires_at = %s, updated_at = %s "
            "WHERE lock_name = %s AND holder_id = %s AND fencing_gen = %s",
            (expires, now, handle.lock_name, handle.holder_id, handle.fencing_gen),
        )
        return affected == 1

    def release(self, handle: SchedulerLeaseHandle) -> None:
        self._client.execute(
            f"UPDATE {_SCHED} SET expires_at = %s, updated_at = %s "
            "WHERE lock_name = %s AND holder_id = %s AND fencing_gen = %s",
            (db_now(), db_now(), handle.lock_name, handle.holder_id, handle.fencing_gen),
        )


__all__ = [
    "LeaseHandle",
    "LeaseManager",
    "SchedulerLease",
    "SchedulerLeaseHandle",
]
