"""P4-T3：最小 span 记录器（属性白名单 + 脱敏，不依赖 OTel SDK）。

本环境只有 `opentelemetry-api`、没有 SDK/Exporter，直接声称"已接入 OTLP"是假的。
因此这里的定位是：**把 span 生成到可导出的内存缓冲**，并强制属性白名单与脱敏；
真正导出到 collector 需要安装 SDK 后由 `export_otlp()` 接管（当前明确 NOT_VERIFIED）。

红线：span 属性只允许白名单键；字符串值一律过 `redact_text` 并截断，
因此 SQL 字面量、DSN、BYOK key 即使被误传也不会落进 span。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from core.logging import get_logger
from core.models.ssrf import validate_base_url
from core.telemetry.redact import scrub

if TYPE_CHECKING:
    from core.audit.spool import BoundedDiskSpool

logger = get_logger(__name__)

ALERT_OTEL_EXPORT_FAILED = "OTEL_EXPORT_FAILED"
ALERT_SIEM_DELIVERY_FAILED = "SIEM_DELIVERY_FAILED"

#: span 属性白名单：只能出现这些键（组件、动作、结果、耗时、规模）。
ALLOWED_ATTRIBUTES: frozenset[str] = frozenset(
    {
        "component",
        "operation",
        "tool",
        "tool_version",
        "role",
        "model",
        "provider",
        "status",
        "risk",
        "deny_code",
        "task_id",
        "run_id",
        "step_index",
        "rows",
        "tokens",
        "duration_ms",
        "retry_count",
        "protocol_tier",
    }
)
MAX_ATTRIBUTE_CHARS = 96
#: 内存缓冲上限（避免长时间运行时无界增长）。
MAX_SPANS = 2048


def _clean_attributes(attributes: Mapping[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, value in attributes.items():
        if key not in ALLOWED_ATTRIBUTES:
            continue
        if isinstance(value, (int, float, bool)) or value is None:
            clean[key] = value
        else:
            clean[key] = scrub(value)[:MAX_ATTRIBUTE_CHARS]
    return clean


@dataclass
class Span:
    name: str
    started_at: float
    attributes: dict[str, Any] = field(default_factory=dict)
    ended_at: float | None = None
    status: str = "OK"

    @property
    def duration_ms(self) -> float:
        end = self.ended_at if self.ended_at is not None else time.perf_counter()
        return round((end - self.started_at) * 1000, 3)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "duration_ms": self.duration_ms,
            "status": self.status,
            "attributes": dict(self.attributes),
        }


class SpanRecorder:
    """进程内 span 缓冲；线程安全，容量有界。"""

    def __init__(self, max_spans: int = MAX_SPANS) -> None:
        self._lock = threading.Lock()
        self._spans: deque[Span] = deque(maxlen=max_spans)

    @contextmanager
    def span(self, name: str, **attributes: Any) -> Iterator[Span]:
        span = Span(name=name, started_at=time.perf_counter(), attributes=_clean_attributes(attributes))
        try:
            yield span
        except Exception:
            span.status = "ERROR"
            raise
        finally:
            span.ended_at = time.perf_counter()
            with self._lock:
                self._spans.append(span)

    def record(self, span: Span) -> None:
        with self._lock:
            self._spans.append(span)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [span.as_dict() for span in self._spans]

    def clear(self) -> None:
        with self._lock:
            self._spans.clear()


#: 进程级单例。
TRACER = SpanRecorder()


OtlpTransport = Callable[[str, bytes, Mapping[str, str], float], int]


def _otlp_attribute(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)}}


def _otlp_payload(
    spans: Sequence[Mapping[str, Any]], *, service_name: str = "aegisforge"
) -> dict[str, Any]:
    """构造 OTLP/HTTP JSON（resourceSpans → scopeSpans → spans）。"""

    now_ns = time.time_ns()
    encoded_spans: list[dict[str, Any]] = []
    for span in spans:
        duration_ms = float(span.get("duration_ms") or 0.0)
        end_ns = now_ns
        start_ns = max(0, end_ns - int(duration_ms * 1_000_000))
        attributes = span.get("attributes")
        attrs = (
            [_otlp_attribute(str(key), value) for key, value in dict(attributes).items()]
            if isinstance(attributes, Mapping)
            else []
        )
        status_code = 2 if str(span.get("status") or "").upper() == "ERROR" else 1
        encoded_spans.append(
            {
                "traceId": str(span.get("trace_id") or secrets.token_hex(16)),
                "spanId": str(span.get("span_id") or secrets.token_hex(8)),
                "name": str(span.get("name") or "unnamed"),
                "kind": 1,
                "startTimeUnixNano": str(start_ns),
                "endTimeUnixNano": str(end_ns),
                "attributes": attrs,
                "status": {"code": status_code},
            }
        )
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        _otlp_attribute("service.name", service_name),
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "aegisforge", "version": "7.0.0"},
                        "spans": encoded_spans,
                    }
                ],
            }
        ]
    }


def _default_otlp_transport(
    url: str, body: bytes, headers: Mapping[str, str], timeout_s: float
) -> int:
    request = urllib.request.Request(
        url, data=body, headers=dict(headers), method="POST"
    )
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        return int(response.status)


def _traces_endpoint(endpoint: str) -> str:
    base = endpoint.rstrip("/")
    return base if base.endswith("/v1/traces") else f"{base}/v1/traces"


def export_otlp(
    endpoint: str | None = None,
    *,
    spans: Sequence[Mapping[str, Any]] | None = None,
    service_name: str = "aegisforge",
    headers: Mapping[str, str] | None = None,
    timeout_s: float = 10.0,
    transport: OtlpTransport | None = None,
    allow_http: bool = False,
    allowlist: Sequence[str] = (),
    resolver: Any | None = None,
    spool: "BoundedDiskSpool | None" = None,
) -> dict[str, Any]:
    """纯标准库 OTLP/HTTP JSON 导出器。

    - 未配置 endpoint 时明确报 ``ENV-OTEL``（保持既有"未启用"语义，不假装已导出）；
    - endpoint 必须通过 :func:`validate_base_url` 的 SSRF 校验；
    - 导出失败返回 ``exported=False`` 并记录降级告警，不向上抛出；
    - 提供 ``spool`` 时把失败批次落盘，供 :func:`flush_pending` 重启后续传。
    """

    if not endpoint:
        raise RuntimeError(
            "OTLP 导出未启用：当前环境未配置 DG_OTEL_EXPORTER_OTLP_ENDPOINT（ENV-OTEL），"
            "已记录的 span 仅供进程内检查"
        )
    safe_endpoint = validate_base_url(
        endpoint,
        allowlist=allowlist,
        allow_http=allow_http,
        resolver=resolver,
    )
    payload = _otlp_payload(
        list(spans if spans is not None else TRACER.snapshot()),
        service_name=service_name,
    )
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request_headers = {
        "Content-Type": "application/json",
        **dict(headers or {}),
    }
    url = _traces_endpoint(safe_endpoint)
    span_count = len(payload["resourceSpans"][0]["scopeSpans"][0]["spans"])
    status: int | None = None
    error: str | None = None
    try:
        status = int(
            (transport or _default_otlp_transport)(
                url, body, request_headers, float(timeout_s)
            )
        )
    except Exception as exc:  # noqa: BLE001 - 导出失败不阻断控制面
        error = type(exc).__name__
        logger.warning(
            "OTLP 导出失败，仅保留进程内 span",
            extra={"alert": ALERT_OTEL_EXPORT_FAILED, "reason": error},
        )
    exported = status is not None and 200 <= status < 300
    spooled = False
    if not exported and spool is not None:
        try:
            spool.append(
                {
                    "kind": "otlp",
                    "url": url,
                    "headers": dict(request_headers),
                    "body": body.decode("utf-8"),
                }
            )
            spooled = True
        except Exception as exc:  # noqa: BLE001 - 落盘失败仅告警，不阻断
            logger.error(
                "OTLP 失败批次写入 Spool 失败（fail-closed 告警）",
                extra={"alert": ALERT_OTEL_EXPORT_FAILED, "reason": type(exc).__name__},
            )
    result: dict[str, Any] = {
        "exported": exported,
        "endpoint": url,
        "span_count": span_count,
        "spooled": spooled,
    }
    if status is not None:
        result["status_code"] = status
    if error is not None:
        result["error"] = error
    return result


def flush_pending(
    spool: "BoundedDiskSpool",
    *,
    timeout_s: float = 10.0,
    transport: OtlpTransport | None = None,
) -> dict[str, Any]:
    """按 FIFO 回放 Spool 中的 OTLP 失败批次；成功才 ack，支持进程重启续传。"""

    if spool is None:
        return {"flushed": 0, "failed": 0, "pending": 0}
    flushed = 0
    failed = 0
    for entry in spool.peek(limit=10_000):
        payload = entry.payload if isinstance(entry.payload, Mapping) else {}
        if str(payload.get("kind", "")) != "otlp":
            continue
        body = str(payload.get("body", "")).encode("utf-8")
        headers = payload.get("headers") if isinstance(payload.get("headers"), Mapping) else {}
        try:
            status = int(
                (transport or _default_otlp_transport)(
                    str(payload.get("url", "")), body, dict(headers), float(timeout_s)
                )
            )
        except Exception as exc:  # noqa: BLE001 - 保留待下次重试
            logger.warning(
                "OTLP Spool 回放失败（保留未确认批次）",
                extra={"alert": ALERT_OTEL_EXPORT_FAILED, "reason": type(exc).__name__},
            )
            failed += 1
            continue
        if 200 <= status < 300:
            spool.ack(entry.seq)
            flushed += 1
        else:
            failed += 1
    return {"flushed": flushed, "failed": failed, "pending": spool.pending_count()}


@dataclass(frozen=True)
class SiemDeliveryResult:
    """一次 SIEM 投递结果（失败不抛异常）。"""

    delivered: bool
    status_code: int | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "delivered": self.delivered,
            "status_code": self.status_code,
            "detail": self.detail,
        }


SiemTransport = Callable[[str, bytes, Mapping[str, str], float], int]


def _default_siem_transport(
    url: str, body: bytes, headers: Mapping[str, str], timeout_s: float
) -> int:
    request = urllib.request.Request(
        url, data=body, headers=dict(headers), method="POST"
    )
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        return int(response.status)


class SiemWebhookSender:
    """可签名 SIEM Webhook 投递器（HMAC-SHA256 + 时间戳防重放）。"""

    def __init__(
        self,
        url: str,
        secret: str,
        *,
        timeout_s: float = 10.0,
        transport: SiemTransport | None = None,
        allow_http: bool = False,
        allowlist: Sequence[str] = (),
        resolver: Any | None = None,
        spool: "BoundedDiskSpool | None" = None,
    ) -> None:
        self._url = validate_base_url(
            url,
            allowlist=allowlist,
            allow_http=allow_http,
            resolver=resolver,
        )
        self._secret = str(secret or "")
        self._timeout_s = float(timeout_s)
        self._transport = transport or _default_siem_transport
        self._spool = spool

    def _sign(self, body: bytes, timestamp: str) -> str:
        message = timestamp.encode("ascii") + b"." + body
        return "sha256=" + hmac.new(
            self._secret.encode("utf-8"), message, hashlib.sha256
        ).hexdigest()

    def _deliver(self, event: Mapping[str, Any]) -> SiemDeliveryResult:
        body = json.dumps(
            dict(event), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        timestamp = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "X-AegisForge-Timestamp": timestamp,
            "X-AegisForge-Signature": self._sign(body, timestamp),
        }
        try:
            status = int(self._transport(self._url, body, headers, self._timeout_s))
        except Exception as exc:  # noqa: BLE001 - SIEM 失败不阻断关键事务
            logger.warning(
                "SIEM Webhook 投递失败（降级告警，不阻断主事务）",
                extra={"alert": ALERT_SIEM_DELIVERY_FAILED, "reason": type(exc).__name__},
            )
            return SiemDeliveryResult(False, None, type(exc).__name__)
        delivered = 200 <= status < 300
        if not delivered:
            logger.warning(
                "SIEM Webhook 返回非 2xx（降级告警，不阻断主事务）",
                extra={"alert": ALERT_SIEM_DELIVERY_FAILED, "status_code": status},
            )
        return SiemDeliveryResult(delivered, status, "delivered" if delivered else "http_error")

    def send(self, event: Mapping[str, Any]) -> SiemDeliveryResult:
        result = self._deliver(event)
        if not result.delivered and self._spool is not None:
            try:
                self._spool.append(
                    {"kind": "siem", "url": self._url, "event": dict(event)}
                )
            except Exception as exc:  # noqa: BLE001 - 落盘失败仅告警，不阻断
                logger.error(
                    "SIEM 失败事件写入 Spool 失败（fail-closed 告警）",
                    extra={"alert": ALERT_SIEM_DELIVERY_FAILED, "reason": type(exc).__name__},
                )
        return result

    def flush_pending(self) -> dict[str, Any]:
        """按 FIFO 回放 Spool 中的 SIEM 失败事件；成功才 ack，支持重启续传。"""

        spool = self._spool
        if spool is None:
            return {"flushed": 0, "failed": 0, "pending": 0}
        flushed = 0
        failed = 0
        for entry in spool.peek(limit=10_000):
            payload = entry.payload if isinstance(entry.payload, Mapping) else {}
            if str(payload.get("kind", "")) != "siem":
                continue
            event = payload.get("event")
            if not isinstance(event, Mapping):
                spool.ack(entry.seq)
                continue
            result = self._deliver(event)
            if result.delivered:
                spool.ack(entry.seq)
                flushed += 1
            else:
                failed += 1
        return {"flushed": flushed, "failed": failed, "pending": spool.pending_count()}


def build_siem_sender(settings: Any) -> SiemWebhookSender | None:
    """按 Settings 构建 SIEM 投递器；未配置 URL 时返回 None。"""

    url = getattr(settings, "siem_webhook_url", None)
    if not url:
        return None
    secret = getattr(settings, "siem_webhook_secret", None)
    secret_value = (
        secret.get_secret_value() if hasattr(secret, "get_secret_value") else str(secret or "")
    )
    spool = None
    spool_dir = getattr(settings, "telemetry_spool_dir", None)
    if spool_dir:
        from core.audit.spool import BoundedDiskSpool

        spool = BoundedDiskSpool(str(spool_dir))
    return SiemWebhookSender(
        str(url),
        secret_value,
        timeout_s=float(getattr(settings, "otel_export_timeout_s", 10.0) or 10.0),
        allowlist=getattr(settings, "byok_allowed_hosts", ()) or (),
        allow_http=bool(getattr(settings, "byok_allow_http", False)),
        spool=spool,
    )


__all__ = [
    "ALERT_OTEL_EXPORT_FAILED",
    "ALERT_SIEM_DELIVERY_FAILED",
    "ALLOWED_ATTRIBUTES",
    "MAX_SPANS",
    "Span",
    "SpanRecorder",
    "SiemDeliveryResult",
    "SiemWebhookSender",
    "TRACER",
    "build_siem_sender",
    "export_otlp",
    "flush_pending",
]
