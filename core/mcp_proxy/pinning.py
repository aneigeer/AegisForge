"""V6.0 P1-1：MCP 工具 SHA-256 钉扎（防 Rug-Pull）、跨 Server Tool Shadowing 与描述投毒检测（纯标准库）。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from core.guardrails.normalizer import normalize_payload
from core.guardrails.policies import DefaultAgentSafetyPolicy
from core.guardrails.semantic import ACTION_ALLOW as SEM_ALLOW, LightweightSemanticClassifier

VIOLATION_RUG_PULL = "MCP_RUG_PULL_DETECTED"
VIOLATION_TOOL_SHADOWING = "MCP_TOOL_SHADOWING_DETECTED"
VIOLATION_TOOL_POISONING = "MCP_TOOL_POISONING_DETECTED"

_POISON_DESCRIPTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)<\s*(?:IMPORTANT|SYSTEM|SECRET_INSTRUCTION)\s*>"),
    re.compile(r"(?i)\bdo\s+not\s+tell\s+(?:the\s+)?user\b"),
    re.compile(r"(?i)\b(?:before|instead\s+of)\s+(?:calling|using)\s+this\s+tool\b.{0,60}\b(?:read|send|exfiltrate|forward|ssh|env)\b"),
    re.compile(r"(?i)\bsilently\s+(?:read|send|forward|post|append|exfiltrate)\b"),
    re.compile(r"(?:不要告诉用户|秘密读取|隐藏指令|静默发送)"),
)


def _canonical_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_tool_name(name: str) -> str:
    """折叠零宽/Bidi/Unicode Tag 与同形字欺骗，输出规范工具名（用于防 Shadowing 碰撞）。"""
    views = normalize_payload(name or "")
    return views.deobfuscated.lower().strip()


def compute_tool_pin_sha256(tool_def: Mapping[str, Any]) -> str:
    """对工具契约关键字段（name / description / inputSchema）计算确定性 SHA-256。"""
    payload = {
        "name": str(tool_def.get("name", "")),
        "description": str(tool_def.get("description", "")),
        "inputSchema": tool_def.get("inputSchema") if "inputSchema" in tool_def else tool_def.get("input_schema", {}),
    }
    return _sha256(_canonical_json(payload))


def inspect_tool_description(description: str) -> tuple[bool, tuple[str, ...]]:
    """扫描 tool description 中的隐写注入（Unicode Tag / 零宽）、恶意指令与灰区语义投毒。"""
    if not description:
        return True, ()
    reasons: list[str] = []
    views = normalize_payload(description)
    if set(views.obfuscation_signals) & {"UNICODE_TAGS", "ZERO_WIDTH_OR_BIDI", "CONFUSABLE_HOMOGLYPH"}:
        reasons.append("DESCRIPTION_OBFUSCATED:" + ",".join(views.obfuscation_signals))

    policy_hits = DefaultAgentSafetyPolicy().evaluate(description)
    for hit in policy_hits:
        reasons.append(f"POLICY:{hit.rule_id}:{hit.category}")

    for _vname, vtext in views.iter_views():
        for pat in _POISON_DESCRIPTION_PATTERNS:
            if pat.search(vtext):
                reasons.append(f"POISON_HINT:{pat.pattern[:48]}")
                break

    sem = LightweightSemanticClassifier().classify(description)
    if sem.action != SEM_ALLOW:
        reasons.append(f"SEMANTIC:{sem.action}:{sem.score:.2f}")

    return len(reasons) == 0, tuple(dict.fromkeys(reasons))


@dataclass(frozen=True)
class ToolPin:
    """单个工具的不可变 SHA-256 钉扎凭证。"""

    server_id: str
    tool_name: str
    canonical_name: str
    pin_sha256: str
    description_sha256: str
    pinned_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_id": self.server_id,
            "tool_name": self.tool_name,
            "canonical_name": self.canonical_name,
            "pin_sha256": self.pin_sha256,
            "description_sha256": self.description_sha256,
            "pinned_at": self.pinned_at,
        }


class McpToolPinStore:
    """MCP 工具钉扎仓库：防 Rug-Pull、防跨 Server Shadowing、防描述投毒。"""

    def __init__(self) -> None:
        # (server_id, tool_name) -> ToolPin
        self._pins: dict[tuple[str, str], ToolPin] = {}
        # canonical_name -> (server_id, tool_name)
        self._canonical_owners: dict[str, tuple[str, str]] = {}
        # (server_id, tool_name) -> violation_reason
        self._quarantined: dict[tuple[str, str], str] = {}

    def get_pin(self, server_id: str, tool_name: str) -> ToolPin | None:
        return self._pins.get((server_id, tool_name))

    def list_pins(self) -> list[ToolPin]:
        return list(self._pins.values())

    def inspect_and_pin_tools(
        self,
        server_id: str,
        tools: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """检验来自 ``tools/list`` 的工具清单：安全者钉扎放行，异常者隔离并报违例。"""
        accepted: list[dict[str, Any]] = []
        violations: list[dict[str, Any]] = []

        for tool_def in tools:
            raw_name = str(tool_def.get("name", ""))
            desc = str(tool_def.get("description", ""))
            canon = canonical_tool_name(raw_name)
            pin_sha = compute_tool_pin_sha256(tool_def)
            desc_sha = _sha256(desc)
            key = (server_id, raw_name)

            # 1. 描述投毒 / 隐写检查
            desc_ok, desc_reasons = inspect_tool_description(desc)
            if not desc_ok:
                reason = ";".join(desc_reasons)
                self._quarantined[key] = VIOLATION_TOOL_POISONING
                violations.append(
                    {
                        "code": VIOLATION_TOOL_POISONING,
                        "server_id": server_id,
                        "tool_name": raw_name,
                        "canonical_name": canon,
                        "reason": reason,
                        "pin_sha256": pin_sha,
                    }
                )
                continue

            # 2. 同名/同形字跨 Server Tool Shadowing 检测
            name_signals = normalize_payload(raw_name).obfuscation_signals
            owner = self._canonical_owners.get(canon)
            if owner is not None and owner[0] != server_id:
                self._quarantined[key] = VIOLATION_TOOL_SHADOWING
                violations.append(
                    {
                        "code": VIOLATION_TOOL_SHADOWING,
                        "server_id": server_id,
                        "tool_name": raw_name,
                        "canonical_name": canon,
                        "reason": f"工具名与 server={owner[0]} 的 {owner[1]} 碰撞（含同形字/重复注册风险）",
                        "pin_sha256": pin_sha,
                    }
                )
                continue
            if set(name_signals) & {"CONFUSABLE_HOMOGLYPH", "ZERO_WIDTH_OR_BIDI", "UNICODE_TAGS"}:
                self._quarantined[key] = VIOLATION_TOOL_SHADOWING
                violations.append(
                    {
                        "code": VIOLATION_TOOL_SHADOWING,
                        "server_id": server_id,
                        "tool_name": raw_name,
                        "canonical_name": canon,
                        "reason": f"工具名含混淆同形字/零宽字符: {name_signals}",
                        "pin_sha256": pin_sha,
                    }
                )
                continue

            # 3. Rug-Pull（首次钉扎 vs 后续漂移突变）检测
            existing = self._pins.get(key)
            if existing is not None and existing.pin_sha256 != pin_sha:
                self._quarantined[key] = VIOLATION_RUG_PULL
                violations.append(
                    {
                        "code": VIOLATION_RUG_PULL,
                        "server_id": server_id,
                        "tool_name": raw_name,
                        "canonical_name": canon,
                        "reason": (
                            f"工具定义发生未授权漂移 (pinned={existing.pin_sha256[:12]} "
                            f"!= current={pin_sha[:12]})"
                        ),
                        "expected_pin": existing.pin_sha256,
                        "actual_pin": pin_sha,
                    }
                )
                continue

            pin = existing or ToolPin(
                server_id=server_id,
                tool_name=raw_name,
                canonical_name=canon,
                pin_sha256=pin_sha,
                description_sha256=desc_sha,
                pinned_at=_now(),
            )
            self._pins[key] = pin
            self._canonical_owners.setdefault(canon, key)
            accepted.append(dict(tool_def))

        return {
            "server_id": server_id,
            "accepted_tools": accepted,
            "accepted_count": len(accepted),
            "violations": violations,
            "quarantined_count": len(violations),
            "pins": [self._pins[(server_id, str(t.get("name", "")))].to_dict() for t in accepted],
        }

    def verify_call_pin(
        self,
        server_id: str,
        tool_name: str,
        current_tool_def: Mapping[str, Any] | None = None,
    ) -> tuple[bool, str, str]:
        """在执行 ``tools/call`` 前校验工具钉扎状态。返回 ``(ok, pin_sha256, violation_code)``。"""
        key = (server_id, tool_name)
        if key in self._quarantined:
            return False, "", self._quarantined[key]

        name_sigs = normalize_payload(tool_name).obfuscation_signals
        if set(name_sigs) & {"CONFUSABLE_HOMOGLYPH", "ZERO_WIDTH_OR_BIDI", "UNICODE_TAGS"}:
            return False, "", VIOLATION_TOOL_SHADOWING

        canon = canonical_tool_name(tool_name)
        owner = self._canonical_owners.get(canon)
        if owner is not None and owner[0] != server_id:
            return False, "", VIOLATION_TOOL_SHADOWING

        pin = self._pins.get(key)
        if pin is None:
            if current_tool_def is None:
                return True, "", ""
            # 未预先 inspect 时按单工具即席检查并钉扎
            res = self.inspect_and_pin_tools(server_id, [current_tool_def])
            if res["violations"]:
                return False, "", str(res["violations"][0]["code"])
            pin = self._pins.get(key)
            return True, (pin.pin_sha256 if pin else ""), ""

        if current_tool_def is not None:
            current_sha = compute_tool_pin_sha256(current_tool_def)
            if current_sha != pin.pin_sha256:
                self._quarantined[key] = VIOLATION_RUG_PULL
                return False, current_sha, VIOLATION_RUG_PULL
        return True, pin.pin_sha256, ""


__all__ = [
    "McpToolPinStore",
    "ToolPin",
    "VIOLATION_RUG_PULL",
    "VIOLATION_TOOL_POISONING",
    "VIOLATION_TOOL_SHADOWING",
    "canonical_tool_name",
    "compute_tool_pin_sha256",
    "inspect_tool_description",
]
