"""V8-02C：数据库迁移“五件套”强制门禁。

复用 ``core.plugins.database.plugin.audit_schema_sources`` 做静态安全审查，
本模块只负责**合并前证据门禁**：迁移计划 / 回滚路径 / 验证证据 / Owner 审批 /
部署控制缺一即生成 P0 阻断发现（DB-MIG-GATE-01..05），不允许降级放行。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from core.plugins.contracts import DOMAIN_DATABASE, ProbeFinding, standard_metadata
from core.review.scope_router import REVIEW_DOMAIN_DB_MIGRATION, classify_review_domain

if TYPE_CHECKING:
    from core.plugins.database.plugin import SchemaFinding

GATE_RULE_IDS: tuple[str, ...] = tuple(f"DB-MIG-GATE-{index:02d}" for index in range(1, 6))
#: 门禁自身无法完成判定（元数据不可读/结构非法）时的 fail-closed 规则号。
GATE_ERROR_RULE_ID = "DB-MIG-GATE-00"
_FIELD_TO_RULE: dict[str, str] = dict(
    zip(
        ("migration_plan", "rollback_path", "verification_evidence", "owner_approval", "deployment_control"),
        GATE_RULE_IDS,
    )
)
_PLACEHOLDERS: frozenset[str] = frozenset(
    {"tbd", "todo", "n/a", "na", "placeholder", "change_me", "none", "-"}
)


@dataclass(frozen=True)
class MigrationGateEvidence:
    """合并前必须齐备的五项证据（可来自 PR 元数据 JSON 或 CLI 参数）。"""

    migration_plan: str = ""
    rollback_path: str = ""
    verification_evidence: str = ""
    owner_approval: str = ""
    deployment_control: str = ""
    submitter: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "MigrationGateEvidence":
        data = dict(raw or {})
        return cls(
            migration_plan=str(data.get("migration_plan") or data.get("plan") or ""),
            rollback_path=str(data.get("rollback_path") or data.get("rollback") or ""),
            verification_evidence=str(
                data.get("verification_evidence") or data.get("verification") or ""
            ),
            owner_approval=str(data.get("owner_approval") or data.get("approver") or ""),
            deployment_control=str(
                data.get("deployment_control") or data.get("deployment") or ""
            ),
            submitter=str(data.get("submitter") or ""),
        )

    @classmethod
    def from_path(cls, path: str | Path) -> "MigrationGateEvidence":
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("迁移门禁元数据必须是 JSON 对象")
        return cls.from_mapping(payload)

    def missing(self) -> tuple[str, ...]:
        """返回缺失证据的字段名（提交者自批视为缺 owner_approval）。"""
        missing: list[str] = []
        values = {
            "migration_plan": self.migration_plan,
            "rollback_path": self.rollback_path,
            "verification_evidence": self.verification_evidence,
            "owner_approval": self.owner_approval,
            "deployment_control": self.deployment_control,
        }
        for key, value in values.items():
            text = value.strip()
            if not text or text.lower() in _PLACEHOLDERS:
                missing.append(key)
        owner = self.owner_approval.strip()
        submitter = self.submitter.strip()
        if owner and submitter and owner.lower() == submitter.lower():
            missing.append("owner_approval")
        return tuple(dict.fromkeys(missing))

    @property
    def complete(self) -> bool:
        return not self.missing()


def _finding(rule_id: str, path: str, reason: str) -> ProbeFinding:
    index = GATE_RULE_IDS.index(rule_id) + 1
    cwe_ids, owasp, hint = standard_metadata("DB_MIG_GATE")
    return ProbeFinding(
        finding_id=f"DB-{Path(path).name.upper()}-{rule_id}",
        asset_id="db_migration",
        domain=DOMAIN_DATABASE,
        category="DB_MIG_GATE",
        rule_id=rule_id,
        title=f"迁移五件套缺失 {index}/5：{reason}",
        evidence=f"{path}: {reason}",
        base_cvss=9.5,
        location=f"file://{path}#L1",
        tags=("db_migration", "gate", "p0"),
        cwe_ids=cwe_ids,
        owasp_category=owasp,
        remediation_hint=hint,
    )


def _gate_error_finding(path: str, reason: str) -> ProbeFinding:
    """门禁自身失败时的 fail-closed 阻断项（绝不允许退化为普通发现放行）。"""
    cwe_ids, owasp, hint = standard_metadata("DB_MIG_GATE")
    return ProbeFinding(
        finding_id=f"DB-{Path(path).name.upper()}-{GATE_ERROR_RULE_ID}",
        asset_id="db_migration",
        domain=DOMAIN_DATABASE,
        category="DB_MIG_GATE",
        rule_id=GATE_ERROR_RULE_ID,
        title="迁移门禁无法完成判定（fail-closed）",
        evidence=f"{path}: {reason}",
        base_cvss=9.5,
        location=f"file://{path}#L1",
        tags=("db_migration", "gate", "p0", "fail_closed"),
        cwe_ids=cwe_ids,
        owasp_category=owasp,
        remediation_hint=hint,
    )


def _schema_finding(path: str, item: "SchemaFinding") -> ProbeFinding:
    cwe_ids, owasp, hint = standard_metadata("SCHEMA_STATIC")
    return ProbeFinding(
        finding_id=f"DB-SCHEMA-{item.rule_id}-{path}-{item.line}",
        asset_id="db_migration",
        domain=DOMAIN_DATABASE,
        category="SCHEMA_STATIC",
        rule_id=item.rule_id,
        title=f"{item.title} [{item.rule_id}]",
        evidence=item.evidence,
        base_cvss=8.5 if item.severity == "P1" else 6.5,
        location=f"file://{path}#L{item.line}",
        tags=("db_migration", "schema_static"),
        cwe_ids=cwe_ids,
        owasp_category=owasp,
        remediation_hint=hint,
    )


def evaluate_migration_gate(
    paths: Sequence[str],
    sources: Mapping[str, str],
    *,
    meta: MigrationGateEvidence | Mapping[str, Any] | str | Path | None = None,
) -> tuple[list[ProbeFinding], list[dict[str, Any]]]:
    """对 db_migration 域文件执行静态审查 + 五件套门禁。

    Returns:
        ``(findings, decisions)``；每项 decision 含 path/missing/passed/schema_finding_count。
    """
    migration_paths = [
        path for path in paths if classify_review_domain(path, sources.get(path, "")) == REVIEW_DOMAIN_DB_MIGRATION
    ]
    if not migration_paths:
        return [], []

    # 延迟导入：静态 schema 规则复用既有 database 插件，但不让核心 review 模块
    # 在零依赖解释器里被 pydantic/隐私网关依赖拖住。
    from core.plugins.database.plugin import audit_schema_sources

    evidence = MigrationGateEvidence()
    gate_error = ""
    if isinstance(meta, MigrationGateEvidence):
        evidence = meta
    else:
        try:
            if isinstance(meta, (str, Path)):
                if not str(meta).strip():
                    raise ValueError("迁移门禁元数据路径为空")
                evidence = MigrationGateEvidence.from_path(meta)
            else:
                evidence = MigrationGateEvidence.from_mapping(meta)
        except Exception as exc:  # noqa: BLE001 - 任何不可读/非法结构都必须 fail-closed
            # V8.1：元数据损坏绝不能退化成“普通发现”放行，必须阻断并留痕。
            gate_error = f"{type(exc).__name__}: {str(exc)[:160]}"

    missing = evidence.missing()
    findings: list[ProbeFinding] = []
    decisions: list[dict[str, Any]] = []

    for path in migration_paths:
        text = sources.get(path, "")
        schema_findings = list(audit_schema_sources({path: text}))
        findings.extend(_schema_finding(path, item) for item in schema_findings)
        for field in missing:
            findings.append(_finding(_FIELD_TO_RULE[field], path, field))
        if gate_error:
            findings.append(_gate_error_finding(path, gate_error))
        decisions.append(
            {
                "path": path,
                "missing": list(missing),
                "passed": not missing and not gate_error,
                "schema_finding_count": len(schema_findings),
                "gate_error": gate_error,
                "migration_exempted_from_generated_filter": True,
            }
        )
    return findings, decisions


__all__ = [
    "GATE_RULE_IDS",
    "MigrationGateEvidence",
    "evaluate_migration_gate",
]
