"""Host 只读观察工具（G06）：把离线主机基线事实适配为只读派发工具。

安全边界：
- 只消费调用方显式提供的离线事实（sshd 配置/内核版本/目录/用户），**不执行任何
  远程命令、不建立 SSH 连接**；
- 无任何基线事实时显式返回 ``HOST_FACTS_UNAVAILABLE``（fail closed），不把"没采到"
  伪装成"主机健康"；
- 输出只暴露 ``ProbeFinding.public_view()``，原始 sshd/目录/用户证据不回传。
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.plugins.contracts import DOMAIN_HOST, TargetAsset
from core.plugins.host.plugin import HostProbe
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


class HostProbeInput(BaseModel):
    """Host 离线基线观察参数。"""

    model_config = ConfigDict(extra="forbid")

    asset_id: str = Field(default="host-offline", min_length=1, max_length=64)
    endpoint: str = Field(
        default="host://offline",
        max_length=256,
        description="已脱敏的主机定位描述（不接受凭据）",
    )
    ssh: dict[str, Any] = Field(
        default_factory=dict,
        description="sshd 基线事实：permit_root_login / password_authentication",
    )
    kernel: dict[str, Any] = Field(
        default_factory=dict,
        description="内核事实：running / baseline",
    )
    world_writable: list[str] = Field(default_factory=list, max_length=200)
    users: list[dict[str, Any]] = Field(default_factory=list, max_length=200)
    max_findings: int = Field(default=50, ge=1, le=200)


class HostProbeTool:
    """只读主机基线观察工具。"""

    name: ClassVar[str] = "host_probe_baseline"
    description: ClassVar[str] = (
        "对已采集的主机基线事实做只读审计（SSH 弱配置/内核落后/全局可写目录/sudo 免密），"
        "不连接真实主机。"
    )

    def __init__(self) -> None:
        self._definition = ToolDefinition(
            name=self.name,
            description=self.description,
            side_effect="read",
            risk_level="R0",
            operation_class="observe",
            permissions=["host:read"],
            required_role="dg_ro",
            input_schema=HostProbeInput.model_json_schema(),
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
            validated = HostProbeInput.model_validate(params or {})
            has_facts = bool(
                validated.ssh
                or validated.kernel
                or validated.world_writable
                or validated.users
            )
            if not has_facts:
                status = ToolStatus.DENIED
                error = ToolError(
                    code="HOST_FACTS_UNAVAILABLE",
                    message="未提供主机基线事实，拒绝给出空报告",
                    details={"asset_id": validated.asset_id},
                )
            else:
                probe = HostProbe()
                probe.set_facts(
                    validated.asset_id,
                    {
                        "ssh": dict(validated.ssh),
                        "kernel": dict(validated.kernel),
                        "world_writable": list(validated.world_writable),
                        "users": [dict(item) for item in validated.users],
                    },
                )
                report = probe.collect(
                    TargetAsset(
                        asset_id=validated.asset_id,
                        domain=DOMAIN_HOST,
                        engine="host",
                        endpoint=validated.endpoint,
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
                    warnings.append("原始主机基线证据不回传；请按 finding_id/location 复核")
        except ValidationError as exc:
            status = ToolStatus.ERROR
            error = ToolError(
                code="REQUEST_INVALID",
                message="Host 观察参数校验失败",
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
                message="Host 只读观察执行失败",
                details={"reason": str(exc)[:200]},
            )

        database_id = str(
            getattr(context.client, "database_id", "") or "host:offline"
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
                db_version="host",
                collected_at=_utc_now_iso(),
            ),
        )


def build_host_observer_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(HostProbeTool())
    return registry


__all__ = ["HostProbeInput", "HostProbeTool", "build_host_observer_registry"]