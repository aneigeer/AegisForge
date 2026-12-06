"""V7-05B：先发散假说、再多视角验证收敛（接入 SecOpsState / StateGraph）。

三类**相互独立**的验证视角：

1. **数据流可达性**：Source → Sink 是否真实可达（已被 Sanitizer 切断即视为不可达）；
2. **补偿控制/鉴权装饰器**：上层路由/中间件是否已强制鉴权、租户属主或权限校验；
3. **威胁模型边界**：候选漏洞是否落在当前声明的威胁模型范围内。

裁决是确定性的：

- 威胁模型外 → ``OUT_OF_THREAT_MODEL``；
- 数据流不可达/已净化，或存在有效补偿控制 → ``CONFLICTED_REFUTED``；
- 三者均通过 → ``CONFIRMED_RISK``。

Agent 只产生收敛结论，不修改 Critic 的 3 轮硬上限（INV-04）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from core.agents.base import AgentContext, BaseAgent
from core.orchestrator.state_graph import NodeOutcome, SecOpsState

VERDICT_CONFIRMED = "CONFIRMED_RISK"
VERDICT_REFUTED = "CONFLICTED_REFUTED"
VERDICT_OUT_OF_SCOPE = "OUT_OF_THREAT_MODEL"

_HIGH_MEDIUM_PRIORITIES = frozenset({"P0", "P1", "P2"})


def _as_text_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(str(item) for item in value if str(item).strip())
    return (str(value),)


@dataclass(frozen=True)
class HypothesisCandidate:
    """一个高/中危候选漏洞的攻击假设与三类视角输入。"""

    finding_id: str
    category: str = ""
    severity: str = "P2"
    source: str = ""
    sink: str = ""
    taint_path: tuple[str, ...] = ()
    dataflow_reachable: bool = False
    auth_controls: tuple[str, ...] = ()
    threat_model_in_scope: bool = True
    sanitized: bool = False

    @classmethod
    def from_ticket(cls, ticket: Mapping[str, Any]) -> "HypothesisCandidate":
        context = ticket.get("analysis_context") or ticket.get("hypothesis") or {}
        if not isinstance(context, Mapping):
            context = {}
        taint_path = _as_text_tuple(context.get("taint_path"))
        reachable = context.get("dataflow_reachable")
        return cls(
            finding_id=str(ticket.get("finding_id") or ticket.get("ticket_id") or ""),
            category=str(ticket.get("category") or context.get("category") or ""),
            severity=str(ticket.get("priority") or context.get("severity") or "P2"),
            source=str(context.get("source") or ""),
            sink=str(context.get("sink") or ""),
            taint_path=taint_path,
            dataflow_reachable=(
                bool(reachable) if reachable is not None else bool(taint_path)
            ),
            auth_controls=_as_text_tuple(context.get("auth_controls")),
            threat_model_in_scope=bool(context.get("threat_model_in_scope", True)),
            sanitized=bool(context.get("sanitized", False)),
        )


@dataclass(frozen=True)
class HypothesisVerdict:
    """三视角汇合后的确定性裁决。"""

    finding_id: str
    category: str
    severity: str
    verdict: str
    views: dict[str, dict[str, Any]] = field(default_factory=dict)
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "category": self.category,
            "severity": self.severity,
            "verdict": self.verdict,
            "views": {name: dict(view) for name, view in self.views.items()},
            "reason": self.reason,
        }


class HypothesisVerifier:
    """纯函数式三视角裁决器（无 IO、无随机，可确定性重放）。"""

    def verify(self, candidate: HypothesisCandidate) -> HypothesisVerdict:
        dataflow_passed = candidate.dataflow_reachable and not candidate.sanitized
        controls_passed = not candidate.auth_controls
        scope_passed = bool(candidate.threat_model_in_scope)
        views = {
            "dataflow_reachability": {
                "passed": dataflow_passed,
                "detail": (
                    f"taint_path={len(candidate.taint_path)}; "
                    f"sanitized={candidate.sanitized}; "
                    f"reachable={candidate.dataflow_reachable}"
                ),
            },
            "compensating_controls": {
                "passed": controls_passed,
                "detail": (
                    "no auth/tenant control found"
                    if controls_passed
                    else f"controls={list(candidate.auth_controls)}"
                ),
            },
            "threat_model_boundary": {
                "passed": scope_passed,
                "detail": "in_scope" if scope_passed else "out_of_threat_model",
            },
        }
        if not scope_passed:
            verdict = VERDICT_OUT_OF_SCOPE
            reason = "候选漏洞不在当前威胁模型范围内"
        elif not dataflow_passed:
            verdict = VERDICT_REFUTED
            reason = "数据流不可达或已被 Sanitizer 净化"
        elif not controls_passed:
            verdict = VERDICT_REFUTED
            reason = "上层鉴权/租户属主/补偿控制已覆盖该路径"
        else:
            verdict = VERDICT_CONFIRMED
            reason = "三类视角全部通过，攻击假设成立"
        return HypothesisVerdict(
            finding_id=candidate.finding_id,
            category=candidate.category,
            severity=candidate.severity,
            verdict=verdict,
            views=views,
            reason=reason,
        )


class HypothesisVerifierAgent(BaseAgent):
    """StateGraph 节点：对 OPEN 的高/中危工单逐个做三视角收敛。"""

    agent_id = "AGENT_HYPOTHESIS_VERIFIER"

    def __init__(
        self,
        context: AgentContext,
        *,
        verifier: HypothesisVerifier | None = None,
    ) -> None:
        super().__init__(context)
        self._verifier = verifier or HypothesisVerifier()

    def run(self, state: SecOpsState) -> NodeOutcome:
        candidates: list[HypothesisCandidate] = []
        for ticket in state.triage_tickets:
            if str(ticket.get("status") or "").upper() != "OPEN":
                continue
            if str(ticket.get("priority") or "") not in _HIGH_MEDIUM_PRIORITIES:
                continue
            if not (ticket.get("analysis_context") or ticket.get("hypothesis")):
                continue
            candidates.append(HypothesisCandidate.from_ticket(ticket))
        for raw in state.hypothesis_candidates:
            if isinstance(raw, Mapping):
                candidate = HypothesisCandidate.from_ticket(raw)
                if candidate.finding_id:
                    candidates.append(candidate)

        if not candidates:
            return NodeOutcome()

        verdicts: dict[str, dict[str, Any]] = dict(state.hypothesis_verdicts)
        counts = {VERDICT_CONFIRMED: 0, VERDICT_REFUTED: 0, VERDICT_OUT_OF_SCOPE: 0}
        for candidate in candidates:
            verdict = self._verifier.verify(candidate)
            verdicts[candidate.finding_id] = verdict.to_dict()
            counts[verdict.verdict] = counts.get(verdict.verdict, 0) + 1
        self.worm(
            "AGENT_HYPOTHESIS_VERDICTS_CONVERGED",
            {
                "candidates": len(candidates),
                "confirmed": counts[VERDICT_CONFIRMED],
                "refuted": counts[VERDICT_REFUTED],
                "out_of_scope": counts[VERDICT_OUT_OF_SCOPE],
            },
        )
        return NodeOutcome(
            patches={"hypothesis_verdicts": verdicts},
            events=[
                {
                    "event": "HYPOTHESIS_CONVERGED",
                    "detail": {
                        "candidates": len(candidates),
                        "confirmed": counts[VERDICT_CONFIRMED],
                        "refuted": counts[VERDICT_REFUTED],
                        "out_of_scope": counts[VERDICT_OUT_OF_SCOPE],
                    },
                }
            ],
        )


__all__ = [
    "VERDICT_CONFIRMED",
    "VERDICT_OUT_OF_SCOPE",
    "VERDICT_REFUTED",
    "HypothesisCandidate",
    "HypothesisVerdict",
    "HypothesisVerifier",
    "HypothesisVerifierAgent",
]