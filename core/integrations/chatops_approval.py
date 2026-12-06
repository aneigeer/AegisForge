"""V7-06B：飞书 / 钉钉 / Slack IM 审批回调适配器。

安全边界：

- 平台签名校验（Slack v0 HMAC、飞书 SHA256、钉钉 Base64 HMAC）；
- 时间戳最大偏移 + 已处理签名集合双重防重放；
- 申请人自批一律拒绝（职责分离在服务端 ApprovalService 再校验一次）；
- 适配器只调用注入的 ``ApprovalDecisionPort.approve/reject``，不直接写审批表。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable, Mapping, Protocol


class ChatOpsCallbackError(RuntimeError):
    """IM 审批回调错误基类。"""


class ChatOpsSignatureError(ChatOpsCallbackError):
    """签名缺失或不匹配。"""


class ChatOpsReplayError(ChatOpsCallbackError):
    """时间戳超窗或签名已处理（防重放）。"""


class ChatOpsSelfApprovalError(ChatOpsCallbackError):
    """申请人自批被拒绝。"""


class ApprovalDecisionPort(Protocol):
    """``ApprovalService`` 的最小决策子集。"""

    def approve(
        self, approval_id: str, *, principal: Any, reason: str | None = None
    ) -> Any:
        ...

    def reject(self, approval_id: str, *, principal: Any, reason: str) -> Any:
        ...


@dataclass(frozen=True)
class ChatOpsDecision:
    """一次 IM 审批回调的规范化结果。"""

    approval_id: str
    action: str
    approver_id: str
    applicant_id: str
    tenant_id: str
    signed_platform: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "action": self.action,
            "approver_id": self.approver_id,
            "applicant_id": self.applicant_id,
            "tenant_id": self.tenant_id,
            "platform": self.signed_platform,
        }


def _header(headers: Mapping[str, Any], name: str) -> str:
    lowered = {str(key).lower(): str(value) for key, value in headers.items()}
    return lowered.get(name.lower(), "")


class ChatOpsApprovalAdapter:
    """三平台签名校验 + 防重放 + 自批拒绝 + 服务端决策端口调用。"""

    def __init__(
        self,
        secret: str,
        *,
        clock: Callable[[], float] = time.time,
        max_skew_s: float = 300.0,
        principal_factory: Callable[[str, str, str], Any] | None = None,
        max_seen: int = 4096,
    ) -> None:
        self._secret = str(secret or "").encode("utf-8")
        if not self._secret:
            raise ValueError("ChatOps 签名密钥不能为空")
        self._clock = clock
        self._max_skew_s = float(max_skew_s)
        self._principal_factory = principal_factory
        self._max_seen = max(64, int(max_seen))
        self._seen: dict[str, float] = {}

    # -- 签名 ----------------------------------------------------------
    def _timestamp(self, platform: str, headers: Mapping[str, Any]) -> str:
        if platform == "slack":
            return _header(headers, "X-Slack-Request-Timestamp")
        if platform == "feishu":
            return _header(headers, "X-Lark-Request-Timestamp")
        if platform == "dingtalk":
            return _header(headers, "timestamp")
        raise ChatOpsCallbackError(f"不支持的 IM 平台：{platform}")

    def _signature(self, platform: str, headers: Mapping[str, Any]) -> str:
        if platform == "slack":
            return _header(headers, "X-Slack-Signature")
        if platform == "feishu":
            return _header(headers, "X-Lark-Signature")
        if platform == "dingtalk":
            return _header(headers, "sign")
        raise ChatOpsCallbackError(f"不支持的 IM 平台：{platform}")

    def expected_signature(self, platform: str, headers: Mapping[str, Any], body: bytes) -> str:
        platform = platform.lower()
        timestamp = self._timestamp(platform, headers)
        if platform == "slack":
            return "v0=" + hmac.new(
                self._secret, b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256
            ).hexdigest()
        if platform == "feishu":
            nonce = _header(headers, "X-Lark-Request-Nonce")
            material = timestamp + nonce + self._secret.decode("utf-8") + body.decode("utf-8")
            return hashlib.sha256(material.encode("utf-8")).hexdigest()
        if platform == "dingtalk":
            material = timestamp + "\n" + self._secret.decode("utf-8")
            return base64.b64encode(
                hmac.new(self._secret, material.encode("utf-8"), hashlib.sha256).digest()
            ).decode("ascii")
        raise ChatOpsCallbackError(f"不支持的 IM 平台：{platform}")

    def _verify(self, platform: str, headers: Mapping[str, Any], body: bytes) -> str:
        platform = platform.lower()
        timestamp_raw = self._timestamp(platform, headers)
        try:
            timestamp = float(timestamp_raw)
        except ValueError as exc:
            raise ChatOpsReplayError("IM 回调时间戳缺失或非法") from exc
        now = float(self._clock())
        if abs(now - timestamp) > self._max_skew_s:
            raise ChatOpsReplayError("IM 回调时间戳超出允许窗口（疑似重放）")
        signature = self._signature(platform, headers)
        if not signature:
            raise ChatOpsSignatureError("IM 回调缺少签名")
        expected = self.expected_signature(platform, headers, body)
        if not hmac.compare_digest(signature, expected):
            raise ChatOpsSignatureError("IM 回调签名不匹配")
        cache_key = f"{platform}:{signature}"
        now_mono = float(self._clock())
        expired = [
            key for key, seen_at in self._seen.items()
            if now_mono - seen_at > self._max_skew_s
        ]
        for key in expired:
            self._seen.pop(key, None)
        if cache_key in self._seen:
            raise ChatOpsReplayError("IM 回调签名已处理（疑似重放）")
        self._seen[cache_key] = now_mono
        if len(self._seen) > self._max_seen:
            oldest = min(self._seen, key=self._seen.get)
            self._seen.pop(oldest, None)
        return platform

    # -- 决策 ----------------------------------------------------------
    def handle_callback(
        self,
        platform: str,
        headers: Mapping[str, Any],
        body: bytes | str,
        decisions: ApprovalDecisionPort,
    ) -> ChatOpsDecision:
        raw = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        platform = self._verify(platform, headers, raw)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ChatOpsCallbackError("IM 回调请求体不是合法 JSON") from exc
        if not isinstance(payload, Mapping):
            raise ChatOpsCallbackError("IM 回调请求体必须是 JSON 对象")
        approval_id = str(payload.get("approval_id") or "").strip()
        action = str(payload.get("action") or "").strip().upper()
        approver_id = str(payload.get("approver_id") or "").strip()
        applicant_id = str(
            payload.get("applicant_id") or payload.get("requester_id") or ""
        ).strip()
        tenant_id = str(payload.get("tenant_id") or "").strip()
        if not approval_id or not approver_id or not applicant_id or not tenant_id:
            raise ChatOpsCallbackError("IM 回调缺少 approval_id/approver_id/applicant_id/tenant_id")
        if action not in {"APPROVE", "APPROVED", "REJECT", "REJECTED"}:
            raise ChatOpsCallbackError(f"未知审批动作：{action}")
        if approver_id == applicant_id:
            raise ChatOpsSelfApprovalError("申请人不得自批（职责分离）")
        if self._principal_factory is not None:
            principal = self._principal_factory(approver_id, tenant_id, platform)
        else:
            principal = SimpleNamespace(
                user_id=approver_id,
                tenant_id=tenant_id,
                session_id=f"chatops:{platform}",
            )
        if action.startswith("APPROVE"):
            decisions.approve(
                approval_id, principal=principal, reason=str(payload.get("reason") or "")
            )
            normalized = "APPROVE"
        else:
            decisions.reject(
                approval_id,
                principal=principal,
                reason=str(payload.get("reason") or "IM 审批拒绝"),
            )
            normalized = "REJECT"
        return ChatOpsDecision(
            approval_id=approval_id,
            action=normalized,
            approver_id=approver_id,
            applicant_id=applicant_id,
            tenant_id=tenant_id,
            signed_platform=platform,
        )


__all__ = [
    "ApprovalDecisionPort",
    "ChatOpsApprovalAdapter",
    "ChatOpsCallbackError",
    "ChatOpsDecision",
    "ChatOpsReplayError",
    "ChatOpsSelfApprovalError",
    "ChatOpsSignatureError",
]