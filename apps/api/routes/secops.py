"""SecOps 多 Agent 报告 API（V3.0 / P4-T2）：跨栈 SARIF v2.1.0 导出与插件矩阵。

两个只读端点，统一要求 `report:read` 权限：

- ``POST /v1/secops/sarif``：把扫描结果渲染为标准 SARIF v2.1.0，
  同一份报告内可同时出现 ``db://<asset>`` 与 ``file://<path>#L<line>`` 位置，
  供 SIEM / SOAR / CI-CD 直接消费；
- ``GET /v1/secops/plugins``：返回已装配业务域插件的能力矩阵（SDK 契约版本 + 沙箱模式）。

安全边界：

- **不接受原始证据**：请求模型显式禁止 ``evidence`` 等字段（``extra="forbid"``），
  避免把未脱敏载荷经报告端点带出控制面；
- **不落盘**：以响应体返回，不写服务器文件；
- 报告属性只放租户 ID、工作流 ID 等标识，不含凭据。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from apps.api.deps import get_principal
from core.config import get_settings
from core.logging import get_logger
from core.plugins.appsec.plugin import AppSecPlugin
from core.plugins.contracts import ProbeFinding, RemediationProposal, proposal_from_dict
from core.plugins.database.plugin import DatabasePlugin
from core.plugins.host.plugin import HostPlugin
from core.plugins.k8s.plugin import K8sPlugin
from core.plugins.registry import DomainPluginRegistry
from core.plugins.sandbox_manager import ALL_MODES
from core.plugins.sdk import CONTRACTS_VERSION, CrossStackSarifReporter, describe_plugin
from core.security.authz import ensure_permission
from core.security.models import Principal
from core.security.roles import Permission
from core.telemetry.kpi import KpiCalculator, KpiStore, load_kpi_records_from_control_client
from database.mysql.connection import MysqlClient

logger = get_logger(__name__)

router = APIRouter(prefix="/v1/secops", tags=["secops"])

MAX_FINDINGS_PER_REPORT = 500


class FindingPayload(BaseModel):
    """报告用发现项：刻意**不含** evidence，避免未脱敏载荷外带。"""

    model_config = ConfigDict(extra="forbid")

    finding_id: str = Field(min_length=1, max_length=128)
    asset_id: str = Field(min_length=1, max_length=128)
    domain: str = Field(min_length=1, max_length=32)
    category: str = Field(min_length=1, max_length=64)
    rule_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=512)
    base_cvss: float = Field(ge=0.0, le=10.0)
    cve_id: str | None = Field(default=None, max_length=32)
    location: str = Field(default="", max_length=512)
    tags: tuple[str, ...] = ()
    suppressed_as_noise: bool = False

    def to_finding(self) -> ProbeFinding:
        return ProbeFinding(
            finding_id=self.finding_id,
            asset_id=self.asset_id,
            domain=self.domain,
            category=self.category,
            rule_id=self.rule_id,
            title=self.title,
            evidence="",
            base_cvss=self.base_cvss,
            cve_id=self.cve_id,
            location=self.location,
            tags=self.tags,
            suppressed_as_noise=self.suppressed_as_noise,
        )


class ProposalPayload(BaseModel):
    """提案摘要：只用于回填审批摘要、回滚状态与跨栈引用。"""

    model_config = ConfigDict(extra="forbid")

    proposal_id: str = Field(min_length=1, max_length=128)
    finding_id: str = Field(min_length=1, max_length=128)
    asset_id: str = Field(min_length=1, max_length=128)
    domain: str = Field(min_length=1, max_length=32)
    plugin_id: str = Field(default="", max_length=128)
    mitigation: str = Field(default="", max_length=4096)
    standard_fix: str = Field(default="", max_length=65536)
    upgrade_path: str = Field(default="", max_length=4096)
    rollback: dict[str, Any] = Field(default_factory=dict)
    impact: dict[str, Any] = Field(default_factory=dict)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    round: int = Field(default=1, ge=1, le=3)
    code_refs: tuple[dict[str, Any], ...] = ()
    notes: tuple[str, ...] = ()

    def to_proposal(self) -> RemediationProposal:
        return proposal_from_dict(self.model_dump())


class SarifExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    findings: list[FindingPayload] = Field(min_length=1, max_length=MAX_FINDINGS_PER_REPORT)
    proposals: list[ProposalPayload] = Field(default_factory=list, max_length=MAX_FINDINGS_PER_REPORT)
    run: dict[str, Any] = Field(default_factory=dict)


def build_default_plugin_registry() -> DomainPluginRegistry:
    """构造内置业务域插件矩阵（无 I/O、无凭据，仅用于能力发现）。

    说明：这里不装配多模态网关，因此这些实例的 ``*_evidence_masked`` 工具不可用；
    报告端点只读取插件能力声明，不需要网关。
    """
    return (
        DomainPluginRegistry()
        .register(DatabasePlugin())
        .register(K8sPlugin())
        .register(HostPlugin())
        .register(AppSecPlugin())
    )


@router.post("/sarif")
def export_sarif(
    request: SarifExportRequest,
    principal: Principal = Depends(get_principal),
) -> JSONResponse:
    """渲染跨栈 SARIF v2.1.0（同步返回，不落盘）。"""
    ensure_permission(principal, Permission.REPORT_READ)

    findings = [item.to_finding() for item in request.findings]
    proposals = {item.finding_id: item.to_proposal() for item in request.proposals}
    run_properties: dict[str, Any] = {
        "tenantId": principal.tenant_id,
        "requestedBy": principal.user_id,
        **{str(key): value for key, value in request.run.items()},
    }

    sarif = CrossStackSarifReporter().build(
        findings=findings,
        proposals=proposals,
        run_properties=run_properties,
    )
    return JSONResponse(
        content=sarif,
        media_type="application/sarif+json",
        headers={"Content-Disposition": 'attachment; filename="secops.sarif"'},
    )


@router.get("/plugins")
def list_plugins(
    principal: Principal = Depends(get_principal),
) -> dict[str, Any]:
    """返回业务域插件能力矩阵（对接插件市场 / SOAR 资产发现）。"""
    ensure_permission(principal, Permission.REPORT_READ)
    registry = build_default_plugin_registry()
    return {
        "contracts_version": CONTRACTS_VERSION,
        "sandbox_modes": list(ALL_MODES),
        "domains": [describe_plugin(plugin) for plugin in registry.plugins()],
    }


def _build_control_kpi_client(request: Request) -> Any | None:
    """返回控制库只读客户端；测试/装配可经 ``app.state.kpi_control_client`` 注入。"""
    override = getattr(request.app.state, "kpi_control_client", None)
    if override is not None:
        return override
    try:
        settings = get_settings()
        return MysqlClient(
            settings.control_mysql_dsn(),
            database_id="dg_system",
            read_only=True,
            connect_timeout_s=settings.connect_timeout_s,
            statement_timeout_ms=settings.statement_timeout_ms,
            max_result_rows=settings.max_result_rows,
            pool_max_size=settings.db_pool_max_size,
            pool_idle_timeout_s=settings.db_pool_idle_timeout_s,
            ssl_ca=settings.mysql_ssl_ca,
            ssl_verify_cert=settings.mysql_ssl_verify_cert,
            ssl_verify_identity=settings.mysql_ssl_verify_identity,
        )
    except Exception as exc:  # noqa: BLE001 - 配置缺失/非法时端点必须降级而非 500
        logger.warning(
            "KPI 控制库配置不可用，降级为 NO_DATA",
            extra={"alert": "KPI_CONTROL_DB_UNAVAILABLE", "error": type(exc).__name__},
        )
        return None


@router.get("/kpi", include_in_schema=False)
def get_kpi(
    request: Request,
    principal: Principal = Depends(get_principal),
) -> dict[str, Any]:
    """企业运营北极星指标：MTTR / 有效告警精确率 / 重复引入率 / 成本与 Token。

    V7.0.1 HOTFIX-03：内存 store 为空时，只读聚合控制库已关闭任务（重启后仍可读）；
    控制库不可用/查询失败时安全降级为 NO_DATA，绝不 500 阻断端点。
    """
    ensure_permission(principal, Permission.REPORT_READ)
    store = getattr(request.app.state, "kpi_store", None)
    records = store.records() if isinstance(store, KpiStore) else ()
    source = "MEMORY"
    if not records:
        client = _build_control_kpi_client(request)
        if client is None:
            source = "UNAVAILABLE"
        else:
            try:
                records = load_kpi_records_from_control_client(client)
                source = "CONTROL_DB"
            except Exception as exc:  # noqa: BLE001 - 只读查询失败安全降级
                logger.warning(
                    "KPI 控制库聚合失败，降级为 NO_DATA",
                    extra={"alert": "KPI_CONTROL_DB_QUERY_FAILED", "error": type(exc).__name__},
                )
                records = ()
                source = "UNAVAILABLE"
    snapshot = KpiCalculator(records).snapshot()
    return {
        "status": "OK" if snapshot["sample_count"] else "NO_DATA",
        "tenant_id": principal.tenant_id,
        "source": source,
        "kpi": snapshot,
    }


__all__ = [
    "FindingPayload",
    "ProposalPayload",
    "SarifExportRequest",
    "build_default_plugin_registry",
    "export_sarif",
    "get_kpi",
    "list_plugins",
    "router",
]
