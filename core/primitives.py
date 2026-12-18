"""v9.1 共享底层原语：配额守卫组合与分布式租约 Fencing。

约束：
- **仅使用 Python 标准库**（零第三方依赖），确保 INV-06 零依赖门禁通过；
- 只沉淀跨模块重复的通用语义，不反向依赖任何业务模块（除统一错误模型）；
- `CompositeQuotaGuard.before_call` 保持原子语义：任一子守卫拒绝时回滚前序已记数
  守卫，绝不留脏调用计数；对没有 `rollback_call` 的只读守卫（如 SwarmDailyQuota）
  无副作用，无需回滚。
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable

from core.errors import FencingTokenStaleError


@runtime_checkable
class QuotaGuardProtocol(Protocol):
    """配额守卫统一契约；`before_call` 超限抛 `QuotaExceededError`。"""

    def before_call(self) -> None: ...

    def record_tokens(self, tokens: int) -> None: ...


@runtime_checkable
class FencingLeaseProtocol(Protocol):
    """带 fencing token 的租约只读视图。"""

    lease_id: str
    fencing_token: int
    expires_at: datetime


class CompositeQuotaGuard:
    """按序组合多套配额守卫（如 TenantQuota + SwarmDailyQuota）。

    - `before_call()`：按序执行前置校验；任一守卫抛 `QuotaExceededError` 立即中止，
      不再调用后继守卫；已成功记数的前序守卫通过可选的 `rollback_call()` 回滚，
      保证不遗留脏计数。组合内部使用 `RLock` 串行化，避免并发超限记账错乱。
    - `record_tokens()`：向所有子守卫广播实测 token 用量。
    """

    def __init__(self, guards: Sequence[QuotaGuardProtocol]) -> None:
        self._guards: tuple[QuotaGuardProtocol, ...] = tuple(guards)
        self._lock = threading.RLock()

    @property
    def guards(self) -> tuple[QuotaGuardProtocol, ...]:
        return self._guards

    def before_call(self) -> None:
        with self._lock:
            applied: list[QuotaGuardProtocol] = []
            try:
                for guard in self._guards:
                    guard.before_call()
                    applied.append(guard)
            except BaseException:
                for done in reversed(applied):
                    rollback = getattr(done, "rollback_call", None)
                    if callable(rollback):
                        try:
                            rollback()
                        except Exception:  # noqa: BLE001 - 回滚失败不得掩盖原始拒绝异常
                            continue
                raise

    def record_tokens(self, tokens: int) -> None:
        with self._lock:
            first_error: BaseException | None = None
            for guard in self._guards:
                try:
                    guard.record_tokens(tokens)
                except BaseException as exc:  # noqa: BLE001 - 广播给全部守卫后再抛出
                    if first_error is None:
                        first_error = exc
            if first_error is not None:
                raise first_error


def validate_fencing_token(
    *, current_token: int, incoming_token: int, resource_id: str = ""
) -> None:
    """fencing token 单调性校验：incoming < current 时抛出 `FencingTokenStaleError`。"""
    current = int(current_token)
    incoming = int(incoming_token)
    if incoming < current:
        details: dict[str, object] = {
            "incoming_token": incoming,
            "current_token": current,
            # 兼容既有租约调用方的明细键（current_max_token / fencing_token / lease_id）。
            "current_max_token": current,
            "fencing_token": incoming,
        }
        if resource_id:
            details["resource_id"] = resource_id
            details["lease_id"] = resource_id
        raise FencingTokenStaleError("fencing token 已过期", details=details)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def is_lease_expired(expires_at: datetime, now: datetime) -> bool:
    """租约过期判定：统一按 UTC 比较，兼容 naive（视作 UTC）与 aware 时间戳。"""
    return _as_utc(expires_at) <= _as_utc(now)


__all__ = [
    "CompositeQuotaGuard",
    "FencingLeaseProtocol",
    "QuotaGuardProtocol",
    "is_lease_expired",
    "validate_fencing_token",
]
