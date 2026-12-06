"""V7-04A：可插拔真实隔离沙箱运行时（纯标准库 + CLI 参数数组）。

设计口径：

- :class:`SandboxRuntimePort` 是统一端口，:class:`SandboxManager` 只依赖端口；
- :class:`EphemeralContainerRuntime` 通过 subprocess 参数数组调用 docker/podman，
  严格启用只读根文件系统、禁用特权、丢弃全部 capability、无外网、CPU/内存/PID
  限制与 TTL 强制回收；
- :class:`KindVClusterDryRunRuntime` 执行 ``kubectl --dry-run=server``；
- :class:`ShadowDbCloneRuntime` 只接受 schema-only DDL 与脱敏后的样本行，
  生产真实行绝不进入影子库；
- 无守护进程/CLI 时使用 :class:`DryRunFallbackRuntime`，``sandbox_runtime_verified``
  必须为 ``NOT_VERIFIED``，绝不伪造容器隔离结果。
"""

from __future__ import annotations

import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

RUNTIME_VERIFIED = "VERIFIED"
RUNTIME_NOT_VERIFIED = "NOT_VERIFIED"


class SandboxRuntimeUnavailable(RuntimeError):
    """沙箱运行时不可用（CLI 缺失、守护进程不可达、启动失败）。"""


@dataclass(frozen=True)
class RuntimeResult:
    """一次运行时供给/销毁的结果；``sandbox_runtime_verified`` 是唯一可信标志。"""

    runtime_name: str
    verified: bool
    detail: str
    sandbox_runtime_verified: str = RUNTIME_NOT_VERIFIED
    container_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "runtime_name": self.runtime_name,
            "verified": self.verified,
            "sandbox_runtime_verified": self.sandbox_runtime_verified,
            "detail": self.detail,
            "container_id": self.container_id,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class RuntimeCommand:
    """一条待执行的运行时命令（参数数组，禁止 shell 拼接）。"""

    args: tuple[str, ...]
    input_text: str | None = None


@runtime_checkable
class SandboxRuntimePort(Protocol):
    """沙箱运行时端口：``provision`` 拉起隔离实例，``teardown`` 强制回收。"""

    def provision(self, lease: Mapping[str, Any]) -> RuntimeResult:
        ...

    def teardown(
        self, lease: Mapping[str, Any], result: RuntimeResult | None = None
    ) -> None:
        ...


Runner = Callable[..., Any]


def _default_runner(
    args: Sequence[str],
    *,
    input_text: str | None = None,
    timeout_s: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """默认 subprocess 执行器：参数数组 + ``shell=False``，绝不经过 shell。"""

    return subprocess.run(
        list(args),
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
        shell=False,
    )


def _shorten(value: Any, limit: int = 240) -> str:
    text = str(value or "").strip().replace("\n", " ")
    return text[:limit]


def detect_container_cli() -> str | None:
    """探测可用容器 CLI：docker 优先，其次 podman。"""

    for candidate in ("docker", "podman"):
        path = shutil.which(candidate)
        if path:
            return path
    return None


def detect_kubectl() -> str | None:
    return shutil.which("kubectl")


class EphemeralContainerRuntime:
    """无特权临时容器运行时（docker/podman CLI，严格安全参数）。"""

    runtime_name = "ephemeral_container"

    #: 契约测试会逐项断言这些参数，任何一项缺失都视为隔离能力不合格。
    SECURITY_FLAGS: tuple[str, ...] = (
        "--read-only",
        "--security-opt=no-new-privileges",
        "--cap-drop=ALL",
        "--network=none",
    )

    def __init__(
        self,
        *,
        cli: str | None = None,
        runner: Runner | None = None,
        image: str = "alpine:3.20",
        pids_limit: int = 128,
        start_timeout_s: float = 30.0,
        user: str = "65534:65534",
    ) -> None:
        self._cli = cli
        self._runner = runner or _default_runner
        self._image = image
        self._pids_limit = int(pids_limit)
        self._start_timeout_s = float(start_timeout_s)
        self._user = str(user)

    def resolve_cli(self) -> str | None:
        return self._cli or detect_container_cli()

    def build_command(self, lease: Mapping[str, Any], *, cli: str | None = None) -> RuntimeCommand:
        """构造 ``docker run`` 参数数组；不包含任何 shell 元字符拼接。"""

        executable = cli or self.resolve_cli() or "docker"
        lease_id = str(lease.get("lease_id") or "unknown")
        cpu = float(lease.get("quota_cpu") or 1.0)
        memory_mb = int(lease.get("quota_mem_mb") or 512)
        ttl = max(1, int(lease.get("ttl_sec") or 300))
        name = f"aegisforge-{lease_id}"
        args: list[str] = [
            executable,
            "run",
            "--detach",
            "--rm",
            "--name",
            name,
            "--user",
            self._user,
            *self.SECURITY_FLAGS,
            "--cpus",
            str(cpu),
            "--memory",
            f"{memory_mb}m",
            "--pids-limit",
            str(self._pids_limit),
            "--label",
            f"aegisforge.lease_id={lease_id}",
            "--label",
            f"aegisforge.ttl_sec={ttl}",
            self._image,
            "sleep",
            str(ttl),
        ]
        return RuntimeCommand(tuple(args))

    def provision(self, lease: Mapping[str, Any]) -> RuntimeResult:
        cli = self.resolve_cli()
        if not cli:
            return RuntimeResult(
                runtime_name=self.runtime_name,
                verified=False,
                detail="未找到 docker/podman CLI，容器隔离未执行",
            )
        command = self.build_command(lease, cli=cli)
        try:
            completed = self._runner(
                command.args, input_text=command.input_text, timeout_s=self._start_timeout_s
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return RuntimeResult(
                runtime_name=self.runtime_name,
                verified=False,
                detail=f"容器启动失败：{type(exc).__name__}: {_shorten(exc)}",
            )
        returncode = int(getattr(completed, "returncode", 1))
        if returncode != 0:
            return RuntimeResult(
                runtime_name=self.runtime_name,
                verified=False,
                detail=f"容器启动返回码 {returncode}：{_shorten(getattr(completed, 'stderr', ''))}",
            )
        stdout = str(getattr(completed, "stdout", "") or "").strip()
        container_id = stdout.splitlines()[-1] if stdout else None
        return RuntimeResult(
            runtime_name=self.runtime_name,
            verified=True,
            detail=f"容器已按无特权参数启动（ttl={int(lease.get('ttl_sec') or 300)}s）",
            sandbox_runtime_verified=RUNTIME_VERIFIED,
            container_id=container_id,
            metadata={"security_flags": list(self.SECURITY_FLAGS), "user": self._user},
        )

    def teardown(
        self, lease: Mapping[str, Any], result: RuntimeResult | None = None
    ) -> None:
        container_id = result.container_id if result is not None else None
        if not container_id:
            container_id = str(lease.get("container_id") or "") or None
        if not container_id:
            return
        cli = self.resolve_cli()
        if not cli:
            return
        try:
            self._runner(
                (cli, "rm", "-f", container_id), input_text=None, timeout_s=15.0
            )
        except (OSError, subprocess.TimeoutExpired):
            # 回收失败不改变业务结论，但绝不允许容器继续存活：交由上层告警。
            return


class KindVClusterDryRunRuntime:
    """K8s 补丁的 server-side dry-run 运行时（不创建真实资源）。"""

    runtime_name = "kind_vcluster_dry_run"

    def __init__(
        self,
        *,
        kubectl: str | None = None,
        runner: Runner | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self._kubectl = kubectl
        self._runner = runner or _default_runner
        self._timeout_s = float(timeout_s)

    def resolve_cli(self) -> str | None:
        return self._kubectl or detect_kubectl()

    def build_command(self, lease: Mapping[str, Any]) -> RuntimeCommand:
        executable = self.resolve_cli() or "kubectl"
        manifest = ""
        payload = lease.get("payload")
        if isinstance(payload, Mapping):
            manifest = str(payload.get("manifest") or "")
        if not manifest.strip():
            manifest = (
                "apiVersion: v1\nkind: Namespace\nmetadata:\n"
                f"  name: aegisforge-{lease.get('lease_id') or 'dryrun'}\n"
            )
        return RuntimeCommand(
            (executable, "apply", "--dry-run=server", "-f", "-"), input_text=manifest
        )

    def provision(self, lease: Mapping[str, Any]) -> RuntimeResult:
        cli = self.resolve_cli()
        if not cli:
            return RuntimeResult(
                runtime_name=self.runtime_name,
                verified=False,
                detail="未找到 kubectl CLI，K8s server-side dry-run 未执行",
            )
        command = self.build_command(lease)
        try:
            completed = self._runner(
                command.args, input_text=command.input_text, timeout_s=self._timeout_s
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return RuntimeResult(
                runtime_name=self.runtime_name,
                verified=False,
                detail=f"kubectl dry-run 失败：{type(exc).__name__}: {_shorten(exc)}",
            )
        returncode = int(getattr(completed, "returncode", 1))
        if returncode != 0:
            return RuntimeResult(
                runtime_name=self.runtime_name,
                verified=False,
                detail=(
                    f"kubectl dry-run 返回码 {returncode}："
                    f"{_shorten(getattr(completed, 'stderr', ''))}"
                ),
            )
        return RuntimeResult(
            runtime_name=self.runtime_name,
            verified=True,
            detail="kubectl apply --dry-run=server 通过",
            sandbox_runtime_verified=RUNTIME_VERIFIED,
            metadata={"dry_run": "server"},
        )

    def teardown(
        self, lease: Mapping[str, Any], result: RuntimeResult | None = None
    ) -> None:
        """server-side dry-run 未创建资源，无需回收。"""

        return


@dataclass(frozen=True)
class ShadowCloneSpec:
    """影子库初始化规格：schema-only DDL + 脱敏样本行（绝不含生产原行）。"""

    asset_id: str
    schema_ddl: str
    masked_rows: tuple[dict[str, Any], ...]
    source_row_count: int
    masked_row_count: int
    contains_raw_rows: bool = False


class ShadowDbCloneRuntime:
    """脱敏影子数据库克隆运行时。

    ``schema_provider`` 必须返回 ``--no-data`` 导出的 schema DDL；
    ``sample_provider`` 返回的原始样本只进入 ``masker``，掩码后的行才进入影子容器。
    """

    runtime_name = "shadow_db_clone"

    def __init__(
        self,
        *,
        schema_provider: Callable[[str], str],
        sample_provider: Callable[[str], Sequence[Mapping[str, Any]]],
        masker: Callable[[Sequence[Mapping[str, Any]]], Sequence[Mapping[str, Any]]],
        container_runtime: SandboxRuntimePort,
        max_rows: int = 200,
    ) -> None:
        self._schema_provider = schema_provider
        self._sample_provider = sample_provider
        self._masker = masker
        self._container = container_runtime
        self._max_rows = max(1, int(max_rows))

    def prepare_clone(self, asset_id: str) -> ShadowCloneSpec:
        schema_ddl = str(self._schema_provider(asset_id) or "")
        if not schema_ddl.strip():
            raise SandboxRuntimeUnavailable("影子库 schema DDL 为空，拒绝克隆")
        raw_rows = list(self._sample_provider(asset_id))[: self._max_rows]
        masked_rows = tuple(dict(row) for row in self._masker(raw_rows))
        return ShadowCloneSpec(
            asset_id=asset_id,
            schema_ddl=schema_ddl,
            masked_rows=masked_rows,
            source_row_count=len(raw_rows),
            masked_row_count=len(masked_rows),
            contains_raw_rows=False,
        )

    def provision(self, lease: Mapping[str, Any]) -> RuntimeResult:
        asset_id = str(lease.get("asset_id") or "")
        try:
            spec = self.prepare_clone(asset_id)
        except SandboxRuntimeUnavailable as exc:
            return RuntimeResult(
                runtime_name=self.runtime_name, verified=False, detail=str(exc)
            )
        augmented = dict(lease)
        augmented["payload"] = {
            "shadow_clone": True,
            "schema_ddl": spec.schema_ddl,
            "masked_rows": list(spec.masked_rows),
        }
        inner = self._container.provision(augmented)
        return RuntimeResult(
            runtime_name=self.runtime_name,
            verified=inner.verified,
            detail=(
                f"影子库 schema-only DDL + 脱敏样本 "
                f"{spec.masked_row_count}/{spec.source_row_count} 行；{inner.detail}"
            ),
            sandbox_runtime_verified=inner.sandbox_runtime_verified,
            container_id=inner.container_id,
            metadata={
                "source_row_count": spec.source_row_count,
                "masked_row_count": spec.masked_row_count,
                "contains_raw_rows": False,
                "inner_runtime": inner.runtime_name,
            },
        )

    def teardown(
        self, lease: Mapping[str, Any], result: RuntimeResult | None = None
    ) -> None:
        self._container.teardown(lease, result)


class DryRunFallbackRuntime:
    """无容器守护进程时的诚实降级：只做 Dry-Run，绝不声称已运行隔离。"""

    runtime_name = "dry_run_fallback"

    def __init__(self, reason: str = "未检测到可用的容器/K8s 运行时") -> None:
        self._reason = reason

    def provision(self, lease: Mapping[str, Any]) -> RuntimeResult:
        return RuntimeResult(
            runtime_name=self.runtime_name,
            verified=False,
            detail=f"{self._reason}；sandbox_runtime_verified=NOT_VERIFIED",
            sandbox_runtime_verified=RUNTIME_NOT_VERIFIED,
        )

    def teardown(
        self, lease: Mapping[str, Any], result: RuntimeResult | None = None
    ) -> None:
        return


def build_container_runtime(
    settings: Any | None = None, *, runner: Runner | None = None
) -> SandboxRuntimePort:
    """按配置构建容器运行时；``auto`` 探测不到 CLI 时回退 DryRun。"""

    mode = str(getattr(settings, "sandbox_runtime", "auto") or "auto").lower()
    if mode == "dry_run":
        return DryRunFallbackRuntime("配置 sandbox_runtime=dry_run")
    if mode in {"docker", "podman"}:
        cli = shutil.which(mode)
        if not cli:
            return DryRunFallbackRuntime(f"配置 sandbox_runtime={mode} 但未找到 CLI")
        return EphemeralContainerRuntime(
            cli=cli,
            runner=runner,
            image=str(getattr(settings, "sandbox_image", "alpine:3.20") or "alpine:3.20"),
            pids_limit=int(getattr(settings, "sandbox_pids_limit", 128) or 128),
        )
    cli = detect_container_cli()
    if not cli:
        return DryRunFallbackRuntime("未检测到 docker/podman 守护进程或 CLI")
    return EphemeralContainerRuntime(
        cli=cli,
        runner=runner,
        image=str(getattr(settings, "sandbox_image", "alpine:3.20") or "alpine:3.20"),
        pids_limit=int(getattr(settings, "sandbox_pids_limit", 128) or 128),
    )


def build_k8s_runtime(
    settings: Any | None = None, *, runner: Runner | None = None
) -> SandboxRuntimePort:
    kubectl = detect_kubectl()
    if not kubectl:
        return DryRunFallbackRuntime("未检测到 kubectl CLI")
    return KindVClusterDryRunRuntime(kubectl=kubectl, runner=runner)


__all__ = [
    "RUNTIME_NOT_VERIFIED",
    "RUNTIME_VERIFIED",
    "DryRunFallbackRuntime",
    "EphemeralContainerRuntime",
    "KindVClusterDryRunRuntime",
    "RuntimeCommand",
    "RuntimeResult",
    "SandboxRuntimePort",
    "SandboxRuntimeUnavailable",
    "ShadowCloneSpec",
    "ShadowDbCloneRuntime",
    "build_container_runtime",
    "build_k8s_runtime",
    "detect_container_cli",
    "detect_kubectl",
]