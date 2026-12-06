"""V7-04C：KMS 信封密钥抽象与无中断密钥轮换（纯标准库 + 可选 cryptography）。

密文格式：``v{version}:{token}``。旧版无前缀密文（历史 ``SecretBox`` 产物）仍可
解密：按当前版本优先、其余版本依次尝试。轮换过程只新增版本化密文，不删除旧密钥，
因此旧密文在轮换窗口内始终可读，实现无损平滑迁移。

外接 HTTP Vault/KMS 适配器同样走 ``KeyManagementPort``，业务侧无需感知实现。
"""

from __future__ import annotations

import base64
import hashlib
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from core.errors import ConfigError, RequestInvalidError
from core.models.ssrf import validate_base_url

_VERSION_PREFIX = "v"
_VAULT_PREFIX = "vault:"


class KmsError(RuntimeError):
    """KMS 基础异常。"""


class KmsKeyVersionUnknown(KmsError):
    """密文引用了不存在的 key_version。"""


class KmsDecryptError(KmsError):
    """密文无法解密。"""


def _derive_fernet_key(secret: str) -> bytes:
    """SHA-256 → urlsafe base64，与历史 SecretBox 保持同一派生规则。"""

    digest = hashlib.sha256(str(secret or "").strip().encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _fernet_for(secret: str) -> Any:
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:  # pragma: no cover - 仅在无 crypto extra 环境触发
        raise KmsError(
            "KMS 本地加密需要 cryptography extra：pip install aegisforge[crypto]"
        ) from exc
    if len(str(secret or "").strip()) < 16:
        raise ConfigError(
            "KMS 主密钥过短（至少 16 字符）",
            details={"field": "kms_key_versions", "min_length": 16},
        )
    return Fernet(_derive_fernet_key(secret))


@runtime_checkable
class KeyManagementPort(Protocol):
    """密钥管理端口：按版本加密、自动识别旧版本解密、重加密到当前版本。"""

    @property
    def current_version(self) -> str:
        ...

    @property
    def key_versions(self) -> tuple[str, ...]:
        ...

    def encrypt(self, plaintext: str) -> str:
        ...

    def decrypt(self, ciphertext: str) -> str:
        ...

    def reencrypt(self, ciphertext: str) -> str:
        ...


def cipher_version(ciphertext: str) -> str | None:
    """提取密文版本前缀；无前缀（历史密文）返回 None。"""

    text = str(ciphertext or "")
    if text.startswith(_VAULT_PREFIX):
        return "vault"
    if not text.startswith(_VERSION_PREFIX) or ":" not in text:
        return None
    version, _token = text.split(":", 1)
    if len(version) < 2 or not version[1:].replace("_", "").isalnum():
        return None
    return version


class LocalFernetKmsProvider:
    """本地 Fernet 信封加密实现（多版本密钥表，默认版本用于新加密）。"""

    def __init__(
        self,
        keys: Mapping[str, str],
        *,
        current_version: str | None = None,
    ) -> None:
        normalized: dict[str, str] = {}
        for version, secret in (keys or {}).items():
            name = str(version).strip()
            if not name.startswith(_VERSION_PREFIX):
                name = f"{_VERSION_PREFIX}{name}"
            normalized[name] = str(secret)
        if not normalized:
            raise ConfigError(
                "KMS 密钥表不能为空", details={"field": "kms_key_versions"}
            )
        chosen = str(current_version or "").strip()
        if not chosen:
            chosen = sorted(normalized)[-1]
        if not chosen.startswith(_VERSION_PREFIX):
            chosen = f"{_VERSION_PREFIX}{chosen}"
        if chosen not in normalized:
            raise ConfigError(
                "KMS current_version 不在密钥表中",
                details={"field": "kms_current_version", "current_version": chosen},
            )
        self._keys = normalized
        self._current = chosen
        self._fernets = {version: _fernet_for(secret) for version, secret in normalized.items()}

    @property
    def current_version(self) -> str:
        return self._current

    @property
    def key_versions(self) -> tuple[str, ...]:
        return tuple(sorted(self._keys))

    def encrypt(self, plaintext: str) -> str:
        token = self._fernets[self._current].encrypt(str(plaintext).encode("utf-8"))
        return f"{self._current}:{token.decode('ascii')}"

    def decrypt(self, ciphertext: str) -> str:
        text = str(ciphertext or "")
        if not text:
            raise KmsDecryptError("密文为空")
        version = cipher_version(text)
        candidates: list[tuple[str, str]]
        if version is None:
            # 历史无版本密文：按当前版本优先，再尝试其它版本。
            candidates = [(self._current, text)] + [
                (name, text) for name in self.key_versions if name != self._current
            ]
        elif version == "vault":
            raise KmsKeyVersionUnknown("vault 密文不能由本地 Fernet 提供者解密")
        else:
            if version not in self._fernets:
                raise KmsKeyVersionUnknown(
                    f"密文引用了不存在的 key_version: {version}"
                )
            token = text.split(":", 1)[1]
            candidates = [(version, token)]
        for name, token in candidates:
            try:
                return self._fernets[name].decrypt(token.encode("ascii")).decode("utf-8")
            except Exception:  # noqa: BLE001 - 依次尝试，最终统一报错
                continue
        raise KmsDecryptError("密文无法解密（密钥版本不匹配或密文损坏）")

    def reencrypt(self, ciphertext: str) -> str:
        return self.encrypt(self.decrypt(ciphertext))


VaultTransport = Callable[[str, bytes, Mapping[str, str], float], tuple[int, bytes]]


def _default_vault_transport(
    url: str, body: bytes, headers: Mapping[str, str], timeout_s: float
) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()
    except urllib.error.URLError as exc:
        raise KmsError(f"Vault/KMS 不可达：{type(exc).__name__}") from exc


class HttpVaultKmsProvider:
    """外接 HTTP Vault/Transit KMS 适配器（纯标准库 urllib）。"""

    def __init__(
        self,
        endpoint: str,
        token: str,
        *,
        key_name: str = "aegisforge",
        timeout_s: float = 10.0,
        allow_http: bool = False,
        allowlist: Sequence[str] = (),
        resolver: Any | None = None,
        transport: VaultTransport | None = None,
    ) -> None:
        if not str(token or "").strip():
            raise ConfigError("Vault token 不能为空", details={"field": "kms_vault_token"})
        self._endpoint = validate_base_url(
            endpoint,
            allowlist=allowlist,
            allow_http=allow_http,
            resolver=resolver,
        ).rstrip("/")
        self._token = token
        self._key_name = key_name
        self._timeout_s = float(timeout_s)
        self._transport = transport or _default_vault_transport

    @property
    def current_version(self) -> str:
        return "vault"

    @property
    def key_versions(self) -> tuple[str, ...]:
        return ("vault",)

    def _post(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status, response_body = self._transport(
            f"{self._endpoint}{path}",
            body,
            {
                "Content-Type": "application/json",
                "X-Vault-Token": self._token,
            },
            self._timeout_s,
        )
        if status not in (200, 201):
            raise KmsError(f"Vault/KMS 调用失败：HTTP {status}")
        try:
            decoded = json.loads(response_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise KmsError("Vault/KMS 返回非法 JSON") from exc
        if not isinstance(decoded, dict):
            raise KmsError("Vault/KMS 返回结构非法")
        return decoded

    def encrypt(self, plaintext: str) -> str:
        payload = {
            "plaintext": base64.b64encode(str(plaintext).encode("utf-8")).decode("ascii")
        }
        decoded = self._post(f"/v1/transit/encrypt/{self._key_name}", payload)
        data = decoded.get("data") or {}
        ciphertext = str(data.get("ciphertext") or "")
        if not ciphertext:
            raise KmsError("Vault/KMS 未返回 ciphertext")
        # Vault Transit 自身返回 "vault:v1:..."，不再叠加自定义前缀。
        return ciphertext

    def decrypt(self, ciphertext: str) -> str:
        text = str(ciphertext or "")
        if not text.startswith(_VAULT_PREFIX):
            raise KmsDecryptError("非 Vault 密文")
        decoded = self._post(
            f"/v1/transit/decrypt/{self._key_name}",
            {"ciphertext": text},
        )
        data = decoded.get("data") or {}
        plain_b64 = str(data.get("plaintext") or "")
        try:
            return base64.b64decode(plain_b64).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise KmsDecryptError("Vault/KMS 返回 plaintext 非法") from exc

    def reencrypt(self, ciphertext: str) -> str:
        return self.encrypt(self.decrypt(ciphertext))


@dataclass(frozen=True)
class RotationSummary:
    """一次批量轮换的摘要（不包含任何明文/密文）。"""

    scanned: int
    rotated: int
    skipped: int
    failed: int
    from_versions: tuple[str, ...]
    to_version: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "rotated": self.rotated,
            "skipped": self.skipped,
            "failed": self.failed,
            "from_versions": list(self.from_versions),
            "to_version": self.to_version,
        }


def reencrypt_ciphertexts(
    provider: KeyManagementPort, ciphertexts: Sequence[str]
) -> tuple[list[str], RotationSummary]:
    """批量重加密；失败条目保持原密文（不丢数据），并计入 failed。"""

    results: list[str] = []
    rotated = 0
    skipped = 0
    failed = 0
    versions: set[str] = set()
    for cipher in ciphertexts:
        source = cipher_version(cipher) or "legacy"
        versions.add(source)
        try:
            new_cipher = provider.reencrypt(cipher)
        except KmsError:
            failed += 1
            results.append(cipher)
            continue
        results.append(new_cipher)
        if new_cipher == cipher:
            skipped += 1
        else:
            rotated += 1
    return results, RotationSummary(
        scanned=len(ciphertexts),
        rotated=rotated,
        skipped=skipped,
        failed=failed,
        from_versions=tuple(sorted(versions)),
        to_version=provider.current_version,
    )


def build_kms_provider(settings: Any) -> KeyManagementPort | None:
    """从 Settings 构建 KMS 提供者；未配置任何密钥时返回 None（显式回落旧路径）。"""

    provider_name = str(getattr(settings, "kms_provider", "local") or "local").lower()
    if provider_name == "http_vault":
        endpoint = getattr(settings, "kms_vault_url", None)
        token = getattr(settings, "kms_vault_token", None)
        if not endpoint or not token:
            raise ConfigError(
                "kms_provider=http_vault 需要配置 kms_vault_url 与 kms_vault_token",
                details={"field": "kms_provider"},
            )
        token_value = token.get_secret_value() if hasattr(token, "get_secret_value") else str(token)
        return HttpVaultKmsProvider(
            str(endpoint),
            token_value,
            allowlist=getattr(settings, "byok_allowed_hosts", ()) or (),
            allow_http=bool(getattr(settings, "byok_allow_http", False)),
        )
    raw_keys = getattr(settings, "kms_key_versions", {}) or {}
    keys: dict[str, str] = {}
    for version, secret in dict(raw_keys).items():
        keys[str(version)] = (
            secret.get_secret_value() if hasattr(secret, "get_secret_value") else str(secret)
        )
    master = getattr(settings, "secret_master_key", None)
    if master is not None:
        master_value = (
            master.get_secret_value() if hasattr(master, "get_secret_value") else str(master)
        )
        keys.setdefault(str(getattr(settings, "kms_current_version", "v1") or "v1"), master_value)
    if not keys:
        return None
    return LocalFernetKmsProvider(
        keys,
        current_version=str(getattr(settings, "kms_current_version", "v1") or "v1"),
    )


__all__ = [
    "HttpVaultKmsProvider",
    "KeyManagementPort",
    "KmsDecryptError",
    "KmsError",
    "KmsKeyVersionUnknown",
    "LocalFernetKmsProvider",
    "RotationSummary",
    "build_kms_provider",
    "cipher_version",
    "reencrypt_ciphertexts",
]