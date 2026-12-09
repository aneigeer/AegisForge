"""V8-02D：多语言 SAST（tree-sitter 可选增强 + 纯标准库回退）。

核心零依赖：未安装 ``aegisforge[sast]`` 时使用确定性词法/结构化规则，
``analyzer_backend`` 明确标注 ``stdlib_fallback``；安装 tree-sitter 及对应
语言语法包时走 AST 辅助路径（语法有效性与函数边界），检测规则仍只有一份。
"""

from __future__ import annotations

import re
from typing import Any, Callable, Mapping

from core.plugins.contracts import DOMAIN_APPSEC, ProbeFinding, standard_metadata

_SUPPORTED = ("typescript", "tsx", "javascript", "go", "java")
#: Go / Java 的资源获取点（无 defer / try-with-resources / close 即视为泄漏）。
_RESOURCE_PATTERNS: dict[str, re.Pattern[str]] = {
    "go": re.compile(r"\b(?:os\.Open|os\.Create|sql\.Open|http\.Get|net\.Dial)\s*\("),
    "java": re.compile(
        r"new\s+(?:FileInputStream|FileOutputStream|BufferedReader|FileReader|Socket)\s*\("
    ),
}
_RESOURCE_GUARD: dict[str, re.Pattern[str]] = {
    "go": re.compile(r"\bdefer\b|\.Close\s*\("),
    "java": re.compile(r"\btry\s*\(|\.close\s*\("),
}
_GRAMMAR_MODULES: dict[str, str] = {
    "typescript": "tree_sitter_typescript",
    "tsx": "tree_sitter_typescript",
    "javascript": "tree_sitter_javascript",
    "go": "tree_sitter_go",
    "java": "tree_sitter_java",
}
#: 语言构造器名称（tree-sitter 0.23+ 的语法包暴露 ``language_<lang>()``）。
_LANGUAGE_FN: dict[str, str] = {
    "typescript": "language_typescript",
    "tsx": "language_tsx",
    "javascript": "language_javascript",
    "go": "language_go",
    "java": "language_java",
}

_RULES: tuple[tuple[str, re.Pattern[str], str, str, float], ...] = (
    (
        "SQL_INJECTION",
        re.compile(
            r"(?:SELECT|INSERT|UPDATE|DELETE).{0,120}(?:\$\{|`\s*\+|\+\s*[\"'`]|\.format\s*\()",
            re.IGNORECASE,
        ),
        "MULTI-SQLI-01",
        "多语言 SQL 字符串拼接外部输入",
        9.1,
    ),
    (
        "COMMAND_INJECTION",
        re.compile(
            r"(?:exec\(|execCommand\(|exec\.Command\(|os\.Exec\(|Runtime\.getRuntime\(\)\.exec\()",
            re.IGNORECASE,
        ),
        "MULTI-CMDI-01",
        "外部输入进入命令执行接口",
        9.3,
    ),
    (
        "XSS",
        re.compile(r"(?:dangerouslySetInnerHTML|innerHTML\s*=|document\.write\s*\()", re.IGNORECASE),
        "MULTI-XSS-01",
        "未净化数据写入 DOM/HTML",
        7.2,
    ),
    (
        "DESERIALIZATION",
        re.compile(r"(?:eval\s*\(|new\s+Function\s*\(|ObjectInputStream\s*\()", re.IGNORECASE),
        "MULTI-DESER-01",
        "不安全动态执行/反序列化",
        8.8,
    ),
)


def _language_for(path: str) -> str | None:
    lowered = str(path).lower()
    if lowered.endswith(".tsx"):
        return "tsx"
    if lowered.endswith((".ts", ".js", ".jsx")):
        return "typescript"
    if lowered.endswith(".go"):
        return "go"
    if lowered.endswith(".java"):
        return "java"
    return None


def _finding(
    path: str,
    line: int,
    category: str,
    rule_id: str,
    title: str,
    cvss: float,
    evidence: str,
    backend: str,
) -> ProbeFinding:
    cwe_ids, owasp, hint = standard_metadata(category)
    return ProbeFinding(
        finding_id=f"MULTI-{rule_id}-{Path(path).name}-{line}",
        asset_id="multilang",
        domain=DOMAIN_APPSEC,
        category=category,
        rule_id=rule_id,
        title=f"{path}:{line} {title}",
        evidence=evidence[:200],
        base_cvss=cvss,
        location=f"file://{path}#L{line}",
        tags=("multilang", backend, category.lower()),
        cwe_ids=cwe_ids,
        owasp_category=owasp,
        remediation_hint=hint,
    )


# pathlib 延迟导入仅用于显示文件名，避免顶部额外耦合。
from pathlib import Path  # noqa: E402


class MultiLangAnalyzer:
    """Go / TypeScript / Java 分析器；未装可选 extra 时零崩溃回退。"""

    def __init__(
        self,
        *,
        tree_sitter_modules: Mapping[str, Any] | None = None,
        force_backend: str | None = None,
    ) -> None:
        self._modules: dict[str, Any] = dict(tree_sitter_modules or {})
        if tree_sitter_modules is None:
            for language, module_name in _GRAMMAR_MODULES.items():
                try:
                    self._modules[language] = __import__(module_name)
                except ImportError:
                    continue
        self._force_backend = force_backend
        self._has_core = self._detect_core()
        self._parsers: dict[str, Any] = {}
        self._parser_failed: set[str] = set()

    @staticmethod
    def _detect_core() -> bool:
        try:
            __import__("tree_sitter")
            return True
        except ImportError:
            return False

    def _parser_for(self, language: str) -> Any | None:
        """真正构造 tree-sitter Parser；任何缺失/不兼容都返回 None（不抛错）。"""
        if not self._has_core:
            return None
        if language in self._parsers:
            return self._parsers[language]
        if language in self._parser_failed:
            return None
        module = self._modules.get(language)
        if module is None:
            self._parser_failed.add(language)
            return None
        try:
            from tree_sitter import Language, Parser  # type: ignore[import-not-found]

            ctor = getattr(module, _LANGUAGE_FN.get(language, ""), None)
            if ctor is None:
                ctor = getattr(module, "language", None)
            if ctor is None:
                raise AttributeError(f"{language} 语法包未暴露 language 构造器")
            grammar = ctor()
            language_obj = grammar if isinstance(grammar, Language) else Language(grammar)
            parser = Parser(language_obj)
        except Exception:  # noqa: BLE001 - 任何不兼容都回退，绝不崩溃
            self._parser_failed.add(language)
            return None
        self._parsers[language] = parser
        return parser

    @property
    def analyzer_backend(self) -> str:
        if self._force_backend:
            return self._force_backend
        if self._has_core and any(self._parser_for(name) for name in self._modules):
            return "tree_sitter"
        return "stdlib_fallback"

    def supported_languages(self) -> tuple[str, ...]:
        return _SUPPORTED

    def analyze(self, path: str, text: str) -> list[ProbeFinding]:
        language = _language_for(path)
        if language is None:
            return []
        backend = self.analyzer_backend
        findings: list[ProbeFinding] = []
        for line_no, line in enumerate(text.splitlines(), start=1):
            for category, pattern, rule_id, title, cvss in _RULES:
                if pattern.search(line):
                    findings.append(
                        _finding(path, line_no, category, rule_id, title, cvss, line.strip(), backend)
                    )
        if backend == "tree_sitter":
            # V8.1：先尝试真实 AST 解析；只有拿不到 Parser（未装/mock/版本不兼容）
            # 时才退回结构完整性启发式，绝不声称“已做 AST 分析”。
            parser = self._parser_for(language)
            if parser is not None:
                try:
                    tree = parser.parse(text.encode("utf-8"))
                    if getattr(tree.root_node, "has_error", False):
                        findings.append(
                            _finding(
                                path,
                                1,
                                "SYNTAX_INCOMPLETE",
                                "MULTI-AST-01",
                                "tree-sitter 解析发现语法错误",
                                4.0,
                                "parser reported syntax errors",
                                backend,
                            )
                        )
                except Exception:  # noqa: BLE001 - 解析异常不得中断审查
                    pass
            elif not text.strip().endswith(("}", ";")):
                findings.append(
                    _finding(
                        path,
                        1,
                        "SYNTAX_INCOMPLETE",
                        "MULTI-AST-01",
                        "tree-sitter 语法结构不完整",
                        4.0,
                        "source did not form a complete syntax unit",
                        backend,
                    )
                )

        # V8.1：Go / Java 资源泄漏（文件级保守判定：存在获取点且无 defer/try-with/close）。
        resource_pattern = _RESOURCE_PATTERNS.get(language)
        if resource_pattern is not None and resource_pattern.search(text):
            guard = _RESOURCE_GUARD[language]
            if not guard.search(text):
                first = resource_pattern.search(text)
                line_no = text.count("\n", 0, first.start()) + 1 if first else 1
                findings.append(
                    _finding(
                        path,
                        line_no,
                        "RESOURCE_LEAK",
                        "MULTI-RES-01",
                        "资源获取后未见 defer / try-with-resources / close 释放",
                        6.2,
                        first.group(0) if first else "resource acquired",
                        backend,
                    )
                )
        return findings


__all__ = ["MultiLangAnalyzer", "SUPPORTED_LANGUAGES"]
SUPPORTED_LANGUAGES = _SUPPORTED
