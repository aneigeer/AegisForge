"""OpenAI 兼容（/chat/completions）HTTP 适配器。

只发送 messages/model/temperature/max_tokens 与必要参数；不发送任何数据库
凭据。错误细节只保留 status_code 与脱敏后的响应摘要。
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Callable
from typing import Any

import httpx

from core.errors import (
    ModelCallFailedError,
    ModelOutputInvalidError,
    ModelTimeoutError,
    ModelUnavailableError,
)
from core.logging import redact_text
from core.models.adapters.base import ModelAdapter
from core.models.contracts import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelUsage,
    ToolCallItem,
)

#: P1-BYOK-T3：协议档位（严格 → 宽松），仅"端点明确拒绝"时逐级下降。
_PROTOCOL_TIERS: tuple[str, ...] = ("json_schema", "json_object", "prompt_json")

#: 端点拒绝 response_format 时常见的状态码与文本线索（用于判定是否降级）。
_SCHEMA_REJECT_STATUS: frozenset[int] = frozenset({400, 404, 415, 422})
_SCHEMA_REJECT_HINTS: tuple[str, ...] = (
    "response_format",
    "json_schema",
    "schema",
    "json mode",
    "unsupported",
    "not support",
)

#: 可重试状态码（429 限流 / 503 不可用），退避受墙钟预算约束。
_RETRYABLE_STATUS: frozenset[int] = frozenset({429, 503})
_RETRY_BASE_S: float = 0.5

_PREVIEW_LIMIT = 200
_UNAUTHORIZED_STATUS = {401, 403}


def _parse_retry_after_seconds(response: httpx.Response) -> float | None:
    """仅解析整数秒形式的 `Retry-After`；HTTP-date 或非法值一律忽略。"""
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    value = raw.strip()
    try:
        seconds = int(value)
    except ValueError:
        return None
    return float(seconds) if seconds >= 0 else None


def _serialize_message(message: ModelMessage) -> dict[str, Any]:
    """把 ModelMessage 序列化为 OpenAI 兼容消息体（含原生 tool_calls / tool 结果字段）。"""
    item: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.tool_calls:
        item["tool_calls"] = [
            {
                "id": call.id or f"call_{index}",
                "type": "function",
                "function": {
                    "name": call.tool_name,
                    "arguments": json.dumps(call.arguments, ensure_ascii=False, default=str),
                },
            }
            for index, call in enumerate(message.tool_calls)
        ]
    if message.tool_call_id:
        item["tool_call_id"] = message.tool_call_id
    if message.name:
        item["name"] = message.name
    return item


def _parse_tool_call_items(raw_calls: Any, *, status_code: int) -> list[ToolCallItem]:
    """解析 OpenAI 兼容原生 tool_calls；参数非合法 JSON 对象即 fail closed。"""
    if raw_calls is None:
        return []
    if not isinstance(raw_calls, list):
        raise ModelOutputInvalidError(
            "模型返回的 tool_calls 不是数组",
            details={"provider": "openai_compat", "status_code": status_code, "reason": "TOOL_CALLS_MALFORMED"},
        )
    items: list[ToolCallItem] = []
    for index, raw in enumerate(raw_calls):
        if not isinstance(raw, dict):
            raise ModelOutputInvalidError(
                "模型返回的 tool_call 条目不是对象",
                details={"provider": "openai_compat", "status_code": status_code, "call_index": index},
            )
        call_id = str(raw.get("id") or "")
        function = raw.get("function")
        if not isinstance(function, dict):
            raise ModelOutputInvalidError(
                "模型返回的 tool_call 缺少 function 字段",
                details={"provider": "openai_compat", "status_code": status_code, "call_index": index},
            )
        name = function.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ModelOutputInvalidError(
                "模型返回的 tool_call 缺少工具名",
                details={"provider": "openai_compat", "status_code": status_code, "call_index": index},
            )
        raw_arguments = function.get("arguments")
        if raw_arguments is None or raw_arguments == "":
            arguments: dict[str, Any] = {}
        elif isinstance(raw_arguments, dict):
            arguments = dict(raw_arguments)
        elif isinstance(raw_arguments, str):
            try:
                parsed = json.loads(raw_arguments)
            except json.JSONDecodeError:
                raise ModelOutputInvalidError(
                    "原生 tool_call 的 arguments 不是合法 JSON",
                    details={
                        "provider": "openai_compat",
                        "status_code": status_code,
                        "tool_name": name,
                        "call_index": index,
                        "reason": "ARGUMENT_JSON_INVALID",
                        "arguments_preview": redact_text(raw_arguments[:_PREVIEW_LIMIT]),
                    },
                ) from None
            if not isinstance(parsed, dict):
                raise ModelOutputInvalidError(
                    "原生 tool_call 的 arguments 必须是 JSON 对象",
                    details={
                        "provider": "openai_compat",
                        "status_code": status_code,
                        "tool_name": name,
                        "call_index": index,
                        "reason": "ARGUMENT_NOT_OBJECT",
                    },
                )
            arguments = parsed
        else:
            raise ModelOutputInvalidError(
                "原生 tool_call 的 arguments 类型非法",
                details={
                    "provider": "openai_compat",
                    "status_code": status_code,
                    "tool_name": name,
                    "call_index": index,
                    "reason": "ARGUMENT_TYPE_INVALID",
                },
            )
        items.append(ToolCallItem(id=call_id, tool_name=name.strip(), arguments=arguments))
    return items


def _accumulate_tool_call_delta(
    accumulator: dict[int, dict[str, Any]], delta: dict[str, Any]
) -> None:
    """累加流式 SSE 中的 tool_calls 增量（arguments 为分片字符串）。"""
    raw_calls = delta.get("tool_calls")
    if not isinstance(raw_calls, list):
        return
    for position, item in enumerate(raw_calls):
        if not isinstance(item, dict):
            continue
        index = item.get("index")
        if not isinstance(index, int):
            index = position
        slot = accumulator.setdefault(
            index, {"id": "", "name": "", "arguments": "", "arguments_obj": None}
        )
        if isinstance(item.get("id"), str) and item["id"]:
            slot["id"] = item["id"]
        function = item.get("function")
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        if isinstance(name, str) and name:
            if not slot["name"]:
                slot["name"] = name
            elif not slot["name"].endswith(name):
                slot["name"] += name
        arguments = function.get("arguments")
        if isinstance(arguments, str):
            slot["arguments"] += arguments
        elif isinstance(arguments, dict):
            slot["arguments_obj"] = dict(arguments)


def _flush_stream_tool_calls(
    accumulator: dict[int, dict[str, Any]], *, status_code: int
) -> list[ToolCallItem]:
    """把流式累加结果转为 ToolCallItem 列表。"""
    if not accumulator:
        return []
    raw_calls: list[dict[str, Any]] = []
    for index in sorted(accumulator):
        slot = accumulator[index]
        args_value: Any = slot["arguments"]
        if slot.get("arguments_obj") is not None and not args_value:
            args_value = slot["arguments_obj"]
        raw_calls.append(
            {
                "id": slot.get("id") or f"call_{index}",
                "function": {"name": slot.get("name") or "", "arguments": args_value},
            }
        )
    return _parse_tool_call_items(raw_calls, status_code=status_code)


class OpenAICompatibleAdapter(ModelAdapter):
    provider = "openai_compat"
    adapter_version = "0.1.0"
    supports_native_tools = True

    def __init__(
        self,
        model_name: str,
        base_url: str,
        api_key: str,
        *,
        http_timeout_s: float = 30.0,
        transport: httpx.BaseTransport | None = None,
        stream: bool = False,
        extra_headers: dict[str, str] | None = None,
        verify: bool | str = True,
        auth_header: str = "bearer",
        protocol: str = "auto",
        max_retries: int = 2,
        ssrf_guard: "object | None" = None,
        jitter_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.model_name = model_name
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._http_timeout_s = http_timeout_s
        # P2-T1：流式读取（opt-in）。非流式请求在网关超时后仍会在服务端把输出生成完，
        # 单 worker 端点会被拖住；流式 + 显式 deadline 才能在超时时**真正断开**连接。
        self._stream = bool(stream)
        # P1-BYOK-T3：企业网关常需要自定义头 / 私有 CA；协议档位用于自动降级。
        self._extra_headers = dict(extra_headers or {})
        self._auth_header = "api-key" if auth_header == "api-key" else "bearer"
        self._protocol = protocol if protocol in _PROTOCOL_TIERS + ("auto",) else "auto"
        self._protocol_index = 0
        self._max_retries = max(int(max_retries), 0)
        # FIX-02B：退避的随机性与休眠可注入，便于确定性单测（默认随机/真实休眠）。
        self._jitter_fn = jitter_fn or random.random
        self._sleep_fn = sleep_fn or time.sleep
        # P1-BYOK-T2：连接前再校验一次（防 DNS rebinding）；注册期已校验，属纵深防御。
        self._ssrf_guard = ssrf_guard
        self._transport = transport
        self._verify = verify
        self._closed = False
        self._client = httpx.Client(
            timeout=http_timeout_s, transport=transport, verify=verify
        )
        # 异步客户端按需惰性创建，避免仅同步路径使用时多占连接池/fd。
        self._async_client: httpx.AsyncClient | None = None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._client.close()
        except Exception:  # noqa: BLE001 - 重复关闭/解释器退出不得影响调用方
            pass

    async def aclose(self) -> None:
        """异步释放连接池（幂等，可重复调用）。"""
        client, self._async_client = self._async_client, None
        if client is not None:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001 - 关闭失败不得影响主流程
                pass
        # 同步客户端同样释放；close() 自身幂等。
        self.close()

    def _get_async_client(self) -> httpx.AsyncClient:
        if self._async_client is None:
            self._async_client = httpx.AsyncClient(
                timeout=self._http_timeout_s,
                transport=self._transport,  # type: ignore[arg-type]
                verify=self._verify,
            )
        return self._async_client

    def complete(self, request: ModelRequest) -> ModelResponse:
        started = time.perf_counter()
        if self._ssrf_guard is not None:
            self._ssrf_guard(self._base_url)
        tiers = self._tiers()
        last_error: ModelCallFailedError | None = None
        for index in range(self._protocol_index, len(tiers)):
            tier = tiers[index]
            body = self._body_for(request, tier)
            try:
                if self._stream:
                    response = self._complete_streaming(request, body, started)
                else:
                    response = self._complete_plain(request, body, started)
            except ModelCallFailedError as exc:
                if not self._should_downgrade(exc, tier, index, tiers):
                    raise
                last_error = exc
                # 记住降级位置：后续同类调用直接从可用档位开始，避免每次先撞一次 400。
                self._protocol_index = index + 1
                continue
            self._protocol_index = index
            return response
        if last_error is not None:
            raise last_error
        raise ModelCallFailedError(
            "协议协商失败：没有任何可用档位",
            details={"provider": self.provider, "model_version": self.model_version},
        )

    async def acomplete(self, request: ModelRequest) -> ModelResponse:
        """原生异步 /chat/completions 调用（httpx.AsyncClient，非阻塞、可取消）。"""
        started = time.perf_counter()
        if self._ssrf_guard is not None:
            self._ssrf_guard(self._base_url)
        tiers = self._tiers()
        last_error: ModelCallFailedError | None = None
        for index in range(self._protocol_index, len(tiers)):
            tier = tiers[index]
            body = self._body_for(request, tier)
            try:
                if self._stream:
                    response = await self._acomplete_streaming(request, body, started)
                else:
                    response = await self._acomplete_plain(request, body, started)
            except ModelCallFailedError as exc:
                if not self._should_downgrade(exc, tier, index, tiers):
                    raise
                last_error = exc
                self._protocol_index = index + 1
                continue
            self._protocol_index = index
            return response
        if last_error is not None:
            raise last_error
        raise ModelCallFailedError(
            "协议协商失败：没有任何可用档位",
            details={"provider": self.provider, "model_version": self.model_version},
        )

    def _tiers(self) -> tuple[str, ...]:
        if self._protocol != "auto":
            return (self._protocol,)
        return _PROTOCOL_TIERS

    def _should_downgrade(
        self,
        exc: ModelCallFailedError,
        tier: str,
        index: int,
        tiers: tuple[str, ...],
    ) -> bool:
        """仅在"端点明确拒绝该 response_format"时降级；其余错误原样失败。"""
        if tier == "prompt_json" or index + 1 >= len(tiers):
            return False
        status = exc.details.get("status_code")
        if status not in _SCHEMA_REJECT_STATUS:
            return False
        preview = str(exc.details.get("response_preview") or "").lower()
        return any(token in preview for token in _SCHEMA_REJECT_HINTS)

    def _body_for(self, request: ModelRequest, tier: str) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": request.model or self.model_name,
            "messages": [_serialize_message(message) for message in request.messages],
            "temperature": request.temperature,
        }
        if request.max_tokens is not None:
            body["max_tokens"] = request.max_tokens
        if request.tools:
            body["tools"] = request.tools
        if request.tool_choice is not None:
            body["tool_choice"] = request.tool_choice
        if request.response_schema and tier == "json_schema":
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": str(request.response_schema.get("title") or "output"),
                    "schema": request.response_schema,
                    "strict": True,
                },
            }
        elif request.response_format == "json" and tier in {"json_schema", "json_object"}:
            body["response_format"] = {"type": "json_object"}
        # prompt_json 档：不带 response_format，靠提示词约束 + 网关侧围栏剥离。
        return body

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._auth_header == "api-key":
            headers["api-key"] = self._api_key
        else:
            headers["Authorization"] = f"Bearer {self._api_key}"
        headers.update(self._extra_headers)
        return headers

    def _post(self, body: dict[str, Any]) -> httpx.Response:
        """非流式 POST；429/503 的退避重试与流式路径共享 `_send_with_retry`。"""
        deadline = time.perf_counter() + float(self._http_timeout_s)
        return self._send_with_retry(body, stream=False, deadline=deadline)

    def _compute_retry_delay(
        self, attempt: int, response: httpx.Response, deadline: float
    ) -> float:
        """Equal Jitter 退避（含整数 `Retry-After` 与墙钟预算）。

        返回本次应休眠的秒数；返回 ``0`` 表示"不再重试"——要么状态码不可重试、
        要么已达到 `max_retries`、要么墙钟预算已耗尽（此时调用方应按原状态码失败）。
        """
        if response.status_code not in _RETRYABLE_STATUS or attempt >= self._max_retries:
            return 0.0
        remaining = deadline - time.perf_counter()
        if remaining <= 0.0:
            return 0.0
        base = _RETRY_BASE_S * (2**attempt)
        half = base / 2.0
        delay = half + half * float(self._jitter_fn())
        retry_after = _parse_retry_after_seconds(response)
        if retry_after is not None:
            delay = max(delay, retry_after)
        return min(delay, remaining)

    def _send_with_retry(
        self, request: dict[str, Any], *, stream: bool, deadline: float
    ) -> httpx.Response:
        """发起一次 /chat/completions 请求，并在 429/503 上做有界退避重试。

        同步与流式路径共用：`stream=False` 返回已读完整响应；`stream=True` 返回
        未关闭的流式响应，由调用方读取后 `close()`（建连期的 429/503 仍会重试）。
        """
        url = f"{self._base_url}/chat/completions"
        attempt = 0
        while True:
            http_request = self._client.build_request(
                "POST", url, headers=self._headers(), json=request
            )
            try:
                response = self._client.send(http_request, stream=stream)
            except httpx.TimeoutException:
                raise ModelTimeoutError(
                    "模型服务响应超时",
                    details={
                        "provider": self.provider,
                        "model_version": self.model_version,
                        "timeout_s": self._http_timeout_s,
                    },
                ) from None
            except httpx.TransportError:
                raise ModelUnavailableError(
                    "模型服务不可达",
                    details={"provider": self.provider, "model_version": self.model_version},
                ) from None
            delay = self._compute_retry_delay(attempt, response, deadline)
            if delay <= 0.0:
                return response
            response.close()
            attempt += 1
            self._sleep_fn(delay)

    async def _asend_with_retry(
        self, request: dict[str, Any], *, stream: bool, deadline: float
    ) -> httpx.Response:
        """异步版 `_send_with_retry`：429/503 有界退避，取消/超时立即释放连接。"""
        url = f"{self._base_url}/chat/completions"
        client = self._get_async_client()
        attempt = 0
        while True:
            http_request = client.build_request(
                "POST", url, headers=self._headers(), json=request
            )
            try:
                response = await client.send(http_request, stream=stream)
            except httpx.TimeoutException:
                raise ModelTimeoutError(
                    "模型服务响应超时",
                    details={
                        "provider": self.provider,
                        "model_version": self.model_version,
                        "timeout_s": self._http_timeout_s,
                    },
                ) from None
            except httpx.TransportError:
                raise ModelUnavailableError(
                    "模型服务不可达",
                    details={"provider": self.provider, "model_version": self.model_version},
                ) from None
            delay = self._compute_retry_delay(attempt, response, deadline)
            if delay <= 0.0:
                return response
            await response.aclose()
            attempt += 1
            remaining = deadline - time.perf_counter()
            delay_sleep = min(delay, max(remaining, 0.0))
            if self._sleep_fn is not time.sleep:
                await asyncio.to_thread(self._sleep_fn, delay_sleep)
            else:
                await asyncio.sleep(delay_sleep)

    def _parse_plain_payload(
        self, payload: dict[str, Any], *, status_code: int
    ) -> tuple[str, list[ToolCallItem], ModelUsage, str | None]:
        """解析非流式 /chat/completions JSON：允许 content 为空但存在 tool_calls。"""
        choice = payload["choices"][0]
        message = choice["message"]
        if not isinstance(message, dict):
            raise ValueError("message 不是对象")
        raw_content = message.get("content")
        if raw_content is None:
            text = ""
        elif isinstance(raw_content, str):
            text = raw_content
        else:
            raise ValueError("content 不是字符串")
        tool_calls = _parse_tool_call_items(
            message.get("tool_calls"), status_code=status_code
        )
        if not text.strip() and not tool_calls:
            raise ValueError("content 为空且无 tool_calls")
        usage_payload = payload.get("usage") or {}
        usage = ModelUsage(
            prompt_tokens=int(usage_payload.get("prompt_tokens") or 0),
            completion_tokens=int(usage_payload.get("completion_tokens") or 0),
            total_tokens=int(usage_payload.get("total_tokens") or 0),
        )
        finish_reason = choice.get("finish_reason")
        return (
            text,
            tool_calls,
            usage,
            finish_reason if isinstance(finish_reason, str) else None,
        )

    def _complete_plain(
        self, request: ModelRequest, body: dict[str, Any], started: float
    ) -> ModelResponse:
        response = self._post(body)
        preview = redact_text(response.text[:_PREVIEW_LIMIT])

        if response.status_code in _UNAUTHORIZED_STATUS:
            raise ModelUnavailableError(
                "模型服务鉴权失败",
                details={
                    "provider": self.provider,
                    "model_version": self.model_version,
                    "status_code": response.status_code,
                },
            )
        if not 200 <= response.status_code < 300:
            raise ModelCallFailedError(
                "模型服务返回非 2xx 状态",
                details={
                    "provider": self.provider,
                    "model_version": self.model_version,
                    "status_code": response.status_code,
                    "response_preview": preview,
                },
            )

        try:
            payload = response.json()
            text, tool_calls, usage, finish_reason = self._parse_plain_payload(
                payload, status_code=response.status_code
            )
        except (KeyError, IndexError, TypeError, ValueError):
            raise ModelCallFailedError(
                "模型服务响应格式非法",
                details={
                    "provider": self.provider,
                    "model_version": self.model_version,
                    "status_code": response.status_code,
                    "response_preview": preview,
                },
            ) from None

        return self.make_response(
            text,
            request,
            usage=usage,
            finish_reason=finish_reason,
            started=started,
            tool_calls=tool_calls,
        )

    async def _acomplete_plain(
        self, request: ModelRequest, body: dict[str, Any], started: float
    ) -> ModelResponse:
        deadline = time.perf_counter() + float(self._http_timeout_s)
        response: httpx.Response | None = None
        try:
            response = await self._asend_with_retry(
                body, stream=False, deadline=deadline
            )
            preview = redact_text(response.text[:_PREVIEW_LIMIT])
            if response.status_code in _UNAUTHORIZED_STATUS:
                raise ModelUnavailableError(
                    "模型服务鉴权失败",
                    details={
                        "provider": self.provider,
                        "model_version": self.model_version,
                        "status_code": response.status_code,
                    },
                )
            if not 200 <= response.status_code < 300:
                raise ModelCallFailedError(
                    "模型服务返回非 2xx 状态",
                    details={
                        "provider": self.provider,
                        "model_version": self.model_version,
                        "status_code": response.status_code,
                        "response_preview": preview,
                    },
                )
            try:
                payload = response.json()
                text, tool_calls, usage, finish_reason = self._parse_plain_payload(
                    payload, status_code=response.status_code
                )
            except (KeyError, IndexError, TypeError, ValueError):
                raise ModelCallFailedError(
                    "模型服务响应格式非法",
                    details={
                        "provider": self.provider,
                        "model_version": self.model_version,
                        "status_code": response.status_code,
                        "response_preview": preview,
                    },
                ) from None
            return self.make_response(
                text,
                request,
                usage=usage,
                finish_reason=finish_reason,
                started=started,
                tool_calls=tool_calls,
            )
        finally:
            if response is not None:
                try:
                    await response.aclose()
                except Exception:  # noqa: BLE001 - 关闭失败不得覆盖主结果
                    pass

    def _complete_streaming(
        self, request: ModelRequest, body: dict[str, Any], started: float
    ) -> ModelResponse:
        """流式读取 SSE：逐块拼接 content，超 deadline 立即抛错以关闭连接。

        与 OpenAI 兼容约定一致：`data: {json}` 行、`data: [DONE]` 结束；
        `stream_options.include_usage=true` 时末尾块带 `usage`。
        """
        payload_body = dict(body)
        payload_body["stream"] = True
        payload_body["stream_options"] = {"include_usage": True}
        deadline = started + float(self._http_timeout_s)

        chunks: list[str] = []
        tool_call_acc: dict[int, dict[str, Any]] = {}
        usage_payload: dict[str, Any] = {}
        finish_reason: str | None = None
        done_seen = False
        response: httpx.Response | None = None
        try:
            response = self._send_with_retry(payload_body, stream=True, deadline=deadline)
            if response.status_code in _UNAUTHORIZED_STATUS:
                response.read()
                raise ModelUnavailableError(
                    "模型服务鉴权失败",
                    details={
                        "provider": self.provider,
                        "model_version": self.model_version,
                        "status_code": response.status_code,
                    },
                )
            if not 200 <= response.status_code < 300:
                raw = response.read()
                preview = redact_text(raw[: _PREVIEW_LIMIT].decode("utf-8", "replace"))
                raise ModelCallFailedError(
                    "模型服务返回非 2xx 状态",
                    details={
                        "provider": self.provider,
                        "model_version": self.model_version,
                        "status_code": response.status_code,
                        "response_preview": preview,
                    },
                )
            for line in response.iter_lines():
                # 关键：墙钟判定放在**读循环内**；抛错即关闭连接，端点侧随之中止生成
                # （不再占用单 worker 队列）。
                if time.perf_counter() > deadline:
                    raise ModelTimeoutError(
                        "模型服务响应超时（流式读取超过墙钟上限）",
                        details={
                            "provider": self.provider,
                            "model_version": self.model_version,
                            "timeout_s": self._http_timeout_s,
                            "partial_chars": sum(len(item) for item in chunks),
                        },
                    )
                if not line:
                    continue
                text_line = line.strip()
                if not text_line.startswith("data:"):
                    continue
                data = text_line[5:].strip()
                if data == "[DONE]":
                    done_seen = True
                    break
                try:
                    payload = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if isinstance(payload.get("usage"), dict):
                    usage_payload = payload["usage"]
                for choice in payload.get("choices") or []:
                    delta = choice.get("delta") or {}
                    content = delta.get("content")
                    if isinstance(content, str):
                        chunks.append(content)
                    if isinstance(delta, dict):
                        _accumulate_tool_call_delta(tool_call_acc, delta)
                    # FIX-02A：finish_reason 只取首个非空值，不被后续块覆盖。
                    if choice.get("finish_reason") and finish_reason is None:
                        finish_reason = str(choice["finish_reason"])
        except httpx.TimeoutException:
            raise ModelTimeoutError(
                "模型服务响应超时",
                details={
                    "provider": self.provider,
                    "model_version": self.model_version,
                    "timeout_s": self._http_timeout_s,
                },
            ) from None
        except httpx.TransportError:
            raise ModelUnavailableError(
                "模型服务不可达",
                details={"provider": self.provider, "model_version": self.model_version},
            ) from None
        finally:
            if response is not None:
                response.close()

        # FIX-02A：未收到 [DONE] 说明流被半截断，绝不能把半截内容当成功返回。
        if not done_seen:
            raise ModelCallFailedError(
                "模型服务 SSE 流被截断（未收到 [DONE]）",
                details={
                    "provider": self.provider,
                    "model_version": self.model_version,
                    "reason": "SSE_TRUNCATED",
                    "partial_chars": sum(len(item) for item in chunks),
                    "finish_reason": finish_reason,
                },
            )

        text = "".join(chunks)
        tool_calls = _flush_stream_tool_calls(
            tool_call_acc, status_code=response.status_code if response is not None else 200
        )
        if not text.strip() and not tool_calls:
            raise ModelCallFailedError(
                "模型服务未返回任何内容块",
                details={
                    "provider": self.provider,
                    "model_version": self.model_version,
                    "finish_reason": finish_reason,
                },
            )
        usage = ModelUsage(
            prompt_tokens=int(usage_payload.get("prompt_tokens") or 0),
            completion_tokens=int(usage_payload.get("completion_tokens") or 0),
            total_tokens=int(usage_payload.get("total_tokens") or 0),
        )
        return self.make_response(
            text,
            request,
            usage=usage,
            finish_reason=finish_reason or "stop",
            started=started,
            tool_calls=tool_calls,
        )

    async def _acomplete_streaming(
        self, request: ModelRequest, body: dict[str, Any], started: float
    ) -> ModelResponse:
        """异步 SSE 流式读取：与同步路径语义一致，超时/取消立即关闭底层响应。"""
        payload_body = dict(body)
        payload_body["stream"] = True
        payload_body["stream_options"] = {"include_usage": True}
        deadline = started + float(self._http_timeout_s)

        chunks: list[str] = []
        tool_call_acc: dict[int, dict[str, Any]] = {}
        usage_payload: dict[str, Any] = {}
        finish_reason: str | None = None
        done_seen = False
        response: httpx.Response | None = None
        try:
            response = await self._asend_with_retry(
                payload_body, stream=True, deadline=deadline
            )
            if response.status_code in _UNAUTHORIZED_STATUS:
                await response.aread()
                raise ModelUnavailableError(
                    "模型服务鉴权失败",
                    details={
                        "provider": self.provider,
                        "model_version": self.model_version,
                        "status_code": response.status_code,
                    },
                )
            if not 200 <= response.status_code < 300:
                raw = await response.aread()
                preview = redact_text(raw[: _PREVIEW_LIMIT].decode("utf-8", "replace"))
                raise ModelCallFailedError(
                    "模型服务返回非 2xx 状态",
                    details={
                        "provider": self.provider,
                        "model_version": self.model_version,
                        "status_code": response.status_code,
                        "response_preview": preview,
                    },
                )
            async for line in response.aiter_lines():
                if time.perf_counter() > deadline:
                    raise ModelTimeoutError(
                        "模型服务响应超时（流式读取超过墙钟上限）",
                        details={
                            "provider": self.provider,
                            "model_version": self.model_version,
                            "timeout_s": self._http_timeout_s,
                            "partial_chars": sum(len(item) for item in chunks),
                        },
                    )
                if not line:
                    continue
                text_line = line.strip()
                if not text_line.startswith("data:"):
                    continue
                data = text_line[5:].strip()
                if data == "[DONE]":
                    done_seen = True
                    break
                try:
                    payload = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if isinstance(payload.get("usage"), dict):
                    usage_payload = payload["usage"]
                for choice in payload.get("choices") or []:
                    delta = choice.get("delta") or {}
                    content = delta.get("content")
                    if isinstance(content, str):
                        chunks.append(content)
                    if isinstance(delta, dict):
                        _accumulate_tool_call_delta(tool_call_acc, delta)
                    if choice.get("finish_reason") and finish_reason is None:
                        finish_reason = str(choice["finish_reason"])
        except httpx.TimeoutException:
            raise ModelTimeoutError(
                "模型服务响应超时",
                details={
                    "provider": self.provider,
                    "model_version": self.model_version,
                    "timeout_s": self._http_timeout_s,
                },
            ) from None
        except httpx.TransportError:
            raise ModelUnavailableError(
                "模型服务不可达",
                details={"provider": self.provider, "model_version": self.model_version},
            ) from None
        finally:
            if response is not None:
                try:
                    await response.aclose()
                except Exception:  # noqa: BLE001 - 关闭失败不得覆盖主结果
                    pass

        if not done_seen:
            raise ModelCallFailedError(
                "模型服务 SSE 流被截断（未收到 [DONE]）",
                details={
                    "provider": self.provider,
                    "model_version": self.model_version,
                    "reason": "SSE_TRUNCATED",
                    "partial_chars": sum(len(item) for item in chunks),
                    "finish_reason": finish_reason,
                },
            )

        text = "".join(chunks)
        tool_calls = _flush_stream_tool_calls(
            tool_call_acc, status_code=response.status_code if response is not None else 200
        )
        if not text.strip() and not tool_calls:
            raise ModelCallFailedError(
                "模型服务未返回任何内容块",
                details={
                    "provider": self.provider,
                    "model_version": self.model_version,
                    "finish_reason": finish_reason,
                },
            )
        usage = ModelUsage(
            prompt_tokens=int(usage_payload.get("prompt_tokens") or 0),
            completion_tokens=int(usage_payload.get("completion_tokens") or 0),
            total_tokens=int(usage_payload.get("total_tokens") or 0),
        )
        return self.make_response(
            text,
            request,
            usage=usage,
            finish_reason=finish_reason or "stop",
            started=started,
            tool_calls=tool_calls,
        )


__all__ = ["OpenAICompatibleAdapter"]
