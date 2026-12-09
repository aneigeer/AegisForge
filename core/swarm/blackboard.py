"""Run 级共享黑板：键前缀 ACL + 乐观锁 + 脱敏。"""

from __future__ import annotations

import json
import re
from typing import Any

from core.audit.events import redact_payload
from core.errors import PolicyDeniedError, StateConflictError, TaskNotFoundError
from core.swarm.models import db_now
from database.mysql.connection import MysqlClient

_BLACKBOARD = "dg_system.swarm_blackboard"
_RUNS = "dg_system.swarm_runs"
_LEASES = "dg_system.swarm_leases"
_KEY_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,127}$")
_SENSITIVE = ("password", "token", "secret", "api_key", "dsn", "authorization")

KEY_PREFIX_ACL: dict[str, tuple[str, ...]] = {
    "SENTINEL": ("sentinel.", "note."),
    "TRIAGE": ("triage.", "note."),
    "ORCHESTRATOR": ("plan.", "system.", "note."),
    "CRITIC": ("verdict.", "evidence.", "note."),
    "REPORTER": ("report.", "note."),
    "LIBRARIAN": ("memory.", "note."),
    "DB_SPECIALIST": ("diagnosis.", "evidence.", "note."),
    "K8S_SPECIALIST": ("diagnosis.", "evidence.", "note."),
    "HOST_SPECIALIST": ("diagnosis.", "evidence.", "note."),
    "APPSEC_SPECIALIST": ("diagnosis.", "evidence.", "note."),
    "FIXER": ("change.", "note."),
    "VERIFIER": ("verify.", "evidence.", "note."),
}


def _reject_secret_keys(value: Any, *, depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(value, dict):
        for key, item in value.items():
            lowered = str(key).lower()
            if any(marker in lowered for marker in _SENSITIVE):
                raise PolicyDeniedError(
                    "黑板禁止写入凭据/令牌",
                    details={"key": str(key), "reason": "SWARM_BLACKBOARD_SECRET_REJECTED"},
                )
            _reject_secret_keys(item, depth=depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_secret_keys(item, depth=depth + 1)


def _decode(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


class BlackboardStore:
    def __init__(self, client: MysqlClient) -> None:
        self._client = client

    def assert_write_allowed(self, role_id: str, key: str) -> None:
        if not _KEY_RE.match(key):
            raise PolicyDeniedError(
                "黑板键格式非法",
                details={"key": key, "reason": "SWARM_BLACKBOARD_KEY_INVALID"},
            )
        prefixes = KEY_PREFIX_ACL.get(role_id)
        if prefixes is None:
            raise PolicyDeniedError(
                "未知角色禁止写黑板",
                details={"role_id": role_id, "reason": "SWARM_BLACKBOARD_ROLE_DENIED"},
            )
        if not any(key.startswith(prefix) for prefix in prefixes):
            raise PolicyDeniedError(
                "黑板键前缀越权",
                details={
                    "role_id": role_id,
                    "key": key,
                    "allowed_prefixes": list(prefixes),
                    "reason": "SWARM_BLACKBOARD_ACL_DENIED",
                },
            )

    def get(
        self, *, tenant_id: str, run_id: str, key: str
    ) -> dict[str, Any] | None:
        rows = self._client.fetch_all(
            f"SELECT tenant_id, run_id, `key`, value_json, version, updated_by, "
            f"fencing_token, updated_at, ttl_s FROM {_BLACKBOARD} "
            "WHERE tenant_id = %s AND run_id = %s AND `key` = %s",
            (tenant_id, run_id, key),
        )
        if not rows:
            return None
        row = dict(rows[0])
        row["value"] = _decode(row.pop("value_json", None))
        return row

    def put(
        self,
        *,
        tenant_id: str,
        run_id: str,
        key: str,
        value: dict[str, Any],
        expected_version: int | None,
        fencing_token: int,
        updated_by: str,
        ttl_s: int | None = None,
    ) -> dict[str, Any]:
        self.assert_write_allowed(updated_by, key)
        _reject_secret_keys(value)
        safe = redact_payload(value)
        now = db_now()
        try:
            with self._client.connection() as conn:
                conn.begin()
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT state_version FROM {_RUNS} "
                        "WHERE tenant_id = %s AND run_id = %s FOR UPDATE",
                        (tenant_id, run_id),
                    )
                    if cur.fetchone() is None:
                        conn.rollback()
                        raise TaskNotFoundError(
                            "蜂群运行不存在",
                            details={"run_id": run_id, "entity": "swarm_run"},
                        )
                    cur.execute(
                        f"SELECT 1 FROM {_LEASES} WHERE tenant_id = %s AND run_id = %s "
                        "AND fencing_token = %s AND status = 'ACTIVE' "
                        "AND expires_at > NOW(6) LIMIT 1",
                        (tenant_id, run_id, int(fencing_token)),
                    )
                    if cur.fetchone() is None:
                        conn.rollback()
                        raise PolicyDeniedError(
                            "黑板写入缺少有效租约",
                            details={
                                "run_id": run_id,
                                "fencing_token": int(fencing_token),
                                "reason": "SWARM_BLACKBOARD_LEASE_REQUIRED",
                            },
                        )
                    cur.execute(
                        f"SELECT version FROM {_BLACKBOARD} "
                        "WHERE tenant_id = %s AND run_id = %s AND `key` = %s FOR UPDATE",
                        (tenant_id, run_id, key),
                    )
                    row = cur.fetchone()
                    if row is None:
                        if expected_version is not None:
                            conn.rollback()
                            raise StateConflictError(
                                "黑板键不存在，无法按版本更新",
                                details={"key": key, "expected_version": expected_version},
                            )
                        version = 1
                        cur.execute(
                            f"INSERT INTO {_BLACKBOARD} "
                            "(tenant_id, run_id, `key`, value_json, version, updated_by, "
                            "fencing_token, updated_at, ttl_s) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                            (
                                tenant_id,
                                run_id,
                                key,
                                json.dumps(safe, ensure_ascii=False, sort_keys=True),
                                version,
                                updated_by,
                                int(fencing_token),
                                now,
                                ttl_s,
                            ),
                        )
                    else:
                        current = int(row["version"])
                        if expected_version is None or int(expected_version) != current:
                            conn.rollback()
                            raise StateConflictError(
                                "黑板版本冲突",
                                details={
                                    "key": key,
                                    "expected_version": expected_version,
                                    "actual_version": current,
                                    "reason": "SWARM_BLACKBOARD_CONFLICT",
                                },
                            )
                        version = current + 1
                        cur.execute(
                            f"UPDATE {_BLACKBOARD} SET value_json = %s, version = %s, "
                            "updated_by = %s, fencing_token = %s, updated_at = %s, ttl_s = %s "
                            "WHERE tenant_id = %s AND run_id = %s AND `key` = %s AND version = %s",
                            (
                                json.dumps(safe, ensure_ascii=False, sort_keys=True),
                                version,
                                updated_by,
                                int(fencing_token),
                                now,
                                ttl_s,
                                tenant_id,
                                run_id,
                                key,
                                current,
                            ),
                        )
                conn.commit()
        except (TaskNotFoundError, PolicyDeniedError, StateConflictError):
            raise
        return {
            "tenant_id": tenant_id,
            "run_id": run_id,
            "key": key,
            "value": safe,
            "version": version,
            "updated_by": updated_by,
            "updated_at": now,
        }

    def list_prefix(
        self, *, tenant_id: str, run_id: str, prefix: str, limit: int = 200
    ) -> list[dict[str, Any]]:
        rows = self._client.fetch_all(
            f"SELECT tenant_id, run_id, `key`, value_json, version, updated_by, "
            f"fencing_token, updated_at, ttl_s FROM {_BLACKBOARD} "
            "WHERE tenant_id = %s AND run_id = %s AND `key` LIKE %s "
            "ORDER BY updated_at ASC LIMIT %s",
            (tenant_id, run_id, f"{prefix}%", max(1, min(limit, 500))),
            max_rows=max(1, min(limit, 500)),
        )
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["value"] = _decode(item.pop("value_json", None))
            result.append(item)
        return result


__all__ = ["BlackboardStore", "KEY_PREFIX_ACL"]
