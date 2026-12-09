"""本地账号密码策略（M-3）。

清单要求"强制密码复杂度与最小长度，禁止弱口令"。本地账号没有在线注册/改密接口，
唯一入口是 `scripts/bootstrap_auth.py`；策略必须在该入口强制执行，不能只写文档。

策略（可在不改变安全基线的前提下收紧，不得放宽）：

- 长度 12..128；
- 至少包含小写/大写/数字/符号四类中的三类；
- 不含空白字符；
- 不等于用户名（忽略大小写），不含长度 >= 3 的用户名片段；
- 不在内置弱口令表中；
- 不是单一字符重复或连续键盘序列（`123456789012`、`aaaaaaaaaaaa`）。
"""

from __future__ import annotations

import re
from typing import Any

from core.errors import DBGuardianError, ErrorCode

MIN_LENGTH = 12
MAX_LENGTH = 128
MIN_CLASSES = 3

_COMMON_PASSWORDS = frozenset(
    {
        "password",
        "password1",
        "password123",
        "password1234",
        "passw0rd",
        "p@ssw0rd",
        "123456",
        "12345678",
        "123456789",
        "1234567890",
        "qwerty",
        "qwerty123",
        "abc123",
        "admin",
        "admin123",
        "administrator",
        "letmein",
        "welcome",
        "welcome1",
        "iloveyou",
        "monkey",
        "dragon",
        "sunshine",
        "princess",
        "football",
        "baseball",
        "master",
        "shadow",
        "superman",
        "trustno1",
        "changeme",
        "change_me",
        "default",
        "root",
        "toor",
        "test1234",
        "test@1234",
        "dbguardian",
        "aegisforge",
    }
)

_SEQUENCES = (
    "0123456789",
    "9876543210",
    "abcdefghijklmnopqrstuvwxyz",
    "zyxwvutsrqponmlkjihgfedcba",
    "qwertyuiop",
    "poiuytrewq",
    "asdfghjkl",
    "lkjhgfdsa",
)


class PasswordPolicyError(DBGuardianError):
    """密码不满足本地策略；`details` 只放规则名，不回显密码。"""

    default_status_code = 400

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(ErrorCode.REQUEST_INVALID, message, details=details)


def _classes(password: str) -> int:
    return sum(
        (
            bool(re.search(r"[a-z]", password)),
            bool(re.search(r"[A-Z]", password)),
            bool(re.search(r"[0-9]", password)),
            bool(re.search(r"[^A-Za-z0-9]", password)),
        )
    )


def _has_sequence(password: str) -> bool:
    lowered = password.lower()
    return any(sequence in lowered for sequence in _SEQUENCES)


def validate_password(
    password: str,
    *,
    username: str | None = None,
    display_name: str | None = None,
) -> None:
    """校验密码；不通过抛 `PasswordPolicyError`（不返回、不回显密码）。"""
    if not isinstance(password, str):
        raise PasswordPolicyError("密码必须是字符串", details={"rule": "TYPE"})
    if len(password) < MIN_LENGTH:
        raise PasswordPolicyError(
            f"密码长度至少 {MIN_LENGTH} 位",
            details={"rule": "MIN_LENGTH", "min_length": MIN_LENGTH},
        )
    if len(password) > MAX_LENGTH:
        raise PasswordPolicyError(
            f"密码长度不得超过 {MAX_LENGTH} 位",
            details={"rule": "MAX_LENGTH", "max_length": MAX_LENGTH},
        )
    if re.search(r"\s", password):
        raise PasswordPolicyError("密码不得包含空白字符", details={"rule": "NO_WHITESPACE"})
    if len(set(password)) == 1:
        raise PasswordPolicyError("密码不得为单一字符重复", details={"rule": "REPEATED"})
    if _classes(password) < MIN_CLASSES:
        raise PasswordPolicyError(
            "密码需包含小写/大写/数字/符号中的至少三类",
            details={"rule": "CHAR_CLASSES", "min_classes": MIN_CLASSES},
        )
    lowered = password.lower()
    if lowered in _COMMON_PASSWORDS:
        raise PasswordPolicyError("密码属于常见弱口令", details={"rule": "COMMON_PASSWORD"})
    for label, value in (("username", username), ("display_name", display_name)):
        candidate = str(value or "").strip().lower()
        if len(candidate) >= 3 and candidate in lowered:
            raise PasswordPolicyError(
                "密码不得包含用户名或显示名",
                details={"rule": "CONTAINS_IDENTITY", "field": label},
            )
    if len(set(password)) == 1:
        raise PasswordPolicyError("密码不得为单一字符重复", details={"rule": "REPEATED"})
    if _has_sequence(password):
        raise PasswordPolicyError(
            "密码不得包含连续键盘/数字序列", details={"rule": "SEQUENCE"}
        )


__all__ = [
    "MAX_LENGTH",
    "MIN_CLASSES",
    "MIN_LENGTH",
    "PasswordPolicyError",
    "validate_password",
]
