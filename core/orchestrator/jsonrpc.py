"""纯标准库 JSON-RPC 2.0 最小消息信封（无第三方依赖）。

供 ``core/orchestrator/tool_client.py`` 等控制面核心模块使用，避免在仅安装
轻量 ``aegisforge`` 核心包时传递引入 ``pydantic`` 或数据库驱动（``psycopg``）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

JSONRPC_VERSION = "2.0"
PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "dbguardian-postgres-mcp"
SERVER_VERSION = "1.0"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


@dataclass(frozen=True)
class JsonRpcError:
    """JSON-RPC 2.0 错误对象。"""

    code: int
    message: str
    data: dict[str, Any] | None = None

    def model_dump(self, *, exclude_none: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if not exclude_none or self.data is not None:
            payload["data"] = dict(self.data) if self.data is not None else None
        return payload


@dataclass(frozen=True)
class JsonRpcRequest:
    """JSON-RPC 2.0 请求信封。"""

    method: str
    id: int | str | None = None
    params: dict[str, Any] | None = None
    jsonrpc: str = JSONRPC_VERSION

    def __post_init__(self) -> None:
        if self.jsonrpc != JSONRPC_VERSION:
            raise ValueError(f"unsupported jsonrpc version: {self.jsonrpc!r}")
        if not isinstance(self.method, str) or not (1 <= len(self.method) <= 128):
            raise ValueError("method 必须为 1~128 字符的非空字符串")

    def model_dump(self, *, exclude_none: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": self.jsonrpc, "method": self.method}
        if not exclude_none or self.id is not None:
            payload["id"] = self.id
        if not exclude_none or self.params is not None:
            payload["params"] = dict(self.params) if self.params is not None else None
        return payload

    def to_json(self) -> str:
        return json.dumps(self.model_dump(exclude_none=True), ensure_ascii=False, default=str)


@dataclass(frozen=True)
class JsonRpcResponse:
    """JSON-RPC 2.0 响应信封。"""

    id: int | str | None = None
    result: Any | None = None
    error: JsonRpcError | None = None
    jsonrpc: str = JSONRPC_VERSION

    def model_dump(self, *, exclude_none: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": self.jsonrpc}
        if not exclude_none or self.id is not None:
            payload["id"] = self.id
        if not exclude_none or self.result is not None:
            payload["result"] = self.result
        if not exclude_none or self.error is not None:
            payload["error"] = (
                self.error.model_dump(exclude_none=exclude_none) if self.error is not None else None
            )
        return payload

    def to_json(self) -> str:
        return json.dumps(self.model_dump(exclude_none=True), ensure_ascii=False, default=str)


def error_response(
    request_id: int | str | None,
    code: int,
    message: str,
    *,
    data: dict[str, Any] | None = None,
) -> JsonRpcResponse:
    """构造标准 JSON-RPC 2.0 错误响应。"""
    return JsonRpcResponse(
        id=request_id,
        error=JsonRpcError(code=code, message=message, data=data),
    )


__all__ = [
    "INTERNAL_ERROR",
    "INVALID_PARAMS",
    "INVALID_REQUEST",
    "JSONRPC_VERSION",
    "JsonRpcError",
    "JsonRpcRequest",
    "JsonRpcResponse",
    "METHOD_NOT_FOUND",
    "PARSE_ERROR",
    "PROTOCOL_VERSION",
    "SERVER_NAME",
    "SERVER_VERSION",
    "error_response",
]
