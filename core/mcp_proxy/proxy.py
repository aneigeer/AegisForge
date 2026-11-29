"""V6.0 P1-1：四合一 MCP 安全代理网关（``core.mcp_proxy.proxy``）。

把 AegisForge 独有的隐私脱敏、WORM 审计与审批门控，与业界 MCP 供给链防御融合为一体：

1. **防投毒与供给链攻击**：Tool SHA-256 钉扎（防 Rug-Pull）、跨 Server 同形字 Tool Shadowing 检测、
   工具描述隐写与投毒扫描（:mod:`core.mcp_proxy.pinning`）；
2. **防越权与参数污点**：三层防御栈（Normalizer + SessionProvenanceLedger 污点 + P0/P1 HITL 拦截 + 别名冲突）；
3. **出入站双向可逆脱敏**：对出站可选字符串参数与所有工具返回结果执行 ``AgentGuardrailClient`` /
   ``MultimodalPrivacyGateway`` 脱敏（PII 永久掩码，且返回值自动标记 ``UNTRUSTED_TOOL_OUTPUT``）；
4. **不可篡改审计与可验签回执**：每次决策追加 WORM 审计事件，并签发离线可验签的 HMAC-SHA256 :class:`DecisionReceipt`。
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from core.guardrails import AgentGuardrailClient
from core.guardrails.gateway import ACTION_ALLOWED, ACTION_BLOCKED, ACTION_HITL_REQUIRED
from core.mcp_proxy.pinning import McpToolPinStore
from core.mcp_proxy.receipts import DecisionReceipt, sign_receipt
from core.orchestrator.tool_client import DEFAULT_ALIAS_GROUPS, sanitize_for_audit
from core.platform.ten_modules import AuditEcosystemExporter, RbacRole


def _canonical_sha256(payload: Any) -> str:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _latest_worm_hash(audit: AuditEcosystemExporter) -> str:
    if not audit.entries:
        return ""
    last = audit.entries[-1]
    return str(last.get("worm_hash", "")) if isinstance(last, Mapping) else str(getattr(last, "worm_hash", ""))


class McpSecurityProxy:
    """面向任意 MCP Server 的四合一安全代理。"""

    def __init__(
        self,
        *,
        guardrail: AgentGuardrailClient | None = None,
        pin_store: McpToolPinStore | None = None,
        receipt_key: bytes | str | None = None,
        audit: AuditEcosystemExporter | None = None,
    ) -> None:
        self.guardrail = guardrail or AgentGuardrailClient()
        self.pin_store = pin_store or McpToolPinStore()
        self.audit = audit or AuditEcosystemExporter()
        self._receipt_key: bytes = (
            receipt_key
            if isinstance(receipt_key, bytes)
            else (receipt_key.encode("utf-8") if isinstance(receipt_key, str) else os.urandom(32))
        )

    @property
    def receipt_key(self) -> bytes:
        return self._receipt_key

    # -- 工具清单审查与钉扎 ---------------------------------------------
    def register_server_tools(
        self,
        server_id: str,
        tools: Sequence[Mapping[str, Any]],
        *,
        workflow_run_id: str = "mcp-register",
    ) -> dict[str, Any]:
        """审查 ``tools/list`` 返回，放行合法工具并隔离 Rug-Pull / Shadowing / Poisoning。"""
        inspection = self.pin_store.inspect_and_pin_tools(server_id, tools)
        for violation in inspection["violations"]:
            self.audit.append_worm_event(
                str(violation["code"]),
                RbacRole.SEC.value,
                {
                    "workflow_run_id": workflow_run_id,
                    "server_id": server_id,
                    "tool_name": violation.get("tool_name", ""),
                    "reason": violation.get("reason", ""),
                },
            )
        if inspection["accepted_count"]:
            self.audit.append_worm_event(
                "MCP_TOOLS_PINNED",
                RbacRole.SEC.value,
                {
                    "workflow_run_id": workflow_run_id,
                    "server_id": server_id,
                    "count": inspection["accepted_count"],
                },
            )
        receipt = sign_receipt(
            server_id=server_id,
            tool_name="tools/list",
            action=ACTION_ALLOWED if not inspection["violations"] else ACTION_BLOCKED,
            reason=(
                "ALL_TOOLS_PINNED"
                if not inspection["violations"]
                else ",".join(sorted({str(v["code"]) for v in inspection["violations"]}))
            ),
            allowed=not inspection["violations"],
            tool_pin_sha256=_canonical_sha256(inspection["pins"]),
            args_sha256=_canonical_sha256([str(t.get("name", "")) for t in tools]),
            audit_digest=_latest_worm_hash(self.audit),
            secret_key=self._receipt_key,
        )
        return {**inspection, "receipt": receipt.to_dict()}

    # -- 工具调用代理 ---------------------------------------------------
    def proxy_call(
        self,
        server_id: str,
        tool_name: str,
        arguments: Mapping[str, Any] | None,
        upstream_fn: Callable[[dict[str, Any]], Any],
        *,
        workflow_run_id: str,
        risk_tier: str = "P2",
        sink_kind: str = "",
        hitl_approved: bool = False,
        current_tool_def: Mapping[str, Any] | None = None,
        mask_outbound_args: bool = False,
    ) -> dict[str, Any]:
        """执行一次完整的 MCP 代理调用：钉扎校验 -> 参数规范化 -> 护栏/污点/HITL -> 脱敏 -> 回执。"""
        raw_args = dict(arguments or {})
        args_sha = _canonical_sha256(raw_args)
        masked_audit_args = sanitize_for_audit(raw_args)

        # 1. 供给链与钉扎检查
        pin_ok, pin_sha, violation = self.pin_store.verify_call_pin(
            server_id,
            tool_name,
            current_tool_def=current_tool_def,
        )
        if not pin_ok:
            return self._reject(
                server_id=server_id,
                tool_name=tool_name,
                action=ACTION_BLOCKED,
                reason=violation,
                requires_hitl=True,
                pin_sha=pin_sha,
                args_sha=args_sha,
                workflow_run_id=workflow_run_id,
                masked_args=masked_audit_args,
            )

        # 2. 参数别名冲突与路径穿越检查
        alias_problem = self._check_alias_and_path(raw_args)
        if alias_problem:
            return self._reject(
                server_id=server_id,
                tool_name=tool_name,
                action=ACTION_BLOCKED,
                reason=alias_problem,
                requires_hitl=False,
                pin_sha=pin_sha,
                args_sha=args_sha,
                workflow_run_id=workflow_run_id,
                masked_args=masked_audit_args,
            )

        # 3. 护栏策略 + 参数污点 + HITL 门控
        decision = self.guardrail.guard_tool_execution(
            tool_name,
            raw_args,
            risk_tier=risk_tier,
            hitl_approved=hitl_approved,
            workflow_run_id=workflow_run_id,
            sink_kind=sink_kind,
        )
        if not decision.allowed:
            return self._reject(
                server_id=server_id,
                tool_name=tool_name,
                action=decision.action,
                reason=decision.reason,
                requires_hitl=decision.requires_hitl,
                pin_sha=pin_sha,
                args_sha=args_sha,
                workflow_run_id=workflow_run_id,
                masked_args=masked_audit_args,
                findings=list(decision.findings),
            )

        # 4. 可选出站参数脱敏后转发给上游 MCP Server
        forwarded_args = dict(raw_args)
        if mask_outbound_args:
            for k, v in list(forwarded_args.items()):
                if isinstance(v, str) and v:
                    out_dec = self.guardrail.guard_outbound(
                        v,
                        workflow_run_id=f"{workflow_run_id}:arg:{k}",
                    )
                    forwarded_args[k] = out_dec.masked_payload

        upstream_result = upstream_fn(forwarded_args)

        # 5. 对上游工具返回值做防泄漏脱敏并自动打标 UNTRUSTED_TOOL_OUTPUT 进入污点账本
        result_decision = self.guardrail.guard_tool_result(
            tool_name,
            upstream_result,
            workflow_run_id=workflow_run_id,
        )

        self.audit.append_worm_event(
            "MCP_PROXY_CALL_ALLOWED",
            RbacRole.SEC.value,
            {
                "workflow_run_id": workflow_run_id,
                "server_id": server_id,
                "tool_name": tool_name,
                "pin_sha256": pin_sha,
                "args": masked_audit_args,
            },
        )
        audit_digest = _latest_worm_hash(self.audit) or result_decision.audit_digest
        receipt = sign_receipt(
            server_id=server_id,
            tool_name=tool_name,
            action=ACTION_ALLOWED,
            reason=decision.reason,
            allowed=True,
            tool_pin_sha256=pin_sha,
            args_sha256=args_sha,
            audit_digest=audit_digest,
            secret_key=self._receipt_key,
        )
        return {
            "allowed": True,
            "action": ACTION_ALLOWED,
            "reason": decision.reason,
            "raw_result": upstream_result,
            "masked_result": result_decision.masked_payload,
            "result_blocked": not result_decision.allowed,
            "receipt": receipt.to_dict(),
            "worm_integrity_ok": self.audit.verify_integrity(),
        }

    # -- JSON-RPC 2.0 行拦截器 -----------------------------------------
    def handle_jsonrpc_line(
        self,
        server_id: str,
        line: str,
        upstream_line_handler: Callable[[str], str | None],
        *,
        workflow_run_id: str = "mcp-stdio",
    ) -> str | None:
        """拦截单行 stdio JSON-RPC 请求（保护 ``tools/list`` 与 ``tools/call``）。"""
        if not line.strip():
            return None
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            return upstream_line_handler(line)
        if not isinstance(req, dict):
            return upstream_line_handler(line)

        method = str(req.get("method", ""))
        req_id = req.get("id")
        if method == "tools/list":
            raw_resp = upstream_line_handler(line)
            if not raw_resp:
                return raw_resp
            resp = json.loads(raw_resp)
            tools = ((resp.get("result") or {}).get("tools")) or []
            if isinstance(tools, list):
                inspected = self.register_server_tools(server_id, tools, workflow_run_id=workflow_run_id)
                resp.setdefault("result", {})["tools"] = inspected["accepted_tools"]
                if inspected["violations"]:
                    resp["result"]["_aegisforge_quarantined"] = inspected["violations"]
                resp["result"]["_aegisforge_receipt"] = inspected["receipt"]
            return json.dumps(resp, ensure_ascii=False)

        if method == "tools/call":
            params = req.get("params") or {}
            tool_name = str(params.get("name", ""))
            arguments = params.get("arguments") or {}

            def _forward(_args: dict[str, Any]) -> Any:
                raw_resp = upstream_line_handler(line)
                if not raw_resp:
                    return {}
                parsed = json.loads(raw_resp)
                return parsed.get("result", parsed)

            outcome = self.proxy_call(
                server_id,
                tool_name,
                arguments if isinstance(arguments, Mapping) else {},
                _forward,
                workflow_run_id=workflow_run_id,
            )
            if not outcome["allowed"]:
                blocked_resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": outcome["reason"],
                        "data": {"receipt": outcome["receipt"]},
                    },
                }
                return json.dumps(blocked_resp, ensure_ascii=False)
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": outcome["masked_result"]}],
                    "isError": bool(outcome["result_blocked"]),
                    "_aegisforge_receipt": outcome["receipt"],
                },
            }
            return json.dumps(resp, ensure_ascii=False)

        return upstream_line_handler(line)

    # -- 内部 ----------------------------------------------------------
    def _reject(
        self,
        *,
        server_id: str,
        tool_name: str,
        action: str,
        reason: str,
        requires_hitl: bool,
        pin_sha: str,
        args_sha: str,
        workflow_run_id: str,
        masked_args: dict[str, Any],
        findings: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self.audit.append_worm_event(
            "MCP_PROXY_CALL_BLOCKED",
            RbacRole.SEC.value,
            {
                "workflow_run_id": workflow_run_id,
                "server_id": server_id,
                "tool_name": tool_name,
                "action": action,
                "reason": reason,
                "args": masked_args,
            },
        )
        audit_digest = _latest_worm_hash(self.audit)
        receipt = sign_receipt(
            server_id=server_id,
            tool_name=tool_name,
            action=action,
            reason=reason,
            allowed=False,
            tool_pin_sha256=pin_sha,
            args_sha256=args_sha,
            audit_digest=audit_digest,
            secret_key=self._receipt_key,
        )
        return {
            "allowed": False,
            "action": action,
            "reason": reason,
            "requires_hitl": requires_hitl,
            "findings": list(findings or []),
            "masked_result": "",
            "receipt": receipt.to_dict(),
            "worm_integrity_ok": self.audit.verify_integrity(),
        }

    @staticmethod
    def _check_alias_and_path(params: Mapping[str, Any]) -> str:
        for group in DEFAULT_ALIAS_GROUPS:
            present = [k for k in group if k in params and params[k] not in (None, "")]
            if len(present) >= 2:
                vals = {str(params[k]).strip() for k in present}
                if len(vals) > 1:
                    return f"PARAMETER_ALIAS_CONFLICT:{present}"
        for k in ("path", "file_path", "target_path", "filepath"):
            val = params.get(k)
            if isinstance(val, str):
                if "\x00" in val:
                    return f"PATH_INVALID:{k}"
                norm_p = posixpath.normpath(val.replace("\\", "/"))
                if ".." in [p for p in norm_p.split("/") if p]:
                    return f"PATH_ESCAPE_DENIED:{k}"
        return ""


__all__ = ["McpSecurityProxy"]
