"""P0 蜂群 API 入口/CSP/常驻状态烟测（纯单测，不依赖真实 MySQL）。"""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from apps.api.deps import get_control_client
from apps.api.main import create_app
from apps.api.security import get_principal
from core.config import get_settings
from core.security.models import Principal
from core.security.roles import Role


class _EmptyControlClient:
    """无真实控制库时的最小只读替身。"""

    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), **kwargs: Any) -> list[dict[str, Any]]:
        return []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        return 0


def _client_with_fake_db(monkeypatch) -> TestClient:
    monkeypatch.setenv("DG_RO_DSN", "mysql://dg_ro:p@127.0.0.1:3306/dg_lab")
    monkeypatch.setenv("DG_RW_DSN", "mysql://dg_rw:p@127.0.0.1:3306/dg_lab")
    monkeypatch.setenv("DG_CONTROL_DSN", "mysql://dg_ctl:p@127.0.0.1:3306/dg_system")
    monkeypatch.setenv("DG_RECOVER_ON_STARTUP", "false")
    monkeypatch.setenv("DG_AUTH_MODE", "dev_local")
    get_settings.cache_clear()
    app = create_app()
    fake = _EmptyControlClient()
    app.dependency_overrides[get_control_client] = lambda: fake
    app.dependency_overrides[get_principal] = lambda: Principal(
        user_id="dev_local", tenant_id="tenant_local", roles=(Role.ADMINISTRATOR,)
    )
    return TestClient(app)


def test_swarm_canvas_is_served_with_strict_csp(monkeypatch) -> None:
    try:
        client = _client_with_fake_db(monkeypatch)
        response = client.get("/swarm/")
        assert response.status_code == 200
        csp = response.headers.get("Content-Security-Policy", "")
        assert "default-src 'self'" in csp
        assert "script-src 'self'" in csp
        assert "unsafe-inline" not in csp
    finally:
        get_settings.cache_clear()


def test_swarm_resident_returns_static_roles_without_run(monkeypatch) -> None:
    try:
        client = _client_with_fake_db(monkeypatch)
        response = client.get("/v1/swarm/resident")
        assert response.status_code == 200, response.text
        roles = {item["role_id"] for item in response.json()}
        assert {"ORCHESTRATOR", "SENTINEL", "TRIAGE", "CRITIC"}.issubset(roles)
    finally:
        get_settings.cache_clear()


def test_swarm_metrics_quota_and_daily_report_surface(monkeypatch) -> None:
    try:
        client = _client_with_fake_db(monkeypatch)
        for path in (
            "/v1/swarm/metrics?days=7",
            "/v1/swarm/quotas",
            "/v1/swarm/reports/daily",
            "/v1/swarm/reports/daily.csv",
        ):
            response = client.get(path)
            assert response.status_code == 200, (path, response.text)
    finally:
        get_settings.cache_clear()


def test_swarm_sla_billing_and_portal_surface(monkeypatch) -> None:
    """Wave 4：SLA 月报、计费汇总与只读门户必须可达。"""
    try:
        client = _client_with_fake_db(monkeypatch)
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
    finally:
        get_settings.cache_clear()


def test_swarm_canvas_ships_disclosure_drawer(monkeypatch) -> None:
    """G11：画布必须带披露抽屉，且脚本通过 API 读取服务端披露快照。"""
    try:
        client = _client_with_fake_db(monkeypatch)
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
    finally:
        get_settings.cache_clear()


def test_console_ships_cookie_login_without_token_storage(monkeypatch) -> None:
    """OPT-P0-03：/console 必须提供 httpOnly Cookie 登录闭环且不持久化 token。"""
    try:
        client = _client_with_fake_db(monkeypatch)
        console = client.get("/console")
        assert console.status_code == 200
        html = console.text
        assert "/v1/auth/login" in html
        assert "/v1/auth/me" in html
        assert 'credentials: "include"' in html
        assert "localStorage.setItem(THEME_KEY" in html
        assert "sessionStorage.setItem" not in html
        assert "sessionStorage.getItem" not in html
        assert "Bearer" not in html
    finally:
        get_settings.cache_clear()
