"""TOTP MFA（M-1）：密钥加密、动态码校验、恢复码。

安全边界：

- TOTP 密钥只在 enroll 响应中出现一次，落库为 Fernet 密文（`DG_SECRET_MASTER_KEY` 派生）；
- 校验使用 `hmac.compare_digest`，窗口 ±1 步（30s），防时钟漂移；
- 恢复码只存 scrypt 哈希，使用后立即从列表移除；
- 连续 5 次失败锁定 5 分钟（持久化在 users.mfa_locked_until，跨进程有效）；
- 不实现短信/邮件通道，避免引入外部依赖与新的隐私面。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import struct
from datetime import datetime, timedelta, timezone
from typing import Any

from core.errors import (
    AuthInvalidError,
    AuthLockedError,
    ConfigError,
    SecretKeyMissingError,
)
from core.security.passwords import hash_password, verify_password

TOTP_STEP_S = 30
TOTP_DIGITS = 6
TOTP_WINDOW = 1
RECOVERY_CODE_COUNT = 10
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_S = 300
ISSUER = "DBGuardian"


def _b32encode(raw: bytes) -> str:
    return base64.b32encode(raw).decode("ascii").rstrip("=")


def _b32decode(secret: str) -> bytes:
    padded = secret.strip().upper() + "=" * (-len(secret.strip()) % 8)
    return base64.b32decode(padded)


def generate_secret() -> str:
    """160-bit 随机密钥，base32（无填充）。"""
    return _b32encode(secrets.token_bytes(20))


def totp_code(secret: str, *, at_time: float | None = None, step: int = TOTP_STEP_S) -> str:
    moment = datetime.now(timezone.utc).timestamp() if at_time is None else float(at_time)
    counter = int(moment // step)
    digest = hmac.new(
        _b32decode(secret), struct.pack(">Q", counter), hashlib.sha1
    ).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(binary % (10**TOTP_DIGITS)).zfill(TOTP_DIGITS)


def verify_totp(
    secret: str,
    code: str,
    *,
    at_time: float | None = None,
    window: int = TOTP_WINDOW,
) -> bool:
    candidate = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(candidate) != TOTP_DIGITS:
        return False
    moment = datetime.now(timezone.utc).timestamp() if at_time is None else float(at_time)
    for offset in range(-window, window + 1):
        expected = totp_code(secret, at_time=moment + offset * TOTP_STEP_S)
        if hmac.compare_digest(candidate, expected):
            return True
    return False


def provisioning_uri(secret: str, account: str) -> str:
    from urllib.parse import quote, urlencode

    label = quote(f"{ISSUER}:{account}", safe="")
    query = urlencode(
        {
            "secret": secret,
            "issuer": ISSUER,
            "algorithm": "SHA1",
            "digits": TOTP_DIGITS,
            "period": TOTP_STEP_S,
        }
    )
    return f"otpauth://totp/{label}?{query}"


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    return [
        f"{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}"
        for _ in range(count)
    ]


def hash_recovery_codes(codes: list[str]) -> str:
    return json.dumps([hash_password(code) for code in codes], ensure_ascii=False)


def _normalize_recovery(code: str) -> str:
    raw = "".join(ch for ch in str(code or "").upper() if ch.isalnum())
    return f"{raw[:4]}-{raw[4:]}" if len(raw) == 8 else raw


class _TokenBox:
    """与 BYOK 相同的派生规则；解密失败一律 fail closed。"""

    def __init__(self, master_key: str) -> None:
        try:
            from cryptography.fernet import Fernet, InvalidToken
        except ImportError as exc:  # pragma: no cover
            raise ConfigError(
                "MFA 需要 cryptography extra：pip install aegisforge[crypto]"
            ) from exc
        if len(str(master_key or "").strip()) < 16:
            raise ConfigError(
                "MFA 主密钥过短（至少 16 字符）",
                details={"field": "secret_master_key"},
            )
        digest = hashlib.sha256(str(master_key).encode("utf-8")).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(digest))
        self._invalid = InvalidToken

    def encrypt(self, raw: str) -> str:
        return self._fernet.encrypt(raw.encode("utf-8")).decode("ascii")

    def decrypt(self, cipher: str) -> str:
        try:
            return self._fernet.decrypt(cipher.encode("ascii")).decode("utf-8")
        except (self._invalid, ValueError):
            raise ConfigError(
                "MFA 密钥无法解密（主密钥已轮换或密文损坏）",
                details={"reason": "MFA_DECRYPT_FAILED"},
            ) from None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _from_db(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    return None


class MfaService:
    def __init__(self, repository: Any, settings: Any) -> None:
        self._repository = repository
        self._settings = settings

    def _box(self) -> _TokenBox:
        master = getattr(self._settings, "secret_master_key", None)
        if master is None:
            raise SecretKeyMissingError(
                "未配置 DG_SECRET_MASTER_KEY，无法启用 MFA",
                details={"field": "secret_master_key"},
            )
        value = master.get_secret_value() if hasattr(master, "get_secret_value") else str(master)
        return _TokenBox(value)

    # ---- enrollment ----------------------------------------------------
    def enroll(self, user_id: str, account: str) -> dict[str, Any]:
        user = self._repository.get_user(user_id)
        if user is None:
            raise AuthInvalidError("用户不存在")
        secret = generate_secret()
        self._repository.set_mfa_secret(user_id, self._box().encrypt(secret))
        return {
            "secret": secret,
            "otpauth_uri": provisioning_uri(secret, account or user_id),
            "digits": TOTP_DIGITS,
            "period": TOTP_STEP_S,
            "algorithm": "SHA1",
        }

    def confirm(self, user_id: str, code: str) -> list[str]:
        record = self._record(user_id)
        if record.get("mfa_enabled"):
            raise AuthInvalidError("MFA 已启用", details={"reason": "MFA_ALREADY_ENABLED"})
        secret = self._decrypt_secret(record)
        if not verify_totp(secret, code):
            raise AuthInvalidError("动态验证码无效", details={"reason": "MFA_INVALID"})
        codes = generate_recovery_codes()
        self._repository.enable_mfa(user_id, hash_recovery_codes(codes))
        return codes

    def disable(self, user_id: str) -> None:
        self._repository.disable_mfa(user_id)

    # ---- verification --------------------------------------------------
    def verify(self, user_id: str, code: str) -> None:
        record = self._record(user_id)
        if not record.get("mfa_enabled"):
            return
        locked_until = _from_db(record.get("mfa_locked_until"))
        if locked_until is not None and locked_until > _utcnow():
            raise AuthLockedError(
                "MFA 失败次数过多，请稍后重试",
                details={
                    "retry_after_s": max(
                        1, int((locked_until - _utcnow()).total_seconds())
                    ),
                    "scope": "mfa",
                },
            )

        secret = self._decrypt_secret(record)
        if verify_totp(secret, code):
            self._repository.reset_mfa_failures(user_id)
            return

        recovery = self._match_recovery(record, code)
        if recovery is not None:
            self._repository.consume_recovery_code(user_id, recovery)
            self._repository.reset_mfa_failures(user_id)
            return

        attempts = int(record.get("mfa_failed_attempts") or 0) + 1
        locked = attempts >= MAX_FAILED_ATTEMPTS
        self._repository.record_mfa_failure(
            user_id,
            attempts,
            (_utcnow() + timedelta(seconds=LOCKOUT_S)) if locked else None,
        )
        if locked:
            raise AuthLockedError(
                "MFA 失败次数过多，请稍后重试",
                details={"retry_after_s": LOCKOUT_S, "scope": "mfa"},
            )
        raise AuthInvalidError(
            "动态验证码无效",
            details={"reason": "MFA_INVALID", "remaining": MAX_FAILED_ATTEMPTS - attempts},
        )

    # ---- helpers -------------------------------------------------------
    def _record(self, user_id: str) -> dict[str, Any]:
        user = self._repository.get_user(user_id)
        if user is None:
            raise AuthInvalidError("用户不存在")
        if not user.get("mfa_secret_cipher"):
            raise AuthInvalidError("MFA 未注册", details={"reason": "MFA_NOT_ENROLLED"})
        return user

    def _decrypt_secret(self, record: dict[str, Any]) -> str:
        return self._box().decrypt(str(record["mfa_secret_cipher"]))

    @staticmethod
    def _match_recovery(record: dict[str, Any], code: str) -> str | None:
        normalized = _normalize_recovery(code)
        if len(normalized) != 9:
            return None
        hashes = record.get("mfa_recovery_hashes") or []
        if isinstance(hashes, str):
            try:
                hashes = json.loads(hashes)
            except ValueError:
                return None
        for stored in hashes:
            if verify_password(normalized, str(stored)):
                return str(stored)
        return None


__all__ = [
    "MAX_FAILED_ATTEMPTS",
    "MfaService",
    "generate_recovery_codes",
    "generate_secret",
    "hash_recovery_codes",
    "provisioning_uri",
    "totp_code",
    "verify_totp",
]
