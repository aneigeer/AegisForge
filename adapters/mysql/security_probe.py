"""V7-03A：MySQL 8 只读元信息安全探针（CIS Benchmark + 权限最小化拓扑）。

严格只读设计：

- :class:`MysqlSecurityProbe` 的所有采集 SQL 只包含 ``SHOW`` / ``SELECT``，
  调用方注入的 ``fetch`` 必须来自只读会话（READ ONLY + statement_timeout_ms +
  max_result_rows）；
- :func:`audit_mysql_security` 是纯函数，接受可控系统表行夹具，供无连接单测使用；
- 绝不回显密码/密钥原文，evidence 只包含账号名、配置项与规则结论。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Sequence

from core.errors import DBGuardianError, DatabasePermissionError

SENSITIVE_TABLE_TOKENS: tuple[str, ...] = (
    "user",
    "account",
    "customer",
    "order",
    "payment",
    "pay",
    "secret",
    "credential",
    "token",
    "password",
    "phone",
    "email",
    "identity",
    "id_card",
)
_ADMIN_USERS = {"root", "mysql.sys", "mysql.session", "dg_admin"}
_STALE_DAYS = 90


@dataclass(frozen=True)
class SecurityAuditFinding:
    """一条数据库安全审计发现（CIS 基线 / 权限拓扑）。"""

    finding_id: str
    category: str
    rule_id: str
    title: str
    severity: str
    evidence: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "category": self.category,
            "rule_id": self.rule_id,
            "title": self.title,
            "severity": self.severity,
            "evidence": self.evidence,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class SecurityAuditReport:
    asset_id: str
    engine: str
    findings: tuple[SecurityAuditFinding, ...]
    snapshot_queries: tuple[str, ...] = ()
    #: 因权限不足被跳过的采集 SQL（绝不静默吞错，供审计报告如实披露）。
    skipped_queries: tuple[str, ...] = ()
    #: 每一条降级查询的可读原因（不含凭据与查询结果）。
    warnings: tuple[str, ...] = ()

    @property
    def partial(self) -> bool:
        """是否因权限受限而只完成了部分采集。"""
        return bool(self.skipped_queries)

    def summary(self) -> dict[str, Any]:
        by_category: dict[str, int] = {}
        for finding in self.findings:
            by_category[finding.category] = by_category.get(finding.category, 0) + 1
        return {
            "asset_id": self.asset_id,
            "engine": self.engine,
            "finding_count": len(self.findings),
            "by_category": by_category,
            "snapshot_query_count": len(self.snapshot_queries),
            "partial": self.partial,
            "skipped_query_count": len(self.skipped_queries),
            "skipped_queries": list(self.skipped_queries),
            "warnings": list(self.warnings),
        }


MYSQL_SNAPSHOT_QUERIES: tuple[str, ...] = (
    "SHOW GLOBAL VARIABLES WHERE Variable_name IN "
    "('require_secure_transport','validate_password.policy','default_password_lifetime',"
    "'general_log','local_infile','audit_log_policy')",
    "SELECT user, host, File_priv, Super_priv, Grant_priv, password_last_changed, "
    "account_locked FROM mysql.user",
    "SELECT FROM_HOST, FROM_USER, TO_HOST, TO_USER FROM mysql.role_edges",
    "SELECT GRANTEE, TABLE_SCHEMA, TABLE_NAME, PRIVILEGE_TYPE "
    "FROM information_schema.table_privileges",
)

#: 快照分区 -> (采集 SQL, 可读名称)，用于权限降级时精确披露被跳过的子集。
_MYSQL_QUERY_SECTIONS: tuple[tuple[str, str, str], ...] = (
    ("variables", MYSQL_SNAPSHOT_QUERIES[0], "SHOW GLOBAL VARIABLES 全局配置"),
    ("users", MYSQL_SNAPSHOT_QUERIES[1], "mysql.user 账号元数据"),
    ("role_edges", MYSQL_SNAPSHOT_QUERIES[2], "mysql.role_edges 角色继承关系"),
    (
        "table_privileges",
        MYSQL_SNAPSHOT_QUERIES[3],
        "information_schema.table_privileges 表级授权",
    ),
)

#: 与 database.mysql.connection 保持同一口径的权限错误码（防跨模块导入耦合）。
_MYSQL_PERMISSION_ERROR_CODES: frozenset[int] = frozenset({1044, 1142, 1143, 1227, 1290, 1792})
#: 非归一化驱动异常时按文本识别的权限拒绝特征。
_PERMISSION_TEXT_TOKENS: tuple[str, ...] = (
    "permission denied",
    "权限不足",
    "command denied",
    "insufficient privilege",
    "not authorized",
    "没有权限",
)


def _is_query_permission_error(exc: BaseException) -> bool:
    """判断单条查询异常是否属于"当前账号缺少该系统表权限"。

    仅权限类错误允许降级；认证失败、连接不可用、超时等真实故障仍必须向上抛出，
    避免把"连不上"伪装成"部分采集成功"。
    """
    if isinstance(exc, DatabasePermissionError):
        return True
    if isinstance(exc, DBGuardianError):
        # 其他已归一化的数据库错误（认证/不可用/超时/查询语法）均为真实故障。
        return False
    details = getattr(exc, "details", None)
    if isinstance(details, Mapping):
        code = details.get("mysql_error_code")
        if isinstance(code, int) and code in _MYSQL_PERMISSION_ERROR_CODES:
            return True
        if str(details.get("sqlstate") or "") == "42501":  # PostgreSQL insufficient_privilege
            return True
    text = str(exc).lower()
    return any(token in text for token in _PERMISSION_TEXT_TOKENS)


def _query_error_reason(exc: BaseException) -> str:
    """生成不含凭据/查询结果的降级原因（优先使用结构化错误码）。"""
    details = getattr(exc, "details", None)
    if isinstance(details, Mapping):
        if details.get("mysql_error_code") is not None:
            return f"{type(exc).__name__}: mysql_error_code={details['mysql_error_code']}"
        if details.get("sqlstate"):
            return f"{type(exc).__name__}: sqlstate={details['sqlstate']}"
    return type(exc).__name__


def _truthy(value: Any) -> bool:
    return str(value).strip().upper() in {"ON", "1", "TRUE", "YES", "Y"}


def _index_variables(rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    indexed: dict[str, str] = {}
    for row in rows:
        name = str(row.get("Variable_name") or row.get("variable_name") or "").strip().lower()
        value = row.get("Value", row.get("value", ""))
        if name:
            indexed[name] = str(value)
    return indexed


def _role_inheritance_paths(edges: Sequence[Mapping[str, Any]]) -> list[list[str]]:
    """识别 role -> role -> user 的间接继承路径（深度 >= 2）。"""
    pairs: list[tuple[str, str]] = []
    for edge in edges:
        source = str(edge.get("FROM_USER") or edge.get("from_user") or "").strip().lower()
        target = str(edge.get("TO_USER") or edge.get("to_user") or "").strip().lower()
        if source and target:
            pairs.append((source, target))
    paths: list[list[str]] = []
    for source, target in pairs:
        for next_source, next_target in pairs:
            if next_source == target:
                paths.append([source, target, next_target])
    return paths


def _is_public_grantee(grantee: Any) -> bool:
    text = str(grantee or "").strip().strip("'\"")
    return text.upper().startswith("PUBLIC")


def _is_sensitive_table(table_name: Any) -> bool:
    lowered = str(table_name or "").lower()
    return any(token in lowered for token in SENSITIVE_TABLE_TOKENS)


def _is_stale_account(row: Mapping[str, Any], now: datetime) -> bool:
    if _truthy(row.get("account_locked")):
        return False
    raw = row.get("password_last_changed")
    if not raw:
        return False
    try:
        changed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return False
    if changed.tzinfo is None:
        changed = changed.replace(tzinfo=timezone.utc)
    return now - changed > timedelta(days=_STALE_DAYS)


def _finding(
    asset_id: str,
    category: str,
    rule_id: str,
    title: str,
    severity: str,
    evidence: str,
    **metadata: Any,
) -> SecurityAuditFinding:
    return SecurityAuditFinding(
        finding_id=f"DB-{asset_id[:8].upper()}-{rule_id}",
        category=category,
        rule_id=rule_id,
        title=title,
        severity=severity,
        evidence=evidence,
        metadata=dict(metadata),
    )


def audit_mysql_security(
    asset_id: str,
    snapshot: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    now: datetime | None = None,
    unavailable_sections: Sequence[str] = (),
    skipped_queries: Sequence[str] = (),
    warnings: Sequence[str] = (),
) -> SecurityAuditReport:
    """基于系统表行夹具生成 MySQL 8 CIS 基线 + 权限拓扑发现（纯函数）。

    ``unavailable_sections`` 标记因权限不足未采集到的分区：对应规则组直接跳过，
    绝不把"没读到"误判成"配置不合规/无风险"，也不让单个分区失败拖垮整份报告。
    """
    now = now or datetime.now(timezone.utc)
    unavailable = set(unavailable_sections)
    findings: list[SecurityAuditFinding] = []
    variables = _index_variables(snapshot.get("variables") or [])
    users = [dict(row) for row in snapshot.get("users") or []]
    role_edges = [dict(row) for row in snapshot.get("role_edges") or []]
    table_privileges = [dict(row) for row in snapshot.get("table_privileges") or []]

    # ---- CIS 配置基线（variables 不可读时不做任何配置断言） ----
    if "variables" not in unavailable:
        if not _truthy(variables.get("require_secure_transport", "")):
            findings.append(
                _finding(asset_id, "CIS_BASELINE", "CIS-MYSQL-5.1", "未强制 TLS 加密连接",
                         "P1", "require_secure_transport=OFF（CIS MySQL 8.0 5.1）",
                         variable="require_secure_transport")
            )
        policy = variables.get("validate_password.policy", "").strip().upper()
        if policy not in {"MEDIUM", "STRONG"}:
            findings.append(
                _finding(asset_id, "CIS_BASELINE", "CIS-MYSQL-5.2", "密码复杂度策略不足",
                         "P2", f"validate_password.policy={policy or 'UNSET'}（要求 MEDIUM/STRONG）",
                         variable="validate_password.policy")
            )
        audit_log_on = _truthy(variables.get("general_log", "")) or variables.get(
            "audit_log_policy", ""
        ).strip().upper() in {"ALL", "LOGINS"}
        if not audit_log_on:
            findings.append(
                _finding(asset_id, "CIS_BASELINE", "CIS-MYSQL-5.3", "审计/连接日志未开启",
                         "P2", "general_log=OFF 且 audit_log_policy 未启用（CIS 5.3）")
            )
        if _truthy(variables.get("local_infile", "")):
            findings.append(
                _finding(asset_id, "CIS_BASELINE", "CIS-MYSQL-5.4", "local_infile 危险功能开启",
                         "P1", "local_infile=ON 允许客户端本地文件读取（CIS 5.4）")
            )
        lifetime_raw = variables.get("default_password_lifetime", "").strip()
        try:
            lifetime_days = int(lifetime_raw)
        except ValueError:
            lifetime_days = 0
        if lifetime_days <= 0:
            findings.append(
                _finding(asset_id, "CIS_BASELINE", "CIS-MYSQL-5.5", "密码过期策略未启用",
                         "P2",
                         f"default_password_lifetime={lifetime_raw or 'UNSET'}（要求 >0 天）",
                         variable="default_password_lifetime")
            )

    # ---- 权限最小化拓扑 ----
    if "users" not in unavailable:
        file_users = [
            str(row.get("user") or "") for row in users
            if _truthy(row.get("File_priv"))
            and str(row.get("user") or "").strip().lower() not in _ADMIN_USERS
        ]
        if file_users:
            findings.append(
                _finding(asset_id, "PRIVILEGE_TOPOLOGY", "PRIV-MYSQL-FILE",
                         "非管理员账号拥有 FILE 权限",
                         "P1", f"FILE 权限账号: {', '.join(sorted(file_users))}",
                         accounts=sorted(file_users))
            )
        over_privileged = [
            str(row.get("user") or "") for row in users
            if (_truthy(row.get("Super_priv")) or _truthy(row.get("Grant_priv")))
            and str(row.get("user") or "").strip().lower() not in _ADMIN_USERS
        ]
        if over_privileged:
            findings.append(
                _finding(asset_id, "PRIVILEGE_TOPOLOGY", "PRIV-MYSQL-OVERGRANT",
                         "非管理员账号拥有 SUPER/GRANT OPTION 过度授权", "P1",
                         f"过度授权账号: {', '.join(sorted(over_privileged))}",
                         accounts=sorted(over_privileged))
            )
        stale_accounts = [
            str(row.get("user") or "") for row in users
            if _is_stale_account(row, now)
            and str(row.get("user") or "").strip().lower() not in _ADMIN_USERS
        ]
        if stale_accounts:
            findings.append(
                _finding(asset_id, "PRIVILEGE_TOPOLOGY", "PRIV-MYSQL-STALE",
                         "疑似长期未轮换口令的僵尸账号", "P3",
                         f"超过 {_STALE_DAYS} 天未修改口令且未锁定: "
                         f"{', '.join(sorted(stale_accounts))}（启发式）",
                         accounts=sorted(stale_accounts))
            )
    if "role_edges" not in unavailable:
        indirect_paths = _role_inheritance_paths(role_edges)
        if indirect_paths:
            rendered = [" -> ".join(path) for path in indirect_paths[:8]]
            findings.append(
                _finding(asset_id, "PRIVILEGE_TOPOLOGY", "PRIV-MYSQL-ROLE-CHAIN",
                         "存在角色继承间接过度授权路径", "P2",
                         f"检测到 {len(indirect_paths)} 条间接继承路径: {'; '.join(rendered)}",
                         paths=indirect_paths[:8])
            )
    if "table_privileges" not in unavailable:
        public_reads = [
            row for row in table_privileges
            if _is_public_grantee(row.get("GRANTEE")) and _is_sensitive_table(row.get("TABLE_NAME"))
        ]
        if public_reads:
            rendered = [
                f"{row.get('TABLE_SCHEMA')}.{row.get('TABLE_NAME')}" for row in public_reads[:8]
            ]
            findings.append(
                _finding(asset_id, "PRIVILEGE_TOPOLOGY", "PRIV-MYSQL-PUBLIC-READ",
                         "PUBLIC 可读敏感数据表", "P1",
                         f"PUBLIC 授权敏感表: {', '.join(rendered)}",
                         tables=rendered)
            )

    return SecurityAuditReport(
        asset_id=asset_id,
        engine="mysql",
        findings=tuple(findings),
        snapshot_queries=MYSQL_SNAPSHOT_QUERIES,
        skipped_queries=tuple(skipped_queries),
        warnings=tuple(warnings),
    )


class MysqlSecurityProbe:
    """真实实例只读采集入口（注入只读 fetch；未注入时返回空报告，保持无连接兼容）。"""

    def __init__(
        self,
        fetch: Callable[[str], Sequence[Mapping[str, Any]]] | None = None,
    ) -> None:
        self._fetch = fetch

    def collect(self, asset_id: str) -> SecurityAuditReport:
        if self._fetch is None:
            return SecurityAuditReport(asset_id, "mysql", (), ())
        snapshot: dict[str, list[Mapping[str, Any]]] = {}
        unavailable: list[str] = []
        skipped: list[str] = []
        warnings: list[str] = []
        for section, query, label in _MYSQL_QUERY_SECTIONS:
            try:
                snapshot[section] = list(self._fetch(query))
            except Exception as exc:  # noqa: BLE001 - 逐条判定是否属于权限降级
                if not _is_query_permission_error(exc):
                    # 非权限类真实故障（断连/认证/超时/语法）必须原样暴露，不能假装完成。
                    raise
                snapshot[section] = []
                unavailable.append(section)
                skipped.append(query)
                warnings.append(
                    f"权限受限，已跳过 {label}（{_query_error_reason(exc)}）；"
                    "该子集按未采集处理，结论可能不完整"
                )
        return audit_mysql_security(
            asset_id,
            snapshot,
            unavailable_sections=tuple(unavailable),
            skipped_queries=tuple(skipped),
            warnings=tuple(warnings),
        )


__all__ = [
    "MYSQL_SNAPSHOT_QUERIES",
    "MysqlSecurityProbe",
    "SecurityAuditFinding",
    "SecurityAuditReport",
    "audit_mysql_security",
]