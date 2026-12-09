"""G16：策略授权下的自动批准（PolicyAutoGrant）单测。

验证三点：批准仍走 ApprovalService（不绕过审批）、系统 Approver 满足职责分离、
任何失败都退回人工而不阻断提案。
"""

from __future__ import annotations

from typing import Any

from core.errors import StateConflictError
from core.security.models import Principal
from core.security.roles import Role
from core.swarm.change import SwarmChangeService


class _Client:
    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
        return []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        return 1


class _Events:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def append(self, **kwargs: Any) -> dict[str, Any]:
        self.items.append(kwargs)
        return kwargs

    def types(self) -> list[str]:
        return [str(item["type"]) for item in self.items]


class _Approvals:
    def __init__(self, exc: Exception | None = None) -> None:
        self.calls: list[tuple[str, Principal, str | None]] = []
        self.exc = exc

    def approve(
        self, approval_id: str, *, principal: Principal, reason: str | None = None
    ) -> object:
        self.calls.append((approval_id, principal, reason))
        if self.exc is not None:
            raise self.exc
        return object()


def _service(approvals: _Approvals) -> tuple[SwarmChangeService, _Events]:
    service = SwarmChangeService(
        client=_Client(),  # type: ignore[arg-type]
        tasks=object(),  # type: ignore[arg-type]
        approvals=approvals,  # type: ignore[arg-type]
        orchestrator=object(),  # type: ignore[arg-type]
        audit=object(),  # type: ignore[arg-type]
        auto_approve_enabled=True,
    )
    events = _Events()
    service._events = events  # type: ignore[attr-defined]
    return service, events


def _principal() -> Principal:
    return Principal(user_id="u", tenant_id="t1", roles=(Role.OPERATOR,))


def test_g16_auto_grant_goes_through_approval_service() -> None:
    approvals = _Approvals()
    service, events = _service(approvals)
    service._auto_approve(
        "a1", principal=_principal(), run_id="r1", tool_name="mysql.kill_query"
    )
    assert len(approvals.calls) == 1
    approval_id, approver, reason = approvals.calls[0]
    assert approval_id == "a1"
    assert approver.user_id == "system:auto_approver"
    assert approver.auth_method.value == "service"
    assert approver.has_permission("approval:decide")
    assert reason == "policy:auto_approve"
    assert "change.auto_approved" in events.types()


def test_g16_auto_grant_is_idempotent_on_state_conflict() -> None:
    approvals = _Approvals(exc=StateConflictError("already decided"))
    service, events = _service(approvals)
    service._auto_approve(
        "a1", principal=_principal(), run_id="r1", tool_name="mysql.kill_query"
    )
    assert "change.auto_approve_skipped" in events.types()
    assert "change.auto_approved" not in events.types()


def test_g16_auto_grant_falls_back_to_manual_on_error() -> None:
    approvals = _Approvals(exc=RuntimeError("disclosure incomplete"))
    service, events = _service(approvals)
    service._auto_approve(
        "a1", principal=_principal(), run_id="r1", tool_name="mysql.kill_query"
    )
    assert "change.auto_approve_failed" in events.types()
    assert "change.auto_approved" not in events.types()
