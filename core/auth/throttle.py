"""登录失败节流（M-5）。

清单要求"登录接口配置限流、图形验证码或错误次数锁定"。HTTP 层已有按 IP+路径的
滑动窗口；本模块补的是**认证语义层**的失败计数：

- `(source_ip, username)` 组合：5 次失败 / 5 分钟 → 锁定 15 分钟；
- `source_ip` 维度：20 次失败 / 5 分钟 → 锁定 15 分钟（防撞库换账号）；
- 不按 username 单独锁定，避免攻击者故意锁死已知账号（account lockout DoS）；
- 成功登录只清组合桶，不清 IP 桶（否则攻击者可用自己的账号重置 IP 计数）。

实现为进程内有界字典，多副本部署时应替换为 Redis（接口保持不变）。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True)
class ThrottleDecision:
    allowed: bool
    retry_after_s: int = 0
    scope: str = ""


class LoginThrottle:
    def __init__(
        self,
        *,
        max_failures_per_identity: int = 5,
        max_failures_per_ip: int = 20,
        window_s: float = 300.0,
        lockout_s: float = 900.0,
        max_keys: int = 4096,
    ) -> None:
        self._max_identity = max(1, int(max_failures_per_identity))
        self._max_ip = max(1, int(max_failures_per_ip))
        self._window_s = max(1.0, float(window_s))
        self._lockout_s = max(1.0, float(lockout_s))
        self._max_keys = max(64, int(max_keys))
        self._failures: dict[str, deque[float]] = {}
        self._locked_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def check(
        self, source_ip: str | None, username: str, *, now: float | None = None
    ) -> ThrottleDecision:
        moment = time.monotonic() if now is None else now
        for key, scope in self._keys(source_ip, username):
            with self._lock:
                until = self._locked_until.get(key, 0.0)
                if until > moment:
                    return ThrottleDecision(
                        False, max(1, int(until - moment)), scope=scope
                    )
        return ThrottleDecision(True)

    def record_failure(
        self, source_ip: str | None, username: str, *, now: float | None = None
    ) -> ThrottleDecision:
        moment = time.monotonic() if now is None else now
        decision = ThrottleDecision(True)
        with self._lock:
            self._evict_if_needed(moment)
            for key, scope, limit in self._key_limits(source_ip, username):
                bucket = self._failures.setdefault(key, deque())
                while bucket and moment - bucket[0] >= self._window_s:
                    bucket.popleft()
                bucket.append(moment)
                if len(bucket) >= limit:
                    self._locked_until[key] = moment + self._lockout_s
                    if decision.allowed:
                        decision = ThrottleDecision(
                            False, int(self._lockout_s), scope=scope
                        )
        return decision

    def record_success(self, source_ip: str | None, username: str) -> None:
        keys = [key for key, scope in self._keys(source_ip, username) if scope == "identity"]
        with self._lock:
            for key in keys:
                self._failures.pop(key, None)
                self._locked_until.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()
            self._locked_until.clear()

    # ---- internals -----------------------------------------------------
    @staticmethod
    def _normalize(username: str) -> str:
        return str(username or "").strip().lower()[:64]

    def _keys(self, source_ip: str | None, username: str) -> list[tuple[str, str]]:
        identity = f"id:{self._normalize(username)}:{str(source_ip or '')}"
        ip_key = f"ip:{str(source_ip or 'unknown')}"
        return [(identity, "identity"), (ip_key, "ip")]

    def _key_limits(
        self, source_ip: str | None, username: str
    ) -> list[tuple[str, str, int]]:
        return [
            (f"id:{self._normalize(username)}:{str(source_ip or '')}", "identity", self._max_identity),
            (f"ip:{str(source_ip or 'unknown')}", "ip", self._max_ip),
        ]

    def _evict_if_needed(self, moment: float) -> None:
        if len(self._failures) <= self._max_keys and len(self._locked_until) <= self._max_keys:
            return
        stale = [
            key
            for key, until in self._locked_until.items()
            if until <= moment
        ]
        for key in stale:
            self._locked_until.pop(key, None)
            self._failures.pop(key, None)
        # 仍然超限时，按最旧失败时间淘汰（避免内存无限增长）。
        if len(self._failures) > self._max_keys:
            ordered = sorted(
                self._failures.items(),
                key=lambda item: item[1][-1] if item[1] else 0.0,
            )
            for key, _ in ordered[: len(self._failures) - self._max_keys]:
                self._failures.pop(key, None)
                self._locked_until.pop(key, None)


__all__ = ["LoginThrottle", "ThrottleDecision"]
