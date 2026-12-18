"""P4-T3：遥测专用的**二次清洗**（在 `redact_text` 之后再做结构性屏蔽）。

v9.1：统一复用 :mod:`core.redaction.rules` 的权威凭据 / PII 正则集合，避免与主脱敏
引擎产生规则漂移；同时保留遥测既有的 ``<dsn>`` / ``<key>`` / ``<sql>`` 占位符语义。

守卫范围：

- 连接串（DSN）→ ``<dsn>``；
- SQL 语句 → ``<sql>``；
- API Key（``sk-`` / ``ghp_`` / ``AKIA``）、JWT、Bearer Token、PEM 私钥（含截断头）、
  证书、密码 / Token / API Key 赋值 → ``<key>``；
- 手机号、身份证、邮箱 → 对应占位符。

这不是"再加一层正则就安全"的声明：它只是纵深防御的一层，真正的保证是
**调用方不把参数/返回值/DSN 放进标签或 span 属性**（避免路径本就不存在）。
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Match

from core.logging import redact_text

_DSN_RE = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s\"']+")
_KEY_RE = re.compile(
    r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{6,}|\bghp_[A-Za-z0-9]{10,}|\bAKIA[0-9A-Z]{12,}"
)
_SQL_RE = re.compile(
    r"\b(?:SELECT|INSERT|UPDATE|DELETE|REPLACE|ALTER|DROP|TRUNCATE)\b[^\n;]*",
    re.IGNORECASE,
)
# 截断 / 未闭合的 PEM 头（无 END 标记）也必须整段清除，防止私钥材料残留。
_PEM_HEADER_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|CERTIFICATE)-----[\s\S]*"
)


@lru_cache(maxsize=1)
def _rules_bundle() -> tuple[Any, re.Pattern[str]] | None:
    """延迟加载 core.redaction.rules（避免纯标准库导入链被 pydantic 污染）。

    在无第三方依赖的最小 -S 运行时返回 None，由调用方退回既有遥测占位符管线。
    """
    try:
        from core.redaction import rules
    except ImportError:
        return None
    # 完整 JWT 沿用 rules.JWT_RE 的三段前缀，并补齐签名段避免签名残留。
    full_jwt = re.compile(rules.JWT_RE.pattern + r"[A-Za-z0-9_\-]*")
    return rules, full_jwt


def _replace_group(match: Match[str], group_index: int, token: str) -> str:
    """保留赋值前缀（如 ``password=``），只替换捕获组里的敏感值。"""
    offset = match.start(group_index) - match.start(0)
    return match.group(0)[:offset] + token


def scrub(value: object) -> str:
    """把任意值清成"可安全放进遥测"的短字符串（幂等）。"""
    bundle = _rules_bundle()
    text = redact_text(str(value if value is not None else ""))
    if bundle is None:
        # 最小 -S 运行时（无第三方依赖）：退回既有 <dsn>/<key>/<sql> 管线。
        text = _DSN_RE.sub("<dsn>", text)
        text = _KEY_RE.sub("<key>", text)
        text = _SQL_RE.sub("<sql>", text)
        return text.replace("\n", " ").replace('"', "'").strip()

    rules, full_jwt = bundle
    # 1) DSN：先按 rules 权威连接串规则，再用通用 scheme 兜底（都保留 <dsn>）。
    text = rules.CONNECTION_STRING_RE.sub("<dsn>", text)
    text = _DSN_RE.sub("<dsn>", text)

    # 2) 密钥材料 / 证书：完整块与截断头都清除。
    text = rules.PRIVATE_KEY_RE.sub("<key>", text)
    text = rules.CERTIFICATE_RE.sub("<key>", text)
    text = _PEM_HEADER_RE.sub("<key>", text)

    # 3) Token：JWT / Bearer。
    text = full_jwt.sub("<key>", text)
    text = rules.JWT_RE.sub("<key>", text)
    text = rules.BEARER_TOKEN_RE.sub("<key>", text)

    # 4) PII：手机号、邮箱、身份证。
    text = rules.PHONE_PLAIN_RE.sub("<phone>", text)
    text = rules.PHONE_SEPARATED_RE.sub("<phone>", text)
    text = rules.EMAIL_RE.sub("<email>", text)
    text = rules.ID_CARD_RE.sub("<id>", text)

    # 5) 凭据赋值（保留键名，值统一替换为 <key>）。
    text = rules.USER_ASSIGN_RE.sub(
        lambda m: _replace_group(m, 2, "<key>"), text
    )
    text = rules.PASSWORD_ASSIGN_RE.sub(
        lambda m: _replace_group(m, 2, "<key>"), text
    )
    text = rules.TOKEN_ASSIGN_RE.sub(
        lambda m: _replace_group(m, 2, "<key>"), text
    )
    text = rules.API_KEY_ASSIGN_RE.sub(
        lambda m: _replace_group(m, 2, "<key>"), text
    )
    text = rules.AKIA_RE.sub("<key>", text)

    # 6) 既有遥测结构性占位符：sk-/ghp_ 秘钥与 SQL 整句。
    text = _KEY_RE.sub("<key>", text)
    text = _SQL_RE.sub("<sql>", text)
    return text.replace("\n", " ").replace('"', "'").strip()


__all__ = ["scrub"]
