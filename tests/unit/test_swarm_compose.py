"""P0 双网隔离：scheduler/reasoning/execution 网络角色断言。"""

from __future__ import annotations

from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]


def _compose() -> dict:
    return yaml.safe_load((_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


def test_swarm_worker_network_split() -> None:
    services = _compose()["services"]
    assert set(services["swarmd"]["networks"]) == {"control_net"}
    assert set(services["reasoning_worker"]["networks"]) == {"control_net", "model_net"}
    assert "lab_net" not in services["reasoning_worker"]["networks"]
    assert set(services["worker"]["networks"]) == {"control_net", "lab_net"}
    assert "model_net" not in services["worker"]["networks"]
    assert services["worker"]["environment"]["DG_MODEL_PROVIDER"] == "disabled"
    assert services["swarmd"]["environment"]["DG_MODEL_PROVIDER"] == "disabled"
    assert set(services["execution_worker"]["networks"]) == {"control_net", "lab_net"}
    assert "model_net" not in services["execution_worker"]["networks"]
    assert services["execution_worker"]["environment"]["DG_MODEL_PROVIDER"] == "disabled"
