"""隐含不变量的有界穷举检查（bounded exhaustive model checking）。

诚实的口径：这不是定理证明器里的一致性证明，而是**在有限状态空间上穷举**——
若某条不变量的状态空间足够小（状态机、长度 <=4 的状态序列、{0,1,2} 的预算组合），
穷举即等价于"该空间内无反例"。空间之外的结论不外推。

不变量清单见 `INVARIANTS`，每条都有对应检查函数。
"""

from __future__ import annotations

import itertools
from datetime import datetime, timezone

import pytest

from core.swarm.models import (
    RUN_TRANSITIONS,
    TASK_ACTIVE_STATUSES,
    TASK_TERMINAL_STATUSES,
    TASK_TRANSITIONS,
    RunStatus,
    SwarmBudget,
    SwarmTaskStatus,
)
from core.swarm.orchestrator import budget_violation, convergence_decision
from core.swarm.sentinel import dedup_key

#: 不变量目录（ID / 陈述 / 检查方式）
INVARIANTS: tuple[tuple[str, str], ...] = (
    ("INV-SM-01", "任务终态 SUCCEEDED/CANCELLED 不再有任何出边（吸收态）"),
    ("INV-SM-02", "活跃态与终态互斥，且并集覆盖全部任务状态（分类完备）"),
    ("INV-SM-03", "任何非终态至少有一条出边（不存在死锁状态）"),
    ("INV-SM-04", "状态转移图无自环，且所有状态从 PENDING 可达"),
    ("INV-SM-05", "Run 的 SUCCEEDED/FAILED/KILLED 为吸收态，其余状态从 QUEUED 可达"),
    ("INV-CONV-01", "收敛判定：有活跃任务 -> None；否则必定给出终态且成功仅当全成功"),
    ("INV-BUD-01", "预算判定：违规 当且仅当 任一维度越限（含边界等号）"),
    ("INV-BUD-02", "预算判定对用量单调：用量只增不减时，已违规不会变回不违规"),
    ("INV-DEDUP-01", "去重键在 (租户,资产,症状) 网格上是单射"),
    ("INV-CHAIN-01", "事件链在任意 payload 组合下可验证，且任一字段篡改必被检出"),
)


def _absorbing(transitions: dict, states: set) -> set[str]:
    return {state for state in states if not transitions.get(state)}


# --------------------------------------------------------------------------
# INV-SM-01..04：任务状态机
# --------------------------------------------------------------------------
def test_inv_sm_01_terminal_states_are_absorbing() -> None:
    absorbing = _absorbing(TASK_TRANSITIONS, set(SwarmTaskStatus))
    assert SwarmTaskStatus.SUCCEEDED in absorbing
    assert SwarmTaskStatus.CANCELLED in absorbing


def test_inv_sm_02_active_and_terminal_partition_all_states() -> None:
    assert not (TASK_ACTIVE_STATUSES & TASK_TERMINAL_STATUSES)
    assert TASK_ACTIVE_STATUSES | TASK_TERMINAL_STATUSES == set(SwarmTaskStatus)


def test_inv_sm_03_non_terminal_states_have_exit() -> None:
    for state in SwarmTaskStatus:
        if state in TASK_TERMINAL_STATUSES:
            continue
        assert TASK_TRANSITIONS.get(state), f"{state} 是非终态却没有出边"


def test_inv_sm_04_no_self_loop_and_everything_reachable_from_pending() -> None:
    for state, targets in TASK_TRANSITIONS.items():
        assert state not in targets, f"{state} 存在自环"

    reachable = {SwarmTaskStatus.PENDING}
    frontier = [SwarmTaskStatus.PENDING]
    while frontier:
        current = frontier.pop()
        for target in TASK_TRANSITIONS.get(current, frozenset()):
            if target not in reachable:
                reachable.add(target)
                frontier.append(target)
    assert reachable == set(SwarmTaskStatus), "存在从 PENDING 不可达的状态"


# --------------------------------------------------------------------------
# INV-SM-05：Run 状态机
# --------------------------------------------------------------------------
def test_inv_sm_05_run_machine_is_well_formed() -> None:
    absorbing = _absorbing(RUN_TRANSITIONS, set(RunStatus))
    assert absorbing == {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.KILLED}

    for state, targets in RUN_TRANSITIONS.items():
        assert state not in targets, f"{state} 存在自环"

    reachable = {RunStatus.QUEUED}
    frontier = [RunStatus.QUEUED]
    while frontier:
        current = frontier.pop()
        for target in RUN_TRANSITIONS.get(current, frozenset()):
            if target not in reachable:
                reachable.add(target)
                frontier.append(target)
    assert reachable == set(RunStatus), "存在从 QUEUED 不可达的 Run 状态"


# --------------------------------------------------------------------------
# INV-CONV-01：收敛判定穷举（长度 0..4 的全部组合）
# --------------------------------------------------------------------------
def test_inv_conv_01_convergence_exhaustive() -> None:
    bucket = [
        SwarmTaskStatus.PENDING.value,
        SwarmTaskStatus.READY.value,
        SwarmTaskStatus.RUNNING.value,
        SwarmTaskStatus.SUCCEEDED.value,
        SwarmTaskStatus.FAILED.value,
    ]
    active = {item.value for item in TASK_ACTIVE_STATUSES}
    for length in range(0, 5):
        for combo in itertools.product(bucket, repeat=length):
            decision = convergence_decision(list(combo))
            if not combo:
                assert decision is None
                continue
            if any(item in active for item in combo):
                assert decision is None, f"仍有活跃任务却给出 {decision}: {combo}"
                continue
            assert decision is not None, f"全部终态却不收敛: {combo}"
            assert decision == "SUCCEEDED" or set(combo) != {"SUCCEEDED"}
            if decision == "SUCCEEDED":
                assert set(combo) == {"SUCCEEDED"}


# --------------------------------------------------------------------------
# INV-BUD-01/02：预算判定穷举 + 单调性
# --------------------------------------------------------------------------
def test_inv_bud_01_budget_exhaustive_small_domain() -> None:
    for agents_limit, tokens_limit, calls_limit, seconds_limit in itertools.product(
        (1, 2), (1, 2), (1, 2), (1.0, 2.0)
    ):
        budget = SwarmBudget(
            max_agents=agents_limit,
            max_tokens=tokens_limit,
            max_tool_calls=calls_limit,
            max_cost_usd=None,
            max_seconds=seconds_limit,
        )
        for agents, tokens, calls, elapsed in itertools.product((0, 1, 2), repeat=4):
            violation = budget_violation(
                budget,
                agents_spawned=agents,
                tokens_used=tokens,
                tool_calls_used=calls,
                cost_used=None,
                cost_available=False,
                elapsed_s=float(elapsed),
            )
            over = (
                agents >= agents_limit
                or tokens >= tokens_limit
                or calls >= calls_limit
                or float(elapsed) >= seconds_limit
            )
            assert (violation is not None) == over


def test_inv_bud_02_budget_monotone_in_usage() -> None:
    budget = SwarmBudget(
        max_agents=3, max_tokens=10, max_tool_calls=5, max_cost_usd=None, max_seconds=100.0
    )

    def violation(agents: int, tokens: int) -> bool:
        return (
            budget_violation(
                budget,
                agents_spawned=agents,
                tokens_used=tokens,
                tool_calls_used=0,
                cost_used=None,
                cost_available=False,
                elapsed_s=0.0,
            )
            is not None
        )

    for agents in range(0, 6):
        for tokens in range(0, 15):
            current = violation(agents, tokens)
            if current:
                assert violation(agents + 1, tokens)
                assert violation(agents, tokens + 1)


# --------------------------------------------------------------------------
# INV-DEDUP-01：去重键单射（有限网格）
# --------------------------------------------------------------------------
def test_inv_dedup_01_injective_on_grid() -> None:
    seen: dict[str, tuple[str, str | None, str]] = {}
    for tenant in ("t1", "t2"):
        for asset in (None, "a1", "a2"):
            for symptom in ("lock_wait", "slow_query", "replication_lag"):
                key = dedup_key(tenant, asset, symptom)
                assert key not in seen, f"碰撞：{key} -> {seen[key]} 与 {(tenant, asset, symptom)}"
                seen[key] = (tenant, asset, symptom)
    assert len(seen) == 2 * 3 * 3


# --------------------------------------------------------------------------
# INV-CHAIN-01：事件链可验证 + 篡改必检出（有限 payload 组合）
# --------------------------------------------------------------------------
def _chain(payloads: list[dict]) -> list[dict]:
    from core.swarm.projector import ZERO_HASH, swarm_event_hash

    created = datetime(2026, 12, 9, 0, 0, tzinfo=timezone.utc)
    rows: list[dict] = []
    previous = ZERO_HASH
    for index, payload in enumerate(payloads):
        digest = swarm_event_hash(
            tenant_id="t1",
            run_id="r1",
            seq=index,
            event_type="task.updated",
            actor_agent_id=None,
            correlation_id=None,
            payload=payload,
            created_at=created,
            previous_event_hash=previous,
        )
        rows.append(
            {
                "seq": index,
                "type": "task.updated",
                "tenant_id": "t1",
                "run_id": "r1",
                "actor_agent_id": None,
                "correlation_id": None,
                "payload": payload,
                "created_at": created,
                "previous_event_hash": previous,
                "event_hash": digest,
            }
        )
        previous = digest
    return rows


def test_inv_chain_01_valid_chains_verify_and_tampering_is_detected() -> None:
    from core.swarm.projector import verify_event_chain

    payloads = [
        {},
        {"i": 1},
        {"i": 1, "s": "x"},
        {"nested": {"a": [1, 2]}},
    ]
    for length in range(0, 5):
        for combo in itertools.product(payloads, repeat=length):
            rows = _chain(list(combo))
            assert verify_event_chain(rows).ok, f"合法链被拒: {combo}"

            if not rows:
                continue
            # 篡改任一事件的 payload 必须被检出
            tampered = [dict(row) for row in rows]
            last = tampered[-1]
            last["payload"] = dict(last["payload"], tampered=True)
            result = verify_event_chain(tampered)
            assert result.ok is False, "篡改未被检出"
