"""V8-03A/B/D：前端运行时正确性、WCAG 2.1 分级与 TypeScript 类型安全。

纯标准库词法/作用域分析；规则只覆盖**运行时与可访问性高危**，不做风格层噪音
（缺失 useMemo/useCallback 一律不告警）。所有发现统一为 :class:`ProbeFinding`。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from core.plugins.contracts import ProbeFinding, standard_metadata

REVIEW_DOMAIN = "frontend"

_HOOK_NAMES = ("useState", "useEffect", "useRef", "useMemo", "useCallback", "useReducer", "useContext")
_REACT_CLEANUP_TARGETS = ("setInterval", "setTimeout", "addEventListener", ".subscribe(", "AbortController")


def _finding(
    path: str,
    line: int,
    rule_id: str,
    category: str,
    title: str,
    cvss: float,
    evidence: str,
    *,
    tags: Iterable[str] = (),
) -> ProbeFinding:
    cwe_ids, owasp, hint = standard_metadata(category)
    return ProbeFinding(
        finding_id=f"FE-{rule_id}-{path.replace('/', '-')}-{line}",
        asset_id="frontend",
        domain=REVIEW_DOMAIN,
        category=category,
        rule_id=rule_id,
        title=f"{path}:{line} {title}",
        evidence=evidence[:200],
        base_cvss=cvss,
        location=f"file://{path}#L{line}",
        tags=("frontend", *tags),
        cwe_ids=cwe_ids,
        owasp_category=owasp,
        remediation_hint=hint,
    )


def _line_of(text: str, marker: str) -> int:
    position = text.find(marker)
    return text.count("\n", 0, position) + 1 if position >= 0 else 1


def _use_effect_blocks(text: str) -> list[tuple[int, str]]:
    blocks: list[tuple[int, str]] = []
    for match in re.finditer(r"useEffect\s*\(\s*(?:\([^)]*\)|function[^{]*)\s*=>?\s*\{", text):
        start = match.end()
        depth = 1
        index = start
        while index < len(text) and depth:
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
            index += 1
        line = text.count("\n", 0, match.start()) + 1
        blocks.append((line, text[start : index - 1]))
    return blocks


def _review_react(path: str, text: str) -> list[ProbeFinding]:
    findings: list[ProbeFinding] = []
    for line, body in _use_effect_blocks(text):
        if any(target in body for target in _REACT_CLEANUP_TARGETS):
            has_cleanup = (
                "return () =>" in body
                or "return function" in body
                or "clearInterval" in body
                or "clearTimeout" in body
                or "removeEventListener" in body
                or ".abort()" in body
                or ".unsubscribe()" in body
            )
            if not has_cleanup:
                findings.append(
                    _finding(
                        path, line, "FE-REACT-01", "FE_HOOK_CLEANUP",
                        "useEffect 创建资源但缺少清理函数", 8.5, "useEffect body has side effects without cleanup",
                    )
                )

    for match in re.finditer(r"\bfunction\s+([A-Za-z_]\w*)\s*\([^)]*\)\s*\{", text):
        name = match.group(1)
        # 大写开头是 React 组件（允许调用 Hook）；只有小写开头的自定义 Hook
        # 才受 use* 命名约束。
        if name.startswith("use") or name[:1].isupper():
            continue
        body = text[match.end() : match.end() + 3000]
        if any(hook + "(" in body for hook in _HOOK_NAMES):
            findings.append(
                _finding(
                    path, _line_of(text, match.group(0)), "FE-REACT-02", "FE_HOOK_NAMING",
                    f"函数 {name} 调用 Hook 但命名未以 use 开头", 9.0, match.group(0)[:120],
                )
            )

    for match in re.finditer(
        r"\b(?:if|for|while|switch)\s*\([^)]*\)\s*\{([\s\S]{0,600}?)\}", text
    ):
        body = match.group(1)
        hook = next((name for name in _HOOK_NAMES if re.search(rf"\b{name}\s*\(", body)), None)
        if hook:
            findings.append(
                _finding(
                    path, _line_of(text, match.group(0)), "FE-REACT-03", "FE_HOOK_CONDITIONAL",
                    f"Hook {hook} 位于条件/循环块内", 9.0, match.group(0)[:160],
                )
            )

    for match in re.finditer(r"\.map\s*\(\s*\(\s*\w+\s*,\s*(\w+)\s*\)\s*=>", text):
        index_name = match.group(1)
        tail = text[match.end() : match.end() + 1200]
        if re.search(rf"key\s*=\s*\{{\s*{re.escape(index_name)}\s*\}}", tail):
            findings.append(
                _finding(
                    path, _line_of(text, match.group(0)), "FE-REACT-04", "FE_HOOK_KEY",
                    f"JSX key 使用数组下标 {index_name}", 8.0, match.group(0)[:120],
                )
            )
    return findings


def _review_vue(path: str, text: str) -> list[ProbeFinding]:
    findings: list[ProbeFinding] = []
    for match in re.finditer(r"const\s*\{[^}]+\}\s*=\s*(reactive\s*\(|defineProps\s*\()", text):
        tail = text[match.end() : match.end() + 160]
        if "toRefs" not in tail and "toRef" not in tail:
            findings.append(
                _finding(
                    path, _line_of(text, match.group(0)), "FE-VUE-01", "FE_VUE_REACTIVITY",
                    "reactive/defineProps 解构未使用 toRefs/toRef", 8.2, match.group(0)[:140],
                )
            )
    for match in re.finditer(r"\b(?:onMounted|watch)\s*\(([\s\S]{0,800}?)\)\s*[,;]", text):
        body = match.group(1)
        if ("setInterval" in body or "addEventListener" in body) and not (
            "onUnmounted" in text or "onScopeDispose" in text
        ):
            findings.append(
                _finding(
                    path, _line_of(text, match.group(0)), "FE-VUE-02", "FE_VUE_CLEANUP",
                    "onMounted/watch 注册资源但未在卸载时清理", 8.2, match.group(0)[:160],
                )
            )
    return findings


#: WAI-ARIA 1.2 合法 role 全量集合（V8.1：避免把合法 role 判成“非法”）。
_ARIA_ROLES: frozenset[str] = frozenset(
    {
        "alert", "alertdialog", "application", "article", "banner", "blockquote",
        "button", "caption", "cell", "checkbox", "code", "columnheader", "combobox",
        "complementary", "contentinfo", "definition", "deletion", "dialog", "directory",
        "document", "emphasis", "feed", "figure", "form", "generic", "grid", "gridcell",
        "group", "heading", "img", "insertion", "link", "list", "listbox", "listitem",
        "log", "main", "marquee", "math", "menu", "menubar", "menuitem", "menuitemcheckbox",
        "menuitemradio", "meter", "navigation", "none", "note", "option", "paragraph",
        "presentation", "progressbar", "radio", "radiogroup", "region", "row", "rowgroup",
        "rowheader", "scrollbar", "search", "searchbox", "separator", "slider", "spinbutton",
        "status", "strong", "subscript", "superscript", "switch", "tab", "table", "tablist",
        "tabpanel", "term", "textbox", "time", "timer", "toolbar", "tooltip", "tree",
        "treegrid", "treeitem",
    }
)


def _iter_jsx_tags(text: str) -> Iterable[tuple[str, str, int, int]]:
    """扫描 JSX/HTML 开标签，产出 ``(tag, attrs, start, inner_start)``。

    关键点：属性区必须在**花括号深度为 0** 时才收尾，否则 ``onClick={() => {}}``
    里的 ``=>`` 会把标签提前截断，导致 role/键盘属性“看起来缺失”（V8.1 修复）。
    """
    length = len(text)
    index = 0
    while index < length:
        if text[index] != "<":
            index += 1
            continue
        match = re.match(r"<\s*([A-Za-z][\w.-]*)", text[index:])
        if not match:
            index += 1
            continue
        tag = match.group(1)
        cursor = index + match.end()
        depth = 0
        quote = ""
        while cursor < length:
            char = text[cursor]
            if quote:
                if char == quote:
                    quote = ""
            elif char in "\"'`":
                quote = char
            elif char == "{":
                depth += 1
            elif char == "}":
                depth = max(0, depth - 1)
            elif char == ">" and depth == 0:
                break
            cursor += 1
        if cursor >= length:
            break
        yield tag, text[index + match.end() : cursor], index, cursor + 1
        index = cursor + 1


def _inner_text(text: str, start: int, tag: str) -> str:
    """取开标签到对应闭标签之间的纯文本（用于判断 button 是否有可访问名称）。"""
    closing = text.find(f"</{tag}", start)
    segment = text[start : closing if closing >= 0 else start + 200]
    return re.sub(r"<[^>]*>", "", segment)


def _review_a11y(path: str, text: str) -> list[ProbeFinding]:
    findings: list[ProbeFinding] = []
    tags = list(_iter_jsx_tags(text))
    # 表单控件的 label 关联：`<label for="id">` 的 id 集合。
    label_for: set[str] = set()
    for tag, attrs, _start, _inner in tags:
        if tag.lower() != "label":
            continue
        match = re.search(r"\b(?:htmlFor|for)\s*=\s*[\"']([^\"']+)[\"']", attrs)
        if match:
            label_for.add(match.group(1))

    for tag, attrs, start, inner_start in tags:
        lowered = tag.lower()
        line = text.count("\n", 0, start) + 1

        if lowered in {"div", "span"} and ("onClick=" in attrs or "@click=" in attrs):
            has_role = bool(re.search(r"\brole\s*=", attrs))
            has_keyboard = bool(re.search(r"\bonKeyDown\b|\bonKeyUp\b|@keydown", attrs))
            if not has_role or not has_keyboard:
                findings.append(
                    _finding(
                        path, line, "FE-A11Y-01", "FE_A11Y",
                        f"非语义 <{tag}> 交互元素缺少 role 或键盘导航", 8.0,
                        text[start : start + 160],
                    )
                )

        if lowered in {"button", "input", "select", "textarea"}:
            labelled = bool(re.search(r"aria-label|aria-labelledby", attrs))
            control_id = re.search(r"\bid\s*=\s*[\"']([^\"']+)[\"']", attrs)
            associated = bool(control_id and control_id.group(1) in label_for)
            if lowered == "button":
                if not labelled and not associated and not _inner_text(text, inner_start, tag).strip():
                    findings.append(
                        _finding(
                            path, line, "FE-A11Y-02", "FE_A11Y",
                            "<button> 缺少可访问名称", 8.0, text[start : start + 160],
                        )
                    )
            elif not labelled and not associated:
                findings.append(
                    _finding(
                        path, line, "FE-A11Y-02", "FE_A11Y",
                        f"<{tag}> 缺少关联 label 或 aria-label", 8.0, text[start : start + 160],
                    )
                )

        interactive = lowered in {"button", "input", "select", "textarea", "a"} or (
            "onClick=" in attrs or "@click=" in attrs
        )
        if interactive and re.search(r"aria-hidden\s*=\s*[\"']true[\"']", attrs):
            findings.append(
                _finding(
                    path, line, "FE-A11Y-03", "FE_A11Y",
                    "交互控件设置 aria-hidden=true", 8.0, text[start : start + 160],
                )
            )
        role = re.search(r"\brole\s*=\s*(?:[\"']([^\"']+)[\"']|\{\s*[\"']([^\"']+)[\"']\s*\})", attrs)
        if role:
            value = role.group(1) or role.group(2) or ""
            if value and value not in _ARIA_ROLES:
                findings.append(
                    _finding(
                        path, line, "FE-A11Y-03", "FE_A11Y",
                        f"非法 ARIA role={value}", 8.0, text[start : start + 160],
                    )
                )
        tabindex = re.search(r"\btabIndex\s*=\s*\{?\s*([1-9]\d*)\s*\}?", attrs)
        if tabindex:
            findings.append(
                _finding(
                    path, line, "FE-A11Y-03", "FE_A11Y",
                    "正数 tabIndex 破坏自然 Tab 顺序", 8.0, text[start : start + 160],
                )
            )

        if lowered == "img" and not re.search(r"\balt\s*=", attrs):
            findings.append(
                _finding(
                    path, line, "FE-A11Y-P3", "FE_A11Y_INFO",
                    "装饰性/内容图片缺少 alt 属性（展示层提示）", 3.5, text[start : start + 160],
                )
            )

    headings = [int(tag[1]) for tag, _attrs, _s, _i in tags if re.fullmatch(r"h[1-6]", tag.lower())]
    if any(b - a > 1 for a, b in zip(headings, headings[1:])):
        findings.append(
            _finding(
                path, 1, "FE-A11Y-P3", "FE_A11Y_INFO",
                "标题层级跳跃（展示层提示）", 3.5, str(headings[:12]),
            )
        )
    return findings


def _review_ts_safety(path: str, text: str) -> list[ProbeFinding]:
    findings: list[ProbeFinding] = []
    any_hits = list(re.finditer(r":\s*any\b|\bas\s+any\b|<\s*any\s*>", text))
    if len(any_hits) >= 2:
        findings.append(
            _finding(
                path, _line_of(text, any_hits[0].group(0)), "FE-TS-01", "FE_TS_SAFETY",
                f"TypeScript any 滥用（{len(any_hits)} 处）", 5.5, any_hits[0].group(0)[:120],
            )
        )
    for match in re.finditer(r"\bas\s+unknown\s+as\s+[A-Za-z_]\w*", text):
        findings.append(
            _finding(
                path, _line_of(text, match.group(0)), "FE-TS-02", "FE_TS_SAFETY",
                "危险双重断言 as unknown as T", 7.5, match.group(0)[:120],
            )
        )
    return findings


def review_frontend(path: str, text: str) -> list[ProbeFinding]:
    """对单个 .tsx/.vue/.ts/.js 文件运行前端审查器（规则按文件类型隔离）。"""
    lowered = path.lower()
    findings: list[ProbeFinding] = []
    if lowered.endswith((".tsx", ".jsx", ".js", ".ts")):
        findings += _review_react(path, text)
    if lowered.endswith((".vue", ".ts", ".js")):
        findings += _review_vue(path, text)
    findings += _review_a11y(path, text)
    if lowered.endswith((".ts", ".tsx")):
        findings += _review_ts_safety(path, text)
    return findings


__all__ = ["REVIEW_DOMAIN", "review_frontend"]
