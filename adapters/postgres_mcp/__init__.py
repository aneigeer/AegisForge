"""PostgreSQL MCP 固定只读工具集（Server/Client，按需懒加载以免拉入数据库驱动）。"""

from __future__ import annotations

from typing import Any

__all__ = ["PostgresMcpClient"]


def __getattr__(name: str) -> Any:
    if name == "PostgresMcpClient":
        from adapters.postgres_mcp.client import PostgresMcpClient

        return PostgresMcpClient
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
