# 实验分支交付：性能 / 代码量 / 属性测试 / 不变量

- 分支：`experiment/perf-trim-20261209`（基于 `refactor/swarm-perf-and-trim` 的 HEAD）
- 回滚锚点：`backup/pre-refactor-20261209` 与 `main` 均未改动
- 日期：2026-12-09
- 原则：只做可验证的改动；不为了数字破坏功能

---

## 一、性能：100× 在本仓库不成立，瓶颈不在纯逻辑

实测基线（`runs/perf_baseline.json`，5000 次/项，纯决策路径，无 DB/网络）：

| 路径 | p50 | p95 | 吞吐 |
|---|---|---|---|
| convergence_decision（10 任务） | 0.7 µs | 0.8 µs | 140.8 万 ops/s |
| budget_violation | 0.3 µs | 0.4 µs | 282.2 万 ops/s |
| retry_decision | 0.2 µs | 0.3 µs | 483.1 万 ops/s |
| canonical_digest | 9.4 µs | 11.7 µs | 10.4 万 ops/s |
| dedup_key | 0.8 µs | 0.8 µs | 130.4 万 ops/s |

结论：
1. 纯决策路径已是亚微秒级，**100× 在这些路径上没有物理空间**。
2. 最慢的纯函数是 `canonical_digest`（9.4 µs），优化上限约 2–3×，且它不在关键热路径上。
3. 真正的延迟大头在 MySQL 往返、序列化、SSE 与网络；要取得倍数提升必须做端到端 profiling，而非改纯函数。
4. 当前唯一性能提交（连接复用 + `list_runs` 单查询）方向正确，属常数级优化。

建议：以 `/v1/swarm/*` 的 P95 为验收指标，先在 Docker+MySQL 下补端到端基线，再逐项优化；局部热点 2–10× 可期，全链路 100× 无证据支持。

---

## 二、代码量：安全可删上限约 4.9%，不是 50%

AST 启发式分析（`runs/dead_code_report.json`，仅 `core/apps/workers/adapters`）：

| 指标 | 数值 |
|---|---|
| 生产文件 / 行数 | 318 / 92,791 |
| 定义总数 | 1,885 |
| 疑似未引用定义 | 110 个 / 4,390 行（4.73%） |
| 重复函数冗余 | 128 行（0.14%） |
| **安全删除上限** | **4,518 行 / 4.87%** |

判断：
- 未引用不等于可删：`core/assurance/*`、`core/benchmark/*`、`core/telemetry/*` 大量类未被静态引用，但可能通过配置/字符串/外部入口调用，属"疑似"。
- 仓库没有 50% 级别的死代码；测试代码占 41%，删测试能满足数字但摧毁验收能力，不符合"不破坏功能"。
- 因此**未执行批量删除**。可安全删除的候选清单已生成，逐项人工确认后再删，预计实际可减 3–5%。

---

## 三、Bug → 属性测试

现有与新增：

| 文件 | 测试数 | 覆盖 |
|---|---|---|
| `tests/property/test_bug_properties.py`（既有） | 19 | G01/G02/G04 + EVENT-FLOAT/BUDGET-ZERO/CRITIC-LOOP/CHANGE-WINDOW/BLAST-RADIUS/DEDUP/PAGING/SNAPSHOT/SLA/QUOTA/AUTO-APPROVE/TRIAGE/OBSERVE-UNKNOWN/IDENTITY-NONE |
| `tests/property/test_bug_properties_extra.py`（新增） | 16 | G07 成本不估算与单调性、G22 系统 Principal 精确匹配、G13 哨兵规则与常量不变量 |

实测：两个文件**各自单独运行全部通过**（19 passed / 16 passed）。

环境缺陷（如实标注）：`pytest tests/property` 联合运行时，Python 3.14.7 在 `ast.iter_child_nodes` 阶段 segfault（exit 139）。两文件单独运行正常。这与既有 G26 记录同源，建议 CI 固定 Python 3.12，或待解释器修复。

---

## 四、隐含不变量：6/6 通过，其余用属性测试找反例

`scripts/verify_invariants.py` 实测：**6 条全部 PASS**（含变异测试，证明检查器能发现注入的违反）：

- INV-01 宪法锁、INV-02 Train/Holdout 不相交、INV-03 canary 零泄漏、INV-04 Critic 轮次上限、INV-05 WORM/回执完整性、INV-06 核心零依赖与品牌。

补充枚举的 swarm 领域不变量（现状）：

| 不变量 | 含义 | 覆盖方式 | 状态 |
|---|---|---|---|
| 收敛唯一性 | 有活跃任务不收敛；全成功才 SUCCEEDED；有失败不判成功 | 属性测试 G01 | 已覆盖 |
| 预算不可绕过 | spawn/执行前按维度硬拦截 | 属性测试 G02 | 已覆盖 |
| 成本不估算 | 双价齐备才计费，否则 NULL | 属性测试 G07 | 已覆盖 |
| 退避单调有界 | 重试次数增则退避不减，≤300s | 属性测试 G04 | 已覆盖 |
| 去重确定性 | 同三元组同键，异资产异键 | 属性测试 DEDUP | 已覆盖 |
| 分页无重无漏 | 游标分页覆盖全集且不重复 | 属性测试 PAGING | 已覆盖 |
| 系统身份精确 | 仅两个精确字符串 | 属性测试 G22 | 已覆盖 |
| 事件哈希链 | per-run seq 递增、prev_hash 防叉链 | 单元/集成测试 | 未属性化 |
| fencing 单调 | 租约 fencing 单调递增 | 集成测试 | 未属性化 |
| 任务状态机 | 仅允许合法转移 | 单元测试 | 未属性化 |

"形式化证明"的边界：现有 verify_invariants 属于**检查器 + 变异测试**的工程证伪，不是 TLA+/Z3 的数学证明。数学级形式化需先抽象状态机模型，成本高、当前不投入；务实路径是继续把上表后 3 条属性化。

---

## 五、结论

- 100×：无基线支撑，纯逻辑已到极限；需端到端 profiling，合理目标 2–10×。
- 删 50%：静态证据上限 4.9%，未做破坏性删除；提供清单供确认。
- Bug→属性测试：35 个，覆盖 17+ 类缺陷；新增 16 个。
- 不变量：6/6 PASS；再补 3 条属性化即可覆盖主要隐含约束。
- 风险：Python 3.14 联合收集 segfault，需固定 3.12 或修复。

---

## 六、精简重构（同日补充）

目标：把重复、繁琐的实现改短，行为与公共接口不变。

| 位置 | 改动 | 行数变化 | 验证 |
|---|---|---|---|
| `apps/api/routes/approvals.py::_disclosure` | 抽 `_field()` 助手，消除 13 处 `None if x is None else x.get(...)` 三元表达式；`impact_missing` 改列表推导 | −24 行 | `test_w07_disclosure_integrity.py` 5 passed；`test_approval_api.py` 无失败 |
| `adapters/postgres_mcp/security_probe.py` | 复用 `adapters.mysql.security_probe._finding`，删除本地 18 行完全重复实现 | −20 行 | `test_v7_db_security_audit.py` + `test_diagnosis_analyzers.py` 37 passed |

合计：`+28 / −71`，净减 **43 行**。未改函数签名、返回结构、错误语义。

未继续大幅精简的原因：剩余热点是 `create_app`（375 行）、`ApprovalService.consume`（340 行）、`AgentLoop.run`（331 行）、`ToolGateway.execute`（313 行）等核心链路，拆分会改变控制流与异常边界，必须以逐函数等价性测试为前提，不适合与本次改动混在一起。

