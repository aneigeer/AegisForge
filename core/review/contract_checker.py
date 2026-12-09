"""V8-03D：后端 OpenAPI/GraphQL 与前端请求/TS 类型的跨端契约漂移检测。

零第三方依赖：OpenAPI JSON 原生解析；YAML 使用确定性缩进子集解析器；
GraphQL SDL 与前端 fetch/axios/graphql 请求用标准库词法解析。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from core.plugins.contracts import ProbeFinding, standard_metadata

REVIEW_DOMAIN = "contract"
_METHODS = ("get", "post", "put", "patch", "delete")


def _parse_yaml_subset(text: str) -> dict[str, Any]:
    """解析 OpenAPI YAML 的映射/列表子集（不追求完整 YAML 规范）。"""
    root: dict[str, Any] = {}
    stack: list[tuple[int, Any]] = [(-1, root)]
    lines = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    for line_index, line in enumerate(lines):
        indent = len(line) - len(line.lstrip(" "))
        content = line.strip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if content.startswith("- "):
            if not isinstance(parent, list):
                continue
            item = content[2:].strip()
            if ":" in item:
                key, value = item.split(":", 1)
                parent.append({key.strip(): value.strip().strip("\"'")})
            else:
                parent.append(item.strip("\"'"))
            continue
        if ":" not in content:
            continue
        key, raw = content.split(":", 1)
        key, raw = key.strip(), raw.strip()
        if not raw:
            next_line = ""
            for candidate in lines[line_index + 1:]:
                if candidate.strip() and not candidate.lstrip().startswith("#"):
                    next_line = candidate.strip()
                    break
            child: Any = [] if next_line.startswith("- ") else {}
            if isinstance(parent, dict):
                parent[key] = child
            stack.append((indent, child))
        elif isinstance(parent, dict):
            parent[key] = raw.strip("\"'")
    return root


@dataclass(frozen=True)
class ApiSpec:
    """契约事实：路径→方法、schema→字段、GraphQL 查询操作名。"""

    paths: Mapping[str, frozenset[str]] = field(default_factory=dict)
    schemas: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    graphql_operations: frozenset[str] = frozenset()

    @classmethod
    def from_text(cls, text: str) -> "ApiSpec":
        stripped = text.strip()
        if not stripped:
            return cls()
        if stripped.startswith("{"):
            try:
                payload = json.loads(stripped)
            except json.JSONDecodeError:
                payload = _parse_yaml_subset(text)
        else:
            payload = _parse_yaml_subset(text)
        paths: dict[str, frozenset[str]] = {}
        for path, operations in (payload.get("paths") or {}).items():
            if not isinstance(operations, dict):
                continue
            paths[str(path)] = frozenset(
                method.lower() for method in operations if method.lower() in _METHODS
            )
        schemas: dict[str, Mapping[str, Any]] = {}
        components = payload.get("components") or {}
        for name, schema in (components.get("schemas") or {}).items():
            if isinstance(schema, dict):
                schemas[str(name)] = schema
        operations = set(re.findall(r"\b(?:query|mutation|subscription)\s+([A-Za-z_]\w*)", text))
        operations.update(re.findall(r"^\s*([A-Za-z_]\w*)\s*\([^)]*\)\s*:", text, re.MULTILINE))
        return cls(paths=paths, schemas=schemas, graphql_operations=frozenset(operations))


@dataclass(frozen=True)
class FrontendRequest:
    path: str
    method: str
    body_fields: tuple[str, ...]
    path_source: str
    line: int


def _extract_requests(path: str, text: str) -> list[FrontendRequest]:
    requests: list[FrontendRequest] = []
    for match in re.finditer(r"fetch\s*\(\s*['\"]([^'\"]+)['\"]([\s\S]{0,500}?)\)", text):
        path_value, rest = match.groups()
        method_match = re.search(r"method\s*:\s*['\"](\w+)['\"]", rest)
        method = (method_match.group(1) if method_match else "get").lower()
        body = re.search(r"body\s*:\s*JSON\.stringify\s*\(\s*\{([^}]*)\}", rest)
        fields = tuple(re.findall(r"([A-Za-z_]\w*)\s*:", body.group(1))) if body else ()
        requests.append(
            FrontendRequest(path_value, method, fields, path, text.count("\n", 0, match.start()) + 1)
        )
    for match in re.finditer(r"axios\.(\w+)\s*\(\s*['\"]([^'\"]+)['\"]\s*,?\s*(\{[\s\S]{0,400}?\})?\s*\)", text):
        method, path_value, body = match.groups()
        fields = tuple(re.findall(r"([A-Za-z_]\w*)\s*:", body or ""))
        requests.append(
            FrontendRequest(path_value, method.lower(), fields, path, text.count("\n", 0, match.start()) + 1)
        )
    return requests


def _extract_ts_fields(text: str) -> set[str]:
    fields: set[str] = set()
    for match in re.finditer(r"(?:interface|type)\s+[A-Za-z_]\w*\s*(?:=\s*)?\{([^}]*)\}", text):
        body = match.group(1)
        for line in body.splitlines():
            name = re.match(r"\s*([A-Za-z_]\w*)(\?)?\s*[?:]", line)
            if name and not name.group(2):
                fields.add(name.group(1))
    return fields


def _finding(
    rule_id: str,
    path: str,
    line: int,
    title: str,
    evidence: str,
    *,
    cvss: float = 8.0,
) -> ProbeFinding:
    cwe_ids, owasp, hint = standard_metadata("CONTRACT_DRIFT")
    return ProbeFinding(
        finding_id=f"CONTRACT-{rule_id}-{path.replace('/', '-')}-{line}",
        asset_id="contract",
        domain=REVIEW_DOMAIN,
        category="CONTRACT_DRIFT",
        rule_id=rule_id,
        title=f"{path}:{line} {title}",
        evidence=evidence[:200],
        base_cvss=cvss,
        location=f"file://{path}#L{line}",
        tags=("contract", "cross_end"),
        cwe_ids=cwe_ids,
        owasp_category=owasp,
        remediation_hint=hint,
    )


class ContractDriftChecker:
    """跨端契约漂移检测器（确定性、无网络、无第三方依赖）。"""

    def __init__(self, specs: Mapping[str, str] | None = None) -> None:
        self._specs = {
            path: ApiSpec.from_text(text) for path, text in sorted((specs or {}).items())
        }

    def review(self, frontend_sources: Mapping[str, str]) -> list[ProbeFinding]:
        findings: list[ProbeFinding] = []
        all_paths: dict[str, frozenset[str]] = {}
        all_schemas: dict[str, Mapping[str, Any]] = {}
        graphql_operations: set[str] = set()
        for spec in self._specs.values():
            all_paths.update(spec.paths)
            all_schemas.update(spec.schemas)
            graphql_operations.update(spec.graphql_operations)

        for path, text in sorted(frontend_sources.items()):
            for request in _extract_requests(path, text):
                # V8.1：运行时请求路径常带 query/fragment，契约匹配必须先剥离。
                clean_path = request.path.split("?", 1)[0].split("#", 1)[0]
                if clean_path in all_paths:
                    allowed = all_paths[clean_path]
                    if request.method not in allowed:
                        findings.append(
                            _finding(
                                "CONTRACT-DRIFT-02", path, request.line,
                                f"HTTP 方法不匹配：{request.method} 不在 {sorted(allowed)}",
                                f"{request.method.upper()} {request.path}",
                            )
                        )
                elif not clean_path.startswith("http"):
                    findings.append(
                        _finding(
                            "CONTRACT-DRIFT-01", path, request.line,
                            f"契约端点不存在或已变更：{request.path}",
                            f"{request.method.upper()} {request.path}",
                        )
                    )

                body_fields = set(request.body_fields)
                # V8.1：按“请求体字段命中的 Schema”收敛，而不是把所有 Schema 的
                # required/properties 取并集——后者会把无关本地类型也算成漂移。
                related = [
                    schema
                    for schema in all_schemas.values()
                    if set(schema.get("properties") or {}) & body_fields
                ]
                scoped = related or list(all_schemas.values())
                backend_required = {
                    str(name)
                    for schema in scoped
                    for name in (schema.get("required") or ())
                }
                backend_fields = {
                    str(name)
                    for schema in scoped
                    for name in (schema.get("properties") or {})
                }
                if backend_required and body_fields and backend_required - body_fields:
                    findings.append(
                        _finding(
                            "CONTRACT-DRIFT-03", path, request.line,
                            "必填请求字段前端缺失",
                            f"missing={sorted(backend_required - body_fields)}",
                        )
                    )
                if backend_fields and body_fields:
                    stale = body_fields - backend_fields
                    if stale:
                        findings.append(
                            _finding(
                                "CONTRACT-DRIFT-04", path, request.line,
                                "后端 Schema 字段重命名/可空性或类型不一致",
                                f"frontend_only={sorted(stale)}; backend_fields={sorted(backend_fields)}",
                            )
                        )
            for match in re.finditer(r"\bquery\s+([A-Za-z_]\w*)\b", text):
                if graphql_operations and match.group(1) not in graphql_operations:
                    findings.append(
                        _finding(
                            "CONTRACT-DRIFT-01", path,
                            text.count("\n", 0, match.start()) + 1,
                            f"GraphQL 操作不存在：{match.group(1)}",
                            match.group(0),
                        )
                    )
        return findings


__all__ = [
    "ApiSpec",
    "ContractDriftChecker",
    "FrontendRequest",
    "REVIEW_DOMAIN",
    "review_contracts",
]


def review_contracts(specs: Mapping[str, str], frontend_sources: Mapping[str, str]) -> list[ProbeFinding]:
    return ContractDriftChecker(specs).review(frontend_sources)
