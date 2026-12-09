"""V8-04C：按模型层级独立的三态熔断器（纯标准库、可注入时钟）。

状态机：CLOSED -> OPEN -> HALF_OPEN -> CLOSED。
只有**可重试错误**才计入失败并触发熔断/回退；认证失败、上下文溢出与用户
中止属于不可重试错误，必须直接上报，既不熔断也不触发故障转移。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Mapping


class CircuitState(str, Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


@dataclass(frozen=True)
class CircuitConfig:
    failure_threshold: int = 3
    cooldown_seconds: float = 30.0
    half_open_max_calls: int = 1

    def __post_init__(self) -> None:
        if self.failure_threshold < 1:
            raise ValueError("failure_threshold 必须 >= 1")
        if self.cooldown_seconds < 0:
            raise ValueError("cooldown_seconds 不能为负")
        if self.half_open_max_calls < 1:
            raise ValueError("half_open_max_calls 必须 >= 1")


def classify_model_error(error: BaseException) -> str:
    """返回 ``retryable`` / ``non_retryable``；未知异常默认可重试。"""
    name = type(error).__name__.lower()
    details: Mapping[str, Any] = getattr(error, "details", {}) or {}
    code = str(details.get("code") or details.get("error_code") or "").upper()
    reason = str(details.get("reason") or details.get("status") or "").upper()
    text = f"{name} {code} {reason} {str(error)}".upper()
    non_retryable_markers = (
        "401", "403", "AUTH", "FORBIDDEN", "CONTEXTLENGTH", "CONTEXT_LENGTH",
        "CONTEXT_OVERFLOW", "TOO_LONG", "ABORT",
    )
    if any(marker in text for marker in non_retryable_markers):
        return "non_retryable"
    return "retryable"


class TierCircuitBreaker:
    """单层级熔断状态机；线程安全，转换可回调上报审计。"""

    def __init__(
        self,
        config: CircuitConfig | None = None,
        *,
        clock_fn: Callable[[], float] | None = None,
        on_transition: Callable[[str, str], None] | None = None,
    ) -> None:
        self._config = config or CircuitConfig()
        self._clock = clock_fn or time.monotonic
        self._on_transition = on_transition
        self._state = CircuitState.CLOSED
        self._failures = 0
        self._opened_at: float | None = None
        self._half_open_calls = 0
        self._lock = threading.RLock()

    @property
    def state(self) -> CircuitState:
        with self._lock:
            self._maybe_half_open()
            return self._state

    @property
    def failure_count(self) -> int:
        with self._lock:
            return self._failures

    def allow(self) -> bool:
        with self._lock:
            self._maybe_half_open()
            if self._state is CircuitState.OPEN:
                return False
            if self._state is CircuitState.HALF_OPEN:
                if self._half_open_calls >= self._config.half_open_max_calls:
                    return False
                self._half_open_calls += 1
            return True

    def record_success(self) -> None:
        with self._lock:
            previous = self._state.value
            self._failures = 0
            self._opened_at = None
            self._half_open_calls = 0
            self._state = CircuitState.CLOSED
            self._emit(previous, self._state.value)

    def record_failure(self, error: BaseException | None = None) -> None:
        if error is not None and classify_model_error(error) == "non_retryable":
            return
        with self._lock:
            if self._state is CircuitState.HALF_OPEN:
                self._trip_open()
                return
            self._failures += 1
            if self._failures >= self._config.failure_threshold:
                self._trip_open()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "state": self._state.value,
                "failure_count": self._failures,
                "half_open_calls": self._half_open_calls,
                "threshold": self._config.failure_threshold,
                "cooldown_seconds": self._config.cooldown_seconds,
            }

    # -- internals ------------------------------------------------------
    def _maybe_half_open(self) -> None:
        if self._state is not CircuitState.OPEN or self._opened_at is None:
            return
        if self._clock() - self._opened_at < self._config.cooldown_seconds:
            return
        previous = self._state.value
        self._state = CircuitState.HALF_OPEN
        self._half_open_calls = 0
        self._emit(previous, self._state.value)

    def _trip_open(self) -> None:
        previous = self._state.value
        self._state = CircuitState.OPEN
        self._opened_at = self._clock()
        self._half_open_calls = 0
        self._emit(previous, self._state.value)

    def _emit(self, previous: str, current: str) -> None:
        if previous != current and self._on_transition is not None:
            self._on_transition(previous, current)


__all__ = [
    "CircuitConfig",
    "CircuitState",
    "TierCircuitBreaker",
    "classify_model_error",
]
