"""V8-04B：证据优先的 Finding Reconciler。

只接受结构化 :class:`ProbeFinding`；自由形式模型文本永远不能直接成为裁决。
去重按 (domain, rule_id, location)，置信度由必填证据字段完整度确定性计算。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from core.plugins.contracts import ProbeFinding

REVIEW_COMPLETE = "COMPLETE"
REVIEW_INCOMPLETE = "INCOMPLETE_REVIEW"


@dataclass(frozen=True)
class SubReviewerFailure:
    """一个子审查器的结构化失败（绝不静默吞掉）。"""

    domain: str
    error_category: str
    retryable: bool
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "error_category": self.error_category,
            "retryable": self.retryable,
            "message": self.message[:300],
        }


@dataclass(frozen=True)
class FinalReviewVerdict:
    """审查最终裁决（确定性、可审计）。"""

    verdict: str
    review_completeness: str
    findings: tuple[ProbeFinding, ...]
    confidence: float
    failed_domains: tuple[str, ...] = ()
    refuted_finding_ids: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def blocking(self) -> bool:
        return self.verdict == "BLOCK"

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "review_completeness": self.review_completeness,
            "blocking": self.blocking,
            "findings": [item.public_view() for item in self.findings],
            "finding_count": len(self.findings),
            "confidence": self.confidence,
            "failed_domains": list(self.failed_domains),
            "refuted_finding_ids": list(self.refuted_finding_ids),
            "metadata": dict(self.metadata),
        }


def _evidence_score(item: ProbeFinding) -> float:
    checks = (
        bool(item.location),
        bool(item.evidence.strip()),
        bool(item.rule_id),
        bool(item.remediation_hint.strip()),
        bool(item.cwe_ids) or bool(item.owasp_category),
        item.base_cvss > 0,
    )
    return 0.5 + 0.5 * (sum(checks) / len(checks))


class FindingReconciler:
    """合并确定性与语义发现，校验证据并合成最终 Verdict。"""

    def reconcile(
        self,
        findings: Iterable[ProbeFinding],
        *,
        semantic_findings: Iterable[ProbeFinding] = (),
        sub_reviewer_failures: Sequence[SubReviewerFailure] = (),
        refuted_finding_ids: Iterable[str] = (),
        strict_completeness: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> FinalReviewVerdict:
        refuted = set(refuted_finding_ids)
        merged: dict[tuple[str, str, str], ProbeFinding] = {}
        for item in list(findings) + list(semantic_findings):
            if item.finding_id in refuted:
                continue
            key = (item.domain, item.rule_id, item.location)
            existing = merged.get(key)
            if existing is None or _evidence_score(item) > _evidence_score(existing):
                merged[key] = item
        ordered = tuple(
            sorted(
                merged.values(),
                key=lambda item: (-item.base_cvss, item.domain, item.rule_id, item.location),
            )
        )
        confidence = round(sum(_evidence_score(item) for item in ordered) / len(ordered), 4) if ordered else 1.0
        failed_domains = tuple(sorted({item.domain for item in sub_reviewer_failures}))
        completeness = REVIEW_INCOMPLETE if failed_domains else REVIEW_COMPLETE
        blocking_findings = any(item.base_cvss >= 7.0 for item in ordered)
        incomplete_blocks = strict_completeness and bool(failed_domains)
        verdict = (
            "BLOCK"
            if blocking_findings or incomplete_blocks
            else ("INCOMPLETE_REVIEW" if failed_domains else "PASS")
        )
        return FinalReviewVerdict(
            verdict=verdict,
            review_completeness=completeness,
            findings=ordered,
            confidence=confidence,
            failed_domains=failed_domains,
            refuted_finding_ids=tuple(sorted(refuted)),
            metadata=dict(metadata or {}),
        )


__all__ = [
    "FindingReconciler",
    "FinalReviewVerdict",
    "REVIEW_COMPLETE",
    "REVIEW_INCOMPLETE",
    "SubReviewerFailure",
]
