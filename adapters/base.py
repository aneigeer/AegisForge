"""DatabaseAdapter 统一接口（V2.2 W02）。

约束：
- 适配器只暴露固定只读工具，不接受任意 SQL/host/port；
- 能力、权限、超时、行数限制与错误语义必须显式；
- 工具结果统一为 ToolResult，并标注 engine/adapter_version/capability_ref。
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from core.tools.contracts import ToolContext, ToolDefinition, ToolResult


class DbEngine(str, Enum):
    MYSQL = "mysql"
    POSTGRESQL = "postgresql"


class CapabilityStatus(str, Enum):
    AVAILABLE = "AVAILABLE"
    PARTIAL = "PARTIAL"
    DENIED = "DENIED"
    NOT_SUPPORTED = "NOT_SUPPORTED"
    UNKNOWN = "UNKNOWN"


class CapabilityReport(BaseModel):
    """一次能力探测结果；不得把权限不足解释为“没有故障”。"""

    model_config = ConfigDict(extra="forbid")

    engine: DbEngine
    database_id: str
    server_version: str
    adapter_version: str
    checked_at: str
    capabilities: dict[str, CapabilityStatus] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)

    @property
    def capability_ref(self) -> str:
        return f"{self.engine.value}:{self.adapter_version}:{self.checked_at}"


class AdapterToolSpec(BaseModel):
    """供 Registry/Planner 使用的固定工具元数据。"""

    model_config = ConfigDict(extra="forbid")

    definition: ToolDefinition
    engine: DbEngine
    available: bool = True
    unavailable_reason: str | None = None


class DatabaseAdapter(Protocol):
    """所有引擎适配器必须实现的只读接口。"""

    engine: DbEngine
    adapter_version: str
    database_id: str

    def probe_capabilities(self) -> CapabilityReport: ...

    def tool_specs(self) -> list[AdapterToolSpec]: ...

    def call_tool(
        self, name: str, context: ToolContext, params: dict[str, Any] | None = None
    ) -> ToolResult: ...


@runtime_checkable
class McpToolBridgeProtocol(Protocol):
    """MCP 风格只读工具桥接统一契约（MySQL / PostgreSQL 对称）。"""

    engine: DbEngine

    def list_tools(self) -> list[dict[str, Any]]: ...

    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        context: ToolContext,
    ) -> ToolResult: ...


def verify_adapter_contract(adapter: DatabaseAdapter) -> list[str]:
    """机械核验数据库适配器是否满足 DatabaseAdapter 契约。

    核验项：`engine` 为 `DbEngine` 枚举、`adapter_version` / `database_id` 非空、
    `probe_capabilities` / `tool_specs` / `call_tool` 可调用，且 `tool_specs()`
    暴露的全部工具 `side_effect == "read"`。返回空列表表示合规；否则返回逐条违规说明。
    """
    violations: list[str] = []
    engine = getattr(adapter, "engine", None)
    if not isinstance(engine, DbEngine):
        violations.append("engine 缺失或不是 DbEngine 枚举")

    for attr in ("adapter_version", "database_id"):
        try:
            value = getattr(adapter, attr, None)
        except Exception as exc:  # noqa: BLE001 - 契约核验不得因属性异常中断
            violations.append(f"{attr} 读取失败：{type(exc).__name__}")
            continue
        if not isinstance(value, str) or not value.strip():
            violations.append(f"{attr} 缺失或不是非空字符串")

    for method_name in ("probe_capabilities", "tool_specs", "call_tool"):
        if not callable(getattr(adapter, method_name, None)):
            violations.append(f"缺少可调用方法 {method_name}")

    specs_method = getattr(adapter, "tool_specs", None)
    if callable(specs_method):
        try:
            specs = list(specs_method())
        except Exception as exc:  # noqa: BLE001 - 返回违规说明而不是抛出
            violations.append(
                f"tool_specs() 调用失败：{type(exc).__name__}: {exc}"
            )
        else:
            for index, spec in enumerate(specs):
                definition = getattr(spec, "definition", None)
                if definition is None:
                    violations.append(f"工具规格第 {index} 项缺少 definition")
                    continue
                name = str(getattr(definition, "name", f"#{index}"))
                side_effect = getattr(definition, "side_effect", None)
                if side_effect != "read":
                    violations.append(
                        f"工具 {name} 的 side_effect={side_effect!r}，必须为 'read'"
                    )
    return violations


__all__ = [
    "AdapterToolSpec",
    "CapabilityReport",
    "CapabilityStatus",
    "DatabaseAdapter",
    "DbEngine",
    "McpToolBridgeProtocol",
    "verify_adapter_contract",
]
