"""ControlDB 队列的 SQL 常量与数据库错误归一化。

`workers/` 是组合根，不得书写裸 SQL 或直连驱动；租约表的语句与错误归一化
集中放在领域层这里，由 :class:`workers.queue.ControlDbTaskQueue` 引用。
"""

from __future__ import annotations

from typing import Any

LEASES_TABLE = "dg_system.worker_leases"

ACQUIRE_ASSET_LOCK_SQL = "SELECT GET_LOCK(%s, 5)"
RELEASE_ASSET_LOCK_SQL = "SELECT RELEASE_LOCK(%s)"

# FIX-07：在 GET_LOCK 临界区内先把已过期 ACTIVE 行置 EXPIRED，
# 否则 uq_worker_leases_active_task（active_task_id 生成列唯一键）会抛 1062。
CONTROL_EXPIRE_STALE_SQL = f"""
UPDATE {LEASES_TABLE}
SET status = 'EXPIRED', released_at = NOW(6)
WHERE status = 'ACTIVE' AND expires_at <= NOW(6)
  AND (environment_id = %s OR task_id = %s)
"""

# 与 LeaseService.acquire() 共用同一套 fencing_token 语义：当前任务历史最大值 + 1。
CONTROL_MAX_TOKEN_SQL = f"""
SELECT COALESCE(MAX(fencing_token), 0) AS max_token
FROM {LEASES_TABLE}
WHERE task_id = %s
"""

# 回读刚插入的规范租约，供 Reservation.worker_lease / Worker.attach_lease 使用。
CONTROL_FETCH_LEASE_SQL = f"""
SELECT lease_id, task_id, tenant_id, worker_id, environment_id, fencing_token,
       status, issued_at, heartbeat_at, expires_at, released_at
FROM {LEASES_TABLE}
WHERE lease_id = %s LIMIT 1
"""

CONTROL_INSERT_SQL = f"""
INSERT INTO {LEASES_TABLE}
    (lease_id, task_id, tenant_id, worker_id, environment_id, fencing_token,
     status, issued_at, heartbeat_at, expires_at)
SELECT %s, %s, %s, %s, %s, %s, 'ACTIVE', NOW(6), NOW(6),
       DATE_ADD(NOW(6), INTERVAL %s MICROSECOND)
WHERE NOT EXISTS (
    SELECT 1 FROM {LEASES_TABLE}
    WHERE environment_id = %s AND status = 'ACTIVE' AND expires_at > NOW(6)
)
"""

CONTROL_RELEASE_SQL = f"""
UPDATE {LEASES_TABLE}
SET status = 'RELEASED', released_at = NOW(6)
WHERE task_id = %s AND fencing_token = %s AND status = 'ACTIVE'
"""

CONTROL_HEARTBEAT_SQL = f"""
UPDATE {LEASES_TABLE}
SET heartbeat_at = NOW(6),
    expires_at = DATE_ADD(NOW(6), INTERVAL %s MICROSECOND)
WHERE task_id = %s AND fencing_token = %s
  AND status = 'ACTIVE' AND expires_at > NOW(6)
"""


def scalar(row: Any) -> Any:
    """兼容 DictCursor（dict）与普通 cursor（tuple）的单值读取。"""
    if row is None:
        return None
    if hasattr(row, "values"):
        for value in row.values():
            return value
        return None
    return row[0]


def token_value(fencing_token: str) -> Any:
    """把 fencing_token 转为数据库可比较的整数；不可解析时原样返回。"""
    try:
        return int(fencing_token)
    except (TypeError, ValueError):
        return fencing_token


def rethrow_db_error(exc: BaseException) -> None:
    """把原生 pymysql 错误归一化为既有 DatabaseQueryError；其他异常原样抛出。"""
    try:
        import pymysql  # type: ignore[import-not-found]
        from database.mysql.connection import _raise_query_error
    except ImportError:
        raise
    if isinstance(exc, pymysql.MySQLError):
        _raise_query_error(exc, "control")
    raise exc


__all__ = [
    "ACQUIRE_ASSET_LOCK_SQL",
    "CONTROL_EXPIRE_STALE_SQL",
    "CONTROL_FETCH_LEASE_SQL",
    "CONTROL_HEARTBEAT_SQL",
    "CONTROL_INSERT_SQL",
    "CONTROL_MAX_TOKEN_SQL",
    "CONTROL_RELEASE_SQL",
    "LEASES_TABLE",
    "RELEASE_ASSET_LOCK_SQL",
    "rethrow_db_error",
    "scalar",
    "token_value",
]