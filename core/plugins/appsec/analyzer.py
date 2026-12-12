"""V7-02B/C：纯标准库多层中间表示——AST + 过程内 CFG + 跨文件污点追踪。

能力边界（零重型依赖）：

- **CFG**：函数级基本块、定义-使用链、死分支 / 早期 return / try-except 识别；
- **污点追踪**：Source（HTTP query/body/header/path/file/env）→ Sanitizer
  （参数绑定、路径规范化、allowlist、整数强转）→ Sink（SQL、命令、文件路径、
  模板、反序列化、出站 HTTP）跨函数/跨文件传播；
- **鉴权上下文**：沿路由/控制器调用链回溯装饰器与中间件（``Depends(get_principal)``、
  ``ensure_permission``、tenant 属主校验、状态机校验），抑制忽略上层鉴权导致的误报；
- **控制流漏洞轨**：IDOR 鉴权上下文增强、认证绕过、状态机跳步与并发竞态启发式。

本模块只产出结构化分析结果，不 import 目标仓库任何模块。
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #

SOURCE_HTTP_QUERY = "http_query"
SOURCE_HTTP_BODY = "http_body"
SOURCE_HTTP_HEADER = "http_header"
SOURCE_HTTP_PATH = "http_path"
SOURCE_FILE = "file"
SOURCE_ENV = "env"

SINK_TO_CATEGORY: dict[str, str] = {
    "sql_execute": "SQL_INJECTION",
    "command_execute": "COMMAND_INJECTION",
    "file_path": "PATH_TRAVERSAL",
    "template_render": "SSTI",
    "deserialize": "UNSAFE_DESERIALIZATION",
    "outbound_http": "SSRF_SINK",
}

_SANITIZER_CALLS = {
    "int",
    "float",
    "bool",
    "os.path.basename",
    "werkzeug.utils.secure_filename",
    "secure_filename",
    "html.escape",
    "shlex.quote",
    "os.path.realpath",
    "os.path.abspath",
}

_AUTH_DECORATORS = {
    "require_auth",
    "login_required",
    "jwt_required",
    "auth_required",
    "permission_required",
    "requires_permission",
    "authenticated",
}


@dataclass(frozen=True)
class BasicBlock:
    block_id: str
    start_line: int
    end_line: int
    successors: tuple[str, ...] = ()
    terminated: bool = False
    unreachable: bool = False


@dataclass(frozen=True)
class FunctionCFG:
    path: str
    function_name: str
    entry_block: str
    blocks: tuple[BasicBlock, ...]
    def_use: tuple[tuple[str, tuple[str, ...]], ...] = ()
    has_early_return: bool = False
    try_except_count: int = 0
    unreachable_blocks: tuple[str, ...] = ()

    def summary(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "function": self.function_name,
            "block_count": len(self.blocks),
            "has_early_return": self.has_early_return,
            "try_except_count": self.try_except_count,
            "unreachable_blocks": list(self.unreachable_blocks),
        }


@dataclass(frozen=True)
class TaintFinding:
    """一条 Source -> (Sanitizer) -> Sink 污点链结构化发现。"""

    category: str
    path: str
    line: int
    function: str
    source_kind: str
    sink_kind: str
    evidence: str
    sanitized: bool = False
    auth_context: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "path": self.path,
            "line": self.line,
            "function": self.function,
            "source_kind": self.source_kind,
            "sink_kind": self.sink_kind,
            "evidence": self.evidence,
            "sanitized": self.sanitized,
            "auth_context": list(self.auth_context),
        }


@dataclass(frozen=True)
class ControlFlowFinding:
    """控制流/鉴权类启发式发现。"""

    category: str
    path: str
    line: int
    function: str
    evidence: str
    auth_context: tuple[str, ...] = ()


# --------------------------------------------------------------------------- #
# AST 工具
# --------------------------------------------------------------------------- #


def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        return _dotted_name(node.func)
    return ""


def _call_name(call: ast.Call) -> str:
    return _dotted_name(call.func)


def _iter_functions(tree: ast.Module) -> Iterable[ast.FunctionDef | ast.AsyncFunctionDef]:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _function_params(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    args = list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs)
    return [arg.arg for arg in args if arg.arg not in {"self", "cls"}]


def _param_defaults(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, str]:
    """参数名 -> 默认值文本（用于识别 Depends/Security 依赖注入）。"""
    args = list(node.args.posonlyargs) + list(node.args.args)
    defaults = list(node.args.defaults)
    mapping: dict[str, str] = {}
    if defaults:
        for arg, default in zip(args[-len(defaults):], defaults):
            mapping[arg.arg] = ast.unparse(default)
    for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
        if default is not None:
            mapping[arg.arg] = ast.unparse(default)
    return mapping


def _is_route_function(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for decorator in node.decorator_list:
        name = _dotted_name(decorator.func if isinstance(decorator, ast.Call) else decorator)
        if name.split(".")[-1] in {
            "get",
            "post",
            "put",
            "delete",
            "patch",
            "route",
            "api_route",
        }:
            return True
    return False


def _is_constant_str(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _expr_has_constant_string(expr: ast.AST) -> bool:
    if _is_constant_str(expr):
        return True
    if isinstance(expr, ast.Name):
        return False
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.Add, ast.Mod)):
        return _expr_has_constant_string(expr.left) or _expr_has_constant_string(expr.right)
    return False


# --------------------------------------------------------------------------- #
# CFG 构建
# --------------------------------------------------------------------------- #


def _build_cfg(path: str, function: ast.FunctionDef | ast.AsyncFunctionDef) -> FunctionCFG:
    statements = list(function.body)
    blocks: list[BasicBlock] = []
    index = 0
    chunk: list[ast.stmt] = []
    has_early_return = any(
        isinstance(node, ast.Return)
        for stmt in statements[:-1]
        for node in ast.walk(stmt)
    ) or any(isinstance(stmt, ast.Return) for stmt in statements[:-1])
    try_except_count = sum(
        1 for node in ast.walk(function) if isinstance(node, ast.Try)
    )

    def _flush() -> None:
        nonlocal chunk, index
        if not chunk:
            return
        block_id = f"b{index}"
        index += 1
        blocks.append(
            BasicBlock(
                block_id=block_id,
                start_line=getattr(chunk[0], "lineno", 0),
                end_line=getattr(chunk[-1], "end_lineno", getattr(chunk[-1], "lineno", 0)),
                terminated=isinstance(chunk[-1], (ast.Return, ast.Raise)),
            )
        )
        chunk = []

    for stmt in statements:
        if isinstance(stmt, ast.If):
            _flush()
            block_id = f"b{index}"
            index += 1
            unreachable = isinstance(stmt.test, ast.Constant) and not bool(stmt.test.value)
            blocks.append(
                BasicBlock(
                    block_id=block_id,
                    start_line=getattr(stmt, "lineno", 0),
                    end_line=getattr(stmt, "end_lineno", getattr(stmt, "lineno", 0)),
                    unreachable=unreachable,
                )
            )
            continue
        if isinstance(stmt, ast.Try):
            _flush()
            block_id = f"b{index}"
            index += 1
            blocks.append(
                BasicBlock(
                    block_id=block_id,
                    start_line=getattr(stmt, "lineno", 0),
                    end_line=getattr(stmt, "end_lineno", getattr(stmt, "lineno", 0)),
                )
            )
            continue
        chunk.append(stmt)
        if isinstance(stmt, (ast.Return, ast.Raise)):
            _flush()

    _flush()

    resolved: list[BasicBlock] = []
    for position, block in enumerate(blocks):
        if block.terminated:
            successors: tuple[str, ...] = ()
        elif position + 1 < len(blocks):
            successors = (f"b{position + 1}",)
        else:
            successors = ()
        resolved.append(
            BasicBlock(
                block_id=block.block_id,
                start_line=block.start_line,
                end_line=block.end_line,
                successors=successors,
                terminated=block.terminated,
                unreachable=block.unreachable,
            )
        )

    # 定义-使用链：赋值目标 -> 函数体内使用的名字集合。
    defs: dict[str, set[str]] = {}
    used: set[str] = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            used.add(node.id)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            defs.setdefault(node.id, set())
    for name in defs:
        defs[name] = {item for item in used if item != name}

    return FunctionCFG(
        path=path,
        function_name=function.name,
        entry_block="b0",
        blocks=tuple(resolved),
        def_use=tuple((name, tuple(sorted(uses))) for name, uses in sorted(defs.items())),
        has_early_return=has_early_return,
        try_except_count=try_except_count,
        unreachable_blocks=tuple(
            block.block_id for block in resolved if block.unreachable
        ),
    )


def build_function_cfgs(sources: Mapping[str, str]) -> list[FunctionCFG]:
    """为所有 .py 源码构建函数级 CFG（死分支/早期 return/try-except）。"""
    cfgs: list[FunctionCFG] = []
    for path, source in sorted(sources.items()):
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        for function in _iter_functions(tree):
            cfgs.append(_build_cfg(path, function))
    return cfgs


# --------------------------------------------------------------------------- #
# 鉴权上下文
# --------------------------------------------------------------------------- #


def _decorator_auth_context(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    contexts: set[str] = set()
    for decorator in node.decorator_list:
        text = ast.unparse(decorator)
        name = _dotted_name(decorator.func if isinstance(decorator, ast.Call) else decorator)
        if name.split(".")[-1] in _AUTH_DECORATORS:
            contexts.add("require_auth")
        if "get_principal" in text or "ensure_permission" in text:
            contexts.add("principal_dependency")
    for default in _param_defaults(node).values():
        if "Depends(" in default or "Security(" in default:
            if "get_principal" in default or "ensure_permission" in default:
                contexts.add("principal_dependency")
            else:
                contexts.add("dependency_injection")
    body_text = "\n".join(ast.unparse(stmt) for stmt in node.body)
    if "ensure_permission(" in body_text:
        contexts.add("permission_check")
    if re.search(r"tenant_id\s*(?:==|!=|\bin\b)", body_text):
        contexts.add("tenant_scope")
    if re.search(r"(?i)(ALLOWED_TRANSITIONS|allowed_status|state_machine|transition_allowed)", body_text):
        contexts.add("state_machine_check")
    if re.search(r"(?i)(with\s+.*lock|FOR\s+UPDATE|select_for_update|threading\.Lock|redis.*lock)", body_text):
        contexts.add("concurrency_guard")
    return contexts


def collect_auth_context(sources: Mapping[str, str]) -> dict[str, tuple[str, ...]]:
    """函数名 -> 鉴权/校验上下文摘要（跨文件统一索引）。"""
    contexts: dict[str, set[str]] = {}
    for path, source in sorted(sources.items()):
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        for function in _iter_functions(tree):
            found = _decorator_auth_context(function)
            if found:
                contexts.setdefault(function.name, set()).update(found)
    return {name: tuple(sorted(values)) for name, values in contexts.items()}


# --------------------------------------------------------------------------- #
# 污点分析
# --------------------------------------------------------------------------- #

_SOURCE_CALLS: tuple[tuple[str, str], ...] = (
    ("request.args", SOURCE_HTTP_QUERY),
    ("request.GET", SOURCE_HTTP_QUERY),
    ("request.query_params", SOURCE_HTTP_QUERY),
    ("request.json", SOURCE_HTTP_BODY),
    ("request.form", SOURCE_HTTP_BODY),
    ("request.data", SOURCE_HTTP_BODY),
    ("request.body", SOURCE_HTTP_BODY),
    ("request.headers", SOURCE_HTTP_HEADER),
    ("request.path_params", SOURCE_HTTP_PATH),
    ("request.view_args", SOURCE_HTTP_PATH),
    ("request.files", SOURCE_FILE),
)


def _source_kind(expr: ast.AST) -> str | None:
    """识别表达式是否为外部输入 Source。"""
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
        dotted = _dotted_name(expr.func.value)
        for prefix, kind in _SOURCE_CALLS:
            if dotted == prefix or dotted.startswith(prefix + "."):
                return kind
        if dotted in {"os", "environ"} and expr.func.attr in {"get", "getenv"}:
            return SOURCE_ENV
        if dotted == "os" and expr.func.attr == "getenv":
            return SOURCE_ENV
    if isinstance(expr, ast.Subscript):
        dotted = _dotted_name(expr.value)
        for prefix, kind in _SOURCE_CALLS:
            if dotted == prefix or dotted.startswith(prefix + "."):
                return kind
    if isinstance(expr, ast.Attribute):
        dotted = _dotted_name(expr)
        for prefix, kind in _SOURCE_CALLS:
            if dotted == prefix or dotted.startswith(prefix + "."):
                return kind
    return None


def _is_sanitizer_call(expr: ast.AST) -> bool:
    if isinstance(expr, ast.Call):
        name = _call_name(expr)
        if name in _SANITIZER_CALLS or name.split(".")[-1] in {"basename", "secure_filename", "escape", "quote"}:
            return True
    return False


def _sink_kind(call: ast.Call) -> str | None:
    name = _call_name(call)
    last = name.split(".")[-1]
    if last in {"execute", "executemany", "executescript"}:
        return "sql_execute"
    if name in {"os.system", "os.popen"}:
        return "command_execute"
    if name.startswith("subprocess."):
        for keyword in call.keywords:
            if keyword.arg == "shell" and isinstance(keyword.value, ast.Constant) and keyword.value.value is True:
                return "command_execute"
        return None
    if name == "open" or name == "Path" or last in {"read_text", "write_text", "read_bytes", "write_bytes"}:
        return "file_path"
    if last in {"render", "render_template_string", "from_string", "Template"} or name in {"jinja2.Template"}:
        return "template_render"
    if name in {"pickle.loads", "pickle.load", "yaml.load", "yaml.unsafe_load", "marshal.loads"}:
        return "deserialize"
    if name.startswith(("requests.", "httpx.", "aiohttp.")) or name == "urllib.request.urlopen":
        return "outbound_http"
    return None


def _sink_argument(expr: ast.AST) -> ast.AST | None:
    """提取 sink 的关键参数：SQL 语句 / 命令串 / 路径 / 模板 / 载荷 / URL。"""
    if isinstance(expr, ast.Call):
        name = _call_name(expr)
        last = name.split(".")[-1]
        if last in {"execute", "executemany", "executescript"}:
            return expr.args[0] if expr.args else None
        if name.startswith("subprocess.") or name in {"os.system", "os.popen"}:
            return expr.args[0] if expr.args else None
        if name == "open" or name == "Path":
            return expr.args[0] if expr.args else None
        if last in {"render", "render_template_string", "from_string"}:
            if last == "render":
                # Template(...).render(context) 的关键污点在构造参数；由调用方处理。
                return expr.func.value if isinstance(expr.func, ast.Attribute) else None
            return expr.args[0] if expr.args else None
        if name in {"pickle.loads", "yaml.load", "yaml.unsafe_load", "marshal.loads"}:
            return expr.args[0] if expr.args else None
        if name.startswith(("requests.", "httpx.", "aiohttp.")) or name == "urllib.request.urlopen":
            return expr.args[0] if expr.args else None
    return None


class _FunctionState:
    __slots__ = (
        "path",
        "name",
        "node",
        "params",
        "tainted_params",
        "local_taint",
        "sanitized_vars",
        "returns_tainted",
        "return_kind",
    )

    def __init__(self, path: str, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.path = path
        self.name = node.name
        self.node = node
        self.params = _function_params(node)
        self.tainted_params: dict[str, str] = {}
        self.local_taint: dict[str, str] = {}
        self.sanitized_vars: set[str] = set()
        self.returns_tainted = False
        self.return_kind: str = ""


def _collect_sanitized_vars(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """allowlist / 上下界校验：``if x not in ALLOWED: raise`` 视为已净化 x。"""
    sanitized: set[str] = set()
    for child in ast.walk(node):
        if not isinstance(child, ast.If):
            continue
        body_text = "\n".join(ast.unparse(stmt) for stmt in child.body)
        else_text = "\n".join(ast.unparse(stmt) for stmt in child.orelse)
        is_guard = "raise" in body_text or "return" in body_text or "raise" in else_text or "return" in else_text
        if not is_guard:
            continue
        for name_node in ast.walk(child.test):
            if isinstance(name_node, ast.Name):
                sanitized.add(name_node.id)
    return sanitized


def _assign_targets(node: ast.Assign | ast.AnnAssign) -> list[str]:
    targets = getattr(node, "targets", None) or [getattr(node, "target", None)]
    return [target.id for target in targets if isinstance(target, ast.Name)]


def _local_taint_assignments(state: _FunctionState) -> dict[str, str]:
    """单函数内的赋值传播（不含跨函数调用返回）。"""
    taint: dict[str, str] = dict(state.tainted_params)
    sanitized = _collect_sanitized_vars(state.node)
    changed = True
    rounds = 0
    while changed and rounds < 4:
        changed = False
        rounds += 1
        for child in ast.walk(state.node):
            if isinstance(child, (ast.Assign, ast.AnnAssign)):
                value = child.value
                if value is None:
                    continue
                targets = _assign_targets(child)
                if not targets:
                    continue
                direct = _source_kind(value)
                if direct is not None and not _is_sanitizer_call(value):
                    for target in targets:
                        if taint.get(target) != direct:
                            taint[target] = direct
                            changed = True
                    continue
                kind = _expr_taint_kind(value, taint)
                if kind is not None:
                    for target in targets:
                        if taint.get(target) != kind:
                            taint[target] = kind
                            changed = True
    for name in sanitized:
        taint.pop(name, None)
    return taint


def _expr_taint_kind(expr: ast.AST, taint: Mapping[str, str]) -> str | None:
    """推导表达式污点来源；返回 None 表示常量/已净化/未知。"""
    if _is_constant_str(expr) or isinstance(expr, ast.Constant):
        return None
    if _is_sanitizer_call(expr):
        return None
    direct = _source_kind(expr)
    if direct is not None:
        return direct
    if isinstance(expr, ast.Name):
        return taint.get(expr.id)
    if isinstance(expr, ast.JoinedStr):
        for part in expr.values:
            if isinstance(part, ast.FormattedValue):
                kind = _expr_taint_kind(part.value, taint)
                if kind:
                    return kind
        return None
    if isinstance(expr, ast.BinOp):
        return _expr_taint_kind(expr.left, taint) or _expr_taint_kind(expr.right, taint)
    if isinstance(expr, ast.BoolOp):
        for value in expr.values:
            kind = _expr_taint_kind(value, taint)
            if kind:
                return kind
        return None
    if isinstance(expr, ast.IfExp):
        return _expr_taint_kind(expr.body, taint) or _expr_taint_kind(expr.orelse, taint)
    if isinstance(expr, ast.Subscript):
        return _expr_taint_kind(expr.value, taint) or _expr_taint_kind(expr.slice, taint)
    if isinstance(expr, ast.Attribute):
        return _expr_taint_kind(expr.value, taint)
    if isinstance(expr, ast.Call):
        for arg in expr.args:
            kind = _expr_taint_kind(arg, taint)
            if kind:
                return kind
        for keyword in expr.keywords:
            kind = _expr_taint_kind(keyword.value, taint)
            if kind:
                return kind
        return None
    return None


def _sql_is_parameterized(
    call: ast.Call, const_names: frozenset[str] = frozenset()
) -> bool:
    """``execute(sql, params)`` 且 sql 只由常量构成 → 参数化安全。

    ``const_names`` 是该文件模块级的字符串常量名集合。SQL 里出现这些名字
    （如 ``f"SELECT * FROM {TASKS} WHERE id = %s"``，``TASKS`` 为模块常量）时，
    拼接内容不来自外部输入，属安全构造；导入名/局部变量/函数返回值一律不在此列，
    因此不会放过真正的注入面（宁可保留误报，也不放宽判定）。
    """
    if len(call.args) < 2:
        return False
    sql_expr = call.args[0]
    if isinstance(sql_expr, ast.Constant) and isinstance(sql_expr.value, str):
        return True
    if isinstance(sql_expr, (ast.JoinedStr, ast.BinOp)):
        return _sql_expr_only_constants(sql_expr, const_names)
    return False


def _sql_expr_only_constants(expr: ast.AST, const_names: frozenset[str]) -> bool:
    """拼接表达式是否只由字面量与已登记常量构成（否则视为含外部输入）。"""
    for node in ast.walk(expr):
        if isinstance(node, ast.Name):
            if node.id not in const_names:
                return False
            continue
        if isinstance(node, ast.Constant):
            if not isinstance(node.value, str):
                return False
            continue
        if isinstance(node, (ast.JoinedStr, ast.FormattedValue, ast.BinOp)):
            continue
        if isinstance(node, (ast.Add, ast.Mod, ast.Load)):
            continue
        # 下标 / 属性 / 函数调用等：无法证明是常量。
        return False
    return True


def _module_string_constants(tree: ast.Module) -> frozenset[str]:
    """收集模块级 ``NAME = "literal"`` 的常量名（不含导入名与类体内定义）。"""
    names: set[str] = set()
    for node in tree.body:
        targets: tuple[ast.expr, ...] = ()
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets, value = tuple(node.targets), node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = (node.target,), node.value
        if not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                names.add(target.id)
    return frozenset(names)


def _contains_name(expr: ast.AST) -> bool:
    return any(isinstance(node, ast.Name) for node in ast.walk(expr))


def _sink_is_sanitized(
    call: ast.Call, sink_kind: str, const_names: frozenset[str] = frozenset()
) -> bool:
    if sink_kind == "sql_execute":
        return _sql_is_parameterized(call, const_names)
    if sink_kind == "deserialize":
        name = _call_name(call)
        if name == "yaml.safe_load":
            return True
        for keyword in call.keywords:
            if keyword.arg == "Loader" and "Safe" in ast.unparse(keyword.value):
                return True
    if sink_kind == "template_render":
        # Template(<expr>) 构造参数若为常量 → 安全
        constructor = call.func.value if isinstance(call.func, ast.Attribute) and call.func.attr == "render" else call
        if isinstance(constructor, ast.Call) and constructor.args:
            return _is_constant_str(constructor.args[0])
    return False


def analyze_taint(
    sources: Mapping[str, str],
    *,
    auth_context: Mapping[str, tuple[str, ...]] | None = None,
) -> list[TaintFinding]:
    """跨文件 Source -> Sanitizer -> Sink 污点分析（固定点传播）。"""
    auth = dict(auth_context or collect_auth_context(sources))
    states: dict[str, _FunctionState] = {}
    functions_by_name: dict[str, _FunctionState] = {}
    constants_by_path: dict[str, frozenset[str]] = {}
    for path, source in sorted(sources.items()):
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        constants_by_path[path] = _module_string_constants(tree)
        for function in _iter_functions(tree):
            state = _FunctionState(path, function)
            states[f"{path}:{function.name}:{getattr(function, 'lineno', 0)}"] = state
            functions_by_name.setdefault(function.name, state)

    # 入口函数参数标记为外部输入（FastAPI/Flask 路由参数默认来自请求）。
    for state in states.values():
        if _is_route_function(state.node):
            for param in state.params:
                state.tainted_params[param] = SOURCE_HTTP_QUERY

    # 固定点：局部传播 + 跨函数实参 -> 形参传播。
    for _ in range(6):
        changed = False
        for state in states.values():
            local = _local_taint_assignments(state)
            state.local_taint = local
            if local and not state.returns_tainted:
                for child in ast.walk(state.node):
                    if isinstance(child, ast.Return) and child.value is not None:
                        kind = _expr_taint_kind(child.value, local)
                        if kind:
                            state.returns_tainted = True
                            state.return_kind = kind
                            changed = True
            for child in ast.walk(state.node):
                if not isinstance(child, ast.Call):
                    continue
                target = functions_by_name.get(_dotted_name(child.func).split(".")[-1])
                if target is None or target is state:
                    continue
                for index, arg in enumerate(child.args):
                    kind = _expr_taint_kind(arg, local)
                    if kind and index < len(target.params):
                        param = target.params[index]
                        if target.tainted_params.get(param) != kind:
                            target.tainted_params[param] = kind
                            changed = True
                for keyword in child.keywords:
                    if keyword.arg in target.params:
                        kind = _expr_taint_kind(keyword.value, local)
                        if kind and target.tainted_params.get(keyword.arg) != kind:
                            target.tainted_params[keyword.arg] = kind
                            changed = True
        if not changed:
            break

    findings: list[TaintFinding] = []
    for state in states.values():
        local = _local_taint_assignments(state)
        context = auth.get(state.name, ())
        for child in ast.walk(state.node):
            if not isinstance(child, ast.Call):
                continue
            sink_kind = _sink_kind(child)
            if sink_kind is None:
                continue
            if _sink_is_sanitized(
                child, sink_kind, constants_by_path.get(state.path, frozenset())
            ):
                continue
            argument = _sink_argument(child)
            if argument is None:
                continue
            # Template(tpl).render() 的污点在构造参数。
            if (
                sink_kind == "template_render"
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "render"
                and isinstance(child.func.value, ast.Call)
                and child.func.value.args
            ):
                argument = child.func.value.args[0]
            kind = _expr_taint_kind(argument, local)
            if kind is None:
                continue
            category = SINK_TO_CATEGORY[sink_kind]
            findings.append(
                TaintFinding(
                    category=category,
                    path=state.path,
                    line=getattr(child, "lineno", 0),
                    function=state.name,
                    source_kind=kind,
                    sink_kind=sink_kind,
                    evidence=f"{kind} -> {sink_kind}: {ast.unparse(child)[:160]}",
                    sanitized=False,
                    auth_context=context,
                )
            )
    return findings


# --------------------------------------------------------------------------- #
# 控制流漏洞轨（鉴权增强）
# --------------------------------------------------------------------------- #


def detect_control_flow_issues(
    sources: Mapping[str, str],
    auth_context: Mapping[str, tuple[str, ...]] | None = None,
) -> list[ControlFlowFinding]:
    """启发式控制流缺陷：认证绕过 / 状态机跳步 / 并发竞态。"""
    auth = dict(auth_context or collect_auth_context(sources))
    findings: list[ControlFlowFinding] = []
    for path, source in sorted(sources.items()):
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        lines = source.splitlines()
        for function in _iter_functions(tree):
            context = auth.get(function.name, ())
            body_text = "\n".join(ast.unparse(stmt) for stmt in function.body)
            # 认证绕过：admin/internal 路由且无任何鉴权上下文。
            if _is_route_function(function):
                route_text = " ".join(ast.unparse(item) for item in function.decorator_list)
                if re.search(r"(?i)(admin|internal|manage)", route_text + " " + function.name):
                    if not context:
                        findings.append(
                            ControlFlowFinding(
                                category="AUTH_BYPASS",
                                path=path,
                                line=getattr(function, "lineno", 0),
                                function=function.name,
                                evidence=f"敏感路由缺少鉴权上下文: {route_text[:120]}",
                                auth_context=context,
                            )
                        )
            # 状态机跳步：请求参数直接驱动 status 写入且无状态机校验。
            if "state_machine_check" not in context and re.search(
                r"(?i)request\.(?:args|form|json|GET|POST)[^\n]{0,80}(?:status|state)", body_text
            ):
                if re.search(r"(?i)(UPDATE\s+\w+\s+SET|\.status\s*=)", body_text):
                    findings.append(
                        ControlFlowFinding(
                            category="STATE_MACHINE_BYPASS",
                            path=path,
                            line=getattr(function, "lineno", 0),
                            function=function.name,
                            evidence="请求参数直接驱动状态字段写入且缺少状态机校验",
                            auth_context=context,
                        )
                    )
            # 并发竞态：库存式 "if x > 0" 后接 UPDATE 且无锁。
            if "concurrency_guard" not in context and re.search(
                r"(?i)if\s+[\w.]+\s*>\s*0\s*:", body_text
            ):
                if re.search(r"(?i)UPDATE\s+\w+\s+SET", body_text):
                    findings.append(
                        ControlFlowFinding(
                            category="CONCURRENCY_RACE",
                            path=path,
                            line=getattr(function, "lineno", 0),
                            function=function.name,
                            evidence="条件扣减后写入缺少 FOR UPDATE/锁保护（启发式）",
                            auth_context=context,
                        )
                    )
        del lines
    return findings


# --------------------------------------------------------------------------- #
# V8-02B：异步阻塞 / 未 await 协程 / 资源泄漏（纯标准库 AST）
# --------------------------------------------------------------------------- #

_BLOCKING_CALLS: frozenset[str] = frozenset(
    {
        "requests.get", "requests.post", "requests.put", "requests.delete", "requests.request",
        "time.sleep", "urllib.request.urlopen", "subprocess.run", "subprocess.call",
        "subprocess.Popen", "os.system", "open", "sqlite3.connect", "pymysql.connect",
        "psycopg.connect",
    }
)
_RESOURCE_CALLS: frozenset[str] = frozenset(
    {"open", "socket.socket", "threading.Lock", "threading.RLock"}
)
_RESOURCE_METHODS: frozenset[str] = frozenset({"connect", "Session", "Client", "Lock", "RLock"})


def _parent_map(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


_LOCK_NAME_HINTS: tuple[str, ...] = ("lock", "mutex", "semaphore", "guard")


def _looks_like_lock(node: ast.AST, known: frozenset[str] = frozenset()) -> bool:
    """按命名/调用形态判定“这是一个锁对象”（保守：只认常见命名与已登记锁变量）。"""
    if isinstance(node, ast.Call):
        return _dotted_name(node.func).split(".")[-1] in {
            "Lock", "RLock", "Semaphore", "BoundedSemaphore",
        }
    if isinstance(node, (ast.Name, ast.Attribute)):
        dotted = _dotted_name(node)
        if dotted in known:
            return True
        return dotted.split(".")[-1].lower().endswith(_LOCK_NAME_HINTS)
    return False


def _has_lock_guard(body_text: str) -> bool:
    """函数体内是否出现锁保护（with lock / acquire() / 显式 Lock 使用）。"""
    if re.search(r"\b(?:acquire|__enter__)\s*\(", body_text):
        return True
    return bool(re.search(r"\bwith\s+(?:self\.)?[A-Za-z_]\w*(?:lock|mutex|semaphore|guard)\b", body_text, re.IGNORECASE))


def _nested_lock_orders(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    known: frozenset[str] = frozenset(),
) -> list[tuple[str, str, int]]:
    """提取嵌套锁的获取顺序 ``(外层, 内层, 行号)``；支持 ``with a, b:`` 与多层 with。"""
    orders: list[tuple[str, str, int]] = []

    def _walk(stmt_list: list[ast.stmt], stack: list[str]) -> None:
        for stmt in stmt_list:
            if isinstance(stmt, (ast.With, ast.AsyncWith)):
                names = [
                    _dotted_name(item.context_expr)
                    for item in stmt.items
                    if _looks_like_lock(item.context_expr, known)
                ]
                current = stack + names
                for outer, inner in zip(current, current[1:]):
                    orders.append((outer, inner, getattr(stmt, "lineno", 0)))
                _walk(stmt.body, current)
            else:
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, (ast.With, ast.AsyncWith)):
                        _walk([child], stack)

    _walk(list(function.body), [])
    return orders


def _within_safe_wrapper(call: ast.Call, parents: Mapping[ast.AST, ast.AST]) -> bool:
    """判断调用是否位于 to_thread / run_in_executor 的回调中。"""
    current: ast.AST = call
    for _ in range(12):
        parent = parents.get(current)
        if parent is None:
            return False
        if isinstance(parent, ast.Call) and _dotted_name(parent.func).split(".")[-1] in {
            "to_thread", "run_in_executor"
        }:
            return True
        current = parent
    return False


def _is_direct_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)


def _shared_module_names(tree: ast.AST) -> set[str]:
    """模块级赋值名 + 函数内 global 声明名（共享状态候选）。"""
    shared: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Global):
            shared.update(node.names)
        elif isinstance(node, ast.Assign):
            shared.update(
                target.id for target in node.targets if isinstance(target, ast.Name)
            )
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and isinstance(
            node.target, ast.Name
        ):
            shared.add(node.target.id)
    return shared


def _known_lock_names(tree: ast.AST) -> frozenset[str]:
    return frozenset(
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and _dotted_name(node.value.func).split(".")[-1]
        in {"Lock", "RLock", "Semaphore", "BoundedSemaphore"}
        for target in node.targets
        if isinstance(target, ast.Name)
    )


def _module_concurrency_signal(module_text: str) -> bool:
    return bool(
        re.search(
            r"^\s*(?:import|from)\s+(?:threading|asyncio|concurrent|multiprocessing)\b",
            module_text,
            re.MULTILINE,
        )
        or re.search(
            r"\b(?:ThreadPoolExecutor|Lock\s*\(|RLock\s*\(|async\s+def)\b",
            module_text,
        )
    )


def _async_blocking_io_findings(
    function: ast.AST,
    *,
    path: str,
    parents: Mapping[ast.AST, ast.AST],
) -> list[ControlFlowFinding]:
    if not isinstance(function, ast.AsyncFunctionDef):
        return []
    findings: list[ControlFlowFinding] = []
    for call in ast.walk(function):
        if not isinstance(call, ast.Call):
            continue
        name = _call_name(call)
        if name not in _BLOCKING_CALLS or _within_safe_wrapper(call, parents):
            continue
        findings.append(
            ControlFlowFinding(
                category="ASYNC_BLOCKING_IO",
                path=path,
                line=getattr(call, "lineno", getattr(function, "lineno", 0)),
                function=function.name,
                evidence=f"async def 内直接调用同步阻塞操作 {name}",
            )
        )
    return findings


def _unawaited_coroutine_findings(
    function: ast.AST,
    *,
    path: str,
    parents: Mapping[ast.AST, ast.AST],
    async_names: set[str],
    body_text: str,
) -> list[ControlFlowFinding]:
    findings: list[ControlFlowFinding] = []
    for stmt in ast.walk(function):
        if not isinstance(stmt, ast.Call):
            continue
        name = _dotted_name(stmt.func).split(".")[-1]
        if name not in async_names or isinstance(parents.get(stmt), ast.Await):
            continue
        if _is_direct_call(parents.get(stmt, stmt)):
            findings.append(
                ControlFlowFinding(
                    category="UNAWAITED_COROUTINE",
                    path=path,
                    line=getattr(stmt, "lineno", getattr(function, "lineno", 0)),
                    function=function.name,
                    evidence=f"协程 {name}() 调用未 await",
                )
            )
            continue
        assigned = ""
        parent = parents.get(stmt)
        if isinstance(parent, (ast.Assign, ast.AnnAssign)):
            targets = _assign_targets(parent)  # type: ignore[arg-type]
            assigned = targets[0] if targets else ""
        if not assigned:
            continue
        consumed = re.search(
            rf"(?:await\s+{re.escape(assigned)}|create_task\(\s*{re.escape(assigned)}|"
            rf"gather\([^)]*{re.escape(assigned)}|return\s+{re.escape(assigned)})",
            body_text,
        )
        if consumed is None:
            findings.append(
                ControlFlowFinding(
                    category="UNAWAITED_COROUTINE",
                    path=path,
                    line=getattr(stmt, "lineno", getattr(function, "lineno", 0)),
                    function=function.name,
                    evidence=f"协程 {name}() 结果 {assigned} 未被 await/调度/返回",
                )
            )
    return findings


def _resource_leak_findings(
    function: ast.AST,
    *,
    path: str,
    parents: Mapping[ast.AST, ast.AST],
) -> list[ControlFlowFinding]:
    closed_vars: set[str] = set()
    returned_vars: set[str] = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            method = _call_name(node).split(".")[-1]
            if method in {"close", "release"} and node.func and isinstance(node.func, ast.Attribute):
                closed_vars.add(_dotted_name(node.func.value))
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Name):
            returned_vars.add(node.value.id)

    findings: list[ControlFlowFinding] = []
    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        last = name.split(".")[-1]
        if name not in _RESOURCE_CALLS and last not in _RESOURCE_METHODS:
            continue
        parent = parents.get(node)
        in_context = False
        for _ in range(6):
            if isinstance(parent, (ast.With, ast.AsyncWith)):
                in_context = True
                break
            if parent is None:
                break
            parent = parents.get(parent)
        if in_context:
            continue
        # V8.1：`return open(...)` 是“把句柄交给调用方管理”的合法形态，
        # 与 `f = open(); return f` 等价，不得报资源泄漏。
        if isinstance(parents.get(node), ast.Return):
            continue
        holder = ""
        if isinstance(parents.get(node), (ast.Assign, ast.AnnAssign)):
            targets = _assign_targets(parents[node])  # type: ignore[arg-type]
            holder = targets[0] if targets else ""
        if holder in closed_vars or holder in returned_vars:
            continue
        findings.append(
            ControlFlowFinding(
                category="RESOURCE_LEAK",
                path=path,
                line=getattr(node, "lineno", getattr(function, "lineno", 0)),
                function=function.name,
                evidence=f"资源 {name} 未进入 with/async with 且未见 close()/release()",
            )
        )
    return findings


def _concurrency_race_findings(
    function: ast.AST,
    *,
    path: str,
    parents: Mapping[ast.AST, ast.AST],
    module_globals: set[str],
    concurrency_signal: bool,
    guarded: bool,
    body_text: str,
) -> list[ControlFlowFinding]:
    if not concurrency_signal or guarded:
        return []
    declared = {
        name
        for node in ast.walk(function)
        if isinstance(node, ast.Global)
        for name in node.names
    }
    findings: list[ControlFlowFinding] = []
    for node in ast.walk(function):
        if not isinstance(node, (ast.AugAssign, ast.Assign)):
            continue
        targets = [node.target] if isinstance(node, ast.AugAssign) else node.targets
        hit = [
            target.id
            for target in targets
            if isinstance(target, ast.Name)
            and target.id in declared
            and target.id in module_globals
        ]
        if not hit or _has_lock_guard(body_text):
            continue
        findings.append(
            ControlFlowFinding(
                category="CONCURRENCY_RACE",
                path=path,
                line=getattr(node, "lineno", getattr(function, "lineno", 0)),
                function=function.name,
                evidence=f"共享状态 {hit[0]} 读改写未加锁（global 声明）",
            )
        )
    return findings


def _deadlock_findings(
    lock_orders: Sequence[tuple[str, str, str, int, str]],
) -> list[ControlFlowFinding]:
    findings: list[ControlFlowFinding] = []
    seen_order: dict[tuple[str, str], tuple[str, str, int, str]] = {}
    for outer, inner, path, line, func in lock_orders:
        key = (outer, inner)
        reverse = (inner, outer)
        if reverse in seen_order:
            findings.append(
                ControlFlowFinding(
                    category="CONCURRENCY_RACE",
                    path=path,
                    line=line,
                    function=func,
                    evidence=(
                        f"锁获取顺序与 {seen_order[reverse][0]} 相反，"
                        f"存在死锁风险（{outer} -> {inner}）"
                    ),
                )
            )
            continue
        seen_order.setdefault(key, (path, inner, line, func))
    return findings


def analyze_async_resource_issues(
    sources: Mapping[str, str],
) -> list[ControlFlowFinding]:
    """V8-02B：异步阻塞、未 await 协程、资源泄漏与共享状态竞态。"""
    async_names: set[str] = set()
    for source in sources.values():
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        async_names.update(
            node.name for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
        )

    findings: list[ControlFlowFinding] = []
    lock_orders: list[tuple[str, str, str, int, str]] = []
    for path, source in sorted(sources.items()):
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        parents = _parent_map(tree)
        module_globals = _shared_module_names(tree)
        known_locks = _known_lock_names(tree)
        concurrency_signal = _module_concurrency_signal(source)

        for function in _iter_functions(tree):
            body_text = "\n".join(ast.unparse(stmt) for stmt in function.body)
            guarded = "concurrency_guard" in _decorator_auth_context(function)
            findings.extend(
                _async_blocking_io_findings(function, path=path, parents=parents)
            )
            findings.extend(
                _unawaited_coroutine_findings(
                    function,
                    path=path,
                    parents=parents,
                    async_names=async_names,
                    body_text=body_text,
                )
            )
            findings.extend(
                _resource_leak_findings(function, path=path, parents=parents)
            )
            findings.extend(
                _concurrency_race_findings(
                    function,
                    path=path,
                    parents=parents,
                    module_globals=module_globals,
                    concurrency_signal=concurrency_signal,
                    guarded=guarded,
                    body_text=body_text,
                )
            )
            for outer, inner, line in _nested_lock_orders(function, known_locks):
                lock_orders.append((outer, inner, path, line, function.name))

    findings.extend(_deadlock_findings(lock_orders))
    return findings

__all__ = [
    "BasicBlock",
    "ControlFlowFinding",
    "FunctionCFG",
    "SINK_TO_CATEGORY",
    "TaintFinding",
    "analyze_async_resource_issues",
    "analyze_taint",
    "build_function_cfgs",
    "collect_auth_context",
    "detect_control_flow_issues",
]