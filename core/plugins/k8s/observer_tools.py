"""K8s 只读观察工具（G06）：把离线 Manifest 事实适配为只读派发工具。

安全边界：
- 只消费调用方显式提供的离线清单（沙箱夹具/已采集事实），**不连接任何真实集群**；
- 无清单事实时显式返回 ``K8S_FACTS_UNAVAILABLE``（fail closed），不把"没采到"
  伪装成"未发现风险"；
- 输出只暴露 ``ProbeFinding.public_view()``，原始 Manifest 文本不回传（脱敏前证据
  仅保留在控制面），最终仍经 Worker ``RedactionGate`` 复核。
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.plugins.contracts import DOMAIN_K8S, TargetAsset
from core.plugins.k8s.plugin import K8sProbe
from core.tools.contracts import (
    ToolContext,
    ToolDefinition,
    ToolError,
    ToolResult,
    ToolSource,
    ToolStatus,
)
from core.tools.registry import ToolRegistry


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class K8sProbeInput(BaseModel):
    """K8s 离线清单观察参数。"""

    model_config = ConfigDict(extra="forbid")

    asset_id: str = Field(default="k8s-offline", min_length=1, max_length=64)
    manifests: list[str] = Field(
        default_factory=list,
        max_length=200,
        description="已采集的 Manifest 文本；为空表示事实不可用，工具将 fail closed",
    )
    has_network_policy: bool = Field(
        default=True,
        description="命名空间是否已存在默认拒绝的 NetworkPolicy（离线事实）",
    )
    max_findings: int = Field(default=50, ge=1, le=200)


class K8sProbeTool:
    """只读 K8s Manifest 基线观察工具。"""

    name: ClassVar[str] = "k8s_probe_manifests"
    description: ClassVar[str] = (
        "对已采集的 Kubernetes Manifest 做只读基线审计（特权容器/宿主命名空间/RBAC 通配/NetworkPolicy），"
        "不连接真实集群。"
    )

    def __init__(self) -> None:
        self._definition = ToolDefinition(
            name=self.name,
            description=self.description,
            side_effect="read",
            risk_level="R0",
            operation_class="observe",
            permissions=["k8s:read"],
            required_role="dg_ro",
            input_schema=K8sProbeInput.model_json_schema(),
            output_schema={
                "type": "object",
                "properties": {
                    "asset_id": {"type": "string"},
                    "domain": {"type": "string"},
                    "findings_count": {"type": "integer"},
                    "findings": {"type": "array", "items": {"type": "object"}},
                },
            },
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def run(
        self, context: ToolContext, params: dict[str, Any] | None = None
    ) -> ToolResult:
        started_at = _utc_now_iso()
        started = time.perf_counter()
        status = ToolStatus.SUCCESS
        error: ToolError | None = None
        warnings: list[str] = []
        data: dict[str, Any] = {}

        try:
            validated = K8sProbeInput.model_validate(params or {})
            if not validated.manifests:
                status = ToolStatus.DENIED
                error = ToolError(
                    code="K8S_FACTS_UNAVAILABLE",
                    message="未提供 K8s 离线清单事实，拒绝给出空报告",
                    details={"asset_id": validated.asset_id},
                )
            else:
                probe = K8sProbe()
                probe.set_facts(
                    validated.asset_id,
                    {
                        "manifests": [{"text": text} for text in validated.manifests],
                        "has_network_policy": validated.has_network_policy,
                    },
                )
                report = probe.collect(
                    TargetAsset(
                        asset_id=validated.asset_id,
                        domain=DOMAIN_K8S,
                        engine="kubernetes",
                        endpoint="k8s://offline",
                    )
                )
                findings = [
                    item.public_view()
                    for item in report.findings[: validated.max_findings]
                ]
                data = {
                    "asset_id": report.asset_id,
                    "domain": report.domain,
                    "findings_count": len(report.findings),
                    "findings_truncated": len(report.findings) > len(findings),
                    "findings": findings,
                    "probe_tool": report.probe_tool,
                    "read_only": report.read_only,
                    "evidence_withheld": True,
                }
                if report.findings:
                    warnings.append("原始 Manifest 证据不回传；请按 finding_id/location 复核")
        except ValidationError as exc:
            status = ToolStatus.ERROR
            error = ToolError(
                code="REQUEST_INVALID",
                message="K8s 观察参数校验失败",
                details={
                    "errors": [
                        {"loc": list(item["loc"]), "msg": item["msg"]}
                        for item in exc.errors()
                    ]
                },
            )
        except Exception as exc:  # noqa: BLE001
            status = ToolStatus.ERROR
            error = ToolError(
                code="INTERNAL",
                message="K8s 只读观察执行失败",
                details={"reason": str(exc)[:200]},
            )

        database_id = str(
            getattr(context.client, "database_id", "") or "k8s:offline"
        )
        return ToolResult(
            tool_name=self.name,
            status=status,
            task_id=context.task_id,
            run_id=context.run_id,
            tool_call_id=context.tool_call_id,
            started_at=started_at,
            duration_ms=round((time.perf_counter() - started) * 1000, 2),
            data=data,
            warnings=warnings,
            error=error,
            source=ToolSource(
                database_id=database_id,
                db_version="kubernetes",
                collected_at=_utc_now_iso(),
            ),
        )


def build_k8s_observer_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(K8sProbeTool())
    return registry


__all__ = ["K8sProbeInput", "K8sProbeTool", "build_k8s_observer_registry"]