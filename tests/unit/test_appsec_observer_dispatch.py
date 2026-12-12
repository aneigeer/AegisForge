"""G06：AppSec 只读观察工具、工人派发注册表与 AgentRuntime 域路由单测。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core.plugins.appsec.observer_tools import (
    AppSecRepoScanTool,
    build_appsec_observer_registry,
    build_worker_readonly_registry,
)
from core.plugins.host.observer_tools import build_host_observer_registry
from core.plugins.k8s.observer_tools import build_k8s_observer_registry
from core.swarm.lease import LeaseHandle
from core.swarm.runtime import AgentRuntime
from core.tools.contracts import ToolContext, ToolStatus
from database.observers import build_observer_registry


class _DummyClient:
    database_id = "appsec:test"

    def identity(self):
        raise RuntimeError("appsec tool does not require mysql identity")


def test_appsec_repo_scan_tool_detects_sqli_and_stays_readonly(
    tmp_path: Path,
) -> None:
    vuln = tmp_path / "app.py"
    vuln.write_text(
        'def get_user(cur, uid):\n    cur.execute(f"SELECT * FROM users WHERE id = {uid}")\n',
        encoding="utf-8",
    )
    tool = AppSecRepoScanTool(allowed_roots=(tmp_path,))
    assert tool.definition.side_effect == "read"
    assert tool.definition.risk_level == "R0"

    ctx = ToolContext(client=_DummyClient(), task_id="task-appsec")  # type: ignore[arg-type]
    result = tool.run(ctx, {"repo_path": "."})
    assert result.status == ToolStatus.SUCCESS, result.error
    assert result.data["scanned_files"] >= 1
    assert result.data["findings_count"] >= 1
    categories = {item["category"] for item in result.data["findings"]}
    assert "SQL_INJECTION" in categories


def test_appsec_repo_scan_tool_denies_path_escape(tmp_path: Path) -> None:
    allowed = tmp_path / "repo"
    allowed.mkdir()
    outside = tmp_path / "secret"
    outside.mkdir()
    tool = AppSecRepoScanTool(allowed_roots=(allowed,))
    ctx = ToolContext(client=_DummyClient(), task_id="task-escape")  # type: ignore[arg-type]

    for attempt in ("../secret", str(outside)):
        result = tool.run(ctx, {"repo_path": attempt})
        assert result.status == ToolStatus.DENIED
        assert result.error is not None
        assert result.error.code == "PATH_OUT_OF_SCOPE"


def test_worker_readonly_registry_keeps_mysql_observers_intact() -> None:
    base_names = set(build_observer_registry().names())
    assert len(base_names) == 10
    appsec_names = set(build_appsec_observer_registry().names())
    assert appsec_names == {"appsec_scan_repo"}
    k8s_names = set(build_k8s_observer_registry().names())
    assert k8s_names == {"k8s_probe_manifests"}
    host_names = set(build_host_observer_registry().names())
    assert host_names == {"host_probe_baseline"}

    combined = build_worker_readonly_registry()
    assert set(combined.names()) == (
        base_names | appsec_names | k8s_names | host_names
    )
    assert all(d.side_effect == "read" for d in combined.definitions())


def test_agent_runtime_routes_appsec_k8s_and_host(monkeypatch) -> None:
    captured: list[tuple[str, set[str]]] = []

    class _FakeClient:
        def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any):
            if "FROM dg_system.environments" in sql:
                return [{"db_engine": "mysql", "db_version": "8.0"}]
            if "FROM dg_system.swarm_runs" in sql:
                return [
                    {
                        "status": "RUNNING",
                        "kill_requested": 0,
                        "budget_json": {
                            "max_tokens": 5000,
                            "max_tool_calls": 4,
                            "max_seconds": 60,
                        },
                        "tokens_used": 0,
                        "tool_calls_used": 0,
                        "started_at": datetime.now(timezone.utc).replace(tzinfo=None),
                    }
                ]
            return []

        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
            return 1

    class _FakeLeases:
        def assert_active(self, lease: LeaseHandle) -> None:
            return None

    class _FakeGateway:
        pass

    class _FakeLoop:
        def __init__(self, service, remote, gateway, planner, builder, **kwargs) -> None:
            captured.append(
                (
                    kwargs["context_factory"]("t-1").identity().server_version,
                    set(remote.names()),
                )
            )

        def run(self, task_id: str):
            task = type("T", (), {"status": "COMPLETED"})()
            return type(
                "R",
                (),
                {
                    "task": task,
                    "conclusion": "appsec scan complete",
                    "usage": {"total_tokens": 10, "tool_calls": 1},
                },
            )()

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        "core.swarm.runtime.build_model_gateway", lambda *a, **kw: _FakeGateway()
    )
    monkeypatch.setattr("core.swarm.runtime.AgentLoop", _FakeLoop)

    runtime = AgentRuntime.__new__(AgentRuntime)
    runtime._mode = "reasoning"  # type: ignore[attr-defined]
    runtime._client = _FakeClient()  # type: ignore[attr-defined]
    runtime._leases = _FakeLeases()  # type: ignore[attr-defined]
    runtime._orchestrator = type("O", (), {"link_task": lambda *a, **k: None})()  # type: ignore[attr-defined]
    runtime._settings = type(
        "S",
        (),
        {
            "agent_dispatch_timeout_s": 1.0,
            "default_environment_id": "env-1",
            "agent_max_steps": 4,
            "agent_max_tool_calls": 4,
            "agent_max_tokens": 4000,
            "agent_max_model_calls": 4,
            "agent_max_seconds": 30.0,
            "agent_max_duplicate_calls": 2,
            "agent_no_progress_threshold": 3,
            "trajectory_dir": "runs/test_trajectories",
            "model_input_price_per_1k": None,
            "model_output_price_per_1k": None,
        },
    )()  # type: ignore[attr-defined]

    lease = LeaseHandle(
        lease_id="l1",
        tenant_id="t1",
        run_id="r1",
        task_id="task-appsec",
        agent_id="a1",
        worker_id="w1",
        fencing_token=1,
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=30),
    )

    ok_outcome = runtime.run_task(
        tenant_id="t1",
        run_id="r1",
        agent_id="a1",
        task={
            "swarm_task_id": "task-appsec",
            "domain": "appsec",
            "input": {"domain": "appsec"},
            "linked_task_id": "lk-appsec",
        },
        lease=lease,
    )
    assert ok_outcome.status == "SUCCEEDED"
    assert captured and captured[0][1] == {"appsec_scan_repo"}

    k8s_outcome = runtime.run_task(
        tenant_id="t1",
        run_id="r1",
        agent_id="a1",
        task={
            "swarm_task_id": "task-k8s",
            "domain": "k8s",
            "input": {"domain": "k8s"},
            "linked_task_id": "lk-k8s",
        },
        lease=lease,
    )
    assert k8s_outcome.status == "SUCCEEDED"
    assert captured[1][1] == {"k8s_probe_manifests"}

    host_outcome = runtime.run_task(
        tenant_id="t1",
        run_id="r1",
        agent_id="a1",
        task={
            "swarm_task_id": "task-host",
            "domain": "host",
            "input": {"domain": "host"},
            "linked_task_id": "lk-host",
        },
        lease=lease,
    )
    assert host_outcome.status == "SUCCEEDED"
    assert captured[2][1] == {"host_probe_baseline"}
