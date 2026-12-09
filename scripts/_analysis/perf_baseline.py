"""可复现的性能基线（只读，不修改任何源码）。

测量控制面纯决策路径的 p50/p95/p99 与吞吐，作为优化倍数的唯一参照。
局限：这是微基准，不含 MySQL 与网络；端到端 API 延迟需 Docker+MySQL 环境另测。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.security.canonical import canonical_digest  # noqa: E402
from core.swarm.models import SwarmBudget  # noqa: E402
from core.swarm.orchestrator import (  # noqa: E402
    budget_violation,
    convergence_decision,
    retry_decision,
)
from core.swarm.sentinel import dedup_key  # noqa: E402

N = 5000
WARMUP = 300


def measure(fn) -> dict:
    for _ in range(WARMUP):
        fn()
    samples: list[float] = []
    total = 0.0
    for _ in range(N):
        s = perf_counter()
        fn()
        e = perf_counter()
        samples.append(e - s)
        total += e - s
    samples.sort()

    def pct(p: float) -> float:
        idx = min(len(samples) - 1, int(len(samples) * p))
        return samples[idx] * 1_000_000  # us

    return {
        "p50_us": round(pct(0.50), 3),
        "p95_us": round(pct(0.95), 3),
        "p99_us": round(pct(0.99), 3),
        "ops_per_s": round(N / total, 1) if total > 0 else 0.0,
        "iterations": N,
    }


def main() -> None:
    statuses = ["SUCCEEDED"] * 8 + ["RUNNING"] * 2
    budget = SwarmBudget(max_agents=4, max_tokens=100000, max_cost_usd=5.0, max_seconds=600.0)
    cases = {
        "convergence_decision_10_tasks": lambda: convergence_decision(statuses),
        "budget_violation": lambda: budget_violation(
            budget,
            agents_spawned=3,
            tokens_used=5000,
            tool_calls_used=2,
            cost_used=0.02,
            cost_available=True,
            elapsed_s=30.0,
        ),
        "retry_decision_transient": lambda: retry_decision(
            role="specialist", attempt=1, max_attempts=3, error_code="MODEL_TIMEOUT"
        ),
        "canonical_digest": lambda: canonical_digest({"a": 1, "b": [1, 2, 3], "c": "x"}),
        "dedup_key": lambda: dedup_key("tenant-a", "asset-1", "cpu_high"),
    }
    results = {name: measure(fn) for name, fn in cases.items()}
    out = ROOT / "runs" / "perf_baseline.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"scope": "pure decision paths, no DB/network", "cases": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"scope": "pure decision paths, no DB/network", "cases": results}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
