"""G14：诊断结论→提案草案的规则层（纯函数，默认不动作）。"""

from __future__ import annotations

from core.swarm.change import diagnosis_proposal_rule


def test_no_rule_means_no_action() -> None:
    assert diagnosis_proposal_rule({}, {"symptom": "cpu_high"}) is None
    assert diagnosis_proposal_rule({"diagnosis_proposal": {}}, {"symptom": "x"}) is None


def test_disabled_rule_means_no_action() -> None:
    policy = {"diagnosis_proposal": {"enabled": False, "tool_name": "mysql.kill_query"}}
    assert diagnosis_proposal_rule(policy, {"symptom": "cpu_high"}) is None


def test_symptom_must_match_when_configured() -> None:
    policy = {
        "diagnosis_proposal": {
            "enabled": True,
            "symptoms": ["lock_wait"],
            "tool_name": "mysql.kill_query",
        }
    }
    assert diagnosis_proposal_rule(policy, {"symptom": "cpu_high"}) is None
    assert diagnosis_proposal_rule(policy, {"symptom": "lock_wait"}) is not None


def test_matching_rule_returns_draft_without_creating_approval() -> None:
    policy = {
        "diagnosis_proposal": {
            "enabled": True,
            "tool_name": "mysql.kill_query",
            "params": {"max_affected_rows": 1},
        }
    }
    draft = diagnosis_proposal_rule(policy, {"code": "lock_wait"})
    assert draft == {
        "tool_name": "mysql.kill_query",
        "params": {"max_affected_rows": 1},
    }


def test_missing_tool_name_is_rejected() -> None:
    policy = {"diagnosis_proposal": {"enabled": True, "symptoms": []}}
    assert diagnosis_proposal_rule(policy, {"symptom": "x"}) is None


def test_params_default_to_empty_mapping() -> None:
    policy = {"diagnosis_proposal": {"enabled": True, "tool_name": "mysql.explain"}}
    draft = diagnosis_proposal_rule(policy, {"symptom": "slow_query"})
    assert draft == {"tool_name": "mysql.explain", "params": {}}
