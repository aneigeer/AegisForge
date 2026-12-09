"""P0 蜂群 API 入口/CSP/常驻状态烟测。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from apps.api.main import create_app


def test_swarm_canvas_is_served_with_strict_csp() -> None:
    client = TestClient(create_app())
    response = client.get("/swarm/")
    assert response.status_code == 200
    csp = response.headers.get("Content-Security-Policy", "")
    assert "default-src 'self'" in csp
    assert "script-src 'self'" in csp
    assert "unsafe-inline" not in csp


def test_swarm_resident_returns_static_roles_without_run() -> None:
    client = TestClient(create_app())
    response = client.get("/v1/swarm/resident")
    assert response.status_code == 200, response.text
    roles = {item["role_id"] for item in response.json()}
    assert {"ORCHESTRATOR", "SENTINEL", "TRIAGE", "CRITIC"}.issubset(roles)


def test_swarm_metrics_quota_and_daily_report_surface() -> None:
    client = TestClient(create_app())
    for path in (
        "/v1/swarm/metrics?days=7",
        "/v1/swarm/quotas",
        "/v1/swarm/reports/daily",
        "/v1/swarm/reports/daily.csv",
    ):
        response = client.get(path)
        assert response.status_code == 200, (path, response.text)


def test_swarm_sla_billing_and_portal_surface() -> None:
    """Wave 4：SLA 月报、计费汇总与只读门户必须可达。"""
    client = TestClient(create_app())
    for path in (
        "/v1/swarm/reports/monthly",
        "/v1/swarm/reports/monthly?month=2026-12",
        "/v1/swarm/billing?days=7",
    ):
        response = client.get(path)
        assert response.status_code == 200, (path, response.text)
        assert "generated_at" in response.json()

    portal = client.get("/swarm/portal/")
    assert portal.status_code == 200
    assert "客户门户" in portal.text

    script = client.get("/swarm/portal/portal.js")
    assert script.status_code == 200
    assert "/v1/swarm/reports/monthly" in script.text
    assert "不估算" in script.text or "—" in script.text


def test_swarm_canvas_ships_disclosure_drawer() -> None:
    """G11：画布必须带披露抽屉，且脚本通过 API 读取服务端披露快照。"""
    client = TestClient(create_app())
    page = client.get("/swarm/")
    assert page.status_code == 200
    assert 'id="drawer"' in page.text
    assert 'id="drawer-body"' in page.text

    script = client.get("/swarm/app.js")
    assert script.status_code == 200
    body = script.text
    assert "openDisclosure" in body
    assert "/v1/approvals/" in body
    # 只渲染服务端快照：不得在页面侧拼默认风险/补偿文案
    assert "未提供" in body
    assert "披露" in body
    # G21：统一 Cookie 会话，禁止在浏览器端持久化 Bearer token
    assert "localStorage" not in body
    assert "dg_swarm_token" not in body
    portal_script = client.get("/swarm/portal/portal.js").text
    assert "localStorage" not in portal_script
    assert "dg_portal_token" not in portal_script
    assert "/v1/auth/login" in portal_script
    assert '"include"' in portal_script or "'include'" in portal_script
