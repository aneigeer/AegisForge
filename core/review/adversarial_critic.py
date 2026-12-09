"""V8-04B：P0/P1 对抗性证伪层（P2/P3 默认跳过以控延迟）。

先跑确定性反证：死代码、测试夹具、已净化/上层鉴权、受控降级分支。
可选 LLM 适配器只用于**尝试构造反例**，返回结构必须是 ``{"refuted": bool, "reason": str}``；
其文本永远不会直接成为 Verdict。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Sequence

from core.plugins.contracts import ProbeFinding

REFUTED_TAG = "REFUTED_BY_ADVERSARIAL"


@dataclass(frozen=True)
class RefutationRecord:
    finding_id: str
    refuted: bool
    reason: str
    method: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "refuted": self.refuted,
            "reason": self.reason[:300],
            "method": self.method,
        }


class AdversarialCritic:
    """对高危拟阻断发现执行反证；低危直接跳过。"""

    def __init__(self, llm_adapter: Callable[[str], Any] | None = None) -> None:
        self._llm_adapter = llm_adapter

    def refute(
        self,
        findings: Iterable[ProbeFinding],
        *,
        context: Mapping[str, Any] | None = None,
    ) -> tuple[tuple[str, ...], tuple[RefutationRecord, ...]]:
        facts = dict(context or {})
        dead_code = {str(item) for item in facts.get("dead_code", ())}
        test_files = {str(item) for item in facts.get("test_files", ())}
        auth_context = {str(item) for item in facts.get("auth_context", ())}
        sanitized_paths = {str(item) for item in facts.get("sanitized_paths", ())}
        refuted: list[str] = []
        records: list[RefutationRecord] = []

        for finding in findings:
            if finding.base_cvss < 7.0:  # P2/P3 跳过
                continue
            path = finding.location.replace("file://", "").split("#")[0]
            reason = ""
            method = "deterministic"
            if any(path.endswith(suffix) or f"/{token}/" in f"/{path}" for suffix in (".test.ts", ".spec.ts") for token in test_files):
                reason = "TEST_FIXTURE"
            elif any(symbol in finding.evidence for symbol in dead_code if symbol):
                reason = "UNREACHABLE_DEAD_CODE"
            elif path in sanitized_paths or "sanitized" in finding.evidence.lower():
                reason = "UPSTREAM_SANITIZED"
            elif auth_context & {"permission_check", "principal_dependency"} and "auth" in finding.category.lower():
                reason = "UPSTREAM_AUTH_PRESENT"
            elif "degraded" in finding.evidence.lower() and "controlled" in finding.evidence.lower():
                reason = "CONTROLLED_DEGRADATION"

            if not reason and self._llm_adapter is not None:
                prompt = (
                    "构造能推翻该高危发现的反例，只返回 JSON {refuted, reason}；"
                    f"rule={finding.rule_id} location={finding.location} evidence={finding.evidence[:200]}"
                )
                try:
                    answer = self._llm_adapter(prompt)
                except Exception:  # noqa: BLE001 - 证伪层失败不能伪装成"已证伪"
                    answer = None
                if isinstance(answer, Mapping) and bool(answer.get("refuted")):
                    reason = f"LLM_COUNTEREXAMPLE:{str(answer.get('reason', ''))[:160]}"
                    method = "llm_counterexample"

            is_refuted = bool(reason)
            if is_refuted:
                refuted.append(finding.finding_id)
            records.append(
                RefutationRecord(
                    finding_id=finding.finding_id,
                    refuted=is_refuted,
                    reason=reason or "NO_COUNTEREXAMPLE",
                    method=method,
                )
            )
        return tuple(dict.fromkeys(refuted)), tuple(records)


__all__ = ["REFUTED_TAG", "AdversarialCritic", "RefutationRecord"]
