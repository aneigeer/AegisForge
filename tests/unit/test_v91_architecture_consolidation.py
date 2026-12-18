"""v9.1 架构收敛与边界门禁验收（全离线，单文件耗时 < 5s）。

覆盖 5 项契约：
1. CompositeQuotaGuard 原子回滚 + validate_fencing_token / is_lease_expired；
2. telemetry.scrub 复用 rules.py 拦截 JWT/PEM/Bearer/口令/PII 且保留旧占位符；
3. BM25 混合检索与 WorkingSet 预算化导出；
4. MySQLMcpBridge 对称契约与 verify_adapter_contract 机械核验；
5. prod 环境阻断 fake provider 与 LAB 写栈装配。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from adapters.base import (
    CapabilityReport,
    DbEngine,
    McpToolBridgeProtocol,
    verify_adapter_contract,
)
from adapters.lab_assembly import (
    build_lab_registry,
    build_lab_stack,
    is_lab_mysql_target,
)
from adapters.mysql import MySQLAdapter
from adapters.mysql.mcp_bridge import MYSQL_MCP_READONLY_TOOLS, MySQLMcpBridge
from core.config import Settings
from core.errors import ConfigError, FencingTokenStaleError, QuotaExceededError
from core.memory.models import (
    Confirmation,
    KnowledgeEntry,
    KnowledgeStatus,
    MemoryKind,
    MemoryQuery,
    ValidationLevel,
    content_digest,
)
from core.memory.retrieval import HybridRetriever
from core.memory.working import WorkingSet
from core.models.factory import build_model_gateway
from core.models.quota import TenantQuota
from core.primitives import (
    CompositeQuotaGuard,
    FencingLeaseProtocol,
    QuotaGuardProtocol,
    is_lease_expired,
    validate_fencing_token,
)
from core.swarm.quota import SwarmDailyQuota
from core.telemetry.redact import scrub
from core.tools.contracts import ToolContext, ToolStatus

# ---------------------------------------------------------------------------
# 1. 共享原语：CompositeQuotaGuard + Fencing 租约
# ---------------------------------------------------------------------------


class _RejectingQuotaGuard:
    """模拟第 1 次 before_call 即拒绝的 SwarmDailyQuota。"""

    def __init__(self) -> None:
        self.calls = 0
        self.tokens: list[int] = []

    def before_call(self) -> None:
        self.calls += 1
        raise QuotaExceededError(
            "租户当日配额已耗尽",
            details={"reason": "SWARM_DAILY_TOKEN_QUOTA_EXCEEDED"},
        )

    def record_tokens(self, tokens: int) -> None:
        self.tokens.append(tokens)


class _TrailingQuotaGuard:
    """位于拒绝守卫之后的哨兵：不得被调用。"""

    def __init__(self) -> None:
        self.before_calls = 0
        self.tokens: list[int] = []

    def before_call(self) -> None:
        self.before_calls += 1

    def record_tokens(self, tokens: int) -> None:
        self.tokens.append(tokens)


def test_composite_quota_guard_and_fencing_lease_primitives() -> None:
    tenant = TenantQuota(tenant_id="tenant_v91", max_calls=5)
    rejecting = _RejectingQuotaGuard()
    trailing = _TrailingQuotaGuard()
    composite = CompositeQuotaGuard([tenant, rejecting, trailing])

    assert isinstance(tenant, QuotaGuardProtocol)
    assert isinstance(composite, QuotaGuardProtocol)
    assert isinstance(
        SwarmDailyQuota(object(), "tenant_v91", max_tokens=10, max_cost_usd=None),
        QuotaGuardProtocol,
    )

    with pytest.raises(QuotaExceededError):
        composite.before_call()

    # 原子语义：TenantQuota 已递增的调用计数必须回滚，且后继哨兵不得被调用。
    assert tenant.state.calls == 0
    assert rejecting.calls == 1
    assert trailing.before_calls == 0

    # record_tokens 广播给全部子守卫。
    composite.record_tokens(37)
    assert tenant.state.tokens == 37
    assert rejecting.tokens == [37]
    assert trailing.tokens == [37]

    # 成功路径仍正常记数。
    ok_tenant = TenantQuota(tenant_id="tenant_v91_ok", max_calls=5)
    ok_ok = _TrailingQuotaGuard()
    CompositeQuotaGuard([ok_tenant, ok_ok]).before_call()
    assert ok_tenant.state.calls == 1
    assert ok_ok.before_calls == 1

    # Fencing token：递减拒绝、相等/递增放行，细节键保持兼容。
    validate_fencing_token(current_token=5, incoming_token=5)
    validate_fencing_token(current_token=5, incoming_token=6, resource_id="lease_v91")
    with pytest.raises(FencingTokenStaleError) as stale:
        validate_fencing_token(
            current_token=5, incoming_token=4, resource_id="lease_v91"
        )
    assert stale.value.details["current_token"] == 5
    assert stale.value.details["incoming_token"] == 4
    assert stale.value.details["current_max_token"] == 5
    assert stale.value.details["lease_id"] == "lease_v91"

    # 过期判定：naive / aware UTC / 混合 / 非 UTC 偏移与边界相等。
    base = datetime(2026, 6, 1, 10, 0, 0)
    assert is_lease_expired(base, base + timedelta(hours=1)) is True
    assert is_lease_expired(base + timedelta(hours=2), base + timedelta(hours=1)) is False
    assert is_lease_expired(base, base) is True
    aware = base.replace(tzinfo=timezone.utc)
    assert is_lease_expired(aware, aware + timedelta(minutes=1)) is True
    assert is_lease_expired(aware, aware - timedelta(minutes=1)) is False
    assert is_lease_expired(base, aware - timedelta(minutes=1)) is False
    assert is_lease_expired(base, aware + timedelta(minutes=1)) is True
    plus8 = (base + timedelta(hours=8)).replace(tzinfo=timezone(timedelta(hours=8)))
    # plus8 的绝对时刻等于 base(UTC)，在 base+1h 时已过期。
    assert is_lease_expired(plus8, aware + timedelta(hours=1)) is True
    lease_view = SimpleNamespace(
        lease_id="lease_v91", fencing_token=3, expires_at=aware
    )
    assert isinstance(lease_view, FencingLeaseProtocol)


# ---------------------------------------------------------------------------
# 2. 遥测脱敏：复用 rules.py 单一事实源
# ---------------------------------------------------------------------------


def test_telemetry_scrub_blocks_jwt_pem_bearer_and_preserves_legacy_tags() -> None:
    jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    jwt_out = scrub(jwt)
    assert "eyJ" not in jwt_out
    assert "SflKxw" not in jwt_out
    assert jwt_out == "<key>"

    truncated_pem = (
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtruncated-key-body"
    )
    pem_out = scrub(truncated_pem)
    assert "BEGIN" not in pem_out
    assert "PRIVATE KEY" not in pem_out
    assert "MIIEow" not in pem_out
    assert pem_out == "<key>"

    full_cert = "-----BEGIN CERTIFICATE-----MIIBkTCB-----END CERTIFICATE-----"
    assert "CERTIFICATE" not in scrub(full_cert)
    assert "MIIBkTCB" not in scrub(full_cert)

    bearer_out = scrub("Authorization: Bearer abcdef1234567890")
    assert "abcdef1234567890" not in bearer_out
    assert "Bearer" not in bearer_out

    password_out = scrub("password=hunter2pass")
    assert "hunter2pass" not in password_out
    assert "<key>" in password_out

    phone_out = scrub("联系人手机号 13800138000")
    assert "13800138000" not in phone_out

    email_out = scrub("alice@example.com")
    assert "alice@example.com" not in email_out

    id_out = scrub("110105194912310021")
    assert "110105194912310021" not in id_out

    dsn_out = scrub("mysql://dg_ro:supersecret@control_db:3306/dg_lab")
    assert "supersecret" not in dsn_out
    assert "<dsn>" in dsn_out

    key_out = scrub("sk-live-abcdef123456")
    assert key_out == "<key>"
    assert scrub("AKIAIOSFODNN7EXAMPLE") == "<key>"

    sql_out = scrub("SELECT * FROM orders WHERE phone='13800138000'")
    assert "13800138000" not in sql_out
    assert "<sql>" in sql_out

    for sample in (jwt, truncated_pem, bearer_out, password_out, phone_out, dsn_out, sql_out):
        cleaned = scrub(sample)
        assert scrub(cleaned) == cleaned, f"scrub 非幂等：{sample!r}"


# ---------------------------------------------------------------------------
# 3. 记忆：BM25 混合检索 + 预算化工作记忆
# ---------------------------------------------------------------------------

_NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
_TENANT = "tenant_v91"


def _confirmations(content: dict[str, Any]) -> tuple[Confirmation, ...]:
    digest = content_digest(content)
    return (
        Confirmation(
            stage=1,
            confirmed_by="reviewer_stage1",
            confirmed_at="2026-04-30T00:00:00+00:00",
            content_digest=digest,
        ),
        Confirmation(
            stage=2,
            confirmed_by="reviewer_stage2",
            confirmed_at="2026-04-30T01:00:00+00:00",
            content_digest=digest,
        ),
    )


def _entry(
    knowledge_id: str,
    *,
    content: dict[str, Any],
    validation_level: ValidationLevel = ValidationLevel.SINGLE_CASE,
) -> KnowledgeEntry:
    return KnowledgeEntry(
        knowledge_id=knowledge_id,
        revision=1,
        tenant_id=_TENANT,
        kind=MemoryKind.SEMANTIC,
        status=KnowledgeStatus.INDEXED,
        db_engine="mysql",
        version_min="8.0",
        version_max="8.4",
        adapter_version=None,
        capability_scope=(),
        environment_fingerprint_digest=None,
        risk_scope=(),
        evidence_ids=("ev_v91",),
        test_case_ids=(),
        validation_level=validation_level,
        reviewed_by="reviewer_v91",
        reviewed_at="2026-05-01T00:00:00+00:00",
        effective_from="2020-01-01T00:00:00+00:00",
        effective_until="2035-01-01T00:00:00+00:00",
        source_license="internal",
        content=content,
        redaction_version="redaction-v2",
        confirmations=_confirmations(content),
        content_digest=content_digest(content),
    )


def _query(text: str) -> MemoryQuery:
    return MemoryQuery(
        tenant_id=_TENANT,
        db_engine="mysql",
        db_version="8.0.46",
        adapter_version=None,
        capabilities=(),
        environment_fingerprint_digest=None,
        risk_level="R0",
        text=text,
    )


def test_memory_bm25_hybrid_scoring_and_working_set_budget_compaction() -> None:
    canonical_payload = {"note": "canonical baseline"}
    entries = [
        # 前两名同 digest（高可信 FIELD），避免触发冲突判定；用于让其余候选进入 available。
        _entry(
            "knw_canon_a",
            content=canonical_payload,
            validation_level=ValidationLevel.FIELD,
        ),
        _entry(
            "knw_canon_b",
            content=canonical_payload,
            validation_level=ValidationLevel.FIELD,
        ),
        _entry("knw_rare", content={"symptom": "deadlock on ledger"}),
        _entry(
            "knw_common",
            content={"symptom": "lock lock lock wait timeout on orders table"},
        ),
        _entry(
            "knw_noise",
            content={
                "symptom": "lock io affinity noise filler background telemetry"
            },
        ),
    ]
    query = _query("deadlock lock")
    base = HybridRetriever(max_hits=10).search(query=query, entries=entries, now=_NOW)
    hit_ids = [hit.knowledge_id for hit in base.hits]
    assert hit_ids[0] == "knw_rare", hit_ids
    assert "knw_common" in hit_ids and "knw_noise" in hit_ids
    by_id = {hit.knowledge_id: hit for hit in base.hits}
    assert "deadlock" in by_id["knw_rare"].matched_terms
    # 稀有高相关术语（deadlock）排名高于高频泛词（lock）文档。
    assert by_id["knw_rare"].score > by_id["knw_common"].score > by_id["knw_noise"].score > 0.0
    assert by_id["knw_canon_a"].score == 0.0

    # 输入反转不改变确定性排序。
    reversed_outcome = HybridRetriever(max_hits=10).search(
        query=query, entries=list(reversed(entries)), now=_NOW
    )
    assert [hit.knowledge_id for hit in reversed_outcome.hits] == hit_ids

    semantic_values = {
        "knw_rare": 0.2,
        "knw_common": 0.5,
        "knw_noise": 2.5,  # 越界，应钳位到 1.0
        "knw_canon_a": 0.0,
        "knw_canon_b": 0.0,
    }

    def semantic_scorer(_text: str, entry: KnowledgeEntry) -> float:
        return semantic_values.get(entry.knowledge_id, 0.0)

    pure_semantic = HybridRetriever(max_hits=10).search(
        query=query,
        entries=entries,
        now=_NOW,
        semantic_scorer=semantic_scorer,
        semantic_weight=1.0,
    )
    pure_by_id = {hit.knowledge_id: hit for hit in pure_semantic.hits}
    assert pure_semantic.hits[0].knowledge_id == "knw_noise"
    assert pure_by_id["knw_noise"].score == pytest.approx(1.0)
    assert pure_by_id["knw_common"].score == pytest.approx(0.5)

    hybrid = HybridRetriever(max_hits=10).search(
        query=query,
        entries=entries,
        now=_NOW,
        semantic_scorer=semantic_scorer,
        semantic_weight=0.5,
    )
    hybrid_by_id = {hit.knowledge_id: hit for hit in hybrid.hits}
    for knowledge_id, hit in by_id.items():
        expected = 0.5 * hit.score + 0.5 * min(
            1.0, max(0.0, semantic_values[knowledge_id])
        )
        assert hybrid_by_id[knowledge_id].score == pytest.approx(expected)

    # 权重为 0 时不改变纯词法得分。
    zero_weight = HybridRetriever(max_hits=10).search(
        query=query,
        entries=entries,
        now=_NOW,
        semantic_scorer=semantic_scorer,
        semantic_weight=0.0,
    )
    assert {hit.knowledge_id: hit.score for hit in zero_weight.hits} == {
        hit.knowledge_id: hit.score for hit in base.hits
    }

    # ---- WorkingSet 生命周期与预算裁剪 ----
    working = WorkingSet()
    for index in range(10):
        working.add_hypothesis(statement=f"假设{index}", confidence="LOW")
    for index in range(10):
        working.add_todo(f"待办{index}")
    working.update_hypothesis(0, status="refuted", confidence="LOW")
    working.update_hypothesis(1, status="confirmed", confidence="HIGH", evidence_id="ev_confirm")
    for index in range(8):
        working.complete_todo(index)

    snapshot = working.snapshot()
    assert snapshot.hypotheses[0]["status"] == "refuted"
    assert snapshot.hypotheses[1]["status"] == "confirmed"
    assert snapshot.hypotheses[1]["evidence_id"] == "ev_confirm"
    assert snapshot.completed_todos == tuple(f"待办{index}" for index in range(8))

    prompt = working.to_prompt_dict(max_chars=300)
    serialized = json.dumps(prompt, ensure_ascii=False)
    assert prompt["truncated"] is True
    assert len(serialized) <= 300
    assert len(json.dumps(prompt)) <= 300
    assert "待办8" in serialized or "待办9" in serialized
    assert any(f"假设{index}" in serialized for index in (1, 2, 3))
    assert "假设0" not in serialized
    assert "待办0" not in serialized

    full_prompt = working.to_prompt_dict(max_chars=6000)
    assert full_prompt["truncated"] is False
    assert len(json.dumps(full_prompt)) <= 6000
    assert len(full_prompt["todos"]) == 2
    assert "completed_todos" in full_prompt

    with pytest.raises(ValueError):
        working.update_hypothesis(0, status="unknown")
    with pytest.raises(IndexError):
        working.complete_todo(99)


# ---------------------------------------------------------------------------
# 4. MySQL MCP 桥接对称契约 + 适配器契约核验
# ---------------------------------------------------------------------------

_EXPECTED_MYSQL_TOOLS = {
    "get_connection_snapshot",
    "get_query_stats",
    "get_lock_wait_edges",
    "get_lock_details",
    "get_transaction_metadata",
    "explain_query",
    "get_table_stats",
}


class _StubMysqlClient:
    database_id = "lab_mysql_01"
    database = "dg_lab"

    def __init__(self) -> None:
        self.fetch_calls = 0

    def fetch_all(
        self,
        sql: str,
        params: tuple[Any, ...] | None = None,
        *,
        max_rows: int | None = None,
    ) -> list[dict[str, Any]]:
        self.fetch_calls += 1
        if "VERSION()" in sql:
            return [{"version": "8.0.46", "ps_enabled": 1}]
        if "SELECT TABLE_SCHEMA" in sql:
            return []
        if "information_schema.TABLES" in sql:
            return [{"table_name": name} for name in (params or ())]
        if "setup_consumers" in sql:
            return [{"name": "events_statements_current", "enabled": "YES"}]
        if "information_schema.innodb_trx" in sql:
            return [{"n": 0}]
        return []

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> int:
        raise AssertionError("只读 MCP 桥接不应执行写 SQL")


def _tool_context(client: Any) -> ToolContext:
    return ToolContext(
        client=client,
        task_id="task_v91",
        run_id="run_v91",
        tool_call_id="call_v91",
    )


def test_mysql_mcp_bridge_symmetry_and_adapter_contract_verifier() -> None:
    client = _StubMysqlClient()
    adapter = MySQLAdapter(client)
    bridge = MySQLMcpBridge(adapter)
    assert bridge.engine is DbEngine.MYSQL
    assert isinstance(bridge, McpToolBridgeProtocol)
    assert MYSQL_MCP_READONLY_TOOLS == _EXPECTED_MYSQL_TOOLS

    tools = bridge.list_tools()
    assert {tool["name"] for tool in tools} == _EXPECTED_MYSQL_TOOLS
    for tool in tools:
        assert set(tool) == {"name", "description", "inputSchema", "available"}
        assert isinstance(tool["description"], str) and tool["description"]
        assert isinstance(tool["inputSchema"], dict)
        assert tool["available"] is True

    context = _tool_context(client)
    known = bridge.call_tool(
        "get_table_stats", {"database_name": "dg_lab"}, context=context
    )
    assert known.tool_name == "get_table_stats"
    assert known.status in {ToolStatus.SUCCESS, ToolStatus.PARTIAL}
    assert known.error is None
    assert known.source.engine == "mysql"

    fetch_calls_before = client.fetch_calls
    unknown = bridge.call_tool(
        "execute_arbitrary_sql", {"sql": "DROP TABLE x"}, context=context
    )
    assert unknown.status is ToolStatus.DENIED
    assert unknown.error is not None
    assert unknown.error.code == "TOOL_NOT_FOUND"
    assert client.fetch_calls == fetch_calls_before

    write_tool = bridge.call_tool(
        "mysql_lab_update_order_note", {"note": "x"}, context=context
    )
    assert write_tool.status is ToolStatus.DENIED
    assert write_tool.error is not None
    assert write_tool.error.code == "TOOL_NOT_FOUND"

    report = bridge.probe_capabilities()
    assert isinstance(report, CapabilityReport)
    assert report.engine is DbEngine.MYSQL
    assert report.database_id == "lab_mysql_01"

    # 合规适配器返回空违规列表。
    assert verify_adapter_contract(adapter) == []

    # 混入写工具的伪适配器必须被明确捕获。
    class _WriteToolAdapter:
        engine = DbEngine.MYSQL
        adapter_version = "1.0"
        database_id = "fake_db"

        def probe_capabilities(self) -> CapabilityReport:
            raise AssertionError("核验器不应调用 probe_capabilities")

        def tool_specs(self) -> list[Any]:
            return [
                SimpleNamespace(
                    definition=SimpleNamespace(
                        name="danger_write", side_effect="write"
                    ),
                    engine=DbEngine.MYSQL,
                    available=True,
                )
            ]

        def call_tool(self, name: str, context: ToolContext, params: Any = None):
            raise AssertionError("核验器不应调用 call_tool")

    violations = verify_adapter_contract(_WriteToolAdapter())
    assert violations
    assert any("danger_write" in item and "write" in item for item in violations)

    class _IncompleteAdapter:
        engine = "mysql"
        adapter_version = ""
        database_id = "db"

    incomplete = verify_adapter_contract(_IncompleteAdapter())
    joined = " | ".join(incomplete)
    for expected in ("engine", "adapter_version", "probe_capabilities", "tool_specs", "call_tool"):
        assert expected in joined


# ---------------------------------------------------------------------------
# 5. 生产 / 测试边界门禁
# ---------------------------------------------------------------------------


def _prod_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "env": "prod",
        "auth_mode": "token",
        "ro_dsn": "mysql://dg_ro:p@127.0.0.1:3306/dg_lab",
        "rw_dsn": "mysql://dg_rw:p@127.0.0.1:3306/dg_lab",
        "model_provider": "fake",
        "model_name": "fake-diagnostic-1",
        "model_role_models": {},
        "gateway_signing_key": "prod-test-signing-key-v91",
        "rate_limit_per_minute": 60,
        "hsts_max_age_s": 31_536_000,
    }
    values.update(overrides)
    return Settings(**values)


def test_production_boundary_blocks_fake_provider_and_lab_write_stack() -> None:
    prod_settings = _prod_settings()
    with pytest.raises(ConfigError) as fake_exc:
        build_model_gateway(prod_settings)
    assert "FAKE_PROVIDER_FORBIDDEN_IN_PROD" in str(fake_exc.value.message)
    assert fake_exc.value.details.get("reason") == "FAKE_PROVIDER_FORBIDDEN_IN_PROD"

    lab_row = {"status": "LAB", "db_engine": "mysql", "tenant_id": "tenant_local"}
    assert is_lab_mysql_target(lab_row, "mysql") is True

    # prod 环境：build_lab_registry 不注册任何 lab_* 写工具（包括过滤已有写工具的 base）。
    prod_registry = build_lab_registry(
        None, lab_row, "mysql", app_env="prod"
    )
    assert [
        definition.name
        for definition in prod_registry.definitions()
        if definition.side_effect == "write"
    ] == []
    assert set(prod_registry.names()).isdisjoint(
        {
            "mysql_lab_update_order_note",
            "mysql_lab_advance_order_status",
            "mysql_lab_revert_order_status",
        }
    )

    dev_registry = build_lab_registry(None, lab_row, "mysql", app_env="dev")
    dev_writes = sorted(
        definition.name
        for definition in dev_registry.definitions()
        if definition.side_effect == "write"
    )
    assert dev_writes == [
        "mysql_lab_advance_order_status",
        "mysql_lab_revert_order_status",
        "mysql_lab_update_order_note",
    ]
    prod_from_dev = build_lab_registry(
        dev_registry, lab_row, "mysql", app_env="prod"
    )
    assert [
        definition.name
        for definition in prod_from_dev.definitions()
        if definition.side_effect == "write"
    ] == []
    # test 环境保持既有行为。
    test_registry = build_lab_registry(None, lab_row, "mysql", app_env="test")
    assert [
        definition.name
        for definition in test_registry.definitions()
        if definition.side_effect == "write"
    ]

    with pytest.raises(ConfigError) as stack_exc:
        build_lab_stack(
            settings=prod_settings,
            control_client=object(),  # type: ignore[arg-type]
            environment_row=lab_row,
            ro_client=object(),  # type: ignore[arg-type]
            rw_client=object(),  # type: ignore[arg-type]
        )
    assert "LAB_STACK_FORBIDDEN_IN_PROD" in str(stack_exc.value.message)
    assert stack_exc.value.details.get("reason") == "LAB_STACK_FORBIDDEN_IN_PROD"

    # dev 环境 fake provider 仍可正常装配。
    dev_settings = _prod_settings(
        env="dev",
        gateway_signing_key=None,
        rate_limit_per_minute=0,
        hsts_max_age_s=0,
    )
    gateway = build_model_gateway(dev_settings)
    assert gateway.adapter.provider == "fake"
