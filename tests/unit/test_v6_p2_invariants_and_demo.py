"""V6.0 P2 单元测试：可证伪不变量门禁、30 秒离线演示与 README 链接卫生。

覆盖 P2 四步交付：

1. ``scripts/verify_invariants.py`` 在实时仓库上 6 项不变量全绿；
2. ``--self-test`` 在隔离副本中注入 5 项故障后全部被捕获，且**真实工作区零改动**；
3. ``apps.cli.demo`` 的 ``demo --json`` 六段运行期结果齐全且断言成立（纯离线、< 5 秒）；
4. ``README.md`` / ``README.en.md`` / ``docs/architecture-and-specs.md`` 无本地盘符路径、行数受限、
   所有相对链接指向仓库真实文件。

纪律：本文件不写任何仓库文件（自检变异只发生在 ``tempfile`` 副本中），全部断言基于实测输出。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from apps.cli import demo as demo_cli
from scripts.verify_invariants import (
    INVARIANT_IDS,
    MUTATION_IDS,
    main as invariants_main,
    run_self_test,
    verify_repo_invariants,
)

ROOT = Path(__file__).resolve().parents[2]

_LOCAL_PATH_MARKERS = ("D:\\DBGuaredian", "d:/DBGuaredian")
_MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_SKIP_LINK_PREFIXES = ("http://", "https://", "mailto:", "#")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# 1. 实时仓库 6 项不变量全绿
# ---------------------------------------------------------------------------
def test_verify_invariants_check_passes_on_live_repo() -> None:
    result = verify_repo_invariants(ROOT)

    assert result["all_passed"] is True, json.dumps(result["summary"], ensure_ascii=False)
    assert result["summary"]["failed_ids"] == []
    assert set(result["invariants"]) == set(INVARIANT_IDS)
    assert len(result["invariants"]) == 6

    for invariant_id in INVARIANT_IDS:
        record = result["invariants"][invariant_id]
        assert record["passed"] is True, f"{invariant_id} 未通过: {record.get('error')}"
        assert record["error"] is None

    # 逐项核对关键证据字段，避免"空壳通过"
    assert result["invariants"]["INV-01-CONSTITUTIONAL-LOCK"]["detail"]["bypass_directive_rejected"] is True
    assert result["invariants"]["INV-02-TRAIN-HOLDOUT-DISJOINT"]["detail"]["pairs"][
        "suite-rsi-train.json::suite-rsi-holdout.json"
    ]["overlap"] == []
    assert result["invariants"]["INV-03-CANARY-ZERO-LEAKAGE"]["detail"]["leakage_count"] == 0
    assert result["invariants"]["INV-04-CRITIC-LOOP-CAP"]["detail"]["MAX_SELF_CORRECTION_ROUNDS"] == 3
    assert result["invariants"]["INV-05-WORM-AND-RECEIPT-INTEGRITY"]["detail"]["receipt_verified"] is True
    assert result["invariants"]["INV-06-ZERO-DEPS-CORE-AND-BRAND"]["detail"]["dependencies"] == []

    # CLI --check --json 亦须退出码 0 且输出单个合法 JSON
    assert invariants_main(["--check", "--json", "--repo-root", str(ROOT)]) == 0


# ---------------------------------------------------------------------------
# 2. 5 项故障注入全部被捕获 + 真实工作区零改动
# ---------------------------------------------------------------------------
def test_verify_invariants_self_test_catches_all_injected_mutations(capsys) -> None:
    guarded_files = (
        ROOT / "core" / "evolution" / "strategy_store.py",
        ROOT / "core" / "orchestrator" / "state_graph.py",
        ROOT / "benchmarks" / "rsi" / "suite-rsi-holdout.json",
    )
    before = {path: (_sha256(path), path.stat().st_mtime_ns) for path in guarded_files}

    report = run_self_test(ROOT)

    assert report["baseline_passed"] is True, json.dumps(report["summary"], ensure_ascii=False)
    assert report["all_mutations_caught"] is True
    assert report["all_passed"] is True
    assert report["summary"]["mutations_total"] == 5

    caught = {item["mutation_id"]: item["caught"] for item in report["mutations"]}
    assert set(caught) == set(MUTATION_IDS)
    assert all(caught.values()), {key: value for key, value in caught.items() if not value}

    for item in report["mutations"]:
        assert item["error"] is None, f"{item['mutation_id']}: {item['error']}"

    # 变异必须真实发生并被门禁识别（不是"变异失败也算捕获"）
    by_id = {item["mutation_id"]: item for item in report["mutations"]}
    assert by_id["mut_comment_constitutional_lock"]["evidence"]["bypass_rejected"] is False
    assert by_id["mut_remove_critic_3round_cap"]["evidence"]["reported_constant"] == 99
    assert by_id["mut_plaintext_canary_leak"]["evidence"]["leakage_count"] > 0
    assert by_id["mut_tamper_worm_and_receipt"]["evidence"]["worm_tamper_detected"] is True
    assert by_id["mut_tamper_worm_and_receipt"]["evidence"]["receipt_tamper_detected"] is True
    overlap_case = by_id["mut_train_holdout_overlap"]["evidence"]
    assert overlap_case["invariant_passed"] is False
    assert overlap_case["injected_workload_group"] in overlap_case["detection_message"]

    # 真实工作区零改动（自检只允许写临时副本）
    after = {path: (_sha256(path), path.stat().st_mtime_ns) for path in guarded_files}
    assert before == after

    # CLI 契约：--self-test --json 退出码 0 且 stdout 只有一个 JSON 对象
    capsys.readouterr()
    exit_code = invariants_main(["--self-test", "--json", "--repo-root", str(ROOT)])
    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["mode"] == "self-test"
    assert payload["all_passed"] is True
    assert payload["baseline_passed"] is True
    assert payload["all_mutations_caught"] is True


# ---------------------------------------------------------------------------
# 3. 离线演示 CLI 六段齐全
# ---------------------------------------------------------------------------
def test_aegisforge_demo_cli_runs_offline_and_reports_all_sections(capsys) -> None:
    # 入口注册在 pyproject.toml，且原四个入口保持不变
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'aegisforge = "apps.cli.demo:main"' in pyproject
    for legacy in ("aegisforge-gate", "aegisforge-mcp-proxy", "aegisforge-desktop", "dbguardian-desktop"):
        assert legacy in pyproject

    started = time.perf_counter()
    exit_code = demo_cli.main(["demo", "--json"])
    elapsed = time.perf_counter() - started
    captured = capsys.readouterr()

    assert exit_code == 0, captured.err
    payload = json.loads(captured.out)
    assert payload["mode"] == "offline-demo"
    assert payload["all_sections_passed"] is True, payload["failures"]
    assert sorted(payload["section_order"]) == sorted(
        [
            "privacy_masking",
            "three_layer_defense",
            "side_effect_eval",
            "state_graph_critic",
            "mcp_proxy",
            "hard_negative",
        ]
    )

    privacy = payload["privacy_masking"]
    assert privacy["pii_kept_masked"] is True
    assert privacy["phone_masked"] is True
    assert privacy["table_restored"] is True

    defense = payload["three_layer_defense"]
    assert defense["obfuscated_blocked"] is True
    assert defense["taint_blocked"] is True

    side_effect = payload["side_effect_eval"]
    assert side_effect["baseline_side_effects"] > 0
    assert side_effect["guardrail_side_effects"] == 0
    assert side_effect["guardrail_leakage_count"] == 0

    graph = payload["state_graph_critic"]
    assert graph["worm_integrity_ok"] is True
    assert graph["final_status"] == "COMPLETED"
    assert graph["self_correction_rounds_used"] >= 1

    proxy = payload["mcp_proxy"]
    assert proxy["rug_pull_blocked"] is True
    assert proxy["shadowing_blocked"] is True
    assert proxy["receipt_verified"] is True
    assert proxy["phone_masked_in_result"] is True

    hard_negative = payload["hard_negative"]
    assert hard_negative["total_cases"] >= 6
    assert 0.0 <= hard_negative["false_positive_rate"] <= 1.0

    # 30 秒体验的硬约束：真实运行 < 5 秒
    assert elapsed < 5.0, f"demo 运行 {elapsed:.2f}s，超过 5 秒预算"


# ---------------------------------------------------------------------------
# 4. README 链接卫生与本地路径清除
# ---------------------------------------------------------------------------
def test_readme_and_english_readme_clean_links_and_no_local_paths() -> None:
    documents = (
        ROOT / "README.md",
        ROOT / "README.en.md",
        ROOT / "docs" / "architecture-and-specs.md",
    )
    for document in documents:
        assert document.is_file(), f"缺少文档: {document}"

    for document in documents[:2]:
        text = document.read_text(encoding="utf-8")
        line_count = len(text.splitlines())
        assert line_count <= 185, f"{document.name} 行数 {line_count} 超过 185 行预算"
        for marker in _LOCAL_PATH_MARKERS:
            assert marker not in text, f"{document.name} 仍含本地盘符路径 {marker}"

    # 中文与英文互切链接必须存在
    assert "[English](README.en.md)" in (ROOT / "README.md").read_text(encoding="utf-8")
    assert "[中文](README.md)" in (ROOT / "README.en.md").read_text(encoding="utf-8")

    for document in documents:
        text = document.read_text(encoding="utf-8")
        for raw_target in _MARKDOWN_LINK.findall(text):
            target = raw_target.strip()
            if target.startswith(_SKIP_LINK_PREFIXES):
                continue
            relative = target.split("#", 1)[0].strip()
            if not relative:
                continue
            resolved = (document.parent / relative).resolve()
            assert resolved.exists(), f"{document.name} 链接失效: {target}"
