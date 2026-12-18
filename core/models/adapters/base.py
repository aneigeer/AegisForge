"""模型适配器抽象基类：统一 model_version、延迟与响应构造。

适配器只负责“把一次 ModelRequest 变成 ModelResponse”，不做权限判定、
不接触数据库凭据，也不对 Token 用量做估算（缺失即保持 0）。
"""

from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod

from core.models.contracts import ModelRequest, ModelResponse, ModelUsage, ToolCallItem


class ModelAdapter(ABC):
    """所有模型适配器的基类；Gateway 依赖这些属性与 ``complete``。"""

    provider: str = "unknown"
    adapter_version: str = "0.1.0"
    model_name: str = "unknown"
    #: 是否支持 OpenAI 兼容原生 tools/tool_calls 协议；默认 False（安全回落结构化 JSON）。
    supports_native_tools: bool = False

    @property
    def model_version(self) -> str:
        return f"{self.provider}/{self.model_name}/{self.adapter_version}"

    @abstractmethod
    def complete(self, request: ModelRequest) -> ModelResponse:
        """执行一次模型调用，返回标准化响应。"""

    async def acomplete(self, request: ModelRequest) -> ModelResponse:
        """默认异步入口：同步只读适配器回落到线程池，不阻塞事件循环。"""
        return await asyncio.to_thread(self.complete, request)

    def close(self) -> None:
        """释放同步传输资源；默认无资源可释放。"""

    async def aclose(self) -> None:
        """释放异步传输资源（幂等）；默认回落到同步 ``close``。"""
        close = getattr(self, "close", None)
        if callable(close):
            close()

    def make_response(
        self,
        text: str,
        request: ModelRequest,
        *,
        usage: ModelUsage | None = None,
        finish_reason: str = "stop",
        started: float | None = None,
        tool_calls: list[ToolCallItem] | None = None,
    ) -> ModelResponse:
        """统一填充 model_version/provider/adapter_version/latency_ms。"""
        started_at = started if started is not None else time.perf_counter()
        return ModelResponse(
            text=text,
            model_version=self.model_version,
            provider=self.provider,
            adapter_version=self.adapter_version,
            usage=usage or ModelUsage(),
            latency_ms=round(max(time.perf_counter() - started_at, 0.0) * 1000, 2),
            finish_reason=finish_reason,
            tool_calls=list(tool_calls or []),
        )


__all__ = ["ModelAdapter"]
