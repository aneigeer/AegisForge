"""开发者 Python 环境自检（P2-02）。

默认推荐 Python 3.12：CI 由 unit-and-config（3.13）与 unit-python-floor（3.12）
形成双版本单测覆盖，关键收口与 property 全量仍以 3.12 为基准；3.14 在 AST 收集/
属性测试上存在解释器级风险（已知 `ast.iter_child_nodes` segfault）。本脚本只提示，
不自行修改环境；`--strict` 时非推荐版本返回非零，便于发布件/CI 自检显式拦截。
"""

from __future__ import annotations

import argparse
import json
import sys

RECOMMENDED = "3.12"


def evaluate(version: tuple[int, int, int]) -> dict[str, object]:
    major, minor, micro = version
    text = f"{major}.{minor}.{micro}"
    if (major, minor) < (3, 12):
        status = "ERROR"
        message = "Python 版本低于 requires-python>=3.12，无法安装/运行本项目。"
    elif (major, minor) == (3, 12):
        status = "OK"
        message = "当前为推荐版本 Python 3.12，CI 口径一致。"
    elif (major, minor) == (3, 13):
        status = "NOTE"
        message = (
            "Python 3.13 已由 CI unit-and-config job 覆盖单测验证；"
            "关键收口与 property 全量测试仍推荐使用 3.12。"
        )
    else:
        status = "WARN"
        message = (
            "检测到 Python 3.14+：全量 tests/property 联合收集存在 "
            "ast.iter_child_nodes segfault（exit 139）风险；请改用 Python 3.12 "
            "虚拟环境（例如 `py -3.12 -m venv .venv` 或 `uv venv --python 3.12 .venv`）。"
        )
    return {
        "python_version": text,
        "recommended": RECOMMENDED,
        "status": status,
        "message": message,
        "property_tests": "at_risk" if status == "WARN" else "ok",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AegisForge 开发者 Python 环境自检")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="非推荐版本（含 3.13/3.14+）返回退出码 1，便于发布前门禁",
    )
    args = parser.parse_args(argv)
    result = evaluate(tuple(sys.version_info[:3]))  # type: ignore[arg-type]
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"Python {result['python_version']} · {result['status']}")
        print(str(result["message"]))
    if result["status"] == "ERROR":
        return 2
    if args.strict and result["status"] != "OK":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())