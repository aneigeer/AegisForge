"""V8-02：后端纵深——标准编号、异步/资源规则、迁移五件套、多语言与调用图。"""

from __future__ import annotations

from pathlib import Path

from core.gateway.leases import LeaseRepository  # noqa: F401 - 保持与既有插件契约同进程导入
from core.plugins.appsec.analyzer import analyze_async_resource_issues
from core.plugins.appsec.multilang import MultiLangAnalyzer
from core.plugins.appsec.plugin import AppSecPlugin, RULES
from core.plugins.contracts import TargetAsset
from core.plugins.database.plugin import audit_schema_sources  # noqa: F401
from core.plugins.sdk import CrossStackSarifReporter
from core.review.migration_gate import MigrationGateEvidence, evaluate_migration_gate
from core.scanners.attack_surface import CallGraphBuilder


def _appsec_findings(sources: dict[str, str]) -> list[str]:
    plugin = AppSecPlugin()
    plugin.set_sources("asset-v8", sources)
    asset = TargetAsset(asset_id="asset-v8", domain="appsec", engine="python")
    report = plugin.probe().collect(asset)
    return [finding.rule_id for finding in report.findings]


def test_findings_carry_cwe_owasp_remediation_and_sarif_exports_them() -> None:
    sources = {"app/orders.py": 'def f():\n    sql = "SELECT * FROM t WHERE id=" + str(1)\n    cursor.execute(sql)\n'}
    plugin = AppSecPlugin()
    plugin.set_sources("asset-v8", sources)
    asset = TargetAsset(asset_id="asset-v8", domain="appsec", engine="python")
    finding = next(item for item in plugin.probe().collect(asset).findings if item.category == "SQL_INJECTION")

    assert "CWE-89" in finding.cwe_ids
    assert finding.owasp_category.startswith("A03:2021")
    assert "参数化" in finding.remediation_hint
    view = finding.public_view()
    assert view["cwe_ids"] == ["CWE-89"]

    sarif = CrossStackSarifReporter().build(findings=[finding])
    rule = sarif["runs"][0]["tool"]["driver"]["rules"][0]
    result = sarif["runs"][0]["results"][0]
    assert rule["properties"]["cweIds"] == ["CWE-89"]
    assert result["properties"]["owaspCategory"] == finding.owasp_category
    assert "evidence" not in result["properties"]


def test_async_blocking_unawaited_and_resource_leak_rules() -> None:
    sources = {
        "svc.py": (
            "import requests\n"
            "async def helper():\n    return 1\n"
            "async def bad():\n"
            "    requests.get('http://example.invalid')\n"
            "    helper()\n"
            "    f = open('/tmp/x')\n"
        )
    }
    categories = {item.category for item in analyze_async_resource_issues(sources)}
    assert {"ASYNC_BLOCKING_IO", "UNAWAITED_COROUTINE", "RESOURCE_LEAK"} <= categories
    assert RULES["ASYNC_BLOCKING_IO"][0] == "APP-CONC-01"


def test_legitimate_async_and_context_manager_do_not_fire() -> None:
    sources = {
        "svc_ok.py": (
            "import asyncio\n"
            "async def helper():\n    return 1\n"
            "async def good():\n"
            "    await asyncio.to_thread(open, '/tmp/x')\n"
            "    await helper()\n"
        )
    }
    categories = [item.category for item in analyze_async_resource_issues(sources)]
    assert "ASYNC_BLOCKING_IO" not in categories
    assert "UNAWAITED_COROUTINE" not in categories
    assert "RESOURCE_LEAK" not in categories


def test_migration_gate_blocks_until_five_evidence_items_are_present() -> None:
    path = "database/migrations/004_add_email.sql"
    sources = {path: "ALTER TABLE users ADD COLUMN email VARCHAR(64);"}
    findings, decisions = evaluate_migration_gate([path], sources)
    gate_rules = {item.rule_id for item in findings if item.category == "DB_MIG_GATE"}
    assert gate_rules == {f"DB-MIG-GATE-{index:02d}" for index in range(1, 6)}
    assert decisions[0]["passed"] is False
    assert len(decisions[0]["missing"]) == 5

    evidence = MigrationGateEvidence(
        migration_plan="add email column, metadata lock",
        rollback_path="ALTER TABLE users DROP COLUMN email;",
        verification_evidence="shadow db clone dry-run passed",
        owner_approval="dba-owner",
        deployment_control="lock_timeout=3s, low peak window",
        submitter="developer-a",
    )
    passed_findings, passed_decisions = evaluate_migration_gate([path], sources, meta=evidence)
    assert not [item for item in passed_findings if item.category == "DB_MIG_GATE"]
    assert passed_decisions[0]["passed"] is True
    assert passed_decisions[0]["migration_exempted_from_generated_filter"] is True


def test_owner_self_approval_does_not_count() -> None:
    evidence = MigrationGateEvidence(
        migration_plan="plan",
        rollback_path="rollback",
        verification_evidence="fixture ok",
        owner_approval="developer-a",
        deployment_control="window",
        submitter="developer-a",
    )
    assert "owner_approval" in evidence.missing()


def test_multilang_fallback_detects_ts_and_go_without_tree_sitter() -> None:
    analyzer = MultiLangAnalyzer(tree_sitter_modules={}, force_backend="stdlib_fallback")
    ts = analyzer.analyze("src/api.ts", "const q = `SELECT * FROM users WHERE id=${id}`;\n")
    go = analyzer.analyze("cmd/main.go", "exec.Command(\"sh\", \"-c\", input)\n")
    assert analyzer.analyzer_backend == "stdlib_fallback"
    assert any(item.category == "SQL_INJECTION" for item in ts)
    assert any(item.category == "COMMAND_INJECTION" for item in go)

    ast_analyzer = MultiLangAnalyzer(tree_sitter_modules={"typescript": object()}, force_backend="tree_sitter")
    assert ast_analyzer.analyzer_backend == "tree_sitter"
    structural = ast_analyzer.analyze("src/api.ts", "const x = 1\n")
    assert structural and structural[0].rule_id == "MULTI-AST-01"


def test_call_graph_reports_cross_file_callers_and_route() -> None:
    sources = {
        "core/service.py": "def bottom():\n    return 1\n",
        "api/routes.py": (
            "from core.service import bottom\n"
            "@get('/users')\n"
            "def list_users():\n    return bottom()\n"
        ),
    }
    graph = CallGraphBuilder(sources)
    radii = graph.impact_radius(["core/service.py"])
    assert len(radii) == 1
    assert radii[0].changed_symbol == "bottom"
    assert "list_users" in radii[0].callers
    assert "list_users" in radii[0].entry_points
    assert radii[0].to_dict()["callers"] == ["list_users"]
