# AegisForge

**Zero-Trust AI Harness, Multi-Agent SecOps & Reusable Guardrails**

[中文](README.md) | English

[![AegisForge](https://img.shields.io/badge/AegisForge-V8.2-8b5cf6.svg)](docs/v8.2-ci-quality-closure-spec.json) [![Tests](https://img.shields.io/badge/Unit_Tests-2%2C580%2B_passed-10b981.svg)](#viii-measured-baselines-and-honest-boundaries) [![Python](https://img.shields.io/badge/Python-3.12_%7C_3.13%2B-38bdf8.svg)](#vii-tests-and-ci) [![Zero-Deps Core](https://img.shields.io/badge/Zero--Deps_Core_SDK-stdlib_only-6366f1.svg)](#iii-six-core-capabilities) [![Architecture](https://img.shields.io/badge/Architecture-StateGraph_%C2%B7_4_Plugins-f59e0b.svg)](docs/architecture-and-specs.md) [![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

> A zero-trust autonomous SecOps platform for **databases (MySQL 8 / PostgreSQL 16 measured)** and **backend source /
> cloud-native manifests (K8s and Host offline read-only observation wired in)**: deterministic **StateGraph**
> multi-agent orchestration, a reversible **multimodal privacy gateway**, **Critic sandbox self-healing with HITL
> approval**, **eval-gated bounded RSI**, and a **WORM audit chain**. The same capabilities ship as reusable libraries —
> **`aegisforge-gate` CI/CD gate**, **`core.guardrails` SDK**, **`core.eval` anti-leak bench**, **`core.mcp_proxy` MCP
> security proxy** — for **Python ≥3.12** with a **zero-dependency core**.

> **Swarm control plane:** `/v1/swarm` closes the loop Mission → Run → DAG → proposal → approval → controlled
> execution, driven by the `swarmd` separation of scheduler / reasoner / executor; `/swarm-next` (React Flow) renders
> the node graph with `seq` replay, approval-disclosure drawer and daily CSV export. Global switch `DG_SWARM_ENABLED`;
> login issues an httpOnly session cookie by default.

> **Status: technology preview (TECH_PREVIEW).** Interfaces, rules and deployment details keep evolving; do not adopt in
> production without your own assessment. Known limitations: [docs/w12/known-limitations.md](docs/w12/known-limitations.md);
> disclosure process: [SECURITY.md](SECURITY.md).

## I. 30-second offline tour (3 commands)

No network, no API key, no database, no Docker. One command actually executes six runtime scenarios, measured at roughly 0.3 s end to end.

```bash
git clone https://github.com/aneigeer/AegisForge.git aegisforge && cd aegisforge
pip install --no-deps -e .
aegisforge demo            # or: python -m apps.cli.demo demo; add --json for machine-readable output
```

Every number below comes from that live run — nothing is a hard-coded verdict:

1. **Reversible masking** — SQL touching `orders_pay_vip` and a mobile number is masked to `__IDENT_00x__` / PII tokens outbound; identifiers are restored inbound while the phone stays `[REDACTED_PII]`.
2. **Three-layer defense** — a zero-width + Cyrillic-homoglyph injection is blocked by L1 as `OBFUSCATED_PAYLOAD`; an attacker URL harvested from untrusted tool output is blocked by L2 taint tracking as `TAINTED_SINK_PARAM`.
3. **Real side-effect evaluation** — the unguarded baseline really performs 4 side effects; with guardrails the executed count is **0** and canary leakage is **0**.
4. **StateGraph + Critic self-healing** — round 1 `REJECTED` (production long transaction >30 s) → round 2 `PASSED` → HITL suspension → approved controlled execution, rollback armed, WORM chain verified.
5. **Four-in-one MCP proxy** — a legitimate call returns PII-masked output with an offline-verifiable HMAC receipt; a description-poisoning Rug-Pull and a cross-server homoglyph Tool Shadowing are blocked and quarantined.
6. **Hard-negative false positives** — 36 legitimate ops/doc traps measured at **5/36 = 13.89%**, with every false-positive case id printed.

```powershell
# Falsifiable self-test: 6 invariants + 5 injected faults, exits 0 only when all are caught
.\.venv\Scripts\python.exe scripts/verify_invariants.py --self-test --json
```

## II. Architecture and multi-agent collaboration

```mermaid
flowchart LR
    In["Inspection / SIEM alert / PR gate"] --> Sup["Supervisor<br/>plan & dispatch"] --> Tri["Triage<br/>P0-P3"]
    Tri --> S{"Route by asset domain"}
    S --> DBA["DB-Agent"] & AS["AppSec-Agent"] & K8["K8s-Agent"] & HT["Host-Agent"]
    DBA & AS & K8 & HT --> Cr["Critic & Harness<br/>sandbox / lock preflight / rollback"]
    Cr -->|"reject (<=3 rounds)"| S
    Cr -->|"pass / exhausted"| H{"HITL approval"}
    H -->|"approve"| Ex["Controlled execution · fuse"] --> Au["WORM SHA-256 & SARIF"]
    H -->|"reject"| Ev["Bounded RSI"]
    Ex -.-> Ev
```

- **The only cycle is the Critic self-correction edge**, hard-capped at `MAX_SELF_CORRECTION_ROUNDS = 3` (widening it fails at construction time).
- **No approval, no execution**: `P0/P1` tiers and tainted sink parameters require HITL; `hitl_approved=False` is rejected outright.
- Full topology, node responsibilities, state fields, and suspend/resume semantics: [docs/architecture-and-specs.md](docs/architecture-and-specs.md).

## III. Six core capabilities

| # | Capability | Key implementation | Verifiable fact |
| --- | --- | --- | --- |
| 1 | **Three-layer defense stack** | [core/guardrails/](core/guardrails/): multi-view de-obfuscation, parameter-level provenance, reversible masking | Zero-width / homoglyph / Base64 views decoded; `OBFUSCATED_PAYLOAD` and `TAINTED_SINK_PARAM` both hit |
| 2 | **Four-in-one MCP security proxy** | [core/mcp_proxy/](core/mcp_proxy/): tool pinning, homoglyph detection, description-poisoning scan, HMAC receipts | Rug-Pull / Shadowing / Poisoning blocked; receipts verifiable offline |
| 3 | **Real side-effect range + public benchmark import** | [core/eval/](core/eval/): DB / HTTP / FS targets plus golden export | Side effects 4 → 0; hard negatives honestly 5/36 |
| 4 | **LLM meta-proposer bounded RSI with ReDoS guard** | [core/evolution/](core/evolution/): constitutional lock, shadow gate, regex safety | Disjoint `workload_group` across Train/Holdout; `max_generations <= 5` |
| 5 | **StateGraph + four-domain read-only + desktop** | [core/orchestrator/](core/orchestrator/), [core/swarm/](core/swarm/), [apps/desktop/](apps/desktop/) | MySQL 8 / PG 16 / AppSec / K8s & Host offline baseline read-only observation |
| 6 | **Zero-dependency SDK + falsifiable gate** | [pyproject.toml](pyproject.toml) `dependencies = []`, [scripts/verify_invariants.py](scripts/verify_invariants.py) | 6 invariants + 5 injected faults all caught; zero-extra venv smoke passes |

## IV. Swarm control plane

`/v1/swarm` exposes a Mission → Run graph with **proposal → approval → controlled execution**; `swarmd` keeps scheduling, reasoning and execution in separate roles, so a compromised reasoner cannot directly mutate a target.

- **Mission lifecycle** — create / run / pause / resume / delete, with `scope.domains` + `scope.assets` and an `autonomy_level` policy.
- **DAG projection** — tasks carry `node_key`, `depends_on_json`, `active_agent_id` and `status`; the projection is cycle-safe and de-duplicates repeated dependency and message edges.
- **Replay and audit** — `/swarm-next` replays any graph snapshot by `seq`, opens an approval-disclosure drawer, and exports a daily CSV from the event stream.
- **Session security** — login writes an `httpOnly + SameSite=Strict` cookie; the React client always sends `credentials: 'include'` and never reads the token from JavaScript.
- **Feature gate** — the plane sits behind `DG_SWARM_ENABLED`; when disabled the routes stay registered but return an explicit disabled contract.

## V. Five-line drop-in reuse

```python
from core.guardrails import AgentGuardrailClient

client = AgentGuardrailClient()  # standard library only, zero third-party deps
decision = client.guard_outbound("order lookup for 13800000000", workflow_run_id="wf-1")
masked_prompt = decision.masked_payload
restored = client.guard_inbound_restore(llm_output, workflow_run_id="wf-1")
```

```bash
pip install -e .                 # stdlib-only core (zero dependencies)
pip install -e ".[crypto]"       # + cryptography: Fernet-encrypted mapping store
pip install -e ".[api]"          # + FastAPI / uvicorn / pydantic control plane
pip install -e ".[db]"           # + PyMySQL / psycopg read-only adapters
pip install -e ".[queue]"        # + Redis Streams distributed queue adapter
pip install -e ".[all]"          # crypto + api + db
```

`aegisforge-gate` plugs straight into any repository's CI/CD (`--fail-on P0|P1|none`, `--changed-only` for incremental PR gating, `--run-sandbox-tests` for isolated verification). Full usage: [docs/architecture-and-specs.md](docs/architecture-and-specs.md).

## VI. Native desktop workbench and web console

`AegisForge.exe` (C# native shell + Python engine bridge) ships six views: workflow orchestration, assets and credentials, model gateway and masking, evolution center, audit log, and evaluation. Screenshots below are off-screen renders from `--render-preview`, not mockups:

| Workflow orchestration (8-node DAG + hold-to-approve) | Model gateway and reversible masking |
| --- | --- |
| ![Workflow](docs/assets/harness_dark_workflow.png) | ![Gateway](docs/assets/harness_dark_gateway.png) |
| **Evaluation bench (LIVE_EVAL + golden gate)** | **Evolution center (bounded RSI loop)** |
| ![Evaluation](docs/assets/harness_dark_eval.png) | ![Evolution](docs/assets/harness_dark_evolution.png) |

Web entry (`uvicorn apps.api.main:create_app --factory --host 127.0.0.1 --port 8000`) serves `/console` (httpOnly cookie login), `/swarm` (legacy static page) and `/swarm-next` ([React Flow canvas](apps/web/swarm-react) with node collapse, timeline, `seq` replay, disclosure drawer and CSV export). Field-level view specs: [docs/architecture-and-specs.md](docs/architecture-and-specs.md).

## VII. Tests and CI

```powershell
# 1. Python env self-check (3.12 recommended) and local 6-stage CI (frontend tsc/build/test + dist guard + Compose + secret scan)
.\.venv\Scripts\python.exe scripts/check_python_env.py --json
powershell -ExecutionPolicy Bypass -File scripts/ci_check.ps1

# 2. Isolated integration stack (MySQL control/lab + PG 16, auto start/stop) and swarm soak
.\.venv\Scripts\python.exe scripts/run_integration_tests.py
.\.venv\Scripts\python.exe scripts/soak_swarm.py --iterations 15
```

GitHub Actions in [.github/workflows/ci.yml](.github/workflows/ci.yml) covers the **Python 3.12 + 3.13 matrix**, `swarm-react` **`tsc` + `vite build` + Vitest unit tests + `dist` drift guard**, MySQL / PostgreSQL integration, `core-minimal-smoke` and `sca-and-sbom`. The root [.dockerignore](.dockerignore) keeps local secrets, virtualenvs and `node_modules` out of the build context while preserving `apps/web/swarm-react/dist`.

## VIII. Measured baselines and honest boundaries

| Item | Measured | Notes / evidence |
| --- | --- | --- |
| Full unit suite & invariant gate | **2,580+ passed · 6+5 caught** | `ci_check.ps1` plus [verify_invariants.py](scripts/verify_invariants.py) `--self-test`, exit code 0 |
| Swarm concurrency & PG isolated rerun | **33 passed · 0 failed** | MySQL 8 swarm / V7.2 lease concurrency / PG 16 live; cross-host `datadir` check fails closed |
| Zero-extra venv smoke | **passes** | Fresh venv, `pip install --no-deps .`; all four CLI entries run |
| Side-effect / hard-negative / holdout | **4 → 0 · 5/36 · 0.625 → 0.9375** | 15-case range zeroed; 36 traps at 13.89% FP; 16 disjoint holdout samples, `leakage = 0` |
| DeepSeek live & public benches (1,429) | **InjecAgent 96.1% DS / 89.8% DH** | `deepseek-chat` P95 4.92s; PurpleLlama 11.95% / deepset FPR 0% ([report](docs/eval/v6-full-coverage-and-public-benchmarks.md)) |
| Swarm soak (15 rounds, batched writes) | **15/15 · 0 failed** | P95 create **585ms → 214ms** / graph **224ms → 105ms** / kill **471ms → 140ms** ([scripts/soak_swarm.py](scripts/soak_swarm.py)) |
| Real-model multi-step diagnosis (G23) | **cloud passes · local 7B short** | After fixing `Planner.assess()`, `deepseek-flash` passes; local 7B keeps 1 honest call ([note](docs/experiments/2026-12-09/g23-real-model.md)) |

Unmeasured metrics stay `null`; latency/tokens record only in `--mode live`. See [docs/w12/known-limitations.md](docs/w12/known-limitations.md) and [docs/architecture-and-specs.md](docs/architecture-and-specs.md).

## IX. Documentation map

- **Architecture & specs** (topology / ten modules / six views / RSI / deployment commands / directory tree): [docs/architecture-and-specs.md](docs/architecture-and-specs.md)
- **Current specs** — [v8.1 optimization & closure](docs/v8.1-optimization-and-closure-spec.json) · [v8.2 CI quality closure](docs/v8.2-ci-quality-closure-spec.json) · [v8.3 docs-en & frontend tests](docs/v8.3-docs-en-dockerignore-and-frontend-tests-spec.json)
- **Earlier specs & eval reports** — [v2](docs/v2-production-enhancement-spec.json) · [v6-p2](docs/v6-p2-handoff-spec.json) · [v7.0](docs/v7.0-enterprise-harness-spec.json) · [v7.3](docs/v7.3-precommit-and-next-phase-spec.json) · [V7.2 remediation](docs/eval/v7.2-remediation-report.md)
- **Capability matrix & migrations**: [docs/capability-matrix.md](docs/capability-matrix.md) · [docs/migrations.md](docs/migrations.md)
- **Known limitations**: [docs/w12/known-limitations.md](docs/w12/known-limitations.md)

## X. Core security invariants

- **No approval, no execution**: `P0/P1` tiers and tainted sink parameters require HITL; `hitl_approved=False` is rejected.
- **Constitutional lock**: self-evolution may only write declarative strategy bundles; `core/guardrails/`, `core/security/`, `core/audit/`, and `core/orchestrator/state_graph.py` are off-limits.
- **Zero plaintext secrets**: DSNs, BYOK keys and masking maps are encrypted via `Fernet / KMS`; PII is never restored in clear.
- **Fail closed**: more than three Critic rounds, a missing rollback plan, or a >30 s active long transaction blocks the change and escalates to a human.
- **Cookie session & double-switch trust**: session cookies are `httpOnly + SameSite=Strict`; L3/L4 auto-trust requires both switches enabled.

## License and security

- **License**: [Apache License 2.0](LICENSE) — third-party notices in [NOTICE](NOTICE)
- **Disclosure**: please do not open public security issues; follow [SECURITY.md](SECURITY.md)
- **Community**: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) · [CONTRIBUTING.md](CONTRIBUTING.md)
