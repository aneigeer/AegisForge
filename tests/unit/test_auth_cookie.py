"""G21：httpOnly Cookie 会话单测（不依赖 MySQL）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from apps.api.deps import get_auth_service
from apps.api.main import create_app
from core.auth.service import LoginResult
from core.config import get_settings
from core.security.models import AuthMethod, Principal
from core.security.roles import Role


def _fake_result() -> LoginResult:
    return LoginResult(
        principal=Principal(
            user_id="u1",
            tenant_id="t1",
            roles=(Role.OPERATOR,),
            auth_method=AuthMethod.TOKEN,
        ),
        token="tok-abc",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )


def _app_with_fake(monkeypatch):
    monkeypatch.setenv("DG_RO_DSN", "mysql://dg_ro:p@127.0.0.1:3306/dg_lab")
    monkeypatch.setenv("DG_RW_DSN", "mysql://dg_rw:p@127.0.0.1:3306/dg_lab")
    monkeypatch.setenv("DG_AUTH_MODE", "token")
    monkeypatch.setenv("DG_AUTH_COOKIE_ENABLED", "true")
    get_settings.cache_clear()
    app = create_app()

    class _Service:
        def login(self, *args, **kwargs):
            return _fake_result()

        def rotate(self, *args, **kwargs):
            res = _fake_result()
            return LoginResult(
                principal=res.principal,
                token="tok-rotated",
                expires_at=res.expires_at,
            )

        def logout(self, *args, **kwargs):
            return True

    app.dependency_overrides[get_auth_service] = lambda: _Service()
    return app


def test_login_sets_httponly_samesite_cookie(monkeypatch) -> None:
    try:
        client = TestClient(_app_with_fake(monkeypatch))
        response = client.post(
            "/v1/auth/login",
            json={"username": "u", "password": "p", "tenant_id": "t1"},
        )
        assert response.status_code == 200, response.text
        set_cookie = response.headers.get("set-cookie", "")
        assert "dg_session=tok-abc" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "samesite=strict" in set_cookie.lower()
    finally:
        get_settings.cache_clear()


def test_logout_expires_session_cookie(monkeypatch) -> None:
    try:
        client = TestClient(_app_with_fake(monkeypatch))
        client.cookies.set("dg_session", "tok-abc")
        response = client.post("/v1/auth/logout")
        assert response.status_code == 200, response.text
        set_cookie = response.headers.get("set-cookie", "")
        assert "dg_session=" in set_cookie
        assert "max-age=0" in set_cookie.lower()
    finally:
        get_settings.cache_clear()


def test_refresh_accepts_cookie_and_sets_rotated_httponly_cookie(monkeypatch) -> None:
    try:
        client = TestClient(_app_with_fake(monkeypatch))
        client.cookies.set("dg_session", "tok-abc")
        response = client.post("/v1/auth/refresh")
        assert response.status_code == 200, response.text
        assert response.json()["token"] == "tok-rotated"
        set_cookie = response.headers.get("set-cookie", "")
        assert "dg_session=tok-rotated" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "samesite=strict" in set_cookie.lower()
    finally:
        get_settings.cache_clear()
