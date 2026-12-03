"""V7-01A：纯标准库可控连接池（Queue/锁管理复用连接）。

设计要点：
- 取用前健康探测：空闲连接若已断开立即丢弃并重建，绝不把坏连接交给调用方；
- 归还时会话重置：由 ``reset`` 回调确保 SESSION read_only / max_execution_time
  等状态干净，防止上一个任务的会话状态串到下一个租户/任务；
- 空闲超时回收：超过 ``idle_timeout_s`` 未被复用的连接直接关闭重建；
- 池满即关：归还时池已满则立即关闭，绝不无限堆积；
- ``max_size=1`` 时由调用方选择不启用池化（保持既有单连接语义）。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Generic, TypeVar

T = TypeVar("T")


class ConnectionPool(Generic[T]):
    """可控上限的线程安全复用连接池。"""

    def __init__(
        self,
        *,
        max_size: int,
        idle_timeout_s: float,
        connect: Callable[[], T],
        is_healthy: Callable[[T], bool],
        reset: Callable[[T], None],
        close: Callable[[T], None],
    ) -> None:
        if max_size < 1:
            raise ValueError("max_size 必须 >= 1")
        if idle_timeout_s <= 0:
            raise ValueError("idle_timeout_s 必须 > 0")
        self._max_size = int(max_size)
        self._idle_timeout_s = float(idle_timeout_s)
        self._connect = connect
        self._is_healthy = is_healthy
        self._reset = reset
        self._close = close
        self._idle: deque[tuple[T, float]] = deque()
        self._lock = threading.Lock()

    @property
    def max_size(self) -> int:
        return self._max_size

    @property
    def idle_size(self) -> int:
        with self._lock:
            return len(self._idle)

    def acquire(self) -> T:
        """取用一条连接：优先复用健康的空闲连接，否则新建。"""
        while True:
            with self._lock:
                if not self._idle:
                    break
                conn, returned_at = self._idle.popleft()
            if time.monotonic() - returned_at > self._idle_timeout_s:
                self._discard(conn)
                continue
            if not self._safe_is_healthy(conn):
                self._discard(conn)
                continue
            return conn
        return self._connect()

    def release(self, conn: T) -> None:
        """归还连接：先重置会话状态，失败即关闭；池满即关闭。"""
        try:
            self._reset(conn)
        except Exception:
            self._discard(conn)
            return
        with self._lock:
            if len(self._idle) < self._max_size:
                self._idle.append((conn, time.monotonic()))
                return
        self._discard(conn)

    def close_all(self) -> None:
        """关闭池中所有空闲连接（进程内资源回收，不关闭在途连接）。"""
        with self._lock:
            pending = list(self._idle)
            self._idle.clear()
        for conn, _returned_at in pending:
            self._discard(conn)

    def _safe_is_healthy(self, conn: T) -> bool:
        try:
            return bool(self._is_healthy(conn))
        except Exception:
            return False

    def _discard(self, conn: T) -> None:
        try:
            self._close(conn)
        except Exception:
            pass


__all__ = ["ConnectionPool"]