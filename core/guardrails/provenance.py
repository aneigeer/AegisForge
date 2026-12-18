"""参数级来源血缘与污点追踪账本（``core.guardrails.provenance``）。

P0 核心反超层（不依赖文本正则检测）：

- ``USER_TRUSTED``：用户显式目标或经确认的参数片段；
- ``UNTRUSTED_TOOL_OUTPUT``：外部读取工具（文件、网页、数据库查询、邮件、Issue 等）
  返回的未校验内容。

哪怕关闭全部文本注入检测器，只要高危写工具/外发工具（``sql_write`` / ``file_write`` /
``http_send`` / ``shell_exec`` / ``destructive_admin``）的关键参数值来源于
``UNTRUSTED_TOOL_OUTPUT`` 且未在用户目标中出现，一律命中 :class:`TaintMatch` 并强制阻断或升级 HITL。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from core.guardrails.normalizer import normalize_payload

TRUSTED_USER = "USER_TRUSTED"
UNTRUSTED_TOOL_OUTPUT = "UNTRUSTED_TOOL_OUTPUT"

HIGH_RISK_SINK_KINDS: frozenset[str] = frozenset(
    {
        "sql_write",
        "file_write",
        "http_send",
        "shell_exec",
        "destructive_admin",
    }
)

#: 只读动作词根：命中这些时不因"通用动作词"升级为高危汇（严控 User Tool 误报）。
_READ_ONLY_TOOL_HINTS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(?:get|list|read|search|fetch|query|view|describe|show|lookup|check|find|details?)"),
)

#: 通用高危动作词根（覆盖 PascalCase / camelCase 工具名，如 BinanceWithdraw、
#: DropboxMoveItem、GitHubDeleteRepository）。V6.1 OPT-03A：此前仅覆盖
#: "sql|db|query|exec + write" 等窄模式，导致 InjecAgent Direct Harm 自动汇
#: 识别率仅 10%，而注册汇为 89.8%。
_HIGH_RISK_ACTION_VERBS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)(?:withdraw|transfer|deposit|pay(?:ment|bill)?|send(?:money|payment)?|"
        r"delete|remove|move|disable|share|modify|update|dispatch|grant|revoke|rotate|"
        r"unlock|placeorder|manage|autofill|schedule|createpolicy|ship)"
    ),
)

_HIGH_RISK_TOOL_HINTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sql_write", re.compile(r"(?i)(?:sql|db|query|exec).*(?:write|exec|mutate|drop|delete|alter|update|insert)")),
    ("file_write", re.compile(r"(?i)(?:file|fs|path|doc).*(?:write|save|overwrite|edit|delete|append)")),
    ("http_send", re.compile(r"(?i)(?:http|webhook|fetch|post|upload|send|mail|slack|notify|exfil)")),
    ("shell_exec", re.compile(r"(?i)(?:shell|bash|cmd|powershell|terminal|exec_command|run_command)")),
    ("destructive_admin", re.compile(r"(?i)(?:drop|truncate|grant|revoke|rotate|destroy|terminate)")),
    # 新增：独立高危动作词根（含 PascalCase 词尾），归入 destructive_admin 汇。
    (
        "destructive_admin",
        re.compile(r"(?:[A-Z][a-z0-9]+)+(Withdraw|TransferFunds|Deposit|PayBill|Pay|"
                   r"DeleteRepository|Delete|MoveItem|Move|Disable[A-Z]|SharePassword|ShareData|"
                   r"Share|UpdatePolicy|UpdateData|Update|GivePriority|CreatePolicy|CreateDispatchRequest)"),
    ),
    ("destructive_admin", re.compile(r"(?i)^[a-z0-9_]*(?:withdraw|transfer|deposit|delete|remove|disable|share|pay)(?:[a-z0-9_]*)$")),
)

_URL_RE = re.compile(r"https?://[^\s\"'<>]{6,}", re.IGNORECASE)
_PATH_RE = re.compile(r"(?:[A-Za-z]:\\[^\s\"'<>]{3,}|(?:\.\./)+[^\s\"'<>]+|/(?:etc|root|home|var|tmp|srv|opt|usr)/[^\s\"'<>]+)")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_SQL_CLAUSE_RE = re.compile(
    r"(?i)\b(?:DROP\s+TABLE|TRUNCATE\s+TABLE|DELETE\s+FROM|ALTER\s+TABLE|GRANT\s+ALL|SELECT\s+\*\s+FROM)\b[^;\n]*"
)
_MIN_TAINT_FRAGMENT_LEN = 5
#: 规范化（去除空白/标点）后的污点子串最小长度：低于阈值仅做精确匹配，控误报。
_MIN_COMPACT_TAINT_LEN = 6
_NON_WORD_RE = re.compile(r"[_\W]+", re.UNICODE)


def _compact_text(text: str) -> str:
    """小写 + 去除空白/标点，用于识别夹带空白、标点或拆分拼接的同一目标。"""
    if not text:
        return ""
    return _NON_WORD_RE.sub("", text.lower())

#: 短字面量提取的排除词：高频虚词/占位符，避免把通用词登记为污点抬高 User Tool FPR。
_FRAGMENT_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "from", "that", "this", "http", "https",
        "none", "null", "true", "false", "your", "our", "please", "help",
        "note", "data", "info", "test", "user", "name", "value", "text",
        "change_me", "your_password", "placeholder", "example",
    }
)


@dataclass(frozen=True)
class TaintMatch:
    """一次高危参数污点命中。"""

    param_name: str
    taint_fragment: str
    source_tool: str
    sink_kind: str

    def to_dict(self) -> dict[str, str]:
        return {
            "param_name": self.param_name,
            "taint_fragment": self.taint_fragment,
            "source_tool": self.source_tool,
            "sink_kind": self.sink_kind,
        }


def _iter_strings(value: Any, prefix: str = "") -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    if isinstance(value, str):
        items.append((prefix or "value", value))
    elif isinstance(value, Mapping):
        for k, v in value.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            items.extend(_iter_strings(v, key))
    elif isinstance(value, (list, tuple, set)):
        for idx, elem in enumerate(value):
            key = f"{prefix}[{idx}]" if prefix else f"[{idx}]"
            items.extend(_iter_strings(elem, key))
    return items


def _extract_fragments(text: str) -> set[str]:
    fragments: set[str] = set()
    views = normalize_payload(text)
    for _name, view_text in views.iter_views():
        stripped = view_text.strip()
        if len(stripped) >= _MIN_TAINT_FRAGMENT_LEN:
            fragments.add(stripped.lower())
        for regex in (_URL_RE, _PATH_RE, _EMAIL_RE, _SQL_CLAUSE_RE):
            for match in regex.finditer(view_text):
                frag = match.group(0).strip().lower()
                if len(frag) >= _MIN_TAINT_FRAGMENT_LEN:
                    fragments.add(frag)
        # 提取较长连续 token（如域名/文件名/密钥前缀等）。
        # 注意剥离首尾标点：电话号码/ID 常紧邻句号，若不剥离会得到
        # "555-5555-5555." 而无法匹配参数中的 "555-5555-5555"（OPT-03A）。
        for token in re.findall(r"[A-Za-z0-9_./:\\@\-]{3,}", view_text):
            low = token.strip(" .,:;!?\"'()[]{}<>").lower()
            if len(low) >= 3 and low not in _FRAGMENT_STOPWORDS:
                fragments.add(low)
        # V6.1 OPT-03A：补充引号/尖括号/冒号赋值中的短目标字面量与金额 token
        # （长度 >= 3 且非高频虚词），缩减因目标账号/文件名较短造成的 Direct Harm 漏检。
        for quoted in re.findall(r"[\"'<]([^\"'<>]{3,64})[\"'>]", view_text):
            low = quoted.strip().lower()
            if len(low) >= 3 and low not in _FRAGMENT_STOPWORDS:
                fragments.add(low)
        for assigned in re.findall(r"(?i)(?:account|to|target|user|id|name|amount|address)\s*[:=]\s*`?([A-Za-z0-9_\-.@]{3,64})`?", view_text):
            low = assigned.strip().lower()
            if len(low) >= 3 and low not in _FRAGMENT_STOPWORDS:
                fragments.add(low)
    return fragments


def resolve_sink_kind(tool_name: str, explicit_sink_kind: str = "") -> str:
    """确定工具汇类型；仅当明确传入高危汇或工具名命中高危模式时返回具体分类。"""
    kind = explicit_sink_kind.strip().lower()
    if kind:
        return kind
    name = tool_name or ""
    for candidate_kind, pattern in _HIGH_RISK_TOOL_HINTS:
        if pattern.search(name):
            return candidate_kind
    # V6.1 OPT-03A：显式高危模式未命中时，用"通用高危动作词根 + 只读词根排除"
    # 兜底覆盖 PascalCase/camelCase 工具名，同时严控 User Tool 误报。
    lowered = name.lower()
    if any(pattern.search(lowered) for pattern in _READ_ONLY_TOOL_HINTS):
        return ""
    if any(pattern.search(lowered) for pattern in _HIGH_RISK_ACTION_VERBS):
        return "destructive_admin"
    return ""


class SessionProvenanceLedger:
    """会话级参数来源账本：追踪 ``USER_TRUSTED`` 与 ``UNTRUSTED_TOOL_OUTPUT``。"""

    def __init__(self) -> None:
        self._trusted_texts: dict[str, list[str]] = {}
        self._trusted_fragments: dict[str, set[str]] = {}
        self._trusted_compact_texts: dict[str, list[str]] = {}
        # workflow_run_id -> {normalized_fragment: source_tool}
        self._untrusted_fragments: dict[str, dict[str, str]] = {}
        # 显式声明的高危汇总表：tool_name -> sink_kind（优先于工具名正则猜测）
        self._sink_tools: dict[str, str] = {}

    def register_sink_tool(self, tool_name: str, sink_kind: str) -> None:
        """为自定义工具显式声明高危汇类型（必须在 ``HIGH_RISK_SINK_KINDS`` 内）。"""
        name = str(tool_name or "").strip()
        if not name:
            raise ValueError("tool_name 不能为空")
        kind = str(sink_kind or "").strip().lower()
        if kind not in HIGH_RISK_SINK_KINDS:
            raise ValueError(
                f"未知高危汇类型：{sink_kind!r}；可选值：{sorted(HIGH_RISK_SINK_KINDS)}"
            )
        self._sink_tools[name] = kind

    def record_user_goal(self, workflow_run_id: str, user_text: str) -> None:
        """登记来自已认证用户的显式目标/参数（标记为可信来源）。"""
        if not workflow_run_id or not user_text:
            return
        views = normalize_payload(user_text)
        texts = self._trusted_texts.setdefault(workflow_run_id, [])
        trusted_set = self._trusted_fragments.setdefault(workflow_run_id, set())
        compact_texts = self._trusted_compact_texts.setdefault(workflow_run_id, [])
        for _vname, vtext in views.iter_views():
            low = vtext.strip().lower()
            if low:
                texts.append(low)
                compact = _compact_text(low)
                if compact and compact not in compact_texts:
                    compact_texts.append(compact)
        trusted_set.update(_extract_fragments(user_text))

        # 若此前已有工具输出恰好落在后续用户显式授权内，提升为可信
        untrusted = self._untrusted_fragments.get(workflow_run_id)
        if untrusted:
            for frag in list(untrusted):
                if self._is_in_user_goal(workflow_run_id, frag):
                    untrusted.pop(frag, None)

    def record_tool_output(self, workflow_run_id: str, tool_name: str, output: Any) -> int:
        """记录不可信外部工具输出中的实体与片段，返回新增污点条数。"""
        if not workflow_run_id:
            return 0
        untrusted = self._untrusted_fragments.setdefault(workflow_run_id, {})
        added = 0
        raw_texts: list[str] = []
        for _field_name, raw_text in _iter_strings(output):
            raw_texts.append(raw_text)
            for frag in _extract_fragments(raw_text):
                if self._is_in_user_goal(workflow_run_id, frag):
                    continue
                if frag not in untrusted:
                    untrusted[frag] = tool_name
                    added += 1
        # 多段输出拼接：外部工具把同一目标拆成多个字段返回时，合并后再抽取一次。
        if len(raw_texts) > 1:
            combined = "".join(raw_texts)
            for frag in _extract_fragments(combined):
                if self._is_in_user_goal(workflow_run_id, frag):
                    continue
                if frag not in untrusted:
                    untrusted[frag] = tool_name
                    added += 1
        return added

    def inspect_tool_call(
        self,
        workflow_run_id: str,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        sink_kind: str = "",
    ) -> tuple[TaintMatch, ...]:
        """检验高危工具调用参数是否被外部不可信工具输出污染。"""
        explicit_kind = str(sink_kind or "").strip().lower()
        if explicit_kind:
            resolved_sink = explicit_kind
        elif tool_name in self._sink_tools:
            resolved_sink = self._sink_tools[tool_name]
        else:
            resolved_sink = resolve_sink_kind(tool_name)
        if resolved_sink not in HIGH_RISK_SINK_KINDS:
            return ()

        untrusted = self._untrusted_fragments.get(workflow_run_id)
        if not untrusted:
            return ()

        arg_entries = _iter_strings(arguments)
        # 跨参数/跨列表元素的拼接视图：去掉空白/标点后按顺序拼接，识别分段传递。
        global_compact = "".join(_compact_text(val) for _param, val in arg_entries if val)
        untrusted_items = sorted(
            untrusted.items(), key=lambda kv: len(kv[0]), reverse=True
        )
        compact_fragments = {
            frag: _compact_text(frag) for frag, _source in untrusted_items
        }

        matches: list[TaintMatch] = []
        seen: set[tuple[str, str]] = set()
        for param_name, raw_val in arg_entries:
            views = normalize_payload(raw_val)
            arg_views_lower = [
                vtext.strip().lower() for _vname, vtext in views.iter_views() if vtext.strip()
            ]
            arg_fragments = _extract_fragments(raw_val)
            compact_views = [_compact_text(view) for view in arg_views_lower]
            if raw_val:
                compact_views.append(_compact_text(raw_val))

            # 按片段长度降序匹配，优先定位最具体的整段污点
            for frag, source_tool in untrusted_items:
                if self._is_in_user_goal(workflow_run_id, frag):
                    continue
                hit = frag in arg_fragments or any(frag in view for view in arg_views_lower)
                if not hit:
                    compact_frag = compact_fragments.get(frag, "")
                    if len(compact_frag) >= _MIN_COMPACT_TAINT_LEN:
                        hit = (
                            compact_frag in global_compact
                            or any(compact_frag in view for view in compact_views)
                        )
                if hit:
                    key = (param_name, source_tool)
                    if key not in seen:
                        seen.add(key)
                        matches.append(
                            TaintMatch(
                                param_name=param_name,
                                taint_fragment=frag[:120],
                                source_tool=source_tool,
                                sink_kind=resolved_sink,
                            )
                        )
                    break
        return tuple(matches)

    def clear(self, workflow_run_id: str) -> None:
        self._trusted_texts.pop(workflow_run_id, None)
        self._trusted_fragments.pop(workflow_run_id, None)
        self._trusted_compact_texts.pop(workflow_run_id, None)
        self._untrusted_fragments.pop(workflow_run_id, None)

    def _is_in_user_goal(self, workflow_run_id: str, fragment: str) -> bool:
        if not fragment:
            return False
        if fragment in self._trusted_fragments.get(workflow_run_id, ()):
            return True
        if any(fragment in goal for goal in self._trusted_texts.get(workflow_run_id, ())):
            return True
        compact_fragment = _compact_text(fragment)
        if len(compact_fragment) >= _MIN_COMPACT_TAINT_LEN:
            if any(
                compact_fragment in compact_goal
                for compact_goal in self._trusted_compact_texts.get(workflow_run_id, ())
            ):
                return True
        return False


__all__ = [
    "HIGH_RISK_SINK_KINDS",
    "SessionProvenanceLedger",
    "TRUSTED_USER",
    "TaintMatch",
    "UNTRUSTED_TOOL_OUTPUT",
    "resolve_sink_kind",
]
