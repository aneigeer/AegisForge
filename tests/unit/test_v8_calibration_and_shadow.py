"""V8-05：PR 影子模式、分域 KPI 与规则 Probation 闭环。"""

from __future__ import annotations

from pathlib import Path

from apps.cli.secops_gate import EXIT_PASS, run_gate
from core.plugins.knowledge_packs import ReplayManifest
from core.review.calibration import (
    ACTION_ACCEPTED,
    ACTION_FALSE_POSITIVE,
    RuleCalibrationStore,
    wilson_interval,
)
from core.telemetry.kpi import KpiCalculator, KpiRecord


def test_shadow_mode_observes_p0_without_blocking(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text(
        'def f():\n    sql = "SELECT * FROM t WHERE id=" + str(1)\n    cursor.execute(sql)\n',
        encoding="utf-8",
    )
    outcome = run_gate(
        repo_root=repo,
        fail_on="P0",
        shadow_mode=True,
    )
    assert outcome.exit_code == EXIT_PASS
    assert outcome.verdict == "SHADOW_MODE_OBSERVED"
    assert outcome.shadow_mode is True
    assert outcome.shadow_would_block is True
    assert outcome.shadow_findings_count >= 1
    assert outcome.to_dict()["shadow_mode"] is True


def test_kpi_by_domain_does_not_flatten_frontend_noise_into_backend() -> None:
    records = [
        KpiRecord(
            task_id="fe-1", created_at=0, confirmed=False, false_positive=True,
            domain="frontend", action_outcome="false_positive", clean_pr=True,
        ),
        KpiRecord(
            task_id="be-1", created_at=0, confirmed=True, false_positive=False,
            domain="backend", action_outcome="accepted", clean_pr=True,
        ),
        KpiRecord(
            task_id="be-2", created_at=0, confirmed=True, false_positive=False,
            domain="backend", action_outcome="accepted", clean_pr=True,
        ),
    ]
    calc = KpiCalculator(records)
    by_domain = calc.by_domain_snapshot()
    assert by_domain["frontend"]["precision"] == 0.0
    assert by_domain["backend"]["precision"] == 1.0
    assert calc.acceptance_rate() == 0.6667
    assert calc.clean_pr_false_positive_rate() == 0.3333
    assert KpiCalculator([KpiRecord(task_id="x", created_at=0)]).clean_pr_false_positive_rate() is None


def test_false_positive_feedback_puts_rule_on_probation_and_recovers(tmp_path: Path) -> None:
    store = RuleCalibrationStore(tmp_path / "calibration.json", min_samples=5, consecutive_fp_threshold=99)
    for index in range(5):
        store.record_feedback("FE-REACT-01", ACTION_FALSE_POSITIVE, workflow_run_id=f"run-{index}")
    stats = store.stats("FE-REACT-01")
    assert stats.samples == 5
    assert stats.precision == 0.0
    assert stats.wilson95 is not None and stats.wilson95[1] < 0.6
    assert store.status("FE-REACT-01") == "PROBATION"
    assert store.should_suppress("FE-REACT-01") is True
    assert store.record_observation("FE-REACT-01") == 1

    reloaded = RuleCalibrationStore(tmp_path / "calibration.json")
    assert reloaded.status("FE-REACT-01") == "PROBATION"
    reloaded.restore("FE-REACT-01")
    assert reloaded.status("FE-REACT-01") == "ACTIVE"

    store.record_feedback("APP-SQLI-01", ACTION_ACCEPTED)
    assert store.stats("APP-SQLI-01").precision == 1.0


def test_wilson_interval_handles_no_samples_honestly() -> None:
    assert wilson_interval(0, 0) is None
    low, high = wilson_interval(1, 2)
    assert 0.0 < low < 0.5 < high < 1.0


def test_replay_manifest_carries_scope_routing_digest() -> None:
    manifest = ReplayManifest.create(
        repo_commit_hash="abc",
        db_schema=None,
        rulepacks=None,
        engine_params={"mode": "offline"},
        scope_routing_digest="digest-123",
    )
    assert manifest.to_dict()["scope_routing_digest"] == "digest-123"
    other = ReplayManifest.create(
        repo_commit_hash="abc", db_schema=None, rulepacks=None, engine_params={"mode": "offline"}
    )
    assert "scope_routing_digest" in manifest.diff(other)
