"""M-1：TOTP 算法与 MFA 服务回归（RFC 6238 向量）。"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

from core.errors import AuthInvalidError, AuthLockedError
from core.security.totp import MfaService, totp_code, verify_totp

# RFC 6238 附录 B 的 SHA1 密钥（ASCII "12345678901234567890"）。
RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (59, "287082"),
        (1111111109, "081804"),
        (1111111111, "050471"),
        (1234567890, "005924"),
        (2000000000, "279037"),
    ],
)
def test_rfc6238_vectors(moment: int, expected: str) -> None:
    assert totp_code(RFC_SECRET, at_time=moment) == expected


def test_verify_totp_accepts_window_and_rejects_garbage() -> None:
    moment = 1_700_000_000
    code = totp_code(RFC_SECRET, at_time=moment)
    assert verify_totp(RFC_SECRET, code, at_time=moment)
    assert verify_totp(RFC_SECRET, code, at_time=moment + 30)
    assert not verify_totp(RFC_SECRET, code, at_time=moment + 300)
    assert not verify_totp(RFC_SECRET, "abcdef", at_time=moment)


class FakeMfaRepository:
    def __init__(self) -> None:
        self.user: dict[str, Any] = {
            "user_id": "u1",
            "mfa_enabled": False,
            "mfa_secret_cipher": None,
            "mfa_recovery_hashes": [],
            "mfa_failed_attempts": 0,
            "mfa_locked_until": None,
        }

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        return self.user if user_id == "u1" else None

    def set_mfa_secret(self, user_id: str, cipher: str) -> None:
        self.user.update(mfa_secret_cipher=cipher, mfa_enabled=False)

    def enable_mfa(self, user_id: str, recovery_json: str) -> None:
        import json

        self.user.update(
            mfa_enabled=True, mfa_recovery_hashes=json.loads(recovery_json)
        )

    def disable_mfa(self, user_id: str) -> None:
        self.user.update(
            mfa_enabled=False, mfa_secret_cipher=None, mfa_recovery_hashes=[]
        )

    def record_mfa_failure(self, user_id: str, attempts: int, locked_until: Any) -> None:
        self.user.update(mfa_failed_attempts=attempts, mfa_locked_until=locked_until)

    def reset_mfa_failures(self, user_id: str) -> None:
        self.user.update(mfa_failed_attempts=0, mfa_locked_until=None)

    def consume_recovery_code(self, user_id: str, code_hash: str) -> None:
        self.user["mfa_recovery_hashes"] = [
            item
            for item in self.user["mfa_recovery_hashes"]
            if str(item) != str(code_hash)
        ]


class _Settings:
    secret_master_key = SecretStr("mfa-test-master-key-0123456789")


def test_enroll_confirm_verify_and_disable() -> None:
    repo = FakeMfaRepository()
    service = MfaService(repo, _Settings())
    enrolled = service.enroll("u1", "u1")
    assert enrolled["secret"]
    assert enrolled["otpauth_uri"].startswith("otpauth://totp/")
    assert repo.user["mfa_enabled"] is False

    code = totp_code(enrolled["secret"])
    recovery = service.confirm("u1", code)
    assert len(recovery) == 10
    assert repo.user["mfa_enabled"] is True

    service.verify("u1", totp_code(enrolled["secret"]))
    service.verify("u1", recovery[0])
    assert recovery[0] is not None
    # 恢复码一次性：同一个码第二次必须失败。
    with pytest.raises(AuthInvalidError):
        service.verify("u1", recovery[0])

    service.disable("u1")
    assert repo.user["mfa_enabled"] is False


def test_mfa_locks_after_five_failures() -> None:
    repo = FakeMfaRepository()
    service = MfaService(repo, _Settings())
    enrolled = service.enroll("u1", "u1")
    service.confirm("u1", totp_code(enrolled["secret"]))
    for _ in range(4):
        with pytest.raises(AuthInvalidError):
            service.verify("u1", "000000")
    with pytest.raises(AuthLockedError):
        service.verify("u1", "000000")
    with pytest.raises(AuthLockedError):
        service.verify("u1", totp_code(enrolled["secret"]))
