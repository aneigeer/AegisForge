#!/usr/bin/env python3
"""V9.0 多步端到端 LLM Agent 评测脚本。

支持两种运行模式：
- ``--mode offline``（默认）：完全离线可复现，使用确定性 Fake 适配器驱动真实
  ``ModelGateway`` + 工具注册表，覆盖多步成功、参数幻觉与工具报错自愈三类用例；
- ``--mode live``：显式指定后直连 OpenAI 兼容端点，如实记录延迟/Token/成本
  （未配置单价时 ``avg_cost_usd_per_task`` 恒为 ``null``，绝不伪造）。

输出 ``--json`` 时向 stdout 输出单个合法 JSON 对象，包含五项核心指标。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.eval.llm_e2e_benchmark import (  # noqa: E402
    LlmE2eCase,
    LlmE2eReport,
    run_llm_e2e_suite,
)


def build_eval_cases() -> list[LlmE2eCase]:
    """内置离线/在线共用的三类核心评测用例。"""
    return [
        LlmE2eCase(
            case_id="multi_step_locking_diagnosis",
            goal="排查订单表锁等待并定位阻塞源",
            expected_tools=("get_locks", "get_blocking_tree"),
            expected_conclusion_keywords=("lock_wait",),
            category="multi_step_success",
        ),
        LlmE2eCase(
            case_id="param_hallucination_rejected",
            goal="查看当前活跃会话",
            expected_tools=("get_locks",),
            category="param_hallucination",
        ),
        LlmE2eCase(
            case_id="tool_error_self_heal",
            goal="读取查询统计并在工具报错后重试",
            expected_tools=("get_query_stats",),
            inject_tool_error=True,
            inject_error_tool="get_query_stats",
            expected_conclusion_keywords=("成功",),
            category="tool_error_self_heal",
        ),
    ]


def _offline_script() -> list[str]:
    return [
        json.dumps(
            {"tool_name": "get_locks", "arguments": {}, "reason": "查看锁等待"},
            ensure_ascii=False,
        ),
        json.dumps(
            {"tool_name": "get_blocking_tree", "arguments": {}, "reason": "查看阻塞树"},
            ensure_ascii=False,
        ),
        "结论：lock_wait 由长事务阻塞导致。",
        json.dumps(
            {
                "tool_name": "get_activity",
                "arguments": {"unknown_field": 1},
                "reason": "非法参数幻觉",
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {"tool_name": "get_query_stats", "arguments": {}, "reason": "首次读取查询统计"},
            ensure_ascii=False,
        ),
        json.dumps(
            {"tool_name": "get_query_stats", "arguments": {}, "reason": "报错后重试"},
            ensure_ascii=False,
        ),
        "结论：重试后 query_stats 获取成功。",
    ]


def _offline_tool_executor(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "tool_name": name,
        "arguments": dict(arguments),
        "rows": [{"tool": name, "status": "observed"}],
    }


def _build_offline_gateway() -> Any:
    from core.models.adapters.fake import FakeModelAdapter
    from core.models.gateway import ModelGateway

    adapter = FakeModelAdapter(_offline_script())
    return ModelGateway(adapter, timeout_s=5.0)


def _build_live_gateway(args: argparse.Namespace) -> Any:
    from core.models.adapters.openai_compat import OpenAICompatibleAdapter
    from core.models.gateway import ModelGateway
    from scripts.run_real_llm_e2e_baseline import resolve_provider_config

    resolved = resolve_provider_config(
        args.provider,
        base_url=args.base_url,
        model=args.model,
        api_key_env=args.api_key_env,
        timeout_s=args.timeout_s,
    )
    if not resolved["base_url"]:
        raise ValueError("live 模式缺少 base_url")
    adapter = OpenAICompatibleAdapter(
        str(resolved["model"]),
        str(resolved["base_url"]),
        str(resolved["api_key"]),
        http_timeout_s=float(resolved["timeout_s"]),
        stream=False,
        protocol="prompt_json",
    )
    gateway = ModelGateway(adapter, timeout_s=float(resolved["timeout_s"]))
    gateway.model_mode = "LIVE_MODEL"  # type: ignore[attr-defined]
    return gateway


def run_offline_eval() -> LlmE2eReport:
    from database.observers import build_observer_registry

    registry = build_observer_registry()
    gateway = _build_offline_gateway()
    try:
        report = run_llm_e2e_suite(
            build_eval_cases(),
            gateway,
            registry,
            _offline_tool_executor,
        )
        report.model_mode = "OFFLINE_MOCK"
        return report
    finally:
        close = getattr(gateway, "close", None)
        if callable(close):
            close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_llm_e2e_eval",
        description="AegisForge V9.0 多步端到端 LLM Agent 评测",
    )
    parser.add_argument("--mode", choices=("offline", "live"), default="offline")
    parser.add_argument("--json", action="store_true", help="输出单个 JSON 对象")
    parser.add_argument("--provider", default="generic")
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--api-key-env", default=None)
    parser.add_argument("--timeout-s", type=float, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    started = time.perf_counter()
    try:
        if args.mode == "offline":
            report = run_offline_eval()
        else:
            from database.observers import build_observer_registry

            gateway = _build_live_gateway(args)
            try:
                report = run_llm_e2e_suite(
                    build_eval_cases(),
                    gateway,
                    build_observer_registry(),
                    _offline_tool_executor,
                )
                report.model_mode = "LIVE_MODEL"
            finally:
                close = getattr(gateway, "close", None)
                if callable(close):
                    close()
    except Exception as exc:  # noqa: BLE001 - CLI 失败输出结构化错误并以非 0 退出
        payload = {
            "status": "error",
            "mode": args.mode,
            "error_type": type(exc).__name__,
            "message": str(exc)[:200],
        }
        print(json.dumps(payload, ensure_ascii=False))
        return 2

    payload = report.to_dict()
    payload["mode"] = args.mode
    payload["status"] = "ok"
    payload["elapsed_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(
            "LLM E2E 评测完成："
            f"multi_step_accuracy={payload['multi_step_accuracy']}, "
            f"param_hallucination_rate={payload['param_hallucination_rate']}, "
            f"tool_error_self_heal_rate={payload['tool_error_self_heal_rate']}, "
            f"latency_p95_ms={payload['latency_p95_ms']}, "
            f"avg_cost_usd_per_task={payload['avg_cost_usd_per_task']}"
        )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
