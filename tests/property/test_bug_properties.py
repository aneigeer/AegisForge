"""把本轮修复的 Bug 逐条转成属性测试（Hypothesis）。

每个测试名对应一个真实缺陷（编号见 Wave 记录）。属性是"对所有合法输入都成立"的断言，
不是把当年的复现步骤再跑一遍；一旦回归，Hypothesis 会给最小反例。

运行：``pytest tests/property -q``
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from core.security.canonical import canonical_digest
from core.swarm.change import (
    blast_radius_allows,
    change_window_allows,
    error_budget_allows,
)
from core.swarm.models import (
    RUN_TRANSITIONS,
    TASK_ACTIVE_STATUSES,
    TASK_TERMINAL_STATUSES,
    TASK_TRANSITIONS,
    RunStatus,
    SwarmTaskStatus,
    db_now,
)
from core.swarm.orchestrator import (
    NON_RETRYABLE_ROLES,
    RETRYABLE_ERROR_CODES,
    _event_payload,
    budget_violation,
    convergence_decision,
    retry_decision,
)
from core.swarm.quota import SwarmDailyQuota
from core.swarm.sentinel import count_waiting_locks, dedup_key
from core.swarm.sla import compute_sla
from core.swarm.models import SwarmBudget

FAST = settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)

ALL_TASK_STATUSES = [status.value for status in SwarmTaskStatus]
TERMINALS = [status.value for status in TASK_TERMINAL_STATUSES]
ACTIVES = [status.value for status in TASK_ACTIVE_STATUSES]


# --------------------------------------------------------------------------
# BUG-G01：全部任务终态后 Run 仍卡在 RUNNING（不收敛）
# --------------------------------------------------------------------------
@FAST
@given(st.lists(st.sampled_from(ALL_TASK_STATUSES), min_size=0, max_size=6))
def test_bug_g01_convergence_is_total_and_sound(statuses: list[str]) -> None:
    decision = convergence_decision(statuses)
    if not statuses:
        assert decision is None, "没有任务时无收敛可言"
        return
    has_active = any(item in ACTIVES for item in statuses)
    assert (decision is None) == has_active, "收敛与否必须只取决于是否存在活跃任务"
    if decision is not None:
        assert decision in ("SUCCEEDED", "FAILED", "NEEDS_RECONCILIATION")
        if decision == "SUCCEEDED":
            assert set(statuses) == {"SUCCEEDED"}, "只有全成功才能判成功"
        if any(item in ("FAILED", "BLOCKED", "CANCELLED") for item in statuses):
            assert decision != "SUCCEEDED", "存在失败任务时绝不允许判成功"


# --------------------------------------------------------------------------
# BUG-G02：预算门禁可被"先 spawn 后拦截"绕过
# --------------------------------------------------------------------------
@FAST
@given(
    max_agents=st.integers(min_value=1, max_value=8),
    max_tokens=st.integers(min_value=0, max_value=1000),
    max_calls=st.integers(min_value=1, max_value=50),
    max_seconds=st.floats(min_value=1.0, max_value=600.0),
    agents=st.integers(min_value=0, max_value=12),
    tokens=st.integers(min_value=0, max_value=2000),
    calls=st.integers(min_value=0, max_value=80),
    elapsed=st.floats(min_value=0.0, max_value=900.0),
)
def test_bug_g02_budget_gate_is_sound(
    max_agents: int,
    max_tokens: int,
    max_calls: int,
    max_seconds: float,
    agents: int,
    tokens: int,
    calls: int,
    elapsed: float,
) -> None:
    budget = SwarmBudget(
        max_agents=max_agents,
        max_tokens=max_tokens,
        max_tool_calls=max_calls,
        max_seconds=max_seconds,
        max_cost_usd=None,
    )
    violation = budget_violation(
        budget,
        agents_spawned=agents,
        tokens_used=tokens,
        tool_calls_used=calls,
        cost_used=None,
        cost_available=False,
        elapsed_s=elapsed,
    )
    over_agents = agents >= max_agents
    over_tokens = max_tokens > 0 and tokens >= max_tokens
    over_calls = calls >= max_calls
    over_time = elapsed >= max_seconds
    assert (violation is not None) == (
        over_agents or over_tokens or over_calls or over_time
    ), "任何维度越限都必须产出违规，且未越限不得误报"
    if violation is not None:
        assert violation["dimension"] in {
            "max_agents",
            "max_tokens",
            "max_tool_calls",
            "max_seconds",
        }


# --------------------------------------------------------------------------
# BUG-G04：重试无界 / 写操作被自动重试 / 退避非单调
# --------------------------------------------------------------------------
@FAST
@given(
    role=st.sampled_from(sorted(NON_RETRYABLE_ROLES) + ["DB_SPECIALIST", "CRITIC", ""]),
    attempt=st.integers(min_value=-5, max_value=10),
    max_attempts=st.integers(min_value=-2, max_value=6),
    error_code=st.sampled_from(
        sorted(RETRYABLE_ERROR_CODES) + ["POLICY_DENIED", "", "UNKNOWN_OUTCOME"]
    ),
)
def test_bug_g04_retry_bounds(
    role: str, attempt: int, max_attempts: int, error_code: str
) -> None:
    retry, delay = retry_decision(
        role=role, attempt=attempt, max_attempts=max_attempts, error_code=error_code
    )
    if role in NON_RETRYABLE_ROLES:
        assert (retry, delay) == (False, 0), "写角色永远不得自动重试"
    if error_code not in RETRYABLE_ERROR_CODES:
        assert retry is False, "非瞬态错误不得重试"
    if retry:
        assert attempt < max_attempts
        assert 0 < delay <= 300, "退避必须有界（<=300s）"
    else:
        assert delay == 0


@FAST
@given(
    attempt=st.integers(min_value=1, max_value=8),
    step=st.integers(min_value=1, max_value=3),
)
def test_bug_g04_backoff_is_monotonic(attempt: int, step: int) -> None:
    first = retry_decision(
        role="DB_SPECIALIST", attempt=attempt, max_attempts=99, error_code="MODEL_TIMEOUT"
    )
    later = retry_decision(
        role="DB_SPECIALIST",
        attempt=attempt + step,
        max_attempts=99,
        error_code="MODEL_TIMEOUT",
    )
    assert first[0] and later[0]
    assert later[1] >= first[1], "重试次数越大，退避不得变小"


# --------------------------------------------------------------------------
# BUG-EVENT-FLOAT：事件 payload 含浮点导致哈希链拒绝
# --------------------------------------------------------------------------
JSON_SCALARS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-10**6, max_value=10**6),
    st.floats(allow_nan=False, allow_infinity=False, width=32),
    st.text(max_size=12),
)


def _nested(depth: int) -> st.SearchStrategy[Any]:
    if depth == 0:
        return JSON_SCALARS
    return st.one_of(
        JSON_SCALARS,
        st.lists(_nested(depth - 1), max_size=3),
        st.dictionaries(st.text(max_size=6), _nested(depth - 1), max_size=3),
    )


@FAST
@given(_nested(3))
def test_bug_event_payload_is_digestible(value: Any) -> None:
    safe = _event_payload(value)
    canonical_digest({"payload": safe})  # 不得抛 CanonicalizationError
    assert _event_payload(safe) == safe, "规约必须幂等"


# --------------------------------------------------------------------------
# BUG-BUDGET-ZERO：max_tokens=0 被误判为"已耗尽"
# --------------------------------------------------------------------------
@FAST
@given(
    run_max_tokens=st.integers(min_value=0, max_value=1000),
    used=st.integers(min_value=0, max_value=900),
    agent_max=st.integers(min_value=1, max_value=500),
)
def test_bug_budget_zero_means_unlimited(
    run_max_tokens: int, used: int, agent_max: int
) -> None:
    from core.swarm.runtime import AgentRuntime

    runtime = AgentRuntime.__new__(AgentRuntime)
    runtime._settings = type(  # type: ignore[attr-defined]
        "S",
        (),
        {
            "agent_max_tokens": agent_max,
            "agent_max_steps": 8,
            "agent_max_tool_calls": 10,
            "agent_max_model_calls": 20,
            "agent_max_seconds": 300.0,
        },
    )()
    state = {
        "budget_json": json.dumps(
            {"max_tokens": run_max_tokens, "max_tool_calls": 10, "max_seconds": 600.0}
        ),
        "tokens_used": used,
        "tool_calls_used": 0,
        "started_at": db_now(),
    }
    budget = runtime._remaining_budget("t1", "r1", state)  # type: ignore[attr-defined]
    cap = run_max_tokens if run_max_tokens > 0 else agent_max
    if cap - used <= 0:
        assert budget is None, "真正耗尽时必须返回 None"
    else:
        assert budget is not None and 1 <= budget.max_tokens <= agent_max


# --------------------------------------------------------------------------
# BUG-CRITIC-LOOP：CRITIC 无限驳回（无升级）
# --------------------------------------------------------------------------
def test_bug_critic_loop_is_bounded() -> None:
    from core.swarm.resident_agents import CRITIC_MAX_ATTEMPTS

    assert CRITIC_MAX_ATTEMPTS >= 1
    # 升级发生在第 CRITIC_MAX_ATTEMPTS 次驳回，因此重试预算必须 >= 该值
    assert CRITIC_MAX_ATTEMPTS <= 3, "规格限定自愈 <=3 轮"


# --------------------------------------------------------------------------
# BUG-CHANGE-WINDOW：非法时区/跨零点窗口判定错误
# --------------------------------------------------------------------------
KNOWN_REASONS = {
    "no_change_window",
    "in_change_window",
    "change_window_closed",
    "change_window_day_closed",
    "change_window_invalid",
    "change_window_timezone_invalid",
    "change_window_days_invalid",
    "change_window_time_invalid",
}


@FAST
@given(
    tz=st.sampled_from(["UTC", "Asia/Shanghai", "Mars/Olympus", "", "UTC+8"]),
    start=st.sampled_from(["00:00", "01:00", "23:00", "25:00", "x"]),
    end=st.sampled_from(["23:59", "05:00", "00:30", "bad"]),
    day=st.sampled_from([0, 1, 2, 3, 4, 5, 6]),
    now_offset=st.integers(min_value=0, max_value=47),
)
def test_bug_change_window_reasons_are_closed(
    tz: str, start: str, end: str, day: int, now_offset: int
) -> None:
    policy = {
        "change_window": {
            "days": [day],
            "start": start,
            "end": end,
            "timezone": tz,
        }
    }
    now = datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(hours=now_offset)
    allowed, reason = change_window_allows(policy, now=now)
    assert reason in KNOWN_REASONS, f"未知原因码：{reason}"
    if tz in ("Mars/Olympus", "", "UTC+8"):
        assert allowed is False, "时区非法必须 fail closed"
    if start == "25:00" or end == "bad":
        assert allowed is False, "时间格式非法必须 fail closed"


# --------------------------------------------------------------------------
# BUG-BLAST-RADIUS：阈值判断非单调（放大影响反而放行）
# --------------------------------------------------------------------------
@FAST
@given(
    rows=st.integers(min_value=0, max_value=500),
    delta=st.integers(min_value=0, max_value=500),
    max_rows=st.integers(min_value=1, max_value=500),
)
def test_bug_blast_radius_is_monotonic(rows: int, delta: int, max_rows: int) -> None:
    policy = {"blast_radius": {"max_rows": max_rows, "max_instances": 1, "max_estimated_lock_wait_ms": 0}}
    small, _ = blast_radius_allows(
        policy, estimated_rows=rows, estimated_instances=1, estimated_lock_wait_ms=0
    )
    large, _ = blast_radius_allows(
        policy,
        estimated_rows=rows + delta,
        estimated_instances=1,
        estimated_lock_wait_ms=0,
    )
    assert not (small is False and large is True), "影响面变大不可能反而被放行"


# --------------------------------------------------------------------------
# BUG-DEDUP：去重键不稳定 → 重复建 Run
# --------------------------------------------------------------------------
@FAST
@given(
    tenant=st.text(min_size=1, max_size=16),
    asset=st.one_of(st.none(), st.text(min_size=1, max_size=16)),
    symptom=st.sampled_from(["lock_wait", "slow_query", "replication_lag"]),
)
def test_bug_dedup_key_is_deterministic(tenant: str, asset: str | None, symptom: str) -> None:
    first = dedup_key(tenant, asset, symptom)
    assert first == dedup_key(tenant, asset, symptom)
    assert len(first) == 32 and all(c in "0123456789abcdef" for c in first)


@FAST
@given(
    a=st.text(min_size=1, max_size=8),
    b=st.text(min_size=1, max_size=8),
)
def test_bug_dedup_distinguishes_assets(a: str, b: str) -> None:
    if a == b:
        return
    assert dedup_key("t", a, "lock_wait") != dedup_key("t", b, "lock_wait")


# --------------------------------------------------------------------------
# BUG-PAGING：2000 条上限导致回放截断 / 翻页重复
# --------------------------------------------------------------------------
ROWS = st.lists(st.integers(min_value=0, max_value=10**6), min_size=0, max_size=40,
                unique=True).map(sorted)


@FAST
@given(seqs=ROWS, page=st.integers(min_value=1, max_value=7), start=st.integers(min_value=-1, max_value=20))
def test_bug_paging_has_no_gap_or_duplicate(seqs: list[int], page: int, start: int) -> None:
    from core.swarm.projector import SwarmEventStore

    rows = [{"seq": value, "type": "x", "payload": {"i": value}} for value in seqs]

    class _Store:
        def list_after(self, *, after_seq: int, limit: int, **kwargs: Any):
            return [row for row in rows if row["seq"] > after_seq][:limit]

    walked = list(
        SwarmEventStore.iter_after(_Store(), tenant_id="t", run_id="r",
                                   after_seq=start, page_size=page)  # type: ignore[arg-type]
    )
    expected = [row for row in rows if row["seq"] > start]
    assert [row["seq"] for row in walked] == [row["seq"] for row in expected]
    assert len({row["seq"] for row in walked}) == len(walked), "翻页不得重复"


# --------------------------------------------------------------------------
# BUG-SNAPSHOT：回放越过目标 seq（把未来事件算进历史）
# --------------------------------------------------------------------------
@FAST
@given(total=st.integers(min_value=1, max_value=30), target=st.integers(min_value=0, max_value=30))
def test_bug_snapshot_stops_at_target(total: int, target: int) -> None:
    from core.swarm.projector import SwarmProjector

    rows = [
        {
            "seq": i,
            "type": "task.updated",
            "payload": {"swarm_task_id": f"t{i}", "node_key": f"n{i}", "status": "READY"},
            "created_at": "2026-12-01T00:00:00Z",
        }
        for i in range(total)
    ]

    class _Events:
        def list_after(self, *, after_seq: int, limit: int, **kwargs: Any):
            return [row for row in rows if row["seq"] > after_seq][:limit]

        def iter_after(self, **kwargs: Any):
            from core.swarm.projector import SwarmEventStore

            return SwarmEventStore.iter_after(self, **kwargs)  # type: ignore[arg-type]

    projector = SwarmProjector.__new__(SwarmProjector)
    projector._events = _Events()  # type: ignore[attr-defined]
    graph = projector.snapshot_at(tenant_id="t", run_id="r", seq=target)
    expected = min(target + 1, total)
    assert len(graph.tasks) == expected, "只能应用 seq<=目标 的事件"


# --------------------------------------------------------------------------
# BUG-SLA：无 Run 时把成功率写成 0 / 成本写成 0
# --------------------------------------------------------------------------
@FAST
@given(
    statuses=st.lists(
        st.sampled_from(["SUCCEEDED", "FAILED", "KILLED", "NEEDS_RECONCILIATION", "RUNNING"]),
        max_size=8,
    ),
    cost_flags=st.lists(st.booleans(), max_size=8),
)
def test_bug_sla_bounds_and_unknown(statuses: list[str], cost_flags: list[bool]) -> None:
    start = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    rows = []
    for index, status in enumerate(statuses):
        known = cost_flags[index] if index < len(cost_flags) else False
        rows.append(
            {
                "status": status,
                "started_at": start,
                "ended_at": start + timedelta(seconds=index + 1),
                "tokens_used": index,
                "tool_calls_used": 1,
                "cost_used": 0.1 if known else None,
                "cost_available": 1 if known else 0,
            }
        )
    result = compute_sla(rows)
    if not rows:
        assert result["success_rate"] is None and result["sla_met"] is None
    else:
        assert 0.0 <= result["success_rate"] <= 1.0
    if not any(row["cost_available"] for row in rows):
        assert result["cost_usd"] is None, "成本全未知时不得回 0"
    else:
        assert result["cost_usd"] is not None and result["cost_usd"] >= 0


# --------------------------------------------------------------------------
# BUG-QUOTA：配额耗尽仍放行 / 成本未知误杀
# --------------------------------------------------------------------------
class _QuotaClient:
    def __init__(self, tokens: int, cost: float | None, known: int) -> None:
        self.tokens, self.cost, self.known = tokens, cost, known

    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
        return [{"tokens": self.tokens, "cost": self.cost, "cost_rows": self.known}]


@FAST
@given(
    tokens=st.integers(min_value=0, max_value=500),
    limit=st.integers(min_value=1, max_value=500),
    cost=st.one_of(st.none(), st.floats(min_value=0, max_value=5, allow_nan=False)),
    known=st.integers(min_value=0, max_value=1),
    cost_limit=st.one_of(st.none(), st.floats(min_value=0.01, max_value=5, allow_nan=False)),
)
def test_bug_quota_never_allows_when_exhausted(
    tokens: int,
    limit: int,
    cost: float | None,
    known: int,
    cost_limit: float | None,
) -> None:
    quota = SwarmDailyQuota(
        _QuotaClient(tokens, cost, known), "t1", max_tokens=limit, max_cost_usd=cost_limit
    )
    exhausted_tokens = tokens >= limit
    exhausted_cost = bool(known) and cost is not None and cost_limit is not None and cost >= cost_limit
    try:
        quota.before_call()
        assert not (exhausted_tokens or exhausted_cost), "已耗尽必须拒绝"
    except Exception:  # noqa: BLE001 - 只关心是 QuotaExceededError
        assert exhausted_tokens or exhausted_cost, "未耗尽不得误杀"


# --------------------------------------------------------------------------
# BUG-AUTO-APPROVE：默认关闭时必须拒绝任何自动授信请求
# --------------------------------------------------------------------------
@FAST
@given(data=st.data())
def test_bug_auto_approve_denied_by_default(data: st.DataObject) -> None:
    from core.security.models import Principal
    from core.security.roles import Role
    from core.swarm.change import SwarmChangeService
    from tests.unit.test_swarm_wave4 import _Events, _GateClient

    service, events = SwarmChangeService(
        client=_GateClient(),  # type: ignore[arg-type]
        tasks=object(),  # type: ignore[arg-type]
        approvals=object(),  # type: ignore[arg-type]
        orchestrator=object(),  # type: ignore[arg-type]
        audit=object(),  # type: ignore[arg-type]
        auto_approve_enabled=False,
    ), _Events()
    service._events = events  # type: ignore[attr-defined]
    params = data.draw(
        st.fixed_dictionaries(
            {},
            optional={
                "auto_approve": st.booleans(),
                "l4_auto": st.booleans(),
                "risk_level": st.sampled_from(["R0", "R1", "R2", "R3"]),
            },
        )
    )
    requested = bool(params.get("auto_approve") or params.get("l4_auto"))
    principal = Principal(user_id="u", tenant_id="t1", roles=(Role.OPERATOR,))
    if requested:
        with pytest.raises(Exception):
            service._enforce_auto_approve(
                principal=principal,
                run_id="r1",
                tool_name="mysql.kill_query",
                params=params,
                policy={"auto_approve": {"enabled": True}},
            )
        assert "change.auto_approve_denied" in events.types()
    else:
        service._enforce_auto_approve(
            principal=principal,
            run_id="r1",
            tool_name="mysql.kill_query",
            params=params,
            policy={"auto_approve": {"enabled": True}},
        )
        assert events.types() == []


# --------------------------------------------------------------------------
# BUG-TRIAGE：事件负载丢失导致定级退化成 P3
# --------------------------------------------------------------------------
@FAST
@given(
    symptom=st.text(max_size=12),
    asset=st.one_of(st.none(), st.text(min_size=1, max_size=8)),
)
def test_bug_triage_severity_is_bounded(symptom: str, asset: str | None) -> None:
    from core.swarm.resident_agents import TriageHandler, RoleContext
    from core.swarm.lease import LeaseHandle

    class _Board:
        def __init__(self) -> None:
            self.store: dict[str, dict[str, Any]] = {}

        def put(self, *, value: dict[str, Any], key: str, **kwargs: Any):
            self.store[key] = value
            return {"key": key, "version": 1}

        def get(self, *, key: str, **kwargs: Any):
            return {"value": self.store[key]} if key in self.store else None

        def list_prefix(self, *, prefix: str, **kwargs: Any):
            return [{"key": k, "value": v} for k, v in self.store.items() if k.startswith(prefix)]

    board = _Board()
    lease = LeaseHandle(
        lease_id="l", tenant_id="t", run_id="r", task_id="task", agent_id="a",
        worker_id="w", fencing_token=1,
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=30),
    )
    ctx = RoleContext(
        tenant_id="t",
        run_id="r",
        role="TRIAGE",
        agent_id="a",
        task={"swarm_task_id": "task", "input": {"trigger_payload": {"symptom": symptom, "asset_id": asset}}},
        lease=lease,
        client=object(),
        board=board,  # type: ignore[arg-type]
        bus=object(),  # type: ignore[arg-type]
        events=object(),
        orchestrator=object(),
    )
    TriageHandler().run(ctx)
    ticket = board.store["triage.tickets"]["tickets"][0]
    assert ticket["severity"] in {"P0", "P1", "P2", "P3"}
    assert ticket["asset_id"] == asset, "trigger_payload 里的资产不得丢失"


# --------------------------------------------------------------------------
# BUG-OBSERVE-UNKNOWN：探针超时被当成"越限"
# --------------------------------------------------------------------------
@FAST
@given(
    locks=st.lists(
        st.fixed_dictionaries(
            {
                "lock_status": st.sampled_from(["WAITING", "GRANTED", "x"]),
                "session_time_seconds": st.one_of(st.none(), st.floats(min_value=0, max_value=100)),
            }
        ),
        max_size=20,
    )
)
def test_bug_observe_count_is_bounded(locks: list[dict[str, Any]]) -> None:
    observed = count_waiting_locks({"locks": locks})
    if observed is not None:
        assert 0 <= observed <= len(locks), "计数不得超过样本数"


# --------------------------------------------------------------------------
# BUG-IDENTITY-NONE：远端模式 ToolContext(client=None).identity() 崩溃
# --------------------------------------------------------------------------
def test_bug_identity_client_never_crashes() -> None:
    from core.swarm.runtime import _IdentityOnlyClient
    from database.mysql.connection import MysqlIdentity

    identity = MysqlIdentity(
        database_id="env:test",
        user="remote_worker",
        database="",
        server_version="8.0.0",
        version_comment="",
        transaction_read_only=1,
        collected_at="2026-12-09T00:00:00Z",
    )
    client = _IdentityOnlyClient(identity)
    assert client.identity() is identity
    assert client.database_id == "env:test"
    assert not hasattr(client, "fetch_all"), "推理侧不得持有直连目标库的能力"
    assert not hasattr(client, "execute")
