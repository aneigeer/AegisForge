"""V3.0 业务域插件标准契约（Domain Plugin SDK）。

设计依据：``docs/v3-multi-agent-secops-spec.json`` →
``domain_plugin_sdk_standard.four_mandatory_interfaces``。

四大强制接口各只做一件事，且全部为**只读或受控**语义：

1. :class:`DomainProbe`            低侵入只读限流探测（``token_bucket_qps`` + ``cpu_breaker``）
2. :class:`DomainMasker`           格式感知双向可逆脱敏器（统一注册至多模态脱敏网关）
3. :class:`DomainSandboxHarness`   隔离沙箱 PoC 复现 + 修复 Dry-Run + 回滚可逆性验证
4. :class:`DomainRollbackExecutor` 带超时熔断与原子/声明式回退的生产执行器

工程红线（与 ``engineering_invariants`` 对齐）：

- 契约只描述能力，**不持有任何凭据**；:class:`TargetAsset` 仅承载已脱敏的定位描述。
- 插件装配期即做完整性校验（:func:`assert_plugin_complete`），缺任一接口 fail closed。
- 跨 Agent 传递的数据模型一律为不可变 dataclass，禁止共享可变状态。
- 任何修复方案都必须携带可逆回滚计划与超时熔断参数（模块 5/6 的 V2.0 约束在 V3 继续生效）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable

from core.platform.ten_modules import AssetCredentialRecord, TokenBucketRateLimiter

# ---------------------------------------------------------------------------
# 领域标识
# ---------------------------------------------------------------------------
DOMAIN_DATABASE = "database"
DOMAIN_K8S = "k8s"
DOMAIN_HOST = "host"
DOMAIN_APPSEC = "appsec"

KNOWN_DOMAINS: tuple[str, ...] = (DOMAIN_DATABASE, DOMAIN_K8S, DOMAIN_HOST, DOMAIN_APPSEC)

#: 回滚计划类型：SQL 语句 / K8s 声明式清单 / Ansible Playbook / 代码 Patch。
ROLLBACK_KIND_SQL = "SQL"
ROLLBACK_KIND_MANIFEST = "MANIFEST"
ROLLBACK_KIND_PLAYBOOK = "PLAYBOOK"
ROLLBACK_KIND_PATCH = "PATCH"

#: 生产只读预检拦截线：超过该毫秒数的阻塞一律视为会引发锁等待放大。
PROD_BLOCK_BUDGET_MS = 30_000

#: 沙箱业务兼容性阈值：低于该分数 Critic 直接打回。
COMPATIBILITY_THRESHOLD = 0.95


class PluginContractError(ValueError):
    """插件未满足四大接口契约，装配期直接失败。"""


# ---------------------------------------------------------------------------
# 基础数据模型
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class TargetAsset:
    """跨域统一资产视图。

    ``endpoint`` 必须是**已脱敏**的定位描述（如 ``10.x.x.19:3306`` / ``ns://prod/api``），
    真实连接串与凭据永远由 M02 的 KMS/Vault 租约在控制面内部持有。
    """

    asset_id: str
    domain: str
    engine: str = ""
    version: str = ""
    business_tier: str = "INTERNAL_BI"      # CORE_TRADE / HIGH_FINANCE / INTERNAL_BI
    network_exposure: str = "INTERNAL_VPC"  # PUBLIC_DMZ / INTERNAL_VPC
    pii_density: str = "LOW"                # HIGH / MEDIUM / LOW
    endpoint: str = ""
    labels: tuple[tuple[str, str], ...] = ()

    def label(self, key: str, default: str = "") -> str:
        for k, v in self.labels:
            if k == key:
                return v
        return default

    def public_view(self) -> dict[str, Any]:
        """瘦桌面端可见视图：不含任何凭据字段。"""
        return {
            "asset_id": self.asset_id,
            "domain": self.domain,
            "engine": self.engine,
            "version": self.version,
            "business_tier": self.business_tier,
            "network_exposure": self.network_exposure,
            "pii_density": self.pii_density,
            "endpoint": self.endpoint,
            "labels": dict(self.labels),
        }


def proposal_from_dict(data: Mapping[str, Any]) -> RemediationProposal:
    """从状态快照还原不可变提案（执行器与桌面端预览共用同一口径）。"""
    rollback_raw = dict(data.get("rollback") or {})
    impact_raw = dict(data.get("impact") or {})
    return RemediationProposal(
        proposal_id=str(data["proposal_id"]),
        finding_id=str(data["finding_id"]),
        asset_id=str(data["asset_id"]),
        domain=str(data["domain"]),
        plugin_id=str(data.get("plugin_id", "")),
        mitigation=str(data.get("mitigation", "")),
        standard_fix=str(data.get("standard_fix", "")),
        upgrade_path=str(data.get("upgrade_path", "")),
        rollback=RollbackPlan(
            kind=str(rollback_raw.get("kind", ROLLBACK_KIND_SQL)),
            payload=str(rollback_raw.get("payload", "")),
            timeout_sec=int(rollback_raw.get("timeout_sec", 0)),
            atomic=bool(rollback_raw.get("atomic", False)),
            reversible=bool(rollback_raw.get("reversible", False)),
            note=str(rollback_raw.get("note", "")),
        ),
        impact=ImpactAssessment(
            lock_impact_level=str(impact_raw.get("lock_impact_level", "NONE")),
            requires_restart=bool(impact_raw.get("requires_restart", False)),
            estimated_block_ms=int(impact_raw.get("estimated_block_ms", 0)),
            blast_radius_rows=int(impact_raw.get("blast_radius_rows", 0)),
            change_window=str(impact_raw.get("change_window", "")),
            deferred=bool(impact_raw.get("deferred", False)),
        ),
        confidence=float(data.get("confidence", 0.0)),
        round=int(data.get("round", 1)),
        feedback_applied=tuple(str(item) for item in data.get("feedback_applied", ())),
        code_refs=tuple(dict(item) for item in data.get("code_refs", ())),
        notes=tuple(str(item) for item in data.get("notes", ())),
    )


def scoring_record(asset: TargetAsset) -> AssetCredentialRecord:
    """把域资产投影为 M04 风险定级所需的凭据记录。

    **零凭据**：``encrypted_dsn_token`` 恒为空串，``kms_key_id`` 只是逻辑标识，
    仅用于复用 V2.0 ``ContextualRiskScorer`` 的入参签名，不携带任何密钥材料。
    """
    return AssetCredentialRecord(
        asset_id=asset.asset_id,
        db_engine=(asset.engine or "postgresql").lower(),
        engine_version=asset.version or "16.2",
        business_tier=asset.business_tier,
        network_exposure=asset.network_exposure,
        pii_density=asset.pii_density,
        kms_key_id=f"kms://vault/secops/{asset.asset_id}",
        encrypted_dsn_token="",
    )


@dataclass
class ProbeBudget:
    """低侵入探测预算：令牌桶限流 + CPU 熔断降速。

    与 M03 ``MultiDimVulnScanner`` 使用同一个 :class:`TokenBucketRateLimiter` 实现，
    保证"插件化"不改变既有探测节流口径（向后兼容）。
    """

    token_bucket_qps: int = 20
    burst: int | None = None
    cpu_breaker_pct: float = 1.8
    throttle_state: str = "NORMAL"
    breaker_tripped: bool = False
    consumed: int = 0
    denied: int = 0
    _limiter: TokenBucketRateLimiter = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.token_bucket_qps <= 0:
            raise ValueError("token_bucket_qps 必须为正整数")
        self._limiter = TokenBucketRateLimiter(max_qps=self.token_bucket_qps, burst=self.burst)

    def allow(self, cost: int = 1, *, now: float | None = None) -> bool:
        allowed = self._limiter.consume(cost, now=now)
        if allowed:
            self.consumed += cost
        else:
            self.denied += 1
        return allowed

    def observe_cpu_delta(self, delta_pct: float) -> str:
        """目标实例 CPU 增量越线即降速一半，避免影响业务。"""
        if delta_pct >= self.cpu_breaker_pct:
            self.breaker_tripped = True
            self.throttle_state = "DEGRADED"
            self._limiter.max_qps = max(1, int(self.token_bucket_qps * 0.5))
        else:
            self.breaker_tripped = False
            self.throttle_state = "NORMAL"
            self._limiter.max_qps = self.token_bucket_qps
        return self.throttle_state

    def snapshot(self) -> dict[str, Any]:
        return {
            "token_bucket_qps": self.token_bucket_qps,
            "effective_qps": self._limiter.max_qps,
            "cpu_breaker_pct": self.cpu_breaker_pct,
            "throttle_state": self.throttle_state,
            "breaker_tripped": self.breaker_tripped,
            "consumed": self.consumed,
            "denied": self.denied,
            "read_only": True,
        }


#: V8-02A：跨语言/跨域统一标准编号与修复指引。
#: ``category -> (cwe_ids, owasp_category, remediation_hint)``；只描述能力，
#: 检测规则仍由各域插件/review 子域持有，避免规则重复。
RULE_STANDARDS: dict[str, tuple[tuple[str, ...], str, str]] = {
    "SQL_INJECTION": (("CWE-89",), "A03:2021 Injection", "改用参数化查询/预编译语句，禁止把外部输入拼入 SQL 文本"),
    "COMMAND_INJECTION": (("CWE-78",), "A03:2021 Injection", "改用参数数组调用 subprocess，禁用 shell=True 与命令字符串拼接"),
    "PATH_TRAVERSAL": (("CWE-22",), "A01:2021 Broken Access Control", "按白名单校验路径并 canonicalize 后限定根目录，拒绝 ../ 逃逸"),
    "SSTI": (("CWE-1336",), "A03:2021 Injection", "使用固定模板 + 数据绑定，禁止把外部输入作为模板源码渲染"),
    "UNSAFE_DESERIALIZATION": (("CWE-502",), "A08:2021 Software and Data Integrity Failures", "改用 JSON/safe_load 与显式 schema 校验，禁止反序列化不可信对象"),
    "SSRF_SINK": (("CWE-918",), "A10:2021 SSRF", "对出站目标做域名/IP 白名单与重定向校验，禁止直接使用请求参数作为 URL"),
    "HARDCODED_SECRET": (("CWE-798",), "A07:2021 Identification and Authentication Failures", "立即轮换凭据并改从密钥管理服务/环境变量读取，仓库中只留占位符"),
    "IDOR": (("CWE-639",), "A01:2021 Broken Access Control", "在查询与写入前强制对象级属主/租户校验，不信任请求主键"),
    "AUTH_BYPASS": (("CWE-287", "CWE-862"), "A07:2021 Identification and Authentication Failures", "为敏感路由补齐认证与授权上下文（装饰器/依赖注入）"),
    "STATE_MACHINE_BYPASS": (("CWE-841",), "A04:2021 Insecure Design", "用白名单状态机校验迁移，禁止请求参数直接驱动状态字段"),
    "CONCURRENCY_RACE": (("CWE-362",), "A04:2021 Insecure Design", "改为事务内 FOR UPDATE / 原子 CAS，并对共享状态加锁"),
    "ASYNC_BLOCKING_IO": (("CWE-833",), "A04:2021 Insecure Design", "将同步阻塞调用移入 asyncio.to_thread/run_in_executor 或改用异步客户端"),
    "UNAWAITED_COROUTINE": (("CWE-252",), "A04:2021 Insecure Design", "对协程调用显式 await，或交给 create_task/gather 并保留句柄"),
    "RESOURCE_LEAK": (("CWE-772", "CWE-404"), "A04:2021 Insecure Design", "改用 with/async with 管理资源，或在所有路径显式 close/release"),
    "SCA_VULN": (("CWE-1104",), "A06:2021 Vulnerable and Outdated Components", "升级到公告修复版本并刷新锁文件，必要时启用运行时虚拟补丁"),
    "N_PLUS_ONE": (("CWE-1049",), "A04:2021 Insecure Design", "改为批量查询/join/prefetch，避免循环内逐条 I/O"),
    "SCHEMA_STATIC": (("CWE-89", "CWE-200"), "A05:2021 Security Misconfiguration", "按迁移五件套复核动态 SQL、弱哈希、PII 脱敏与锁超时"),
    "CIS_BASELINE": (("CWE-16",), "A05:2021 Security Misconfiguration", "对齐 CIS 基线并收紧配置项"),
    "PRIVILEGE_TOPOLOGY": (("CWE-250",), "A01:2021 Broken Access Control", "按最小权限收回过度授权并复核角色拓扑"),
    "DB_MIG_GATE": (("CWE-284",), "A05:2021 Security Misconfiguration", "补齐迁移计划、回滚路径、验证证据、Owner 审批与部署控制后重提"),
    "XSS": (("CWE-79",), "A03:2021 Injection", "输出编码/DOMPurify 净化后才写入 DOM，避免 dangerouslySetInnerHTML 与 innerHTML"),
    "DESERIALIZATION": (("CWE-502",), "A08:2021 Software and Data Integrity Failures", "禁用 eval/new Function，改用受限解析器与显式 schema"),
    "SYNTAX_INCOMPLETE": (("CWE-1078",), "A04:2021 Insecure Design", "源码片段语法不完整，补齐后再做确定性分析"),
    # V8-03：前端运行时 / 可访问性 / 类型安全 / 跨端契约。
    "FE_HOOK_CLEANUP": (("CWE-404",), "A04:2021 Insecure Design", "useEffect 创建的订阅/定时器必须在 cleanup 函数中显式释放"),
    "FE_HOOK_NAMING": (("CWE-670",), "A04:2021 Insecure Design", "调用 Hook 的函数必须以 use 开头，避免突破 Hook 规则检查"),
    "FE_HOOK_CONDITIONAL": (("CWE-670",), "A04:2021 Insecure Design", "Hook 调用必须在组件顶层，禁止放入条件/循环分支"),
    "FE_HOOK_KEY": (("CWE-843",), "A04:2021 Insecure Design", "列表 key 必须使用稳定业务 id，禁止用数组下标"),
    "FE_VUE_REACTIVITY": (("CWE-670",), "A04:2021 Insecure Design", "reactive/props 解构需 toRefs/toRef 保持响应性"),
    "FE_VUE_CLEANUP": (("CWE-404",), "A04:2021 Insecure Design", "onMounted/watch 注册的定时器/监听器须在 onUnmounted/onScopeDispose 清理"),
    "FE_A11Y": (("CWE-1021",), "A05:2021 Security Misconfiguration", "补齐语义标签、键盘导航、可访问名称并消除 ARIA 冲突/焦点陷阱"),
    "FE_A11Y_INFO": (("CWE-1021",), "A05:2021 Security Misconfiguration", "展示层可访问性提示（装饰图 alt、标题层级）"),
    "FE_TS_SAFETY": (("CWE-20",), "A04:2021 Insecure Design", "为 API 响应定义 schema 校验，避免 any 与 as unknown as 双重断言绕过类型系统"),
    "BUNDLE_BLOAT": (("CWE-1049",), "A04:2021 Insecure Design", "按 chunk 增量定位膨胀来源，改按需导入/拆包后重跑构建对比"),
    "CONTRACT_DRIFT": (("CWE-20",), "A04:2021 Insecure Design", "同步后端 OpenAPI/GraphQL 契约与前端请求路径、方法、必填字段与类型定义"),
}


def standard_metadata(category: str) -> tuple[tuple[str, ...], str, str]:
    """返回 ``(cwe_ids, owasp_category, remediation_hint)``（未知类别给保守提示）。"""
    return RULE_STANDARDS.get(
        str(category),
        ((), "", "按安全编码规范复核该发现的触发条件与修复路径"),
    )


@dataclass(frozen=True)
class ProbeFinding:
    """领域探测发现项（脱敏前的原始证据仅存在于控制面内存）。"""

    finding_id: str
    asset_id: str
    domain: str
    category: str
    rule_id: str
    title: str
    evidence: str
    base_cvss: float
    cve_id: str | None = None
    location: str = ""
    tags: tuple[str, ...] = ()
    suppressed_as_noise: bool = False
    #: V8-02A：向后兼容的可选标准化字段（旧调用方零改动）。
    cwe_ids: tuple[str, ...] = ()
    owasp_category: str = ""
    remediation_hint: str = ""

    def public_view(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "asset_id": self.asset_id,
            "domain": self.domain,
            "category": self.category,
            "rule_id": self.rule_id,
            "title": self.title,
            "base_cvss": self.base_cvss,
            "cve_id": self.cve_id,
            "location": self.location,
            "tags": list(self.tags),
            "suppressed_as_noise": self.suppressed_as_noise,
            "cwe_ids": list(self.cwe_ids),
            "owasp_category": self.owasp_category,
            "remediation_hint": self.remediation_hint,
        }


@dataclass(frozen=True)
class ProbeReport:
    asset_id: str
    domain: str
    findings: tuple[ProbeFinding, ...]
    budget: dict[str, Any]
    probe_tool: str = ""
    read_only: bool = True


@dataclass(frozen=True)
class RollbackPlan:
    """强制配套的回滚计划：无有效 payload 或无限时熔断即视为不可逆。"""

    kind: str
    payload: str
    timeout_sec: int = 3
    atomic: bool = True
    reversible: bool = True
    note: str = ""

    def is_armed(self) -> bool:
        return bool(self.payload.strip()) and self.timeout_sec > 0 and self.reversible

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "payload": self.payload,
            "timeout_sec": self.timeout_sec,
            "atomic": self.atomic,
            "reversible": self.reversible,
            "armed": self.is_armed(),
            "note": self.note,
        }


@dataclass(frozen=True)
class ImpactAssessment:
    """变更影响评估：锁级别 / 是否重启 / 预估阻塞 / 爆炸半径 / 变更窗口。"""

    lock_impact_level: str = "NONE"     # NONE / METADATA_SHARE / TABLE_EXCLUSIVE
    requires_restart: bool = False
    estimated_block_ms: int = 0
    blast_radius_rows: int = 0
    change_window: str = ""             # "" / LOW_PEAK / MAINTENANCE
    deferred: bool = False

    def exceeds_block_budget(self) -> bool:
        return self.estimated_block_ms > PROD_BLOCK_BUDGET_MS


@dataclass(frozen=True)
class RemediationProposal:
    """领域专家 Agent 产出的「三层修复方案 + 强制 Rollback + 影响评估」。"""

    proposal_id: str
    finding_id: str
    asset_id: str
    domain: str
    plugin_id: str
    mitigation: str
    standard_fix: str
    upgrade_path: str
    rollback: RollbackPlan
    impact: ImpactAssessment
    confidence: float = 0.0
    round: int = 1
    feedback_applied: tuple[str, ...] = ()
    code_refs: tuple[dict[str, Any], ...] = ()
    notes: tuple[str, ...] = ()

    def approval_digest(self) -> str:
        """HITL 审批绑定摘要：只覆盖"改什么 + 怎么退"，与轮次无关。"""
        raw = json.dumps(
            {
                "proposal_id": self.proposal_id,
                "finding_id": self.finding_id,
                "asset_id": self.asset_id,
                "standard_fix": self.standard_fix,
                "rollback": self.rollback.to_dict(),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "finding_id": self.finding_id,
            "asset_id": self.asset_id,
            "domain": self.domain,
            "plugin_id": self.plugin_id,
            "mitigation": self.mitigation,
            "standard_fix": self.standard_fix,
            "upgrade_path": self.upgrade_path,
            "rollback": self.rollback.to_dict(),
            "impact": {
                "lock_impact_level": self.impact.lock_impact_level,
                "requires_restart": self.impact.requires_restart,
                "estimated_block_ms": self.impact.estimated_block_ms,
                "blast_radius_rows": self.impact.blast_radius_rows,
                "change_window": self.impact.change_window,
                "deferred": self.impact.deferred,
            },
            "confidence": self.confidence,
            "round": self.round,
            "feedback_applied": list(self.feedback_applied),
            "code_refs": list(self.code_refs),
            "notes": list(self.notes),
            "approval_digest": self.approval_digest(),
        }


@dataclass(frozen=True)
class HarnessOutcome:
    """沙箱验证聚合结果：所有失败原因都以结构化码返回，供 Self-Correction 使用。"""

    proposal_id: str
    poc_reproduced: bool
    poc_blocked_after_fix: bool
    dry_run_passed: bool
    rollback_verified: bool
    compatibility_score: float
    sandbox_pool: str = ""
    logs: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()
    prod_preflight: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return (
            self.poc_reproduced
            and self.poc_blocked_after_fix
            and self.dry_run_passed
            and self.rollback_verified
            and self.compatibility_score >= COMPATIBILITY_THRESHOLD
            and not self.failures
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "poc_reproduced": self.poc_reproduced,
            "poc_blocked_after_fix": self.poc_blocked_after_fix,
            "dry_run_passed": self.dry_run_passed,
            "rollback_verified": self.rollback_verified,
            "compatibility_score": self.compatibility_score,
            "sandbox_pool": self.sandbox_pool,
            "logs": list(self.logs),
            "failures": list(self.failures),
            "prod_preflight": dict(self.prod_preflight),
            "passed": self.passed,
        }


@dataclass(frozen=True)
class ExecutionReceipt:
    """生产执行回执：未拿到 HITL 审批摘要时一律 blocked，绝不带病执行。"""

    proposal_id: str
    executed: bool
    blocked: bool
    rollback_armed: bool
    timeout_sec: int
    detail: str
    kind: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "executed": self.executed,
            "blocked": self.blocked,
            "rollback_armed": self.rollback_armed,
            "timeout_sec": self.timeout_sec,
            "detail": self.detail,
            "kind": self.kind,
        }


# ---------------------------------------------------------------------------
# 四大强制接口（结构化类型，运行时仅校验方法存在）
# ---------------------------------------------------------------------------
@runtime_checkable
class DomainProbe(Protocol):
    """低侵入只读限流探测接口。"""

    def domain_id(self) -> str: ...

    def collect(self, asset: TargetAsset, *, budget: ProbeBudget | None = None) -> ProbeReport: ...


@runtime_checkable
class DomainMasker(Protocol):
    """格式感知双向可逆脱敏器接口。"""

    def domain_id(self) -> str: ...

    def modality(self) -> str: ...

    def detect(self, payload: str) -> float: ...

    def mask(self, payload: str) -> tuple[str, dict[str, str]]: ...

    def unmask(self, payload: str, mapping: Mapping[str, str]) -> str: ...

    def validate(self, payload: str) -> None: ...


@runtime_checkable
class DomainSandboxHarness(Protocol):
    """隔离沙箱 PoC 复现 + 修复 Dry-Run + 回滚验证接口。"""

    def domain_id(self) -> str: ...

    def evaluate(
        self,
        asset: TargetAsset,
        finding: ProbeFinding,
        proposal: RemediationProposal,
        *,
        probe: dict[str, Any] | None = None,
    ) -> HarnessOutcome: ...


@runtime_checkable
class DomainRollbackExecutor(Protocol):
    """带超时熔断与原子/声明式回退的生产执行器接口。"""

    def domain_id(self) -> str: ...

    def execute(
        self,
        asset: TargetAsset,
        proposal: RemediationProposal,
        *,
        approval_token: str = "",
    ) -> ExecutionReceipt: ...

    def rollback(self, asset: TargetAsset, proposal: RemediationProposal, *, reason: str = "") -> ExecutionReceipt: ...


@runtime_checkable
class DomainPlugin(Protocol):
    """业务域插件聚合契约：四大接口 + 能力声明。"""

    def plugin_id(self) -> str: ...

    def domain_id(self) -> str: ...

    def capabilities(self) -> tuple[str, ...]: ...

    def probe(self) -> DomainProbe: ...

    def masker(self) -> DomainMasker: ...

    def harness(self) -> DomainSandboxHarness: ...

    def executor(self) -> DomainRollbackExecutor: ...


_INTERFACE_GETTERS: tuple[tuple[str, str], ...] = (
    ("probe", "DomainProbe"),
    ("masker", "DomainMasker"),
    ("harness", "DomainSandboxHarness"),
    ("executor", "DomainRollbackExecutor"),
)


def assert_plugin_complete(plugin: DomainPlugin) -> None:
    """装配期完整性校验：缺任一接口、域标识不一致或能力为空即 fail closed。"""
    problems: list[str] = []
    plugin_domain = getattr(plugin, "domain_id", None)
    if not callable(plugin_domain):
        raise PluginContractError("插件缺少 domain_id() 实现")
    domain = plugin_domain()
    if not domain:
        problems.append("domain_id() 返回空")

    for getter, iface in _INTERFACE_GETTERS:
        accessor = getattr(plugin, getter, None)
        if not callable(accessor):
            problems.append(f"缺少 {getter}() 工厂方法")
            continue
        instance = accessor()
        if instance is None:
            problems.append(f"{getter}() 返回 None（接口 {iface} 未装配）")
            continue
        sub_domain = getattr(instance, "domain_id", None)
        if not callable(sub_domain):
            problems.append(f"{getter}() 未实现 domain_id()")
            continue
        if sub_domain() != domain:
            problems.append(f"{getter}().domain_id()={sub_domain()!r} 与插件域 {domain!r} 不一致")

    capabilities = getattr(plugin, "capabilities", None)
    if not callable(capabilities) or not capabilities():
        problems.append("capabilities() 为空")

    if problems:
        raise PluginContractError("插件契约不完整：" + "；".join(problems))


__all__ = [
    "COMPATIBILITY_THRESHOLD",
    "DOMAIN_APPSEC",
    "DOMAIN_DATABASE",
    "DOMAIN_HOST",
    "DOMAIN_K8S",
    "DomainMasker",
    "DomainPlugin",
    "DomainProbe",
    "DomainRollbackExecutor",
    "DomainSandboxHarness",
    "ExecutionReceipt",
    "HarnessOutcome",
    "ImpactAssessment",
    "KNOWN_DOMAINS",
    "PROD_BLOCK_BUDGET_MS",
    "PluginContractError",
    "ProbeBudget",
    "ProbeFinding",
    "ProbeReport",
    "ROLLBACK_KIND_MANIFEST",
    "ROLLBACK_KIND_PATCH",
    "ROLLBACK_KIND_PLAYBOOK",
    "ROLLBACK_KIND_SQL",
    "RULE_STANDARDS",
    "RemediationProposal",
    "RollbackPlan",
    "TargetAsset",
    "assert_plugin_complete",
    "standard_metadata",
    "proposal_from_dict",
    "scoring_record",
]
