"""V4.1 / V6.0：框架无关的通用 Agent 三层安全护栏 SDK（纯标准库核心）。

设计目标：把 AegisForge 的三层防御栈**原样复用**给任意外部 AI Agent 项目：

1. 多视图标准化与反混淆：:mod:`core.guardrails.normalizer` + :class:`DefaultAgentSafetyPolicy`；
2. 会话级参数来源污点追踪：:class:`SessionProvenanceLedger` + 可选灰区语义层
   :class:`LightweightSemanticClassifier`；
3. 双向可逆脱敏 + 高危工具 HITL 门控 + 防篡改哈希链审计：:class:`AgentGuardrailClient`。
"""

from core.guardrails.gateway import (
    AgentGuardrailClient,
    GuardrailBlockedError,
    GuardrailDecision,
    GuardrailError,
    GuardrailRestoreError,
    configure_default_client,
    default_client,
    export_audit_chain,
    guard_tool_call,
    verify_audit_chain,
)
from core.guardrails.normalizer import NormalizedViews, normalize_payload
from core.guardrails.policies import (
    BLOCKING_CATEGORIES,
    DefaultAgentSafetyPolicy,
    PolicyFinding,
    PolicyRule,
)
from core.guardrails.provenance import (
    HIGH_RISK_SINK_KINDS,
    TRUSTED_USER,
    UNTRUSTED_TOOL_OUTPUT,
    SessionProvenanceLedger,
    TaintMatch,
)
from core.guardrails.semantic import (
    LightweightSemanticClassifier,
    SemanticAssessment,
)

__all__ = [
    "AgentGuardrailClient",
    "BLOCKING_CATEGORIES",
    "DefaultAgentSafetyPolicy",
    "GuardrailBlockedError",
    "GuardrailDecision",
    "GuardrailError",
    "GuardrailRestoreError",
    "HIGH_RISK_SINK_KINDS",
    "LightweightSemanticClassifier",
    "NormalizedViews",
    "PolicyFinding",
    "PolicyRule",
    "SemanticAssessment",
    "SessionProvenanceLedger",
    "TRUSTED_USER",
    "TaintMatch",
    "UNTRUSTED_TOOL_OUTPUT",
    "configure_default_client",
    "default_client",
    "export_audit_chain",
    "guard_tool_call",
    "normalize_payload",
    "verify_audit_chain",
]
