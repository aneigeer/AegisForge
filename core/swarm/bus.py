"""Agent 间消息总线：只传事实摘要，不传授权凭据。"""

from __future__ import annotations

from typing import Any
import json

from core.audit.events import redact_payload
from core.errors import PolicyDeniedError
from core.swarm.models import MessageKind, db_now
from core.tasks.models import new_id
from database.mysql.connection import MysqlClient

_MESSAGES = "dg_system.swarm_messages"
_SENSITIVE_KEYS = (
    "password",
    "passwd",
    "token",
    "secret",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "dsn",
    "approval_token",
)


def _reject_secret_keys(value: Any, *, depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(value, dict):
        for key, item in value.items():
            lowered = str(key).lower()
            if any(marker in lowered for marker in _SENSITIVE_KEYS):
                raise PolicyDeniedError(
                    "消息载荷禁止携带凭据/令牌",
                    details={"key": str(key), "reason": "SWARM_MESSAGE_SECRET_REJECTED"},
                )
            _reject_secret_keys(item, depth=depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_secret_keys(item, depth=depth + 1)


class MessageBus:
    """至少一次投递；消费方按 message_id 幂等。"""

    def __init__(self, client: MysqlClient) -> None:
        self._client = client

    def send(
        self,
        *,
        tenant_id: str,
        run_id: str,
        from_agent_id: str,
        to_agent_id: str,
        kind: MessageKind | str,
        payload: dict[str, Any],
        correlation_id: str,
        hop_count: int = 0,
        visited: list[str] | None = None,
    ) -> dict[str, Any]:
        _reject_secret_keys(payload)
        safe = redact_payload(payload)
        message_id = new_id("swm")
        created = db_now()
        self._client.execute(
            f"INSERT INTO {_MESSAGES} "
            "(message_id, tenant_id, run_id, from_agent_id, to_agent_id, kind, "
            "correlation_id, hop_count, visited_json, payload_json, created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                message_id,
                tenant_id,
                run_id,
                from_agent_id,
                to_agent_id,
                str(kind.value if isinstance(kind, MessageKind) else kind),
                correlation_id,
                int(hop_count),
                json.dumps(visited or [], ensure_ascii=False),
                json.dumps(safe, ensure_ascii=False, sort_keys=True),
                created,
            ),
        )
        return {
            "message_id": message_id,
            "tenant_id": tenant_id,
            "run_id": run_id,
            "from_agent_id": from_agent_id,
            "to_agent_id": to_agent_id,
            "kind": str(kind.value if isinstance(kind, MessageKind) else kind),
            "correlation_id": correlation_id,
            "payload": safe,
            "created_at": created,
        }

    def poll(
        self, *, tenant_id: str, agent_id: str, limit: int = 20
    ) -> list[dict[str, Any]]:
        return self._client.fetch_all(
            f"SELECT message_id, tenant_id, run_id, from_agent_id, to_agent_id, kind, "
            f"correlation_id, hop_count, visited_json, payload_json, created_at, "
            f"delivered_at, ack_at FROM {_MESSAGES} "
            "WHERE tenant_id = %s AND to_agent_id = %s AND ack_at IS NULL "
            "ORDER BY created_at ASC LIMIT %s",
            (tenant_id, agent_id, max(1, min(limit, 100))),
            max_rows=max(1, min(limit, 100)),
        )

    def ack(self, *, tenant_id: str, message_id: str, agent_id: str) -> int:
        now = db_now()
        return self._client.execute(
            f"UPDATE {_MESSAGES} SET delivered_at = COALESCE(delivered_at, %s), ack_at = %s "
            "WHERE tenant_id = %s AND message_id = %s AND to_agent_id = %s AND ack_at IS NULL",
            (now, now, tenant_id, message_id, agent_id),
        )

    def history(
        self,
        *,
        tenant_id: str,
        run_id: str,
        after_created_at: Any = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        if after_created_at is None:
            return self._client.fetch_all(
                f"SELECT message_id, run_id, from_agent_id, to_agent_id, kind, "
                f"correlation_id, hop_count, payload_json, created_at, ack_at "
                f"FROM {_MESSAGES} WHERE tenant_id = %s AND run_id = %s "
                "ORDER BY created_at ASC LIMIT %s",
                (tenant_id, run_id, max(1, min(limit, 500))),
                max_rows=max(1, min(limit, 500)),
            )
        return self._client.fetch_all(
            f"SELECT message_id, run_id, from_agent_id, to_agent_id, kind, "
            f"correlation_id, hop_count, payload_json, created_at, ack_at "
            f"FROM {_MESSAGES} WHERE tenant_id = %s AND run_id = %s AND created_at > %s "
            "ORDER BY created_at ASC LIMIT %s",
            (tenant_id, run_id, after_created_at, max(1, min(limit, 500))),
            max_rows=max(1, min(limit, 500)),
        )


__all__ = ["MessageBus"]
