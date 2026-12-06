"""P2-T1 单元测试：OpenAI 兼容适配器的**流式读取**与超时中止。

为什么需要它（实测根因）：非流式请求在网关超时后仍会在服务端把输出生成完，
本地单 worker 端点被占住，后续调用级联超时。流式 + 读循环内的墙钟判定能在
超时时**关闭连接**，让端点中止生成。

覆盖：

1. SSE 分块拼接 content、`usage` 取自末尾块、`finish_reason` 透传；
2. 超过墙钟上限 → `MODEL_TIMEOUT`（而不是空内容/格式错误）；
3. 非 2xx → `MODEL_CALL_FAILED` 且带 status_code；
4. 非流式（默认）行为不变：请求体里不出现 `stream`。
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import pytest

from core.errors import ModelCallFailedError, ModelTimeoutError
from core.models.adapters.openai_compat import OpenAICompatibleAdapter
from core.models.contracts import ModelMessage, ModelRequest

_SSE = (
    b'data: {"choices":[{"delta":{"content":"{\\"ok\\":"},"finish_reason":null}]}\n\n'
    b'data: {"choices":[{"delta":{"content":"true}"},"finish_reason":"stop"}]}\n\n'
    b'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3,"total_tokens":10}}\n\n'
    b"data: [DONE]\n\n"
)


def _request() -> ModelRequest:
    return ModelRequest(
        messages=[ModelMessage(role="user", content="ping")],
        response_format="json",
        max_tokens=64,
    )


def _adapter(handler: Any, **kwargs: Any) -> OpenAICompatibleAdapter:
    return OpenAICompatibleAdapter(
        model_name="stub",
        base_url="http://stub.local/v1",
        api_key="k",
        http_timeout_s=kwargs.pop("http_timeout_s", 30.0),
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


def test_streaming_concatenates_deltas_and_usage() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, content=_SSE)

    response = _adapter(handler, stream=True).complete(_request())

    assert response.text == '{"ok":true}'
    assert response.usage.total_tokens == 10
    assert response.finish_reason == "stop"
    assert seen["body"]["stream"] is True
    assert seen["body"]["stream_options"] == {"include_usage": True}


def test_non_streaming_body_has_no_stream_flag() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": "ok"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    response = _adapter(handler).complete(_request())

    assert response.text == "ok"
    assert "stream" not in seen["body"]


def test_streaming_deadline_raises_timeout() -> None:
    """墙钟上限极小 → 读循环第一行即判超时（证明 deadline 生效，而非静默读完）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_SSE)

    adapter = _adapter(handler, stream=True, http_timeout_s=1e-9)
    with pytest.raises(ModelTimeoutError) as excinfo:
        adapter.complete(_request())
    assert excinfo.value.code.value == "MODEL_TIMEOUT"


def test_streaming_non_2xx_is_call_failed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"boom")

    adapter = _adapter(handler, stream=True)
    with pytest.raises(ModelCallFailedError) as excinfo:
        adapter.complete(_request())
    assert excinfo.value.details["status_code"] == 500


def test_streaming_empty_content_is_failed_not_hallucinated() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"data: [DONE]\n\n")

    adapter = _adapter(handler, stream=True)
    with pytest.raises(ModelCallFailedError):
        adapter.complete(_request())

def test_streaming_missing_done_raises_sse_truncated() -> None:
    """未收到 [DONE] 的半截断流必须判为 SSE_TRUNCATED，不得把半截内容当成功。"""

    truncated = (
        b'data: {"choices":[{"delta":{"content":"{\\"ok\\":"},"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"true}"},"finish_reason":null}]}\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=truncated)

    adapter = _adapter(handler, stream=True)
    with pytest.raises(ModelCallFailedError) as excinfo:
        adapter.complete(_request())
    assert excinfo.value.details["reason"] == "SSE_TRUNCATED"


def _ok_json() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        },
    )


def test_retry_after_header_extends_backoff() -> None:
    """429 携带整数 `Retry-After` 时，实际休眠不得小于该值（FIX-02B）。"""
    calls = {"n": 0}
    slept: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, content=b"slow down")
        return _ok_json()

    adapter = _adapter(handler, sleep_fn=slept.append, jitter_fn=lambda: 1.0)
    response = adapter.complete(_request())

    assert response.text == "ok"
    assert calls["n"] == 2
    assert slept and slept[0] >= 3.0


def test_equal_jitter_bounds_delay_between_half_and_full() -> None:
    """Equal Jitter：jitter=0 → base/2，jitter=1 → base，差异仅来自注入的抖动。"""
    base_delay = 0.5  # _RETRY_BASE_S

    def run(jitter: float) -> float:
        slept: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, content=b"busy")

        adapter = _adapter(
            handler,
            max_retries=1,
            sleep_fn=slept.append,
            jitter_fn=lambda: jitter,
            http_timeout_s=30.0,
        )
        with pytest.raises(ModelCallFailedError):
            adapter.complete(_request())
        assert len(slept) == 1
        return slept[0]

    assert run(0.0) == pytest.approx(base_delay / 2)
    assert run(1.0) == pytest.approx(base_delay)


def test_streaming_429_is_retried_before_streaming() -> None:
    """流式路径建连阶段遇 429 同样重试，重试前关闭旧响应（FIX-02B）。"""
    calls = {"n": 0}
    slept: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, content=b"")
        return httpx.Response(200, content=_SSE)

    adapter = _adapter(
        handler, stream=True, sleep_fn=slept.append, jitter_fn=lambda: 1.0
    )
    response = adapter.complete(_request())

    assert calls["n"] == 2
    assert response.text == '{"ok":true}'
    assert slept == [1.0]


def test_retry_never_sleeps_past_wall_clock_budget() -> None:
    """`Retry-After` 超过剩余墙钟预算时只睡到预算边界，绝不突破超时上限。"""
    slept: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "30"}, content=b"busy")

    def record_and_sleep(seconds: float) -> None:
        slept.append(seconds)
        time.sleep(seconds)

    adapter = _adapter(
        handler,
        http_timeout_s=0.2,
        max_retries=3,
        sleep_fn=record_and_sleep,
        jitter_fn=lambda: 1.0,
    )
    with pytest.raises(ModelCallFailedError):
        adapter.complete(_request())

    assert len(slept) == 1
    assert slept[0] <= 0.2 + 0.05
