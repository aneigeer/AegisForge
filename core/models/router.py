"""P1-T1：按 :class:`ModelRole` 路由到不同适配器（轻任务小模型 / 复杂 RCA 旗舰模型）。

设计边界（`docs/enterprise-upgrade-roadmap.json` P1-T1）：

- **只做路由**：不改 `ModelRequest` 契约、不绕过 `PolicyEngine`、不接触数据库凭据；
  适配器只拿到 `base_url` 与模型服务自己的 `api_key`（INV-02）。
- **未配置即回落**：只有显式映射的角色才走独立适配器，其余一律用 `default`；
  因此"不配置"与改造前行为逐字等价。
- **`embedding` 不支持**：当前只实现 `/chat/completions` 传输，`embedding` 角色若被映射
  会**装配期报错**（`ConfigError`），而不是拿 chat 适配器冒充向量模型。
- **可观测**：`mapped_roles()` / `model_for()` 供装配自检与报告引用；路由本身无状态。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Callable

from core.errors import (
    ConfigError,
    ModelCallFailedError,
    ModelTimeoutError,
    ModelUnavailableError,
)
from core.models.circuit_breaker import (
    CircuitConfig,
    TierCircuitBreaker,
    classify_model_error,
)
from core.models.contracts import (
    ModelAdapterProtocol,
    ModelRequest,
    ModelResponse,
    ModelRole,
    ModelUsage,
)

#: 允许路由的角色（`embedding` 缺 HTTP 传输实现，见模块文档）。
ROUTABLE_ROLES: tuple[ModelRole, ...] = (
    ModelRole.PLANNER,
    ModelRole.CLASSIFIER,
    ModelRole.EVALUATOR,
)

#: 明确不支持的映射角色（语义写进错误详情，便于装配期定位）。
UNSUPPORTED_ROLES: tuple[ModelRole, ...] = (ModelRole.EMBEDDING,)

#: FIX-02C：触发跨 Provider 故障转移的适配器错误类型。
_FAILOVER_ERRORS: tuple[type[Exception], ...] = (
    ModelTimeoutError,
    ModelUnavailableError,
    ModelCallFailedError,
)


class ModelRoleRouter:
    """按角色分派到适配器；本身满足 `ModelAdapterProtocol`（可直接交给 ModelGateway）。"""

    def __init__(
        self,
        default: ModelAdapterProtocol,
        *,
        role_adapters: Mapping[ModelRole | str, ModelAdapterProtocol] | None = None,
    ) -> None:
        self._default = default
        self._role_adapters: dict[ModelRole, ModelAdapterProtocol] = {}
        for raw_role, adapter in dict(role_adapters or {}).items():
            role = coerce_role(raw_role)
            if role in UNSUPPORTED_ROLES:
                raise ConfigError(
                    f"角色 {role.value} 暂不支持路由：当前只实现 /chat/completions 传输",
                    details={"role": role.value, "supported_roles": [r.value for r in ROUTABLE_ROLES]},
                )
            if role not in ROUTABLE_ROLES:  # pragma: no cover - 闭集兜底
                raise ConfigError(
                    f"未知模型角色：{role!r}",
                    details={"supported_roles": [r.value for r in ROUTABLE_ROLES]},
                )
            self._role_adapters[role] = adapter

    # ---- ModelAdapterProtocol -------------------------------------------
    @property
    def provider(self) -> str:
        return str(getattr(self._default, "provider", "unknown"))

    @property
    def adapter_version(self) -> str:
        return str(getattr(self._default, "adapter_version", "unknown"))

    @property
    def model_name(self) -> str:
        """默认（planner 未映射时）模型名；路由后由 :meth:`model_for` 决定。"""
        return str(getattr(self._default, "model_name", "unknown"))

    def complete(self, request: ModelRequest) -> ModelResponse:
        return self.adapter_for(request.role).complete(request)

    # ---- 资源释放 --------------------------------------------------------
    def close(self) -> None:
        """关闭所有下游适配器（SEC-04：默认适配器与各角色适配器去重后逐一关闭）。"""
        seen: set[int] = set()
        for adapter in [self._default, *self._role_adapters.values()]:
            if id(adapter) in seen:
                continue
            seen.add(id(adapter))
            close = getattr(adapter, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001 - 单个适配器关闭失败不影响其它
                    continue

    # ---- 路由视图 --------------------------------------------------------
    def adapter_for(self, role: ModelRole | str) -> ModelAdapterProtocol:
        """返回该角色应使用的适配器（未映射 → 默认适配器）。"""
        return self._role_adapters.get(coerce_role(role), self._default)

    def model_for(self, role: ModelRole | str) -> str:
        """返回该角色实际使用的模型名（供 usage/报告标注，避免误记）。"""
        return str(getattr(self.adapter_for(role), "model_name", "unknown"))

    def mapped_roles(self) -> tuple[ModelRole, ...]:
        return tuple(sorted(self._role_adapters, key=lambda item: item.value))

    def describe(self) -> dict[str, Any]:
        """装配自检视图：角色 → 模型名（不含任何密钥）。"""
        view = {role.value: self.model_for(role) for role in self.mapped_roles()}
        view.setdefault(ModelRole.PLANNER.value, self.model_for(ModelRole.PLANNER))
        return view


class ComplexityTier(str, Enum):
    """V7-05A：任务复杂度分层。LIGHT 处理入口枚举/分类，FLAGSHIP 只处理复杂链路。"""

    LIGHT = "LIGHT"
    STANDARD = "STANDARD"
    FLAGSHIP = "FLAGSHIP"


@dataclass(frozen=True)
class TaskComplexity:
    """复杂度画像：文件数、污点跨度、是否跨文件、是否涉及业务逻辑越权。"""

    file_count: int = 1
    taint_span: int = 0
    cross_file: bool = False
    business_logic: bool = False

    def tier(self) -> ComplexityTier:
        if self.business_logic or self.cross_file or self.file_count >= 5 or self.taint_span >= 3:
            return ComplexityTier.FLAGSHIP
        if self.file_count <= 2 and self.taint_span <= 1:
            return ComplexityTier.LIGHT
        return ComplexityTier.STANDARD


@dataclass(frozen=True)
class ModelRouteDecision:
    """一次分层路由决策（含降级标志与预算依据，便于精确分账）。"""

    role: ModelRole
    tier: ComplexityTier
    adapter: ModelAdapterProtocol
    model_name: str
    degraded: bool = False
    reason: str = ""
    estimated_tokens: int = 0


@dataclass
class TokenCostLedger:
    """按复杂度分层精确分账 Token 与费用（单价未配置时费用为 None，不估算）。"""

    pricing_per_1k: dict[ComplexityTier, tuple[float, float]] = field(default_factory=dict)
    _usage: dict[ComplexityTier, ModelUsage] = field(default_factory=dict)

    def record(self, tier: ComplexityTier | str, usage: ModelUsage) -> None:
        chosen = coerce_tier(tier)
        current = self._usage.get(chosen, ModelUsage())
        self._usage[chosen] = current.merge(usage)

    def usage_for(self, tier: ComplexityTier | str) -> ModelUsage:
        return self._usage.get(coerce_tier(tier), ModelUsage())

    def cost_for(self, tier: ComplexityTier | str) -> float | None:
        chosen = coerce_tier(tier)
        pricing = self.pricing_per_1k.get(chosen)
        if pricing is None:
            return None
        usage = self.usage_for(chosen)
        input_price, output_price = pricing
        return round(
            usage.prompt_tokens / 1000.0 * input_price
            + usage.completion_tokens / 1000.0 * output_price,
            6,
        )

    def total_cost(self) -> float | None:
        costs = [self.cost_for(tier) for tier in self._usage]
        if not costs or any(cost is None for cost in costs):
            return None
        return round(sum(cost for cost in costs if cost is not None), 6)

    def snapshot(self) -> dict[str, Any]:
        return {
            "usage": {
                tier.value: self.usage_for(tier).model_dump()
                for tier in self._usage
            },
            "cost": {
                tier.value: self.cost_for(tier)
                for tier in self._usage
            },
            "total_cost": self.total_cost(),
        }


class ComplexityAwareModelRouter(ModelRoleRouter):
    """V7-05A：在角色路由之上叠加复杂度分层与预算降级。

    - ``tier_adapters`` 显式配置各层适配器；未配置时回落角色适配器；
    - ``remaining_tokens`` 不足旗舰层阈值时自动降级（degraded=True），
      降级原因写入决策，供 degradation/Audit 精确分账；
    - 仍完全满足 ``ModelAdapterProtocol``，既有角色路由行为不变。
    """

    _TIER_TOKEN_ESTIMATE = {
        ComplexityTier.LIGHT: 800,
        ComplexityTier.STANDARD: 2_400,
        ComplexityTier.FLAGSHIP: 8_000,
    }

    def __init__(
        self,
        default: ModelAdapterProtocol,
        *,
        role_adapters: Mapping[ModelRole | str, ModelAdapterProtocol] | None = None,
        tier_adapters: Mapping[ComplexityTier | str, ModelAdapterProtocol] | None = None,
        pricing_per_1k: Mapping[ComplexityTier | str, tuple[float, float]] | None = None,
        fallback_adapters: Mapping[
            ComplexityTier | str, ModelAdapterProtocol | Sequence[ModelAdapterProtocol]
        ]
        | None = None,
        circuit_config: CircuitConfig | None = None,
        circuit_transition_hook: Callable[[ComplexityTier, str, str], None] | None = None,
    ) -> None:
        super().__init__(default, role_adapters=role_adapters)
        self._tier_adapters: dict[ComplexityTier, ModelAdapterProtocol] = {}
        for raw_tier, adapter in dict(tier_adapters or {}).items():
            self._tier_adapters[coerce_tier(raw_tier)] = adapter
        #: FIX-02C：各层备用适配器，按配置顺序依次尝试（单适配器会被归一为单元素序列）。
        self._fallback_adapters: dict[ComplexityTier, list[ModelAdapterProtocol]] = {}
        for raw_tier, fallbacks in dict(fallback_adapters or {}).items():
            adapters = (
                list(fallbacks)
                if isinstance(fallbacks, Sequence) and not hasattr(fallbacks, "complete")
                else [fallbacks]
            )
            self._fallback_adapters[coerce_tier(raw_tier)] = list(adapters)
        # V8-04C：每个复杂度层级独立三态熔断；转换钩子可供审计落点订阅。
        self._breakers: dict[ComplexityTier, TierCircuitBreaker] = {
            tier: TierCircuitBreaker(
                circuit_config,
                on_transition=(
                    (lambda previous, current, tier=tier: circuit_transition_hook(tier, previous, current))
                    if circuit_transition_hook is not None
                    else None
                ),
            )
            for tier in ComplexityTier
        }
        self._ledger = TokenCostLedger(
            pricing_per_1k={
                coerce_tier(tier): (float(price[0]), float(price[1]))
                for tier, price in dict(pricing_per_1k or {}).items()
            }
        )

    @property
    def ledger(self) -> TokenCostLedger:
        return self._ledger

    @property
    def breakers(self) -> dict[ComplexityTier, TierCircuitBreaker]:
        return dict(self._breakers)

    def breaker_for(self, tier: ComplexityTier | str) -> TierCircuitBreaker:
        return self._breakers[coerce_tier(tier)]

    def decide(
        self,
        role: ModelRole | str,
        complexity: TaskComplexity | None = None,
        *,
        remaining_tokens: int | None = None,
    ) -> ModelRouteDecision:
        chosen_role = coerce_role(role)
        tier = (complexity or TaskComplexity()).tier()
        estimated = self._TIER_TOKEN_ESTIMATE[tier]
        degraded = False
        reason = ""
        if remaining_tokens is not None:
            if remaining_tokens <= 0:
                degraded = True
                reason = "BUDGET_EXHAUSTED"
                tier = ComplexityTier.LIGHT
                estimated = self._TIER_TOKEN_ESTIMATE[ComplexityTier.LIGHT]
            elif tier is ComplexityTier.FLAGSHIP and remaining_tokens < estimated:
                degraded = True
                reason = "BUDGET_DEGRADED"
                tier = (
                    ComplexityTier.STANDARD
                    if remaining_tokens >= self._TIER_TOKEN_ESTIMATE[ComplexityTier.STANDARD]
                    else ComplexityTier.LIGHT
                )
                estimated = self._TIER_TOKEN_ESTIMATE[tier]
        adapter = self._tier_adapters.get(tier) or self.adapter_for(chosen_role)
        return ModelRouteDecision(
            role=chosen_role,
            tier=tier,
            adapter=adapter,
            model_name=str(getattr(adapter, "model_name", "unknown")),
            degraded=degraded,
            reason=reason,
            estimated_tokens=estimated,
        )

    def complete(self, request: ModelRequest) -> ModelResponse:
        # 兼容既有调用：角色路由优先；需要分层时调用方显式使用 decide()。
        return self.adapter_for(request.role).complete(request)

    def complete_with_decision(
        self,
        request: ModelRequest,
        *,
        complexity: TaskComplexity | None = None,
        remaining_tokens: int | None = None,
    ) -> tuple[ModelResponse, ModelRouteDecision]:
        """FIX-02C：按分层决策调用，主 Provider 失败时逐层故障转移到备用适配器。

        - 主适配器抛超时/不可用/调用失败时，按该层 ``fallback_adapters`` 顺序尝试，
          首个成功者生效并标记 ``degraded=True, reason="PROVIDER_FAILOVER"``；
        - 全部失败则向上抛出最后一个错误；
        - 无论主/备用，均把**实际执行模型**的用量记入 ``TokenCostLedger``。
        """
        decision = self.decide(request.role, complexity, remaining_tokens=remaining_tokens)
        breaker = self._breakers[decision.tier]
        failover_reason = ""
        if not breaker.allow():
            # OPEN：不再等主模型超时，直接短路到同层备用适配器。
            # V8.1：此路径**不得** record_success——否则一次备用成功就把 OPEN 立刻
            # 复位成 CLOSED，熔断形同虚设（每次都仍先等主模型超时）。
            failover_reason = "CIRCUIT_OPEN_FAILOVER"
            response, adapter = self._failover_complete(request, decision.tier, None)
        else:
            try:
                response = decision.adapter.complete(request)
            except _FAILOVER_ERRORS as primary_error:
                if classify_model_error(primary_error) == "non_retryable":
                    # 401/403/上下文溢出/中止绝不回退，也不计入熔断失败。
                    raise
                breaker.record_failure(primary_error)
                response, adapter = self._failover_complete(request, decision.tier, primary_error)
                failover_reason = "PROVIDER_FAILOVER"
            else:
                # 只有主模型自身成功才允许清除失败计数 / HALF_OPEN 转 CLOSED。
                breaker.record_success()
        if failover_reason:
            decision = replace(
                decision,
                adapter=adapter,
                model_name=str(getattr(adapter, "model_name", "unknown")),
                degraded=True,
                reason=failover_reason,
            )
        self._ledger.record(decision.tier, response.usage)
        return response, decision

    def _failover_complete(
        self,
        request: ModelRequest,
        tier: ComplexityTier,
        primary_error: Exception | None,
    ) -> tuple[ModelResponse, ModelAdapterProtocol]:
        """遍历该层备用适配器；不可重试错误立即上报，其余才继续尝试。"""
        last_error: Exception = primary_error or ModelUnavailableError(
            "模型层级熔断打开且无可用备用适配器",
            details={"tier": tier.value, "reason": "CIRCUIT_OPEN_NO_FALLBACK"},
        )
        for candidate in self._fallback_adapters.get(tier, ()):
            try:
                response = candidate.complete(request)
            except _FAILOVER_ERRORS as exc:
                if classify_model_error(exc) == "non_retryable":
                    raise
                last_error = exc
                continue
            return response, candidate
        raise last_error


def coerce_tier(tier: ComplexityTier | str) -> ComplexityTier:
    if isinstance(tier, ComplexityTier):
        return tier
    try:
        return ComplexityTier(str(tier).upper())
    except ValueError:
        raise ConfigError(
            f"未知复杂度分层：{tier!r}",
            details={"supported_tiers": [item.value for item in ComplexityTier]},
        ) from None


def coerce_role(role: ModelRole | str) -> ModelRole:
    if isinstance(role, ModelRole):
        return role
    try:
        return ModelRole(str(role))
    except ValueError:
        raise ConfigError(
            f"未知模型角色：{role!r}",
            details={"supported_roles": [item.value for item in ModelRole]},
        ) from None


__all__ = [
    "ROUTABLE_ROLES",
    "UNSUPPORTED_ROLES",
    "ComplexityAwareModelRouter",
    "ComplexityTier",
    "ModelRoleRouter",
    "ModelRouteDecision",
    "TaskComplexity",
    "TokenCostLedger",
    "coerce_role",
    "coerce_tier",
]
