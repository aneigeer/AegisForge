"""V7-03A：PostgreSQL 16 只读元信息安全探针（CIS Benchmark + 权限最小化拓扑）。

与 MySQL 探针同构：``PostgresSecurityProbe`` 通过注入的只读 ``fetch`` 采集系统视图，
``audit_postgres_security`` 为纯函数（可控 pg_catalog 行夹具），供无连接单测使用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Sequence

from adapters.mysql.security_probe import (
    SENSITIVE_TABLE_TOKENS,
    SecurityAuditFinding,
    SecurityAuditReport,
    _is_public_grantee,
    _is_query_permission_error,
    _is_sensitive_table,
    _query_error_reason,
    _truthy,
)

_ADMIN_ROLES = {"postgres", "pg_monitor", "pg_read_all_stats", "dg_admin"}
_STALE_DAYS = 90
_HIGH_RISK_ROLES = {"pg_read_server_files", "pg_write_server_files", "pg_execute_server_program"}


@dataclass(frozen=True)
class PgSecuritySnapshot:
    """PostgreSQL 安全元数据快照（可序列化，不含任何口令原文）。"""

    settings: tuple[Mapping[str, Any], ...] = ()
    roles: tuple[Mapping[str, Any], ...] = ()
    auth_members: tuple[Mapping[str, Any], ...] = ()
    table_grants: tuple[Mapping[str, Any], ...] = ()
    functions: tuple[Mapping[str, Any], ...] = ()


POSTGRES_SNAPSHOT_QUERIES: tuple[str, ...] = (
    "SELECT name, setting FROM pg_settings WHERE name IN "
    "('ssl','password_encryption','log_connections','log_statement')",
    "SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolcanlogin, "
    "rolvaliduntil, rolconfig FROM pg_roles",
    "SELECT r.rolname AS role, m.rolname AS member FROM pg_auth_members am "
    "JOIN pg_roles r ON r.oid = am.roleid JOIN pg_roles m ON m.oid = am.member",
    "SELECT grantee, table_schema, table_name, privilege_type "
    "FROM role_table_grants WHERE grantee = 'PUBLIC'",
    "SELECT p.proname, p.prosecdef, p.proconfig FROM pg_proc p WHERE p.prosecdef = true",
)

#: 快照分区 -> (采集 SQL, 可读名称)，权限降级时精确披露被跳过的子集。
_POSTGRES_QUERY_SECTIONS: tuple[tuple[str, str, str], ...] = (
    ("settings", POSTGRES_SNAPSHOT_QUERIES[0], "pg_settings 配置基线"),
    ("roles", POSTGRES_SNAPSHOT_QUERIES[1], "pg_roles 角色元数据"),
    ("auth_members", POSTGRES_SNAPSHOT_QUERIES[2], "pg_auth_members 角色继承关系"),
    ("table_grants", POSTGRES_SNAPSHOT_QUERIES[3], "role_table_grants 表级授权"),
    ("functions", POSTGRES_SNAPSHOT_QUERIES[4], "pg_proc SECURITY DEFINER 函数"),
)


def _index_settings(rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    indexed: dict[str, str] = {}
    for row in rows:
        name = str(row.get("name") or row.get("Name") or "").strip().lower()
        value = row.get("setting", row.get("Setting", ""))
        if name:
            indexed[name] = str(value)
    return indexed


def _member_paths(edges: Sequence[Mapping[str, Any]]) -> list[list[str]]:
    """识别 role -> role -> member 的间接继承路径（深度 >= 2）。"""
    pairs: list[tuple[str, str]] = []
    for edge in edges:
        role = str(edge.get("role") or edge.get("ROLE") or "").strip().lower()
        member = str(edge.get("member") or edge.get("MEMBER") or "").strip().lower()
        if role and member:
            pairs.append((role, member))
    paths: list[list[str]] = []
    for role, member in pairs:
        for next_role, next_member in pairs:
            if next_role == member:
                paths.append([role, member, next_member])
    return paths


def _is_stale_role(row: Mapping[str, Any], now: datetime) -> bool:
    if not _truthy(row.get("rolcanlogin")):
        return False
    raw = row.get("rolvaliduntil")
    if not raw:
        return False
    try:
        until = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until < now - timedelta(days=0) and (now - until) > timedelta(days=_STALE_DAYS)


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


def audit_postgres_security(
    asset_id: str,
    snapshot: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    now: datetime | None = None,
    unavailable_sections: Sequence[str] = (),
    skipped_queries: Sequence[str] = (),
    warnings: Sequence[str] = (),
) -> SecurityAuditReport:
    """基于 pg_catalog 行夹具生成 PostgreSQL 16 CIS + 权限拓扑发现（纯函数）。

    ``unavailable_sections`` 标记无权限读取的分区：对应规则组不做任何"未读到即不合规"
    的推断，保证部分采集时结论仍然诚实。
    """
    now = now or datetime.now(timezone.utc)
    unavailable = set(unavailable_sections)
    findings: list[SecurityAuditFinding] = []
    settings = _index_settings(snapshot.get("settings") or [])
    roles = [dict(row) for row in snapshot.get("roles") or []]
    auth_members = [dict(row) for row in snapshot.get("auth_members") or []]
    table_grants = [dict(row) for row in snapshot.get("table_grants") or []]
    functions = [dict(row) for row in snapshot.get("functions") or []]

    # ---- CIS 配置基线（settings 不可读时不做配置断言） ----
    if "settings" not in unavailable:
        if str(settings.get("ssl", "off")).strip().lower() not in {"on", "1", "true"}:
            findings.append(
                _finding(asset_id, "CIS_BASELINE", "CIS-PG-5.1", "未启用 TLS/SSL 加密连接",
                         "P1", f"ssl={settings.get('ssl', 'off')}（CIS PostgreSQL 16 5.1）",
                         setting="ssl")
            )
        if str(settings.get("password_encryption", "")).strip().lower() != "scram-sha-256":
            findings.append(
                _finding(asset_id, "CIS_BASELINE", "CIS-PG-5.2",
                         "口令加密算法不是 scram-sha-256",
                         "P2", f"password_encryption={settings.get('password_encryption', 'UNSET')}",
                         setting="password_encryption")
            )
        if str(settings.get("log_connections", "off")).strip().lower() not in {"on", "1", "true"}:
            findings.append(
                _finding(asset_id, "CIS_BASELINE", "CIS-PG-5.3", "连接审计日志未开启",
                         "P2", f"log_connections={settings.get('log_connections', 'off')}（CIS 5.3）",
                         setting="log_connections")
            )
    if "functions" not in unavailable:
        insecure_definer = [
            str(row.get("proname") or "") for row in functions
            if _truthy(row.get("prosecdef"))
            and not any(
                "search_path" in str(item).lower()
                for item in (row.get("proconfig") or [])
            )
        ]
        if insecure_definer:
            findings.append(
                _finding(asset_id, "CIS_BASELINE", "CIS-PG-5.4",
                         "SECURITY DEFINER 函数未锁定 search_path", "P1",
                         f"高风险函数: {', '.join(sorted(insecure_definer))}",
                         functions=sorted(insecure_definer))
            )

    # ---- 权限最小化拓扑 ----
    if "auth_members" not in unavailable:
        risky_members = [
            str(row.get("member") or "")
            for row in auth_members
            if str(row.get("role") or "").strip().lower() in _HIGH_RISK_ROLES
        ]
        if risky_members:
            findings.append(
                _finding(asset_id, "PRIVILEGE_TOPOLOGY", "PRIV-PG-SERVER-FILES",
                         "账号拥有服务器文件读写/执行角色", "P1",
                         f"高危角色成员: {', '.join(sorted(set(risky_members)))}",
                         members=sorted(set(risky_members)))
            )
        indirect_paths = _member_paths(auth_members)
        if indirect_paths:
            rendered = [" -> ".join(path) for path in indirect_paths[:8]]
            findings.append(
                _finding(asset_id, "PRIVILEGE_TOPOLOGY", "PRIV-PG-ROLE-CHAIN",
                         "存在角色继承间接过度授权路径", "P2",
                         f"检测到 {len(indirect_paths)} 条间接继承路径: {'; '.join(rendered)}",
                         paths=indirect_paths[:8])
            )
    if "roles" not in unavailable:
        over_privileged = [
            str(row.get("rolname") or "") for row in roles
            if (_truthy(row.get("rolsuper")) or _truthy(row.get("rolcreaterole")))
            and str(row.get("rolname") or "").strip().lower() not in _ADMIN_ROLES
        ]
        if over_privileged:
            findings.append(
                _finding(asset_id, "PRIVILEGE_TOPOLOGY", "PRIV-PG-OVERGRANT",
                         "非管理员角色拥有 SUPERUSER/CREATEROLE 过度授权", "P1",
                         f"过度授权角色: {', '.join(sorted(over_privileged))}",
                         roles=sorted(over_privileged))
            )
        stale_roles = [
            str(row.get("rolname") or "") for row in roles
            if _is_stale_role(row, now)
        ]
        if stale_roles:
            findings.append(
                _finding(asset_id, "PRIVILEGE_TOPOLOGY", "PRIV-PG-STALE",
                         "疑似长期失效的僵尸登录账号", "P3",
                         f"rolvaliduntil 过期超 {_STALE_DAYS} 天: "
                         f"{', '.join(sorted(stale_roles))}（启发式）",
                         roles=sorted(stale_roles))
            )
    if "table_grants" not in unavailable:
        public_reads = [
            row for row in table_grants
            if _is_public_grantee(row.get("grantee")) and _is_sensitive_table(row.get("table_name"))
        ]
        if public_reads:
            rendered = [
                f"{row.get('table_schema')}.{row.get('table_name')}" for row in public_reads[:8]
            ]
            findings.append(
                _finding(asset_id, "PRIVILEGE_TOPOLOGY", "PRIV-PG-PUBLIC-READ",
                         "PUBLIC 可读敏感数据表", "P1",
                         f"PUBLIC 授权敏感表: {', '.join(rendered)}",
                         tables=rendered)
            )

    return SecurityAuditReport(
        asset_id=asset_id,
        engine="postgresql",
        findings=tuple(findings),
        snapshot_queries=POSTGRES_SNAPSHOT_QUERIES,
        skipped_queries=tuple(skipped_queries),
        warnings=tuple(warnings),
    )


class PostgresSecurityProbe:
    """真实实例只读采集入口（注入只读 fetch；未注入时返回空报告）。"""

    def __init__(
        self,
        fetch: Callable[[str], Sequence[Mapping[str, Any]]] | None = None,
    ) -> None:
        self._fetch = fetch

    def collect(self, asset_id: str) -> SecurityAuditReport:
        if self._fetch is None:
            return SecurityAuditReport(asset_id, "postgresql", (), ())
        snapshot: dict[str, list[Mapping[str, Any]]] = {}
        unavailable: list[str] = []
        skipped: list[str] = []
        warnings: list[str] = []
        for section, query, label in _POSTGRES_QUERY_SECTIONS:
            try:
                snapshot[section] = list(self._fetch(query))
            except Exception as exc:  # noqa: BLE001 - 逐条判定是否属于权限降级
                if not _is_query_permission_error(exc):
                    # 非权限类真实故障（断连/认证/超时/语法）必须原样暴露。
                    raise
                snapshot[section] = []
                unavailable.append(section)
                skipped.append(query)
                warnings.append(
                    f"权限受限，已跳过 {label}（{_query_error_reason(exc)}）；"
                    "该子集按未采集处理，结论可能不完整"
                )
        return audit_postgres_security(
            asset_id,
            snapshot,
            unavailable_sections=tuple(unavailable),
            skipped_queries=tuple(skipped),
            warnings=tuple(warnings),
        )


__all__ = [
    "POSTGRES_SNAPSHOT_QUERIES",
    "PgSecuritySnapshot",
    "PostgresSecurityProbe",
    "audit_postgres_security",
]