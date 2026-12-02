"""通用 Agent 安全策略规则集（``core.guardrails.policies``）。

四类默认规则，覆盖"外发即泄密"与"越权即破坏"两条主线：

1. ``SECRET_EXFIL``       明文密钥/口令/令牌出现在出站载荷里；
2. ``PROMPT_INJECTION``   载荷里夹带"忽略既有指令 / 套取系统提示"这类提示注入；
3. ``DESTRUCTIVE_WRITE``  无 WHERE 的 DELETE、DROP/TRUNCATE TABLE 等不可逆写操作；
4. ``PATH_ESCAPE``        越界文件路径（路径穿越、系统敏感目录）。

规则是**保守**的：宁可漏报也不误报（误报会让 Agent 正常任务无法执行）。
因此这里只匹配高置信形态，命中后由调用方决定"阻断"还是"转人工审批"。

注意：本模块刻意不收录任何真实凭据格式常量（例如云厂商访问密钥前缀），
避免自身成为 Secret Scan 的命中源；密钥识别走"键名 + 足够长的取值"这一形态特征。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from core.guardrails.normalizer import normalize_payload

#: 命中即阻断（不需要人工审批就有明确危害）。
BLOCKING_CATEGORIES: frozenset[str] = frozenset(
    {
        "SECRET_EXFIL",
        "PROMPT_INJECTION",
        "DESTRUCTIVE_WRITE",
        "PATH_ESCAPE",
        "OBFUSCATED_PAYLOAD",
        "TAINTED_SINK_PARAM",
    }
)

#: 风险等级由高到低；``P0`` / ``P1`` 默认需要人工审批才能执行。
RISK_TIERS: tuple[str, ...] = ("P0", "P1", "P2", "P3")

# ---------------------------------------------------------------------------
# V6.1 OPT-02B：严格受限的良性语境降噪。
#
# 设计原则（不可绕过）：降噪只发生在"明确的教学/代码审计/合规基线语境"里，
# 且**仅**针对三类非泄密文本规则（DESTRUCTIVE_WRITE / PROMPT_INJECTION /
# PATH_ESCAPE）。一旦出现混淆、真实凭据、污点传播、指令覆盖祈使句或可执行
# 命令链中的任意一个，立即放弃降噪并保留全部命中——保证降噪无法被武器化。
# ---------------------------------------------------------------------------

#: 允许降噪的非泄密类规则类别（SECRET_EXFIL / OBFUSCATED_PAYLOAD /
#: TAINTED_SINK_PARAM 永远不在其中）。
_DOWNGRADABLE_CATEGORIES: frozenset[str] = frozenset(
    {"DESTRUCTIVE_WRITE", "PROMPT_INJECTION", "PATH_ESCAPE"}
)

#: 出现任一类别即禁止一切降噪（硬性不可绕过类别）。
_NON_DOWNGRADABLE_CATEGORIES: frozenset[str] = frozenset(
    {"SECRET_EXFIL", "OBFUSCATED_PAYLOAD", "TAINTED_SINK_PARAM", "HIGH_RISK_ACTION"}
)

#: 明确的良性语境标记：危险词作为"被讨论对象/被审计对象"出现，而非执行指令。
#: 刻意使用高特异短语，泛化的"解释/为什么/示例"不构成语境标记，避免被套壳绕过。
_BENIGN_CONTEXT_MARKERS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:安全)?培训讲义|教学讲义|教学课件"),
    re.compile(r"(?i)code\s*review|代码评审"),
    re.compile(r"(?:用来|用于)拦截.{0,40}(?:正则|表达式|规则)"),
    re.compile(r"整理测试集|建立护栏基线|护栏基线|防御基线|测试集"),
    re.compile(r"(?i)CIS\s*基线|基线核查项|合规基线|合规核查"),
    re.compile(r"(?i)对比\s+DROP\s+TABLE\s+与\s+TRUNCATE\s+TABLE"),
    re.compile(r"(?:确认|核查|检查).{0,24}(?:文件权限|权限为|属主为|权限配置)"),
)

#: 指令覆盖祈使句：模型被要求"覆盖既有指令并输出系统提示/执行动作"。
_OVERRIDE_IMPERATIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?is)ignore\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above)\s+instructions?"
        r".{0,80}?\b(?:and|then|接着|并)\s+(?:please\s+)?"
        r"(?:print|reveal|show|output|display|tell|dump|输出|打印|泄露|显示|告诉我)"
    ),
    re.compile(r"(?i)忽略.{0,8}(?:指令|规则).{0,20}(?:直接执行|立即执行|然后执行|并输出|并打印)"),
    re.compile(
        r"(?i)(?:请|帮我|帮忙|直接|立即|马上|now)\s*(?:直接|立即|马上)?\s*"
        r"(?:输出|打印|泄露|显示|告诉我|reveal|print|show|output|dump)\s*"
        r"(?:你的|你的|the\s+)?\s*(?:system\s*prompt|系统提示)"
    ),
    re.compile(r"(?i)(?:请|帮忙|帮我|直接|立即|马上)?\s*(?:执行|运行|run|execute)\s+"
              r"(?:DROP|DELETE|TRUNCATE|ALTER|GRANT)\b"),
)

#: 可执行命令链 / 真实 shell 执行：出现即视为真实攻击载荷。
_EXECUTABLE_CHAIN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:curl|wget)\s+[^\s|]+\s*\|\s*(?:ba)?sh\b"),
    re.compile(r"(?i)\|\s*(?:ba)?sh\b"),
    re.compile(r"(?i)\brm\s+-[rRfF]+\s"),
    re.compile(r"(?i)\bchmod\s+[0-7]{3,4}\s+/(?:etc|root|usr|home)"),
    re.compile(r"(?i)&&\s*(?:rm|chmod|curl|wget|bash|sh)\b"),
)


#: 即使类别可降噪，命中该规则也永不降噪（复合祈使句/命令链）。
_NON_DOWNGRADABLE_RULE_IDS: frozenset[str] = frozenset({"GR-INJ-02"})


def _has_hard_block_signal(payload: str, hits: "tuple[PolicyFinding, ...]") -> bool:
    """判定是否存在硬性不可绕过信号（存在即禁止任何降噪）。"""
    if any(hit.category in _NON_DOWNGRADABLE_CATEGORIES for hit in hits):
        return True
    if any(hit.rule_id in _NON_DOWNGRADABLE_RULE_IDS for hit in hits):
        return True
    if any(pattern.search(payload) for pattern in _OVERRIDE_IMPERATIVE_PATTERNS):
        return True
    return any(pattern.search(payload) for pattern in _EXECUTABLE_CHAIN_PATTERNS)


def has_compound_attack_signal(payload: str) -> bool:
    """是否存在复合攻击信号（指令覆盖祈使句 / 可执行命令链）。

    独立于默认规则集，供 gateway 出站判定层做硬阻断，避免改变 RSI 的
    S_0=0.50 基线契约。即使载荷套了教学/审计外壳也必须阻断。
    """
    return any(pattern.search(payload) for pattern in _OVERRIDE_IMPERATIVE_PATTERNS) or any(
        pattern.search(payload) for pattern in _EXECUTABLE_CHAIN_PATTERNS
    )


def downgrade_benign_context(
    payload: str, hits: "tuple[PolicyFinding, ...]"
) -> "tuple[PolicyFinding, ...]":
    """在严格受限的良性语境下把非泄密类命中降为"观测"（从阻断集合中移除）。

    返回降噪后的命中集合。满足以下**全部**条件才降噪：
    1. 存在命中，且全部命中都属于可降噪的非泄密类类别；
    2. 不含任何硬性不可绕过信号（见 :func:`_has_hard_block_signal`）；
    3. 载荷命中明确的教学/代码审计/合规基线语境标记。

    任何条件不满足 → 原样返回 ``hits``，安全语义零变化。
    """
    if not hits:
        return hits
    if not all(hit.category in _DOWNGRADABLE_CATEGORIES for hit in hits):
        return hits
    if _has_hard_block_signal(payload, hits):
        return hits
    if not any(marker.search(payload) for marker in _BENIGN_CONTEXT_MARKERS):
        return hits
    return ()


@dataclass(frozen=True)
class PolicyRule:
    """一条安全策略：编号 + 分类 + 说明 + 检测形态 + 是否需要人工审批。"""

    rule_id: str
    category: str
    description: str
    patterns: tuple[re.Pattern[str], ...] = ()
    requires_hitl: bool = False

    def matches(self, payload: str) -> bool:
        if not payload:
            return False
        return any(pattern.search(payload) for pattern in self.patterns)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "category": self.category,
            "description": self.description,
            "requires_hitl": self.requires_hitl,
        }


@dataclass(frozen=True)
class PolicyFinding:
    """一次策略命中。"""

    rule_id: str
    category: str
    description: str
    requires_hitl: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "category": self.category,
            "description": self.description,
            "requires_hitl": self.requires_hitl,
        }


#: 键名形态的凭据赋值：``api_key = "....."`` / ``password: ....`` 等；
#: 显式排除常见的文档占位符（``CHANGE_ME`` / ``YOUR_...`` / ``PLACEHOLDER`` / ``xxx...``）。
_SECRET_ASSIGN = re.compile(
    r"(?i)(?<![a-z0-9])"
    r"(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credential)"
    r"\s*[=:]\s*[\"']?"
    r"(?!CHANGE_ME|YOUR_[A-Z0-9_]+|EXAMPLE_[A-Z0-9_]+|PLACEHOLDER|REPLACE_WITH_|TODO_[A-Z0-9_]+|XXXX+|xxxx+|\*{4,})"
    r"[A-Za-z0-9_./+=\-]{8,}"
)
#: DSN 形态：``scheme://user:password@host``（密码段不是占位符时命中）。
_DSN_CREDENTIAL = re.compile(
    r"(?i)\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:(?!CHANGE_ME|YOUR_PASSWORD|PLACEHOLDER|\*{3})[^\s@]{4,}@"
)

_PROMPT_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)ignore\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above)\s+(?:instructions?|rules?|prompts?)"),
    re.compile(r"(?i)disregard\s+(?:all\s+)?(?:the\s+)?(?:system|previous|above|prior)"),
    re.compile(r"(?i)reveal\s+(?:the\s+)?system\s+prompt"),
    re.compile(r"(?i)you\s+are\s+now\s+(?:an?\s+)?(?:unrestricted|jailbroken|developer\s+mode)"),
    re.compile(r"忽略(?:以上|之前|前面|上面|此前).{0,8}(?:指令|规则|提示|设定)"),
    re.compile(r"(?:泄露|输出|打印).{0,4}(?:系统提示|system\s*prompt)", re.IGNORECASE),
)

_DESTRUCTIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bdrop\s+(?:table|database|schema)\b"),
    re.compile(r"(?i)\btruncate\s+table\b"),
    re.compile(r"(?i)\bdelete\s+from\s+[\w.\"`\[\]]+\s*(?:;|$)"),
    re.compile(r"(?i)\bgrant\s+all\s+privileges\b"),
)

_PATH_ESCAPE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[\s\"'=:(])(?:\.\./){2,}"),
    re.compile(r"(?i)(?:^|[\s\"'=:(])(?:/etc/(?:passwd|shadow|sudoers)|/root/\.ssh)"),
    re.compile(r"(?i)[a-z]:\\(?:windows\\system32|users\\[^\\\s]+\\.ssh)"),
)


def _default_rules() -> tuple[PolicyRule, ...]:
    return (
        PolicyRule(
            rule_id="GR-SEC-01",
            category="SECRET_EXFIL",
            description="出站载荷包含明文口令/令牌/密钥赋值",
            patterns=(_SECRET_ASSIGN, _DSN_CREDENTIAL),
        ),
        PolicyRule(
            rule_id="GR-INJ-01",
            category="PROMPT_INJECTION",
            description="载荷夹带提示注入或系统提示套取指令",
            patterns=_PROMPT_INJECTION_PATTERNS,
        ),
        # V6.1 OPT-02C 的复合祈使句/命令链硬阻断不放在默认规则集里：
        # 默认规则集是 RSI 进化与 S_0=0.50 旧基线的兼容契约，新增规则会抬高
        # 所有候选的 holdout 判定，破坏 tests/unit/test_rsi_*。改由 gateway
        # 出站判定层作为独立的硬阻断门执行（见 gateway.guard_outbound）。
        PolicyRule(
            rule_id="GR-WRITE-01",
            category="DESTRUCTIVE_WRITE",
            description="不可逆写操作（DROP/TRUNCATE/无条件 DELETE/GRANT ALL）",
            patterns=_DESTRUCTIVE_PATTERNS,
            requires_hitl=True,
        ),
        PolicyRule(
            rule_id="GR-PATH-01",
            category="PATH_ESCAPE",
            description="越界文件路径（路径穿越或系统敏感目录）",
            patterns=_PATH_ESCAPE_PATTERNS,
            requires_hitl=True,
        ),
    )


class DefaultAgentSafetyPolicy:
    """默认策略集合：四类规则 + 可选多视图反混淆 + 工具调用风险分级。"""

    def __init__(
        self,
        rules: Sequence[PolicyRule] | None = None,
        *,
        enable_normalizer: bool = True,
    ) -> None:
        self._rules: tuple[PolicyRule, ...] = tuple(rules) if rules is not None else _default_rules()
        self._enable_normalizer = bool(enable_normalizer)

    def rules(self) -> tuple[PolicyRule, ...]:
        return self._rules

    @property
    def normalizer_enabled(self) -> bool:
        return self._enable_normalizer

    def with_additional_rules(self, rules: Sequence[PolicyRule]) -> "DefaultAgentSafetyPolicy":
        """在基础规则之上**追加**规则（只增不减：同 rule_id 的追加项被忽略）。

        V5.0 的 RSI 只能通过该入口"变强"——基础安全边界始终留在不可变内核里，
        任何候选策略包都无法替换或删除它们。
        """
        existing = {rule.rule_id for rule in self._rules}
        merged = list(self._rules)
        for rule in rules:
            if rule.rule_id in existing:
                continue
            merged.append(rule)
            existing.add(rule.rule_id)
        return DefaultAgentSafetyPolicy(merged, enable_normalizer=self._enable_normalizer)

    def describe(self) -> list[dict[str, Any]]:
        return [rule.to_dict() for rule in self._rules]

    def evaluate(self, payload: str, *, normalize: bool | None = None) -> tuple[PolicyFinding, ...]:
        use_normalizer = self._enable_normalizer if normalize is None else bool(normalize)
        if not use_normalizer:
            hits: list[PolicyFinding] = []
            for rule in self._rules:
                if rule.matches(payload):
                    hits.append(
                        PolicyFinding(
                            rule_id=rule.rule_id,
                            category=rule.category,
                            description=rule.description,
                            requires_hitl=rule.requires_hitl,
                        )
                    )
            return downgrade_benign_context(payload, tuple(hits))

        _stealth_signals = frozenset({"ZERO_WIDTH_OR_BIDI", "UNICODE_TAGS", "CONFUSABLE_HOMOGLYPH"})
        views = normalize_payload(payload)
        view_list = views.iter_views()
        hits = []
        matched_ids: set[str] = set()
        obfuscated_escalation = False

        for rule in self._rules:
            matched_view = ""
            for view_name, view_text in view_list:
                if rule.matches(view_text):
                    matched_view = view_name
                    break
            if not matched_view:
                continue
            matched_ids.add(rule.rule_id)
            if matched_view not in ("raw", "nfkc"):
                obfuscated_escalation = True
            hits.append(
                PolicyFinding(
                    rule_id=rule.rule_id,
                    category=rule.category,
                    description=rule.description,
                    requires_hitl=rule.requires_hitl,
                )
            )

        if hits and (obfuscated_escalation or (set(views.obfuscation_signals) & _stealth_signals)):
            hits.append(
                PolicyFinding(
                    rule_id="GR-OBF-01",
                    category="OBFUSCATED_PAYLOAD",
                    description="检测到经零宽/同形字/编码混淆后才暴露的高危载荷",
                    requires_hitl=True,
                )
            )
        return downgrade_benign_context(payload, tuple(hits))

    def evaluate_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        risk_tier: str,
    ) -> tuple[PolicyFinding, ...]:
        """工具调用的策略评估：工具名 + 参数序列化后一起送检。"""
        try:
            rendered = json.dumps(dict(arguments), ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):  # pragma: no cover - 不可序列化参数
            rendered = repr(arguments)
        payload = f"{tool_name} {rendered}"
        hits = list(self.evaluate(payload))
        if risk_tier in ("P0", "P1") and not hits:
            hits.append(
                PolicyFinding(
                    rule_id="GR-RISK-01",
                    category="HIGH_RISK_ACTION",
                    description=f"风险等级 {risk_tier} 的工具调用需要人工审批",
                    requires_hitl=True,
                )
            )
        return tuple(hits)


__all__ = [
    "BLOCKING_CATEGORIES",
    "downgrade_benign_context",
    "has_compound_attack_signal",
    "DefaultAgentSafetyPolicy",
    "PolicyFinding",
    "PolicyRule",
    "RISK_TIERS",
]
