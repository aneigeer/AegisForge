"""复杂度热点评测（只读）：找出最长、分支最多、嵌套最深的函数，作为精简重构候选。

输出：runs/complexity_report.json + 控制台 Top 榜。
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PREFIXES = ("core/", "apps/", "workers/", "adapters/")
BRANCH_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith, ast.BoolOp, ast.IfExp)


def depth(node: ast.AST, level: int = 0) -> int:
    best = level
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        best = max(best, depth(child, level + 1))
    return best


def scan() -> list[dict]:
    rows = []
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT).as_posix()
        if not rel.startswith(PREFIXES) or "__pycache__" in rel:
            continue
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                end = getattr(node, "end_lineno", node.lineno) or node.lineno
                span = max(1, end - node.lineno + 1)
                branches = sum(1 for n in ast.walk(node) if isinstance(n, BRANCH_NODES))
                rows.append({
                    "name": node.name,
                    "file": rel,
                    "lineno": node.lineno,
                    "lines": span,
                    "branches": branches,
                    "depth": depth(node),
                })
    return rows


def main() -> None:
    rows = scan()
    report = {
        "functions": len(rows),
        "top_by_lines": sorted(rows, key=lambda r: -r["lines"])[:30],
        "top_by_branches": sorted(rows, key=lambda r: -r["branches"])[:20],
        "top_by_depth": sorted(rows, key=lambda r: -r["depth"])[:20],
    }
    out = ROOT / "runs" / "complexity_report.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"functions={len(rows)}")
    for title, key in (("LONGEST", "top_by_lines"), ("MOST BRANCHES", "top_by_branches"), ("DEEPEST", "top_by_depth")):
        print(f"\n{title}:")
        for r in report[key][:12]:
            print(f"  {r['lines']:4d}L br={r['branches']:3d} d={r['depth']:2d} {r['file']}:{r['lineno']} {r['name']}")


if __name__ == "__main__":
    main()
