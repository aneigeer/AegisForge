"""G23：fake provider 驱动的只读诊断链路（不需要真实 API key）。

验证 AgentLoop 在 fake 模型下能完成规划/工具调用/收口，且全程只读、不产生审批与写事件。
真实模型验收仍由 `test_p1_real_llm.py` 在 DG_TEST_REAL_LLM=1 时执行。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from core.agent.budget import AgentBudget
from core.agent.loop import AgentLoop
from core.agent.planner import Planner
from core.agent.trajectory import TrajectoryStore
from core.context.builder import ContextBuilder
from core.models.factory import build_model_gateway
from core.tasks.repository import TaskRepository
from core.tasks.service import TaskService
from core.tools.contracts import ToolContext
from database.observers import build_observer_registry

pytestmark = pytest.mark.integration


def _payload(row: dict[str, Any]) -> dict[str, Any]:
    return json.loads(row["payload_json"])


def test_fake_provider_loop_stays_readonly(
    control_client, settings, ro_client, tmp_path
) -> None:
    registry = build_observer_registry()
    service = TaskService(TaskRepository(control_client), registry)
    fake_settings = settings.model_copy(
        update={
            "model_provider": "fake",
            "model_name": "fake-diagnostic-1",
            "model_role_models": {},
        }
    )
    gateway = build_model_gateway(fake_settings)
    planner = Planner(gateway, registry, max_steps=4, max_tool_calls=4)
    loop = AgentLoop(
        service,
        registry,
        gateway,
        planner,
        ContextBuilder(
            registry, max_evidence_items=5, max_summary_chars=600, max_prompt_chars=8000
        ),
        context_factory=lambda task_id: ToolContext(client=ro_client, task_id=task_id),
        budget=AgentBudget(
            max_steps=4, max_tool_calls=4, max_model_calls=6, max_tokens=40_000, max_seconds=300
        ),
        trajectory_store=TrajectoryStore(tmp_path),
    )

    task = service.create_task("订单表出现锁等待，请只读诊断并给出证据")
    result = loop.run(task.task_id)

    assert result is not None
    rows: list[dict[str, Any]] = control_client.fetch_all(
        "SELECT event_type, payload_json FROM dg_system.task_events "
        "WHERE task_id = %s ORDER BY seq",
        (task.task_id,),
    )
    started = [row for row in rows if row["event_type"] == "TOOL_CALL_STARTED"]
    for row in started:
        assert _payload(row)["side_effect"] == "read", "fake 链路也不得发起写工具"
    forbidden = {
        "APPROVAL_REQUESTED",
        "APPROVAL_CONSUMED",
        "COMPENSATION_REQUESTED",
    }
    assert not (forbidden & {row["event_type"] for row in rows})
