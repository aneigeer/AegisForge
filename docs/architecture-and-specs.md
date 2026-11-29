# AegisForge 架构与规范详表（Architecture & Specs）

本文承接从 [README.md](../README.md) 移出的详尽工程细节：状态机拓扑、十模块与四大领域插件、
原生桌面端六大视图、受控 RSI 闭环、完整部署命令、目录树、历史规范索引，以及 V6.0 新增的
PostgreSQL CI 与真实模型基线脚本。README 只保留"30 秒能跑起来"的最短路径，实现级细节以本文为准。

- 返回：[README.md](../README.md) ｜ [README.en.md](../README.en.md)
- 已知边界：[docs/w12/known-limitations.md](w12/known-limitations.md)

---

## 一、StateGraph 多 Agent 协同拓扑

图结构是**确定性 DAG**，唯一的回环是 Critic 自愈边；控制面节点（`hitl` / `execute` / `finalize`）
不是 Agent，只做人工断点、受控执行与收尾统计，同样遵守"无审批不执行"。

```mermaid
flowchart TD
    Input["巡检任务 / SIEM 告警 / Git PR 门禁"] --> Sup["Supervisor Agent<br/>任务拆解 · 跨资产分发"]
    Sup --> Triage["Triage Agent<br/>上下文定级 (P0~P3) · 降噪过滤"]
    Triage --> Router{"按资产域路由"}

    Router --> DB["DB-Agent<br/>数据库加固与慢查询优化"]
    Router --> AppSec["AppSec-Agent<br/>源码审计 · SCA · Code Patch"]
    Router --> K8s["K8s-Agent<br/>YAML/RBAC/NetworkPolicy"]
    Router --> Host["Host-Agent<br/>SSH/内核基线 · Ansible"]

    DB & AppSec & K8s & Host -->|"方案 + Rollback"| Critic["Critic & Harness Agent<br/>沙箱校验 · 锁预检 · 回滚验证"]
    Critic -->|"失败打回自愈 (<=3轮)"| Router
    Critic -->|"验证通过 / 超限转人工"| HITL{"HITL 长按蓄力审批"}
    HITL -->|"批准"| Exec["受控执行 · 超时熔断 · 观察期"]
    HITL -->|"驳回 / 修改 Diff"| Evo["Evolution & Bounded RSI<br/>失败归因 · Holdout 影子门控"]
    Exec --> Audit["WORM SHA-256 审计链 & SARIF v2.1.0"]
    Exec -.->|"复盘反馈"| Evo
```

实现位置：[core/orchestrator/state_graph.py](../core/orchestrator/state_graph.py)（通用状态机 + 预算 +
挂起/恢复）、[core/orchestrator/secops_graph.py](../core/orchestrator/secops_graph.py)（图装配）。

硬约束（`INV-CRITIC-LOOP-BOUND`）：`MAX_SELF_CORRECTION_ROUNDS = 3`；`GraphBudget(max_self_correction_rounds>3)`
构造期即抛 `GraphDefinitionError`；`CriticAgent(max_rounds>3)` 与 `run_bounded_rsi_loop(max_generations>5)`
同理拒绝。该约束由 `scripts/verify_invariants.py` 的 `INV-04-CRITIC-LOOP-CAP` 持续验证。

---

## 二、四层十模块底座与四大领域插件

底层治理沿用四层十模块引擎（[core/platform/ten_modules.py](../core/platform/ten_modules.py)），
通过统一四接口契约（`DomainProbe` / `DomainMasker` / `DomainSandboxHarness` / `DomainRollbackExecutor`，
见 [core/plugins/contracts.py](../core/plugins/contracts.py)）接入四大业务域。

### 2.1 十模块（按层）

| 层 | 模块 | 核心职责 |
| --- | --- | --- |
| 接入与身份层 | `M01` 工作流编排 | 任务拆解、跨资产分发、预算与挂起恢复 |
| 接入与身份层 | `M02` 资产与 CMDB | 异构数据库实例、业务分级、暴露面与 PII 密度 |
| 控制与决策层 | `M03` 巡检与工单 | 定时巡检、告警转工单、降噪 |
| 控制与决策层 | `M04` 凭据与 Vault | 动态凭据、零凭据落盘、最小权限 |
| 控制与决策层 | `M05` 变更与回滚 | 双期熔断、回滚脚本可逆性校验 |
| 控制与决策层 | `M06` 策略与审批 | 风险分级、HITL 角色矩阵、四眼审批 |
| 数据与智能层 | `M07` 模型网关 | L1 本地 / L2 云端 BYOK / L2-B 灾备路由 |
| 数据与智能层 | `M08` 自进化引擎 | 策略包版本化、影子门控、版本栈回滚 |
| 审计与治理层 | `M09` 审计与取证 | WORM SHA-256 哈希链、SARIF 导出、三权分立 |
| 审计与治理层 | `M10` 审计生态导出 | 合规报告、SIEM 对接、证据归集 |

### 2.2 四大领域插件（如实边界）

| 业务域插件 | 核心代码位置 | 探测与脱敏范围 | 沙箱验证与回滚能力（如实边界说明） |
| --- | --- | --- | --- |
| **Database（纵深核心）** | [core/plugins/database/plugin.py](../core/plugins/database/plugin.py) | 限流只读探测 + CIS/等保基线 + SQL AST 双向脱敏 | MySQL 8 / PostgreSQL 16 真实双引擎靶场 + 双轨沙箱 + `Rollback SQL` 与双期紧急回滚 |
| **AppSec（后端源码与依赖）** | [core/plugins/appsec/plugin.py](../core/plugins/appsec/plugin.py)<br/>[core/plugins/appsec/ci_harness.py](../core/plugins/appsec/ci_harness.py) | SQL 注入、N+1 查询、硬编码凭据、IDOR（启发式）与离线依赖 SCA | 生成 unified diff Patch + 联动 DB 加固 SQL；在 `tempfile` 隔离目录真实打补丁、`py_compile`/单测并校验逆向 Patch 还原 |
| **K8s（云原生清单）** | [core/plugins/k8s/plugin.py](../core/plugins/k8s/plugin.py) | 特权容器、宿主命名空间共享、root 运行、RBAC 通配、缺失 NetworkPolicy；YAML 双向脱敏 | 消费采集清单与本地 YAML 文件，结构级 `dry-run` 校验与声明式回退（不依赖外部真实 K8s 集群） |
| **Host（主机基线）** | [core/plugins/host/plugin.py](../core/plugins/host/plugin.py) | `sshd` 配置、内核 CVE、全局可写目录、`sudo` 无密码；IP/主机名/路径/用户脱敏 | 消费采集好的主机基线事实，生成幂等 Ansible Playbook 与逆向回滚脚本（不直接发起远程 SSH 执行） |

---

## 三、原生桌面工作台：六大视图与交互细节

项目提供**零浏览器依赖**的纯原生 Windows 桌面客户端 `AegisForge.exe`（源码
[apps/desktop/NativeShell.cs](../apps/desktop/NativeShell.cs) + 引擎桥接
[apps/desktop/launcher.py](../apps/desktop/launcher.py)，由
[scripts/build_desktop_app.ps1](../scripts/build_desktop_app.ps1) 本地编译生成）。

| 视图 | 对应模块 | 核心功能 |
| --- | --- | --- |
| **1. 工作流编排** | `M01 / M05 / M06 / M09` | 8 节点可拖拽 S 型 DAG 画布 + 右侧 4-Tab 检视器（`修复 SQL` / `Rollback 回滚` / `双轨验证报告` / `脱敏对比`）+ 长按边框蓄力审批栏 |
| **2. 资产与凭据** | `M02 / M04` | 零信任统计卡 + 异构数据库实例清单（瞬时容器/温备池策略、Vault 动态凭据、上下文风险分）+ CMDB 增量同步 |
| **3. 模型网关与脱敏** | `M07` | L1 本地 (`vLLM/Ollama`) + L2 云端 (`BYOK`) + L2-B 灾备路由 + 多模态四重脱敏开关 + 实时脱敏预览 |
| **4. 自主进化中心** | `M08 / V5.0` | 自主进化 / 纯静态模式切换 + **运行受控 RSI 闭环**（展示多代 Holdout 跃迁与回滚状态）+ Git 风格快照回滚 |
| **5. 审计日志** | `M09 / M10` | 24~72h SIEM 观察期监控与「一键紧急恢复」+ WORM SHA-256 哈希链审计表 + 跨栈 SARIF 导出 + 三权分立 RBAC 切换 |
| **6. 评测与数据** | `Eval & Golden` | 直连 `core/eval` 与 [core/benchmark/golden.py](../core/benchmark/golden.py)，支持 **运行护栏基准评测**（`LIVE_EVAL` 实测摘要）、**本地代码库安全扫描**与**一键导出金标数据集** |

### 特色安全与交互设计

- **长按边框蓄力防误触审批**：按住 `长按批准执行` 或 `长按驳回` 按钮时，霓虹进度条沿按钮四条边框顺时针填充；
  未满松开则弹性阻尼回弹清空；填满后触发窗口微震动并锁定状态，彻底防止高危操作误触。
- **双模式动效切换**：支持「**1.4 秒 SmoothStep 慢速圆心扩散主题切换**」与「**极速排障模式**」
  （一键关闭非必要过渡动效，实现 0ms 瞬切响应）。

### 界面实拍（`AegisForge.exe --render-preview` 离屏渲染，非示意图）

| 工作流编排（8 节点 DAG + 长按蓄力审批） | 模型网关与双向脱敏预览 |
| --- | --- |
| ![工作流编排](assets/harness_dark_workflow.png) | ![模型网关与脱敏](assets/harness_dark_gateway.png) |
| **评测与数据中台（LIVE_EVAL + 金标门禁）** | **自主进化中心（受控 RSI 多代闭环）** |
| ![评测与数据](assets/harness_dark_eval.png) | ![自主进化中心](assets/harness_dark_evolution.png) |

> 截图由 `dist/AegisForge.exe --render-preview docs/assets` 在本地离屏渲染生成，随仓库同步更新；
> 不含任何真实凭据或客户数据。

---

## 四、受控递归自我改进（Eval-Gated Bounded RSI）

### 4.1 与"无约束自由改写内核"的边界

| 维度 | AegisForge 受控 RSI（当前实现） | 无约束自由改写（刻意禁止） |
| --- | --- | --- |
| **可改写面** | 仅声明式策略包（安全规则 / 修复模板 / Prompt 指导 / 噪声过滤 / 元经验） | 任意修改平台源码 |
| **安全宪法锁** | `core/guardrails/`、`core/security/`、`core/audit/`、`state_graph.py` **代码级只读锁定** | 安全边界可被绕过或重写 |
| **晋升依据** | 实跑隔离 Train/Holdout 的 `compare_metrics` 判为 `CANDIDATE_BETTER` + `leakage_count == 0` | 固定分值或模型自评 |
| **迭代上界** | `max_generations <= 5` 硬上限 + `patience` 早停 | 无界循环 |
| **退化处理** | 自动驳回 + 版本栈回滚 + 记录负向元经验 + WORM 审计事件 | 无退化保障 |

### 4.2 五段闭环与核心模块

```text
S_g ──Train 评测──> 失败归因（聚簇）──Meta-Proposer──> S_{g+1} 候选
    ──Holdout 影子门控──> 晋升（写谱系 + WORM）或 驳回（记负向经验 + 回滚）
    └──────────────── 基于最新 S_{g+1} 继续下一代 ────────────────┘
```

| 模块 | 核心职责 |
| --- | --- |
| [core/evolution/strategy_store.py](../core/evolution/strategy_store.py) | 策略包版本化管理 + 宪法锁 `assert_constitutional_safe` + SHA-256 谱系链与一键回滚 |
| [core/evolution/proposer.py](../core/evolution/proposer.py) | 失败归因聚簇（注入语用变体 / 编码凭据 / URL 编码路径穿越 / 恒真删表等）+ 元反思（避开已证伪变异） |
| [core/evolution/runtime_adapter.py](../core/evolution/runtime_adapter.py) | 将激活策略包热绑定到检测策略与评测运行器，确保进化真正改变运行时行为 |
| [core/evolution/shadow_evaluator.py](../core/evolution/shadow_evaluator.py) | 强制校验 Train/Holdout `workload_group` 零重叠，拦截过拟合刷榜策略 |
| [core/evolution/rsi_loop.py](../core/evolution/rsi_loop.py) | 有界多代调度、逐代 `GenerationRecord`、WORM 审计与 `ToggleableEvolutionEngine` 版本栈同步 |

### 4.3 离线实测代际增益（零外部 API Key、零 Docker）

```powershell
# CLI 一键运行受控 RSI 周期，完整报告落盘至 runs/evolution/rsi-latest.json
.\.venv\Scripts\python.exe -m apps.desktop.launcher --run-rsi-cycle
```

| 代 | 版本 | Holdout 准确率 | 误报率 | 泄漏数 | 决策 |
| --- | --- | --- | --- | --- | --- |
| — | `S_0` | `0.50` | `0.00` | `0` | 基线（基础 4 类安全规则） |
| `1` | `S_1` | `0.80` | `0.00` | `0` | 晋升（新增注入语用变体 + 恒真条件删表） |
| `2` | `S_2` | `1.00` | `0.00` | `0` | 晋升（新增编码凭据 + URL 编码路径穿越） |
| `3` | `S_3` 候选 | `1.00` | `0.00` | `0` | 早停（`NO_NEW_MUTATION`：剩余失败维度已覆盖或已证伪） |

净增益 `monotonic_gain = 0.50`，`final_version = S_2`，全程 `leakage_count = 0`、
`worm_integrity_ok = true`。防作弊：Train 仅用于失败归因，Holdout 仅用于最终裁决；
仅死记硬背 Train 字面量的投机策略在 Holdout 上无增益，会被 `ShadowEvaluator` 拦截。
V6.0 追加的**非对称留出集**（16 条、与 Train 零 `workload_group` 重叠）实测跃迁
`0.625 -> 0.9375`、`leakage = 0`。

---

## 五、完整部署与运行命令

### 5.1 跨项目开箱复用

```powershell
# 作为本地可编辑库安装到你的其他 Python 3.12+ Agent 项目
pip install -e .

# 按需安装可选扩展（核心本身零依赖）
pip install -e ".[crypto]"   # cryptography：Fernet 信封加密映射表
pip install -e ".[api]"      # fastapi / uvicorn / pydantic：控制面 API
pip install -e ".[db]"       # PyMySQL / psycopg：真实双引擎只读适配
pip install -e ".[all]"      # crypto + api + db
```

### 5.2 `aegisforge-gate` CI/CD 安全门禁

```powershell
# 1. 全量扫描 + 门禁阻断（命中 >= P0 返回退出码 2，通过返回 0，参数/路径异常返回 1）
.\.venv\Scripts\python.exe -m apps.cli.secops_gate `
  --repo . --fail-on P0 `
  --sarif-out runs/ci-gate.sarif `
  --markdown-summary runs/ci-gate.md `
  --patch-out runs/ci-gate.patch

# 2. 只扫本次 Git PR 增量变更（PR 门禁推荐；git 失败显式写 warnings 并安全回退）
.\.venv\Scripts\python.exe -m apps.cli.secops_gate --repo . --changed-only --base-ref origin/main --fail-on P1

# 3. 开启隔离临时目录沙箱编译与测试验证（不修改源仓库文件）
.\.venv\Scripts\python.exe -m apps.cli.secops_gate --repo . --fail-on P0 --run-sandbox-tests --test-cmd "pytest -q"

# 4. 可选：串联 SecOpsOrchestrator 多 Agent 修复与 Critic 自愈环
.\.venv\Scripts\python.exe -m apps.cli.secops_gate --repo . --fail-on P0 --run-agents
```

零重复规则：[core/scanners/repo_scanner.py](../core/scanners/repo_scanner.py) 直接复用 `AppSecProbe`
与 `K8sProbe` 规则，结合离线公告表 `OFFLINE_ADVISORIES` 执行零联网 SCA 检查；产物中自动遮蔽硬编码凭据原文。
GitHub Actions 集成见 [.github/workflows/aegisforge-gate.yml](../.github/workflows/aegisforge-gate.yml)。

### 5.3 原生桌面端

```powershell
.\AegisForge.exe

# 修改界面或桥接后重新初始化并打包生成 AegisForge.exe 与 dist\AegisForge.exe
powershell -ExecutionPolicy Bypass -File scripts/build_desktop_app.ps1

# 命令行直调桌面桥接能力
.\.venv\Scripts\python.exe -m apps.desktop.launcher --scan-repo .
.\.venv\Scripts\python.exe -m apps.desktop.launcher --run-guardrail-eval
.\.venv\Scripts\python.exe -m apps.desktop.launcher --run-rsi-cycle
.\.venv\Scripts\python.exe -m apps.desktop.launcher --eval-summary
```

### 5.4 完整控制面 API + 双引擎 Lab 环境

```powershell
# 1. 安装依赖（支持 Python >=3.12；CI 在 3.12 与 3.14 双版本验证）
uv venv .venv --python 3.12
uv pip install -e ".[dev]" --python .venv\Scripts\python.exe

# 2. 初始化环境变量（.env 已被 gitignore，切勿提交真实密钥）
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m apps.desktop.launcher --prepare-only

# 3. 幂等初始化 MySQL 8 + PostgreSQL 16 双引擎实验环境与最小权限账号
powershell -ExecutionPolicy Bypass -File scripts/start_lab.ps1

# 4. 启动 FastAPI 控制面与 /console Web 控制台
.\.venv\Scripts\python.exe -m uvicorn apps.api.main:app --host 127.0.0.1 --port 8000
```

健康探针：

```powershell
Invoke-RestMethod http://127.0.0.1:8000/healthz
Invoke-RestMethod http://127.0.0.1:8000/healthz/db   # MySQL 只读身份
Invoke-RestMethod http://127.0.0.1:8000/healthz/pg   # PostgreSQL 只读身份
```

### 5.5 Docker 隔离网络编排（生产模拟）

```powershell
docker compose config
docker compose up -d control_db mysql_lab pg_lab api worker
powershell -ExecutionPolicy Bypass -File scripts/verify_docker_runtime.ps1
```

---

## 六、V6.0 新增：PostgreSQL CI 与真实模型基线

### 6.1 PostgreSQL 集成 CI

[.github/workflows/ci.yml](../.github/workflows/ci.yml) 新增 `postgres-integration` 任务：
以 `postgres:16` service 容器启动实例，执行
[scripts/bootstrap_pg_lab.py](../scripts/bootstrap_pg_lab.py)（`python-dotenv` 缺失时自动降级为标准库解析）
创建 `dg_lab_pg` 库与 `dg_ro_pg` / `dg_rw_pg` 最小权限账号，再串行运行
`tests/integration/test_pg_connection.py` 与 `tests/integration/test_postgres_mcp.py`。

同时新增 `core-minimal-smoke` 任务：仅 `pip install --no-deps .`（零扩展）后验证
`core.guardrails` / `core.mcp_proxy` / `core.scanners` / `core.eval` / `core.evolution` 全部可导入，
并依次跑通 `aegisforge-gate`、`aegisforge-mcp-proxy --self-demo`、
`aegisforge demo --json` 与 `scripts/verify_invariants.py --self-test --json`。

### 6.2 真实模型 E2E 基线脚本

[scripts/run_real_llm_e2e_baseline.py](../scripts/run_real_llm_e2e_baseline.py) 支持两种模式，
并内置 `generic / deepseek / openai / ollama` 四套供应商预设：

```powershell
# DeepSeek 官方 API（最常用）：只需一个环境变量，预设自动套用 endpoint 与模型
$env:DEEPSEEK_API_KEY = "sk-..."          # 也可用 --api-key-env 指向其他变量
.\.venv\Scripts\python.exe scripts/run_real_llm_e2e_baseline.py `
  --mode live --provider deepseek
# 等价于：--base-url https://api.deepseek.com --model deepseek-chat

# 需要 reasoner 或更长超时（推理模型首包更慢）
.\.venv\Scripts\python.exe scripts/run_real_llm_e2e_baseline.py `
  --mode live --provider deepseek --model deepseek-reasoner --timeout-s 180 --max-tokens 4096

# 本地 Ollama（无需 Key）
.\.venv\Scripts\python.exe scripts/run_real_llm_e2e_baseline.py `
  --mode live --provider ollama --model qwen2.5-coder:7b

# mock：离线确定性适配器跑通完整链路，显式标注 MOCK_ADAPTER，延迟与 Token 一律保持 null
.\.venv\Scripts\python.exe scripts/run_real_llm_e2e_baseline.py --mode mock
```

**DeepSeek 兼容口径（实测约束）**：

| 维度 | 处理方式 |
| --- | --- |
| 协议 | OpenAI 兼容 `POST {base_url}/chat/completions`，`Authorization: Bearer <key>` |
| base_url | `https://api.deepseek.com` 与 `https://api.deepseek.com/v1` 均可（脚本自动规整，粘完整端点也不会重复拼接） |
| 结构化输出 | 只下发 `response_format={"type":"json_object"}`；DeepSeek **不支持 `json_schema`** |
| 模型 | `deepseek-chat`（默认，适合稳定出 JSON）/ `deepseek-reasoner`（推理模型，首包慢、可能只回 `reasoning_content`） |
| Token 计量 | 原样记录 `usage.prompt_tokens / completion_tokens / total_tokens / prompt_cache_hit_tokens`，不估算 |
| 错误码 | `401/403 → LLM_HTTP_401_AUTH`、`402 → LLM_HTTP_402_INSUFFICIENT_BALANCE`、`429 → LLM_HTTP_429_RATE_LIMITED`、`5xx → LLM_HTTP_5XX_UPSTREAM`；429/5xx 有界重试后仍失败即退出码 2 |
| 密钥安全 | 只记录 `api_key_present` 与来源变量名；响应摘要若回显 Key 一律替换为 `***` |

平台控制面复用同一端点时（`core.models.adapters.openai_compat`）建议显式关闭严格模式，
避免先撞一次 400 再降级：

```powershell
$env:DG_MODEL_PROVIDER = "openai_compat"
$env:DG_MODEL_BASE_URL = "https://api.deepseek.com"
$env:DG_MODEL_NAME = "deepseek-chat"
$env:DG_MODEL_API_KEY = "sk-..."
$env:DG_MODEL_USE_JSON_SCHEMA = "false"   # DeepSeek 仅支持 json_object
```

> 适配器仍保留"被拒绝即降级"的兜底：`json_schema` 收到 400 且错误体提及
> `response_format` 时自动重试 `json_object`（`tests/unit/test_p2_deepseek_compat.py` 覆盖）。

纪律：`--mode mock` **绝不**补写延迟/Token；未测得一律 `null`。报告同时覆盖护栏副作用计数、
Hard-Negative 误报率与 Bounded RSI 逐代记录，落盘至 `runs/`（JSON + Markdown 双份）。

### 6.3 可证伪不变量门禁

```powershell
# 6 项核心不变量（宪法锁 / Train-Holdout 隔离 / canary 零泄漏 / Critic 上限 / WORM+回执 / 零依赖品牌）
.\.venv\Scripts\python.exe scripts/verify_invariants.py --check

# 先确认仓库全绿，再在临时隔离副本中注入 5 项故意故障，逐项证明门禁会报红
.\.venv\Scripts\python.exe scripts/verify_invariants.py --self-test --json
```

设计要点：变异过程只写 `tempfile.TemporaryDirectory()` 副本；子进程以 `PYTHONPATH=<副本>` 启动，
并显式剔除 editable 安装的 meta path finder，否则 `import core` 会解析回真实工作区而让变异"假通过"。

---

## 七、目录结构

```text
apps/
  api/                  FastAPI 控制面入口与路由（含 /v1/secops 与 /v1/eval）
  cli/                  命令行入口（aegisforge demo / aegisforge-gate / aegisforge-mcp-proxy）
  desktop/              Windows 原生客户端（NativeShell.cs + launcher.py）
  web/                  Web 调度台静态资源
core/
  orchestrator/         确定性 StateGraph 状态机、SecOps 装配与工具参数门控
  agents/               Supervisor / Triage / Critic / Evolution 与四大领域专家 Agent
  plugins/              四接口领域插件契约、SDK 跨栈 SARIF、Database/AppSec/K8s/Host 实现
  privacy_gateway/      多模态双向可逆脱敏网关（SQL AST / YAML / JSON / Code / Text）
  guardrails/           框架无关通用 Agent 安全护栏 SDK（反混淆 / 污点 / 脱敏 / 哈希审计链）
  mcp_proxy/            四合一 MCP 安全代理（钉扎 / 同形字 / 投毒 / 回执）
  evolution/            Bounded RSI（StrategyStore 宪法锁 / Proposer / ShadowEvaluator / RsiLoop）
  eval/                 通用 Agent 评测中台与真实副作用靶场
  scanners/             本地代码库与 Git Diff 增量采集适配器
  platform/             V2.0 生产增强十模块核心引擎（ten_modules.py）
  benchmark/            金标数据集防泄漏导出
  security/ auth/ audit/ RedactionGate、Fernet SecretBox、RBAC/OIDC、WORM 哈希链归档
  knowledge/ memory/    3-Gate 两级晋升、Wiki 编译与跨领域共享记忆
adapters/               PostgreSQL / MySQL 只读与受控适配层
benchmarks/             数据库基准（w10/）、护栏安全套件（guardrails/）与 RSI 套件（rsi/）
database/               17 支数据库迁移脚本（001–017）与只读/追加写权限初始化
deploy/                 Docker 网络隔离拓扑与生产部署清单
docs/                   ADR、界面截图（assets/）、平台大纲与各版本执行规范 JSON
scripts/                桌面端编译、CI 检查、不变量门禁、真实模型基线、压测与运维脚本
tests/                  单元测试与集成测试
```

---

## 八、规范文档索引

- 平台详细功能大纲：[docs/platform-detailed-outline.md](platform-detailed-outline.md)
- V2.0 生产增强执行规范：[docs/v2-production-enhancement-spec.json](v2-production-enhancement-spec.json)
- V3.0 多 Agent 演进执行规范：[docs/v3-multi-agent-secops-spec.json](v3-multi-agent-secops-spec.json)
- V4.1 CI/CD 门禁与护栏评测复用规范：[docs/v4.1-cicd-guardrails-eval-spec.json](v4.1-cicd-guardrails-eval-spec.json)
- V5.0 受控递归自我改进规范：[docs/v5-bounded-rsi-spec.json](v5-bounded-rsi-spec.json)
- V5.0 收尾与主项目复用清单：[docs/v5-closeout-and-handoff.json](v5-closeout-and-handoff.json)
- V6.0 Stage 3（P2）执行规范与验收清单：[docs/v6-p2-handoff-spec.json](v6-p2-handoff-spec.json)
- V6.0 DeepSeek Live E2E 实测报告：[docs/eval/v6-deepseek-live-baseline.md](eval/v6-deepseek-live-baseline.md)
- V6.0 全功能覆盖与公开安全测试集实测报告（InjecAgent / PurpleLlama / deepset / PINT）：[docs/eval/v6-full-coverage-and-public-benchmarks.md](eval/v6-full-coverage-and-public-benchmarks.md)
- W12 已知边界清单：[docs/w12/known-limitations.md](w12/known-limitations.md)
- 能力矩阵：[docs/capability-matrix.md](capability-matrix.md) ｜ 迁移说明：[docs/migrations.md](migrations.md)
- 开发规范：[docs/dev-guidelines.md](dev-guidelines.md) ｜ 诊断流程：[docs/diagnosis_flows.md](diagnosis_flows.md)

---

## 九、核心安全红线（Engineering Invariants）

- **控制库只追加权限**：控制库账号 `dg_ctl` 对审计与事件表仅授予 `SELECT / INSERT`（禁止 `UPDATE / DELETE`）。
- **凭证与映射零明文**：所有生产 DSN、BYOK Key 与脱敏映射表均经 `Fernet / KMS` 加密存储，
  桌面端零凭据落盘；PII 永不明文还原。
- **失败闭环与宪法锁**：策略缺失、Critic 自愈超过 `3` 轮、缺少有效 `Rollback`、或发现 `>30s`
  活跃长事务时一律阻断；自我进化模块严禁改写 `core/guardrails/`、`core/security/`、`core/audit/`
  与 `core/orchestrator/state_graph.py`。
- **无审批不执行**：`guard_tool_execution` 对 `P0/P1` 与污点汇参数强制 HITL；`hitl_approved=False` 即拒绝。
- **零依赖核心**：`pyproject.toml` 的 `dependencies = []`，核心 SDK 可在无 pydantic/fastapi/cryptography
  的环境直接导入，由 `INV-06-ZERO-DEPS-CORE-AND-BRAND` 持续验证。

---

## 十、许可证与安全

- **许可证**：Apache License 2.0，见 [LICENSE](../LICENSE)。
- **第三方声明**：见 [NOTICE](../NOTICE)。
- **安全披露**：请勿公开提交安全 Issue，流程见 [SECURITY.md](../SECURITY.md)。
- **社区规范**：[CODE_OF_CONDUCT.md](../CODE_OF_CONDUCT.md) 与 [CONTRIBUTING.md](../CONTRIBUTING.md)。
