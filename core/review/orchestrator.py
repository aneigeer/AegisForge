"""V8-04A/D：五段式全栈代码审查 Harness 与失败分类。

严格序列：
1) 预处理（.aegisignore / Trojan Source / 生成文件过滤 / 迁移豁免）
2) 确定性扫描（各激活域专属规则集，AST/CFG/污点/前端/契约/迁移门禁）
3) 上下文构建（调用图影响半径 + 威胁模型 + 脱敏上下文，作为模型层唯一输入）
4) 多审查器并发语义审查（仅见本域规则集与上下文）
5) Reconciler 合成 + 对抗证伪 + 完整性裁决

任一子审查器失败都收集为 :class:`SubReviewerFailure`；绝不 continue 后把整次
PR 标成 PASS。既有 ``SecOpsOrchestrator`` 运维图零改动。
"""

from __future__ import annotations

import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from core.plugins.appsec.multilang import MultiLangAnalyzer
from core.plugins.appsec.plugin import AppSecPlugin
from core.plugins.contracts import DOMAIN_APPSEC, DOMAIN_K8S, ProbeFinding, TargetAsset
from core.plugins.k8s.plugin import K8sPlugin
from core.review.adversarial_critic import AdversarialCritic
from core.review.bundle_budget import evaluate_bundle_budget
from core.review.contract_checker import ContractDriftChecker
from core.review.frontend_reviewer import review_frontend
from core.review.migration_gate import evaluate_migration_gate
from core.review.reconciler import (
    REVIEW_INCOMPLETE,
    FindingReconciler,
    FinalReviewVerdict,
    SubReviewerFailure,
)
from core.review.review_events import (
    ADVERSARIAL_REFUTATION,
    MIGRATION_GATE_EVALUATED,
    REVIEW_VERDICT_RECORDED,
    SCOPE_ROUTING_DECISION,
)
from core.review.scope_router import (
    DOMAIN_REVIEWERS,
    REVIEW_DOMAIN_BACKEND,
    REVIEW_DOMAIN_CONTRACT,
    REVIEW_DOMAIN_DB_MIGRATION,
    REVIEW_DOMAIN_FRONTEND,
    REVIEW_DOMAIN_IAC,
    route_scope,
)
from core.scanners.attack_surface import CallGraphBuilder, build_threat_model
from core.security.canonical import canonical_digest

SemanticReviewer = Callable[[Mapping[str, Any]], Iterable[ProbeFinding]]


def _json_safe(value: Any) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, str) or isinstance(value, int):
        return value
    if isinstance(value, float):
        # canonical_json 明确拒绝浮点数：统一转十进制字符串，避免审计摘要失败。
        return f"{value:.6f}"
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return str(value)


def _archive_event(archive: Any, event_type: str, payload: Mapping[str, Any]) -> None:
    """把不可篡改事件写入审计归档端口（只含摘要/计数，不含源码原文）。"""
    if archive is None:
        return
    safe = _json_safe(payload)
    record = {
        "event_type": event_type,
        "task_id": "fullstack_review",
        "payload": safe,
        "digest": canonical_digest({"event_type": event_type, "payload": safe}),
    }
    archive.append([record])


class FullStackReviewHarness:
    """全栈代码审查五段式编排器（纯标准库，可离线运行）。"""

    def __init__(
        self,
        reviewers: Mapping[str, SemanticReviewer] | None = None,
        *,
        shadow_mode: bool = False,
        strict_completeness: bool = True,
        max_workers: int = 4,
        archive: Any | None = None,
        context_guard: Any | None = None,
        adversarial_critic: AdversarialCritic | None = None,
    ) -> None:
        self._reviewers = dict(reviewers or {})
        self._shadow_mode = bool(shadow_mode)
        self._strict = bool(strict_completeness)
        self._max_workers = max(1, int(max_workers))
        self._archive = archive
        self._context_guard = context_guard
        self._critic = adversarial_critic or AdversarialCritic()

    # ---- 阶段 2：确定性扫描 -------------------------------------------
    @staticmethod
    def _backend_scan(ctx: Mapping[str, Any]) -> list[ProbeFinding]:
        sources = dict(ctx["sources"])
        findings: list[ProbeFinding] = []
        plugin = AppSecPlugin()
        backend_sources = {
            path: text
            for path, text in sorted(sources.items())
            if ctx["decision"].file_domains.get(path) == REVIEW_DOMAIN_BACKEND
        }
        if backend_sources:
            plugin.set_sources("review-backend", backend_sources)
            asset = TargetAsset(asset_id="review-backend", domain=DOMAIN_APPSEC, engine="python")
            findings.extend(plugin.probe().collect(asset).findings)
        analyzer = MultiLangAnalyzer()
        for path, text in sorted(sources.items()):
            if Path(path).suffix.lower() in {".ts", ".tsx", ".js", ".jsx", ".go", ".java"}:
                findings.extend(analyzer.analyze(path, text))

        # V8-02D：影响半径写入 tags（报告/审计可读，零源码原文）。
        # V8.1：仅增量模式（有明确变更文件）才计算影响半径；全仓模式没有“变更”
        # 语义，逐文件输出只会制造噪音。且按文件聚合为单条发现。
        if not ctx.get("incremental"):
            return findings
        graph: CallGraphBuilder = ctx["call_graph"]
        changed = [path for path in ctx["decision"].file_domains if path in sources]
        radii = graph.impact_radius(changed)
        by_path: dict[str, list[Any]] = {}
        for radius in radii:
            by_path.setdefault(radius.path, []).append(radius)
        for path, items in sorted(by_path.items()):
            symbols = sorted({item.changed_symbol for item in items})
            callers = sorted({caller for item in items for caller in item.callers})
            entries = sorted({entry for item in items for entry in item.entry_points})
            findings.append(
                ProbeFinding(
                    finding_id=f"IMPACT-{path.replace('/', '-')}",
                    asset_id="review-backend",
                    domain=REVIEW_DOMAIN_BACKEND,
                    category="CALL_GRAPH_IMPACT",
                    rule_id="APP-IMPACT-01",
                    title=f"{path} 变更影响半径（{len(symbols)} 个符号）",
                    evidence=(
                        f"symbols={','.join(symbols[:12])}; "
                        f"callers={','.join(callers[:12]) or 'none'}"
                    ),
                    base_cvss=4.0,
                    location=f"file://{path}#L1",
                    tags=("impact", *callers, *entries),
                )
            )
        return findings

    @staticmethod
    def _frontend_scan(ctx: Mapping[str, Any]) -> list[ProbeFinding]:
        sources = dict(ctx["sources"])
        findings: list[ProbeFinding] = []
        for path, text in sorted(sources.items()):
            if ctx["decision"].file_domains.get(path) == REVIEW_DOMAIN_FRONTEND:
                findings.extend(review_frontend(path, text))
        stats = ctx.get("bundle_stats")
        if stats:
            base, head = stats.get("base"), stats.get("head")
            if base is not None and head is not None:
                findings.extend(
                    evaluate_bundle_budget(
                        base,
                        head,
                        route_map=dict(stats.get("route_map") or {}),
                        sources=dict(stats.get("sources") or {}),
                    )
                )
        return findings

    @staticmethod
    def _contract_scan(ctx: Mapping[str, Any]) -> list[ProbeFinding]:
        sources = dict(ctx["sources"])
        specs = dict(ctx.get("contract_specs") or {})
        if not specs:
            specs = {
                path: text
                for path, text in sources.items()
                if ctx["decision"].file_domains.get(path) == REVIEW_DOMAIN_CONTRACT
            }
        consumers = {
            path: text
            for path, text in sources.items()
            if ctx["decision"].file_domains.get(path) in {REVIEW_DOMAIN_FRONTEND, REVIEW_DOMAIN_BACKEND}
        }
        return ContractDriftChecker(specs).review(consumers)

    @staticmethod
    def _iac_scan(ctx: Mapping[str, Any]) -> list[ProbeFinding]:
        manifests = [
            {"path": path, "text": text}
            for path, text in sorted(ctx["sources"].items())
            if ctx["decision"].file_domains.get(path) == REVIEW_DOMAIN_IAC
            and "apiVersion:" in text and "kind:" in text
        ]
        if not manifests:
            return []
        plugin = K8sPlugin()
        plugin.set_manifests(
            "review-iac", manifests, has_network_policy=any("kind: NetworkPolicy" in m["text"] for m in manifests)
        )
        asset = TargetAsset(asset_id="review-iac", domain=DOMAIN_K8S, engine="kubernetes")
        return list(plugin.probe().collect(asset).findings)

    @staticmethod
    def _migration_scan(ctx: Mapping[str, Any]) -> list[ProbeFinding]:
        sources = dict(ctx["sources"])
        paths = list(ctx["decision"].migration_files)
        findings, decisions = evaluate_migration_gate(paths, sources, meta=ctx.get("migration_meta"))
        _archive_event(ctx.get("archive"), MIGRATION_GATE_EVALUATED, {"decisions": decisions})
        return findings

    _DETERMINISTIC: dict[str, Callable[[Mapping[str, Any]], list[ProbeFinding]]] = {
        REVIEW_DOMAIN_BACKEND: _backend_scan,
        REVIEW_DOMAIN_FRONTEND: _frontend_scan,
        REVIEW_DOMAIN_CONTRACT: _contract_scan,
        REVIEW_DOMAIN_IAC: _iac_scan,
        REVIEW_DOMAIN_DB_MIGRATION: _migration_scan,
    }

    # ---- 主流程 --------------------------------------------------------
    def review(
        self,
        root: str | Path,
        *,
        changed_files: Sequence[str] | None = None,
        contract_specs: Mapping[str, str] | None = None,
        migration_meta: Any | None = None,
        bundle_stats: Mapping[str, Any] | None = None,
    ) -> FinalReviewVerdict:
        started = time.monotonic()
        repo_root = Path(root)

        # 阶段 1：预处理（路由决策本身在造数/读取前应用 .aegisignore）
        decision, sources = route_scope(repo_root, changed_files=changed_files)
        _archive_event(self._archive, SCOPE_ROUTING_DECISION, decision.to_dict())

        ctx: dict[str, Any] = {
            "root": str(repo_root),
            "sources": sources,
            "decision": decision,
            "incremental": changed_files is not None,
            "contract_specs": contract_specs or {},
            "migration_meta": migration_meta,
            "bundle_stats": bundle_stats or {},
            "archive": self._archive,
            "call_graph": CallGraphBuilder(sources),
            "threat_model": build_threat_model(
                "review", sources,
                dockerfiles={p: t for p, t in sources.items() if p.lower().endswith("dockerfile")},
            ),
        }
        active_domains = sorted(set(decision.file_domains.values()))

        # 阶段 2：确定性扫描（必须在任何模型上下文/语义判断之前完成）
        deterministic: list[ProbeFinding] = []
        scan_failures: list[SubReviewerFailure] = []
        for domain in active_domains:
            scanner = self._DETERMINISTIC.get(domain)
            if scanner is None:
                scan_failures.append(
                    SubReviewerFailure(
                        domain=domain,
                        error_category="ScannerNotImplemented",
                        retryable=False,
                        message="该域没有可用的确定性扫描器",
                    )
                )
                continue
            try:
                deterministic.extend(scanner(ctx))
            except Exception as exc:  # noqa: BLE001 - 确定性扫描失败也必须入账
                # V8.1：扫描失败既留发现证据，也计入 completeness，绝不静默放行。
                scan_failures.append(
                    SubReviewerFailure(
                        domain=domain,
                        error_category=type(exc).__name__,
                        retryable=type(exc).__name__ in {"TimeoutError", "OSError"},
                        message=str(exc)[:300],
                    )
                )
                deterministic.append(
                    ProbeFinding(
                        finding_id=f"SCAN-FAIL-{domain}",
                        asset_id="review",
                        domain=domain,
                        category="SCAN_FAILURE",
                        rule_id="REVIEW-SCAN-01",
                        title=f"{domain} 确定性扫描失败",
                        evidence=type(exc).__name__,
                        base_cvss=5.0,
                        location="review://deterministic",
                        tags=("scan_failure",),
                    )
                )

        # 阶段 3：上下文构建（脱敏网关 Fail-Closed，作为模型层唯一输入）
        if self._context_guard is not None:
            try:
                guarded = self._context_guard.guard_context(ctx)
                if isinstance(guarded, Mapping):
                    ctx.update(dict(guarded))
            except Exception as exc:  # noqa: BLE001 - Fail-Closed：上下文失败必须显式失败
                return FindingReconciler().reconcile(
                    deterministic,
                    sub_reviewer_failures=(
                        *scan_failures,
                        SubReviewerFailure("context", type(exc).__name__, False, str(exc)),
                    ),
                    strict_completeness=self._strict,
                    metadata={"shadow_mode": self._shadow_mode, "stage": "context"},
                )

        # 阶段 4：并发语义审查；每个会话只拿本域规则集与上下文。
        semantic: list[ProbeFinding] = []
        failures: list[SubReviewerFailure] = list(scan_failures)
        rule_sets: dict[str, tuple[str, ...]] = {
            domain: DOMAIN_REVIEWERS.get(domain, ()) for domain in active_domains
        }
        reviewers = {domain: self._reviewers[domain] for domain in active_domains if domain in self._reviewers}
        if reviewers:
            with ThreadPoolExecutor(max_workers=self._max_workers) as pool:
                futures = {
                    pool.submit(
                        reviewer,
                        {
                            **ctx,
                            "domain": domain,
                            "allowed_rules": rule_sets[domain],
                            "deterministic_findings": tuple(deterministic),
                        },
                    ): domain
                    for domain, reviewer in sorted(reviewers.items())
                }
                for future in as_completed(futures):
                    domain = futures[future]
                    try:
                        semantic.extend(future.result())
                    except Exception as exc:  # noqa: BLE001 - 显式失败，不静默 continue
                        failures.append(
                            SubReviewerFailure(
                                domain=domain,
                                error_category=type(exc).__name__,
                                retryable=type(exc).__name__ in {"TimeoutError", "OSError"},
                                message=str(exc),
                            )
                        )

        # 阶段 5：对抗证伪 + 证据优先合成
        refuted, refutations = self._critic.refute(tuple(deterministic) + tuple(semantic), context=ctx)
        _archive_event(
            self._archive,
            ADVERSARIAL_REFUTATION,
            {"records": [item.to_dict() for item in refutations]},
        )
        verdict = FindingReconciler().reconcile(
            deterministic,
            semantic_findings=semantic,
            sub_reviewer_failures=failures,
            refuted_finding_ids=refuted,
            strict_completeness=self._strict,
            metadata={
                "shadow_mode": self._shadow_mode,
                "shadow_would_block": False if self._shadow_mode else None,
                "activated_domains": active_domains,
                "activated_reviewers": list(decision.activated_reviewers),
                "domain_rule_sets": rule_sets,
                "sub_reviewer_failures": [item.to_dict() for item in failures],
                "duration_ms": round((time.monotonic() - started) * 1000, 3),
                "ignored_files": list(decision.ignored_files),
                "trojan_files": list(decision.trojan_files),
            },
        )
        if self._shadow_mode:
            verdict = replace(
                verdict,
                metadata={
                    **verdict.metadata,
                    "shadow_would_block": verdict.blocking or verdict.review_completeness == REVIEW_INCOMPLETE,
                },
            )
        _archive_event(
            self._archive,
            REVIEW_VERDICT_RECORDED,
            {
                "verdict": verdict.verdict,
                "completeness": verdict.review_completeness,
                "finding_count": len(verdict.findings),
                "duration_ms": verdict.metadata.get("duration_ms"),
            },
        )
        return verdict


__all__ = ["FullStackReviewHarness", "SemanticReviewer"]
