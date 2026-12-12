"""G23：Planner 跨维度观测步数强化提示（默认关闭，显式配置才生效）。"""

from __future__ import annotations

from core.agent.planner import Planner
from core.config import Settings
from core.tools.registry import ToolRegistry


def _planner(**kwargs) -> Planner:
    return Planner(object(), ToolRegistry(), max_steps=4, **kwargs)


def test_default_planner_keeps_generic_hint() -> None:
    prompt = _planner(max_tool_calls=4)._system_prompt("assess")
    assert "多维度交叉核验" in prompt
    assert "强化要求" not in prompt


def test_explicit_observation_count_adds_stronger_hint() -> None:
    prompt = _planner(
        max_tool_calls=4, cross_domain_min_observations=2
    )._system_prompt("assess")
    assert "强化要求" in prompt
    assert "至少完成 2 次" in prompt
    # 原有 tool_calls >= 2 门槛保持不变。
    assert "当前工具预算 >= 2" in prompt


def test_hint_is_not_added_when_budget_is_insufficient() -> None:
    over_budget = _planner(
        max_tool_calls=2, cross_domain_min_observations=3
    )._system_prompt("assess")
    no_budget = _planner(
        max_tool_calls=1, cross_domain_min_observations=2
    )._system_prompt("assess")
    assert "强化要求" not in over_budget
    assert "强化要求" not in no_budget


def test_settings_default_is_disabled() -> None:
    field = Settings.model_fields["agent_planner_cross_domain_min_observations"]
    assert field.default == 0
    assert any(getattr(item, "ge", None) == 0 for item in field.metadata)
    assert any(getattr(item, "le", None) == 5 for item in field.metadata)