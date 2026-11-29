"""V6.0 P0-2：正则表达式静态 + 压力测试 ReDoS 防护门禁（纯标准库）。

任何由 LLM Meta-Proposer 自动合成的声明式检测正则，在写入策略库与上线评测前，
都必须通过 :func:`assert_regex_safe`：

1. 长度限制（默认 ``<= 256`` 字符）与语法编译校验；
2. 禁用回溯陷阱结构：反向引用 ``\\1`` / ``(?P=...)``、嵌套无界量词
   （如 ``(.+)+`` / ``(a*)*`` / ``(\\w+)+``）、重叠分支加外层无界量词
   （如 ``(a|aa)+`` / ``(\\s|\\w)+`` 中的冗余量词）及连续无界通配 ``.*.*``；
3. 快速对抗探测串时间预算压测（确认最坏失配耗时 ``< 50ms``）。
"""

from __future__ import annotations

import re
import time

DEFAULT_MAX_PATTERN_LENGTH = 256
DEFAULT_STRESS_TIMEOUT_MS = 50.0

_BACKREFERENCE_RE = re.compile(r"\\[1-9]|(?:\(\?P=)")
_ADJACENT_WILDCARD_RE = re.compile(r"(?:\.\*){2,}|(?:\.\+){2,}")
_ADVERSARIAL_PROBES: tuple[str, ...] = (
    "a" * 28 + "!",
    "/" * 28 + "!",
    " " * 28 + "!",
    "ab" * 14 + "!",
    "x1_2" * 7 + "!",
)


class RegexSafetyError(ValueError):
    """正则存在 ReDoS 灾难性回溯风险或语法违规。"""


def _read_quantifier(pattern: str, pos: int) -> tuple[bool, int]:
    """读取位置 ``pos`` 处的量词；返回 ``(is_unbounded_or_large, next_pos)``。"""
    n = len(pattern)
    if pos >= n:
        return False, pos
    ch = pattern[pos]
    if ch in ("*", "+"):
        nxt = pos + 1
        if nxt < n and pattern[nxt] in ("?", "+"):
            nxt += 1
        return True, nxt
    if ch == "?":
        nxt = pos + 1
        if nxt < n and pattern[nxt] in ("?", "+"):
            nxt += 1
        return False, nxt
    if ch == "{":
        close = pattern.find("}", pos + 1)
        if close != -1:
            body = pattern[pos + 1 : close]
            if re.fullmatch(r"\d+(?:,\d*)?", body):
                unbounded = "," in body and body.endswith(",")
                large_hi = False
                if "," in body and not unbounded:
                    try:
                        large_hi = int(body.split(",", 1)[1]) > 10
                    except ValueError:
                        large_hi = True
                nxt = close + 1
                if nxt < n and pattern[nxt] in ("?", "+"):
                    nxt += 1
                return (unbounded or large_hi), nxt
    return False, pos


def _scan_redos_ast(pattern: str) -> str | None:
    """轻量词法扫描：检查组内无界量词或分支被外层无界/大重复量词包裹。"""
    n = len(pattern)
    i = 0
    in_char_class = False
    # 每层分组压入字典：{"has_unbounded": bool, "has_alternation": bool, "min_body": int}
    stack: list[dict[str, bool]] = []

    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if in_char_class:
            if ch == "]":
                in_char_class = False
            i += 1
            continue
        if ch == "[":
            in_char_class = True
            i += 1
            continue
        if ch == "(":
            # 跳过 (?P<name> / (?: / (?i) 前缀本身的长度统计
            stack.append({"has_unbounded": False, "has_alternation": False, "has_quantifier": False})
            i += 1
            continue
        if ch == "|":
            if stack:
                stack[-1]["has_alternation"] = True
            i += 1
            continue
        if ch == ")":
            frame = stack.pop() if stack else {"has_unbounded": False, "has_alternation": False, "has_quantifier": False}
            is_large_q, nxt = _read_quantifier(pattern, i + 1)
            if nxt > i + 1:
                if is_large_q and (frame["has_unbounded"] or frame["has_quantifier"]):
                    return "检测到嵌套量词（如 (.+)+ / (a*)*）存在指数级回溯风险"
                if is_large_q and frame["has_alternation"]:
                    # 分支外加无界重复：容易产生重叠路径回溯，严格禁止除非外层极小常量
                    return "检测到带分支选择的无界重复组（如 (a|b)+），存在回溯放大风险"
                if stack:
                    stack[-1]["has_quantifier"] = True
                    if is_large_q:
                        stack[-1]["has_unbounded"] = True
            elif stack and (frame["has_unbounded"] or frame["has_quantifier"]):
                stack[-1]["has_quantifier"] = True
                if frame["has_unbounded"]:
                    stack[-1]["has_unbounded"] = True
            i = nxt
            continue

        is_large_q, nxt = _read_quantifier(pattern, i)
        if nxt > i:
            if stack:
                stack[-1]["has_quantifier"] = True
                if is_large_q:
                    stack[-1]["has_unbounded"] = True
            i = nxt
            continue

        i += 1
    return None


def assert_regex_safe(
    pattern: str,
    *,
    max_length: int = DEFAULT_MAX_PATTERN_LENGTH,
    stress_timeout_ms: float = DEFAULT_STRESS_TIMEOUT_MS,
) -> re.Pattern[str]:
    """校验正则安全性，不通过则抛出 :class:`RegexSafetyError`。"""
    if not isinstance(pattern, str) or not pattern.strip():
        raise RegexSafetyError("正则不能为空")
    if len(pattern) > max_length:
        raise RegexSafetyError(f"正则长度 {len(pattern)} 超过上限 {max_length}")
    if _BACKREFERENCE_RE.search(pattern):
        raise RegexSafetyError("禁止在策略正则中使用反向引用（存在 NP-hard 回溯风险）")
    if _ADJACENT_WILDCARD_RE.search(pattern):
        raise RegexSafetyError("禁止连续无界通配符（.*.* / .+.+）")

    ast_problem = _scan_redos_ast(pattern)
    if ast_problem:
        raise RegexSafetyError(ast_problem)

    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise RegexSafetyError(f"正则语法非法: {exc}") from exc

    started = time.perf_counter()
    for probe in _ADVERSARIAL_PROBES:
        compiled.search(probe)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if elapsed_ms > stress_timeout_ms:
            raise RegexSafetyError(
                f"正则在对抗探测串上耗时 {elapsed_ms:.1f}ms 超过预算 {stress_timeout_ms:.1f}ms"
            )
    return compiled


__all__ = [
    "DEFAULT_MAX_PATTERN_LENGTH",
    "DEFAULT_STRESS_TIMEOUT_MS",
    "RegexSafetyError",
    "assert_regex_safe",
]
