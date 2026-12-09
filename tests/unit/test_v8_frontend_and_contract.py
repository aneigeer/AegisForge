"""V8-03：前端运行时/WCAG/TS、Bundle 阈值与跨端契约漂移。"""

from __future__ import annotations

from core.review.bundle_budget import evaluate_bundle_budget
from core.review.contract_checker import ApiSpec, ContractDriftChecker
from core.review.frontend_reviewer import review_frontend


def test_react_hook_rules_cover_four_violations() -> None:
    source = """
import { useState, useEffect } from 'react';
function useTimer() { useEffect(() => { const id = setInterval(() => {}, 100); }, []); return 1; }
function badHook() { const [x] = useState(0); return x; }
function List({ rows }) {
  if (rows.length) { useEffect(() => {}, []); }
  return rows.map((row, index) => <div key={index}>{row}</div>);
}
"""
    rules = {finding.rule_id for finding in review_frontend("src/components/Bad.tsx", source)}
    assert {"FE-REACT-01", "FE-REACT-02", "FE-REACT-03", "FE-REACT-04"} <= rules


def test_legitimate_hooks_and_vue_torefs_do_not_fire() -> None:
    source = """
function Good() {
  const [x] = useState(0);
  useEffect(() => {
    const id = setInterval(() => {}, 100);
    return () => clearInterval(id);
  }, []);
  return <div>{x}</div>;
}
"""
    rules = {finding.rule_id for finding in review_frontend("src/components/Good.tsx", source)}
    assert "FE-REACT-01" not in rules
    assert "FE-REACT-02" not in rules
    assert "FE-REACT-03" not in rules

    vue = """
<script setup>
const state = reactive({ count: 0 });
const { count } = toRefs(state);
onMounted(() => { const id = setInterval(() => {}, 100); onUnmounted(() => clearInterval(id)); });
</script>
"""
    vue_rules = {finding.rule_id for finding in review_frontend("src/components/Good.vue", vue)}
    assert "FE-VUE-01" not in vue_rules
    assert "FE-VUE-02" not in vue_rules


def test_wcag_severity_split_between_interactive_and_decorative() -> None:
    source = """
<div onClick={submit}>save</div>
<button></button>
<img src="/x.png">
"""
    findings = review_frontend("src/components/A11y.tsx", source)
    a11y_blocking = {item.rule_id for item in findings if item.category == "FE_A11Y"}
    a11y_info = {item.rule_id for item in findings if item.category == "FE_A11Y_INFO"}
    assert "FE-A11Y-01" in a11y_blocking
    assert "FE-A11Y-02" in a11y_blocking
    assert "FE-A11Y-P3" in a11y_info
    assert all(item.base_cvss >= 7.0 for item in findings if item.category == "FE_A11Y")
    assert all(item.base_cvss < 4.0 for item in findings if item.category == "FE_A11Y_INFO")


def test_ts_double_assertion_and_any_abuse() -> None:
    source = "const a: any = 1;\nconst b = a as any;\nconst c = b as unknown as User;\n"
    rules = {finding.rule_id for finding in review_frontend("src/api.ts", source)}
    assert {"FE-TS-01", "FE-TS-02"} <= rules


def test_bundle_gate_only_fires_above_threshold_with_quantified_routes() -> None:
    base = {"chunks": [{"name": "dashboard", "size": 100_000}]}
    small = {"chunks": [{"name": "dashboard", "size": 112_288}]}  # +12KB
    large = {"chunks": [{"name": "dashboard", "size": 187_008}]}  # +85KB
    route_map = {"dashboard": "/dashboard"}

    assert evaluate_bundle_budget(base, small, route_map=route_map) == []
    findings = evaluate_bundle_budget(
        base,
        large,
        route_map=route_map,
        sources={"src/pages/Dashboard.tsx": "import _ from 'lodash';\n"},
    )
    assert findings
    assert any("+85.0KB" in item.evidence or "+85.0KB" in item.title for item in findings)
    assert any("/dashboard" in item.tags for item in findings)
    assert all("useMemo" not in item.title for item in findings)


def test_contract_drift_detects_field_rename_and_required_change() -> None:
    spec_text = """
openapi: 3.0.0
paths:
  /users:
    post:
      operationId: createUser
      requestBody:
        content:
          application/json:
            schema:
              $ref: '#/components/schemas/UserCreate'
components:
  schemas:
    UserCreate:
      type: object
      required:
        - account_id
      properties:
        account_id:
          type: string
"""
    spec = ApiSpec.from_text(spec_text)
    assert "/users" in spec.paths
    assert "post" in spec.paths["/users"]
    assert "UserCreate" in spec.schemas

    frontend = {
        "src/api/users.ts": """
interface UserCreate { user_id: string }
fetch('/users', { method: 'POST', body: JSON.stringify({ user_id: '1' }) });
"""
    }
    findings = ContractDriftChecker({"openapi.yaml": spec_text}).review(frontend)
    rules = {item.rule_id for item in findings}
    assert "CONTRACT-DRIFT-03" in rules
    assert "CONTRACT-DRIFT-04" in rules
    assert all(item.domain == "contract" for item in findings)
