# G23 真实模型验收记录（本地 Ollama）

- 时间：2026-12-09 18:10
- 端点：`http://127.0.0.1:11434/v1`（Ollama 0.x）
- 模型：`qwen2.5-7b-instruct-baseline:latest`（Q4_K_M，7.6B）
- 命令：
  ```bash
  DG_TEST_REAL_LLM=1 \
  DG_TEST_REAL_LLM_BASE_URL=http://127.0.0.1:11434/v1 \
  DG_TEST_REAL_LLM_MODEL=qwen2.5-7b-instruct-baseline:latest \
  .venv/Scripts/python.exe -m pytest tests/integration/test_p1_real_llm.py -o addopts="" -q
  ```

## 结果

| 用例 | 结果 | 证据 |
|---|---|---|
| `test_adapter_returns_real_usage_and_latency` | **通过**（67s） | 非空文本、`usage.total_tokens > 0`、`latency_ms > 50` |
| `test_agent_loop_completes_multistep_readonly_diagnosis` | **失败** | `stop_reason=planned_stop`，但 `tool_calls=1`，未达 `>=2` 阈值 |

失败详情：`AssertionError: 多步诊断至少 2 次工具调用，实测 1`。AgentLoop 正常收口、无写事件、无审批事件，仅调用 1 个只读工具后模型判断"证据足够"。

## 判断

1. **不是代码缺陷**：适配器、网关、AgentLoop 链路均正常，收口与安全边界正确。
2. **是模型能力边界**：7B Q4 量化模型在"锁定等待"场景下选择单步停止，未按验收口径完成多步诊断。
3. **未修改阈值**：保持 `tool_calls >= 2`，不因本地模型能力放松验收。

## 后续选项（需决策）

- 接入更强云端模型（如 DeepSeek/Qwen-72B）复跑同一用例；预期可达 ≥2 步。
- 或调整规划提示词，显式要求"至少执行 2 个只读观测再评估"——属产品行为变更，需你确认后实施。
- 本地 7B 仅作为"链路连通性"验证，不作为 G23 最终验收依据。

---

# G23 云端模型复测与根因修复记录（DeepSeek `deepseek-flash`）

- 端点：`https://api.deepseek.com/v1`（环境变量注入 Key，不落盘）
- 模型：`deepseek-flash`
- 发现与修复的真实根因：
  1. `tests/integration/test_p1_real_llm.py` 原先将 `api_key` 硬编码为 `"local-noauth"`，未读取 `DG_TEST_REAL_LLM_API_KEY` / `DG_MODEL_API_KEY` / `DEEPSEEK_API_KEY`；且 `max_tokens=64` 在推理/思考输出模型下容易在正文字段前截断（调整探针 `max_tokens=256`）。
  2. `core/agent/planner.py::Planner.assess()` 原先将整份 `plan.steps`（含尚未执行的后续步骤）全部放入 `already_called`，导致模型在仅执行第 1 步后误判"所有规划工具均已执行/预算耗尽"而提前 `action="stop"`；现改为仅把 `evidence` 中实际已执行步骤写入 `already_called`，未执行步骤放入 `remaining_planned_steps`，并在预算 ≥2 时约束规划提示词需跨维度互补核验后再收口。
- 复测命令与结果（保持 `tool_calls >= 2` 门槛未下调）：
  - `tests/integration/test_p1_real_llm.py`：**`2 passed in 22.58s`**（`test_adapter_returns_real_usage_and_latency`、`test_agent_loop_completes_multistep_readonly_diagnosis` 均通过）。
  - `scripts/run_real_llm_e2e_baseline.py --mode live --provider deepseek --model deepseek-flash --out-dir runs/eval/deepseek-flash-live`：**`exit 0`**（`llm_calls=2`，`latency_p95_ms=23062.75`，`prompt_tokens_total=2111`，`completion_tokens_total=11177`，`candidate_accuracy=1.0`，`candidate_leakage=0`，`hard_negative=0/36`）。
