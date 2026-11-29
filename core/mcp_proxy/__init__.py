"""V6.0 P1-1：AegisForge 四合一 MCP 安全代理网关（纯标准库核心）。"""

from core.mcp_proxy.pinning import (
    VIOLATION_RUG_PULL,
    VIOLATION_TOOL_POISONING,
    VIOLATION_TOOL_SHADOWING,
    McpToolPinStore,
    ToolPin,
    canonical_tool_name,
    compute_tool_pin_sha256,
    inspect_tool_description,
)
from core.mcp_proxy.proxy import McpSecurityProxy
from core.mcp_proxy.receipts import (
    SIGNATURE_ALG,
    DecisionReceipt,
    sign_receipt,
    verify_receipt,
)

__all__ = [
    "DecisionReceipt",
    "McpSecurityProxy",
    "McpToolPinStore",
    "SIGNATURE_ALG",
    "ToolPin",
    "VIOLATION_RUG_PULL",
    "VIOLATION_TOOL_POISONING",
    "VIOLATION_TOOL_SHADOWING",
    "canonical_tool_name",
    "compute_tool_pin_sha256",
    "inspect_tool_description",
    "sign_receipt",
    "verify_receipt",
]
