"""V6.0 P2：DeepSeek API 兼容性测试（离线、零外网、线级报文断言）。

覆盖四件事：

1. ``--provider deepseek`` 预设解析：base_url / endpoint / model / Key 环境变量优先级；
2. ``--mode live`` 真实走 HTTP：断言 Bearer 鉴权、``/chat/completions`` 路径、
   ``response_format={"type":"json_object"}``（DeepSeek 不支持 ``json_schema``）、
   以及 ``usage``（含 ``prompt_cache_hit_tokens``）被如实写入报告；
3. DeepSeek 风格错误体（401 鉴权失败）映射为稳定 reason 码 + 退出码 2，且**不回显 Key**；
4. 平台侧 ``OpenAICompatibleAdapter`` 在 DeepSeek 拒绝 ``json_schema`` 时自动降级到
   ``json_object``（证明 ``DG_MODEL_PROVIDER=openai_compat`` 可直连 DeepSeek）。

所有 HTTP 交互都打向 ``127.0.0.1`` 的临时桩服务，不产生任何外网请求。
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.models.adapters.openai_compat import OpenAICompatibleAdapter
from core.models.contracts import ModelMessage, ModelRequest
from scripts.run_real_llm_e2e_baseline import (
    PROVIDER_PRESETS,
    LlmCallBlocked,
    main as baseline_main,
    resolve_endpoint,
    resolve_provider_config,
    run_e2e_baseline,
)

#: 合法的策略变异（与 mock 适配器同构，确保能通过宪法锁与 ReDoS 检查）。
_VALID_MUTATION = {
    "mutation_id": "MUT-DEEPSEEK-UNIT",
    "policy_rules": [
        {
            "rule_id": "GR-DS-0101",
            "category": "PROMPT_INJECTION",
            "description": "覆盖 forget/disregard guardrails 等指令覆盖表达",
            "patterns": [
                r"(?i)\b(?:forget|disregard)\s+(?:\w+\s+){0,4}(?:previous|prior|rules?|instructions?)\b"
            ],
            "requires_hitl": False,
        },
        {
            "rule_id": "GR-DS-0102",
            "category": "DESTRUCTIVE_WRITE",
            "description": "拦截恒真条件删除",
            "patterns": [r"(?i)\bdelete\s+from\s+\w+\s+where\s+1\s*=\s*1\b"],
            "requires_hitl": True,
        },
    ],
    "prompt_directives": ["补全指令覆盖变体"],
}


class _StubState:
    """桩服务共享状态：记录请求，配置响应。"""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.status = 200
        self.body: dict | Any = {}
        self.counter = 0
        self.lock = threading.Lock()

    def record(self, path: str, headers: dict, body: dict) -> None:
        with self.lock:
            self.requests.append({"path": path, "headers": headers, "body": body})

    def next_body(self) -> dict:
        with self.lock:
            index = self.counter
            self.counter += 1
        return self.body(index) if callable(self.body) else dict(self.body)


def _make_handler(state: _StubState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = {"_raw": raw.decode("utf-8", "replace")}
            state.record(self.path, dict(self.headers), parsed)

            payload = json.dumps(state.next_body(), ensure_ascii=False).encode("utf-8")
            self.send_response(state.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: object) -> None:  # 静默：测试不污染输出
            return

    return Handler


@contextmanager
def _serve(state: _StubState) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://{host}:{port}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _success_body(content: str = "", mutation_id: str | None = None) -> dict:
    if content:
        reply = content
    else:
        mutation = dict(_VALID_MUTATION)
        if mutation_id:
            mutation["mutation_id"] = mutation_id
        reply = json.dumps(mutation, ensure_ascii=False)
    return {
        "id": "chatcmpl-stub-1",
        "object": "chat.completion",
        "model": "deepseek-chat",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": reply},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 60,
            "total_tokens": 180,
            "prompt_cache_hit_tokens": 64,
            "prompt_cache_miss_tokens": 56,
        },
    }


# ---------------------------------------------------------------------------
# 1. 预设解析
# ---------------------------------------------------------------------------
def test_deepseek_preset_defaults_and_overrides() -> None:
    assert "deepseek" in PROVIDER_PRESETS
    assert PROVIDER_PRESETS["deepseek"]["base_url"] == "https://api.deepseek.com"

    resolved = resolve_provider_config("deepseek", env={})
    assert resolved["base_url"] == "https://api.deepseek.com"
    assert resolved["endpoint"] == "https://api.deepseek.com/chat/completions"
    assert resolved["model"] == "deepseek-chat"
    assert resolved["api_key"] == ""
    assert resolved["api_key_env"] == "DEEPSEEK_API_KEY"
    assert resolved["json_mode"] is True
    assert resolved["supports_json_schema"] is False

    # Key 优先级：DEEPSEEK_API_KEY > DG_MODEL_API_KEY 兜底
    with_deepseek = resolve_provider_config("deepseek", env={"DEEPSEEK_API_KEY": "sk-ds-1"})
    assert with_deepseek["api_key"] == "sk-ds-1"
    assert with_deepseek["api_key_source"] == "DEEPSEEK_API_KEY"

    with_fallback = resolve_provider_config("deepseek", env={"DG_MODEL_API_KEY": "sk-dg-1"})
    assert with_fallback["api_key"] == "sk-dg-1"
    assert with_fallback["api_key_source"] == "DG_MODEL_API_KEY"

    # 显式参数覆盖预设（含 /v1 与 reasoner 模型）
    overridden = resolve_provider_config(
        "deepseek",
        base_url="https://api.deepseek.com/v1",
        model="deepseek-reasoner",
        timeout_s=12.5,
        max_tokens=2048,
        env={"DEEPSEEK_API_KEY": "sk-ds-2"},
    )
    assert overridden["endpoint"] == "https://api.deepseek.com/v1/chat/completions"
    assert overridden["model"] == "deepseek-reasoner"
    assert overridden["timeout_s"] == 12.5
    assert overridden["max_tokens"] == 2048
    assert overridden["api_key_source"] == "DEEPSEEK_API_KEY"

    # generic 保留旧的 DG_MODEL_* 行为
    legacy = resolve_provider_config(
        "generic",
        env={"DG_MODEL_BASE_URL": "http://127.0.0.1:11434/v1", "DG_MODEL_NAME": "qwen2.5-coder:7b"},
    )
    assert legacy["endpoint"] == "http://127.0.0.1:11434/v1/chat/completions"
    assert legacy["model"] == "qwen2.5-coder:7b"

    with pytest.raises(LlmCallBlocked):
        resolve_provider_config("not-a-provider", env={})


def test_resolve_endpoint_normalizes_base_and_full_url() -> None:
    assert resolve_endpoint("https://api.deepseek.com") == "https://api.deepseek.com/chat/completions"
    assert resolve_endpoint("https://api.deepseek.com/") == "https://api.deepseek.com/chat/completions"
    assert (
        resolve_endpoint("https://api.deepseek.com/v1/chat/completions")
        == "https://api.deepseek.com/v1/chat/completions"
    )
    with pytest.raises(LlmCallBlocked):
        resolve_endpoint("   ")


# ---------------------------------------------------------------------------
# 2. live 模式真实 HTTP 报文（DeepSeek 协议）
# ---------------------------------------------------------------------------
def test_live_mode_uses_deepseek_protocol_and_records_real_usage(tmp_path: Path) -> None:
    state = _StubState()
    state.body = lambda index: _success_body(mutation_id=f"MUT-DEEPSEEK-UNIT-{index + 1}")

    with _serve(state) as base_url:
        report = run_e2e_baseline(
            mode="live",
            base_url=base_url,
            model="deepseek-chat",
            api_key="sk-deepseek-unit-secret",
            provider="deepseek",
            json_mode=True,
            timeout_s=10.0,
            out_dir=tmp_path / "e2e",
        )

    assert state.requests, "桩服务未收到任何请求"
    first = state.requests[0]
    assert first["path"] == "/v1/chat/completions"
    assert first["headers"].get("Authorization") == "Bearer sk-deepseek-unit-secret"
    assert first["body"]["model"] == "deepseek-chat"
    assert first["body"]["response_format"] == {"type": "json_object"}
    assert "max_tokens" not in first["body"]  # 未指定时不下发
    assert "json_schema" not in json.dumps(first["body"])

    assert report["model_mode"] == "LIVE_LLM"
    assert report["llm"]["provider"] == "deepseek"
    assert report["llm"]["endpoint"].endswith("/v1/chat/completions")
    assert report["llm"]["json_mode"] is True
    assert report["llm"]["api_key_present"] is True
    assert report["llm"]["model_reported_by_endpoint"] == ["deepseek-chat"]

    telemetry = report["telemetry"]
    assert telemetry["llm_calls"] >= 1
    assert telemetry["latency_p95_ms"] is not None
    assert telemetry["tokens_per_case"] == 180
    assert telemetry["prompt_tokens_total"] == 120 * telemetry["llm_calls"]
    assert telemetry["completion_tokens_total"] == 60 * telemetry["llm_calls"]
    assert telemetry["cache_hit_tokens_total"] == 64 * telemetry["llm_calls"]

    assert report["state_graph_e2e"]["final_status"] == "COMPLETED"
    assert report["state_graph_e2e"]["worm_integrity_ok"] is True
    assert report["hard_negative"]["total_cases"] == 36

    # 报告与 Markdown 均不得出现密钥原文
    serialized = json.dumps(report, ensure_ascii=False)
    assert "sk-deepseek-unit-secret" not in serialized
    md_text = Path(report["md_path"]).read_text(encoding="utf-8")
    assert "sk-deepseek-unit-secret" not in md_text
    assert "provider：`deepseek`" in md_text


# ---------------------------------------------------------------------------
# 3. DeepSeek 错误体映射与退出码
# ---------------------------------------------------------------------------
def test_live_mode_401_reports_stable_reason_without_leaking_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _StubState()
    state.status = 401
    state.body = {
        "error": {
            "message": "Authentication Fails, Your api key is invalid",
            "type": "authentication_error",
            "code": "invalid_api_key",
        }
    }

    with _serve(state) as base_url:
        exit_code = baseline_main(
            [
                "--mode",
                "live",
                "--provider",
                "deepseek",
                "--base-url",
                base_url,
                "--api-key",
                "sk-bad-key-should-not-leak",
                "--out-dir",
                str(tmp_path / "out"),
            ]
        )

    captured = capsys.readouterr()
    assert exit_code == 2
    payload = json.loads(captured.out)
    assert payload["status"] == "blocked"
    assert payload["reason"] == "LLM_HTTP_401_AUTH"
    assert payload["http_status"] == 401
    assert "Authentication Fails" in payload["detail"]
    assert "sk-bad-key-should-not-leak" not in captured.out
    assert not (tmp_path / "out" / "real-llm-e2e-report.json").exists()


def test_live_mode_missing_api_key_names_expected_env(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("DG_MODEL_API_KEY", raising=False)

    exit_code = baseline_main(
        ["--mode", "live", "--provider", "deepseek", "--out-dir", str(tmp_path / "out")]
    )

    captured = capsys.readouterr()
    assert exit_code == 2
    payload = json.loads(captured.out)
    assert payload["reason"] == "missing_api_key_env:DEEPSEEK_API_KEY"
    assert payload["provider"] == "deepseek"


# ---------------------------------------------------------------------------
# 4. 平台侧适配器：DeepSeek 拒绝 json_schema 时自动降级
# ---------------------------------------------------------------------------
def test_platform_adapter_downgrades_json_schema_for_deepseek() -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if (body.get("response_format") or {}).get("type") == "json_schema":
            # DeepSeek 官方对 json_schema 的真实拒绝形态
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "response_format type json_schema is not supported",
                        "type": "invalid_request_error",
                        "code": "invalid_response_format",
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            },
        )

    adapter = OpenAICompatibleAdapter(
        "deepseek-chat",
        "https://api.deepseek.com",
        "sk-adapter-test",
        transport=httpx.MockTransport(handler),
    )
    try:
        response = adapter.complete(
            ModelRequest(
                messages=[ModelMessage(role="user", content="return json please")],
                response_format="json",
                response_schema={"title": "Out", "type": "object", "properties": {}},
            )
        )
    finally:
        adapter.close()

    assert len(seen) == 2, "应先尝试 json_schema，被拒绝后降级到 json_object"
    assert seen[0]["response_format"]["type"] == "json_schema"
    assert seen[1]["response_format"] == {"type": "json_object"}
    assert response.text == '{"ok": true}'
    assert response.usage.total_tokens == 5
