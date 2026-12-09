"""从 requirements.lock.txt 生成 CycloneDX 1.5 SBOM（M-6）。

不依赖第三方库：CI 可用 `cyclonedx-py`，但本地/离线环境必须也能产出交付物。
CVE 比对由 CI 的 `pip-audit` 完成；本脚本只负责组件清单（名称/版本/purl）。
"""

from __future__ import annotations

import argparse
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_LINE = re.compile(r"^([A-Za-z0-9_.\-]+)==([^\s;]+)")


def parse_lock(path: Path) -> list[dict[str, str]]:
    components: list[dict[str, str]] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        match = _LINE.match(text)
        if not match:
            continue
        name, version = match.group(1), match.group(2)
        components.append(
            {
                "type": "library",
                "name": name,
                "version": version,
                "purl": f"pkg:pypi/{name}@{version}",
            }
        )
    return sorted(components, key=lambda item: item["name"].lower())


def build_bom(components: list[dict[str, str]], *, version: str = "0.1.0") -> dict:
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "tools": [{"vendor": "DBGuardian", "name": "generate_sbom", "version": "1.0"}],
            "component": {
                "type": "application",
                "name": "aegisforge",
                "version": version,
            },
        },
        "components": components,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 CycloneDX SBOM")
    parser.add_argument("--lock", default=str(ROOT / "requirements.lock.txt"))
    parser.add_argument("--output", default=str(ROOT / "runs" / "sbom.cdx.json"))
    parser.add_argument("--version", default="0.1.0")
    args = parser.parse_args(argv)

    lock = Path(args.lock)
    if not lock.is_file():
        raise SystemExit(f"依赖锁定文件不存在：{lock}")
    components = parse_lock(lock)
    if not components:
        raise SystemExit(f"未解析到任何组件：{lock}")
    payload = build_bom(components, version=args.version)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"sbom components={len(components)} output={output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
