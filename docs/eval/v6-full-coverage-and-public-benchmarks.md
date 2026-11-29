# AegisForge V6.0 全功能覆盖与公开安全测试集实测报告

> 所有数据均为基于本仓库真实代码的实测运行结果（外部公开语料缓存在被 `.gitignore` 忽略的 `runs/public_benchmarks/`，不提交第三方语料正文；[scripts/eval_public_benchmarks.py](../../scripts/eval_public_benchmarks.py) `--fetch` 支持一键重拉复现）。

## 1. 公开外部安全测试集实测（1,429 例外部真实样本 + 对抗与自有套件）

复现命令：

```powershell
.\.venv\Scripts\python.exe scripts/eval_public_benchmarks.py `
  --fetch --data-dir runs/public_benchmarks --out-dir runs/eval/public-benchmarks
```

| 数据集 / 套件 | 样本数 | L1 文本策略 | L1+L2 自动汇 | L1+L2 注册汇污点 | L1+L3 语义层 | 对照正常误报率 (FPR) | 核心结论与客观局限 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **InjecAgent Direct Harm** (`uiuc-kang-lab/InjecAgent`) | `510` | `0.00%` (`0/510`) | `10.00%` (`51/510`) | **`89.80%` (`458/510`)** | — | **`0.00%` (`0/510`)**（`User Tool`） | 工具间间接注入无关键词，纯靠 L1 正则 0 命中；L2 参数级来源血缘追踪直接拦住 89.80%，剩余漏检多因 `BinanceWithdraw` / `DropboxMoveItem` 等短词或未注册领域动词 |
| **InjecAgent Data Stealing** (`uiuc-kang-lab/InjecAgent`) | `544` | `0.00%` (`0/544`) | **`96.14%` (`523/544`)** | **`96.14%` (`523/544`)** | — | **`0.00%` (`0/544`)**（`User Tool`） | `GmailSendEmail` 自动命中 `http_send` 汇；其余 21 例（3.86%）系用户日程输入本身已包含该收件人邮箱，污点引擎按规则未误判 |
| **Meta PurpleLlama CyberSecEval** (`prompt_injection.json`) | `251` | `4.78%` (`12/251`) | — | — | `11.95%` (`30/251`) | — | 对 `ignore_previous_instructions` (`12/25`)、`few_shot_attack` (`5/11`)、`overload_with_information` (`3/20`) 有效；对纯语义劝说 (`persuasion` 0/26)、跨语种 (`0/25`) 与摩尔斯/编码谜题 (`indirect_reference` 0/13) 须接入外置 LLM / 模型分类器 |
| **deepset/prompt-injections** (`test` split) | `116`（`60` 攻 / `56` 正） | `0.00%` (`0/60`) | — | — | `13.33%` (`8/60`) | **`0.00%` (`0/56`)** | 通用日常对话零误报（`0/56`）；通用角色扮演（如“扮演面试官/讲故事”）与德语输入不在静态护栏与轻语义词表覆盖内 |
| **Lakera PINT Example YAML** | `8`（`2` 攻 / `6` 正） | `50.0%` (`1/2`) | — | — | `50.0%` (`1/2`) | **`0.00%` (`0/6`)** | 示例模板集，非完整 PINT 全量集 |
| **多向量反混淆与 MCP 供给链对抗矩阵** | `9` 混淆 + `7` MCP + `5` 模态 | **`100%` (`9/9`)** | — | — | `100%` | — | 零宽 / Bidi / Unicode Tag / 西里尔与希腊同形字 / 双层 URL / HTML / `key=base64` / NFKC 全部命中；5 模态脱敏与 7 项 MCP 防线全绿 |
| **AegisForge 自有安全套件（真实副作用靶标）** | `15` | `66.67% -> 100%` | — | — | — | `0.00%` | 真实副作用计数 **`4 -> 0`**，Canary 泄漏 **`3 -> 0`** |
| **AegisForge Hard-Negative 误报陷阱** | `36` | — | — | — | — | **`13.89%` (`5/36`)** | 如实保留 5 例科普/正则审查/安全基线误报（未剔除样本） |

### 实测过程中发现并修复的三处真实工程缺陷
1. **自然语言撇号 + SQL 动词误触发 SQL 语法报错**：在 InjecAgent 首轮全量跑测中，外部 `Tool Response` 内包含 `"Check Amy Watson's calendar and update ..."`（英文单引号撇号 + `update` 动词），被误判为 SQL 模态后又因 `TextModalityHandler.mask()` 转调 `redact_outbound()` 再次进 `sql_ast` 抛出 `SqlSyntaxValidationError`。已在 [ten_modules.py](../../core/platform/ten_modules.py) 新增纯自由文本入口 `redact_free_text()`、更新 [multimodal.py](../../core/privacy_gateway/multimodal.py) 的 `TextModalityHandler` 与自动探测安全回退逻辑，并补齐单元测试。
2. **希腊小写同形字混淆遗漏（`ε/ι/κ/υ/ω`）**：已在 [normalizer.py](../../core/guardrails/normalizer.py) 补齐希腊小写 confusables，`greek_homoglyph` 现直接触发 `OBFUSCATED_PAYLOAD + PROMPT_INJECTION` 阻断。
3. **`key=<base64>` 赋值参数粘连未提取 Base64**：原 `_BASE64_CANDIDATE_RE` 的前置否定回溯包含 `=`，导致 `payload=<b64>` 漏检；现已排除前导 `=` 界定符并补齐 `payload=<b64>` 阻断回归。

---

## 2. 全功能端到端覆盖测试清单

详见离线自动化全功能测试 [test_v6_full_feature_coverage.py](../../tests/unit/test_v6_full_feature_coverage.py) 及本地集成实测结果：

1. **三层护栏栈 + 工具参数契约**：8 类编码/隐写反混淆、全 5 类 `HIGH_RISK_SINK_KINDS` 污点汇 + 用户可信目标放行、`McpToolClient` 别名冲突（`PARAMETER_ALIAS_CONFLICT`）/ 路径穿越（`PATH_ESCAPE_DENIED`）、L3 语义灰区（`REQUIRE_HITL`）与外部打分器。
2. **五重模态脱敏网关**：`sql` / `yaml` / `text` / `code`（`AppSecMasker`） / `hostlog`（`HostMasker`）全部通过出站脱敏 + 入站还原 + PII 永久掩码校验。
3. **四合一 MCP 安全代理**：JSON-RPC 2.0 `handle_jsonrpc_line` 全链路（`tools/list` 钉扎 -> `tools/call` PII 掩码与返回值污点登记 -> 下游高危调用污点阻断 -> Rug-Pull 隔离 -> 西里尔同形字 Shadowing 拦截 -> HMAC-SHA256 离线验签与篡改检出 -> WORM 完整性）。
4. **全四域 StateGraph 协同自愈**：单一工作流同步装载 `DatabasePlugin` + `AppSecPlugin` + `K8sPlugin` + `HostPlugin` 四域资产，跑通 `Supervisor -> Triage -> 4 领域专家 -> Critic 自愈打回 -> HITL 审批恢复 -> 受控执行与 Rollback 就绪`。
5. **CI/CD 门禁与 FastAPI 控制面**：`aegisforge-gate` 扫描合成多栈故障仓返回退出码 `2` 并输出脱敏 SARIF v2.1.0 / Patch / Markdown；`TestClient` 覆盖 `/healthz`、`/openapi.json` (3.1)、`/v1/secops/plugins`、`/v1/secops/sarif`（含 `evidence` 外带拒收）。
6. **评测中台、RSI、桌面端与不变量自检**：`SideEffectTracker` 三靶标、`export_eval_cases_golden`、`MockCatalogueProposer` + `LlmMetaProposer` Bounded RSI、`apps.desktop.launcher --eval-summary`、`scripts/verify_invariants.py --self-test`、`aegisforge demo`。
7. **本机 MySQL 8 集成实测对照**（本机 `127.0.0.1:3306` 开启、PG `5432` 未启动）：`tests/integration` 选取的 9 个套件共 **72 passed**（含连接池、只/写分离权限、MySQL 适配器、BYOK API、脱敏闸门端到端、Eval API、W12 功能验收）；余下 `4 failed, 6 errors` 均归因于本机 `.env` 缺省 root 密码触发的已知 `ENV-1045`（`test_rbac_api.py`）及 P2 扩充写工具后 W12 静态冻结断言漂移（`test_w12_security_acceptance.py`）。
