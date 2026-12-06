"""环境变量清洗：统一 `NO_PROXY`/`no_proxy` 中的 IPv6 回环写法。

开发机的 `NO_PROXY` 常出现 `[::1]`（带方括号的 IPv6 字面量）。标准库
`urllib.request.getproxies_environment` / `proxy_bypass` 对 `NO_PROXY` 的匹配
按 `host:port` 语义处理，`[::1]` 无法命中裸 `::1` 的回环地址，会导致本机
服务仍走代理。本模块提供纯函数在测试进程启动时把 `[::1]` 归一为 `::1`。
"""

from __future__ import annotations

_BRACKET_LOOPBACK = "[::1]"
_BARE_LOOPBACK = "::1"


def sanitize_no_proxy(value: str) -> str:
    """清洗 `NO_PROXY` 值：剔除 `[::1]` 并以裸 `::1` 补齐，保证幂等。

    - 按逗号切分，逐项 trim，丢弃空项与 `[::1]`；
    - 原值含 `[::1]` 且不含独立的 `::1` 项时，在末尾追加 `::1`；
    - 其余项保持原顺序；空值返回空串；不抛异常。
    """
    if not value:
        return ""

    items = [item.strip() for item in value.split(",")]
    has_bracket_loopback = any(item == _BRACKET_LOOPBACK for item in items)
    has_bare_loopback = any(item == _BARE_LOOPBACK for item in items)

    cleaned = [item for item in items if item and item != _BRACKET_LOOPBACK]
    if has_bracket_loopback and not has_bare_loopback:
        cleaned.append(_BARE_LOOPBACK)

    return ",".join(cleaned)