"""V8-03C：基于构建 stats 增量的 Bundle 体积门禁（无噪音）。

明确不实现"缺失 useMemo/useCallback 就告警"这类风格层规则；只有实际构建
stats 显示 chunk/总量增量超过阈值时才生成量化发现。
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

from core.plugins.contracts import ProbeFinding, standard_metadata

REVIEW_DOMAIN = "frontend"
_ANTIPATTERNS: tuple[tuple[str, str], ...] = (
    (r"import\s+_\s+from\s+['\"]lodash['\"]", "全量导入 lodash"),
    (r"import\s+moment\s+from\s+['\"]moment['\"]", "全量导入 moment"),
    (r"import\s+\*\s+as\s+\w+\s+from\s+['\"][^'\"]*icons", "图标库命名空间全量导入"),
)


def load_stats(stats: Mapping[str, Any] | str | Path) -> dict[str, int]:
    """读取 Vite/Webpack/Rollup JSON stats，归一化为 ``{chunk: bytes}``。"""
    if isinstance(stats, (str, Path)):
        payload = json.loads(Path(stats).read_text(encoding="utf-8"))
    else:
        payload = dict(stats)
    if not isinstance(payload, dict):
        return {}
    result: dict[str, int] = {}
    for key, value in payload.items():
        if key in {"chunks", "assets", "assetsByChunkName"} and isinstance(value, list):
            for item in value:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or item.get("id") or "unknown")
                size = item.get("size") or item.get("bytes") or 0
                try:
                    result[name] = int(size)
                except (TypeError, ValueError):
                    continue
        elif isinstance(value, (int, float)):
            result[str(key)] = int(value)
    return result


def _finding(
    path: str,
    rule_id: str,
    category: str,
    title: str,
    cvss: float,
    evidence: str,
    *,
    routes: Iterable[str] = (),
) -> ProbeFinding:
    cwe_ids, owasp, hint = standard_metadata(category)
    # V8.1：finding_id 必须跨进程确定（内置 hash() 受 PYTHONHASHSEED 影响），
    # 否则同一输入两次运行指纹不同，重放/基线去重全部失效。
    digest = hashlib.sha256(f"{rule_id}|{path}|{evidence}".encode("utf-8")).hexdigest()[:12]
    return ProbeFinding(
        finding_id=f"{rule_id}-{digest}",
        asset_id="frontend",
        domain=REVIEW_DOMAIN,
        category=category,
        rule_id=rule_id,
        title=title,
        evidence=evidence[:200],
        base_cvss=cvss,
        location=f"file://{path}#L1",
        tags=("frontend", "bundle", *routes),
        cwe_ids=cwe_ids,
        owasp_category=owasp,
        remediation_hint=hint,
    )


def evaluate_bundle_budget(
    base_stats: Mapping[str, Any] | str | Path,
    head_stats: Mapping[str, Any] | str | Path,
    *,
    chunk_delta_kb: float = 50.0,
    total_delta_kb: float = 100.0,
    route_map: Mapping[str, str] | None = None,
    sources: Mapping[str, str] | None = None,
) -> list[ProbeFinding]:
    """对比 base/head 构建产物；未超阈值时返回空列表（零噪音）。"""
    base, head = load_stats(base_stats), load_stats(head_stats)
    deltas: dict[str, int] = {}
    for name, size in head.items():
        deltas[name] = size - base.get(name, 0)
    total_delta = sum(deltas.values())
    findings: list[ProbeFinding] = []
    routes_map = dict(route_map or {})
    grouped_routes = sorted({routes_map[name] for name, delta in deltas.items() if delta > 0 and name in routes_map})

    over_limit = {
        name: delta
        for name, delta in deltas.items()
        if delta / 1024.0 > chunk_delta_kb
    }
    if over_limit or total_delta / 1024.0 > total_delta_kb:
        evidence = "; ".join(
            f"{name}+{delta / 1024.0:.1f}KB" for name, delta in sorted(over_limit.items(), key=lambda item: -item[1])
        ) or f"total+{total_delta / 1024.0:.1f}KB"
        findings.append(
            _finding(
                "build/stats.json",
                "FE-BUNDLE-01",
                "BUNDLE_BLOAT",
                f"Bundle 增量超阈值（总计 +{total_delta / 1024.0:.1f} KB）",
                5.8,
                evidence + " routes=" + ",".join(grouped_routes),
                routes=grouped_routes,
            )
        )
        for path, text in sorted((sources or {}).items()):
            for pattern, label in _ANTIPATTERNS:
                if re.search(pattern, text):
                    route = routes_map.get(path, path)
                    findings.append(
                        _finding(
                            path,
                            "FE-BUNDLE-02",
                            "BUNDLE_BLOAT",
                            f"高置信膨胀反模式：{label}",
                            5.5,
                            f"{label}; route={route}; total_delta={total_delta / 1024.0:.1f}KB",
                            routes=[route],
                        )
                    )
    return findings


__all__ = ["evaluate_bundle_budget", "load_stats", "REVIEW_DOMAIN"]
