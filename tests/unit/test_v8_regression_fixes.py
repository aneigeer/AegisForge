"""V8.1：针对复核缺陷的回归测试（每项修复都必须被锁定）。"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from apps.cli.secops_gate import EXIT_BLOCKED, EXIT_PASS, run_gate
from core.audit.events import AuditEventType
from core.errors import ModelTimeoutError
from core.models.circuit_breaker import CircuitConfig, CircuitState
from core.models.contracts import ModelRequest, ModelResponse
from core.models.router import ComplexityAwareModelRouter, TaskComplexity
from core.plugins.appsec.analyzer import analyze_async_resource_issues
from core.plugins.appsec.multilang import MultiLangAnalyzer
from core.review import orchestrator as orchestrator_module
from core.review.bundle_budget import evaluate_bundle_budget
from core.review.calibration import RuleCalibrationStore
from core.review.contract_checker import ContractDriftChecker
from core.review.frontend_reviewer import review_frontend
from core.review.orchestrator import FullStackReviewHarness
from core.review.review_events import SCOPE_ROUTING_DECISION
from core.review.scope_router import _norm_rel, classify_review_domain, is_ignored


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --------------------------------------------------------------------------- #
# 1. 迁移门禁 fail-closed
# --------------------------------------------------------------------------- #
def test_migration_gate_fails_closed_on_broken_meta(tmp_path: Path) -> None:
    _write(tmp_path, "database/migrations/001.sql", "ALTER TABLE users ADD COLUMN x int;")
    bad_meta = tmp_path / "meta.json"
    bad_meta.write_text("{not json", encoding="utf-8")

    verdict = FullStackReviewHarness().review(
        tmp_path, changed_files=["database/migrations/001.sql"], migration_meta=str(bad_meta)
    )

    rules = {item.rule_id for item in verdict.findings}
    assert "DB-MIG-GATE-00" in rules
    assert verdict.verdict == "BLOCK"


def test_deterministic_scanner_failure_marks_review_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, "api/orders.py", "def f():\n    return 1\n")

    def _boom(ctx: dict) -> list:
        raise RuntimeError("scanner exploded")

    monkeypatch.setitem(
        orchestrator_module.FullStackReviewHarness._DETERMINISTIC, "backend", _boom
    )
    verdict = FullStackReviewHarness().review(tmp_path, changed_files=["api/orders.py"])

    assert verdict.review_completeness == "INCOMPLETE_REVIEW"
    assert verdict.failed_domains == ("backend",)
    assert verdict.verdict == "BLOCK"


# --------------------------------------------------------------------------- #
# 2. 熔断器 OPEN 不被备用成功提前关闭
# --------------------------------------------------------------------------- #
def test_circuit_stays_open_when_fallback_succeeds() -> None:
    class _Primary:
        model_name = "primary"
        provider = "stub"
        adapter_version = "1"
        calls = 0

        def complete(self, request: ModelRequest) -> ModelResponse:
            self.calls += 1
            raise ModelTimeoutError("timeout", details={"reason": "TIMEOUT"})

    class _Backup:
        model_name = "backup"
        provider = "stub"
        adapter_version = "1"
        calls = 0

        def complete(self, request: ModelRequest) -> ModelResponse:
            self.calls += 1
            return ModelResponse(
                text="ok", model_version="1", provider="stub",
                adapter_version="1", latency_ms=0.0,
            )

    primary, backup = _Primary(), _Backup()
    router = ComplexityAwareModelRouter(
        primary,  # type: ignore[arg-type]
        fallback_adapters={"light": [backup]},  # type: ignore[list-item]
        circuit_config=CircuitConfig(failure_threshold=2, cooldown_seconds=999),
    )
    request = ModelRequest(messages=[{"role": "user", "content": "x"}])
    for _ in range(2):
        router.complete_with_decision(request, complexity=TaskComplexity())

    breaker = router.breaker_for("light")
    assert breaker.state is CircuitState.OPEN
    assert primary.calls == 2

    router.complete_with_decision(request, complexity=TaskComplexity())
    router.complete_with_decision(request, complexity=TaskComplexity())
    assert breaker.state is CircuitState.OPEN, "备用成功不得把 OPEN 复位成 CLOSED"
    assert primary.calls == 2, "OPEN 后不得继续等待主模型超时"
    assert backup.calls == 4


# --------------------------------------------------------------------------- #
# 3. 共享状态竞态 / 嵌套锁死锁 / return handle
# --------------------------------------------------------------------------- #
def test_shared_global_race_detected_and_lock_guarded_silent() -> None:
    racy = "import threading\n_counter = 0\ndef inc():\n    global _counter\n    _counter += 1\n"
    guarded = (
        "import threading\n_counter = 0\n_lock = threading.Lock()\n"
        "def inc():\n    global _counter\n    with _lock:\n        _counter += 1\n"
    )
    assert [item.category for item in analyze_async_resource_issues({"m.py": racy})] == [
        "CONCURRENCY_RACE"
    ]
    assert analyze_async_resource_issues({"m.py": guarded}) == []


def test_inconsistent_nested_lock_order_flagged_only_when_reversed() -> None:
    reversed_order = (
        "import threading\na = threading.Lock()\nb = threading.Lock()\n"
        "def one():\n    with a:\n        with b:\n            pass\n"
        "def two():\n    with b:\n        with a:\n            pass\n"
    )
    findings = analyze_async_resource_issues({"d.py": reversed_order})
    assert [(item.category, item.function) for item in findings] == [
        ("CONCURRENCY_RACE", "two")
    ]

    same_order = reversed_order.replace("with b:\n        with a:", "with a:\n        with b:")
    assert analyze_async_resource_issues({"d.py": same_order}) == []


def test_return_open_handle_is_not_resource_leak() -> None:
    source = "def make():\n    return open('a.txt')\n"
    assert analyze_async_resource_issues({"m.py": source}) == []


# --------------------------------------------------------------------------- #
# 4. 范围路由与忽略规则
# --------------------------------------------------------------------------- #
def test_dot_prefixed_paths_keep_their_leading_dot() -> None:
    assert _norm_rel("./.github/workflows/ci.yml") == ".github/workflows/ci.yml"
    assert classify_review_domain(".github/workflows/ci.yml", "on: push\n") == "iac"
    assert classify_review_domain(".gitlab-ci.yml", "stages: [test]\n") == "iac"
    assert is_ignored("config/.env", (".env",)) is True
    assert is_ignored("app/.env.local", (".env.local",)) is True


def test_aegisignore_nested_secret_path_is_never_read(tmp_path: Path) -> None:
    _write(tmp_path, ".aegisignore", ".env\nsecrets/\n")
    _write(tmp_path, "app/.env", "API_KEY=CHANGE_ME\n")
    from core.review.scope_router import route_scope

    decision, sources = route_scope(tmp_path, changed_files=["app/.env", "app/main.py"])
    assert "app/.env" in decision.ignored_files
    assert "app/.env" not in sources


# --------------------------------------------------------------------------- #
# 5. 前端可访问性：合规零误报、违规仍命中
# --------------------------------------------------------------------------- #
def test_compliant_toggle_has_no_a11y_false_positive() -> None:
    compliant = (
        'export function Toggle({on}:{on:boolean}) {\n'
        '  return <div role="switch" aria-checked={on} tabIndex={0} '
        'onClick={()=>{}} onKeyDown={()=>{}}>x</div>;\n'
        "}"
    )
    assert review_frontend("src/components/Toggle.tsx", compliant) == []


def test_real_a11y_violations_still_reported_with_correct_severity() -> None:
    bad = '<div onClick={() => save()}><img src="a.png"/></div>'
    findings = review_frontend("src/components/Card.tsx", bad)
    rules = {item.rule_id for item in findings}
    assert "FE-A11Y-01" in rules
    assert all(item.base_cvss >= 7.0 for item in findings if item.category == "FE_A11Y")
    assert all(item.base_cvss < 4.0 for item in findings if item.category == "FE_A11Y_INFO")


# --------------------------------------------------------------------------- #
# 6. 契约漂移：query 与本地类型不再误报，改名仍可检出
# --------------------------------------------------------------------------- #
_OPENAPI = (
    "openapi: 3.0.0\npaths:\n  /api/users:\n    get:\n      responses:\n"
    "        '200':\n          description: ok\ncomponents:\n  schemas:\n"
    "    User:\n      required: [id, name]\n      properties:\n"
    "        id: {type: string}\n        name: {type: string}\n"
)


def test_contract_query_string_and_local_interface_are_not_drift() -> None:
    frontend = {
        "src/api/users.ts": (
            "interface Props { title: string; onClose: () => void }\n"
            "const r = await fetch('/api/users?limit=10');\n"
        )
    }
    assert ContractDriftChecker({"openapi.yaml": _OPENAPI}).review(frontend) == []


def test_contract_rename_still_detected_after_scoping() -> None:
    spec = (
        "openapi: 3.0.0\npaths:\n  /users:\n    post:\n      operationId: createUser\n"
        "components:\n  schemas:\n    UserCreate:\n      type: object\n"
        "      required:\n        - account_id\n      properties:\n"
        "        account_id:\n          type: string\n"
    )
    frontend = {
        "src/api/users.ts": (
            "interface UserCreate { user_id: string }\n"
            "fetch('/users', { method: 'POST', body: JSON.stringify({ user_id: '1' }) });\n"
        )
    }
    rules = {item.rule_id for item in ContractDriftChecker({"openapi.yaml": spec}).review(frontend)}
    assert {"CONTRACT-DRIFT-03", "CONTRACT-DRIFT-04"} <= rules


# --------------------------------------------------------------------------- #
# 7. 确定性 ID / 迁移审计计数 / 事件常量
# --------------------------------------------------------------------------- #
def test_bundle_finding_id_is_deterministic_and_replay_safe() -> None:
    findings = evaluate_bundle_budget(
        {"a": 1_000}, {"a": 200_000}, sources={"src/x.ts": "import _ from 'lodash'"}
    )
    first = findings[0]
    expected = hashlib.sha256(
        f"FE-BUNDLE-01|build/stats.json|{first.evidence}".encode("utf-8")
    ).hexdigest()[:12]
    assert first.finding_id == f"FE-BUNDLE-01-{expected}"


def test_migration_schema_count_is_per_file() -> None:
    from core.review.migration_gate import evaluate_migration_gate

    sources = {
        "database/migrations/a.sql": "ALTER TABLE a ADD c int;",
        "database/migrations/b.sql": "ALTER TABLE b ADD c int;",
    }
    _, decisions = evaluate_migration_gate(
        list(sources),
        sources,
        meta={
            "migration_plan": "p",
            "rollback_path": "r",
            "verification_evidence": "v",
            "owner_approval": "dba",
            "deployment_control": "d",
        },
    )
    assert [item["schema_finding_count"] for item in decisions] == [1, 1]


def test_review_event_constants_match_audit_enum() -> None:
    assert SCOPE_ROUTING_DECISION == AuditEventType.SCOPE_ROUTING_DECISION.value
    assert AuditEventType.REVIEW_VERDICT_RECORDED.value == "REVIEW_VERDICT_RECORDED"


# --------------------------------------------------------------------------- #
# 8. 多语言：真 AST 不可用时不假装、Go/Java 资源规则生效
# --------------------------------------------------------------------------- #
def test_multilang_does_not_claim_ast_without_usable_parser() -> None:
    analyzer = MultiLangAnalyzer(tree_sitter_modules={"typescript": object()})
    assert analyzer.analyzer_backend == "stdlib_fallback"


def test_multilang_go_and_java_resource_leaks() -> None:
    analyzer = MultiLangAnalyzer()
    go = analyzer.analyze("main.go", "f, err := os.Open(p)\n")
    java = analyzer.analyze("Main.java", "var in = new FileInputStream(f);")
    assert any(item.rule_id == "MULTI-RES-01" for item in go)
    assert any(item.rule_id == "MULTI-RES-01" for item in java)
    assert analyzer.analyze("main.go", "f, _ := os.Open(p)\ndefer f.Close()\n") == []


# --------------------------------------------------------------------------- #
# 9. 门禁 CLI：全栈 Harness 已接线、shadow 不阻断、INCOMPLETE 暴露
# --------------------------------------------------------------------------- #
def _fullstack_repo(root: Path) -> Path:
    repo = root / "repo"
    _write(repo, ".aegisignore", "secrets/\n")
    _write(repo, "secrets/k.pem", "placeholder\n")
    _write(repo, "database/migrations/001.sql", "ALTER TABLE users ADD COLUMN x int;")
    _write(repo, "api/orders.py", "import requests\nasync def h():\n    requests.get('http://x')\n")
    _write(repo, ".github/workflows/ci.yml", "on: push\njobs:\n  a:\n    steps:\n      - run: echo hi\n")
    return repo


def test_gate_fullstack_shadow_mode_never_blocks(tmp_path: Path) -> None:
    repo = _fullstack_repo(tmp_path)
    outcome = run_gate(repo_root=repo, fail_on="P0", shadow_mode=True)

    assert outcome.exit_code == EXIT_PASS
    assert outcome.verdict == "SHADOW_MODE_OBSERVED"
    assert outcome.fullstack_verdict == "BLOCK"
    assert outcome.fullstack_completeness == "COMPLETE"
    assert outcome.fullstack_finding_count >= 1
    assert outcome.to_dict()["fullstack_verdict"] == "BLOCK"


def test_gate_fullstack_blocks_and_reports_domains(tmp_path: Path) -> None:
    repo = _fullstack_repo(tmp_path)
    outcome = run_gate(repo_root=repo, fail_on="P0", fullstack=True)

    assert outcome.exit_code == EXIT_BLOCKED
    summary = outcome.scan["fullstack"]
    assert "db_migration" in summary["activated_domains"]
    assert "iac" in summary["activated_domains"], ".github/workflows 必须归入 iac"
    assert summary["review_completeness"] == "COMPLETE"


def test_gate_migration_meta_unreadable_blocks(tmp_path: Path) -> None:
    repo = _fullstack_repo(tmp_path)
    bad = tmp_path / "meta.json"
    bad.write_text("{oops", encoding="utf-8")
    outcome = run_gate(repo_root=repo, fail_on="P0", fullstack=True, migration_meta=bad)
    assert outcome.exit_code == EXIT_BLOCKED
    assert outcome.fullstack_verdict == "BLOCK"


# --------------------------------------------------------------------------- #
# 10. Probation 原因留痕
# --------------------------------------------------------------------------- #
def test_probation_reason_is_persisted(tmp_path: Path) -> None:
    path = tmp_path / "calib.json"
    store = RuleCalibrationStore(path)
    store.set_probation("FE-A11Y-01", reason="FPR_0.62")
    assert store.reason("FE-A11Y-01") == "FPR_0.62"
    reloaded = RuleCalibrationStore(path)
    assert reloaded.reason("FE-A11Y-01") == "FPR_0.62"
