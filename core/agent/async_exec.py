"""并发只读工具扇出（100% Python 标准库，零第三方依赖）。

设计约束：
- 使用 ``asyncio.Semaphore`` 限制并发度，输出顺序与输入 ``calls`` 一一对应；
- 默认拒绝写工具并发执行（``allow_write=False`` 时遇到 ``side_effect == 'write'``
  直接标记 ``WRITE_NOT_ALLOWED`` 且绝不调用 ``executor``）；
- 单个工具超时（``TOOL_TIMEOUT``）或异常（``TOOL_EXEC_ERROR``）隔离为单条失败记录，
  不中断同批次其余只读调用。
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查，避免运行时引入 pydantic 依赖
    from core.models.contracts import ToolCallItem
    from core.tools.registry import ToolRegistry


@dataclass
class ToolExecutionOutcome:
    """单条工具并发执行结果。"""

    call_id: str
    tool_name: str
    ok: bool
    result: Any | None = None
    error_code: str | None = None
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "tool_name": self.tool_name,
            "ok": self.ok,
            "result": self.result,
            "error_code": self.error_code,
            "latency_ms": round(max(float(self.latency_ms), 0.0), 3),
        }


def _call_field(call: Any, name: str, default: Any = "") -> Any:
    if isinstance(call, dict):
        return call.get(name, default)
    return getattr(call, name, default)


def _resolve_side_effect(registry: Any, tool_name: str) -> str | None:
    """查询注册表中工具的 side_effect；无法确认时返回 None（fail closed）。"""
    if not tool_name:
        return None
    try:
        names = registry.names() if hasattr(registry, "names") else None
        if names is not None and tool_name not in names:
            return None
        tool = registry.get(tool_name)
    except Exception:  # noqa: BLE001 - 未注册/查询失败一律按不可确认处理
        return None
    definition = getattr(tool, "definition", None)
    if definition is None:
        return None
    side_effect = getattr(definition, "side_effect", None)
    if not isinstance(side_effect, str):
        return None
    return side_effect


async def _invoke_executor(
    executor: Callable[["ToolCallItem"], Awaitable[Any] | Any], call: Any
) -> Any:
    """异步 executor 直接 await；同步 executor 放入守护线程避免阻塞事件循环。

    使用 daemon 线程而非默认线程池：单工具超时后调用方可立即返回，
    不会在事件循环退出时被仍在阻塞的同步工具拖住。
    """
    if inspect.iscoroutinefunction(executor):
        return await executor(call)
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()

    def _deliver(result: Any = None, error: BaseException | None = None) -> None:
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)

    def _worker() -> None:
        try:
            outcome = executor(call)
        except BaseException as exc:  # noqa: BLE001 - 异常需回传主协程隔离记录
            try:
                loop.call_soon_threadsafe(_deliver, None, exc)
            except RuntimeError:
                pass
        else:
            try:
                loop.call_soon_threadsafe(_deliver, outcome, None)
            except RuntimeError:
                pass

    threading.Thread(target=_worker, name="async-exec-tool", daemon=True).start()
    result = await future
    if inspect.isawaitable(result):
        return await result
    return result


async def execute_tools_concurrently(
    calls: Sequence["ToolCallItem"],
    executor: Callable[["ToolCallItem"], Awaitable[Any] | Any],
    *,
    registry: "ToolRegistry",
    max_concurrency: int = 4,
    per_call_timeout_s: float = 15.0,
    allow_write: bool = False,
) -> list[ToolExecutionOutcome]:
    """并发执行多个相互独立的工具调用，按输入顺序返回结果。"""
    items = list(calls)
    if not items:
        return []
    semaphore = asyncio.Semaphore(max(1, int(max_concurrency)))
    timeout_s = max(float(per_call_timeout_s), 1e-6)

    async def run_one(call: Any) -> ToolExecutionOutcome:
        call_id = str(_call_field(call, "id", "") or "")
        tool_name = str(_call_field(call, "tool_name", "") or "")
        started = time.perf_counter()
        async with semaphore:
            side_effect = _resolve_side_effect(registry, tool_name)
            if side_effect is None:
                return ToolExecutionOutcome(
                    call_id=call_id,
                    tool_name=tool_name,
                    ok=False,
                    result=None,
                    error_code="TOOL_EXEC_ERROR",
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                )
            if side_effect == "write" and not allow_write:
                return ToolExecutionOutcome(
                    call_id=call_id,
                    tool_name=tool_name,
                    ok=False,
                    result=None,
                    error_code="WRITE_NOT_ALLOWED",
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                )
            try:
                result = await asyncio.wait_for(
                    _invoke_executor(executor, call), timeout=timeout_s
                )
            except asyncio.TimeoutError:
                return ToolExecutionOutcome(
                    call_id=call_id,
                    tool_name=tool_name,
                    ok=False,
                    result=None,
                    error_code="TOOL_TIMEOUT",
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 单工具异常隔离为失败记录
                return ToolExecutionOutcome(
                    call_id=call_id,
                    tool_name=tool_name,
                    ok=False,
                    result=None,
                    error_code="TOOL_EXEC_ERROR",
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                )
            return ToolExecutionOutcome(
                call_id=call_id,
                tool_name=tool_name,
                ok=True,
                result=result,
                error_code=None,
                latency_ms=(time.perf_counter() - started) * 1000.0,
            )

    return list(await asyncio.gather(*(run_one(call) for call in items)))


__all__ = ["ToolExecutionOutcome", "execute_tools_concurrently"]
