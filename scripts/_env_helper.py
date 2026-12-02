"""共享的轻量 .env 加载器（CI 无 python-dotenv 时纯标准库回退）。

三个 bootstrap 脚本（bootstrap_mysql / bootstrap_auth / bootstrap_pg_lab）
统一使用本模块，消除「CI 容器未装 python-dotenv 导致 ModuleNotFoundError」
的启动失败（RC-CI-01）。

行为约定：
- 安装 python-dotenv 时委托其实现，与本地开发环境保持一致；
- 未安装时按行解析 ``KEY=VALUE``，尊重已存在的进程环境变量（不覆盖）；
- 只读取 .env 并注入 ``os.environ``，绝不打印任何键值（避免密钥泄漏）。
"""

from __future__ import annotations

import os
from pathlib import Path

try:  # pragma: no cover - 取决于环境是否安装 python-dotenv
    from dotenv import load_dotenv as _third_party_load_dotenv
except ImportError:  # pragma: no cover - CI / 最小安装环境
    _third_party_load_dotenv = None


def _load_dotenv_stdlib(
    dotenv_path: str | Path | None = None, *, override: bool = False
) -> bool:
    """纯标准库逐行解析 .env，返回是否至少注入了一个变量。"""
    path = Path(dotenv_path) if dotenv_path is not None else Path.cwd() / ".env"
    if not path.is_file():
        return False
    changed = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if override or key not in os.environ:
            os.environ[key] = value
            changed = True
    return changed


def load_dotenv(
    dotenv_path: str | Path | None = None, *, override: bool = False
) -> bool:
    """加载 .env 到 ``os.environ``；已存在的变量默认不覆盖。

    - 有 python-dotenv：委托其实现（行为与本地一致）；
    - 无 python-dotenv：纯标准库逐行解析（CI / 最小安装环境）。
    """
    if _third_party_load_dotenv is not None:
        return bool(
            _third_party_load_dotenv(dotenv_path=dotenv_path, override=override)
        )
    return _load_dotenv_stdlib(dotenv_path, override=override)


__all__ = ["load_dotenv"]
