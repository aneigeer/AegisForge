"""启发式死代码与重复代码分析（只读，不修改任何源码）。

用途：为"删一半代码库"提供可量化的安全上限，而不是凭感觉删除。
方法：AST 静态分析 + 定义/引用计数 + 函数体指纹去重。
局限：无法识别 getattr/字符串派发/框架反射调用，结论是"疑似"上限，删除前须逐项人工确认。
"""

from __future__ import annotations

import ast
import hashlib
import json
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROD_PREFIXES = ("core/", "apps/", "workers/", "adapters/")
SKIP_NAMES = {"__init__", "__enter__", "__exit__", "__call__", "__post_init__", "main"}


def prod_files() -> list[Path]:
    out = []
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith(PROD_PREFIXES) and "__pycache__" not in rel:
            out.append(p)
    return sorted(out)


def has_framework_decorator(node: ast.AST) -> bool:
    decos = getattr(node, "decorator_list", []) or []
    for d in decos:
        text = ast.unparse(d).lower() if hasattr(ast, "unparse") else ""
        if any(k in text for k in (".get(", ".post(", ".put(", ".delete(", "route", "command", "fixture", "task", "on_event", "middleware")):
            return True
    return False


def collect_defs(tree: ast.AST, rel: str, file_lines: int) -> list[dict]:
    defs = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = node.name
            if name.startswith("__") and name.endswith("__"):
                continue
            if name in SKIP_NAMES:
                continue
            if has_framework_decorator(node):
                continue
            end = getattr(node, "end_lineno", node.lineno) or node.lineno
            span = max(1, end - node.lineno + 1)
            defs.append({
                "name": name,
                "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                "file": rel,
                "lineno": node.lineno,
                "span": span,
                "node": node,
            })
    return defs


def collect_refs(tree: ast.AST) -> tuple[set[str], set[str]]:
    names: set[str] = set()
    attrs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            attrs.add(node.attr)
        elif isinstance(node, ast.ImportFrom) and node.module:
            for a in node.names:
                if a.name != "*":
                    names.add(a.name)
    return names, attrs


def fingerprint(node: ast.AST) -> str:
    dump = ast.dump(node, include_attributes=False)
    return hashlib.sha1(dump.encode("utf-8", "ignore")).hexdigest()


def main() -> None:
    files = prod_files()
    defs: list[dict] = []
    names: set[str] = set()
    attrs: set[str] = set()
    total_prod_lines = 0
    fn_fingerprints: dict[str, list[dict]] = defaultdict(list)

    for p in files:
        rel = p.relative_to(ROOT).as_posix()
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
            tree = ast.parse(text)
        except Exception:
            continue
        total_prod_lines += text.count("\n") + 1
        local_defs = collect_defs(tree, rel, len(text.splitlines()))
        defs.extend(local_defs)
        n, a = collect_refs(tree)
        names |= n
        attrs |= a
        for d in local_defs:
            if d["kind"] == "function":
                fn_fingerprints[fingerprint(d["node"])].append({"file": rel, "name": d["name"], "lineno": d["lineno"], "span": d["span"]})

    unused = []
    for d in defs:
        used = d["name"] in names or d["name"] in attrs
        if not used:
            unused.append({k: d[k] for k in ("name", "kind", "file", "lineno", "span")})

    dup_groups = [g for g in fn_fingerprints.values() if len(g) > 1]
    dup_lines = sum((len(g) - 1) * g[0]["span"] for g in dup_groups)
    unused_lines = sum(d["span"] for d in unused)
    unused.sort(key=lambda x: -x["span"])

    report = {
        "method": "AST heuristic (defs vs Name/Attribute refs); excludes framework-decorated, dunder, main",
        "production_files": len(files),
        "production_lines": total_prod_lines,
        "definitions": len(defs),
        "unused_definitions": len(unused),
        "unused_lines_est": unused_lines,
        "unused_ratio_pct": round(unused_lines / max(1, total_prod_lines) * 100, 2),
        "duplicate_groups": len(dup_groups),
        "duplicate_redundant_lines_est": dup_lines,
        "duplicate_ratio_pct": round(dup_lines / max(1, total_prod_lines) * 100, 2),
        "safe_delete_upper_bound_lines": unused_lines + dup_lines,
        "safe_delete_upper_bound_pct": round((unused_lines + dup_lines) / max(1, total_prod_lines) * 100, 2),
        "top_unused": unused[:40],
        "top_duplicate_groups": sorted(dup_groups, key=lambda g: -g[0]["span"])[:15],
    }
    out = ROOT / "runs" / "dead_code_report.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if not k.startswith("top_")}, ensure_ascii=False, indent=2))
    print("\nTOP UNUSED:")
    for d in unused[:20]:
        print(f"  {d['span']:4d}L {d['file']}:{d['lineno']} {d['kind']} {d['name']}")
    print("\nTOP DUPLICATE:")
    for g in report["top_duplicate_groups"][:8]:
        print(f"  {g[0]['span']:4d}L x{len(g)} -> " + ", ".join(f"{x['file']}:{x['lineno']}" for x in g[:4]))


if __name__ == "__main__":
    main()
