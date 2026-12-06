"""V7-06 单测：受控多并发队列、PR 基线增量门禁、IM 审批回调与北极星 KPI。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apps.api.main import create_app
from apps.api.security import get_principal
from core.integrations.chatops_approval import (
    ChatOpsApprovalAdapter,
    ChatOpsReplayError,
    ChatOpsSelfApprovalError,
    ChatOpsSignatureError,
)
from core.integrations.ticketing import TicketingError, WebhookTicketRouter
from core.models.ssrf import SsrfBlockedError
from core.errors import DatabaseUnavailableError
from core.security.models import Principal
from core.security.roles import Role
from core.telemetry.kpi import (
    KpiCalculator,
    KpiRecord,
    KpiStore,
    load_kpi_records_from_control_client,
)
from workers.queue import (
    ConcurrentWorkerPool,
    InMemoryTaskQueue,
    MysqlPollingQueue,
    QueueTask,
    StaleFencingToken,
)

VULN_SOURCE = '''import os


def get_order(cur, order_id):
    cur.execute("SELECT * FROM orders WHERE id = " + order_id)
    return cur.fetchone()


DB_PASSWORD = "fixture-pass-9931"
'''

TENANT = "tenant_v7_06"
SECRET = "chatops-unit-secret"


# --------------------------------------------------------------------------- #
# V7-06A：fencing token、资产级互斥与受控并发
# --------------------------------------------------------------------------- #


def test_queue_fencing_and_asset_level_mutex() -> None:
    clock = [0.0]
    queue = InMemoryTaskQueue(clock=lambda: clock[0], lease_ttl_s=10)
    queue.enqueue(QueueTask("t1", "asset-a"))
    queue.enqueue(QueueTask("t2", "asset-a"))
    queue.enqueue(QueueTask("t3", "asset-b"))

    first = queue.reserve("worker-1")
    second = queue.reserve("worker-2")
    assert first is not None and first.task.task_id == "t1"
    assert second is not None and second.task.task_id == "t3"
    assert queue.reserve("worker-3") is None  # asset-a 仍被 t1 锁住
    assert queue.asset_locks() == {"asset-a": "t1", "asset-b": "t3"}

    with pytest.raises(StaleFencingToken):
        queue.ack("t1", fencing_token="forged-token")

    queue.ack("t1", fencing_token=first.fencing_token)
    third = queue.reserve("worker-2")
    assert third is not None and third.task.task_id == "t2"

    clock[0] = 100.0  # t2/t3 租约过期后重新可抢占，旧 token 不可再写
    fourth = queue.reserve("worker-4")
    assert fourth is not None
    with pytest.raises(StaleFencingToken):
        queue.ack("t2", fencing_token=third.fencing_token)


def test_concurrent_pool_runs_different_assets_in_parallel() -> None:
    queue = InMemoryTaskQueue(lease_ttl_s=30)
    queue.enqueue(QueueTask("t-a", "asset-a"))
    queue.enqueue(QueueTask("t-b", "asset-b"))
    barrier = threading.Barrier(2, timeout=5)
    seen: list[str] = []

    def handler(reservation) -> str:
        seen.append(reservation.task.asset_id)
        barrier.wait()  # 两个不同资产必须能同时进入 handler
        return reservation.task.task_id

    pool = ConcurrentWorkerPool(queue, handler, max_workers=2)
    results = pool.run_once()
    assert sorted(results) == ["t-a", "t-b"]
    assert sorted(seen) == ["asset-a", "asset-b"]
    assert queue.stats()["completed"] == 2


def test_mysql_polling_queue_loads_waiting_tasks() -> None:
    class _Task:
        def __init__(self, task_id: str, env: str) -> None:
            self.task_id = task_id
            self.environment_id = env
            self.tenant_id = TENANT
            self.risk_level = "R1"
            self.goal = "check"

    class _Repo:
        def list_tasks(self, status=None, limit=50, tenant_id=None):
            return [_Task("task-1", "env-a"), _Task("task-2", "env-b")]

    queue = MysqlPollingQueue(_Repo())
    assert queue.poll(limit=10) == 2
    assert queue.stats()["pending"] == 2


# --------------------------------------------------------------------------- #
# V7-06B：PR 基线 SARIF 增量阻断
# --------------------------------------------------------------------------- #


def _build_vuln_repo(root: Path) -> Path:
    path = root / "app" / "orders.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(VULN_SOURCE, encoding="utf-8")
    return root


def test_gate_baseline_filters_existing_p0_but_blocks_new_p0(tmp_path: Path) -> None:
    from apps.cli.secops_gate import main

    root = _build_vuln_repo(tmp_path / "repo")
    baseline = tmp_path / "baseline.sarif"
    assert main(["--repo", str(root), "--fail-on", "none", "--sarif-out", str(baseline)]) == 0

    # 历史存量 P0 全部在基线中：不应卡死仓库上线。
    assert main(["--repo", str(root), "--fail-on", "P0", "--baseline-sarif", str(baseline)]) == 0

    # 新增一个不同位置的同类 P0：退出码必须精确阻断为 2。
    new_file = root / "app" / "new_orders.py"
    new_file.write_text(VULN_SOURCE, encoding="utf-8")
    assert main(["--repo", str(root), "--fail-on", "P0", "--baseline-sarif", str(baseline)]) == 2


# --------------------------------------------------------------------------- #
# V7-06B：IM 审批回调签名/防重放/自批拒绝
# --------------------------------------------------------------------------- #


class _DecisionPort:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def approve(self, approval_id, *, principal, reason=None):
        self.calls.append(
            {
                "action": "APPROVE",
                "approval_id": approval_id,
                "user_id": principal.user_id,
                "reason": reason,
            }
        )
        return {"status": "APPROVED"}

    def reject(self, approval_id, *, principal, reason):
        self.calls.append(
            {
                "action": "REJECT",
                "approval_id": approval_id,
                "user_id": principal.user_id,
                "reason": reason,
            }
        )
        return {"status": "REJECTED"}


def _body(**overrides) -> bytes:
    payload = {
        "approval_id": "APR-1",
        "action": "APPROVE",
        "approver_id": "user-2",
        "applicant_id": "user-1",
        "tenant_id": TENANT,
        "reason": "LGTM",
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _slack_headers(timestamp: str, body: bytes, secret: str = SECRET) -> dict:
    signature = "v0=" + hmac.new(
        secret.encode(), f"v0:{timestamp}:".encode() + body, hashlib.sha256
    ).hexdigest()
    return {
        "X-Slack-Request-Timestamp": timestamp,
        "X-Slack-Signature": signature,
    }


def _feishu_headers(timestamp: str, nonce: str, body: bytes) -> dict:
    signature = hashlib.sha256(
        (timestamp + nonce + SECRET + body.decode("utf-8")).encode("utf-8")
    ).hexdigest()
    return {
        "X-Lark-Request-Timestamp": timestamp,
        "X-Lark-Request-Nonce": nonce,
        "X-Lark-Signature": signature,
    }


def _dingtalk_headers(timestamp: str) -> dict:
    material = timestamp + "\n" + SECRET
    signature = base64.b64encode(
        hmac.new(SECRET.encode(), material.encode(), hashlib.sha256).digest()
    ).decode()
    return {"timestamp": timestamp, "sign": signature}


def test_chatops_all_three_platforms_call_server_decisions() -> None:
    port = _DecisionPort()
    adapter = ChatOpsApprovalAdapter(SECRET, clock=lambda: 1000.0)
    body = _body()
    slack = adapter.handle_callback("slack", _slack_headers("1000", body), body, port)

    feishu = adapter.handle_callback(
        "feishu", _feishu_headers("1000", "nonce-1", body), body, port
    )
    dingtalk = adapter.handle_callback("dingtalk", _dingtalk_headers("1000"), body, port)
    assert slack.action == feishu.action == dingtalk.action == "APPROVE"
    assert len(port.calls) == 3
    assert {call["user_id"] for call in port.calls} == {"user-2"}


def test_chatops_rejects_tampered_stale_and_self_approval() -> None:
    port = _DecisionPort()
    adapter = ChatOpsApprovalAdapter(SECRET, clock=lambda: 1000.0)
    body = _body()
    headers = _slack_headers("1000", body)
    with pytest.raises(ChatOpsSignatureError):
        adapter.handle_callback("slack", headers, body + b"tampered", port)

    stale_headers = _slack_headers("1", body)
    with pytest.raises(ChatOpsReplayError):
        adapter.handle_callback("slack", stale_headers, body, port)

    self_body = _body(approver_id="user-1")
    with pytest.raises(ChatOpsSelfApprovalError):
        adapter.handle_callback("slack", _slack_headers("1000", self_body), self_body, port)

    # 合法签名重放第二次必须被拒绝。
    adapter.handle_callback("slack", _slack_headers("1000", _body(approval_id="APR-2")),
                            _body(approval_id="APR-2"), port)
    with pytest.raises(ChatOpsReplayError):
        adapter.handle_callback("slack", _slack_headers("1000", _body(approval_id="APR-2")),
                                _body(approval_id="APR-2"), port)
    assert len(port.calls) == 1


def test_ticket_router_routes_by_owner_and_never_sends_evidence() -> None:
    captured: dict = {}

    def transport(url, body, headers, timeout_s):
        captured.update({"url": url, "body": body, "headers": dict(headers)})
        return 202

    router = WebhookTicketRouter(
        {"team-a": "https://jira.example.com/hooks/team-a"},
        transport=transport,
        resolver=lambda _host: ["93.184.216.34"],
    )
    route = router.build_route(
        {
            "finding_id": "F-1",
            "asset_id": "app-1",
            "rule_id": "APP-SQLI-01",
            "title": "SQL injection",
            "category": "SQL_INJECTION",
            "priority": "P0",
            "location": "file://app/orders.py#L5",
            "evidence": "must-not-leak",
        },
        {"asset_id": "app-1", "owner": "team-a"},
    )
    delivery = router.dispatch(route)
    assert delivery.delivered is True and delivery.status_code == 202
    assert "must-not-leak" not in captured["body"].decode("utf-8")
    with pytest.raises(TicketingError):
        router.build_route({"finding_id": "F-2"}, {"asset_id": "app-2", "owner": "unknown"})

    # 私网解析必须被 SSRF 校验拦截。
    with pytest.raises(SsrfBlockedError):
        WebhookTicketRouter(
            {"team-a": "https://jira.example.com/hooks/team-a"},
            resolver=lambda _host: ["10.0.0.5"],
        )


# --------------------------------------------------------------------------- #
# V7-06B：KPI 计算与端点
# --------------------------------------------------------------------------- #


def test_kpi_calculator_mttr_precision_reintroduction_cost() -> None:
    records = [
        KpiRecord(
            task_id="t1",
            created_at=0,
            closed_at=100,
            confirmed=True,
            fingerprint="fp-sqli",
            scan_cost=0.5,
            prompt_tokens=100,
            completion_tokens=50,
        ),
        KpiRecord(
            task_id="t2",
            created_at=10,
            closed_at=30,
            false_positive=True,
            fingerprint="fp-noise",
        ),
        KpiRecord(
            task_id="t3",
            created_at=20,
            closed_at=40,
            confirmed=True,
            fingerprint="fp-sqli",
            scan_cost=0.5,
        ),
    ]
    snapshot = KpiCalculator(records).snapshot()
    assert snapshot["sample_count"] == 3
    assert snapshot["mttr_seconds"] == pytest.approx(46.667)
    assert snapshot["precision"] == pytest.approx(0.6667)
    assert snapshot["reintroduction_rate"] == pytest.approx(0.5)
    assert snapshot["average_scan_cost"] == pytest.approx(0.5)
    assert snapshot["average_total_tokens"] == pytest.approx(50.0)


def test_kpi_empty_input_reports_none_not_fake_zero() -> None:
    snapshot = KpiCalculator([]).snapshot()
    assert snapshot["sample_count"] == 0
    assert snapshot["mttr_seconds"] is None
    assert snapshot["precision"] is None
    assert snapshot["reintroduction_rate"] is None
    assert snapshot["average_scan_cost"] is None


def test_kpi_endpoint_reads_store_and_requires_report_read() -> None:
    app = create_app()
    app.dependency_overrides[get_principal] = lambda: Principal(
        user_id="auditor-1", tenant_id=TENANT, roles=(Role.AUDITOR,)
    )
    store = KpiStore()
    store.record(
        {
            "task_id": "t1",
            "created_at": 0,
            "closed_at": 60,
            "confirmed": True,
            "fingerprint": "fp-1",
            "scan_cost": 0.2,
            "prompt_tokens": 10,
            "completion_tokens": 5,
        }
    )
    app.state.kpi_store = store
    with TestClient(app) as client:
        response = client.get("/v1/secops/kpi")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "OK"
    assert body["kpi"]["mttr_seconds"] == 60.0
    assert body["kpi"]["precision"] == 1.0

class _FakeKpiControlClient:
    """仅实现 KPI 聚合所需的只读 fetch_all 契约。"""

    def __init__(self, rows=None, error: Exception | None = None) -> None:
        self.rows = list(rows or [])
        self.error = error
        self.calls: list[tuple[str, tuple | None]] = []

    def fetch_all(self, sql: str, params=None, *, max_rows=None):
        self.calls.append((sql, params))
        if self.error is not None:
            raise self.error
        return list(self.rows)


def _closed_task_rows() -> list[dict]:
    return [
        {
            "task_id": "task-a",
            "created_at": datetime(2026, 1, 1, 0, 0, 0),
            "finished_at": datetime(2026, 1, 1, 0, 1, 0),
            "status": "COMPLETED",
        },
        {
            "task_id": "task-b",
            "created_at": datetime(2026, 1, 1, 0, 0, 0),
            "finished_at": datetime(2026, 1, 1, 0, 2, 0),
            "status": "FAILED",
        },
    ]


def test_load_kpi_records_from_control_client_aggregates_mttr() -> None:
    """HOTFIX-03：只读聚合已关闭任务，MTTR 可算，缺失字段保持 None。"""
    client = _FakeKpiControlClient(_closed_task_rows())
    records = load_kpi_records_from_control_client(client, limit=500)
    assert [record.task_id for record in records] == ["task-a", "task-b"]
    assert all(record.fingerprint == "" for record in records)

    snapshot = KpiCalculator(records).snapshot()
    assert snapshot["sample_count"] == 2
    assert snapshot["mttr_seconds"] == 90.0
    assert snapshot["precision"] is None
    assert snapshot["reintroduction_rate"] is None
    assert snapshot["average_scan_cost"] is None
    assert snapshot["average_total_tokens"] is None
    assert client.calls[0][1] == (500,)
    assert "dg_system.tasks" in client.calls[0][0]


def _kpi_app_with_client(client: object | None):
    app = create_app()
    app.dependency_overrides[get_principal] = lambda: Principal(
        user_id="auditor-1", tenant_id=TENANT, roles=(Role.AUDITOR,)
    )
    app.state.kpi_store = KpiStore()
    if client is not None:
        app.state.kpi_control_client = client
    return app


def test_kpi_endpoint_aggregates_control_db_when_memory_empty() -> None:
    """重启后内存 store 为空时，端点仍能从控制库读出真实 MTTR。"""
    app = _kpi_app_with_client(_FakeKpiControlClient(_closed_task_rows()))
    with TestClient(app) as client:
        response = client.get("/v1/secops/kpi")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "OK"
    assert body["source"] == "CONTROL_DB"
    assert body["kpi"]["sample_count"] == 2
    assert body["kpi"]["mttr_seconds"] == 90.0


def test_kpi_endpoint_falls_back_to_no_data_when_control_db_unavailable() -> None:
    """控制库不可用必须安全回落 NO_DATA（HTTP 200），绝不 500。"""
    broken = _FakeKpiControlClient(
        error=DatabaseUnavailableError(
            "数据库连接不可用", details={"database_id": "dg_system"}
        )
    )
    app = _kpi_app_with_client(broken)
    with TestClient(app) as client:
        response = client.get("/v1/secops/kpi")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "NO_DATA"
    assert body["source"] == "UNAVAILABLE"
    assert body["kpi"]["sample_count"] == 0


def test_kpi_endpoint_prefers_memory_store_over_control_db() -> None:
    """内存有显式记录时不得触碰控制库（保持既有语义与低延迟）。"""
    memory_client = _FakeKpiControlClient(_closed_task_rows())
    app = _kpi_app_with_client(memory_client)
    app.state.kpi_store.record(
        {
            "task_id": "memory-task",
            "created_at": 0,
            "closed_at": 120,
            "confirmed": True,
            "fingerprint": "fp-memory",
        }
    )
    with TestClient(app) as client:
        response = client.get("/v1/secops/kpi")
    body = response.json()
    assert body["source"] == "MEMORY"
    assert body["kpi"]["mttr_seconds"] == 120.0
    assert memory_client.calls == []