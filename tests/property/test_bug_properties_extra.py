"""补充属性测试：G07 成本不估算、G22 系统 Principal 精确匹配、G13 哨兵规则不变量。

与 test_bug_properties.py 同范式：断言"对所有合法输入成立"，回归时 Hypothesis 给出最小反例。
运行：``pytest tests/property -q``
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from core.swarm.orchestrator import (
    SYSTEM_PRINCIPALS,
    SYSTEM_SCHEDULER_USER_ID,
    SYSTEM_SENTINEL_USER_ID,
)
from core.swarm.runtime import compute_cost
from core.swarm.sentinel import (
    DEFAULT_CONSECUTIVE,
    STORM_LIMIT,
    STORM_WINDOW_S,
    SentinelRule,
)

FAST = settings(
    max_examples=80,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

PRICE = st.floats(min_value=0.0, max_value=1000.0, allow_nan=False, allow_infinity=False)
TOKENS = st.integers(min_value=0, max_value=10**7)


# --------------------------------------------------------------------------
# BUG-G07：成本在单价缺失时被估算，或已知/未知成本混算（INV-06）
# --------------------------------------------------------------------------
@FAST
@given(prompt=TOKENS, completion=TOKENS, input_price=PRICE)
def test_g07_missing_output_price_never_estimates(
    prompt: int, completion: int, input_price: float
) -> None:
    usage = {"prompt_tokens": prompt, "completion_tokens": completion}
    assert (
        compute_cost(usage, input_price_per_1k=input_price, output_price_per_1k=None)
        is None
    ), "输出单价缺失时必须返回 None，绝不估算"


@FAST
@given(prompt=TOKENS, completion=TOKENS)
def test_g07_missing_both_prices_never_estimates(prompt: int, completion: int) -> None:
    usage = {"prompt_tokens": prompt, "completion_tokens": completion}
    assert (
        compute_cost(usage, input_price_per_1k=None, output_price_per_1k=None) is None
    )


@FAST
@given(prompt=TOKENS, completion=TOKENS, input_price=PRICE, output_price=PRICE)
def test_g07_cost_matches_formula_and_is_nonnegative(
    prompt: int, completion: int, input_price: float, output_price: float
) -> None:
    usage = {"prompt_tokens": prompt, "completion_tokens": completion}
    got = compute_cost(
        usage,
        input_price_per_1k=input_price,
        output_price_per_1k=output_price,
    )
    assert got is not None
    assert got >= 0, "成本不得为负"
    expected = round(
        prompt / 1000.0 * input_price + completion / 1000.0 * output_price, 4
    )
    assert got == expected, "成本必须严格等于公布单价公式"


@FAST
@given(prompt=TOKENS, extra=st.integers(min_value=0, max_value=10**6), price=PRICE)
def test_g07_cost_monotonic_in_tokens(prompt: int, extra: int, price: float) -> None:
    base = compute_cost(
        {"prompt_tokens": prompt, "completion_tokens": 0},
        input_price_per_1k=price,
        output_price_per_1k=price,
    )
    more = compute_cost(
        {"prompt_tokens": prompt + extra, "completion_tokens": 0},
        input_price_per_1k=price,
        output_price_per_1k=price,
    )
    assert base is not None and more is not None
    assert more >= base, "token 增加时成本不得下降"


@given(price=PRICE)
def test_g07_empty_or_none_usage_returns_none(price: float) -> None:
    assert compute_cost({}, input_price_per_1k=price, output_price_per_1k=price) is None
    assert compute_cost(None, input_price_per_1k=price, output_price_per_1k=price) is None


# --------------------------------------------------------------------------
# BUG-G22：系统 Principal 被前缀/变体冒用，权限边界不一致
# --------------------------------------------------------------------------
def test_g22_system_principals_exact_set() -> None:
    assert SYSTEM_PRINCIPALS == {"system:scheduler", "system:sentinel"}
    assert SYSTEM_SCHEDULER_USER_ID in SYSTEM_PRINCIPALS
    assert SYSTEM_SENTINEL_USER_ID in SYSTEM_PRINCIPALS


@FAST
@given(st.text(max_size=40))
def test_g22_approximate_principals_never_match(candidate: str) -> None:
    official = {SYSTEM_SCHEDULER_USER_ID, SYSTEM_SENTINEL_USER_ID}
    if candidate not in official:
        assert candidate not in SYSTEM_PRINCIPALS, "系统 Principal 必须精确匹配"


@pytest.mark.parametrize(
    "variant",
    [
        "system:scheduler ",
        " system:scheduler",
        "SYSTEM:SCHEDULER",
        "system:scheduler:extra",
        "system:sentinel\n",
        "system",
        "system:",
    ],
)
def test_g22_whitespace_and_case_variants_rejected(variant: str) -> None:
    assert variant not in SYSTEM_PRINCIPALS


# --------------------------------------------------------------------------
# BUG-G13：哨兵规则被意外放宽（连续轮数、熔断阈值、不可变性）
# --------------------------------------------------------------------------
def test_g13_rule_defaults_are_frozen_constants() -> None:
    assert DEFAULT_CONSECUTIVE == 2, "默认需连续 2 轮确认，避免抖动误报"
    assert STORM_LIMIT == 20
    assert STORM_WINDOW_S == 60


@FAST
@given(
    consecutive=st.integers(min_value=1, max_value=10),
    threshold=st.floats(min_value=0.0, max_value=1e6, allow_nan=False, allow_infinity=False),
)
def test_g13_rule_keeps_configured_values_and_is_immutable(
    consecutive: int, threshold: float
) -> None:
    rule = SentinelRule(
        code="cpu_high",
        symptom="cpu",
        tool_name="read_cpu",
        extract=lambda data: 0.0,
        threshold=threshold,
        consecutive=consecutive,
    )
    assert rule.consecutive == consecutive
    assert rule.threshold == threshold
    with pytest.raises(FrozenInstanceError):
        rule.threshold = threshold + 1  # type: ignore[misc]
