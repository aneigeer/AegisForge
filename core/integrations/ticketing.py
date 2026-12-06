"""V7-06B：Webhook 工单路由（按资产 Owner 派单至 Jira / 通用 Webhook）。

- 纯标准库 HTTP 投递，不引入 Jira SDK；
- Webhook URL 必须先通过 :func:`core.models.ssrf.validate_base_url` 的 SSRF 校验；
- 失败不阻断控制面关键事务，返回 ``delivered=False`` 并记录原因；
- payload 只包含发现项元数据，绝不携带原始证据。
"""

from __future__ import annotations

import hashlib
import json
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from core.models.ssrf import validate_base_url

TicketTransport = Callable[[str, bytes, Mapping[str, str], float], int]


class TicketingError(RuntimeError):
    """工单路由配置或投递错误。"""


@dataclass(frozen=True)
class TicketRoute:
    """一条工单派发路由（已通过 SSRF 校验）。"""

    ticket_id: str
    asset_id: str
    owner: str
    provider: str
    webhook_url: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TicketDelivery:
    delivered: bool
    status_code: int | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "delivered": self.delivered,
            "status_code": self.status_code,
            "detail": self.detail,
        }


def _default_transport(
    url: str, body: bytes, headers: Mapping[str, str], timeout_s: float
) -> int:
    request = urllib.request.Request(
        url, data=body, headers=dict(headers), method="POST"
    )
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        return int(response.status)


class WebhookTicketRouter:
    """按 Owner 路由工单；owner 未配置时回落到默认 webhook。"""

    def __init__(
        self,
        owner_routes: Mapping[str, str] | None = None,
        *,
        default_webhook: str | None = None,
        provider: str = "jira",
        allow_http: bool = False,
        allowlist: Sequence[str] = (),
        transport: TicketTransport | None = None,
        timeout_s: float = 10.0,
        resolver: Callable[[str], Sequence[str]] | None = None,
    ) -> None:
        self._owner_routes = {
            str(owner): str(url)
            for owner, url in dict(owner_routes or {}).items()
            if str(owner).strip() and str(url).strip()
        }
        self._default_webhook = str(default_webhook or "").strip()
        self._provider = provider
        self._allow_http = allow_http
        self._allowlist = tuple(allowlist)
        self._transport = transport or _default_transport
        self._timeout_s = float(timeout_s)
        self._resolver = resolver
        for url in list(self._owner_routes.values()) + (
            [self._default_webhook] if self._default_webhook else []
        ):
            self._validate(url)

    def _validate(self, url: str) -> str:
        resolver = None
        if self._resolver is not None:
            # 任务注入的是单参 host resolver，适配为 validate_base_url 的 (host, port) 签名。
            resolver = lambda host, _port: self._resolver(host)  # noqa: E731
        return validate_base_url(
            url,
            allowlist=self._allowlist,
            allow_http=self._allow_http,
            resolver=resolver,
        )

    def build_route(
        self, finding: Mapping[str, Any], asset: Mapping[str, Any]
    ) -> TicketRoute:
        owner = str(
            asset.get("owner") or finding.get("owner") or "unassigned"
        ).strip()
        url = self._owner_routes.get(owner) or self._default_webhook
        if not url:
            raise TicketingError(f"资产 {asset.get('asset_id', '')} 无 Owner 路由")
        validated = self._validate(url)
        finding_id = str(finding.get("finding_id") or "")
        asset_id = str(asset.get("asset_id") or finding.get("asset_id") or "")
        digest = hashlib.sha256(f"{finding_id}:{asset_id}".encode("utf-8")).hexdigest()[:10]
        payload = {
            "ticket_id": f"TCK-{digest.upper()}",
            "provider": self._provider,
            "asset_id": asset_id,
            "owner": owner,
            "finding": {
                "finding_id": finding_id,
                "rule_id": str(finding.get("rule_id") or ""),
                "title": str(finding.get("title") or "")[:512],
                "category": str(finding.get("category") or ""),
                "severity": str(finding.get("priority") or finding.get("severity") or ""),
                "location": str(finding.get("location") or "")[:512],
            },
        }
        return TicketRoute(
            ticket_id=payload["ticket_id"],
            asset_id=asset_id,
            owner=owner,
            provider=self._provider,
            webhook_url=validated,
            payload=payload,
        )

    def dispatch(self, route: TicketRoute) -> TicketDelivery:
        body = json.dumps(route.payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "X-AegisForge-Ticket": route.ticket_id,
        }
        try:
            status = self._transport(
                route.webhook_url, body, headers, self._timeout_s
            )
        except Exception as exc:  # noqa: BLE001 - 集成失败不阻断主流程
            return TicketDelivery(
                delivered=False, detail=f"{type(exc).__name__}: {exc}"[:300]
            )
        return TicketDelivery(
            delivered=200 <= int(status) < 300,
            status_code=int(status),
            detail="accepted" if 200 <= int(status) < 300 else f"HTTP {status}",
        )


__all__ = [
    "TicketDelivery",
    "TicketRoute",
    "TicketingError",
    "WebhookTicketRouter",
]