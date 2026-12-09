"""V7-02A：仓库攻击面测绘（ThreatModelManifest）与 CycloneDX 1.5 SBOM。

纯标准库实现（零重型依赖）：

- :func:`build_threat_model`：深度扫描前提取 FastAPI/Flask/Django 路由、RPC 端点、
  MQ 消费者、定时任务、文件上传接口；识别测试目录与不可达死代码；解析 Dockerfile
  暴露端口 / root 用户 / 特权配置；
- :func:`build_cyclonedx_sbom`：轻量化 CycloneDX 1.5 JSON（含 vulnerabilities 引用）；
- :func:`load_advisory_db`：加载外部离线 OSV/NVD 索引（``DG_ADVISORY_DB_PATH``），
  无网时回退内置种子表；
- :func:`evaluate_sca_reachability`：基于源码 import/符号引用的模块级调用可达性，
  为每个依赖写入 ``sca_reachable: bool``，压降无效 CVE 噪音。
"""

from __future__ import annotations

import ast
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

# --------------------------------------------------------------------------- #
# 入口点与威胁模型
# --------------------------------------------------------------------------- #

_HTTP_METHODS = {"get", "post", "put", "delete", "patch", "head", "options"}
_ROUTE_DECORATOR_ATTRS = _HTTP_METHODS | {"route", "api_route"}
_MQ_ATTRS = {
    "consumer",
    "consume",
    "subscribe",
    "listener",
    "on_message",
    "message_handler",
    "kafka_consumer",
    "rabbitmq_consumer",
}
_CRON_ATTRS = {
    "cron",
    "scheduled",
    "periodic_task",
    "periodic",
    "scheduler_task",
    "on_schedule",
    "shared_task",
}
_RPC_ATTRS = {"rpc", "grpc", "method", "rpc_method"}
_TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|testing|spec|__tests__)(/|$)|(^|/)test_[^/]*\.py$|(^|/)[^/]*_test\.py$|\.spec\.[jt]sx?$"
)


def is_test_path(path: str) -> bool:
    """判断相对路径是否指向测试代码（测试目录 / ``test_*.py`` / ``*_test.py`` / ``*.spec.ts``）。

    该判定同时用于两处且语义不同：
    - 威胁模型：识别并统计 ``test_files``（资产测绘完整性）；
    - AppSec 扫描输入：默认排除，避免测试夹具的假密码/规则样例刷爆 P0 告警。
    """
    return bool(_TEST_PATH_RE.search(str(path).replace("\\", "/")))


@dataclass(frozen=True)
class EntryPoint:
    """一个外部暴露入口点（路由 / RPC / MQ / 定时任务 / 上传）。"""

    kind: str
    path: str
    line: int
    name: str
    method: str = ""
    framework: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "path": self.path,
            "line": self.line,
            "name": self.name,
            "method": self.method,
            "framework": self.framework,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ThreatModelManifest:
    """结构化威胁模型清单（扫描前置产物）。"""

    asset_id: str
    entry_points: tuple[EntryPoint, ...] = ()
    test_files: tuple[str, ...] = ()
    dead_code: tuple[str, ...] = ()
    docker_exposures: tuple[dict[str, Any], ...] = ()

    def summary(self) -> dict[str, Any]:
        """瘦视图：只含计数与结构化入口，不含源码正文。"""
        by_kind: dict[str, int] = {}
        for entry in self.entry_points:
            by_kind[entry.kind] = by_kind.get(entry.kind, 0) + 1
        return {
            "asset_id": self.asset_id,
            "entry_point_count": len(self.entry_points),
            "entry_points_by_kind": by_kind,
            "test_file_count": len(self.test_files),
            "dead_code_count": len(self.dead_code),
            "docker_exposure_count": len(self.docker_exposures),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "entry_points": [entry.to_dict() for entry in self.entry_points],
            "test_files": list(self.test_files),
            "dead_code": list(self.dead_code),
            "docker_exposures": [dict(item) for item in self.docker_exposures],
        }


def _decorator_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return _decorator_name(node.func)
    return ""


def _has_upload_annotation(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for arg in (
        list(function.args.args)
        + list(function.args.kwonlyargs)
        + list(function.args.posonlyargs)
    ):
        annotation = arg.annotation
        text = ast.unparse(annotation) if annotation is not None else ""
        if "UploadFile" in text or "File(" in text:
            return True
    return False


def _extract_route(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    decorator: ast.AST,
    path: str,
) -> EntryPoint | None:
    call = decorator if isinstance(decorator, ast.Call) else None
    if call is None:
        return None
    attr = _decorator_name(call.func)
    if attr not in _ROUTE_DECORATOR_ATTRS:
        return None
    route_path = ""
    if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
        route_path = call.args[0].value
    method = attr.upper() if attr in _HTTP_METHODS else ""
    if attr == "route":
        for keyword in call.keywords:
            if keyword.arg == "methods" and isinstance(keyword.value, (ast.List, ast.Tuple)):
                values = [
                    str(item.value).upper()
                    for item in keyword.value.elts
                    if isinstance(item, ast.Constant) and isinstance(item.value, str)
                ]
                method = ",".join(values)
    framework = "fastapi" if any(
        _decorator_name(item) in {"router"} or "router" in _decorator_name(item)
        for item in getattr(decorator, "func", decorator).__dict__.values()
        if False
    ) else "flask"
    return EntryPoint(
        kind="http_route",
        path=path,
        line=getattr(function, "lineno", 0),
        name=route_path or function.name,
        method=method,
        framework=framework,
        detail=function.name,
    )


def _extract_entry_points(path: str, source: str) -> list[EntryPoint]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    entries: list[EntryPoint] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        upload = _has_upload_annotation(node)
        for decorator in node.decorator_list:
            attr = _decorator_name(decorator)
            route = _extract_route(node, decorator, path)
            if route is not None:
                entries.append(route)
                continue
            if attr in _RPC_ATTRS:
                entries.append(
                    EntryPoint(
                        kind="rpc",
                        path=path,
                        line=node.lineno,
                        name=node.name,
                        framework="rpc",
                    )
                )
            elif attr in _MQ_ATTRS:
                entries.append(
                    EntryPoint(
                        kind="mq_consumer",
                        path=path,
                        line=node.lineno,
                        name=node.name,
                        framework=attr,
                    )
                )
            elif attr in _CRON_ATTRS:
                entries.append(
                    EntryPoint(
                        kind="scheduled_job",
                        path=path,
                        line=node.lineno,
                        name=node.name,
                        framework=attr,
                    )
                )
        if upload:
            entries.append(
                EntryPoint(
                    kind="file_upload",
                    path=path,
                    line=node.lineno,
                    name=node.name,
                    framework="http",
                )
            )
    # Django urls.py：path("route/", view)——独立于函数定义扫描。
    if path.rsplit("/", 1)[-1] in {"urls.py", "routes.py"}:
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call):
                continue
            func_name = _decorator_name(call.func)
            if func_name not in {"path", "re_path", "url"}:
                continue
            if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
                view = ""
                if len(call.args) > 1:
                    view = ast.unparse(call.args[1])
                entries.append(
                    EntryPoint(
                        kind="http_route",
                        path=path,
                        line=getattr(call, "lineno", 0),
                        name=call.args[0].value,
                        method="",
                        framework="django",
                        detail=view,
                    )
                )
    return entries


def _collect_referenced_names(sources: Mapping[str, str]) -> set[str]:
    """全库引用名集合（跨文件 Name/Attribute/import/__all__）。"""
    referenced: set[str] = set()
    for source in sources.values():
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                referenced.add(node.id)
            elif isinstance(node, ast.Attribute):
                referenced.add(node.attr)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    referenced.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    referenced.add(alias.asname or alias.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Name)
                        and target.id == "__all__"
                        and isinstance(node.value, (ast.List, ast.Tuple))
                    ):
                        for elt in node.value.elts:
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                referenced.add(elt.value)
    return referenced


def _extract_dead_code(sources: Mapping[str, str], entry_functions: set[str]) -> list[str]:
    """模块级函数未被任何位置引用且非入口 → 不可达死代码。"""
    referenced = _collect_referenced_names(sources)
    dead: list[str] = []
    for path, source in sorted(sources.items()):
        if _TEST_PATH_RE.search(path):
            continue
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            name = node.name
            if name.startswith("__") or name in entry_functions:
                continue
            if name not in referenced:
                dead.append(f"{path}:{name}")
    return dead


_DOCKERFILE_RE = re.compile(r"(?i)^(dockerfile|containerfile)(\..*)?$")


def is_dockerfile(name: str) -> bool:
    return bool(_DOCKERFILE_RE.match(name))


def _parse_dockerfile(path: str, text: str) -> dict[str, Any]:
    exposed: list[str] = []
    for match in re.finditer(r"(?im)^\s*EXPOSE\s+(.+)$", text):
        exposed.extend(match.group(1).split())
    users = re.findall(r"(?im)^\s*USER\s+(\S+)", text)
    privileged = "--privileged" in text.lower()
    runs_as_root = (not users) or (users[-1].strip().lower() in {"root", "0"})
    return {
        "path": path,
        "exposed_ports": exposed,
        "runs_as_root": runs_as_root,
        "privileged": privileged,
    }


def build_threat_model(
    asset_id: str,
    sources: Mapping[str, str],
    *,
    dockerfiles: Mapping[str, str] | None = None,
) -> ThreatModelManifest:
    """在深度扫描前生成结构化威胁模型清单。"""
    entry_points: list[EntryPoint] = []
    test_files: list[str] = []
    entry_functions: set[str] = set()
    for path, source in sorted(sources.items()):
        if _TEST_PATH_RE.search(path):
            test_files.append(path)
            continue
        entries = _extract_entry_points(path, source)
        entry_points.extend(entries)
        for entry in entries:
            if entry.detail:
                entry_functions.add(entry.detail.split(".")[-1])
            entry_functions.add(entry.name)
    dead_code = _extract_dead_code(sources, entry_functions)
    exposures = [
        _parse_dockerfile(path, text)
        for path, text in sorted((dockerfiles or {}).items())
    ]
    return ThreatModelManifest(
        asset_id=asset_id,
        entry_points=tuple(entry_points),
        test_files=tuple(test_files),
        dead_code=tuple(dead_code),
        docker_exposures=tuple(exposures),
    )


# --------------------------------------------------------------------------- #
# 离线公告索引（OSV/NVD 外部文件 + 内置种子）
# --------------------------------------------------------------------------- #


def _normalize_advisory_entry(item: Mapping[str, Any]) -> tuple[str, str, str, str] | None:
    """把多种离线索引格式归一化为 ``(package, version, cve, fixed_version)``。"""
    package = item.get("package")
    ecosystem = ""
    if isinstance(package, Mapping):
        ecosystem = str(package.get("ecosystem", ""))
        package_name = str(package.get("name", ""))
    else:
        package_name = str(package or "")
    if not package_name:
        return None
    cve = str(item.get("cve") or item.get("id") or "").strip()
    if not cve:
        aliases = item.get("aliases") or []
        if isinstance(aliases, list):
            cve = next((str(alias) for alias in aliases if str(alias).startswith("CVE-")), "")
    fixed = str(item.get("fixed_version") or item.get("fixed") or "latest-safe")
    versions = item.get("versions")
    if isinstance(versions, list) and versions:
        return (package_name.lower(), str(versions[0]), cve, fixed)
    version = str(item.get("version") or "")
    if not version:
        return None
    del ecosystem
    return (package_name.lower(), version, cve, fixed)


def load_advisory_db(
    path: str | Path | None = None,
    *,
    seed: Mapping[str, Mapping[str, tuple[str, str]]] | None = None,
) -> tuple[dict[str, dict[str, tuple[str, str]]], list[str]]:
    """加载外部离线索引并合并种子表，返回 ``(index, warnings)``。

    支持格式：
    - ``{"advisories": [{"package": "requests", "version": "2.19.0", "cve": "...", "fixed_version": "..."}]}``
    - OSV 最小风格：``{"advisories": [{"package": {"name": ..., "ecosystem": "PyPI"}, "versions": [...], "id": "..."}]}``
    - 字典风格：``{"advisories": {"requests": {"2.19.0": {"cve": "...", "fixed_version": "..."}}}}``
    """
    index: dict[str, dict[str, tuple[str, str]]] = {
        name.lower(): {version: (cve, fixed) for version, (cve, fixed) in versions.items()}
        for name, versions in (seed or {}).items()
    }
    warnings: list[str] = []
    raw_path = str(path or os.environ.get("DG_ADVISORY_DB_PATH", "")).strip()
    if not raw_path:
        return index, warnings
    candidate = Path(raw_path).expanduser()
    if not candidate.is_file():
        warnings.append(f"离线公告索引不存在：{candidate.name}；回退内置种子表")
        return index, warnings
    try:
        payload = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        warnings.append(f"离线公告索引解析失败：{type(exc).__name__}；回退内置种子表")
        return index, warnings

    entries = payload.get("advisories", payload) if isinstance(payload, Mapping) else payload
    loaded = 0
    if isinstance(entries, Mapping):
        for name, versions in entries.items():
            if not isinstance(versions, Mapping):
                continue
            for version, info in versions.items():
                if isinstance(info, Mapping):
                    cve = str(info.get("cve") or info.get("id") or "").strip()
                    fixed = str(info.get("fixed_version") or "latest-safe")
                    if cve:
                        index.setdefault(str(name).lower(), {})[str(version)] = (cve, fixed)
                        loaded += 1
    elif isinstance(entries, list):
        for item in entries:
            if not isinstance(item, Mapping):
                continue
            normalized = _normalize_advisory_entry(item)
            if normalized is None:
                continue
            name, version, cve, fixed = normalized
            if cve:
                index.setdefault(name, {})[version] = (cve, fixed)
                loaded += 1
    warnings.append(f"离线公告索引已加载 {loaded} 条：{candidate.name}")
    return index, warnings


def resolve_advisory(
    name: str,
    version: str,
    index: Mapping[str, Mapping[str, tuple[str, str]]],
) -> tuple[str, str] | None:
    return index.get(name.strip().lower(), {}).get(version.strip())


# --------------------------------------------------------------------------- #
# SCA 可达性（模块级 import / 符号引用）
# --------------------------------------------------------------------------- #

_PACKAGE_IMPORT_ALIASES: dict[str, tuple[str, ...]] = {
    "pyyaml": ("yaml",),
    "python-dateutil": ("dateutil",),
    "python-dotenv": ("dotenv",),
    "beautifulsoup4": ("bs4",),
    "pillow": ("PIL",),
    "scikit-learn": ("sklearn",),
    "opencv-python": ("cv2",),
    "attrs": ("attr",),
    "protobuf": ("google",),
    "mysqlclient": ("MySQLdb",),
    "psycopg2-binary": ("psycopg2",),
    "psycopg-binary": ("psycopg",),
}


def _imported_modules(sources: Mapping[str, str]) -> set[str]:
    modules: set[str] = set()
    for source in sources.values():
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    modules.add(alias.name.split(".")[0].lower())
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module.split(".")[0].lower())
    return modules


def evaluate_sca_reachability(
    dependencies: Iterable[Mapping[str, Any]],
    sources: Mapping[str, str],
) -> list[dict[str, Any]]:
    """为每个依赖计算 ``sca_reachable``（源码是否 import/引用该包）。"""
    imported = _imported_modules(sources)
    result: list[dict[str, Any]] = []
    for dep in dependencies:
        item = dict(dep)
        name = str(item.get("name", "")).lower()
        candidates = {re.sub(r"[-_.]+", "_", name)}
        candidates.update(alias.lower() for alias in _PACKAGE_IMPORT_ALIASES.get(name, ()))
        reachable = any(
            candidate in imported or candidate.replace("_", "") in {m.replace("_", "") for m in imported}
            for candidate in candidates
        )
        item["sca_reachable"] = reachable
        result.append(item)
    return result


# --------------------------------------------------------------------------- #
# CycloneDX 1.5 SBOM
# --------------------------------------------------------------------------- #


def _purl_for(dep: Mapping[str, Any]) -> str:
    name = str(dep.get("name", "unknown"))
    version = str(dep.get("version", "0"))
    source = str(dep.get("source", ""))
    if "package.json" in source:
        return f"pkg:npm/{name}@{version}"
    return f"pkg:pypi/{name.lower()}@{version}"


def build_cyclonedx_sbom(
    asset_id: str,
    dependencies: Iterable[Mapping[str, Any]],
    *,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """生成轻量化 CycloneDX 1.5 JSON（合法 bomFormat/specVersion）。"""
    components: list[dict[str, Any]] = []
    vulnerabilities: dict[str, dict[str, Any]] = {}
    for dep in dependencies:
        name = str(dep.get("name", "unknown"))
        version = str(dep.get("version", "0"))
        purl = _purl_for(dep)
        component: dict[str, Any] = {
            "type": "library",
            "bom-ref": purl,
            "name": name,
            "version": version,
            "purl": purl,
            "properties": [
                {
                    "name": "sca_reachable",
                    "value": "true" if dep.get("sca_reachable") else "false",
                }
            ],
        }
        source = str(dep.get("source", ""))
        if source:
            component["properties"].append({"name": "declared_in", "value": source})
        components.append(component)
        cve = str(dep.get("cve", "")).strip()
        if cve:
            entry = vulnerabilities.setdefault(
                cve,
                {
                    "id": cve,
                    "source": {"name": "AegisForge-Offline-Advisories"},
                    "affects": [],
                },
            )
            entry["affects"].append({"ref": purl})
            fixed = str(dep.get("fixed_version", "latest-safe"))
            entry.setdefault("recommendation", f"upgrade {name} to >= {fixed}")

    serial = uuid.uuid5(uuid.NAMESPACE_URL, f"aegisforge:{asset_id}:sbom")
    payload: dict[str, Any] = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{serial}",
        "version": 1,
        "metadata": {
            "timestamp": generated_at or datetime.now(timezone.utc).isoformat(),
            "tools": [{"vendor": "AegisForge", "name": "attack_surface", "version": "7.0"}],
            "component": {
                "type": "application",
                "bom-ref": f"application:{asset_id}",
                "name": asset_id,
            },
        },
        "components": components,
    }
    if vulnerabilities:
        payload["vulnerabilities"] = list(vulnerabilities.values())
    return payload


# --------------------------------------------------------------------------- #
# V8-02D：跨文件调用图与变更影响半径
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ImpactRadius:
    """一个变更符号的影响半径（上游调用方 / 可达入口 / 关联契约）。"""

    changed_symbol: str
    path: str
    callers: tuple[str, ...] = ()
    entry_points: tuple[str, ...] = ()
    contracts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed_symbol": self.changed_symbol,
            "path": self.path,
            "callers": list(self.callers),
            "entry_points": list(self.entry_points),
            "contracts": list(self.contracts),
        }


def _iter_functions(tree: ast.Module) -> Iterable[ast.FunctionDef | ast.AsyncFunctionDef]:
    """CallGraphBuilder 本地函数遍历器（不依赖 appsec.analyzer 私有实现）。"""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


class CallGraphBuilder:
    """纯标准库跨文件 函数定义 -> 调用点 -> 路由/契约 反向索引。"""

    def __init__(self, sources: Mapping[str, str]) -> None:
        self._sources = dict(sources)
        self._definitions: dict[str, list[str]] = {}
        self._calls: dict[str, set[str]] = {}
        self._routes: set[str] = set()
        self._contract_refs: dict[str, set[str]] = {}
        self._build()

    def _build(self) -> None:
        for path, source in sorted(self._sources.items()):
            if path.endswith((".graphql", ".gql", ".proto", ".json", ".yaml", ".yml")):
                for symbol in re.findall(r"\b[A-Z][A-Za-z0-9_]{3,}\b", source):
                    self._contract_refs.setdefault(symbol, set()).add(path)
                continue
            if path.endswith(".py"):
                self._build_python(path, source)
            else:
                self._build_lexical(path, source)
            for entry in _extract_entry_points(path, source):
                self._routes.add(entry.detail or entry.name)

    def _build_python(self, path: str, source: str) -> None:
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            return
        for function in _iter_functions(tree):
            self._definitions.setdefault(function.name, []).append(path)
            name = function.name
            calls = self._calls.setdefault(name, set())
            for node in ast.walk(function):
                if isinstance(node, ast.Call):
                    calls.add(_decorator_name(node.func))
        for entry in _extract_entry_points(path, source):
            if entry.detail:
                self._routes.add(entry.detail.split(".")[-1])

    def _build_lexical(self, path: str, source: str) -> None:
        for match in re.finditer(r"(?:function|def)\s+([A-Za-z_]\w*)\s*\(", source):
            name = match.group(1)
            self._definitions.setdefault(name, []).append(path)
            self._calls.setdefault(name, set())
        for caller in list(self._calls):
            tail = source[max(0, source.find(caller) - 400): source.find(caller) + 1200]
            self._calls[caller].update(re.findall(r"\b([A-Za-z_]\w*)\s*\(", tail or ""))

    def impact_radius(self, changed_paths: Sequence[str]) -> tuple[ImpactRadius, ...]:
        symbols: dict[str, str] = {}
        for path in changed_paths:
            for symbol, paths in self._definitions.items():
                if path in paths:
                    symbols.setdefault(symbol, path)
        results: list[ImpactRadius] = []
        for symbol, path in sorted(symbols.items()):
            callers: set[str] = set()
            frontier = {symbol}
            for _ in range(3):
                nxt: set[str] = set()
                for caller, called in self._calls.items():
                    if called & frontier and caller not in callers:
                        callers.add(caller)
                        nxt.add(caller)
                frontier = nxt
                if not frontier:
                    break
            entry_points = tuple(
                sorted(name for name in callers | {symbol} if name in self._routes)
            )
            contracts = tuple(
                sorted({p for name in callers | {symbol} for p in self._contract_refs.get(name, set())})
            )
            results.append(
                ImpactRadius(
                    changed_symbol=symbol,
                    path=path,
                    callers=tuple(sorted(callers)),
                    entry_points=entry_points,
                    contracts=contracts,
                )
            )
        return tuple(results)


__all__ = [
    "CallGraphBuilder",
    "EntryPoint",
    "ImpactRadius",
    "ThreatModelManifest",
    "build_cyclonedx_sbom",
    "build_threat_model",
    "evaluate_sca_reachability",
    "is_dockerfile",
    "is_test_path",
    "load_advisory_db",
    "resolve_advisory",
]