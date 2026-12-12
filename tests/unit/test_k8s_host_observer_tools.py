"""G06：K8s / Host 只读观察工具的离线闭环与诚实降级。"""

from __future__ import annotations

from core.plugins.host.observer_tools import (
    HostProbeTool,
    build_host_observer_registry,
)
from core.plugins.k8s.observer_tools import (
    K8sProbeTool,
    build_k8s_observer_registry,
)
from core.tools.contracts import ToolContext, ToolStatus


class _OfflineClient:
    database_id = "offline:test"

    def identity(self):
        raise RuntimeError("k8s/host observer must not require a database identity")


def _ctx() -> ToolContext:
    return ToolContext(client=_OfflineClient(), task_id="task-offline")  # type: ignore[arg-type]


def test_k8s_probe_reads_offline_manifests_and_is_readonly() -> None:
    tool = K8sProbeTool()
    assert tool.definition.side_effect == "read"
    assert tool.definition.risk_level == "R0"

    result = tool.run(
        _ctx(),
        {
            "asset_id": "k8s-offline",
            "manifests": [
                "kind: Pod\nmetadata:\n  name: p\n"
                "spec:\n  containers:\n  - securityContext:\n      privileged: true"
            ],
        },
    )
    assert result.status == ToolStatus.SUCCESS, result.error
    assert result.data["findings_count"] == 1
    assert result.data["findings"][0]["category"] == "POD_PRIVILEGE_ESCAPE"
    assert result.data["evidence_withheld"] is True
    assert "evidence" not in result.data["findings"][0]


def test_k8s_probe_fails_closed_without_manifest_facts() -> None:
    result = K8sProbeTool().run(_ctx(), {"manifests": []})
    assert result.status == ToolStatus.DENIED
    assert result.error is not None
    assert result.error.code == "K8S_FACTS_UNAVAILABLE"
    assert result.data == {}


def test_host_probe_reads_offline_baseline_and_is_readonly() -> None:
    tool = HostProbeTool()
    assert tool.definition.side_effect == "read"
    assert tool.definition.risk_level == "R0"

    result = tool.run(
        _ctx(),
        {
            "asset_id": "host-offline",
            "ssh": {"permit_root_login": "yes", "password_authentication": "yes"},
            "kernel": {"running": "5.10.0", "baseline": "5.15.0"},
        },
    )
    assert result.status == ToolStatus.SUCCESS, result.error
    categories = {item["category"] for item in result.data["findings"]}
    assert {"SSH_ROOT_LOGIN", "SSH_PASSWORD_AUTH", "KERNEL_CVE_PENDING"} <= categories
    assert "evidence" not in result.data["findings"][0]


def test_host_probe_fails_closed_without_baseline_facts() -> None:
    result = HostProbeTool().run(_ctx(), {"ssh": {}, "kernel": {}})
    assert result.status == ToolStatus.DENIED
    assert result.error is not None
    assert result.error.code == "HOST_FACTS_UNAVAILABLE"
    assert result.data == {}


def test_domain_registries_only_expose_read_tools() -> None:
    for registry in (build_k8s_observer_registry(), build_host_observer_registry()):
        assert registry.names()
        assert all(
            definition.side_effect == "read"
            for definition in registry.definitions()
        )