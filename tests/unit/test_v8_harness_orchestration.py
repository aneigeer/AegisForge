"""V8-04：并发编排、证据合成、对抗证伪、层级熔断与审查不完整裁决。"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from core.errors import ModelCallFailedError, ModelUnavailableError
from core.models.circuit_breaker import CircuitConfig, CircuitState, TierCircuitBreaker, classify_model_error
from core.models.contracts import ModelMessage, ModelRequest, ModelResponse, ModelRole, ModelUsage
from core.models.router import ComplexityAwareModelRouter, ComplexityTier
from core.plugins.contracts import ProbeFinding
from core.review.adversarial_critic import AdversarialCritic
from core.review.orchestrator import FullStackReviewHarness
from core.review.reconciler import FindingReconciler, SubReviewerFailure


def _request(role: ModelRole = ModelRole.PLANNER) -> ModelRequest:
    return ModelRequest(messages=[ModelMessage(role="user", content="ping")], role=role)


def _ok_response(model_name: str) -> ModelResponse:
    return ModelResponse(
        text="{}",
        model_version=model_name,
        provider="stub",
        adapter_version="1",
        latency_ms=0.0,
        usage=ModelUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )


def _finding(finding_id: str, cvss: float, category: str = "SQL_INJECTION", evidence: str = "x") -> ProbeFinding:
    return ProbeFinding(
        finding_id=finding_id,
        asset_id="asset",
        domain="backend",
        category=category,
        rule_id="APP-SQLI-01",
        title="finding",
        evidence=evidence,
        base_cvss=cvss,
        location="file://app.py#L1",
        remediation_hint="use parameterized query",
        cwe_ids=("CWE-89",),
    )


def test_circuit_breaker_state_machine_with_injected_clock() -> None:
    now = {"value": 0.0}
    transitions: list[tuple[str, str]] = []
    breaker = TierCircuitBreaker(
        CircuitConfig(failure_threshold=2, cooldown_seconds=10, half_open_max_calls=1),
        clock_fn=lambda: now["value"],
        on_transition=lambda before, after: transitions.append((before, after)),
    )
    assert breaker.allow() is True
    breaker.record_failure(ModelUnavailableError("down"))
    breaker.record_failure(ModelUnavailableError("down"))
    assert breaker.state is CircuitState.OPEN
    assert breaker.allow() is False

    now["value"] = 11.0
    assert breaker.state is CircuitState.HALF_OPEN
    assert breaker.allow() is True
    assert breaker.allow() is False
    breaker.record_success()
    assert breaker.state is CircuitState.CLOSED
    assert ("CLOSED", "OPEN") in transitions


def test_non_retryable_errors_never_trip_breaker_or_fail_over() -> None:
    error = ModelCallFailedError("unauthorized", details={"status": "401"})
    assert classify_model_error(error) == "non_retryable"

    class _Primary:
        model_name = "primary"
        provider = "stub"
        adapter_version = "1"
        calls = 0

        def complete(self, request: ModelRequest) -> ModelResponse:
            self.calls += 1
            raise error

    class _Backup:
        model_name = "backup"
        provider = "stub"
        adapter_version = "1"
        calls = 0

        def complete(self, request: ModelRequest) -> ModelResponse:
            self.calls += 1
            return _ok_response("backup")

    primary, backup = _Primary(), _Backup()
    router = ComplexityAwareModelRouter(
        primary,  # type: ignore[arg-type]
        circuit_config=CircuitConfig(failure_threshold=2),
        fallback_adapters={ComplexityTier.LIGHT: [backup]},  # type: ignore[list-item]
    )
    request = _request()
    with pytest.raises(ModelCallFailedError):
        router.complete_with_decision(request)
    assert primary.calls == 1 and backup.calls == 0
    assert router.breaker_for(ComplexityTier.LIGHT).failure_count == 0


def test_router_opens_breaker_and_short_circuits_primary() -> None:
    class _Down:
        model_name = "down"
        provider = "stub"
        adapter_version = "1"
        calls = 0

        def complete(self, request: ModelRequest) -> ModelResponse:
            self.calls += 1
            raise ModelUnavailableError("down")

    down = _Down()
    router = ComplexityAwareModelRouter(
        down,  # type: ignore[arg-type]
        circuit_config=CircuitConfig(failure_threshold=2),
    )
    request = _request()
    with pytest.raises(ModelUnavailableError):
        router.complete_with_decision(request)
    with pytest.raises(ModelUnavailableError):
        router.complete_with_decision(request)
    assert router.breaker_for(ComplexityTier.LIGHT).state is CircuitState.OPEN
    with pytest.raises(ModelUnavailableError) as exc:
        router.complete_with_decision(request)
    assert "CIRCUIT_OPEN" in str(exc.value.details.get("reason", ""))
    assert down.calls == 2, "OPEN 后不得再等主模型超时"


def test_adversarial_critic_skips_low_severity_and_refutes_sanitized() -> None:
    critic = AdversarialCritic()
    high = _finding("F1", 9.1, evidence="input passed through upstream sanitized()")
    low = _finding("F2", 4.0, category="N_PLUS_ONE")
    refuted, records = critic.refute([high, low], context={})
    assert refuted == ("F1",)
    assert len(records) == 1, "P2 必须跳过证伪以控延迟"


def test_reconciler_dedups_and_flags_incomplete_review() -> None:
    first = _finding("F1", 9.1)
    duplicate = first
    verdict = FindingReconciler().reconcile(
        [first, duplicate],
        sub_reviewer_failures=[SubReviewerFailure("frontend", "ValueError", False, "boom")],
    )
    assert len(verdict.findings) == 1
    assert verdict.review_completeness == "INCOMPLETE_REVIEW"
    assert verdict.verdict == "BLOCK"
    assert verdict.failed_domains == ("frontend",)


def test_harness_runs_active_domains_concurrently_with_isolated_rules(tmp_path: Path) -> None:
    _write = lambda rel, text: (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True) or (tmp_path / rel).write_text(text, encoding="utf-8")
    _write("api/orders.py", 'def f():\n    cursor.execute("SELECT * FROM t WHERE id=" + str(1))\n')
    _write("src/components/Widget.tsx", "export const W = () => <div onClick={save}>save</div>;")

    barrier = threading.Barrier(2, timeout=5)
    observed: dict[str, tuple[int, tuple[str, ...]]] = {}

    def reviewer(ctx: dict) -> list[ProbeFinding]:
        domain = str(ctx["domain"])
        observed[domain] = (threading.get_ident(), tuple(ctx["allowed_rules"]))
        barrier.wait()
        return []

    harness = FullStackReviewHarness(
        {"backend": reviewer, "frontend": reviewer},  # type: ignore[dict-item]
        max_workers=2,
    )
    verdict = harness.review(tmp_path, changed_files=["api/orders.py", "src/components/Widget.tsx"])

    assert set(observed) == {"backend", "frontend"}
    assert observed["backend"][0] != observed["frontend"][0], "两域审查器应并发运行在不同线程"
    assert "backend_ast" in observed["backend"][1]
    assert "react_hooks" in observed["frontend"][1]
    assert "migration_gate" not in observed["frontend"][1]
    assert "react_hooks" not in observed["backend"][1]
    assert any(item.domain == "backend" for item in verdict.findings)
    assert any(item.domain == "frontend" for item in verdict.findings)


def test_harness_injected_reviewer_failure_is_not_silently_passed(tmp_path: Path) -> None:
    (tmp_path / "api" / "x.py").parent.mkdir(parents=True)
    (tmp_path / "api" / "x.py").write_text("def f():\n    return 1\n", encoding="utf-8")

    def broken(ctx: dict) -> list[ProbeFinding]:
        raise RuntimeError("reviewer crashed")

    verdict = FullStackReviewHarness({"backend": broken}).review(  # type: ignore[dict-item]
        tmp_path, changed_files=["api/x.py"]
    )
    assert verdict.review_completeness == "INCOMPLETE_REVIEW"
    assert verdict.blocking is True, "strict_completeness 开启时门禁直接阻断"
    assert "backend" in verdict.failed_domains

    non_strict = FullStackReviewHarness(
        {"backend": broken}, strict_completeness=False  # type: ignore[dict-item]
    ).review(tmp_path, changed_files=["api/x.py"])
    assert non_strict.verdict == "INCOMPLETE_REVIEW"
    assert non_strict.review_completeness == "INCOMPLETE_REVIEW"
