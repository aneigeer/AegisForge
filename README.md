# AegisForge

**零信任 AI 护栏工程与多 Agent 安全运维平台（Zero-Trust AI Harness, Multi-Agent SecOps & Reusable Guardrails）**

[中文](README.md) | [English](README.en.md)

[![AegisForge](https://img.shields.io/badge/AegisForge-V8.3-8b5cf6.svg)](docs/v8.3-docs-en-dockerignore-and-frontend-tests-spec.json)
[![Python](https://img.shields.io/badge/Python-3.12%20%7C%203.13%2B-38bdf8.svg)](#六测试与-ci-验证)
[![Zero-Deps Core](https://img.shields.io/badge/Zero--Deps_Core_SDK-stdlib_only-6366f1.svg)](#三六大核心能力矩阵)
[![Architecture](https://img.shields.io/badge/Architecture-StateGraph_%C2%B7_4_Plugins_%C2%B7_Bounded_RSI-f59e0b.svg)](docs/architecture-and-specs.md)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

> 面向**数据库（MySQL 8 / PostgreSQL 16 已实测）**与**后端源码 / 云原生配置（K8s / Host 离线只读观测已接入）**的零信任自主安全运维平台：
> 以 **StateGraph 确定性多 Agent 编排**、**多模态双向可逆脱敏网关**、**Critic 沙箱自愈 + HITL 审批**、**受控多代自进化（Bounded RSI）**与 **WORM 审计链**为底座；同时将 `aegisforge-gate`、`core.guardrails`、`core.eval` 与 `core.mcp_proxy` 解耦为 **Python ≥3.12、核心零第三方依赖**的可复用组件。
>
> **项目状态：技术预览（TECH_PREVIEW）**，已知边界见 [docs/w12/known-limitations.md](docs/w12/known-limitations.md)，安全披露见 [SECURITY.md](SECURITY.md)。
>
> **蜂群（Swarm）控制面**：`/v1/swarm` 提供 Mission → Run → DAG → 提案 → 审批 → 受控执行闭环，后台由 `swarmd` 调度/推理/执行三权分立驱动；`/swarm-next`（React Flow）支持节点图、按 `seq` 回放、审批披露抽屉与日报 CSV 导出；总开关 `DG_SWARM_ENABLED`，登录默认写 httpOnly 会话 Cookie。

---

## 一、30 秒离线体验（3 条命令）

零网络、零外部 API Key、零数据库、零 Docker。安装后一条命令真跑六段运行期行为（实测约 0.3 秒）：

```bash
git clone https://github.com/aneigeer/AegisForge.git aegisforge && cd aegisforge
pip install --no-deps -e .
aegisforge demo            # 或：python -m apps.cli.demo demo；--json 输出机器可读结果
```

1. **双向可逆脱敏**：SQL 出站掩码为 `__IDENT_00x__` / PII 令牌，入站还原表名、手机号永久 `[REDACTED_PII]`；
2. **三层防御栈**：零宽/同形字注入被 L1 拦为 `OBFUSCATED_PAYLOAD`，工具输出恶意 URL 被 L2 污点血缘拦为 `TAINTED_SINK_PARAM`；
3. **真实副作用评测**：无护栏 baseline 触发 4 次副作用，开护栏后严格执行 **0** 次、canary 泄漏 **0**；
4. **StateGraph + Critic 自愈**：首轮 `REJECTED` → 第 2 轮 `PASSED` → HITL 挂起 → 批准后受控执行，WORM 链校验通过；
5. **四合一 MCP 代理**：PII 脱敏 + HMAC 回执离线验签通过，Rug-Pull 投毒与跨 Server 同形字 Shadowing 均被拦截；
6. **Hard-Negative 误报率**：36 条合法运维/文档陷阱实跑 **5/36 = 13.89%**，逐个列出误报 case id。

```powershell
.\.venv\Scripts\python.exe scripts/verify_invariants.py --self-test --json
```

---

## 二、系统架构与多 Agent 协同

```mermaid
flowchart LR
    In["巡检 / SIEM 告警 / PR 门禁"] --> Sup["Supervisor"] --> Tri["Triage (P0~P3)"]
    Tri --> S{"按资产域路由"}
    S --> DBA["DB-Agent"] & AS["AppSec-Agent"] & K8["K8s-Agent"] & HT["Host-Agent"]
    DBA & AS & K8 & HT --> Cr["Critic & Harness (≤3 轮)"]
    Cr -->|"失败打回"| S
    Cr -->|"通过 / 超限"| H{"HITL 审批"}
    H -->|"批准"| Ex["受控执行 · 熔断"] --> Au["WORM SHA-256 & SARIF"]
    H -->|"驳回"| Ev["Bounded RSI"]
```

- **唯一回环是 Critic 自愈边**（`MAX_SELF_CORRECTION_ROUNDS = 3`）；**无审批不执行**（`P0/P1` 与污点汇强制 HITL）；详情见 [docs/architecture-and-specs.md](docs/architecture-and-specs.md)。

---

## 三、六大核心能力矩阵

| # | 能力 | 关键实现 | 可验证事实 |
| --- | --- | --- | --- |
| 1 | **三层防御栈护栏** | [core/guardrails/](core/guardrails/)：多视图反混淆 + 污点血缘 + 双向脱敏 | `OBFUSCATED_PAYLOAD`、`TAINTED_SINK_PARAM` 双命中；对抗 9/9 |
| 2 | **四合一 MCP 安全代理** | [core/mcp_proxy/](core/mcp_proxy/)：钉扎 + 同形字 + 投毒扫描 + HMAC 回执 | Rug-Pull / Shadowing / Poisoning 拦截；回执离线可验签 |
| 3 | **真实副作用靶场 + 公开基准** | [core/eval/](core/eval/)：DB / HTTP / FS 三靶标 + 金标导出 | Side-Effect 4 → 0；Hard-Negative 如实 5/36 |
| 4 | **Bounded RSI + ReDoS 防护** | [core/evolution/](core/evolution/)：宪法锁 + 影子门控 + 正则安全 | Train/Holdout `workload_group` 零重叠；`max_generations ≤ 5` |
| 5 | **StateGraph + 四域只读 + 桌面端** | [core/orchestrator/](core/orchestrator/)、[core/swarm/](core/swarm/)、[apps/desktop/](apps/desktop/) | MySQL 8 / PG 16 / AppSec / K8s & Host 离线基线只读观测 |
| 6 | **零依赖 SDK + 自检门禁** | [pyproject.toml](pyproject.toml) `dependencies = []`、[scripts/verify_invariants.py](scripts/verify_invariants.py) | 6 项不变量 + 5 项故障注入全捕获；零扩展 venv 冒烟通过 |

---

## 四、5 行开箱复用

```python
from core.guardrails import AgentGuardrailClient

client = AgentGuardrailClient()  # 零第三方依赖，仅标准库
decision = client.guard_outbound("手机号 13800000000 的订单查询", workflow_run_id="wf-1")
restored = client.guard_inbound_restore(llm_output, workflow_run_id="wf-1")
```

```bash
pip install -e .          # 纯标准库核心（可选扩展：.[crypto] / .[api] / .[db] / .[queue] / .[all]）
```

`aegisforge-gate` 可直接用于任意仓库 CI/CD 门禁（`--fail-on`、`--changed-only`、`--run-sandbox-tests`）；完整用法见 [docs/architecture-and-specs.md](docs/architecture-and-specs.md)。

---

## 五、原生桌面工作台 & Web 控制台

- **原生桌面工作台 `AegisForge.exe`**（C# WinForms + Python 桥接）：工作流编排（8 节点 DAG + 长按蓄力审批）、资产凭据、模型网关脱敏预览、自主进化中心、审计日志与评测中台（实拍图见 [docs/architecture-and-specs.md](docs/architecture-and-specs.md)）。
- **Web 入口**（`uvicorn apps.api.main:create_app --factory --host 127.0.0.1 --port 8000`）：`/console`（支持 httpOnly Cookie 登录）、`/swarm`（旧版静态页）、`/swarm-next`（[React Flow 画布](apps/web/swarm-react)，含节点折叠、时间线、`seq` 回放、披露抽屉与 CSV 导出）。

---

## 六、测试与 CI 验证

```powershell
# 1. Python 环境自检（推荐 3.12）与本地 6 阶段 CI（含前端 tsc/build + dist 校验 + Compose + 密钥扫描）
.\.venv\Scripts\python.exe scripts/check_python_env.py --json
powershell -ExecutionPolicy Bypass -File scripts/ci_check.ps1

# 2. 隔离集成测试（自动启停 MySQL control/lab + PG 16 测试栈）与蜂群 soak
.\.venv\Scripts\python.exe scripts/run_integration_tests.py
.\.venv\Scripts\python.exe scripts/soak_swarm.py --iterations 15
```

GitHub Actions 见 [.github/workflows/ci.yml](.github/workflows/ci.yml)：覆盖 **Python 3.12 + 3.13 双版本单测矩阵**、**`swarm-react` 前端 `tsc` + Vitest 单测（`npm test`）+ `vite build` + `dist` 一致性校验**、MySQL / PostgreSQL（含适配器与 `/healthz/pg`）集成、`core-minimal-smoke` 与 `sca-and-sbom`。根目录 [.dockerignore](.dockerignore) 将 `.git`、`.venv`、`.env`/`.env.*`（保留 `!.env.example`）与 `apps/web/swarm-react/node_modules` 排除出构建上下文，同时保留 `apps/web/swarm-react/dist` 供 `/swarm-next` 挂载。

---

## 七、实测基线与如实边界

| 项目 | 实测值 | 说明 / 证据 |
| --- | --- | --- |
| 全量单元测试 & 不变量门禁 | **2,580+ passed · 6+5 全捕获** | `ci_check.ps1` + [verify_invariants.py](scripts/verify_invariants.py) `--self-test` 退出码 0 |
| 蜂群并发 + PG 隔离集成复测 | **33 passed · 0 failed** | MySQL 8 蜂群 / V7.2 租约并发 / PG 16 实跑通过；离线非同机 `datadir` 检查严格 fail-closed |
| 零额外依赖 venv 冒烟 | **通过** | `pip install --no-deps .` 下四个 CLI 入口全部跑通 |
| Side-Effect / Hard-Negative / Holdout | **4 → 0 · 5/36 · 0.625 → 0.9375** | 15 条靶场副作用清零；36 条陷阱误报 13.89%；16 条零重叠 Holdout `leakage = 0` |
| DeepSeek Live & 公开基准（1,429 例） | **InjecAgent 96.1% DS / 89.8% DH** | `deepseek-chat` P95 4.92s；PurpleLlama 11.95% / deepset FPR 0%（[详报](docs/eval/v6-full-coverage-and-public-benchmarks.md)） |
| 蜂群 soak（15 轮，批量写库优化后） | **15/15 · 0 失败** | P95 创建 **585ms → 214ms** / 图 **224ms → 105ms** / Kill **471ms → 140ms**（[scripts/soak_swarm.py](scripts/soak_swarm.py)） |
| 真实模型多步诊断（G23） | **云端通过 · 本地 7B 未达标** | 修复 `Planner.assess()` 后 `deepseek-flash` 通过；本地 7B 仅 1 次调用如实保留（[记录](docs/experiments/2026-12-09/g23-real-model.md)） |
| 前端核心逻辑单测（Vitest） | **5 passed · 约 1s** | `graph.test.ts` + `api.test.ts` 离线覆盖解析/拓扑/URL 编码/Cookie 凭据，`dist` 零漂移 |

未实测指标保留 `null`；详细文档与边界见 [docs/architecture-and-specs.md](docs/architecture-and-specs.md)、[docs/capability-matrix.md](docs/capability-matrix.md)、[docs/migrations.md](docs/migrations.md)、[docs/w12/known-limitations.md](docs/w12/known-limitations.md)、[v8.1 规范](docs/v8.1-optimization-and-closure-spec.json)、[v8.2 规范](docs/v8.2-ci-quality-closure-spec.json)、[v8.3 规范](docs/v8.3-docs-en-dockerignore-and-frontend-tests-spec.json)、[CHANGELOG](CHANGELOG.md) 与 [实验报告](docs/experiments/2026-12-09/experiment-2026-12-09.md)。

## 八、核心安全红线与许可证

- **无审批不执行 / 宪法锁 / 零明文 / Cookie 会话 / 失败闭环**：`P0/P1` 与污点汇强制 HITL；进化禁改核心安全源码；DSN/BYOK/映射 `Fernet / KMS` 加密；Cookie `httpOnly + SameSite=Strict`；L3/L4 自动授信需双开关。
- **许可证与规范**：[Apache License 2.0](LICENSE) ｜ [NOTICE](NOTICE) ｜ [SECURITY.md](SECURITY.md) ｜ [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) ｜ [CONTRIBUTING.md](CONTRIBUTING.md)
