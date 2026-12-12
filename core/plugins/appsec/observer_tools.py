"""AppSec 只读源码/依赖扫描观察工具与工人注册表适配（G06）。

本模块把既有的 :func:`core.scanners.repo_scanner.scan_repository` 包装成符合
:class:`core.tools.contracts.ToolDefinition` 的只读观察工具：
- 全程零目标库连接、零网络出站、零写副作用（``side_effect="read"``）；
- 目录入参必须落在允许的工作区白名单内（路径穿越一律 fail closed 拒绝）；
- 独立于 :func:`database.observers.build_observer_registry`，不改动既有 10 支
  MySQL 只读观察工具集合与门禁清单契约。
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.scanners.repo_scanner import RepoScanConfig, scan_repository
from core.tools.contracts import (
    ToolContext,
    ToolDefinition,
    ToolError,
    ToolResult,
    ToolSource,
    ToolStatus,
)
from core.tools.registry import ToolRegistry
from core.plugins.host.observer_tools import build_host_observer_registry
from core.plugins.k8s.observer_tools import build_k8s_observer_registry
from database.observers import build_observer_registry


class AppSecRepoScanInput(BaseModel):
    """AppSec 只读仓库扫描参数。"""

    model_config = ConfigDict(extra="forbid")

    repo_path: str = Field(
        default=".",
        min_length=1,
        max_length=512,
        description="待扫描的代码目录（相对允许根目录或白名单内路径）",
    )
    changed_only: bool = Field(
        default=False,
        description="为 true 时仅扫描相对 base_ref 或工作区变更文件",
    )
    base_ref: str | None = Field(
        default=None,
        max_length=128,
        description="changed_only 时的 Git 基线引用",
    )
    include_tests: bool = Field(
        default=False,
        description="是否将测试代码也纳入 AppSec 探针扫描",
    )
    max_findings: int = Field(
        default=25,
        ge=1,
        le=200,
        description="摘要返回的高风险发现最大条数",
    )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_scoped_directory(
    raw_path: str, allowed_roots: tuple[Path, ...]
) -> Path | None:
    """将输入路径规范化并校验其位于允许扫描的根目录之内。"""
    candidate = Path(raw_path).expanduser()
    resolved = (
        (allowed_roots[0] / candidate).resolve()
        if not candidate.is_absolute()
        else candidate.resolve()
    )
    for root in allowed_roots:
        if resolved == root or root in resolved.parents:
            return resolved
    return None


class AppSecRepoScanTool:
    """只读 AppSec 本地仓库扫描工具（SAST + 离线 SCA + 威胁模型摘要）。"""

    name: ClassVar[str] = "appsec_scan_repo"
    description: ClassVar[str] = (
        "只读扫描工作区仓库的源码安全风险（SQLi/密钥硬编码/SSRF/SCA CVE 等），不修改任何文件。"
    )

    def __init__(self, *, allowed_roots: Sequence[Path] | None = None) -> None:
        roots = tuple(Path(item).resolve() for item in (allowed_roots or (Path.cwd(),)))
        self._allowed_roots = roots
        self._definition = ToolDefinition(
            name=self.name,
            description=self.description,
            side_effect="read",
            risk_level="R0",
            operation_class="observe",
            permissions=["appsec:read"],
            required_role="dg_ro",
            input_schema=AppSecRepoScanInput.model_json_schema(),
            output_schema={
                "type": "object",
                "properties": {
                    "asset_id": {"type": "string"},
                    "highest_priority": {"type": "string"},
                    "scanned_files": {"type": "integer"},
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
            validated = AppSecRepoScanInput.model_validate(params or {})
            target = _resolve_scoped_directory(
                validated.repo_path, self._allowed_roots
            )
            if target is None:
                status = ToolStatus.DENIED
                error = ToolError(
                    code="PATH_OUT_OF_SCOPE",
                    message="禁止扫描允许工作区根目录之外的路径",
                    details={"repo_path": validated.repo_path},
                )
            elif not target.is_dir():
                status = ToolStatus.ERROR
                error = ToolError(
                    code="REQUEST_INVALID",
                    message="扫描目标路径不存在或不是目录",
                    details={"repo_path": validated.repo_path},
                )
            else:
                report = scan_repository(
                    RepoScanConfig(
                        repo_root=target,
                        changed_only=validated.changed_only,
                        base_ref=validated.base_ref,
                        include_tests=validated.include_tests,
                    )
                )
                findings = [
                    item.public_view()
                    for item in report.findings[: validated.max_findings]
                ]
                warnings = list(report.warnings)
                data = {
                    "asset_id": report.asset_id,
                    "domains": list(report.domains),
                    "highest_priority": report.highest_priority,
                    "scanned_files": report.scanned_files,
                    "findings_count": len(report.findings),
                    "findings_truncated": len(report.findings) > len(findings),
                    "findings": findings,
                    "inventory": report.inventory.summary(),
                }
        except ValidationError as exc:
            status = ToolStatus.ERROR
            error = ToolError(
                code="REQUEST_INVALID",
                message="AppSec 扫描参数校验失败",
                details={"errors": [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]},
            )
        except Exception as exc:  # noqa: BLE001
            status = ToolStatus.ERROR
            error = ToolError(
                code="INTERNAL",
                message="AppSec 只读扫描执行失败",
                details={"reason": str(exc)[:200]},
            )

        database_id = str(getattr(context.client, "database_id", "") or "appsec:local")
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
                db_version="appsec",
                collected_at=_utc_now_iso(),
            ),
        )


def build_appsec_observer_registry(
    *, allowed_roots: Sequence[Path] | None = None
) -> ToolRegistry:
    """构造仅包含 AppSec 只读扫描工具的注册表。"""
    registry = ToolRegistry()
    registry.register(AppSecRepoScanTool(allowed_roots=allowed_roots))
    return registry


def build_worker_readonly_registry(
    *, allowed_roots: Sequence[Path] | None = None
) -> ToolRegistry:
    """构造 Worker 只读派发器注册表：DB 观察器 + AppSec + K8s + Host。"""
    combined = ToolRegistry()
    for registry in (
        build_observer_registry(),
        build_appsec_observer_registry(allowed_roots=allowed_roots),
        build_k8s_observer_registry(),
        build_host_observer_registry(),
    ):
        for name in registry.names():
            combined.register(registry.get(name))
    return combined


__all__ = [
    "AppSecRepoScanInput",
    "AppSecRepoScanTool",
    "build_appsec_observer_registry",
    "build_worker_readonly_registry",
]
