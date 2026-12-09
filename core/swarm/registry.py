"""蜂群角色注册表：只复用既有 RBAC 角色，不新增 DBA。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from core.errors import PolicyDeniedError

NetworkMode = Literal["control", "reasoning", "execution"]


@dataclass(frozen=True)
class AgentRoleSpec:
    role_id: str
    kind: Literal["resident", "ephemeral"]
    domain: str | None
    capabilities: frozenset[str]
    allowed_tools: frozenset[str]
    forbidden_tools: frozenset[str]
    network_mode: NetworkMode
    requires_model: bool
    max_concurrency: int


def _spec(
    role_id: str,
    *,
    kind: Literal["resident", "ephemeral"],
    domain: str | None = None,
    capabilities: tuple[str, ...] = (),
    allowed_tools: tuple[str, ...] = ("*",),
    forbidden_tools: tuple[str, ...] = (),
    network_mode: NetworkMode = "control",
    requires_model: bool = False,
    max_concurrency: int = 4,
) -> AgentRoleSpec:
    return AgentRoleSpec(
        role_id=role_id,
        kind=kind,
        domain=domain,
        capabilities=frozenset(capabilities),
        allowed_tools=frozenset(allowed_tools),
        forbidden_tools=frozenset(forbidden_tools),
        network_mode=network_mode,
        requires_model=requires_model,
        max_concurrency=max_concurrency,
    )


ROLE_SPECS: tuple[AgentRoleSpec, ...] = (
    _spec(
        "SENTINEL",
        kind="resident",
        capabilities=("patrol", "detect", "dedupe"),
        allowed_tools=("metrics.query", "logs.query", "alerts.read"),
        forbidden_tools=("*write*",),
        network_mode="control",
        max_concurrency=1,
    ),
    _spec(
        "ORCHESTRATOR",
        kind="resident",
        capabilities=("plan", "spawn", "assign", "converge"),
        allowed_tools=("swarm.spawn", "swarm.assign", "approval.request"),
        forbidden_tools=("*write*",),
        network_mode="control",
        max_concurrency=1,
    ),
    _spec(
        "TRIAGE",
        kind="resident",
        capabilities=("triage", "classify", "dedupe"),
        allowed_tools=("knowledge.read", "history.read", "alerts.read"),
        forbidden_tools=("*write*",),
        network_mode="reasoning",
        requires_model=True,
    ),
    _spec(
        "CRITIC",
        kind="resident",
        capabilities=("challenge", "verdict"),
        allowed_tools=("evidence.read", "policy.read"),
        forbidden_tools=("*write*",),
        network_mode="reasoning",
        requires_model=True,
        max_concurrency=2,
    ),
    _spec(
        "REPORTER",
        kind="resident",
        capabilities=("report", "digest"),
        allowed_tools=("report.write", "notification.send"),
        forbidden_tools=("*write*",),
        network_mode="control",
        max_concurrency=1,
    ),
    _spec(
        "LIBRARIAN",
        kind="resident",
        capabilities=("memory", "knowledge", "strategy"),
        allowed_tools=("knowledge.write", "strategy.write"),
        forbidden_tools=("*write*",),
        network_mode="control",
        max_concurrency=1,
    ),
    _spec(
        "DB_SPECIALIST",
        kind="ephemeral",
        domain="database",
        capabilities=("db.diagnose", "slow_query", "lock", "replication"),
        allowed_tools=("mysql.explain", "mysql.show_status", "mysql.slow_log", "pg.stat"),
        forbidden_tools=("*write*",),
        network_mode="reasoning",
        requires_model=True,
    ),
    _spec(
        "K8S_SPECIALIST",
        kind="ephemeral",
        domain="k8s",
        capabilities=("k8s.diagnose", "manifest", "rollout"),
        allowed_tools=("k8s.get", "k8s.describe", "k8s.logs", "k8s.events"),
        forbidden_tools=("*write*",),
        network_mode="reasoning",
        requires_model=True,
    ),
    _spec(
        "HOST_SPECIALIST",
        kind="ephemeral",
        domain="host",
        capabilities=("host.diagnose", "baseline", "logs"),
        allowed_tools=("host.metrics", "host.logs", "host.baseline"),
        forbidden_tools=("*write*",),
        network_mode="reasoning",
        requires_model=True,
    ),
    _spec(
        "APPSEC_SPECIALIST",
        kind="ephemeral",
        domain="appsec",
        capabilities=("sast", "sca", "patch_suggestion"),
        allowed_tools=("sast.read", "sca.read", "repo.read"),
        forbidden_tools=("*write*",),
        network_mode="reasoning",
        requires_model=True,
    ),
    _spec(
        "FIXER",
        kind="ephemeral",
        capabilities=("write.execute", "change.record"),
        allowed_tools=("*",),
        forbidden_tools=("DROP", "TRUNCATE", "BULK_DELETE", "CROSS_TENANT"),
        network_mode="execution",
        requires_model=False,
        max_concurrency=1,
    ),
    _spec(
        "VERIFIER",
        kind="ephemeral",
        capabilities=("verify", "readback"),
        allowed_tools=("metrics.query", "logs.query", "db.read", "k8s.get"),
        forbidden_tools=("*write*",),
        network_mode="reasoning",
        requires_model=True,
        max_concurrency=2,
    ),
)

_BY_ID: dict[str, AgentRoleSpec] = {spec.role_id: spec for spec in ROLE_SPECS}
RESIDENT_ROLE_IDS: tuple[str, ...] = tuple(
    spec.role_id for spec in ROLE_SPECS if spec.kind == "resident"
)


class AgentRegistry:
    """角色、能力与工具白名单的只读注册表。"""

    def __init__(self, specs: tuple[AgentRoleSpec, ...] = ROLE_SPECS) -> None:
        self._specs = {spec.role_id: spec for spec in specs}
        if set(self._specs) != set(_BY_ID):
            missing = set(_BY_ID) - set(self._specs)
            if missing:
                raise ValueError(f"角色注册缺少：{sorted(missing)}")

    def get(self, role_id: str) -> AgentRoleSpec:
        try:
            return self._specs[role_id]
        except KeyError:
            raise PolicyDeniedError(
                "未知蜂群角色",
                details={"role_id": role_id, "reason": "UNKNOWN_SWARM_ROLE"},
            ) from None

    def list(
        self,
        *,
        kind: Literal["resident", "ephemeral"] | None = None,
        domain: str | None = None,
    ) -> list[AgentRoleSpec]:
        items = [spec for spec in self._specs.values()]
        if kind is not None:
            items = [spec for spec in items if spec.kind == kind]
        if domain is not None:
            items = [spec for spec in items if spec.domain == domain]
        return sorted(items, key=lambda spec: spec.role_id)

    def roles_for_domain(self, domain: str) -> list[AgentRoleSpec]:
        return [spec for spec in self.list(domain=domain) if spec.kind == "ephemeral"]

    def assert_tool_allowed(
        self, role_id: str, tool_name: str, *, side_effect: str
    ) -> None:
        spec = self.get(role_id)
        if tool_name in spec.forbidden_tools:
            raise PolicyDeniedError(
                "角色禁止调用该工具",
                details={"role_id": role_id, "tool_name": tool_name},
            )
        if side_effect == "write" and role_id != "FIXER":
            raise PolicyDeniedError(
                "只有 FIXER 可申请写工具",
                details={
                    "role_id": role_id,
                    "tool_name": tool_name,
                    "reason": "WRITE_REQUIRES_FIXER",
                },
            )
        if tool_name not in spec.allowed_tools and "*" not in spec.allowed_tools:
            raise PolicyDeniedError(
                "工具不在角色白名单",
                details={
                    "role_id": role_id,
                    "tool_name": tool_name,
                    "reason": "TOOL_NOT_ALLOWED",
                },
            )


__all__ = [
    "AgentRegistry",
    "AgentRoleSpec",
    "RESIDENT_ROLE_IDS",
    "ROLE_SPECS",
    "NetworkMode",
]
