"""V7-03 单测：数据库静态/元信息深度审计引擎。

覆盖验收口径：
- MySQL 8 / PostgreSQL 16 CIS 基线检查（TLS/密码策略/日志/危险功能/SECURITY DEFINER）；
- 角色继承间接过度授权路径识别（MySQL role_edges / PG pg_auth_members）；
- PUBLIC 可读敏感表识别；
- 存储过程 SECURITY DEFINER 缺 search_path、PII 表 RLS 缺失；
- 只读护栏拦截 DML/DDL/DCL 与 EXPLAIN 全表扫描代价熔断。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from adapters.mysql.security_probe import (
    MYSQL_SNAPSHOT_QUERIES,
    MysqlSecurityProbe,
    audit_mysql_security,
)
from core.errors import DatabasePermissionError, DatabaseUnavailableError
from adapters.postgres_mcp.security_probe import (
    PostgresSecurityProbe,
    audit_postgres_security,
)
from adapters.postgres_mcp.tools import ExplainQueryInput, _explain_query
from core.platform.ten_modules import (
    SqlAstAdapter,
    SqlCostLimitExceeded,
    SqlReadOnlyViolation,
    enforce_plan_row_limit,
)
from core.plugins.contracts import ProbeBudget, TargetAsset
from core.plugins.database.plugin import DatabaseProbe, audit_schema_sources

FIXED_NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _asset(asset_id: str = "db-v7", engine: str = "mysql") -> TargetAsset:
    return TargetAsset(
        asset_id=asset_id,
        domain="database",
        engine=engine,
        version="8.0.46",
        endpoint="db://127.0.0.1:3306/dg_lab",
    )


# --------------------------------------------------------------------------- #
# V7-03A：MySQL CIS 基线 + 权限拓扑
# --------------------------------------------------------------------------- #


def test_mysql_cis_baseline_checks() -> None:
    snapshot = {
        "variables": [
            {"Variable_name": "require_secure_transport", "Value": "OFF"},
            {"Variable_name": "validate_password.policy", "Value": "LOW"},
            {"Variable_name": "default_password_lifetime", "Value": "0"},
            {"Variable_name": "general_log", "Value": "OFF"},
            {"Variable_name": "local_infile", "Value": "ON"},
        ],
        "users": [],
        "role_edges": [],
        "table_privileges": [],
    }
    report = audit_mysql_security("db1", snapshot, now=FIXED_NOW)
    rule_ids = {item.rule_id for item in report.findings}
    assert {"CIS-MYSQL-5.1", "CIS-MYSQL-5.2", "CIS-MYSQL-5.3", "CIS-MYSQL-5.4", "CIS-MYSQL-5.5"} <= rule_ids
    assert all(item.category == "CIS_BASELINE" for item in report.findings)


def test_mysql_password_expiration_policy() -> None:
    """default_password_lifetime=0/UNSET 视为未启用密码过期策略。"""
    compliant = {
        "variables": [
            {"Variable_name": "require_secure_transport", "Value": "ON"},
            {"Variable_name": "validate_password.policy", "Value": "STRONG"},
            {"Variable_name": "default_password_lifetime", "Value": "90"},
            {"Variable_name": "general_log", "Value": "ON"},
            {"Variable_name": "local_infile", "Value": "OFF"},
        ],
        "users": [],
        "role_edges": [],
        "table_privileges": [],
    }
    assert not any(
        item.rule_id == "CIS-MYSQL-5.5"
        for item in audit_mysql_security("db1", compliant, now=FIXED_NOW).findings
    )
    for value in ("0", ""):
        noncompliant = {
            **compliant,
            "variables": [
                {"Variable_name": "require_secure_transport", "Value": "ON"},
                {"Variable_name": "validate_password.policy", "Value": "STRONG"},
                {"Variable_name": "default_password_lifetime", "Value": value},
                {"Variable_name": "general_log", "Value": "ON"},
                {"Variable_name": "local_infile", "Value": "OFF"},
            ],
        }
        assert any(
            item.rule_id == "CIS-MYSQL-5.5"
            for item in audit_mysql_security("db1", noncompliant, now=FIXED_NOW).findings
        )


def test_mysql_privilege_topology_and_indirect_role_grant() -> None:
    snapshot = {
        "variables": [
            {"Variable_name": "require_secure_transport", "Value": "ON"},
            {"Variable_name": "validate_password.policy", "Value": "STRONG"},
            {"Variable_name": "general_log", "Value": "ON"},
        ],
        "users": [
            {
                "user": "app",
                "host": "%",
                "File_priv": "Y",
                "Super_priv": "N",
                "Grant_priv": "N",
                "password_last_changed": "2024-01-01",
                "account_locked": "N",
            }
        ],
        "role_edges": [
            {"FROM_USER": "readonly_role", "TO_USER": "app_role"},
            {"FROM_USER": "app_role", "TO_USER": "app"},
        ],
        "table_privileges": [
            {
                "GRANTEE": "'PUBLIC'@'%'",
                "TABLE_SCHEMA": "prod",
                "TABLE_NAME": "customers",
                "PRIVILEGE_TYPE": "SELECT",
            }
        ],
    }
    report = audit_mysql_security("db1", snapshot, now=FIXED_NOW)
    rule_ids = {item.rule_id for item in report.findings}
    assert "PRIV-MYSQL-FILE" in rule_ids
    assert "PRIV-MYSQL-ROLE-CHAIN" in rule_ids
    assert "PRIV-MYSQL-PUBLIC-READ" in rule_ids
    assert "PRIV-MYSQL-STALE" in rule_ids
    # 间接继承路径必须给出 role -> role -> user 证据。
    chain = next(item for item in report.findings if item.rule_id == "PRIV-MYSQL-ROLE-CHAIN")
    assert "readonly_role" in chain.evidence and "app_role" in chain.evidence


def test_mysql_probe_without_fetch_is_disabled() -> None:
    report = MysqlSecurityProbe().collect("db1")
    assert report.findings == ()
    assert report.snapshot_queries == ()
    assert report.partial is False


def test_mysql_probe_degrades_on_denied_system_table() -> None:
    """HOTFIX-01：单张 mysql.user 被拒不得导致整包崩溃，且仍产出可读子集结论。"""
    queries: list[str] = []
    variables = [
        {"Variable_name": "require_secure_transport", "Value": "OFF"},
        {"Variable_name": "validate_password.policy", "Value": "STRONG"},
        {"Variable_name": "general_log", "Value": "ON"},
        {"Variable_name": "default_password_lifetime", "Value": "90"},
    ]

    def _fetch(sql: str):
        queries.append(sql)
        if "FROM mysql.user" in sql:
            raise DatabasePermissionError(
                "数据库权限不足，操作被拒绝",
                details={"database_id": "db1", "mysql_error_code": 1142},
            )
        if "SHOW GLOBAL VARIABLES" in sql:
            return variables
        return []

    report = MysqlSecurityProbe(_fetch).collect("db1")

    assert report.partial is True
    assert len(queries) == len(MYSQL_SNAPSHOT_QUERIES)  # 其余查询必须继续执行
    assert any("FROM mysql.user" in query for query in report.skipped_queries)
    assert any("mysql.user" in warning for warning in report.warnings)
    # variables 可读 => CIS 基线仍然产出（require_secure_transport=OFF）。
    assert any(item.rule_id == "CIS-MYSQL-5.1" for item in report.findings)
    summary = report.summary()
    assert summary["partial"] is True
    assert summary["skipped_query_count"] == 1
    assert summary["warnings"]


def test_mysql_probe_skips_cis_when_variables_unavailable() -> None:
    """未采集到 variables 时禁止把空值推断为"配置不合规"（不做假阳性断言）。"""

    def _fetch(sql: str):
        if "SHOW GLOBAL VARIABLES" in sql:
            raise DatabasePermissionError(
                "数据库权限不足，操作被拒绝",
                details={"database_id": "db1", "mysql_error_code": 1142},
            )
        return []

    report = MysqlSecurityProbe(_fetch).collect("db1")
    assert report.partial is True
    assert not any(item.category == "CIS_BASELINE" for item in report.findings)


def test_mysql_probe_does_not_swallow_connection_failures() -> None:
    """非权限类真实故障必须原样暴露，不能伪装成部分采集成功。"""

    def _fetch(_sql: str):
        raise DatabaseUnavailableError(
            "数据库连接不可用", details={"database_id": "db1"}
        )

    with pytest.raises(DatabaseUnavailableError):
        MysqlSecurityProbe(_fetch).collect("db1")


# --------------------------------------------------------------------------- #
# V7-03A：PostgreSQL CIS 基线 + 权限拓扑
# --------------------------------------------------------------------------- #


def test_postgres_cis_baseline_and_security_definer_search_path() -> None:
    snapshot = {
        "settings": [
            {"name": "ssl", "setting": "off"},
            {"name": "password_encryption", "setting": "md5"},
            {"name": "log_connections", "setting": "off"},
        ],
        "roles": [],
        "auth_members": [],
        "table_grants": [],
        "functions": [
            {"proname": "sp_settle", "prosecdef": True, "proconfig": []},
            {"proname": "sp_safe", "prosecdef": True, "proconfig": ["search_path=pg_catalog"]},
        ],
    }
    report = audit_postgres_security("db1", snapshot, now=FIXED_NOW)
    rule_ids = {item.rule_id for item in report.findings}
    assert {"CIS-PG-5.1", "CIS-PG-5.2", "CIS-PG-5.3", "CIS-PG-5.4"} <= rule_ids
    definer = next(item for item in report.findings if item.rule_id == "CIS-PG-5.4")
    assert "sp_settle" in definer.evidence
    assert "sp_safe" not in definer.evidence


def test_postgres_privilege_topology_and_public_table() -> None:
    snapshot = {
        "settings": [
            {"name": "ssl", "setting": "on"},
            {"name": "password_encryption", "setting": "scram-sha-256"},
            {"name": "log_connections", "setting": "on"},
        ],
        "roles": [
            {"rolname": "app", "rolsuper": False, "rolcreaterole": True, "rolcanlogin": True},
        ],
        "auth_members": [
            {"role": "pg_read_server_files", "member": "app"},
            {"role": "admin_role", "member": "app_role"},
            {"role": "app_role", "member": "app"},
        ],
        "table_grants": [
            {
                "grantee": "PUBLIC",
                "table_schema": "public",
                "table_name": "payment_records",
                "privilege_type": "SELECT",
            }
        ],
        "functions": [],
    }
    report = audit_postgres_security("db1", snapshot, now=FIXED_NOW)
    rule_ids = {item.rule_id for item in report.findings}
    assert "PRIV-PG-SERVER-FILES" in rule_ids
    assert "PRIV-PG-OVERGRANT" in rule_ids
    assert "PRIV-PG-ROLE-CHAIN" in rule_ids
    assert "PRIV-PG-PUBLIC-READ" in rule_ids


def test_postgres_probe_without_fetch_is_disabled() -> None:
    report = PostgresSecurityProbe().collect("db1")
    assert report.findings == ()
    assert report.partial is False


def test_postgres_probe_degrades_on_denied_roles_view() -> None:
    """HOTFIX-01：pg_roles 无权限时跳过该子集，其余 pg_catalog 查询继续完成。"""

    def _fetch(sql: str):
        if sql.startswith("SELECT rolname"):
            raise DatabasePermissionError(
                "permission denied for table pg_authid",
                details={"database_id": "db-pg", "sqlstate": "42501"},
            )
        if "FROM pg_settings" in sql:
            return [
                {"name": "ssl", "setting": "off"},
                {"name": "password_encryption", "setting": "scram-sha-256"},
                {"name": "log_connections", "setting": "on"},
            ]
        return []

    report = PostgresSecurityProbe(_fetch).collect("db-pg")
    assert report.partial is True
    assert any("FROM pg_roles" in query for query in report.skipped_queries)
    assert any("pg_roles" in warning for warning in report.warnings)
    assert any(item.rule_id == "CIS-PG-5.1" for item in report.findings)
    assert not any(item.rule_id == "PRIV-PG-OVERGRANT" for item in report.findings)
    assert report.summary()["partial"] is True


# --------------------------------------------------------------------------- #
# V7-03B：Schema / 迁移 / 存储过程 / ORM 静态审查
# --------------------------------------------------------------------------- #


def test_schema_static_audit_dynamic_sql_weak_hash_rls_and_lock_timeout() -> None:
    sources = {
        "migrations/001_init.sql": """
CREATE TABLE customers (
    id INT PRIMARY KEY,
    email VARCHAR(255),
    phone VARCHAR(20)
);

CREATE PROCEDURE sp_settle(IN uid INT)
BEGIN
    SET @sql = CONCAT('SELECT * FROM orders WHERE id = ', uid);
    PREPARE stmt FROM @sql;
    EXECUTE stmt;
END;

UPDATE orders SET status = 'paid' WHERE id = 1;
""",
        "migrations/002_passwords.sql": """
ALTER TABLE users ADD COLUMN password VARCHAR(64);
UPDATE users SET password = MD5('initial');
""",
        "app/models.py": """
from sqlalchemy import Column, String

class Customer:
    email = Column(String(255))
""",
    }
    findings = audit_schema_sources(sources)
    rule_ids = {item.rule_id for item in findings}
    assert "SCHEMA-DYNAMIC-SQL" in rule_ids
    assert "SCHEMA-PII-NO-RLS" in rule_ids
    assert "SCHEMA-NO-LOCK-TIMEOUT" in rule_ids
    assert "SCHEMA-WEAK-HASH" in rule_ids
    assert "SCHEMA-ORM-PII" in rule_ids


def test_schema_static_audit_reports_rls_when_policy_present() -> None:
    source = """
CREATE TABLE customers (
    id INT PRIMARY KEY,
    email VARCHAR(255)
);
ALTER TABLE customers ENABLE ROW LEVEL SECURITY;
CREATE POLICY customer_policy ON customers USING (tenant_id = current_user);
"""
    findings = audit_schema_sources({"migrations/003_rls.sql": source})
    assert not any(item.rule_id == "SCHEMA-PII-NO-RLS" for item in findings)


# --------------------------------------------------------------------------- #
# V7-03C：只读护栏与 EXPLAIN 成本熔断
# --------------------------------------------------------------------------- #


def test_readonly_guard_blocks_dml_ddl_dcl() -> None:
    adapter = SqlAstAdapter()
    for statement in (
        "UPDATE orders SET status = 'x'",
        "DELETE FROM orders",
        "INSERT INTO orders VALUES (1)",
        "CREATE TABLE t (id INT)",
        "ALTER TABLE t ADD COLUMN x INT",
        "DROP TABLE t",
        "GRANT ALL ON orders TO app",
        "REVOKE SELECT ON orders FROM app",
        "SELECT 1; DELETE FROM orders",
    ):
        try:
            adapter.assert_read_only(statement)
        except SqlReadOnlyViolation:
            continue
        raise AssertionError(f"写操作未被拦截: {statement}")
    assert adapter.assert_read_only("SELECT * FROM orders WHERE id = 1")
    assert adapter.assert_read_only("SHOW VARIABLES LIKE 'ssl'")


def test_explain_plan_row_limit_blocks_full_scan() -> None:
    plan = [
        {
            "Plan": {
                "Node Type": "Seq Scan",
                "Plan Rows": 2_500_000,
                "Plans": [{"Plan Rows": 100}],
            }
        }
    ]
    try:
        enforce_plan_row_limit(plan, 1_000_000)
    except SqlCostLimitExceeded as exc:
        assert "2500000" in str(exc)
    else:
        raise AssertionError("高代价全表扫描未被熔断")
    assert enforce_plan_row_limit([{"Plan": {"Plan Rows": 10}}], 1_000_000) == 10


def test_mcp_explain_query_returns_cost_exceeded() -> None:
    class _FakeClient:
        def fetch_all(self, sql: str, params=None, max_rows=None):
            return [
                {
                    "QUERY PLAN": [
                        {"Plan": {"Node Type": "Seq Scan", "Plan Rows": 9_000_000}}
                    ]
                }
            ]

    outcome = _explain_query(
        _FakeClient(),  # type: ignore[arg-type]
        ExplainQueryInput(sql="SELECT * FROM orders"),
    )
    assert outcome.error is not None
    assert outcome.error.code == "QUERY_COST_EXCEEDED"


# --------------------------------------------------------------------------- #
# DatabaseProbe 接入与向后兼容
# --------------------------------------------------------------------------- #


def test_database_probe_merges_security_and_schema_findings() -> None:
    probe = DatabaseProbe()
    probe.set_security_collector(
        lambda asset_id: audit_mysql_security(
            asset_id,
            {
                "variables": [
                    {"Variable_name": "require_secure_transport", "Value": "OFF"},
                    {"Variable_name": "validate_password.policy", "Value": "STRONG"},
                    {"Variable_name": "general_log", "Value": "ON"},
                ],
                "users": [],
                "role_edges": [],
                "table_privileges": [],
            },
            now=FIXED_NOW,
        )
    )
    probe.set_schema_sources(
        "db-v7",
        {
            "migrations/001.sql": "CREATE TABLE customers (id INT, email VARCHAR(255));",
        },
    )
    report = probe.collect(_asset(), budget=ProbeBudget())
    categories = {item.category for item in report.findings}
    assert "CIS_BASELINE" in categories
    assert "SCHEMA_STATIC" in categories
    assert all(item.domain == "database" for item in report.findings)


def test_database_plugin_accepts_security_collector_injection() -> None:
    from core.plugins.database.plugin import DatabasePlugin

    plugin = DatabasePlugin(
        security_collector=lambda asset_id: audit_mysql_security(
            asset_id,
            {
                "variables": [
                    {"Variable_name": "require_secure_transport", "Value": "OFF"},
                    {"Variable_name": "validate_password.policy", "Value": "STRONG"},
                    {"Variable_name": "general_log", "Value": "ON"},
                ],
                "users": [],
                "role_edges": [],
                "table_privileges": [],
            },
            now=FIXED_NOW,
        )
    )
    report = plugin.probe().collect(_asset(), budget=ProbeBudget())
    assert any(
        item.category == "CIS_BASELINE" and item.rule_id == "DB-CIS-01"
        for item in report.findings
    )


def test_database_probe_without_security_injection_stays_backward_compatible() -> None:
    report = DatabaseProbe().collect(_asset(), budget=ProbeBudget())
    # V2.0 的 MultiDimVulnScanner 自身可能输出 CIS_BASELINE 类别（核心交易库）；
    # 向后兼容的判据是：未注入 security_collector 时不产生 V7-03 新增审计规则。
    new_rule_ids = {
        "CIS-MYSQL-5.1", "CIS-MYSQL-5.2", "CIS-MYSQL-5.3", "CIS-MYSQL-5.4", "CIS-MYSQL-5.5",
        "CIS-PG-5.1", "CIS-PG-5.2", "CIS-PG-5.3", "CIS-PG-5.4",
        "PRIV-MYSQL-FILE", "PRIV-MYSQL-OVERGRANT", "PRIV-MYSQL-ROLE-CHAIN",
        "PRIV-MYSQL-PUBLIC-READ", "PRIV-MYSQL-STALE",
        "PRIV-PG-SERVER-FILES", "PRIV-PG-OVERGRANT", "PRIV-PG-ROLE-CHAIN",
        "PRIV-PG-PUBLIC-READ", "PRIV-PG-STALE",
        "SCHEMA-DYNAMIC-SQL", "SCHEMA-WEAK-HASH", "SCHEMA-PII-NO-RLS",
        "SCHEMA-NO-LOCK-TIMEOUT", "SCHEMA-ORM-PII",
    }
    assert all(item.rule_id not in new_rule_ids for item in report.findings)