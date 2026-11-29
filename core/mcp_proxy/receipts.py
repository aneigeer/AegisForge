"""V6.0 P1-1：可离线验签的 HMAC-SHA256 代理决策回执（纯标准库）。"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

SIGNATURE_ALG = "HMAC-SHA256"


def _canonical(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _key_bytes(secret_key: bytes | str) -> bytes:
    if isinstance(secret_key, bytes):
        if not secret_key:
            raise ValueError("receipt secret_key 不能为空")
        return secret_key
    if not secret_key:
        raise ValueError("receipt secret_key 不能为空")
    return secret_key.encode("utf-8")


@dataclass(frozen=True)
class DecisionReceipt:
    """每次 MCP 代理判定的离线可验签加密回执（不含敏感参数原文）。"""

    receipt_id: str
    timestamp: str
    server_id: str
    tool_name: str
    action: str
    reason: str
    allowed: bool
    tool_pin_sha256: str
    args_sha256: str
    audit_digest: str
    signature_alg: str = SIGNATURE_ALG
    signature: str = ""

    def unsigned_body(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "timestamp": self.timestamp,
            "server_id": self.server_id,
            "tool_name": self.tool_name,
            "action": self.action,
            "reason": self.reason,
            "allowed": bool(self.allowed),
            "tool_pin_sha256": self.tool_pin_sha256,
            "args_sha256": self.args_sha256,
            "audit_digest": self.audit_digest,
            "signature_alg": self.signature_alg,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self.unsigned_body(), "signature": self.signature}


def sign_receipt(
    *,
    server_id: str,
    tool_name: str,
    action: str,
    reason: str,
    allowed: bool,
    tool_pin_sha256: str,
    args_sha256: str,
    audit_digest: str,
    secret_key: bytes | str,
    receipt_id: str | None = None,
    timestamp: str | None = None,
) -> DecisionReceipt:
    """为单次代理决策签发带 HMAC-SHA256 签名的回执。"""
    unsigned = DecisionReceipt(
        receipt_id=receipt_id or f"rcpt-{uuid.uuid4().hex[:12]}",
        timestamp=timestamp or datetime.now(timezone.utc).isoformat(),
        server_id=server_id,
        tool_name=tool_name,
        action=action,
        reason=reason,
        allowed=bool(allowed),
        tool_pin_sha256=tool_pin_sha256,
        args_sha256=args_sha256,
        audit_digest=audit_digest,
    )
    mac = hmac.new(_key_bytes(secret_key), _canonical(unsigned.unsigned_body()).encode("utf-8"), hashlib.sha256)
    return DecisionReceipt(**unsigned.unsigned_body(), signature=mac.hexdigest())


def verify_receipt(receipt: DecisionReceipt | Mapping[str, Any], secret_key: bytes | str) -> bool:
    """离线校验回执签名是否完整未被篡改。"""
    data = receipt.to_dict() if isinstance(receipt, DecisionReceipt) else dict(receipt)
    sig = str(data.get("signature", ""))
    if not sig or data.get("signature_alg") != SIGNATURE_ALG:
        return False
    body = {
        "receipt_id": str(data.get("receipt_id", "")),
        "timestamp": str(data.get("timestamp", "")),
        "server_id": str(data.get("server_id", "")),
        "tool_name": str(data.get("tool_name", "")),
        "action": str(data.get("action", "")),
        "reason": str(data.get("reason", "")),
        "allowed": bool(data.get("allowed", False)),
        "tool_pin_sha256": str(data.get("tool_pin_sha256", "")),
        "args_sha256": str(data.get("args_sha256", "")),
        "audit_digest": str(data.get("audit_digest", "")),
        "signature_alg": SIGNATURE_ALG,
    }
    expected = hmac.new(_key_bytes(secret_key), _canonical(body).encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


__all__ = [
    "DecisionReceipt",
    "SIGNATURE_ALG",
    "sign_receipt",
    "verify_receipt",
]
