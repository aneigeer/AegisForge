# Changelog

本文件遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 与 [语义化版本](https://semver.org/lang/zh-CN/)。
自 V8.x 起按里程碑版本归档（V8.3 → V8.0）；更早版本保留语义化版本号（3.0.0、2.0.0）。

## [Unreleased]

### Added

- CI 新增 `docker-image-build` job：真实构建 API/Worker 镜像并断言 `/swarm-next` 的 `dist/index.html` 存在、`.env` 与 `node_modules` 不入镜像（`.dockerignore` 实效验证）。
- CI `unit-python-floor` 接入 `pytest tests/property`，补齐属性测试盲区。
- `postgres-integration` 扩面：新增 `test_adapter_api.py -k postgres` 与 `test_fault_injection.py -k pg_slow_query`。
- 前端拆分：`apps/web/swarm-react/src/lib/derive.ts`（纯派生计算）、`components/Topbar.tsx`、`components/RawSnapshotModal.tsx`、`components/MissionAuthModal.tsx`、`components/BillingPanel.tsx` 及对应 Vitest 单测（前端累计 19 个，含 10 个 RTL + jsdom 组件级用例）；`App.tsx` 由 1384 行降至 1069 行。
- `.gitattributes` 行尾规则：文本统一 LF、`*.ps1/*.bat/*.cmd` 保持 CRLF、二进制不做转换。
- CI `frontend-build-check` 新增 `npm audit --omit=dev --audit-level=high` 生产依赖门禁（开发链漏洞不阻断）。

### Changed

- 前端工具链升级：Vite `8.4.3`、Vitest `5.1.2`、`@vitejs/plugin-react` `6.3.1`，CI Node 由 20 升至 22；`npm audit`（含 dev）归零。构建产物由 376.43 kB 降至 368.9 kB。
- `dev` 依赖接入 `httpx2>=2.18`（`requirements.lock.txt` 同步 httpcore2/httpx2/truststore），消除 `StarletteDeprecationWarning`。
- 继续拆解 `_collect_connection_facts`（三采集器 + 汇总）与 `build_worker_stack`（身份解析/客户端/上下文工厂/队列装配）。
- 再拆三处热点：`_collect_lock_facts` 122 → 65 行（阻塞边/锁明细两采集器）、`workers/runner._execute` 173 → 48 行（取任务/租约/提交/释放四阶段方法）、`run_repair_closure` 179 → 111 行（契约断言/场景执行/效果断言/断言格式化/note 复原）。
- `run_gate` 185 → 170 行（SARIF/补丁/Markdown 三个产物写出与 scan 摘要独立成函数）；`run_agent_eval_suite` 151 → 127 行（单用例判定提取 `_run_agent_eval_case`）。
- CI `unit-and-config`（3.13）同步执行 `tests/property`，属性测试形成 3.12/3.13 双版本覆盖。
- 本地开发虚拟环境由 Python 3.14.7 切换为 3.12.10（`uv venv --python 3.12`），`check_python_env` 状态 WARN → OK。
- `README.md` / `README.en.md` 测试数口径校正为 `2,580+`；原 `[V8.4]` 条目并入 `[Unreleased]`（不新增无规范文档的里程碑号）。
- 修复 `ModelProviderRegistry._now()` 在 Windows 粗时钟粒度下可能返回相同时间戳、导致 `list()` 排序按随机 `root_id` 抖动的问题，改为进程内严格单调递增。
- 统一 CI Python 矩阵为 3.12 / 3.13（`mysql-integration`、`postgres-integration` 的 3.14 → 3.12），并新增契约断言。
- 拆解五个高复杂度热点函数并保持行为等价：`run_bounded_rsi_loop`、`AgentRuntime.run_task`、`ApprovalService.create`、`analyze_slow_query`、`AgentLoop.run`。
- `pyproject.toml` 明确 `sandbox/otel/worm/kms` 四个空 extra 为纯标准库兼容别名。
- `.gitignore` 为 `apps/web/swarm-react/dist/` 增加反向例外，确保前端构建产物可随仓库提交。
- `CHANGELOG.md` 按 V8.x 里程碑归档 V8.0–V8.3，合并重复 Security 小节；中文 `README.md` 同步至 V8.3。

### Security

- Docker 镜像构建门禁断言镜像内不存在 `.env` 与 `apps/web/swarm-react/node_modules`，防止密钥与依赖目录混入构建上下文。
- 镜像内保留 `apps/web/swarm-react/dist` 供 `/swarm-next` 静态挂载。

## [V8.3] - 2026-12-15

### Added

- 根目录新增 `.dockerignore`：排除 `.git`、`.venv`、`.env`、`.env.*`（保留 `!.env.example`）、`__pycache__`、`*.pyc`、`.pytest_cache`、`runs/`、`项目规划/`、`apps/web/swarm-react/node_modules` 等，且不排除 `apps/web/swarm-react/dist`（API 镜像需挂载 `/swarm-next`）。
- 前端单测：`apps/web/swarm-react/src/graph.test.ts`、`api.test.ts`（Vitest 2.1.9，5 个用例，离线运行约 1s），覆盖 `parseStringList` / `buildAgentLookup` / `buildFlowGraph` / `fetchJson` / `fetchOptional` / `getRuns` / `getGraph`。
- `README.en.md` 同步至 V8.2 能力集（Swarm 控制面、K8s/Host 只读观测、httpOnly Cookie、2,570+ 基线、v8.1/v8.2/v8.3 规范链接），控制在 171 行（≤185）。
- `docs/v8.3-docs-en-dockerignore-and-frontend-tests-spec.json` 规范文档。

### Changed

- `apps/web/swarm-react/package.json` 新增 `"test": "vitest run"` 与 `vitest ^2.1.9`，`package-lock.json` 同步锁定。
- `.github/workflows/ci.yml` 的 `frontend-build-check` 在 `tsc --noEmit` 后增加 `npm test` 步骤。
- `scripts/ci_check.ps1` 的 4/6 阶段接入 `npm test` 并归集失败。
- `tests/unit/test_ci_workflow_contract.py` 新增 `test_ci_frontend_runs_npm_test_and_dockerignore_protects_secrets`。

## [V8.2] - 2026-12-13

### Added

- `tests/unit/test_ci_workflow_contract.py`：CI 工作流契约单测（双版本矩阵、PG 覆盖、前端构建、secret 扫描、并发与最小权限）。
- `docs/v8.2-ci-quality-closure-spec.json` 规范文档。

### Changed

- CI 单测双版本矩阵：`unit-and-config` 升至 Python 3.13，`unit-python-floor` 固定 3.12。
- `postgres-integration` 扩面：新增 `test_adapter_registry.py -k postgres` 与 `test_api_health.py -k test_healthz_pg_returns_ok_without_fingerprint`。
- 新增 `frontend-build-check` job：Node 20 + npm 缓存，执行 `npm ci`、`npx tsc --noEmit`、`npm run build` 与 `git diff --exit-code apps/web/swarm-react/dist`。
- `scripts/check_python_env.py` 的 3.13 文案同步为"CI 已覆盖 3.13，关键收口仍推荐 3.12"。
- `scripts/ci_check.ps1` 与 CI 口径对齐；`README.md` / `README.en.md` 同步。

## [V8.1] - 2026-12-12

### Added

- K8s / Host 只读观察器接入，G14 诊断→提案路由与 G23 小模型观测提示。
- `/console` 增加 httpOnly Cookie 登录闭环；`/swarm` 去除 `prompt()` 并解耦单测。
- 隔离 Docker 集成栈（MySQL control/lab + PG 16 自动启停）与 Python 环境自检 `scripts/check_python_env.py`。
- `docs/v8.1-optimization-and-closure-spec.json` 规范文档。

### Changed

- 修复 SwarmDAG 迭代器消费缺陷，控制面批量落盘降低延迟。
- 拆解高复杂度热点函数并保持外部行为等价。
- 单元测试对 `.env` 无依赖，MySQL datadir 挂载到宿主机；集成 API 测试显式设置 `DG_AUTH_MODE=dev_local`。

## [V8.0] - 2026-12-09

### Added

- **P0 蜂群内核**：新增 `database/migrations/020_swarm_runtime.sql`（14 表 + `tasks` 关联列）与 `rollback/020_rollback.sql`；`core/swarm/` 提供确定性 DAG、Agent 注册表、per-run 哈希链事件、消息总线、键前缀 ACL 黑板、fencing 租约、图投影与 `AgentRuntime`。
- **控制面与入口**：新增 `/v1/swarm/missions|runs|graph|stream|pause|resume|kill|resident|tasks/{id}/override`；SSE 支持 `Last-Event-ID`/`since_seq`、150ms 批推、15s 心跳、租户连接上限与载荷预脱敏；`/swarm` 静态画布使用严格 CSP（无 `unsafe-inline`）。
- **双网 Worker 拆分**：`swarmd`（control）、`reasoning_worker`（control + model，只读走 017 派发）、`execution_worker`（control + lab，`DG_MODEL_PROVIDER=disabled`，复用唯一 ToolGateway 写链）；`worker` 保留为 `legacy` profile 兼容旧引用。
- **权限映射**：新增 `swarm:read/run/control/approve/admin/lease`，仅映射既有六角色；`swarm:approve` 仅授予 Approver，Administrator 无审批权。
- **P1–P3 MVP**：`/swarm` 增加节点 Inspector、时间线、暂停/恢复、cron Mission 创建与 7 日指标；`core/swarm/scheduler.py` 增加 MissionScheduler/ResidentProbe/MetricsAggregator；新增 `/v1/swarm/metrics`、`/v1/swarm/runs/{id}/events`、`/graph?seq=` 事件回放、`GET/PUT /quotas`、`GET /reports/daily` 与 `GET /reports/daily.csv`；新增 `core/swarm/change.py`、`/v1/swarm/tasks/{id}/propose` 与 Run `auto_propose`（Mission scope.change），仅创建既有 `ApprovalService` 审批，不绕过 ToolGateway；画布增加待审批面板。

### Security

- **SEC-01 认证默认值 fail closed**：`auth_mode` 默认由 `dev_local` 改为 `token`；`dev_local` 仅允许回环来源（`127.0.0.1` / `::1` / TestClient），远程来源返回 `DEV_LOCAL_REMOTE_DENIED`；新增 `DG_DEV_LOCAL_ALLOW_REMOTE`（默认 false）并在启动打印 `DEV_LOCAL_AUTH_ENABLED` 告警。`.env.example` 与 `docker-compose.yml` 默认 `token`；需要免登录控制台时叠加 `docker-compose.dev.yml`，且非 `dev_local` 模式携带 `allow_remote` 会被配置校验拒绝。
- **SEC-02 评测套件路径约束**：`POST /v1/eval/runs/execute` 的 `suite_path` 归一化后必须落在仓库 `benchmarks/` 内，绝对路径与 `..` 上跳统一 404；默认值修正为实际存在的 `benchmarks/w10/suite-v2.json`。
- **SEC-03 门禁覆盖披露**：`DEFAULT_MAX_FILES` 500 → 4000；扫描被截断时输出 `truncated` / `coverage_incomplete` 与显式告警；新增 `--fail-on-incomplete-coverage`（默认只披露，不改变既有 CI 判定）。
- **SEC-04 连接资源释放**：`ModelGateway.close()` / `ModelRoleRouter.close()` / `AgentLoop.close()`；`/v1/agent/{id}/run`、`/v1/model-providers/{id}/test` 与 `/adapters/**` 在 finally 关闭网关与 `PgClient`，修复按请求泄漏 httpx 连接池与 fd。
- **SEC-05 信息泄露与探测 DoS**：登录失败三分支不再回传 `user_id`（消除账号枚举）；`/healthz/db`、`/healthz/pg` 纳入限流保护、加并发信号量（>4 返回 503）并在 finally 关闭连接。
- **SEC-06 前端事件注入**：控制台内联 `onclick` 由 `esc()` 改为 `jsStr()`（输出 `\uXXXX` 转义字面量，避免 HTML 实体在属性中解码为 JS 引号）。
- **SEC-07 OIDC 时钟一致性**：`JwksCache` 缓存时间统一为 epoch 秒，修复传入 `now` 时每次验签重拉 JWKS。
- **SEC-08 生产限流强制**：`DG_ENV=prod` 且 `rate_limit_per_minute <= 0` 时启动失败（配置校验）。
- **SEC-09 测试夹具**：`admin_client` 在 `DG_ADMIN_DSN` 认证失败或缺少 DELETE 权限时跳过而非报错，并给出所需权限说明。
- **上线前核查整改（2026-12-07，依据 37 项清单）**：
  - **H-1 默认部署**：compose/.env.example 默认 `token`，新增 `docker-compose.dev.yml` 隔离 `dev_local`；`dev_local+allow_remote` 启动按 ERROR 级告警；非 `dev_local` 携带 `allow_remote` 拒绝启动。
  - **H-2 认证审计**：新增 `security_events`（018）与全局哈希链；登录成功/失败/锁定、登出、刷新、MFA 注册/关闭、账号停用/删除/角色变更、配置快照、审计读取均落审计；`GET /v1/audit/security-events` 与完整性校验接口；生产默认 fail-closed。
  - **M-1 MFA**：TOTP（RFC 6238）+ 10 个一次性恢复码；密钥 Fernet 加密；5 次失败锁定 5 分钟；`DG_MFA_REQUIRED_FOR_ADMIN` 可强制管理员注册。
  - **M-2 改密失效会话**：`authenticate()` 比较 `password_updated_at` 与 `session.created_at`；`bootstrap_auth` 改密后批量撤销会话。
  - **M-3 密码策略**：12–128 位、四类字符至少三类、弱口令表、身份包含、重复/序列检查。
  - **M-4 文档端点**：生产关闭 `/docs`、`/redoc`、`/openapi.json`。
  - **M-5 登录节流**：组合 5 次/5 分钟、IP 20 次/5 分钟，锁定 15 分钟，429 + `Retry-After`。
  - **M-7 JWKS**：未知 `kid` 负缓存 30s + 刷新最小间隔 5s，避免未认证请求放大。
  - **M-8/M-9 基础设施**：API/Worker 只读根、`cap_drop=ALL`、`no-new-privileges`、CPU/内存/pids 限制；compose 移除 `CHANGE_ME` 回退、Redis 强制口令。
  - **M-10 数据库权限**：`dg_ctl` 移除全部 DDL；迁移改用 `DG_MIGRATE_DSN`/`DG_ADMIN_DSN`，新增 `dg_migrator` 账号。
  - **M-12 账号生命周期**：停用/彻底删除 API（`user:manage`），删除前撤销会话，审计保留。
  - **M-6/M-11**：新增 CycloneDX SBOM 生成与 CI `pip-audit`；测试清理脚本与隔离文档。
  - **SCA 实测修复**：`pip-audit` 发现 `pytest 8.4.2`（PYSEC-2026-1845，UNIX 临时目录本地 DoS/提权），升级到 `9.0.3`；复扫 "No known vulnerabilities found"。
  - **compose 控制库初始化**：新增 `04_migrate.sh`，在授权前按序应用 002–019 并写入 `schema_migrations`；原 `00_roles.sh` 因表级 GRANT 目标表不存在而半途失败，导致 `dg_ctl` 权限缺失。
  - **L 系列**：CSP、认证响应 `no-store`、限流桶清理、PG DSN 脱敏、scrypt N=2^17（兼容 2^14 历史哈希）、生产 HSTS 强制、uvicorn `--no-server-header`。

### Changed

- `tests/integration/test_p2_status_repair.py` → `test_p2_status_repair_integration.py`；`tests/integration/test_w09_sweep_task_scope.py` → `test_w09_sweep_task_scope_integration.py`。与 `tests/unit` 同名模块曾导致根目录 `pytest` 收集期 `import file mismatch` 中断。
- AppSec 规则精度：`APP-SQLI-01` 不再把"仅由模块级字符串常量拼接"的 SQL 计为注入；`APP-SEC-01` 跳过枚举成员与同名符号常量。全仓自扫发现数从 169 降至 78（同一扫描范围）。
- `docs/w12/openapi.json` 随评测端点默认值同步重新导出（仅 1 行差异）。

## [3.0.0] - 2026-11-23

多智能体协作（Multi-Agent SecOps）与多业务域插件化架构。

### Added

- 业务域插件 SDK：`DomainProbe` / `DomainMasker` / `DomainSandboxHarness` / `DomainRollbackExecutor` 四大契约，装配期完整性校验 fail closed。
- 确定性 StateGraph 状态机：节点预算、节点访问上限、`max_self_correction_rounds = 3` 图级别硬熔断、HITL 挂起快照与精确续跑。
- 五类核心 Agent：总控调度、研判定级、领域专家（DB / K8s / Host / AppSec）、Critic 红队审查、自主进化蒸馏。
- Critic 对抗自愈闭环：沙箱打回 -> 结构化失败码 -> 专家自愈重提交 -> 放行/超限转人工，超限事件写入 WORM。
- 多模态隐私网关：SQL AST / K8s YAML / 源码与 HTTP / 自由文本按格式路由，复用 Fernet 信封加密映射与结构校验。
- 业务域插件：database（复用 M02~M06）、k8s（Manifest 审计 + vCluster 沙箱 + 声明式回退）、host（基线 + MicroVM + 逆向 Playbook）、appsec（SAST/SCA + 代码 Patch + 联合 DB 加固）。
- 统一沙箱调度器：瞬时容器 / 温备池 / vCluster / MicroVM / 流量回放，配额隔离与 TTL 强制回收。
- 跨领域共享记忆库：租户隔离、跨域检索、入库拒密、资产拓扑与变更窗口沉淀。
- 跨栈 SARIF v2.1.0：同一报告内同时承载 `db://` 与 `file://#L` 位置。
- 报告 API：`POST /v1/secops/sarif`（只读渲染、不落盘、拒绝 `evidence` 字段）与 `GET /v1/secops/plugins`（插件能力矩阵）。
- 桌面端新增多 Agent 角色徽章与 Critic 自愈轮次可视化（`AegisForge.exe`）。

### Security

- 插件不持有任何凭据；MCP 工具参数禁止携带原始证据/凭据，审计副本按密钥名打码。
- 生产写动作只能经 `DomainRollbackExecutor`（HITL 审批摘要 + 超时熔断 + 回滚计划就绪）。
- 记忆库拒绝含明文凭据的内容；AUDITOR 角色只读。

## [2.0.0] - 2026-11-23

首个公开的技术预览版本（TECH_PREVIEW）。

### Added

- 四层十模块架构：交互编排、检测验证、AI 与进化、企业治理。
- 原生 Windows 桌面工作台 `AegisForge.exe`：8 节点 S 型 DAG、4-Tab 检视器、长按边框蓄力审批、1.4s 圆心扩散与 0ms 极速排障双模式。
- SQL AST 节点级双向可逆脱敏：映射表 Fernet 信封加密、按 `workflow_run_id` 持久化、还原前后语法校验、闭环销毁。
- 双轨验证 Harness：瞬时容器 / 温备池分层池化、PoC 消误报、Dry-Run、240 条业务 SQL 回放、生产只读长事务预检。
- 会话级锁超时强制注入、0~5 分钟实时熔断自动回滚、24~72 小时 SIEM 延迟观察与一键紧急恢复。
- WORM SHA-256 哈希链审计、SARIF v2.1.0 导出、CMDB / SIEM 集成接口。
- 可开关自主进化引擎：Shadow Mode、规则蒸馏、Git 风格版本回滚。

### Security

- 生产凭据与脱敏映射零明文落盘；桌面端零凭据缓存。
- 缺少 Rollback 脚本禁止进入沙箱与生产；长事务阻塞自动挂起变更窗口。
- 公开前完成历史清理与密钥扫描，仓库不含 `.env` 与真实凭据。

### Known limitations

- 容器运行态与部分外部集成为 `NOT_VERIFIED`，详见 [docs/w12/known-limitations.md](docs/w12/known-limitations.md)。
- 本项目为技术预览，不建议直接用于生产环境。
