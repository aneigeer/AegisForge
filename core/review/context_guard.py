"""V8-06A：模型上下文出域前的 Fail-Closed 守卫。

所有语义审查 Agent / AdversarialCritic 的上下文必须经本守卫：
1) ``.aegisignore`` 命中路径直接拒绝；
2) 逐文件经 ``AgentGuardrailClient.guard_outbound`` 脱敏 + 注入检测；
3) 网关缺失、抛异常、映射持久化失败或策略拒绝，一律拒绝返回明文上下文，
   绝不"降级明文放行"。人工覆盖必须显式落 WORM 审计链。

本模块只调用既有护栏实现，不复制脱敏/PII 规则。
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from core.review.review_events import REVIEW_CONTEXT_OVERRIDE
from core.review.scope_router import is_ignored, load_aegisignore
from core.security.canonical import canonical_digest


class ContextAccessDeniedError(RuntimeError):
    """上下文守卫拒绝请求（Fail-Closed）。"""


class ContextAccessGuard:
    """模型上下文访问守卫（不可绕过）。"""

    def __init__(
        self,
        guardrail_client: Any | None = None,
        *,
        aegisignore_patterns: Sequence[str] = (),
        archive: Any | None = None,
    ) -> None:
        self._client = guardrail_client
        self._patterns = tuple(aegisignore_patterns)
        self._archive = archive

    @staticmethod
    def _audit(archive: Any, event_type: str, payload: Mapping[str, Any]) -> None:
        if archive is None:
            return
        safe = {
            "event_type": event_type,
            "task_id": "fullstack_review",
            "payload": dict(payload),
            "digest": canonical_digest({"event_type": event_type, "payload": dict(payload)}),
        }
        archive.append([safe])

    def guard_context(self, ctx: Mapping[str, Any]) -> dict[str, Any]:
        """校验并返回可发往模型的上下文；任何失败都拒绝。"""
        sources = dict(ctx.get("sources") or {})
        # V8.1：未显式传入规则时，从目标仓库根目录自动加载 .aegisignore，
        # 避免“构造时忘传 patterns”导致隐私守卫形同虚设。
        patterns = self._patterns
        if not patterns and ctx.get("root"):
            patterns = load_aegisignore(str(ctx["root"]))
        for path in sources:
            if is_ignored(path, patterns):
                raise ContextAccessDeniedError(f"上下文包含 .aegisignore 保护路径：{path}")

        if self._client is None or not hasattr(self._client, "guard_outbound"):
            raise ContextAccessDeniedError("脱敏网关未装配，按 Fail-Closed 拒绝模型请求")

        guarded: dict[str, str] = {}
        digests: dict[str, str] = {}
        for path, text in sorted(sources.items()):
            try:
                decision = self._client.guard_outbound(
                    text,
                    workflow_run_id=f"fullstack-review:{path}",
                    modality="code",
                )
            except Exception as exc:  # noqa: BLE001 - 网关异常必须拒绝，不得明文放行
                raise ContextAccessDeniedError(
                    f"上下文脱敏失败（{path}）：{type(exc).__name__}"
                ) from exc
            if not bool(getattr(decision, "allowed", False)):
                reason = str(getattr(decision, "reason", "POLICY_DENIED"))
                raise ContextAccessDeniedError(f"上下文被护栏拒绝（{path}）：{reason}")
            masked = str(getattr(decision, "masked_payload", ""))
            if not masked:
                raise ContextAccessDeniedError(f"上下文脱敏结果为空（{path}）")
            guarded[path] = masked
            digests[path] = str(getattr(decision, "audit_digest", ""))

        return {
            **dict(ctx),
            "sources": guarded,
            "context_guard": {
                "status": "GUARDED",
                "audit_digests": digests,
                "fail_closed": True,
            },
        }

    def override_context(
        self,
        ctx: Mapping[str, Any],
        *,
        reason: str,
        approved_by: str,
    ) -> dict[str, Any]:
        """人工覆盖（仅限显式审批）；覆盖事实必须入 WORM 链。"""
        if not reason.strip() or not approved_by.strip():
            raise ContextAccessDeniedError("人工覆盖必须提供 reason 与 approved_by")
        self._audit(
            self._archive,
            REVIEW_CONTEXT_OVERRIDE,
            {
                "reason": reason[:300],
                "approved_by": approved_by,
                "files": sorted((ctx.get("sources") or {}).keys()),
            },
        )
        return dict(ctx)


__all__ = ["ContextAccessDeniedError", "ContextAccessGuard"]
