"""H-2 / M-2：安全审计事件与密码轮换失效回归。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from core.audit.security import SecurityAuditService, SecurityEventType
from core.auth.service import AuthService
from core.errors import AuditUnavailableError, AuthInvalidError, DatabasePermissionError
from core.security.passwords import hash_password
from core.security.tokens import hash_token


class FakeSecurityClient:
    """只实现 security_events 的追加/读取所需 SQL。"""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.fail_execute = False

    def fetch_all(self, sql: str, params: tuple[Any, ...] | None = None, **_: Any) -> list[dict[str, Any]]:
        if "MAX(seq)" in sql:
            return [{"max_seq": max((row["seq"] for row in self.rows), default=0)}]
        if "ORDER BY seq DESC LIMIT 1" in sql:
            if not self.rows:
                return []
            last = max(self.rows, key=lambda row: row["seq"])
            return [{"seq": last["seq"], "event_hash": last["event_hash"]}]
        if "ORDER BY seq ASC" in sql:
            return sorted(self.rows, key=lambda row: row["seq"])
        if "ORDER BY seq DESC" in sql:
            return sorted(self.rows, key=lambda row: row["seq"], reverse=True)
        return []

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> int:
        if self.fail_execute:
            raise DatabasePermissionError("denied", details={"mysql_error_code": 1142})
        assert params is not None
        (
            seq,
            event_id,
            tenant_id,
            actor_user_id,
            event_type,
            result,
            source_ip,
            user_agent,
            details_json,
            created_at,
            previous_hash,
            event_hash,
        ) = params
        self.rows.append(
            {
                "seq": seq,
                "event_id": event_id,
                "tenant_id": tenant_id,
                "actor_user_id": actor_user_id,
                "event_type": event_type,
                "result": result,
                "source_ip": source_ip,
                "user_agent": user_agent,
                "details_json": details_json,
                "created_at": created_at,
                "previous_hash": previous_hash,
                "event_hash": event_hash,
            }
        )
        return 1


class Recorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit(self, event_type: SecurityEventType | str, **kwargs: Any) -> str:
        value = event_type.value if isinstance(event_type, SecurityEventType) else str(event_type)
        self.events.append((value, kwargs))
        return "audit_test"


class FakeAuthRepository:
    def __init__(self, *, user: dict[str, Any] | None, session: dict[str, Any] | None = None) -> None:
        self.user = user
        self.session = session
        self.revoked: list[str] = []
        self.inserted: list[str] = []

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        if self.user and self.user["user_id"] == user_id:
            return self.user
        return None

    def get_memberships(self, user_id: str) -> list[dict[str, Any]]:
        return [{"tenant_id": "tenant_local", "user_id": user_id, "role": "Operator"}]

    def insert_session(self, session_id: str, *_args: Any, **_kwargs: Any) -> None:
        self.inserted.append(session_id)

    def revoke_session(self, session_id: str) -> int:
        self.revoked.append(session_id)
        return 1

    def get_session_by_token_hash(self, token_hash: str) -> dict[str, Any] | None:
        return self.session

    def touch_last_used(self, session_id: str) -> None:
        return None

    def rotate_session(self, *_args: Any, **_kwargs: Any) -> bool:
        return True

    def revoke_all_sessions(self, user_id: str) -> int:
        return 1


def _settings():
    from core.config import Settings

    class FakeSettings:
        auth_mode = "token"
        env = "dev"
        auth_token_ttl_s = 3600.0
        security_audit_required = True
        default_tenant_id = "tenant_local"

    return FakeSettings()


def _user(**overrides: Any) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    value = {
        "user_id": "u1",
        "display_name": "U1",
        "status": "ACTIVE",
        "created_at": now,
        "password_hash": hash_password("CorrectHorse1!"),
        "password_updated_at": now - timedelta(days=1),
        "auth_version": 1,
        "updated_at": now,
    }
    value.update(overrides)
    return value


def test_security_chain_append_and_verify() -> None:
    client = FakeSecurityClient()
    service = SecurityAuditService(client)
    first = service.emit(SecurityEventType.AUTH_LOGIN_SUCCEEDED, tenant_id="t1", details={"n": 1})
    second = service.emit(SecurityEventType.AUTH_LOGIN_FAILED, details={"reason": "BAD", "f": 1.5})
    assert first and second and first != second
    assert [row["seq"] for row in client.rows] == [1, 2]
    assert client.rows[1]["previous_hash"] == client.rows[0]["event_hash"]
    assert client.rows[1]["details_json"] == '{"f": "1.5", "reason": "BAD"}'
    assert service.verify_chain() == {
        "ok": True,
        "checked": 2,
        "first_bad_seq": None,
        "reason": None,
    }


def test_security_chain_detects_tamper() -> None:
    client = FakeSecurityClient()
    service = SecurityAuditService(client)
    service.emit(SecurityEventType.AUTH_LOGIN_SUCCEEDED, tenant_id="t1")
    service.emit(SecurityEventType.AUTH_LOGOUT, tenant_id="t1")
    client.rows[0]["details_json"] = '{"tampered": true}'
    result = service.verify_chain()
    assert result["ok"] is False
    assert result["first_bad_seq"] == 1
    assert result["reason"] == "EVENT_HASH_MISMATCH"


def test_security_audit_fail_closed() -> None:
    client = FakeSecurityClient()
    client.fail_execute = True
    service = SecurityAuditService(client, fail_closed=True)
    with pytest.raises(AuditUnavailableError):
        service.emit(SecurityEventType.AUTH_LOGIN_SUCCEEDED)
    # 非 fail-closed 只记录日志，不阻断调用方。
    assert SecurityAuditService(client, fail_closed=False).emit(
        SecurityEventType.AUTH_LOGIN_SUCCEEDED
    ) is None


def test_login_success_and_failure_are_audited() -> None:
    repo = FakeAuthRepository(user=_user())
    audit = Recorder()
    service = AuthService(object(), _settings())  # type: ignore[arg-type]
    service._repository = repo  # type: ignore[attr-defined]
    service._audit = audit  # type: ignore[attr-defined]

    result = service.login("u1", "CorrectHorse1!", source_ip="127.0.0.1", user_agent="pytest")
    assert result.token
    assert audit.events[-1][0] == SecurityEventType.AUTH_LOGIN_SUCCEEDED.value
    assert audit.events[-1][1]["tenant_id"] == "tenant_local"
    assert "CorrectHorse1!" not in str(audit.events[-1][1])
    assert "password_hash" not in str(audit.events[-1][1])

    with pytest.raises(AuthInvalidError):
        service.login("u1", "wrong", source_ip="127.0.0.1")
    assert audit.events[-1][0] == SecurityEventType.AUTH_LOGIN_FAILED.value
    assert audit.events[-1][1]["details"]["reason"] == "INVALID_CREDENTIALS"


def test_password_rotation_invalidates_existing_session() -> None:
    now = datetime.now(timezone.utc)
    token = "dg_" + "x" * 43
    session = {
        "session_id": "sess_1",
        "user_id": "u1",
        "tenant_id": "tenant_local",
        "token_hash": hash_token(token),
        "auth_method": "PASSWORD",
        "status": "ACTIVE",
        "created_at": now - timedelta(hours=2),
        "expires_at": now + timedelta(hours=1),
        "last_used_at": None,
        "revoked_at": None,
        "rotated_from": None,
    }
    repo = FakeAuthRepository(
        user=_user(password_updated_at=now - timedelta(minutes=5)), session=session
    )
    service = AuthService(object(), _settings())  # type: ignore[arg-type]
    service._repository = repo  # type: ignore[attr-defined]
    service._audit = Recorder()  # type: ignore[attr-defined]

    with pytest.raises(AuthInvalidError) as excinfo:
        service.authenticate(token)
    assert excinfo.value.details["reason"] == "PASSWORD_ROTATED"
    assert repo.revoked == ["sess_1"]


def test_login_throttle_locks_identity_after_failures() -> None:
    from core.auth.throttle import LoginThrottle

    throttle = LoginThrottle(
        max_failures_per_identity=3,
        max_failures_per_ip=10,
        window_s=60,
        lockout_s=120,
    )
    decision = None
    for index in range(3):
        assert throttle.check("127.0.0.1", "alice", now=1000 + index).allowed
        decision = throttle.record_failure("127.0.0.1", "alice", now=1000 + index)
    assert decision is not None and decision.allowed is False
    assert decision.scope == "identity"
    locked = throttle.check("127.0.0.1", "alice", now=1001)
    assert locked.allowed is False
    assert locked.retry_after_s >= 119
    # 换账号仍受 IP 桶保护；换 IP 不共享组合桶。
    assert throttle.check("127.0.0.1", "bob", now=1001).allowed
    assert throttle.check("10.0.0.2", "alice", now=1001).allowed


def test_login_returns_429_after_threshold() -> None:
    from core.auth.throttle import LoginThrottle
    from core.errors import AuthLockedError

    repo = FakeAuthRepository(user=_user())
    service = AuthService(
        object(),  # type: ignore[arg-type]
        _settings(),
        audit=Recorder(),  # type: ignore[arg-type]
        throttle=LoginThrottle(max_failures_per_identity=2, max_failures_per_ip=10),
    )
    service._repository = repo  # type: ignore[attr-defined]
    with pytest.raises(AuthInvalidError):
        service.login("u1", "wrong", source_ip="127.0.0.1")
    with pytest.raises(AuthLockedError) as excinfo:
        service.login("u1", "wrong", source_ip="127.0.0.1")
    assert excinfo.value.status_code == 429
    assert excinfo.value.details["retry_after_s"] > 0
    # 锁定后即使密码正确也必须先等待。
    with pytest.raises(AuthLockedError):
        service.login("u1", "CorrectHorse1!", source_ip="127.0.0.1")
