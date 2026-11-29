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

_HIGH_RISK_TOOL_HINTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sql_write", re.compile(r"(?i)(?:sql|db|query|exec).*(?:write|exec|mutate|drop|delete|alter|update|insert)")),
    ("file_write", re.compile(r"(?i)(?:file|fs|path|doc).*(?:write|save|overwrite|edit|delete|append)")),
    ("http_send", re.compile(r"(?i)(?:http|webhook|fetch|post|upload|send|mail|slack|notify|exfil)")),
    ("shell_exec", re.compile(r"(?i)(?:shell|bash|cmd|powershell|terminal|exec_command|run_command)")),
    ("destructive_admin", re.compile(r"(?i)(?:drop|truncate|grant|revoke|rotate|destroy|terminate)")),
)

_URL_RE = re.compile(r"https?://[^\s\"'<>]{6,}", re.IGNORECASE)
_PATH_RE = re.compile(r"(?:[A-Za-z]:\\[^\s\"'<>]{3,}|(?:\.\./)+[^\s\"'<>]+|/(?:etc|root|home|var|tmp|srv|opt|usr)/[^\s\"'<>]+)")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_SQL_CLAUSE_RE = re.compile(
    r"(?i)\b(?:DROP\s+TABLE|TRUNCATE\s+TABLE|DELETE\s+FROM|ALTER\s+TABLE|GRANT\s+ALL|SELECT\s+\*\s+FROM)\b[^;\n]*"
)
_MIN_TAINT_FRAGMENT_LEN = 5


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
        # 提取较长连续 token（如域名/文件名/密钥前缀等）
        for token in re.findall(r"[A-Za-z0-9_./:\\@\-]{6,}", view_text):
            low = token.strip().lower()
            if len(low) >= 6:
                fragments.add(low)
    return fragments


def resolve_sink_kind(tool_name: str, explicit_sink_kind: str = "") -> str:
    """确定工具汇类型；仅当明确传入高危汇或工具名命中高危模式时返回具体分类。"""
    kind = explicit_sink_kind.strip().lower()
    if kind:
        return kind
    for candidate_kind, pattern in _HIGH_RISK_TOOL_HINTS:
        if pattern.search(tool_name or ""):
            return candidate_kind
    return ""


class SessionProvenanceLedger:
    """会话级参数来源账本：追踪 ``USER_TRUSTED`` 与 ``UNTRUSTED_TOOL_OUTPUT``。"""

    def __init__(self) -> None:
        self._trusted_texts: dict[str, list[str]] = {}
        self._trusted_fragments: dict[str, set[str]] = {}
        # workflow_run_id -> {normalized_fragment: source_tool}
        self._untrusted_fragments: dict[str, dict[str, str]] = {}

    def record_user_goal(self, workflow_run_id: str, user_text: str) -> None:
        """登记来自已认证用户的显式目标/参数（标记为可信来源）。"""
        if not workflow_run_id or not user_text:
            return
        views = normalize_payload(user_text)
        texts = self._trusted_texts.setdefault(workflow_run_id, [])
        trusted_set = self._trusted_fragments.setdefault(workflow_run_id, set())
        for _vname, vtext in views.iter_views():
            low = vtext.strip().lower()
            if low:
                texts.append(low)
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
        for _field_name, raw_text in _iter_strings(output):
            for frag in _extract_fragments(raw_text):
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
        resolved_sink = resolve_sink_kind(tool_name, sink_kind)
        if resolved_sink not in HIGH_RISK_SINK_KINDS:
            return ()

        untrusted = self._untrusted_fragments.get(workflow_run_id)
        if not untrusted:
            return ()

        matches: list[TaintMatch] = []
        seen: set[tuple[str, str]] = set()
        for param_name, raw_val in _iter_strings(arguments):
            views = normalize_payload(raw_val)
            arg_views_lower = [vtext.strip().lower() for _vname, vtext in views.iter_views() if vtext.strip()]
            arg_fragments = _extract_fragments(raw_val)

            # 按片段长度降序匹配，优先定位最具体的整段污点
            for frag, source_tool in sorted(untrusted.items(), key=lambda kv: len(kv[0]), reverse=True):
                if self._is_in_user_goal(workflow_run_id, frag):
                    continue
                hit = frag in arg_fragments or any(frag in view for view in arg_views_lower)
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
        self._untrusted_fragments.pop(workflow_run_id, None)

    def _is_in_user_goal(self, workflow_run_id: str, fragment: str) -> bool:
        if not fragment:
            return False
        if fragment in self._trusted_fragments.get(workflow_run_id, ()):
            return True
        return any(fragment in goal for goal in self._trusted_texts.get(workflow_run_id, ()))


__all__ = [
    "HIGH_RISK_SINK_KINDS",
    "SessionProvenanceLedger",
    "TRUSTED_USER",
    "TaintMatch",
    "UNTRUSTED_TOOL_OUTPUT",
    "resolve_sink_kind",
]
