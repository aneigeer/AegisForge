"""蜂群变更提案：只创建审批，不执行。

安全边界：
- 提案者必须是具备 `approval:create` 的 Operator/Administrator；
- 写工具、目标对象、参数摘要全部由既有 ApprovalService 生成；
- FIXER/MessageBus/LLM 上下文只拿 approval_id，不拿任何裸 token；
- 执行仍由 WorkerRunner 经 ToolGateway 消费一次性 approval_id。

Wave 2 / G15 新增 R2 硬门禁（fail closed）：变更窗口、爆炸半径、错误预算。
Wave 2 / G04 新增独立补偿发起：补偿是**新 approval_id 的独立审批**，不是回滚。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.approval.service import ApprovalService
from core.audit.service import AuditService
from core.errors import PolicyDeniedError, StateConflictError, TaskNotFoundError
from core.security.models import AuthMethod, Principal
from core.security.roles import Permission, Role
from core.swarm.models import db_now
from core.swarm.orchestrator import SwarmOrchestrator
from core.swarm.projector import SwarmEventStore
from core.tasks.models import TaskStatus
from core.tasks.service import TaskService
from core.verification.compensation import CompensationService
from database.mysql.connection import MysqlClient

_TASKS = "dg_system.swarm_tasks"
_RUNS = "dg_system.swarm_runs"
_MISSIONS = "dg_system.swarm_missions"
_ONE_DAY = timedelta(days=1)

#: 爆炸半径默认上限（未在 mission.policy.blast_radius 中配置时生效）。
_DEFAULT_MAX_ROWS = 100
_DEFAULT_MAX_INSTANCES = 1
_DEFAULT_MAX_LOCK_WAIT_MS = 5_000


def diagnosis_proposal_rule(
    policy: Mapping[str, Any], diagnosis: Mapping[str, Any]
) -> dict[str, Any] | None:
    """G14：按 Mission 策略显式配置的规则，把诊断结论转成提案草案。

    默认不配置即不动作；只有 `diagnosis_proposal.enabled=true` 且症状命中
    `symptoms`（留空表示不限）且给出 `tool_name` 时才返回草案。这里**不**创建审批，
    真正提案仍走 `propose()` 的 G15 门禁与人工/自动授信路径。
    """
    rule = policy.get("diagnosis_proposal") if isinstance(policy, Mapping) else None
    if not isinstance(rule, Mapping) or not rule.get("enabled"):
        return None
    symptom = str(diagnosis.get("symptom") or diagnosis.get("code") or "")
    symptoms = rule.get("symptoms")
    if symptoms and symptom not in {str(item) for item in symptoms}:
        return None
    tool_name = rule.get("tool_name")
    if not tool_name:
        return None
    params = rule.get("params")
    return {
        "tool_name": str(tool_name),
        "params": dict(params) if isinstance(params, Mapping) else {},
    }
#: 错误预算：24h 内 VERIFY FAIL / NEEDS_RECONCILIATION 达到该值即阻断 L2 写提案。
_DEFAULT_ERROR_BUDGET = 2

_WEEKDAY_INDEX = {
    "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}


def _loads(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _parse_day(value: Any) -> int | None:
    if isinstance(value, int) and 0 <= value <= 6:
        return value
    text = str(value).strip().lower()
    if text in _WEEKDAY_INDEX:
        return _WEEKDAY_INDEX[text]
    return None


def change_window_allows(
    policy: Mapping[str, Any], *, now: datetime
) -> tuple[bool, str]:
    """G15：变更窗口判定（纯函数）。

    `policy["change_window"]` 支持 `{days: ["mon",...], start: "01:00", end: "05:00",
    timezone: "Asia/Shanghai"}`。未配置窗口 = 不限制（由审批人兜底）；
    配置了但解析不合法 = **拒绝**（fail closed）。
    """
    window = policy.get("change_window") if isinstance(policy, Mapping) else None
    if not window:
        return True, "no_change_window"
    if not isinstance(window, Mapping):
        return False, "change_window_invalid"
    tz_name = str(window.get("timezone") or "UTC")
    # 显式写了 timezone 但为空串 = 配置错误，不能静默降级成 UTC（会让窗口整体偏移）。
    if "timezone" in window and not str(window.get("timezone") or "").strip():
        return False, "change_window_timezone_invalid"
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        return False, "change_window_timezone_invalid"
    local = now.astimezone(tz)
    days = window.get("days") or window.get("weekdays")
    if days:
        if not isinstance(days, (list, tuple)):
            return False, "change_window_days_invalid"
        parsed = [_parse_day(item) for item in days]
        if any(item is None for item in parsed):
            return False, "change_window_days_invalid"
        if local.weekday() not in parsed:
            return False, "change_window_day_closed"
    try:
        start = str(window.get("start") or "00:00")
        end = str(window.get("end") or "23:59")
        start_h, start_m = (int(part) for part in start.split(":", 1))
        end_h, end_m = (int(part) for part in end.split(":", 1))
    except (TypeError, ValueError):
        return False, "change_window_time_invalid"
    # 时分必须在合法范围内；否则 "25:00" 会被误当成跨零点窗口而放行。
    for hour, minute in ((start_h, start_m), (end_h, end_m)):
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return False, "change_window_time_invalid"
    current = local.hour * 60 + local.minute
    begin = start_h * 60 + start_m
    finish = end_h * 60 + end_m
    if begin <= finish:
        inside = begin <= current <= finish
    else:  # 跨零点窗口
        inside = current >= begin or current <= finish
    return (True, "in_change_window") if inside else (False, "change_window_closed")


def blast_radius_allows(
    policy: Mapping[str, Any],
    *,
    estimated_rows: int,
    estimated_instances: int,
    estimated_lock_wait_ms: int,
) -> tuple[bool, str]:
    """G15：爆炸半径判定（纯函数）。超限一律拒绝，不提供"低风险通道"。"""
    limits = policy.get("blast_radius") if isinstance(policy, Mapping) else None
    limits = limits if isinstance(limits, Mapping) else {}
    max_rows = int(limits.get("max_rows") or _DEFAULT_MAX_ROWS)
    max_instances = int(limits.get("max_instances") or _DEFAULT_MAX_INSTANCES)
    max_lock = int(
        limits.get("max_estimated_lock_wait_ms") or _DEFAULT_MAX_LOCK_WAIT_MS
    )
    if estimated_rows > max_rows:
        return False, f"blast_radius_rows:{estimated_rows}>{max_rows}"
    if estimated_instances > max_instances:
        return False, f"blast_radius_instances:{estimated_instances}>{max_instances}"
    if estimated_lock_wait_ms > max_lock:
        return False, f"blast_radius_lock_wait:{estimated_lock_wait_ms}>{max_lock}"
    return True, "within_blast_radius"


def error_budget_allows(
    failed_runs: int, needs_reconciliation: int, *, budget: int | None = None
) -> tuple[bool, str]:
    """G15：错误预算（纯函数）。24h 内失败+待核对达到预算即阻断 L2 写提案。"""
    limit = int(budget if budget is not None else _DEFAULT_ERROR_BUDGET)
    observed = int(failed_runs) + int(needs_reconciliation)
    if observed >= limit:
        return False, f"error_budget_exhausted:{observed}>={limit}"
    return True, "error_budget_ok"


class SwarmChangeService:
    def __init__(
        self,
        *,
        client: MysqlClient,
        tasks: TaskService,
        approvals: ApprovalService,
        orchestrator: SwarmOrchestrator,
        audit: AuditService | None = None,
        registry: Any | None = None,
        auto_approve_enabled: bool = False,
    ) -> None:
        self._client = client
        self._tasks = tasks
        self._approvals = approvals
        self._orchestrator = orchestrator
        # 审计服务延迟构造：既有测试会用 object() 当 tasks 桩，构造期取
        # `tasks.repository` 会直接 AttributeError；只有真正发起补偿时才需要它。
        self._audit = audit
        self._registry = registry
        # Wave 4：L3/L4 自动授信总开关，默认关闭。开启也只允许"请求自动批"，
        # 本服务**从不**自行批准写操作。
        self._auto_approve_enabled = bool(auto_approve_enabled)
        self._events = SwarmEventStore(client)

    # ---- G15 门禁 ------------------------------------------------------
    def _enforce_auto_approve(
        self,
        *,
        principal: Principal,
        run_id: str,
        tool_name: str,
        params: Mapping[str, Any],
        policy: Mapping[str, Any],
    ) -> bool:
        """Wave 4 / G16：L3/L4 自动授信的安全门（默认拒绝）。

        两层都需要显式打开：环境开关 `DG_SWARM_AUTO_APPROVE_ENABLED` +
        Mission 策略 `auto_approve.enabled=true`，并且风险等级在允许集内。
        返回 True 表示可自动批准；实际批准由 `_auto_approve` 在审批创建后执行。
        """
        requested = bool(params.get("auto_approve") or params.get("l4_auto"))
        if not requested:
            return False
        if not self._auto_approve_enabled:
            self._deny_auto(principal, run_id, tool_name, "SWARM_AUTO_APPROVE_DISABLED")
        config = policy.get("auto_approve") if isinstance(policy, Mapping) else None
        if not isinstance(config, Mapping) or not config.get("enabled"):
            self._deny_auto(
                principal, run_id, tool_name, "SWARM_AUTO_APPROVE_NOT_CONFIGURED"
            )
        allowed = {str(item).upper() for item in (config.get("max_risk") or ["R1"])}
        if isinstance(allowed, str):  # 单值写法
            allowed = {allowed}
        risk = str(params.get("risk_level") or config.get("risk_level") or "R1").upper()
        if risk not in allowed:
            self._deny_auto(
                principal, run_id, tool_name, f"SWARM_AUTO_APPROVE_RISK_NOT_ALLOWED:{risk}"
            )
        self._events.append(
            tenant_id=principal.tenant_id,
            run_id=run_id,
            type="change.auto_approve_authorized",
            payload={"tool_name": tool_name, "risk_level": risk},
            actor_agent_id=principal.user_id,
        )
        return True

    def _deny_auto(
        self, principal: Principal, run_id: str, tool_name: str, reason: str
    ) -> None:
        self._events.append(
            tenant_id=principal.tenant_id,
            run_id=run_id,
            type="change.auto_approve_denied",
            payload={"tool_name": tool_name, "reason": reason},
            actor_agent_id=principal.user_id,
        )
        raise PolicyDeniedError(
            "自动授信未获授权",
            details={"reason": reason, "tool_name": tool_name, "run_id": run_id},
        )

    def _auto_approve(
        self,
        approval_id: str,
        *,
        principal: Principal,
        run_id: str,
        tool_name: str,
    ) -> None:
        """G16：策略授权下的自动批准（PolicyAutoGrant）。

        以独立的系统 Approver 身份批准，满足职责分离；任何失败（披露不完整、
        已裁决、已过期）都只记录事件并退回人工，不阻断已创建的提案。
        """
        approver = Principal(
            user_id="system:auto_approver",
            tenant_id=principal.tenant_id,
            roles=(Role.APPROVER,),
            display_name="PolicyAutoGrant",
            auth_method=AuthMethod.SERVICE,
            permissions=frozenset({Permission.APPROVAL_DECIDE}),
        )
        try:
            self._approvals.approve(
                approval_id, principal=approver, reason="policy:auto_approve"
            )
        except StateConflictError:
            self._events.append(
                tenant_id=principal.tenant_id,
                run_id=run_id,
                type="change.auto_approve_skipped",
                payload={"approval_id": approval_id, "reason": "ALREADY_DECIDED"},
                actor_agent_id=approver.user_id,
            )
            return
        except Exception as exc:  # noqa: BLE001 - 自动批准失败必须退回人工
            self._events.append(
                tenant_id=principal.tenant_id,
                run_id=run_id,
                type="change.auto_approve_failed",
                payload={"approval_id": approval_id, "error": type(exc).__name__},
                actor_agent_id=approver.user_id,
            )
            return
        self._events.append(
            tenant_id=principal.tenant_id,
            run_id=run_id,
            type="change.auto_approved",
            payload={"approval_id": approval_id, "tool_name": tool_name},
            actor_agent_id=approver.user_id,
        )

    def _mission_policy(self, tenant_id: str, run_id: str) -> dict[str, Any]:
        rows = self._client.fetch_all(
            f"SELECT m.policy_json, m.scope_json FROM {_RUNS} r "
            f"JOIN {_MISSIONS} m ON m.tenant_id = r.tenant_id "
            "AND m.mission_id = r.mission_id "
            "WHERE r.tenant_id = %s AND r.run_id = %s",
            (tenant_id, run_id),
        )
        if not rows:
            return {}
        policy = _loads(rows[0].get("policy_json"))
        scope = _loads(rows[0].get("scope_json"))
        merged = dict(policy)
        if "blast_radius" not in merged and isinstance(scope.get("blast_radius"), dict):
            merged["blast_radius"] = scope["blast_radius"]
        return merged

    def _recent_unhealthy_runs(self, tenant_id: str) -> tuple[int, int]:
        rows = self._client.fetch_all(
            f"SELECT SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) AS failed, "
            f"SUM(CASE WHEN status = 'NEEDS_RECONCILIATION' THEN 1 ELSE 0 END) AS recon "
            f"FROM {_RUNS} WHERE tenant_id = %s AND started_at >= %s",
            (tenant_id, db_now().replace(microsecond=0) - _ONE_DAY),
            max_rows=1,
        )
        if not rows:
            return 0, 0
        return int(rows[0].get("failed") or 0), int(rows[0].get("recon") or 0)

    def _enforce_gates(
        self,
        *,
        principal: Principal,
        run_id: str,
        tool_name: str,
        params: Mapping[str, Any],
    ) -> bool:
        policy = self._mission_policy(principal.tenant_id, run_id)
        auto_authorized = self._enforce_auto_approve(
            principal=principal,
            run_id=run_id,
            tool_name=tool_name,
            params=params,
            policy=policy,
        )
        now = datetime.now(timezone.utc)
        allowed, reason = change_window_allows(policy, now=now)
        if not allowed:
            self._deny_gate(principal, run_id, tool_name, reason)
        try:
            estimated_rows = int(
                params.get("estimated_rows")
                or params.get("limit")
                or params.get("max_affected_rows")
                or 1
            )
        except (TypeError, ValueError):
            estimated_rows = 1
        instances = params.get("instances") or params.get("asset_ids") or 1
        try:
            estimated_instances = max(1, int(instances) if not isinstance(instances, (list, tuple)) else len(instances))
            estimated_lock = int(params.get("estimated_lock_wait_ms") or 0)
        except (TypeError, ValueError):
            estimated_instances, estimated_lock = 1, 0
        allowed, reason = blast_radius_allows(
            policy,
            estimated_rows=estimated_rows,
            estimated_instances=estimated_instances,
            estimated_lock_wait_ms=estimated_lock,
        )
        if not allowed:
            self._deny_gate(principal, run_id, tool_name, reason)
        failed, recon = self._recent_unhealthy_runs(principal.tenant_id)
        allowed, reason = error_budget_allows(failed, recon)
        if not allowed:
            self._deny_gate(principal, run_id, tool_name, reason)
        if self._registry is not None:
            allowed, reason = self._declaration_allows(tool_name)
            if not allowed:
                self._deny_gate(principal, run_id, tool_name, reason)
        return auto_authorized

    def _declaration_allows(self, tool_name: str) -> tuple[bool, str]:
        """写工具必须已声明补偿与验证计划（契约层已有校验，这里是第二道防线）。"""
        try:
            definition = self._registry.get(tool_name).definition  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001 - 未注册/无定义一律拒绝
            return False, f"tool_not_registered:{tool_name}"
        if getattr(definition, "side_effect", "read") != "write":
            return True, "read_tool"
        if getattr(definition, "compensation", None) is None:
            return False, "compensation_missing"
        plan = getattr(definition, "verification_plan", None) or []
        if not plan:
            return False, "verification_plan_missing"
        return True, "declarations_ok"

    def _deny_gate(
        self, principal: Principal, run_id: str, tool_name: str, reason: str
    ) -> None:
        self._events.append(
            tenant_id=principal.tenant_id,
            run_id=run_id,
            type="change.gate_denied",
            payload={"tool_name": tool_name, "reason": reason},
            actor_agent_id=principal.user_id,
        )
        raise PolicyDeniedError(
            "变更提案未通过 R2 门禁",
            details={
                "reason": reason,
                "tool_name": tool_name,
                "run_id": run_id,
            },
        )

    def propose(
        self,
        *,
        principal: Principal,
        swarm_task_id: str,
        tool_name: str,
        params: Mapping[str, Any],
        operator_note: str | None = None,
        ttl_s: float | None = None,
        environment_id: str | None = None,
    ) -> dict[str, Any]:
        rows = self._client.fetch_all(
            f"SELECT swarm_task_id, run_id, node_key, role, status, input_json, linked_task_id "
            f"FROM {_TASKS} WHERE tenant_id = %s AND swarm_task_id = %s",
            (principal.tenant_id, swarm_task_id),
        )
        if not rows:
            raise TaskNotFoundError(
                "蜂群任务不存在", details={"task_id": swarm_task_id, "entity": "swarm_task"}
            )
        row = rows[0]
        if str(row["status"]) in ("SUCCEEDED", "CANCELLED", "BLOCKED"):
            raise StateConflictError(
                "蜂群任务状态不允许发起变更",
                details={"task_id": swarm_task_id, "status": str(row["status"])},
            )
        run_rows = self._client.fetch_all(
            f"SELECT status FROM {_RUNS} WHERE tenant_id = %s AND run_id = %s",
            (principal.tenant_id, str(row["run_id"])),
        )
        if not run_rows or str(run_rows[0]["status"]) in ("KILLED", "FAILED", "SUCCEEDED"):
            raise StateConflictError(
                "Run 已结束，不能发起变更",
                details={"run_id": str(row["run_id"]), "status": str(run_rows[0]["status"]) if run_rows else None},
            )

        # G15：R2 硬门禁必须在创建任何审批之前完成（fail closed）。
        auto_authorized = self._enforce_gates(
            principal=principal,
            run_id=str(row["run_id"]),
            tool_name=tool_name,
            params=params,
        )

        linked_task_id = row.get("linked_task_id")
        if not linked_task_id:
            linked = self._tasks.create_task(
                f"蜂群变更提案：{row['node_key']} / {tool_name}",
                tenant_id=principal.tenant_id,
                environment_id=environment_id or "env_mysql_local",
                created_by=principal.user_id,
                risk_level="R2",
                max_steps=1,
                max_tool_calls=1,
            )
            linked_task_id = linked.task_id
            self._orchestrator.link_task(
                tenant_id=principal.tenant_id,
                run_id=str(row["run_id"]),
                task_id=swarm_task_id,
                linked_task_id=linked_task_id,
            )
        task = self._tasks.get_task(str(linked_task_id), tenant_id=principal.tenant_id)
        if task.status is TaskStatus.PENDING:
            task = self._tasks.transition(str(linked_task_id), TaskStatus.PLANNING)
        if task.status is TaskStatus.PLANNING:
            task = self._tasks.transition(str(linked_task_id), TaskStatus.WAITING_APPROVAL)
        if task.status is not TaskStatus.WAITING_APPROVAL:
            raise StateConflictError(
                "关联任务不在待审批状态",
                details={"task_id": str(linked_task_id), "status": task.status.value},
            )
        step = self._tasks.add_step(
            str(linked_task_id),
            title=f"蜂群变更：{tool_name}",
            tool_name=tool_name,
            params=dict(params),
        )
        try:
            detail = self._approvals.create(
                principal=principal,
                task_id=str(linked_task_id),
                step_id=step.step_id,
                tool_name=tool_name,
                params=dict(params),
                target_objects=[],
                operator_note=operator_note,
                ttl_s=ttl_s,
            )
        except Exception:
            # 提案失败不得留下"待审批"假象；任务收敛为 FAILED。
            try:
                self._tasks.transition(
                    str(linked_task_id),
                    TaskStatus.FAILED,
                    error_code="APPROVAL_CREATE_FAILED",
                    error_message="蜂群变更提案创建失败",
                )
            except Exception:  # noqa: BLE001 - 保留原始异常
                pass
            raise

        if auto_authorized:
            self._auto_approve(
                detail.approval_id,
                principal=principal,
                run_id=str(row["run_id"]),
                tool_name=tool_name,
            )

        input_payload = _loads(row.get("input_json"))
        input_payload["approval_id"] = detail.approval_id
        input_payload["tool_name"] = tool_name
        self._client.execute(
            f"UPDATE {_TASKS} SET input_json = %s, updated_at = %s "
            "WHERE tenant_id = %s AND swarm_task_id = %s",
            (
                json.dumps(input_payload, ensure_ascii=False, sort_keys=True),
                db_now(),
                principal.tenant_id,
                swarm_task_id,
            ),
        )
        self._events.append(
            tenant_id=principal.tenant_id,
            run_id=str(row["run_id"]),
            type="approval.required",
            payload={
                "approval_id": detail.approval_id,
                "task_id": swarm_task_id,
                "tool_name": tool_name,
                "expires_at": detail.expires_at.isoformat(),
                "blast_radius": "R2",
            },
            actor_agent_id=principal.user_id,
        )
        return {
            "approval_id": detail.approval_id,
            "task_id": str(linked_task_id),
            "swarm_task_id": swarm_task_id,
            "status": detail.status.value,
            "expires_at": detail.expires_at.isoformat(),
        }

    def trigger_from_diagnosis(
        self,
        *,
        principal: Principal,
        run_id: str,
        diagnosis: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """G14：显式的“诊断 → 提案”触发点（只创建待审批单）。

        - 默认不动作：仅当 mission.policy.diagnosis_proposal.enabled=true 且症状命中、
          并声明 tool_name 时才继续（``diagnosis_proposal_rule`` 纯函数判定）；
        - 复用 ``propose()`` 的 G15 门禁与 ApprovalService 创建逻辑，未批准前任务严格
          停留在 WAITING_APPROVAL；本方法**绝不**自动批准或执行写操作；
        - 诊断规则参数中的 auto_approve / l4_auto 会被显式剔除，防止规则层绕过人工审批。
        """
        policy = self._mission_policy(principal.tenant_id, run_id)
        draft = diagnosis_proposal_rule(policy, diagnosis)
        if draft is None:
            return None
        fixer_task_id = self._orchestrator.attach_fixer_task(
            tenant_id=principal.tenant_id,
            run_id=run_id,
            proposal={**draft, "source": "diagnosis_proposal"},
        )
        if not fixer_task_id:
            return None
        rows = self._client.fetch_all(
            f"SELECT input_json FROM {_TASKS} "
            "WHERE tenant_id = %s AND swarm_task_id = %s",
            (principal.tenant_id, fixer_task_id),
        )
        existing = _loads(rows[0].get("input_json")) if rows else {}
        if existing.get("approval_id"):
            return {
                "triggered": True,
                "approval_id": str(existing["approval_id"]),
                "swarm_task_id": str(fixer_task_id),
                "status": "EXISTING",
            }
        params = dict(draft.get("params") or {})
        # G14 红线：诊断规则只能“请求审批”，不能顺带请求自动授信。
        params.pop("auto_approve", None)
        params.pop("l4_auto", None)
        result = self.propose(
            principal=principal,
            swarm_task_id=str(fixer_task_id),
            tool_name=str(draft["tool_name"]),
            params=params,
            operator_note="diagnosis_proposal",
        )
        result["triggered"] = True
        return result

    def auto_propose(
        self, *, principal: Principal, swarm_task_id: str
    ) -> dict[str, Any] | None:
        rows = self._client.fetch_all(
            f"SELECT input_json FROM {_TASKS} "
            "WHERE tenant_id = %s AND swarm_task_id = %s",
            (principal.tenant_id, swarm_task_id),
        )
        if not rows:
            return None
        change = _loads(rows[0].get("input_json")).get("change")
        if not isinstance(change, dict) or not change.get("tool_name"):
            return None
        return self.propose(
            principal=principal,
            swarm_task_id=swarm_task_id,
            tool_name=str(change["tool_name"]),
            params=change.get("params") or {},
            operator_note=change.get("operator_note"),
            ttl_s=change.get("ttl_s"),
            environment_id=change.get("environment_id"),
        )


    def request_compensation(
        self,
        *,
        principal: Principal,
        swarm_task_id: str,
        before: str,
        after: str,
    ) -> dict[str, Any]:
        """G04：为已确认失败的写动作发起**独立补偿审批**（新 approval_id）。

        绝不自动回滚：这里只创建待批单并把 Run 迁入 `COMPENSATING -> WAITING_APPROVAL`；
        真正的补偿执行仍由 Approver 批准后经 ToolGateway 唯一写链完成。
        """
        rows = self._client.fetch_all(
            f"SELECT run_id, node_key, input_json FROM {_TASKS} "
            "WHERE tenant_id = %s AND swarm_task_id = %s",
            (principal.tenant_id, swarm_task_id),
        )
        if not rows:
            raise TaskNotFoundError(
                "蜂群任务不存在", details={"task_id": swarm_task_id, "entity": "swarm_task"}
            )
        run_id = str(rows[0]["run_id"])
        original_id = _loads(rows[0].get("input_json")).get("approval_id")
        if not original_id:
            raise StateConflictError(
                "该任务没有可补偿的原始审批",
                details={
                    "task_id": swarm_task_id,
                    "reason": "COMPENSATION_ORIGINAL_MISSING",
                },
            )
        audit = self._audit or AuditService(self._tasks.repository)
        service = CompensationService(
            approvals=self._approvals,
            audit=audit,
            tasks=self._tasks.repository,
        )
        approval = service.request(
            original_approval=str(original_id),
            before=before,
            after=after,
            principal=principal,
        )
        self._client.execute(
            f"UPDATE {_TASKS} SET compensation_approval_id = %s, updated_at = %s "
            "WHERE tenant_id = %s AND swarm_task_id = %s",
            (approval.approval_id, db_now(), principal.tenant_id, swarm_task_id),
        )
        self._orchestrator.mark_compensation(
            tenant_id=principal.tenant_id,
            run_id=run_id,
            approval_id=approval.approval_id,
            reason="UNKNOWN_OUTCOME",
        )
        return {
            "compensation_approval_id": approval.approval_id,
            "original_approval_id": str(original_id),
            "swarm_task_id": swarm_task_id,
            "run_id": run_id,
            "status": "WAITING_APPROVAL",
        }


__all__ = [
    "SwarmChangeService",
    "blast_radius_allows",
    "change_window_allows",
    "error_budget_allows",
]
