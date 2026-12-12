"""tests/property 的 Python 3.14 风险提示（P2-02）。

已知：3.14 在 `pytest tests/property` 联合收集时可能触发
`ast.iter_child_nodes` 段错误（exit 139）。此处只提示，不改变测试结果；
CI 主力单测 job 固定 Python 3.12。
"""

from __future__ import annotations

import sys
import warnings


def pytest_configure(config) -> None:  # noqa: ANN001 - pytest hook
    if sys.version_info >= (3, 14):
        warnings.warn(
            "Python 3.14 运行 tests/property 存在解释器级崩溃风险"
            "（ast.iter_child_nodes segfault）；请改用 Python 3.12 虚拟环境，"
            "并先执行 scripts/check_python_env.py --json 自检。",
            RuntimeWarning,
            stacklevel=2,
        )