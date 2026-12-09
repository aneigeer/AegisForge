"""Wave 2 / G05：常驻与协作角色的真实执行（按 role 分发处理器）。

现状问题：`ReasoningWorkerLoop` 把所有非 FIXER 角色都丢进同一套 AgentLoop，
于是 TRIAGE/CRITIC/VERIFIER/REPORTER/LIBRARIAN 只是在"跑只读诊断"，没有履行各自职责。

本模块把"角色该干什么"显式化：每个角色一个确定性处理器，读写各自 ACL 允许的黑板前缀，
产物是结构化的（不是自由文本），并且**不调用模型**（零 Token、可复算）。

纪律（不夸大）：
- 黑板写入一律带租约 `fencing_token`，过期租约写不进去；
- 缺证据就输出 UNKNOWN，绝不用模型文本自证 PASS；
- 需要外部能力而当前没有的（影子评测、报告落库指纹），显式记录 `deferred` 原因，
  不做"看起来完成了"的假动作。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol

from core.audit.events import redact_payload
from core.swarm.blackboard import BlackboardStore
from core.swarm.bus import MessageBus
from core.swarm.change import diagnosis_proposal_rule
from core.swarm.lease import LeaseHandle
from core.swarm.models import AgentOutcome
from core.tasks.models import new_id

#: CRITIC 自愈重做上限（超过即升级人工）。
CRITIC_MAX_ATTEMPTS = 3
#: 单次变更可接受的最大锁等待（毫秒）。
MAX_ESTIMATED_LOCK_WAIT_MS = 30_000

#: 症状 -> 初始定级（L0 规则，不做模型推断）。
_SYMPTOM_SEVERITY = {
    "replication_lag": "P0",
    "primary_down": "P0",
    "lock_wait": "P1",
    "slow_query": "P1",
    "disk_pressure": "P1",
    "crash_loop": "P1",
    "deadlock": "P2",
    "index_missing": "P2",
}


@dataclass(frozen=True)
class RoleContext:
    tenant_id: str
    run_id: str
    role: str
    agent_id: str
    task: Mapping[str, Any]
    lease: LeaseHandle
    client: Any
    board: BlackboardStore
    bus: MessageBus
    events: Any
    orchestrator: Any

    @property
    def task_id(self) -> str:
        return str(self.task["swarm_task_id"])

    @property
    def fencing_token(self) -> int:
        return int(self.lease.fencing_token)

    def put(self, key: str, value: Mapping[str, Any]) -> None:
        self.board.put(
            tenant_id=self.tenant_id,
            run_id=self.run_id,
            key=key,
            value=dict(value),
            expected_version=None,
            fencing_token=self.fencing_token,
            updated_by=self.role,
        )

    def read(self, key: str) -> dict[str, Any] | None:
        row = self.board.get(tenant_id=self.tenant_id, run_id=self.run_id, key=key)
        return None if row is None else dict(row.get("value") or {})

    def read_prefix(self, prefix: str) -> list[tuple[str, dict[str, Any]]]:
        rows = self.board.list_prefix(
            tenant_id=self.tenant_id, run_id=self.run_id, prefix=prefix
        )
        return [
            (str(row["key"]), dict(row.get("value") or {}))
            for row in rows
        ]


class RoleHandler(Protocol):
    role: str

    def run(self, ctx: RoleContext) -> AgentOutcome: ...


def _payload_of(ctx: RoleContext) -> dict[str, Any]:
    raw = ctx.task.get("input")
    if isinstance(raw, Mapping):
        return dict(raw)
    return {}


class TriageHandler:
    """TRIAGE：把事件负载与资产清单转成 P0~P3 工单，写 `triage.tickets`。"""

    role = "TRIAGE"

    def run(self, ctx: RoleContext) -> AgentOutcome:
        payload = _payload_of(ctx)
        trigger = payload.get("trigger_payload")
        trigger = dict(trigger) if isinstance(trigger, Mapping) else {}
        asset_id = (
            trigger.get("asset_id")
            or payload.get("asset_id")
            or ctx.task.get("asset_id")
        )
        symptom = str(
            trigger.get("symptom")
            or payload.get("symptom")
            or payload.get("trigger_type")
            or "unknown"
        )
        severity = str(
            trigger.get("severity")
            or payload.get("severity")
            or _SYMPTOM_SEVERITY.get(symptom, "P3")
        ).upper()
        if severity not in ("P0", "P1", "P2", "P3"):
            severity = "P3"
        ticket = {
            "ticket_id": new_id("swtkt"),
            "severity": severity,
            "symptom": symptom,
            "asset_id": asset_id,
            "run_id": ctx.run_id,
            "source": "swarm.triage",
            "evidence_refs": list(trigger.get("evidence_refs") or payload.get("evidence_refs") or []),
        }
        existing = ctx.read("triage.tickets") or {}
        tickets = list(existing.get("tickets") or [])
        tickets.append(ticket)
        ctx.put(
            "triage.tickets",
            {
                "tickets": tickets,
                "convergence_required": severity in ("P0", "P1", "P2"),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        return AgentOutcome(
            status="SUCCEEDED",
            summary=f"TRIAGE 生成工单：{severity} / {symptom} / {asset_id or '-'}",
            evidence_refs=list(payload.get("evidence_refs") or []),
        )


class CriticHandler:
    """CRITIC：对诊断与变更提案做确定性红队检查，输出 verdict.pass / verdict.reject。"""

    role = "CRITIC"

    def run(self, ctx: RoleContext) -> AgentOutcome:
        diagnoses = ctx.read_prefix("diagnosis.")
        proposals = ctx.read_prefix("change.")
        proposal = None
        for _key, value in proposals:
            if value.get("tool_name") or value.get("proposal"):
                proposal = value
                break
        reasons: list[str] = []
        if not diagnoses and proposal is None:
            reasons.append("DIAGNOSIS_MISSING")
        if proposal is not None:
            if not proposal.get("compensation"):
                reasons.append("COMPENSATION_MISSING")
            if not proposal.get("verification_plan"):
                reasons.append("VERIFICATION_PLAN_MISSING")
            try:
                lock_wait = int(proposal.get("estimated_lock_wait_ms") or 0)
            except (TypeError, ValueError):
                lock_wait = 0
            if lock_wait > MAX_ESTIMATED_LOCK_WAIT_MS:
                reasons.append("LOCK_WAIT_OVER_30S")
            if not self._change_window_configured(ctx):
                reasons.append("CHANGE_WINDOW_MISSING")

        previous = ctx.read("verdict.reject") or {}
        attempts = int(previous.get("attempts") or 0) + 1

        if reasons:
            ctx.put(
                "verdict.reject",
                {
                    "reasons": reasons,
                    "attempts": attempts,
                    "proposal_tool": (proposal or {}).get("tool_name"),
                    "decided_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            self._challenge(ctx, reasons)
            if attempts >= CRITIC_MAX_ATTEMPTS:
                escalate = getattr(ctx.orchestrator, "escalate_run", None)
                if callable(escalate):
                    escalate(
                        tenant_id=ctx.tenant_id,
                        run_id=ctx.run_id,
                        reason="CRITIC_ATTEMPTS_EXCEEDED",
                    )
                return AgentOutcome(
                    status="NEEDS_RECONCILIATION",
                    summary=f"CRITIC 连续 {attempts} 轮驳回，已升级人工",
                    error_code="SWARM_CRITIC_ESCALATED",
                )
            return AgentOutcome(
                status="FAILED",
                summary="CRITIC 驳回：" + ",".join(reasons),
                error_code="SWARM_CRITIC_REJECTED",
            )

        decisions = [
            "DIAGNOSIS_PRESENT" if diagnoses else "NO_CHANGE_READONLY",
            "PROPOSAL_RULES_OK" if proposal is not None else "NO_PROPOSAL",
        ]
        rule_draft = None if proposal is not None else self._rule_draft(ctx, diagnoses)
        attached_proposal: dict[str, Any] | None = None
        if proposal is not None:
            attached_proposal = dict(proposal)
        elif rule_draft is not None:
            attached_proposal = dict(rule_draft)
            decisions.append("G14_RULE_ATTACHED")

        ctx.put(
            "verdict.pass",
            {
                "decisions": decisions,
                "attempts": attempts,
                "decided_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        if attached_proposal is not None:
            attach = getattr(ctx.orchestrator, "attach_fixer_task", None)
            if callable(attach):
                attach(
                    tenant_id=ctx.tenant_id,
                    run_id=ctx.run_id,
                    proposal=attached_proposal,
                )
        return AgentOutcome(
            status="SUCCEEDED",
            summary=f"CRITIC 通过（诊断 {len(diagnoses)} 条，提案 {'有' if attached_proposal else '无'}）",
        )

    def _policy(self, ctx: RoleContext) -> dict[str, Any]:
        board_policy = ctx.read("plan.policy")
        if isinstance(board_policy, Mapping):
            return dict(board_policy)
        task_policy = _payload_of(ctx).get("policy")
        if isinstance(task_policy, Mapping):
            return dict(task_policy)
        return {}

    def _rule_draft(
        self,
        ctx: RoleContext,
        diagnoses: list[tuple[str, dict[str, Any]]],
    ) -> dict[str, Any] | None:
        """G14：CRITIC 通过后，若 Mission 显式启用诊断规则且命中症状，则生成提案草案。"""
        if not diagnoses:
            return None
        policy = self._policy(ctx)
        if not policy:
            return None
        for _key, diag in diagnoses:
            if isinstance(diag, Mapping):
                draft = diagnosis_proposal_rule(policy, diag)
                if draft is not None:
                    return draft
        return None

    def _change_window_configured(self, ctx: RoleContext) -> bool:
        """提案必须先声明变更窗口策略；未配置即视为缺失（fail closed）。"""
        policy = self._policy(ctx)
        if isinstance(policy.get("change_window"), Mapping):
            return True
        proposal_window = ctx.read("change.proposal") or {}
        return isinstance(proposal_window.get("change_window"), Mapping)

    def _challenge(self, ctx: RoleContext, reasons: list[str]) -> None:
        edge_id = new_id("swe")
        target = self._first_specialist_agent(ctx) or "ORCHESTRATOR"
        ctx.client.execute(
            "INSERT INTO dg_system.swarm_edges "
            "(edge_id, tenant_id, run_id, from_agent_id, to_agent_id, type, "
            "correlation_id, payload_json, created_at) "
            "VALUES (%s,%s,%s,%s,%s,'challenge',%s,%s,%s)",
            (
                edge_id,
                ctx.tenant_id,
                ctx.run_id,
                ctx.agent_id,
                target,
                new_id("corr"),
                json.dumps({"reasons": reasons}, ensure_ascii=False),
                datetime.now(timezone.utc).replace(tzinfo=None),
            ),
        )
        ctx.bus.send(
            tenant_id=ctx.tenant_id,
            run_id=ctx.run_id,
            from_agent_id=ctx.agent_id,
            to_agent_id=target,
            kind="CHALLENGE",
            payload={"reasons": reasons},
            correlation_id=new_id("corr"),
        )
        ctx.events.append(
            tenant_id=ctx.tenant_id,
            run_id=ctx.run_id,
            type="edge.created",
            payload={
                "edge_id": edge_id,
                "from_agent_id": ctx.agent_id,
                "to_agent_id": target,
                "type": "challenge",
            },
            actor_agent_id=ctx.agent_id,
        )

    def _first_specialist_agent(self, ctx: RoleContext) -> str | None:
        rows = ctx.client.fetch_all(
            "SELECT agent_id FROM dg_system.swarm_agents "
            "WHERE tenant_id = %s AND run_id = %s AND role LIKE '%%SPECIALIST' "
            "ORDER BY created_at ASC LIMIT 1",
            (ctx.tenant_id, ctx.run_id),
        )
        return str(rows[0]["agent_id"]) if rows else None


class VerifierHandler:
    """VERIFIER：有变更时按最差法判定 PASS/FAIL/UNKNOWN；无变更时只做只读一致性检查。"""

    role = "VERIFIER"

    def run(self, ctx: RoleContext) -> AgentOutcome:
        changes = ctx.read_prefix("change.")
        change = None
        for _key, value in changes:
            if "before" in value or "after" in value or "readback" in value:
                change = value
                break
        if change is None:
            diagnoses = ctx.read_prefix("diagnosis.")
            verdict = "PASS" if diagnoses else "UNKNOWN"
            ctx.put(
                "verify.result",
                {
                    "verdict": verdict,
                    "mode": "read_only_consistency",
                    "assertions": [
                        {
                            "assertion_id": "diagnosis_present",
                            "pass": bool(diagnoses),
                        }
                    ],
                    "checked_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            return AgentOutcome(
                status="SUCCEEDED",
                summary=f"VERIFIER 只读一致性：{verdict}",
            )

        assertions: list[dict[str, Any]] = []
        unknown_reason: str | None = None
        before = change.get("before")
        after = change.get("after")
        readback = change.get("readback")
        if before is None or after is None:
            unknown_reason = "BEFORE_AFTER_MISSING"
        else:
            assertions.append(
                {"assertion_id": "value_changed", "pass": str(before) != str(after)}
            )
        if readback is None:
            unknown_reason = unknown_reason or "READBACK_MISSING"
        else:
            assertions.append(
                {
                    "assertion_id": "readback_matches_after",
                    "pass": str(readback) == str(after),
                }
            )
        if unknown_reason is not None:
            verdict = "UNKNOWN"
        elif all(item["pass"] for item in assertions):
            verdict = "PASS"
        else:
            verdict = "FAIL"
        ctx.put(
            "verify.result",
            {
                "verdict": verdict,
                "mode": "change_readback",
                "assertions": assertions,
                "unknown_reason": unknown_reason,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        return AgentOutcome(
            status="SUCCEEDED",
            summary=f"VERIFIER 变更回读：{verdict}"
            + (f"（{unknown_reason}）" if unknown_reason else ""),
        )


class ReporterHandler:
    """REPORTER：聚合 triage/diagnosis/verdict/verify，产出脱敏结构化报告摘要。"""

    role = "REPORTER"

    def run(self, ctx: RoleContext) -> AgentOutcome:
        triage = ctx.read_prefix("triage.")
        diagnoses = ctx.read_prefix("diagnosis.")
        verdicts = ctx.read_prefix("verdict.")
        verifications = ctx.read_prefix("verify.")
        changes = ctx.read_prefix("change.")
        verification = {}
        for _key, value in verifications:
            if value.get("verdict"):
                verification = value
        verdict = {}
        for _key, value in verdicts:
            if "reasons" in value or "decisions" in value:
                verdict = value
        report = {
            "run_id": ctx.run_id,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "counts": {
                "triage_keys": len(triage),
                "diagnosis_keys": len(diagnoses),
                "verdict_keys": len(verdicts),
                "verify_keys": len(verifications),
                "change_keys": len(changes),
            },
            "verdict": verdict,
            "verification": verification,
            "diagnosis_keys": [key for key, _ in diagnoses],
            "degraded": not verification,
            "degrade_reason": None if verification else "NO_VERIFICATION",
        }
        safe = redact_payload(report)
        ctx.put("report.summary", safe)
        ctx.events.append(
            tenant_id=ctx.tenant_id,
            run_id=ctx.run_id,
            type="report.ready",
            payload=safe,
            actor_agent_id=ctx.agent_id,
        )
        return AgentOutcome(
            status="SUCCEEDED",
            summary=(
                f"REPORTER 汇总：诊断 {len(diagnoses)} 条，"
                f"判定 {verdict.get('reasons') or verdict.get('decisions') or '-'}，"
                f"验证 {verification.get('verdict') or 'UNKNOWN'}"
            ),
        )


class LibrarianHandler:
    """LIBRARIAN：只产出记忆候选；没有影子评测门禁时绝不写 knowledge_entries。"""

    role = "LIBRARIAN"

    def run(self, ctx: RoleContext) -> AgentOutcome:
        reports = ctx.read_prefix("report.")
        if not reports:
            return AgentOutcome(
                status="FAILED",
                summary="没有可沉淀的报告摘要",
                error_code="SWARM_LIBRARIAN_NO_REPORT",
            )
        _key, report = reports[-1]
        draft = {
            "status": "PROPOSED_UNVERIFIED",
            "source_run_id": ctx.run_id,
            "shadow_score": None,
            "shadow_gate": 0.95,
            "reason": "SHADOW_EVALUATOR_UNAVAILABLE",
            "report": report,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        ctx.put("memory.candidate", redact_payload(draft))
        return AgentOutcome(
            status="SUCCEEDED",
            summary="LIBRARIAN 生成记忆候选（未过影子评测，未写入知识库）",
        )


_HANDLERS: tuple[RoleHandler, ...] = (
    TriageHandler(),
    CriticHandler(),
    VerifierHandler(),
    ReporterHandler(),
    LibrarianHandler(),
)


def build_role_handlers() -> dict[str, RoleHandler]:
    """返回 role -> handler 映射；不在表内的角色仍走既有 AgentLoop。"""
    return {handler.role: handler for handler in _HANDLERS}


__all__ = [
    "CRITIC_MAX_ATTEMPTS",
    "CriticHandler",
    "LibrarianHandler",
    "ReporterHandler",
    "RoleContext",
    "RoleHandler",
    "TriageHandler",
    "VerifierHandler",
    "build_role_handlers",
]
