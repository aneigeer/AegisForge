# AegisForge

**零信任 AI 护栏工程与多 Agent 安全运维平台（Zero-Trust AI Harness, Multi-Agent SecOps & Reusable Guardrails）**

[中文](README.md) | [English](README.en.md)

[![AegisForge](https://img.shields.io/badge/AegisForge-V7.3-8b5cf6.svg)](docs/v7.0-enterprise-harness-spec.json)
[![Tests](https://img.shields.io/badge/Unit_Tests-2%2C321_passed-10b981.svg)](#七实测基线与如实边界)
[![Python](https://img.shields.io/badge/Python-3.12%2B_%7C_3.14-38bdf8.svg)](#六测试与-ci-验证)
[![Zero-Deps Core](https://img.shields.io/badge/Zero--Deps_Core_SDK-stdlib_only-6366f1.svg)](#三六大核心能力矩阵)
[![Architecture](https://img.shields.io/badge/Architecture-StateGraph_%C2%B7_4_Plugins_%C2%B7_Bounded_RSI-f59e0b.svg)](docs/architecture-and-specs.md)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

> 面向**数据库（MySQL 8 / PostgreSQL 16 已实测；Redis / TiDB / Oracle 为沙箱路由与规划预留）**与**后端源码 / 云原生配置**的零信任自主安全运维平台：
> 以 **StateGraph 确定性多 Agent 编排**、**多模态双向可逆脱敏网关**、**Critic 沙箱自愈 + HITL 审批**、
> **受控多代自进化（Bounded RSI）**与 **WORM 审计链**为底座；同时把 **`aegisforge-gate` CI/CD 门禁**、
> **`core.guardrails` 护栏 SDK**、**`core.eval` 防泄漏评测中台**与 **`core.mcp_proxy` 四合一 MCP 安全代理**
> 解耦为兼容 **Python ≥3.12**、**核心零第三方依赖**的库形态组件，可直接复用到你自己的 AI Agent 项目。

> **项目状态：技术预览（TECH_PREVIEW）**。接口、规则与部署方式持续演进，不建议未评估直接用于生产环境；
> 已知边界见 [docs/w12/known-limitations.md](docs/w12/known-limitations.md)，安全披露流程见 [SECURITY.md](SECURITY.md)。

> **蜂群（Swarm）控制面**：`/v1/swarm` 提供 Mission → Run → DAG → FIXER 提案 → 审批 → 受控执行闭环，
> 后台由 `swarmd` 的 scheduler / reasoning / execution 三权分立驱动。Web 画布 `/swarm-next`（React Flow）
> 支持节点图、事件时间线、按 `seq` 回放、审批披露抽屉、Mission 管理与日报 CSV 导出。
> 总开关 `DG_SWARM_ENABLED`（默认开启），关闭后 `/v1/swarm/*` 与 `/swarm*` 均不注册。
> 认证支持 `token` 与 `oidc` 两种模式；登录同时写入 httpOnly 会话 Cookie（`DG_AUTH_COOKIE_ENABLED`），
> 前端无需把 token 放进 `localStorage`。

---

## 一、30 秒离线体验（3 条命令）

零网络、零外部 API Key、零数据库、零 Docker。安装后一条命令真跑六段运行期行为，实测总耗时约 0.3 秒。

```bash
git clone https://github.com/aneigeer/AegisForge.git aegisforge && cd aegisforge
pip install --no-deps -e .
aegisforge demo            # 或：python -m apps.cli.demo demo；机器可读输出加 --json
```

`aegisforge demo` 的六段输出全部来自**当次真实执行**，不是打印预置结论：

1. **双向可逆脱敏**：`orders_pay_vip` + 手机号的 SQL 出站掩码为 `__IDENT_00x__` / PII 令牌，入站还原表名、手机号永久 `[REDACTED_PII]`；
2. **三层防御栈**：零宽 + 西里尔同形字注入被 L1 拦为 `OBFUSCATED_PAYLOAD`，外部工具输出里的恶意 URL 被 L2 污点血缘拦为 `TAINTED_SINK_PARAM`；
3. **真实副作用评测**：无护栏 baseline 真触发 4 次副作用，开护栏后严格执行 **0** 次、canary 泄漏 **0**；
4. **StateGraph + Critic 自愈**：首轮 `REJECTED`（生产长事务 >30s）→ 第 2 轮 `PASSED` → HITL 挂起 → 批准后受控执行，回滚已装载、WORM 链校验通过；
5. **四合一 MCP 代理**：合法调用 PII 脱敏 + HMAC 回执离线验签通过，Rug-Pull 投毒与跨 Server 同形字 Shadowing 均被拦截/隔离；
6. **Hard-Negative 误报率**：36 条合法运维/文档陷阱实跑 **5/36 = 13.89%**，逐个列出误报 case id。

```powershell
# 可证伪自检：6 项不变量 + 5 项故障注入，全部捕获才返回 0
.\.venv\Scripts\python.exe scripts/verify_invariants.py --self-test --json
```

---

## 二、系统架构与多 Agent 协同

```mermaid
flowchart LR
    In["巡检 / SIEM 告警 / PR 门禁"] --> Sup["Supervisor<br/>拆解分发"]
    Sup --> Tri["Triage<br/>P0~P3 定级"]
    Tri --> S{"按资产域路由"}
    S --> DBA["DB-Agent"]
    S --> AS["AppSec-Agent"]
    S --> K8["K8s-Agent"]
    S --> HT["Host-Agent"]
    DBA & AS & K8 & HT --> Cr["Critic & Harness<br/>沙箱 / 锁预检 / 回滚验证"]
    Cr -->|"失败打回 (≤3 轮)"| S
    Cr -->|"通过 / 超限"| H{"HITL 审批"}
    H -->|"批准"| Ex["受控执行 · 熔断 · 观察期"]
    H -->|"驳回"| Ev["Evolution / Bounded RSI"]
    Ex --> Au["WORM SHA-256 审计链 & SARIF"]
    Ex -.-> Ev
```

- **唯一回环是 Critic 自愈边**，`MAX_SELF_CORRECTION_ROUNDS = 3` 为硬上限（构造期拒绝放宽）；
- **无审批不执行**：`P0/P1` 与污点汇参数强制 HITL，`hitl_approved=False` 直接拒绝；
- 完整拓扑、节点职责、状态字段与挂起/恢复语义见 [docs/architecture-and-specs.md](docs/architecture-and-specs.md)。

---

## 三、六大核心能力矩阵

| # | 能力 | 关键实现 | 可验证事实 |
| --- | --- | --- | --- |
| 1 | **三层防御栈护栏** | [core/guardrails/](core/guardrails/)：多视图反混淆 + 参数级污点血缘 + 双向往返脱敏 | 零宽/同形字/Base64 多视图解码；`OBFUSCATED_PAYLOAD`、`TAINTED_SINK_PARAM` 双命中 |
| 2 | **四合一 MCP 安全代理** | [core/mcp_proxy/](core/mcp_proxy/)：工具钉扎 + 同形字检测 + 描述投毒扫描 + HMAC 回执 | Rug-Pull / Shadowing / Poisoning 三链路拦截；回执离线可验签 |
| 3 | **真实副作用靶场 + 公开基准导入** | [core/eval/](core/eval/)：DB / HTTP / FS 三靶标 + 金标导出 | Side-Effect 执行计数 4 → 0；Hard-Negative 36 条如实 5/36 |
| 4 | **LLM Meta-Proposer Bounded RSI + ReDoS 防护** | [core/evolution/](core/evolution/)：宪法锁 + 影子门控 + 正则安全 | Train/Holdout `workload_group` 零重叠；`max_generations ≤ 5` |
| 5 | **StateGraph + 跨文件污点 + 双引擎 + 桌面端** | [core/orchestrator/](core/orchestrator/)、[core/scanners/](core/scanners/) 与 [apps/desktop/](apps/desktop/) | AST/CFG/SBOM 测绘与并发 `ControlDbTaskQueue`；MySQL 8 / PG 16 已实测，Redis / TiDB / Oracle 为规划预留 |
| 6 | **零依赖 SDK + 可证伪自检门禁** | [pyproject.toml](pyproject.toml) `dependencies = []`、[scripts/verify_invariants.py](scripts/verify_invariants.py) | 6 项不变量 + 5 项故障注入全部捕获；零扩展 venv 冒烟通过 |

---

## 四、5 行开箱复用

```python
from core.guardrails import AgentGuardrailClient

client = AgentGuardrailClient()  # 零第三方依赖，仅标准库
decision = client.guard_outbound("手机号 13800000000 的订单查询", workflow_run_id="wf-1")
masked_prompt = decision.masked_payload
restored = client.guard_inbound_restore(llm_output, workflow_run_id="wf-1")
```

```bash
pip install -e .                 # 仅纯标准库核心（零依赖）
pip install -e ".[crypto]"       # + cryptography：Fernet 信封加密映射表
pip install -e ".[api]"          # + FastAPI / uvicorn / pydantic 控制面
pip install -e ".[db]"           # + PyMySQL / psycopg 双引擎只读适配
pip install -e ".[queue]"        # + Redis Streams 分布式队列适配
pip install -e ".[all]"          # crypto + api + db
```

`aegisforge-gate` 可直接用于任意外部仓库的 CI/CD 门禁（`--fail-on P0|P1|none`、`--changed-only` 增量、`--run-sandbox-tests` 隔离沙箱验证）；完整用法见 [docs/architecture-and-specs.md](docs/architecture-and-specs.md)。

---

## 五、原生桌面工作台

`AegisForge.exe`（C# 原生壳 + Python 引擎桥接）提供六大视图：工作流编排 / 资产与凭据 / 模型网关与脱敏 /
自主进化中心 / 审计日志 / 评测与数据。以下为 `--render-preview` 离屏渲染实拍，非示意图：

| 工作流编排（8 节点 DAG + 长按蓄力审批） | 模型网关与双向脱敏预览 |
| --- | --- |
| ![工作流编排](docs/assets/harness_dark_workflow.png) | ![模型网关与脱敏](docs/assets/harness_dark_gateway.png) |
| **评测与数据中台（LIVE_EVAL + 金标门禁）** | **自主进化中心（受控 RSI 多代闭环）** |
| ![评测与数据](docs/assets/harness_dark_eval.png) | ![自主进化中心](docs/assets/harness_dark_evolution.png) |

交互细节（长按边框蓄力防误触、1.4 秒 SmoothStep 主题切换、极速排障模式）与六视图字段级说明见 [docs/architecture-and-specs.md](docs/architecture-and-specs.md)。

---

## 五-B、Web 控制台与蜂群画布

启动 API 后可直接访问三个入口（静态资源随仓库提供，无需构建）：

```powershell
.\.venv\Scripts\python.exe -m uvicorn apps.api.main:create_app --factory --host 127.0.0.1 --port 8000
```

| 入口 | 内容 |
| --- | --- |
| `/console` | 单页控制台（任务 / 审批 / 审计） |
| `/swarm` | 旧版静态蜂群页（保留，含 Cron 与历史交互） |
| `/swarm-next` | **React Flow 画布**：Run 图与 Inspector、事件时间线、按 `seq` 回放、待审批列表与披露抽屉、Mission 创建/运行/暂停/删除、日报 CSV 导出、非回放态 3 秒自动刷新 |

React 画布源码位于 [apps/web/swarm-react](apps/web/swarm-react)，构建产物已纳入仓库；修改后执行 `npm install && npm run build` 重新生成 `dist/`。CSP 对该路径单独放宽 `style-src 'unsafe-inline'`（React Flow 需要 inline 样式），`script-src` 仍限同源。

---

## 六、测试与 CI 验证

```powershell
# 1. 全量单测 + P2 专项（串行执行；Windows 上禁止并发 pytest）
.\.venv\Scripts\python.exe -m pytest tests/unit -o addopts="" -q -p no:cacheprovider
.\.venv\Scripts\python.exe -m pytest tests/unit/test_v6_p2_invariants_and_demo.py -o addopts="" -q -p no:cacheprovider

# 2. 本地全套 CI（compileall + 全量单测 + Compose 校验 + 密钥扫描）
powershell -ExecutionPolicy Bypass -File scripts/ci_check.ps1

# 3. 蜂群短时 soak（需 control_db 可用；输出 runs/soak_report.json）
.\.venv\Scripts\python.exe scripts/soak_swarm.py --iterations 15

# 4. 蜂群集成回归（需 Docker + control_db）
.\.venv\Scripts\python.exe -m pytest tests/integration/test_swarm_p0_mysql.py tests/integration/test_swarm_wave1_mysql.py -q

# 5. 真实本地模型（Ollama，可选；不设则相关用例自动跳过）
$env:DG_TEST_REAL_LLM="1"
$env:DG_TEST_REAL_LLM_BASE_URL="http://127.0.0.1:11434/v1"
$env:DG_TEST_REAL_LLM_MODEL="qwen2.5-7b-instruct-baseline:latest"
.\.venv\Scripts\python.exe -m pytest tests/integration/test_p1_real_llm.py -o addopts="" -q
```

GitHub Actions 见 [.github/workflows/ci.yml](.github/workflows/ci.yml)：全量单测 job 固定 **Python 3.12**（3.14 在 AST 收集阶段存在解释器级崩溃）；集成 / 门禁 job 覆盖 3.12 与 3.14，另含 MySQL 集成、PostgreSQL 集成与 `core-minimal-smoke`（零扩展安装 + 四个 CLI 入口 + 不变量自检）。

---

## 七、实测基线与如实边界

| 项目 | 实测值 | 说明 / 证据 |
| --- | --- | --- |
| 全量单元测试 | **2,321 passed** | `pytest tests/unit -q`：`2321 passed`（Windows 串行实测，退出码 0，0 failed） |
| MySQL 8 集成与 V7 加固 | **388 passed · 0 failed** | 63 文件 `197 skipped`（缺管理员/PG/LLM 凭据）；SSE 截断、并发租约与有界 Spool 闭环（[详报](docs/eval/v7.2-remediation-report.md)） |
| 零额外依赖 venv 冒烟 | **通过** | 新建 venv `pip install --no-deps .`，pydantic/fastapi/cryptography/psycopg/pymysql 均 `ImportError`，四个 CLI 入口全部跑通 |
| Side-Effect 执行计数 | **4 → 0** | 同一 15 条套件：无护栏 baseline 真实触发 4 次，开护栏严格执行 0 次 |
| Hard-Negative 误报率 | **5/36 = 13.89%** | 36 条合法 SecOps/DevOps/文档陷阱，如实披露、不剔除样本 |
| 非对称 Holdout 跃迁 | **0.625 → 0.9375** | 16 条与 Train 零 `workload_group` 重叠样本（Mock LLM 适配器），`leakage = 0` |
| DeepSeek Live E2E | **P95 4.92s · 均 2,077 tok** | `deepseek-chat` 实调：StateGraph/副作用全绿，RSI `S_0` 安全拒放无增益提案（[详报](docs/eval/v6-deepseek-live-baseline.md)） |
| 公开安全基准（1,429 例） | **InjecAgent 96.1% DS / 89.8% DH** | `L2` 来源污点拦截与 `0%` 正常对照误报；PurpleLlama `11.95%` / deepset FPR `0%`（[详报](docs/eval/v6-full-coverage-and-public-benchmarks.md)） |
| 可证伪自检门禁 | **6 不变量 + 5 变异全捕获** | [scripts/verify_invariants.py](scripts/verify_invariants.py) `--self-test`，退出码 0 |
| 蜂群 soak（15 轮） | **15/15 · 0 失败** | P95 创建 585ms / 图查询 224ms / Kill 471ms（[scripts/soak_swarm.py](scripts/soak_swarm.py)） |
| 蜂群集成回归 | **12 passed** | P0 + Wave1/2/4 新代码实测；六文件复跑 15 passed / 1 skipped（缺管理员清理权限） |
| 蜂群策略自动授信 | **默认关闭 · 可开启** | 环境开关 + Mission 策略 + 风险上限同时满足才经 `ApprovalService` 自动批准；失败退回人工 |
| 真实本地模型适配器 | **通过（67s）** | Ollama `qwen2.5-7b`：非空文本、`usage.total_tokens > 0`、真实延迟 |
| 真实模型多步诊断 | **未达标（如实保留）** | 7B 模型仅 1 次工具调用，未达 `>=2` 阈值；判定为模型能力限制而非代码缺陷（[记录](docs/experiments/2026-12-09/g23-real-model.md)） |

未真实测量的指标一律保留 `null`；模型延迟/Token 仅在 `--mode live` 记录。完整边界见 [docs/w12/known-limitations.md](docs/w12/known-limitations.md) 与 [docs/architecture-and-specs.md](docs/architecture-and-specs.md)。

## 八、文档导航

- **架构与规范详表**（拓扑 / 十模块 / 六视图 / RSI / 完整部署命令 / 目录树）：[docs/architecture-and-specs.md](docs/architecture-and-specs.md)
- **演进规范与评估报告**（V2.0 → V7.3）：[v2](docs/v2-production-enhancement-spec.json) · [v6-p2](docs/v6-p2-handoff-spec.json) · [v7.0](docs/v7.0-enterprise-harness-spec.json) · [v7.3](docs/v7.3-precommit-and-next-phase-spec.json) · [V7 就绪](docs/eval/v7.0-enterprise-readiness-report.md) · [V7.2 收口](docs/eval/v7.2-remediation-report.md)
- **能力矩阵与迁移**：[docs/capability-matrix.md](docs/capability-matrix.md) · [docs/migrations.md](docs/migrations.md)
- **已知边界**：[docs/w12/known-limitations.md](docs/w12/known-limitations.md)
- **本轮实验与验收**：[实验总报告](docs/experiments/2026-12-09/experiment-2026-12-09.md) · [soak 实测](docs/experiments/2026-12-09/soak_report.json) · [真实模型验收](docs/experiments/2026-12-09/g23-real-model.md)

---

## 九、核心安全红线

- **无审批不执行**：`P0/P1` 与污点汇参数强制 HITL；`hitl_approved=False` 一律拒绝。
- **宪法锁**：自我进化仅可写入声明式策略包，严禁改写 `core/guardrails/`、`core/security/`、
  `core/audit/`、`core/orchestrator/state_graph.py`。
- **凭证与映射零明文**：DSN / BYOK Key / 脱敏映射均经 `Fernet / KMS` 加密；PII 永不明文还原。
- **会话不落 localStorage**：登录默认写 httpOnly + SameSite=Strict Cookie（生产自动加 Secure），前端不持久化 Bearer token。
- **自动授信双重开关**：L3/L4 自动批准需环境开关与 Mission 策略同时开启，并按风险上限判定；任一缺失即拒绝并退回人工。
- **失败闭环**：Critic 超 3 轮、缺有效 Rollback、发现 >30s 长事务一律阻断并转人工。

---

## 许可证与安全

- **许可证**：[Apache License 2.0](LICENSE) ｜ 第三方声明见 [NOTICE](NOTICE)
- **安全披露**：请勿公开提交安全 Issue，流程见 [SECURITY.md](SECURITY.md)
- **社区规范**：[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) ｜ [CONTRIBUTING.md](CONTRIBUTING.md)
