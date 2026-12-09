"""M-3：本地账号密码策略。"""

from __future__ import annotations

import pytest

from core.security.password_policy import (
    MAX_LENGTH,
    MIN_LENGTH,
    PasswordPolicyError,
    validate_password,
)


def test_strong_password_passes() -> None:
    validate_password("V7!nKp2#Qz8Lm4T", username="alice", display_name="Alice")


@pytest.mark.parametrize(
    ("password", "rule"),
    [
        ("Short1!", "MIN_LENGTH"),
        ("a" * (MAX_LENGTH + 1), "MAX_LENGTH"),
        ("alllowercase!!!", "CHAR_CLASSES"),
        ("Has Space 123!", "NO_WHITESPACE"),
        ("Password1234", "COMMON_PASSWORD"),
        ("alice!Strong9Pass", "CONTAINS_IDENTITY"),
        ("aaaaaaaaaaaa", "REPEATED"),
        ("Qwertyuiop1!", "SEQUENCE"),
    ],
)
def test_weak_passwords_are_rejected(password: str, rule: str) -> None:
    with pytest.raises(PasswordPolicyError) as excinfo:
        validate_password(password, username="alice", display_name="Alice")
    assert excinfo.value.details["rule"] == rule


def test_policy_does_not_echo_password() -> None:
    secret = "alice!Strong9Pass"
    with pytest.raises(PasswordPolicyError) as excinfo:
        validate_password(secret, username="alice")
    assert secret not in str(excinfo.value)


def test_min_length_constant_is_enforced() -> None:
    with pytest.raises(PasswordPolicyError):
        validate_password("Aa1!" + "x" * (MIN_LENGTH - 5), username="bob")
