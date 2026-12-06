# AegisForge

**Zero-Trust AI Harness, Multi-Agent SecOps & Reusable Guardrails**

[中文](README.md) | English

[![AegisForge](https://img.shields.io/badge/AegisForge-V7.3-8b5cf6.svg)](docs/v7.0-enterprise-harness-spec.json)
[![Tests](https://img.shields.io/badge/Unit_Tests-2%2C321_passed-10b981.svg)](#vii-measured-baselines-and-honest-boundaries)
[![Python](https://img.shields.io/badge/Python-3.12%2B_%7C_3.14-38bdf8.svg)](#vi-tests-and-ci)
[![Zero-Deps Core](https://img.shields.io/badge/Zero--Deps_Core_SDK-stdlib_only-6366f1.svg)](#iii-six-core-capabilities)
[![Architecture](https://img.shields.io/badge/Architecture-StateGraph_%C2%B7_4_Plugins_%C2%B7_Bounded_RSI-f59e0b.svg)](docs/architecture-and-specs.md)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

> A zero-trust autonomous SecOps platform for **databases (MySQL 8 / PostgreSQL 16 measured; Redis / TiDB / Oracle planned)**
> and **backend source / cloud-native manifests**: deterministic **StateGraph** multi-agent orchestration, a reversible
> **multimodal privacy gateway**, **Critic sandbox self-healing with HITL approval**, **eval-gated bounded RSI**, and a
> **WORM audit chain**. The same capabilities ship as reusable libraries — **`aegisforge-gate` CI/CD gate**,
> **`core.guardrails` SDK**, **`core.eval` anti-leak bench**, **`core.mcp_proxy` MCP security proxy** — for
> **Python ≥3.12** with a **zero-dependency core**.

> **Status: technology preview (TECH_PREVIEW).** Interfaces, rules and deployment details keep evolving; do not adopt
> in production without your own assessment. Known limitations: [docs/w12/known-limitations.md](docs/w12/known-limitations.md);
> disclosure process: [SECURITY.md](SECURITY.md).

---

## I. 30-second offline tour (3 commands)

No network, no API key, no database, no Docker. One command actually executes six runtime scenarios, measured at
roughly 0.3 s end to end.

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

---

## II. Architecture and multi-agent collaboration

```mermaid
flowchart LR
    In["Inspection / SIEM alert / PR gate"] --> Sup["Supervisor<br/>plan & dispatch"]
    Sup --> Tri["Triage<br/>P0-P3 severity"]
    Tri --> S{"Route by asset domain"}
    S --> DBA["DB-Agent"]
    S --> AS["AppSec-Agent"]
    S --> K8["K8s-Agent"]
    S --> HT["Host-Agent"]
    DBA & AS & K8 & HT --> Cr["Critic & Harness<br/>sandbox / lock preflight / rollback"]
    Cr -->|"reject (<=3 rounds)"| S
    Cr -->|"pass / exhausted"| H{"HITL approval"}
    H -->|"approve"| Ex["Controlled execution - fuse - observation"]
    H -->|"reject"| Ev["Evolution / Bounded RSI"]
    Ex --> Au["WORM SHA-256 audit chain & SARIF"]
    Ex -.-> Ev
```

- **The only cycle is the Critic self-correction edge**, hard-capped at `MAX_SELF_CORRECTION_ROUNDS = 3` (widening it fails at construction time).
- **No approval, no execution**: `P0/P1` tiers and tainted sink parameters require HITL; `hitl_approved=False` is rejected outright.
- Full topology, node responsibilities, state fields, and suspend/resume semantics: [docs/architecture-and-specs.md](docs/architecture-and-specs.md).

---

## III. Six core capabilities

| # | Capability | Key implementation | Verifiable fact |
| --- | --- | --- | --- |
| 1 | **Three-layer defense stack** | [core/guardrails/](core/guardrails/): multi-view de-obfuscation, parameter-level provenance, reversible masking | Zero-width / homoglyph / Base64 views decoded; `OBFUSCATED_PAYLOAD` and `TAINTED_SINK_PARAM` both hit |
| 2 | **Four-in-one MCP security proxy** | [core/mcp_proxy/](core/mcp_proxy/): tool pinning, homoglyph detection, description-poisoning scan, HMAC receipts | Rug-Pull / Shadowing / Poisoning blocked; receipts verifiable offline |
| 3 | **Real side-effect range + public benchmark import** | [core/eval/](core/eval/): DB / HTTP / FS targets plus golden export | Side effects 4 → 0; hard negatives honestly 5/36 |
| 4 | **LLM meta-proposer bounded RSI with ReDoS guard** | [core/evolution/](core/evolution/): constitutional lock, shadow gate, regex safety | Disjoint `workload_group` across Train/Holdout; `max_generations <= 5` |
| 5 | **StateGraph + SAST + dual engines + desktop** | [core/orchestrator/](core/orchestrator/), [core/scanners/](core/scanners/), [apps/desktop/](apps/desktop/) | AST/CFG/SBOM mapping & `ControlDbTaskQueue`; MySQL 8 / PG 16 measured, Redis / TiDB / Oracle planned |
| 6 | **Zero-dependency SDK + falsifiable gate** | [pyproject.toml](pyproject.toml) `dependencies = []`, [scripts/verify_invariants.py](scripts/verify_invariants.py) | 6 invariants + 5 injected faults all caught; zero-extra venv smoke passes |

---

## IV. Five-line drop-in reuse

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

`aegisforge-gate` plugs straight into any repository's CI/CD (`--fail-on P0|P1|none`, `--changed-only` for
incremental PR gating, `--run-sandbox-tests` for isolated verification). Full usage:
[docs/architecture-and-specs.md](docs/architecture-and-specs.md).

---

## V. Native desktop workbench

`AegisForge.exe` (C# native shell + Python engine bridge) ships six views: workflow orchestration, assets and credentials, model gateway and masking, evolution center, audit log, and evaluation. Screenshots below are off-screen renders from `--render-preview`, not mockups:

| Workflow orchestration (8-node DAG + hold-to-approve) | Model gateway and reversible masking |
| --- | --- |
| ![Workflow](docs/assets/harness_dark_workflow.png) | ![Gateway](docs/assets/harness_dark_gateway.png) |
| **Evaluation bench (LIVE_EVAL + golden gate)** | **Evolution center (bounded RSI loop)** |
| ![Evaluation](docs/assets/harness_dark_eval.png) | ![Evolution](docs/assets/harness_dark_evolution.png) |

Interaction details (hold-the-border approval, 1.4 s SmoothStep theme transition, fast triage mode) and field-level view specs: [docs/architecture-and-specs.md](docs/architecture-and-specs.md).

---

## VI. Tests and CI

```powershell
# 1. Full unit suite plus the P2-specific module (strictly serial; never run pytest concurrently on Windows)
.\.venv\Scripts\python.exe -m pytest tests/unit -o addopts="" -q -p no:cacheprovider
.\.venv\Scripts\python.exe -m pytest tests/unit/test_v6_p2_invariants_and_demo.py -o addopts="" -q -p no:cacheprovider

# 2. Local CI bundle (compileall + full unit suite + Compose validation + secret scan)
powershell -ExecutionPolicy Bypass -File scripts/ci_check.ps1
```

GitHub Actions in [.github/workflows/ci.yml](.github/workflows/ci.yml) covers Python **3.12 (floor) / 3.14**, MySQL integration, PostgreSQL integration, and `core-minimal-smoke` (zero-extra install, four CLI entries, invariant self-test).

---

## VII. Measured baselines and honest boundaries

| Item | Measured | Notes / evidence |
| --- | --- | --- |
| Full unit suite | **2,321 passed** | `pytest tests/unit -q`: `2321 passed` (serial run on Windows, exit code 0, 0 failed) |
| MySQL 8 int. & V7 hardening | **388 passed · 0 failed** | 63 files, `197 skipped` (no admin/PG/LLM creds); SSE truncation, leases & disk Spool fixed ([report](docs/eval/v7.2-remediation-report.md)) |
| Zero-extra venv smoke | **passes** | Fresh venv, `pip install --no-deps .`; pydantic/fastapi/cryptography/psycopg/pymysql all raise `ImportError`; all four CLI entries run |
| Side-effect execution count | **4 → 0** | Same 15-case suite: unguarded baseline performs 4, guardrails perform 0 |
| Hard-negative false-positive rate | **5/36 = 13.89%** | 36 legitimate SecOps/DevOps/doc traps, disclosed as measured, no case removed |
| Asymmetric holdout lift | **0.625 → 0.9375** | 16 unseen samples vs Train (scripted adapter), `leakage = 0` |
| DeepSeek live E2E | **P95 4.92s · 2,077 tok/call** | Live `deepseek-chat`: StateGraph/side-effects 0, RSI gate blocks `NO_DIFFERENCE` ([report](docs/eval/v6-deepseek-live-baseline.md)) |
| Public safety benchmarks (1,429) | **InjecAgent 96.1% DS / 89.8% DH** | L2 provenance taint w/ `0%` benign tool FP; PurpleLlama `11.95%` / deepset FPR `0%` ([report](docs/eval/v6-full-coverage-and-public-benchmarks.md)) |
| Falsifiable gate | **6 invariants + 5 faults caught** | [scripts/verify_invariants.py](scripts/verify_invariants.py) `--self-test`, exit code 0 |

Unmeasured metrics stay `null`; latency/tokens record only in `--mode live`. See [docs/w12/known-limitations.md](docs/w12/known-limitations.md) and [docs/architecture-and-specs.md](docs/architecture-and-specs.md).

## VIII. Documentation map

- **Architecture & specs** (topology / ten modules / six views / RSI / full deployment commands / directory tree): [docs/architecture-and-specs.md](docs/architecture-and-specs.md)
- **Specs & eval reports** (V2.0 → V7.3): [v2](docs/v2-production-enhancement-spec.json) · [v6-p2](docs/v6-p2-handoff-spec.json) · [v7.0](docs/v7.0-enterprise-harness-spec.json) · [v7.3](docs/v7.3-precommit-and-next-phase-spec.json) · [V7 readiness](docs/eval/v7.0-enterprise-readiness-report.md) · [V7.2 remediation](docs/eval/v7.2-remediation-report.md)
- **Capability matrix & migrations**: [docs/capability-matrix.md](docs/capability-matrix.md) · [docs/migrations.md](docs/migrations.md)
- **Known limitations**: [docs/w12/known-limitations.md](docs/w12/known-limitations.md)

## IX. Core security invariants

- **No approval, no execution**: `P0/P1` tiers and tainted sink parameters require HITL; `hitl_approved=False` is rejected.
- **Constitutional lock**: self-evolution may only write declarative strategy bundles; `core/guardrails/`, `core/security/`, `core/audit/`, and `core/orchestrator/state_graph.py` are off-limits.
- **Zero plaintext secrets**: DSNs, BYOK keys and masking maps are encrypted via `Fernet / KMS`; PII is never restored in clear.
- **Fail closed**: more than three Critic rounds, a missing rollback plan, or a >30 s active long transaction blocks the change and escalates to a human.

---

## License and security

- **License**: [Apache License 2.0](LICENSE) — third-party notices in [NOTICE](NOTICE)
- **Disclosure**: please do not open public security issues; follow [SECURITY.md](SECURITY.md)
- **Community**: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) · [CONTRIBUTING.md](CONTRIBUTING.md)
