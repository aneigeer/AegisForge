"""V7-05A/B 单测：复杂度分层路由 + 三视角假说收敛 + Critic 硬上限保持。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.agents.critic import CriticAgent
from core.agents.hypothesis_verifier import (
    VERDICT_CONFIRMED,
    VERDICT_OUT_OF_SCOPE,
    VERDICT_REFUTED,
    HypothesisCandidate,
    HypothesisVerifier,
    HypothesisVerifierAgent,
)
from core.agents.supervisor import TICKET_FILTERED
from core.models.contracts import ModelRequest, ModelResponse, ModelRole, ModelUsage
from core.models.router import (
    ComplexityAwareModelRouter,
    ComplexityTier,
    TaskComplexity,
)
from core.orchestrator.secops_graph import SecOpsOrchestrator
from core.orchestrator.state_graph import (
    MAX_SELF_CORRECTION_ROUNDS,
    GraphBudget,
    GraphDefinitionError,
    SecOpsState,
)
from core.plugins.registry import DomainPluginRegistry


class _StubAdapter:
    provider = "stub"
    adapter_version = "0.0.1"

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        self.calls: list[ModelRequest] = []

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls.append(request)
        return ModelResponse(
            text="ok",
            model_version=f"stub/{self.model_name}",
            provider=self.provider,
            adapter_version=self.adapter_version,
            usage=ModelUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            latency_ms=1.0,
        )


class _FakeAudit:
    def __init__(self) -> None:
        self.entries: list[dict] = []

    def append_worm_event(self, event_type, actor_role, payload):
        entry = {"event_type": event_type, "actor_role": actor_role, "payload": dict(payload)}
        self.entries.append(entry)
        return entry


def _agent_context() -> SimpleNamespace:
    return SimpleNamespace(
        workflow_run_id="wf-v7-05",
        tenant_id="tenant-v7-05",
        audit=_FakeAudit(),
        max_self_correction_rounds=MAX_SELF_CORRECTION_ROUNDS,
    )


# --------------------------------------------------------------------------- #
# V7-05A：复杂度感知分层路由与精确分账
# --------------------------------------------------------------------------- #


def test_complexity_tier_classification() -> None:
    assert TaskComplexity().tier() is ComplexityTier.LIGHT
    assert TaskComplexity(file_count=3, taint_span=2).tier() is ComplexityTier.STANDARD
    assert TaskComplexity(file_count=5).tier() is ComplexityTier.FLAGSHIP
    assert TaskComplexity(cross_file=True).tier() is ComplexityTier.FLAGSHIP
    assert TaskComplexity(business_logic=True).tier() is ComplexityTier.FLAGSHIP
    assert TaskComplexity(taint_span=3).tier() is ComplexityTier.FLAGSHIP


def test_complexity_router_degrades_under_budget_and_ledger_accounts() -> None:
    default = _StubAdapter("default-7b")
    light = _StubAdapter("light-3b")
    flagship = _StubAdapter("flagship-32b")
    router = ComplexityAwareModelRouter(
        default,
        tier_adapters={
            ComplexityTier.LIGHT: light,
            ComplexityTier.FLAGSHIP: flagship,
        },
        pricing_per_1k={
            ComplexityTier.LIGHT: (0.1, 0.2),
            ComplexityTier.FLAGSHIP: (1.0, 2.0),
        },
    )

    full = router.decide(
        ModelRole.PLANNER,
        TaskComplexity(cross_file=True),
        remaining_tokens=100_000,
    )
    assert full.tier is ComplexityTier.FLAGSHIP
    assert full.adapter is flagship
    assert full.degraded is False

    degraded = router.decide(
        ModelRole.PLANNER,
        TaskComplexity(cross_file=True),
        remaining_tokens=100,
    )
    assert degraded.tier is ComplexityTier.LIGHT
    assert degraded.adapter is light
    assert degraded.degraded is True
    assert degraded.reason == "BUDGET_DEGRADED"

    exhausted = router.decide(
        ModelRole.PLANNER,
        TaskComplexity(cross_file=True),
        remaining_tokens=0,
    )
    assert exhausted.tier is ComplexityTier.LIGHT
    assert exhausted.degraded is True
    assert exhausted.reason == "BUDGET_EXHAUSTED"

    router.ledger.record(
        ComplexityTier.LIGHT,
        ModelUsage(prompt_tokens=1000, completion_tokens=500, total_tokens=1500),
    )
    assert router.ledger.cost_for(ComplexityTier.LIGHT) == pytest.approx(0.2)
    assert router.ledger.total_cost() == pytest.approx(0.2)
    # 未配置单价的层费用必须是 None（不估算），保持 INV-06 成本口径。
    router.ledger.record(
        ComplexityTier.STANDARD,
        ModelUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
    )
    assert router.ledger.cost_for(ComplexityTier.STANDARD) is None
    assert router.ledger.total_cost() is None


# --------------------------------------------------------------------------- #
# V7-05B：三视角假说收敛
# --------------------------------------------------------------------------- #


def test_hypothesis_verifier_confirms_real_cross_file_unauthenticated() -> None:
    candidate = HypothesisCandidate(
        finding_id="F-CONFIRM",
        category="COMMAND_INJECTION",
        severity="P1",
        source="request.query",
        sink="subprocess.run",
        taint_path=("handler", "service", "runner"),
        dataflow_reachable=True,
        auth_controls=(),
        threat_model_in_scope=True,
        sanitized=False,
    )
    verdict = HypothesisVerifier().verify(candidate)
    assert verdict.verdict == VERDICT_CONFIRMED
    assert verdict.views["dataflow_reachability"]["passed"] is True
    assert verdict.views["compensating_controls"]["passed"] is True
    assert verdict.views["threat_model_boundary"]["passed"] is True


def test_hypothesis_verifier_refutes_authenticated_false_positive() -> None:
    candidate = HypothesisCandidate(
        finding_id="F-REFUTED",
        category="IDOR",
        severity="P1",
        taint_path=("handler", "repo"),
        dataflow_reachable=True,
        auth_controls=("Depends(get_principal)", "tenant_id owner check"),
        threat_model_in_scope=True,
    )
    verdict = HypothesisVerifier().verify(candidate)
    assert verdict.verdict == VERDICT_REFUTED
    assert "补偿控制" in verdict.reason

    sanitized = HypothesisCandidate(
        finding_id="F-SANITIZED",
        category="SQL_INJECTION",
        severity="P2",
        taint_path=("handler", "repo"),
        dataflow_reachable=True,
        sanitized=True,
    )
    assert HypothesisVerifier().verify(sanitized).verdict == VERDICT_REFUTED


def test_hypothesis_verifier_out_of_threat_model() -> None:
    candidate = HypothesisCandidate(
        finding_id="F-SCOPE",
        category="SQL_INJECTION",
        severity="P2",
        taint_path=("handler",),
        dataflow_reachable=True,
        threat_model_in_scope=False,
    )
    verdict = HypothesisVerifier().verify(candidate)
    assert verdict.verdict == VERDICT_OUT_OF_SCOPE


def test_hypothesis_agent_converges_state_and_writes_worm() -> None:
    context = _agent_context()
    agent = HypothesisVerifierAgent(context)
    state = SecOpsState(
        workflow_run_id="wf-v7-05",
        tenant_id="tenant-v7-05",
        triage_tickets=[
            {
                "ticket_id": "TKT-1",
                "finding_id": "F-1",
                "status": "OPEN",
                "priority": "P1",
                "analysis_context": {
                    "category": "SQL_INJECTION",
                    "source": "request.query",
                    "sink": "db.execute",
                    "taint_path": ["handler", "repo", "db"],
                    "dataflow_reachable": True,
                },
            }
        ],
    )
    outcome = agent.run(state)
    verdicts = outcome.patches["hypothesis_verdicts"]
    assert verdicts["F-1"]["verdict"] == VERDICT_CONFIRMED
    assert any(
        entry["event_type"] == "AGENT_HYPOTHESIS_VERDICTS_CONVERGED"
        for entry in context.audit.entries
    )


def test_critic_filters_refuted_hypothesis_before_tool_call() -> None:
    context = _agent_context()
    critic = CriticAgent(context, max_rounds=3)  # type: ignore[arg-type]
    state = SecOpsState(
        workflow_run_id="wf-v7-05",
        tenant_id="tenant-v7-05",
        active_domain="appsec",
        active_ticket_id="TKT-1",
        domain_patches={
            "appsec": {
                "proposal_id": "prop-1",
                "finding_id": "F-1",
                "round": 1,
                "rollback": {"armed": True},
            }
        },
        triage_tickets=[{"ticket_id": "TKT-1", "status": "OPEN"}],
        hypothesis_verdicts={
            "TKT-1": {
                "verdict": VERDICT_REFUTED,
                "reason": "上层鉴权已覆盖",
            }
        },
    )
    outcome = critic.run(state)
    assert state.triage_tickets[0]["status"] == TICKET_FILTERED
    assert outcome.events[0]["event"] == "CRITIC_HYPOTHESIS_FALSE_POSITIVE_FILTERED"
    assert any(
        entry["event_type"] == "AGENT_CRITIC_HYPOTHESIS_REFUTED"
        for entry in context.audit.entries
    )


def test_critic_three_round_hard_cap_remains() -> None:
    with pytest.raises(ValueError):
        CriticAgent(_agent_context(), max_rounds=4)  # type: ignore[arg-type]
    with pytest.raises(GraphDefinitionError):
        GraphBudget(max_self_correction_rounds=4)


def test_state_graph_has_hypothesis_node_before_dispatch() -> None:
    orchestrator = SecOpsOrchestrator(plugins=DomainPluginRegistry())
    graph = orchestrator.build_graph(run_id="wf-topology", tenant_id="tenant-v7-05")
    topology = graph.topology()
    names = [node["name"] for node in topology["nodes"]]
    assert names.index("triage") < names.index("hypothesis") < names.index("dispatch")
    edges = {(edge["from"], edge["to"]) for edge in topology["static_edges"]}
    assert ("triage", "hypothesis") in edges
    assert ("hypothesis", "dispatch") in edges