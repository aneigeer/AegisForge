"""健康端点集成测试（OPT-01C 修订）。

W12 强制安全需求：``/healthz/db`` 与 ``/healthz/pg`` 仅探测连通性，
**绝不回显数据库指纹**（database_id / server_version / host / dsn / user /
database / transaction_read_only / collected_at 等一律不出现）。

旧版本断言响应里回显指纹，与 ``apps/api/main.py:168-199`` 的实现相冲突，
导致 mysql-integration job 红灯。此处按真实安全契约修正：HTTP 200 +
``{"status": "ok"}`` 且无指纹泄漏；DB 不可达时 fail closed（不返回 ok）。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from apps.api.main import app
from core.config import get_settings

pytestmark = pytest.mark.integration

# W12 禁止回显的指纹字段（成功响应与错误详情均不得出现）。
_FINGERPRINT_FIELDS = (
    "database_id",
    "server_version",
    "transaction_read_only",
    "database",
    "collected_at",
    "dsn",
    "host",
    "port",
    "user",
    "username",
)


def _assert_no_fingerprint(body: dict[str, object]) -> None:
    leaked = [field for field in _FINGERPRINT_FIELDS if field in body]
    assert not leaked, f"健康端点不得回显数据库指纹：{leaked}"


def test_healthz_returns_service_metadata() -> None:
    with TestClient(app) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == "dbguardian"


def test_healthz_db_returns_ok_without_fingerprint() -> None:
    with TestClient(app) as client:
        response = client.get("/healthz/db")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {"status": "ok"}
    _assert_no_fingerprint(body)


def test_healthz_pg_returns_ok_without_fingerprint() -> None:
    settings = get_settings()
    if settings.pg_ro_dsn is None:
        pytest.skip("未配置 DG_PG_RO_DSN")
    # 显式预检：.env 配了 PG 但本机服务未启动时跳过（规范验收口径为"若服务可用"）。
    # CI 的 postgres-integration job 不运行本文件，mysql-integration 未配 PG DSN。
    import socket
    from urllib.parse import urlparse

    parsed = urlparse(str(settings.pg_ro_dsn))
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 5432
    with socket.socket() as probe:
        probe.settimeout(1)
        try:
            probe.connect((host, port))
        except OSError:
            pytest.skip(f"PostgreSQL 服务不可达：{host}:{port}")
    with TestClient(app) as client:
        response = client.get("/healthz/pg")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {"status": "ok"}
    _assert_no_fingerprint(body)


def test_healthz_db_fails_closed_when_db_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """DB 不可达时不得伪造"ok"（fail closed），且错误体不泄漏指纹。"""
    from database.mysql.connection import MysqlClient
    from core.errors import DatabaseUnavailableError

    def _boom(self: object) -> object:  # identity() 抛错，模拟连通性失败
        raise DatabaseUnavailableError("模拟数据库不可达")

    monkeypatch.setattr(MysqlClient, "identity", _boom)
    with TestClient(app) as client:
        response = client.get("/healthz/db")
    assert response.status_code >= 400
    body = response.json()
    assert body.get("status") != "ok"
    _assert_no_fingerprint(body)
