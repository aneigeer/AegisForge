"""G23：fake provider 模型链路烟测（不依赖真实 API key）。

验证 gateway 可构造、可生成结构化 JSON、用量被记录；真实模型验收仍需 API key。
"""

from __future__ import annotations

import json

from core.config import Settings
from core.models.contracts import ModelMessage
from core.models.factory import build_model_gateway


def _fake_settings():
    return Settings(
        ro_dsn="mysql://dg_ro:p@127.0.0.1:3306/dg_lab",
        rw_dsn="mysql://dg_rw:p@127.0.0.1:3306/dg_lab",
        model_provider="fake",
        model_name="fake-diagnostic-1",
        model_role_models={},
    )


def test_fake_gateway_generates_plan_json() -> None:
    gateway = build_model_gateway(_fake_settings())
    response = gateway.generate(
        [
            ModelMessage(
                role="user",
                content=json.dumps(
                    {"request_type": "plan", "goal": "inspect locks", "context": {}}
                ),
            )
        ]
    )
    assert response.provider == "fake"
    assert response.model_version
    payload = json.loads(response.text)
    assert isinstance(payload, dict)
    assert response.usage.total_tokens >= 0


def test_fake_gateway_classifies_fault_deterministically() -> None:
    gateway = build_model_gateway(_fake_settings())
    request = {
        "request_type": "classify_fault",
        "evidence": [{"summary": "lock wait timeout on orders table"}],
    }
    first = json.loads(
        gateway.generate(
            [ModelMessage(role="user", content=json.dumps(request))]
        ).text
    )
    second = json.loads(
        gateway.generate(
            [ModelMessage(role="user", content=json.dumps(request))]
        ).text
    )
    assert first == second, "fake 分类必须是确定性的"
    assert first["scenario"] == "lock_wait"
