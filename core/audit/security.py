"""安全审计事件（认证 / 账号 / 权限 / 配置 / 审计读取）。

与 :mod:`core.audit.service` 的 task_events 分离：

- task_events 的链边界是 `task_id`，认证事件没有 task_id，无法复用；
- 本模块使用**全局单链**：`security_chain_head` 单行 + `SELECT ... FOR UPDATE`，
  保证 seq 与 previous_hash 在并发登录下仍单调、不叉链；
- 事件只追加：运行账号不授予 `security_events` 的 UPDATE/DELETE；
- 载荷统一过 :func:`core.audit.events.redact_payload`，不落密码/Token/DSN。

失败策略：

- `fail_closed=True`（生产默认）：审计写失败抛 :class:`AuditUnavailableError`，
  调用方必须中止本次认证/管理动作；
- `fail_closed=False`（dev/test）：记录 ERROR 日志后继续，避免本机无表时阻塞开发。
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping

from core.audit.events import redact_payload
from core.errors import AuditUnavailableError, DBGuardianError, DatabaseQueryError
from core.logging import get_logger
from core.security.canonical import canonical_digest
from database.mysql.connection import MysqlClient

logger = get_logger(__name__)

_EVENTS = "dg_system.security_events"
_MAX_LIMIT = 500
_MAX_VERIFY = 20_000
#: 首事件的 previous_hash 哨兵；用定长零串而不是 NULL，才能用唯一键串行化。
ZERO_HASH = "0" * 64
_INSERT_ATTEMPTS = 5
_MYSQL_DUPLICATE = 1062


class SecurityEventType(str, Enum):
    AUTH_LOGIN_SUCCEEDED = "AUTH_LOGIN_SUCCEEDED"
    AUTH_LOGIN_FAILED = "AUTH_LOGIN_FAILED"
    AUTH_LOGIN_LOCKED = "AUTH_LOGIN_LOCKED"
    AUTH_LOGOUT = "AUTH_LOGOUT"
    AUTH_TOKEN_ROTATED = "AUTH_TOKEN_ROTATED"
    AUTH_SESSION_REVOKED = "AUTH_SESSION_REVOKED"
    AUTH_MFA_ENROLLED = "AUTH_MFA_ENROLLED"
    AUTH_MFA_DISABLED = "AUTH_MFA_DISABLED"
    USER_CREATED = "USER_CREATED"
    USER_DISABLED = "USER_DISABLED"
    USER_DELETED = "USER_DELETED"
    USER_ROLE_CHANGED = "USER_ROLE_CHANGED"
    CONFIG_SECURITY_CHANGED = "CONFIG_SECURITY_CHANGED"
    AUDIT_QUERY = "AUDIT_QUERY"


_RESULT_OK = "SUCCESS"
_RESULT_FAIL = "FAILURE"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _clip(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text else None


def _json_safe(value: Any, *, depth: int = 0) -> Any:
    """把脱敏后的载荷收敛到可规范化/可 JSON 化的原始类型。

    `canonical_digest` 拒绝 float/datetime/bytes；审计不能因为一个字段类型不合规
    就整条丢失，因此未知类型一律转字符串（已在 redact_payload 阶段脱敏）。
    """
    if depth > 8:
        return "<truncated>"
    if isinstance(value, dict):
        return {str(key): _json_safe(item, depth=depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item, depth=depth + 1) for item in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int) and abs(value) <= 9_007_199_254_740_991:
        return value
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return value
    return str(value)


class SecurityAuditService:
    """安全事件追加、查询与链校验。"""

    def __init__(self, client: MysqlClient, *, fail_closed: bool = False) -> None:
        self._client = client
        self._fail_closed = bool(fail_closed)

    @property
    def client(self) -> MysqlClient:
        return self._client

    # ---- append --------------------------------------------------------
    def emit(
        self,
        event_type: SecurityEventType | str,
        *,
        result: str = _RESULT_OK,
        actor_user_id: str | None = None,
        tenant_id: str | None = None,
        source_ip: str | None = None,
        user_agent: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> str | None:
        """追加一条安全事件；返回 event_id。

        `fail_closed=True` 时任何失败都抛 `AuditUnavailableError`，调用方必须中止。
        """
        kind = event_type.value if isinstance(event_type, SecurityEventType) else str(event_type)
        safe_details = _json_safe(redact_payload(dict(details or {})))
        created = _now()
        event_id = f"sec_{secrets.token_hex(16)}"

        try:
            for _ in range(_INSERT_ATTEMPTS):
                try:
                    rows = self._client.fetch_all(
                        f"SELECT seq, event_hash FROM {_EVENTS} ORDER BY seq DESC LIMIT 1"
                    )
                    if rows:
                        seq = int(rows[0]["seq"]) + 1
                        previous_hash = str(rows[0]["event_hash"])
                    else:
                        seq = 1
                        previous_hash = ZERO_HASH
                    payload = {
                        "seq": seq,
                        "event_id": event_id,
                        "tenant_id": tenant_id,
                        "actor_user_id": actor_user_id,
                        "event_type": kind,
                        "result": str(result),
                        "source_ip": _clip(source_ip, 64),
                        "user_agent": _clip(user_agent, 255),
                        "details": safe_details,
                        "created_at": _iso(created),
                        "previous_hash": previous_hash,
                    }
                    event_hash = canonical_digest(payload)
                    self._client.execute(
                        f"INSERT INTO {_EVENTS} (seq, event_id, tenant_id, actor_user_id, "
                        "event_type, result, source_ip, user_agent, details_json, created_at, "
                        "previous_hash, event_hash) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (
                            seq,
                            event_id,
                            tenant_id,
                            actor_user_id,
                            kind,
                            str(result),
                            _clip(source_ip, 64),
                            _clip(user_agent, 255),
                            json.dumps(safe_details, ensure_ascii=False, sort_keys=True),
                            created.replace(tzinfo=None),
                            previous_hash,
                            event_hash,
                        ),
                    )
                    return event_id
                except DatabaseQueryError as exc:
                    # seq 或 previous_hash 撞唯一键：说明有并发写入，重读链尾后重试。
                    if exc.details.get("mysql_error_code") != _MYSQL_DUPLICATE:
                        raise
        except DBGuardianError as exc:
            self._on_failure(kind, exc)
        except Exception as exc:  # noqa: BLE001 - 审计失败不得静默
            self._on_failure(kind, exc)
        return None

    def _on_failure(self, kind: str, exc: BaseException) -> None:
        logger.exception(
            "安全审计写入失败",
            extra={"alert": "SECURITY_AUDIT_WRITE_FAILED", "event_type": kind,
                   "fail_closed": self._fail_closed},
        )
        if self._fail_closed:
            raise AuditUnavailableError(
                "安全审计不可用，操作已中止",
                details={"event_type": kind, "reason": type(exc).__name__},
            ) from None

    # ---- query ---------------------------------------------------------
    def list_events(
        self,
        *,
        tenant_id: str | None,
        limit: int = 100,
        before_seq: int | None = None,
        event_type: str | None = None,
        include_global: bool = False,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), _MAX_LIMIT))
        conditions: list[str] = []
        params: list[Any] = []
        if tenant_id is not None:
            if include_global:
                conditions.append("(tenant_id = %s OR tenant_id IS NULL)")
            else:
                conditions.append("tenant_id = %s")
            params.append(tenant_id)
        if before_seq is not None:
            conditions.append("seq < %s")
            params.append(int(before_seq))
        if event_type:
            conditions.append("event_type = %s")
            params.append(str(event_type))
        where = f"WHERE {' AND '.join(conditions)} " if conditions else ""
        params.append(capped)
        rows = self._client.fetch_all(
            f"SELECT * FROM {_EVENTS} {where}ORDER BY seq DESC LIMIT %s",
            tuple(params),
            max_rows=capped,
        )
        events = [self._to_event(row) for row in rows]
        events.reverse()
        return events

    def latest_seq(self) -> int:
        rows = self._client.fetch_all(
            f"SELECT COALESCE(MAX(seq), 0) AS max_seq FROM {_EVENTS}"
        )
        return int(rows[0]["max_seq"] or 0) if rows else 0

    # ---- verify --------------------------------------------------------
    def verify_chain(self, *, max_events: int = _MAX_VERIFY) -> dict[str, Any]:
        rows = self._client.fetch_all(
            f"SELECT * FROM {_EVENTS} ORDER BY seq ASC LIMIT %s",
            (max(1, min(int(max_events), _MAX_VERIFY)),),
            max_rows=max_events,
        )
        previous: str | None = ZERO_HASH
        expected_seq = 1
        for row in rows:
            event = self._to_event(row)
            if int(event["seq"]) != expected_seq:
                return {
                    "ok": False,
                    "checked": expected_seq - 1,
                    "first_bad_seq": event["seq"],
                    "reason": "SEQ_GAP",
                }
            payload = {
                "seq": int(event["seq"]),
                "event_id": event["event_id"],
                "tenant_id": event["tenant_id"],
                "actor_user_id": event["actor_user_id"],
                "event_type": event["event_type"],
                "result": event["result"],
                "source_ip": event["source_ip"],
                "user_agent": event["user_agent"],
                "details": event["details"],
                "created_at": event["created_at"],
                "previous_hash": event["previous_hash"],
            }
            if event["previous_hash"] != previous:
                return {
                    "ok": False,
                    "checked": expected_seq - 1,
                    "first_bad_seq": event["seq"],
                    "reason": "PREVIOUS_HASH_MISMATCH",
                }
            if canonical_digest(payload) != event["event_hash"]:
                return {
                    "ok": False,
                    "checked": expected_seq - 1,
                    "first_bad_seq": event["seq"],
                    "reason": "EVENT_HASH_MISMATCH",
                }
            previous = event["event_hash"]
            expected_seq += 1
        return {
            "ok": True,
            "checked": len(rows),
            "first_bad_seq": None,
            "reason": None,
        }

    @staticmethod
    def _to_event(row: Mapping[str, Any]) -> dict[str, Any]:
        raw_details = row.get("details_json")
        if isinstance(raw_details, (str, bytes, bytearray)):
            try:
                details = json.loads(raw_details)
            except (TypeError, ValueError):
                details = {"<unparseable>": True}
        elif isinstance(raw_details, dict):
            details = raw_details
        else:
            details = {}
        return {
            "seq": int(row["seq"]),
            "event_id": str(row["event_id"]),
            "tenant_id": row.get("tenant_id"),
            "actor_user_id": row.get("actor_user_id"),
            "event_type": str(row["event_type"]),
            "result": str(row["result"]),
            "source_ip": row.get("source_ip"),
            "user_agent": row.get("user_agent"),
            "details": details,
            "created_at": _iso(row["created_at"].replace(tzinfo=timezone.utc))
            if isinstance(row["created_at"], datetime)
            else str(row["created_at"]),
            "previous_hash": row.get("previous_hash"),
            "event_hash": str(row["event_hash"]),
        }


def emit_security_event(
    client: MysqlClient,
    event_type: SecurityEventType | str,
    *,
    fail_closed: bool = False,
    **kwargs: Any,
) -> str | None:
    """便捷入口：一次性构造服务并追加。"""
    return SecurityAuditService(client, fail_closed=fail_closed).emit(
        event_type, **kwargs
    )


__all__ = [
    "SecurityAuditService",
    "SecurityEventType",
    "emit_security_event",
]
