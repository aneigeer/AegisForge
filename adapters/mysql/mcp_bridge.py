"""MySQL MCP 工具桥接：与 `PostgresMcpClient` 对称的轻量只读接口。

- 复用 `MySQLAdapter` 既有 7 个固定只读工具与能力探测，**不接受任意 SQL**；
- 未知工具或写工具在桥接层即 fail closed（返回 `DENIED` + `TOOL_NOT_FOUND`），
  不会路由到任何工具执行路径；
- `list_tools()` 输出 MCP 风格元数据（name / description / inputSchema / available）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping

from adapters.base import CapabilityReport, DbEngine
from adapters.mysql.adapter import MySQLAdapter
from core.errors import ErrorCode
from core.tools.contracts import (
    ToolContext,
    ToolError,
    ToolResult,
    ToolSource,
    ToolStatus,
)

#: 与 `adapters.mysql.adapter._build_tools()` 对齐的固定只读工具闭集。
MYSQL_MCP_READONLY_TOOLS: frozenset[str] = frozenset(
    {
        "get_connection_snapshot",
        "get_query_stats",
        "get_lock_wait_edges",
        "get_lock_details",
        "get_transaction_metadata",
        "explain_query",
        "get_table_stats",
    }
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class MySQLMcpBridge:
    """MySQL 只读 MCP 工具桥接（与 PostgreSQL MCP 客户端对称）。"""

    engine = DbEngine.MYSQL

    def __init__(self, adapter: MySQLAdapter) -> None:
        self._adapter = adapter

    @property
    def adapter(self) -> MySQLAdapter:
        return self._adapter

    @property
    def database_id(self) -> str:
        return str(getattr(self._adapter, "database_id", "unknown"))

    def list_tools(self) -> list[dict[str, Any]]:
        """返回 MCP 风格工具清单（仅固定只读工具闭集）。"""
        tools: list[dict[str, Any]] = []
        for spec in self._adapter.tool_specs():
            definition = spec.definition
            if definition.name not in MYSQL_MCP_READONLY_TOOLS:
                continue
            if definition.side_effect != "read":
                continue
            tools.append(
                {
                    "name": definition.name,
                    "description": definition.description,
                    "inputSchema": dict(definition.input_schema),
                    "available": bool(spec.available),
                }
            )
        return tools

    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        context: ToolContext,
    ) -> ToolResult:
        """调用固定只读工具；未知工具 / 写工具一律拒绝且不执行任何 SQL。"""
        if not isinstance(name, str) or name not in MYSQL_MCP_READONLY_TOOLS:
            return self._denied_result(
                str(name),
                context,
                reason="UNKNOWN_OR_WRITE_TOOL",
                message="未知或非只读的 MCP 工具，未执行任何 SQL",
            )
        params = dict(arguments) if arguments is not None else {}
        return self._adapter.call_tool(name, context, params)

    def probe_capabilities(self) -> CapabilityReport:
        """复用 MySQLAdapter 的能力探测。"""
        return self._adapter.probe_capabilities()

    # ---- internals -------------------------------------------------------
    def _denied_result(
        self,
        name: str,
        context: ToolContext,
        *,
        reason: str,
        message: str,
    ) -> ToolResult:
        now = _now_iso()
        report = getattr(self._adapter, "_capability_report", None)
        db_version = str(getattr(report, "server_version", "unknown") or "unknown")
        try:
            capability_ref = self._adapter.capability_ref
        except Exception:  # noqa: BLE001 - 仅用于结果标注，失败不影响拒绝语义
            capability_ref = None
        source = ToolSource(
            database_id=self.database_id,
            engine="mysql",
            db_version=db_version,
            collected_at=now,
            adapter_version=str(
                getattr(self._adapter, "adapter_version", "unknown") or "unknown"
            ),
        )
        metadata: dict[str, Any] = {"adapter": "mysql-mcp-bridge"}
        if capability_ref:
            metadata["capability_ref"] = capability_ref
        return ToolResult(
            tool_name=name,
            status=ToolStatus.DENIED,
            task_id=getattr(context, "task_id", None),
            run_id=getattr(context, "run_id", None),
            tool_call_id=getattr(context, "tool_call_id", None),
            started_at=now,
            duration_ms=0.0,
            error=ToolError(
                code=ErrorCode.TOOL_NOT_FOUND.value,
                message=message,
                details={"tool_name": name, "reason": reason},
            ),
            source=source,
            observed_at=now,
            capability_ref=capability_ref,
            source_metadata=metadata,
        )


__all__ = ["MYSQL_MCP_READONLY_TOOLS", "MySQLMcpBridge"]
