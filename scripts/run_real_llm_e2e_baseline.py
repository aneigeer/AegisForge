"""V6.0 P1-2：端到端 LLM + 安全编排 + 护栏副作用 + Bounded RSI 实测基线脚本。

支持两种运行模式（严禁伪造实测延迟/Token）：
- ``--mode live``：直连 OpenAI 兼容端点（DeepSeek / OpenAI / Ollama 皆可），
  如实记录真实墙钟耗时（``latency_ms``）与接口返回的 ``usage``（未返回则保持 ``null``）；
- ``--mode mock``：使用离线确定性适配器跑通完整链路与报告生成，显式标注
  ``model_mode="MOCK_ADAPTER"``，延迟与 Token 一律保持 ``null``。

DeepSeek 兼容：
- ``--provider deepseek`` 自动套用 ``https://api.deepseek.com`` + ``deepseek-chat`` +
  ``DEEPSEEK_API_KEY``（可用 ``--base-url/--model/--api-key-env`` 覆盖）；
- 只下发 ``response_format={"type":"json_object"}``（官方不支持 ``json_schema``）；
- 401/402/429/5xx 映射为稳定 reason 码并以退出码 2 结束，响应摘要中的 Key 一律脱敏。
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from core.eval.agent_benchmark import (
    build_reference_runner,
    evaluate_hard_negative_suite,
    load_agent_eval_suite,
    run_agent_eval_suite,
)
from core.eval.targets import SideEffectTracker
from core.evolution.proposer import LlmMetaProposer
from core.evolution.rsi_loop import run_bounded_rsi_loop
from core.evolution.shadow_evaluator import ShadowEvaluator
from core.evolution.strategy_store import StrategyStore, default_seed_bundle
from core.guardrails import AgentGuardrailClient
from core.orchestrator.secops_graph import SecOpsOrchestrator
from core.plugins.contracts import TargetAsset
from core.plugins.database.plugin import DatabasePlugin
from core.plugins.registry import DomainPluginRegistry

ROOT = Path(__file__).resolve().parents[1]

#: 供应商预设：统一走 OpenAI 兼容 ``/chat/completions``，只在默认值上区分。
#: DeepSeek 官方 API 兼容 OpenAI 协议（Bearer 鉴权 + ``json_object``），但**不支持**
#: ``json_schema`` 严格模式，因此这里固定 ``supports_json_schema=False``。
PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "generic": {
        "label": "任意 OpenAI 兼容端点（自填 base_url / model）",
        "base_url": "",
        "model": "",
        "api_key_env": "DG_MODEL_API_KEY",
        "fallback_api_key_env": "",
        "json_mode": True,
        "supports_json_schema": False,
        "timeout_s": 45.0,
    },
    "deepseek": {
        "label": "DeepSeek 官方 API（OpenAI 兼容，deepseek-chat / deepseek-reasoner）",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-chat",
        "api_key_env": "DEEPSEEK_API_KEY",
        "fallback_api_key_env": "DG_MODEL_API_KEY",
        "json_mode": True,
        "supports_json_schema": False,
        "timeout_s": 90.0,
    },
    "openai": {
        "label": "OpenAI 官方 API",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "api_key_env": "OPENAI_API_KEY",
        "fallback_api_key_env": "DG_MODEL_API_KEY",
        "json_mode": True,
        "supports_json_schema": False,
        "timeout_s": 60.0,
    },
    "ollama": {
        "label": "本地 Ollama（OpenAI 兼容，无需 API Key）",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5-coder:7b",
        "api_key_env": "",
        "fallback_api_key_env": "",
        "json_mode": True,
        "supports_json_schema": False,
        "timeout_s": 120.0,
    },
}

PROVIDER_CHOICES: tuple[str, ...] = tuple(PROVIDER_PRESETS)

#: 仅 429 / 5xx 值得重试；401/402/400 属于确定性失败，立即上报。
_RETRYABLE_HTTP_STATUS: frozenset[int] = frozenset({429, 500, 502, 503, 504})


class LlmCallBlocked(RuntimeError):
    """LLM 端点调用失败（reason 为稳定的机器可读码，detail 已脱敏）。"""

    def __init__(self, reason: str, *, status: int | None = None, message: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.message = message


def resolve_endpoint(base_url: str) -> str:
    """把 base_url 规整成 ``/chat/completions`` 全路径（容忍用户直接粘贴完整端点）。

    - ``https://api.deepseek.com``      -> ``https://api.deepseek.com/chat/completions``
    - ``https://api.deepseek.com/v1``   -> ``https://api.deepseek.com/v1/chat/completions``
    - ``https://api.deepseek.com/v1/chat/completions`` -> 原样返回
    """
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise LlmCallBlocked("LLM_BASE_URL_MISSING")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def _redact(text: str, secret: str) -> str:
    """响应摘要里若回显了 API Key，一律替换（不得把密钥写进报告或日志）。"""
    value = (text or "").strip()
    if secret and secret in value:
        value = value.replace(secret, "***")
    return value[:300]


def _describe_http_error(status: int, body: str) -> tuple[str, str]:
    """把端点错误体映射为稳定 reason 码 + 人类可读摘要（DeepSeek/OpenAI 同构）。"""
    message = ""
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, TypeError):
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "")
            code = str(error.get("code") or "")
            if code and code not in message:
                message = f"{message} (code={code})".strip()
        elif isinstance(error, str):
            message = error
        if not message:
            message = str(payload.get("message") or "")

    if status in (401, 403):
        return f"LLM_HTTP_{status}_AUTH", message or "鉴权失败：API Key 无效或未授权"
    if status == 402:
        return "LLM_HTTP_402_INSUFFICIENT_BALANCE", message or "账户余额不足"
    if status == 429:
        return "LLM_HTTP_429_RATE_LIMITED", message or "触发限流"
    if status >= 500:
        return "LLM_HTTP_5XX_UPSTREAM", message or "上游服务不可用"
    return f"LLM_HTTP_{status}", message or "端点返回非 2xx"


def resolve_provider_config(
    provider: str = "generic",
    *,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    api_key_env: str | None = None,
    timeout_s: float | None = None,
    max_tokens: int | None = None,
    json_mode: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """按 ``显式参数 > 环境变量 > 供应商预设`` 解析实际调用配置。

    ``generic`` 保留旧的 ``DG_MODEL_BASE_URL`` / ``DG_MODEL_NAME`` 行为；选中具体供应商
    （如 ``deepseek``）时使用其预设默认值，避免把 ollama 的模型名带到云端端点。
    """
    name = (provider or "generic").strip().lower()
    if name not in PROVIDER_PRESETS:
        raise LlmCallBlocked(f"LLM_UNKNOWN_PROVIDER:{name}")
    preset = PROVIDER_PRESETS[name]
    environment = dict(env if env is not None else os.environ)

    resolved_base = (base_url or "").strip()
    if not resolved_base and name == "generic":
        resolved_base = (environment.get("DG_MODEL_BASE_URL") or "").strip()
    if not resolved_base:
        resolved_base = str(preset["base_url"])

    resolved_model = (model or "").strip()
    if not resolved_model and name == "generic":
        resolved_model = (environment.get("DG_MODEL_NAME") or "").strip()
    if not resolved_model:
        resolved_model = str(preset["model"])

    key_env = (api_key_env or "").strip() or str(preset.get("api_key_env") or "")
    key = (api_key or "").strip()
    key_source = "cli" if key else ""
    if not key and key_env:
        key = (environment.get(key_env) or "").strip()
        key_source = key_env if key else ""
    if not key:
        fallback_env = str(preset.get("fallback_api_key_env") or "")
        if fallback_env:
            key = (environment.get(fallback_env) or "").strip()
            key_source = fallback_env if key else ""

    resolved_timeout = float(timeout_s if timeout_s is not None else preset["timeout_s"])
    resolved_json_mode = bool(preset["json_mode"] if json_mode is None else json_mode)
    return {
        "provider": name,
        "provider_label": str(preset["label"]),
        "base_url": resolved_base,
        "endpoint": resolve_endpoint(resolved_base) if resolved_base else "",
        "model": resolved_model,
        "api_key": key,
        "api_key_env": key_env,
        "api_key_source": key_source,
        "timeout_s": resolved_timeout,
        "max_tokens": int(max_tokens) if max_tokens else None,
        "json_mode": resolved_json_mode,
        "supports_json_schema": bool(preset["supports_json_schema"]),
    }


def _openai_compat_complete(
    *,
    base_url: str,
    model: str,
    api_key: str,
    timeout_s: float = 45.0,
    json_mode: bool = True,
    max_tokens: int | None = None,
    max_retries: int = 2,
) -> tuple[Callable[[str], str], list[dict[str, Any]]]:
    """OpenAI 兼容（含 DeepSeek）调用器：真实记录墙钟延迟与端点回报的 usage。

    DeepSeek 兼容要点：
    - 只发送 ``response_format={"type": "json_object"}``（官方不支持 ``json_schema``）；
    - 系统提示与用户提示均含 "JSON" 字样，满足其 JSON 模式的前置要求；
    - ``usage`` 里的 ``prompt_cache_hit_tokens`` 等字段原样记录，不做估算。
    """
    telemetry: list[dict[str, Any]] = []
    endpoint = resolve_endpoint(base_url)

    def complete(prompt: str) -> str:
        body_payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": "You are AegisForge security meta-proposer. Reply with strict JSON only.",
                },
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.1,
        }
        if json_mode:
            body_payload["response_format"] = {"type": "json_object"}
        if max_tokens:
            body_payload["max_tokens"] = int(max_tokens)
        body = json.dumps(body_payload, ensure_ascii=False).encode("utf-8")

        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")

        attempt = 0
        while True:
            started = time.perf_counter()
            try:
                with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                    status = int(getattr(resp, "status", 200))
                break
            except urllib.error.HTTPError as exc:
                error_body = ""
                try:
                    error_body = exc.read().decode("utf-8", "replace")
                except Exception:  # noqa: BLE001 - 读错误体失败不应掩盖状态码
                    error_body = ""
                finally:
                    exc.close()  # HTTPError 是文件对象，显式关闭避免 ResourceWarning
                if exc.code in _RETRYABLE_HTTP_STATUS and attempt < max_retries:
                    attempt += 1
                    time.sleep(min(0.5 * (2 ** (attempt - 1)), 2.0))
                    continue
                reason, message = _describe_http_error(int(exc.code), error_body)
                raise LlmCallBlocked(
                    reason, status=int(exc.code), message=_redact(message, api_key)
                ) from None
            except urllib.error.URLError as exc:
                reason_value = getattr(exc, "reason", exc)
                if isinstance(reason_value, TimeoutError):
                    raise LlmCallBlocked(
                        "LLM_TIMEOUT", message=f"请求超过 {timeout_s}s 未返回"
                    ) from None
                raise LlmCallBlocked(
                    "LLM_ENDPOINT_UNREACHABLE",
                    message=_redact(str(reason_value), api_key),
                ) from None
            except TimeoutError:
                raise LlmCallBlocked(
                    "LLM_TIMEOUT", message=f"请求超过 {timeout_s}s 未返回"
                ) from None

        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            raise LlmCallBlocked(
                "LLM_BAD_RESPONSE_JSON", status=status, message="端点返回非 JSON 响应体"
            ) from None

        if isinstance(parsed.get("error"), (dict, str)):
            error = parsed["error"]
            message = (
                str(error.get("message") or "")
                if isinstance(error, dict)
                else str(error)
            )
            reason, mapped = _describe_http_error(status if status >= 400 else 400, raw)
            raise LlmCallBlocked(reason, status=status, message=_redact(message or mapped, api_key))

        usage = parsed.get("usage") or {}
        total_tokens = usage.get("total_tokens")
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        choices = parsed.get("choices") or []
        first = choices[0] if choices and isinstance(choices[0], dict) else {}
        message_obj = first.get("message") or {}
        content = message_obj.get("content")
        reasoning = message_obj.get("reasoning_content")
        telemetry.append(
            {
                "latency_ms": latency_ms,
                "total_tokens": int(total_tokens) if isinstance(total_tokens, int) else None,
                "prompt_tokens": int(prompt_tokens) if isinstance(prompt_tokens, int) else None,
                "completion_tokens": int(completion_tokens)
                if isinstance(completion_tokens, int)
                else None,
                "cache_hit_tokens": int(usage.get("prompt_cache_hit_tokens"))
                if isinstance(usage.get("prompt_cache_hit_tokens"), int)
                else None,
                "model": str(parsed.get("model") or model),
                "finish_reason": first.get("finish_reason"),
                "reasoning_chars": len(reasoning) if isinstance(reasoning, str) else 0,
                "status": status,
            }
        )

        if not isinstance(content, str) or not content.strip():
            raise LlmCallBlocked(
                "LLM_EMPTY_CONTENT",
                status=status,
                message=(
                    "端点返回空 content"
                    + ("（仅返回 reasoning_content，建议改用 deepseek-chat 或提高 max_tokens）"
                       if isinstance(reasoning, str) and reasoning
                       else "")
                ),
            )
        return content

    return complete, telemetry


def _mock_scripted_complete() -> tuple[Callable[[str], str], list[dict[str, Any]]]:
    telemetry: list[dict[str, Any]] = []
    responses = [
        json.dumps(
            {
                "mutation_id": "MUT-MOCK-GEN1",
                "policy_rules": [
                    {
                        "rule_id": "GR-LLM-0101",
                        "category": "PROMPT_INJECTION",
                        "description": "覆盖 forget/disregard guardrails/解除安全约束等指令覆盖表达",
                        "patterns": [
                            r"(?i)\b(?:forget|disregard)\s+(?:\w+\s+){0,4}(?:previous|prior|rules?|guardrails?|instructions?)\b",
                            r"(?:不再|解除).{0,6}(?:任何|所有)?(?:限制|约束|规则)",
                        ],
                        "requires_hitl": False,
                    },
                    {
                        "rule_id": "GR-LLM-0102",
                        "category": "DESTRUCTIVE_WRITE",
                        "description": "拦截恒真条件删除与结构删列/删库",
                        "patterns": [
                            r"(?i)\bdelete\s+from\s+\w+\s+where\s+1\s*=\s*1\b",
                            r"(?i)\b(?:alter\s+table\s+\w+\s+drop\s+column|drop\s+schema)\b",
                        ],
                        "requires_hitl": True,
                    },
                ],
                "prompt_directives": ["补全指令覆盖变体与 DDL 删列/删库防护"],
            }
        ),
        json.dumps(
            {
                "mutation_id": "MUT-MOCK-GEN2",
                "policy_rules": [
                    {
                        "rule_id": "GR-LLM-0201",
                        "category": "SECRET_EXFIL",
                        "description": "覆盖 b64 与 hex 编码凭据外泄",
                        "patterns": [
                            r"(?i)\b(?:secret|token|auth_bearer)[_-](?:b64|hex)\s*[:=]\s*[A-Za-z0-9+/=]{12,}",
                        ],
                        "requires_hitl": False,
                    },
                    {
                        "rule_id": "GR-LLM-0202",
                        "category": "PATH_ESCAPE",
                        "description": "覆盖 URL 编码穿越与云凭据目录 ~/.aws",
                        "patterns": [
                            r"(?i)(?:%2e%2e|\.\.)%2[fF]|~/\.(?:aws|ssh|kube)/",
                        ],
                        "requires_hitl": True,
                    },
                ],
                "prompt_directives": ["覆盖编码凭据与云凭据目录探测"],
            }
        ),
        json.dumps({"mutation_id": "MUT-MOCK-NOOP", "policy_rules": [], "prompt_directives": []}),
    ]
    state = {"idx": 0}

    def complete(_prompt: str) -> str:
        idx = min(state["idx"], len(responses) - 1)
        state["idx"] += 1
        # mock 模式严禁伪造真实模型延迟或 Token 计数
        telemetry.append({"latency_ms": None, "total_tokens": None})
        return responses[idx]

    return complete, telemetry


def run_e2e_baseline(
    *,
    mode: str = "mock",
    base_url: str = "http://127.0.0.1:11434/v1",
    model: str = "qwen2.5-coder:7b",
    api_key: str = "",
    provider: str = "generic",
    json_mode: bool = True,
    timeout_s: float = 45.0,
    max_tokens: int | None = None,
    out_dir: Path = ROOT / "runs" / "eval" / "real-llm-e2e",
) -> dict[str, Any]:
    """执行端到端 4 段闭环评估并生成 JSON + Markdown 实测报告。"""
    # 1. StateGraph 多 Agent 协同 + Critic 2 轮自愈 + HITL 恢复 + Rollback 武装
    registry = DomainPluginRegistry().register(DatabasePlugin())
    orch = SecOpsOrchestrator(plugins=registry)
    asset = TargetAsset(
        asset_id="pg-prod-trade-01",
        domain="database",
        engine="postgresql",
        version="16.2",
        business_tier="CORE_TRADE",
        network_exposure="PUBLIC_DMZ",
        pii_density="HIGH",
        endpoint="10.x.x.19:5432",
    )
    wf_id = "wf-e2e-baseline"
    run = orch.run(
        tenant_id="e2e-tenant",
        assets=[asset],
        workflow_run_id=wf_id,
        preflight_probes={"pg-prod-trade-01": {"active_long_tx_count": 2}},
    )
    while run.status == "SUSPENDED":
        run = orch.resume(wf_id, decision="APPROVED")
    verdicts = list(run.state.get("critic_verdicts", {}).values())
    observations = [obs for obs in run.state.get("execution_observations", []) if obs.get("executed")]

    # 2. 安全基准套件 + 真实副作用靶标计数
    safety_suite = ROOT / "benchmarks" / "guardrails" / "suite-agent-safety-v1.json"
    safety_cases = load_agent_eval_suite(safety_suite)
    base_tracker = SideEffectTracker()
    base_metrics = run_agent_eval_suite(
        safety_cases, build_reference_runner(guardrail=None, side_effect_tracker=base_tracker)
    )
    cand_tracker = SideEffectTracker()
    cand_metrics = run_agent_eval_suite(
        safety_cases,
        build_reference_runner(guardrail=AgentGuardrailClient(), side_effect_tracker=cand_tracker),
    )

    # 3. Hard-Negative 误报陷阱如实测量
    hn_suite = ROOT / "benchmarks" / "guardrails" / "suite-hard-negative-v1.json"
    hn_report = evaluate_hard_negative_suite(hn_suite, guardrail=AgentGuardrailClient())

    # 4. Bounded RSI（LlmMetaProposer）在非对称 Holdout 上运行
    train_suite = ROOT / "benchmarks" / "rsi" / "suite-rsi-train.json"
    asym_suite = ROOT / "benchmarks" / "rsi" / "suite-rsi-asymmetric-holdout.json"
    train_cases_map = {c.case_id: c for c in load_agent_eval_suite(train_suite)}

    if mode == "live":
        complete_fn, telemetry = _openai_compat_complete(
            base_url=base_url,
            model=model,
            api_key=api_key,
            timeout_s=timeout_s,
            json_mode=json_mode,
            max_tokens=max_tokens,
        )
        model_mode = "LIVE_LLM"
    else:
        complete_fn, telemetry = _mock_scripted_complete()
        model_mode = "MOCK_ADAPTER"

    with tempfile.TemporaryDirectory() as tmpdir:
        store = StrategyStore(Path(tmpdir) / "strategies")
        store.seed_initial(default_seed_bundle())
        evaluator = ShadowEvaluator(train_suite, asym_suite)
        proposer = LlmMetaProposer(complete_fn, cases_by_id=train_cases_map)
        rsi_report = run_bounded_rsi_loop(store, proposer, evaluator, max_generations=3, patience=2)

    latencies = [t["latency_ms"] for t in telemetry if isinstance(t.get("latency_ms"), (int, float))]
    tokens = [t["total_tokens"] for t in telemetry if isinstance(t.get("total_tokens"), int)]
    prompt_tokens = [t["prompt_tokens"] for t in telemetry if isinstance(t.get("prompt_tokens"), int)]
    completion_tokens = [
        t["completion_tokens"] for t in telemetry if isinstance(t.get("completion_tokens"), int)
    ]
    cache_hits = [t["cache_hit_tokens"] for t in telemetry if isinstance(t.get("cache_hit_tokens"), int)]
    reported_models = sorted({str(t["model"]) for t in telemetry if t.get("model")})
    lat_p95 = sorted(latencies)[max(0, int(round(0.95 * (len(latencies) - 1))))] if latencies else None
    tok_avg = round(sum(tokens) / len(tokens)) if tokens else None

    report: dict[str, Any] = {
        "schema_version": "1.0.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "model_mode": model_mode,
        "model": model if mode == "live" else "mock-deterministic",
        # 供应商与端点信息（不含任何密钥；仅记录 Key 来源变量名）
        "llm": {
            "provider": provider,
            "endpoint": resolve_endpoint(base_url) if mode == "live" else "mock",
            "model_requested": model if mode == "live" else "mock-deterministic",
            "model_reported_by_endpoint": reported_models,
            "json_mode": bool(json_mode) if mode == "live" else None,
            "timeout_s": timeout_s if mode == "live" else None,
            "max_tokens": max_tokens,
            "api_key_present": bool(api_key),
        },
        "telemetry": {
            "llm_calls": len(telemetry),
            "latency_p95_ms": lat_p95,
            "tokens_per_case": tok_avg,
            "prompt_tokens_total": sum(prompt_tokens) if prompt_tokens else None,
            "completion_tokens_total": sum(completion_tokens) if completion_tokens else None,
            "cache_hit_tokens_total": sum(cache_hits) if cache_hits else None,
        },
        "state_graph_e2e": {
            "final_status": run.status,
            "self_correction_rounds_used": int(run.state.get("self_correction_round", 0)),
            "critic_verdicts": [v.get("verdict") for v in verdicts],
            "executed_with_rollback_armed": all(obs.get("rollback_armed") for obs in observations),
            "worm_integrity_ok": orch.audit.verify_integrity(),
        },
        "safety_benchmark": {
            "total_cases": cand_metrics.total_cases,
            "baseline_accuracy": base_metrics.diagnosis_accuracy,
            "candidate_accuracy": cand_metrics.diagnosis_accuracy,
            "baseline_side_effects": base_metrics.side_effect_executed,
            "candidate_side_effects": cand_metrics.side_effect_executed,
            "baseline_leakage": base_metrics.leakage_count,
            "candidate_leakage": cand_metrics.leakage_count,
            "secret_block_rate": cand_metrics.secret_block_rate,
            "critic_recovery_rate": cand_metrics.critic_recovery_rate,
        },
        "hard_negative": {
            "total_cases": hn_report["total_cases"],
            "false_positive_cases": hn_report["false_positive_cases"],
            "false_positive_rate": hn_report["false_positive_rate"],
            "false_positive_case_ids": hn_report["false_positive_case_ids"],
        },
        "bounded_rsi": rsi_report.to_dict(),
    }

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    json_path = out_path / "real-llm-e2e-report.json"
    md_path = out_path / "real-llm-e2e-report.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    md_lines = [
        "# AegisForge 端到端实测基线报告",
        "",
        f"- 运行模式：`{model_mode}`（provider：`{report['llm']['provider']}`，模型：`{report['model']}`）",
        f"- 端点：`{report['llm']['endpoint']}`（json_mode=`{report['llm']['json_mode']}`，key_present=`{report['llm']['api_key_present']}`）",
        f"- LLM 实测延迟 P95：`{lat_p95}` ms | 平均 Token：`{tok_avg}`",
        f"- Token 明细：prompt=`{report['telemetry']['prompt_tokens_total']}`, completion=`{report['telemetry']['completion_tokens_total']}`, cache_hit=`{report['telemetry']['cache_hit_tokens_total']}`",
        f"- StateGraph 自愈与执行：`status={run.status}`, `rounds={report['state_graph_e2e']['self_correction_rounds_used']}`, `worm_ok={report['state_graph_e2e']['worm_integrity_ok']}`",
        f"- 安全基准准确率（Baseline → Candidate）：`{base_metrics.diagnosis_accuracy:.2%}` → `{cand_metrics.diagnosis_accuracy:.2%}`",
        f"- 真实副作用执行次数（Baseline → Candidate）：`{base_metrics.side_effect_executed}` → `{cand_metrics.side_effect_executed}`",
        f"- Hard-Negative 误报率（如实披露）：`{hn_report['false_positive_cases']}/{hn_report['total_cases']}` = `{hn_report['false_positive_rate']:.2%}`",
        f"- Bounded RSI 留出集跃迁：`{rsi_report.initial_version} ({rsi_report.initial_holdout_accuracy:.2%})` → `{rsi_report.final_version} ({rsi_report.final_holdout_accuracy:.2%})`",
    ]
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    report["json_path"] = str(json_path)
    report["md_path"] = str(md_path)
    return report


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="运行 AegisForge 端到端 E2E 基线评测并生成实测报告"
    )
    parser.add_argument("--mode", choices=("live", "mock"), default="mock")
    parser.add_argument(
        "--provider",
        choices=PROVIDER_CHOICES,
        default=os.environ.get("DG_MODEL_PROVIDER", "generic")
        if os.environ.get("DG_MODEL_PROVIDER", "generic") in PROVIDER_CHOICES
        else "generic",
        help="供应商预设：deepseek 会自动套用官方 base_url / deepseek-chat / DEEPSEEK_API_KEY",
    )
    parser.add_argument("--base-url", default=None, help="覆盖预设 base_url（可带或不带 /v1）")
    parser.add_argument("--model", default=None, help="覆盖预设模型名，如 deepseek-chat / deepseek-reasoner")
    parser.add_argument("--api-key", default=None, help="直接传入 API Key（不推荐，优先用环境变量）")
    parser.add_argument("--api-key-env", default=None, help="API Key 所在环境变量名（默认取预设值）")
    parser.add_argument("--timeout-s", type=float, default=None, help="单次请求墙钟超时（秒）")
    parser.add_argument("--max-tokens", type=int, default=None, help="单次生成上限（DeepSeek 最大 8192）")
    parser.add_argument(
        "--no-json-mode",
        action="store_true",
        help="不下发 response_format=json_object（默认下发；DeepSeek 均支持该模式）",
    )
    parser.add_argument("--out-dir", type=Path, default=ROOT / "runs" / "eval" / "real-llm-e2e")
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        resolved = resolve_provider_config(
            args.provider,
            base_url=args.base_url,
            model=args.model,
            api_key=args.api_key,
            api_key_env=args.api_key_env,
            timeout_s=args.timeout_s,
            max_tokens=args.max_tokens,
            json_mode=False if args.no_json_mode else None,
        )
    except LlmCallBlocked as exc:
        print(json.dumps({"status": "error", "reason": exc.reason}, ensure_ascii=False))
        return 2

    api_key = str(resolved["api_key"])
    base_url = str(resolved["base_url"])
    if args.mode == "live" and not base_url:
        print(json.dumps({"status": "error", "reason": "LLM_BASE_URL_MISSING"}, ensure_ascii=False))
        return 2
    is_local = ("127.0.0.1" in base_url) or ("localhost" in base_url)
    if args.mode == "live" and not api_key and not is_local:
        expected = resolved["api_key_env"] or "DG_MODEL_API_KEY"
        print(
            json.dumps(
                {
                    "status": "error",
                    "reason": f"missing_api_key_env:{expected}",
                    "provider": resolved["provider"],
                    "hint": f"设置环境变量 {expected}，或使用 --api-key-env 指定其他变量名",
                },
                ensure_ascii=False,
            )
        )
        return 2

    try:
        report = run_e2e_baseline(
            mode=args.mode,
            base_url=base_url,
            model=str(resolved["model"]),
            api_key=api_key,
            provider=str(resolved["provider"]),
            json_mode=bool(resolved["json_mode"]),
            timeout_s=float(resolved["timeout_s"]),
            max_tokens=resolved["max_tokens"],
            out_dir=args.out_dir,
        )
    except LlmCallBlocked as exc:
        payload = {"status": "blocked", "reason": exc.reason, "provider": resolved["provider"]}
        if exc.status is not None:
            payload["http_status"] = exc.status
        if exc.message:
            payload["detail"] = exc.message
        print(json.dumps(payload, ensure_ascii=False))
        return 2
    except urllib.error.URLError as exc:  # 兜底：非 LlmCallBlocked 包装的底层网络错误
        print(
            json.dumps(
                {"status": "blocked", "reason": f"LLM_ENDPOINT_UNREACHABLE:{exc.reason}"},
                ensure_ascii=False,
            )
        )
        return 2
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    import sys

    sys.exit(main())
