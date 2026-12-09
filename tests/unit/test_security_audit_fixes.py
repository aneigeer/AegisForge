"""审计修复回归（SEC-01 ~ SEC-07 / M-2 / M-3 / M-5）。

每个用例对应一条审计结论，防止修复被后续改动静默回退：

- SEC-01：dev_local 仅允许回环来源，拒绝远程请求；
- SEC-02：评测套件路径必须落在仓库 benchmarks/ 内（拒绝绝对路径与上跳）；
- SEC-03：扫描被 max_files 截断时显式标记 truncated 并给出告警；
- SEC-04：ModelGateway.close() 幂等且真正关闭下游适配器；
- SEC-05：登录失败详情不再携带 user_id（不可枚举账号）；
- SEC-06：/healthz/db 与 /healthz/pg 纳入限流，纯 /healthz 保持豁免。
"""

from __future__ import annotations

import pytest
from starlette.requests import Request

from apps.api import main as api_main
from apps.api.routes.eval import _resolve_suite_path
from apps.api.security import get_principal
from core.auth.service import AuthService
from core.config import Settings
from core.errors import AuthInvalidError, AuthRequiredError, KnowledgeNotFoundError
from core.models.gateway import ModelGateway
from core.models.router import ModelRoleRouter
from core.scanners.repo_scanner import RepoScanConfig, scan_repository


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "ro_dsn": "mysql://dg_ro:secret_ro@127.0.0.1:3306/dg_lab",
        "rw_dsn": "mysql://dg_rw:secret_rw@127.0.0.1:3306/dg_lab",
        "auth_mode": "dev_local",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def _request(host: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "scheme": "http",
            "client": (host, 50000),
        }
    )


def _stub_service(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        AuthService,
        "dev_principal",
        lambda self: (_ for _ in ()).throw(AssertionError("不应进入 dev_principal")),
    )


# ---- SEC-01 -----------------------------------------------------------------
def test_dev_local_allows_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.security.models import AuthMethod, Principal
    from core.security.roles import Role

    expected = Principal(
        user_id="user_local",
        tenant_id="tenant_local",
        roles=(Role.ADMINISTRATOR,),
        auth_method=AuthMethod.DEV_LOCAL,
    )
    monkeypatch.setattr(AuthService, "dev_principal", lambda self: expected)
    result = get_principal(_request("127.0.0.1"), object(), _settings())  # type: ignore[arg-type]
    assert result is expected


@pytest.mark.parametrize("host", ["10.1.2.3", "192.168.1.9", "203.0.113.7"])
def test_dev_local_rejects_remote(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    _stub_service(monkeypatch)
    with pytest.raises(AuthRequiredError):
        get_principal(_request(host), object(), _settings())  # type: ignore[arg-type]


def test_dev_local_remote_can_be_explicitly_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.security.models import AuthMethod, Principal
    from core.security.roles import Role

    expected = Principal(
        user_id="user_local",
        tenant_id="tenant_local",
        roles=(Role.VIEWER,),
        auth_method=AuthMethod.DEV_LOCAL,
    )
    monkeypatch.setattr(AuthService, "dev_principal", lambda self: expected)
    settings = _settings(dev_local_allow_remote=True)
    assert get_principal(_request("10.1.2.3"), object(), settings) is expected  # type: ignore[arg-type]


# ---- SEC-02 -----------------------------------------------------------------
@pytest.mark.parametrize(
    "raw",
    ["C:/Windows/win.ini", "../../etc/passwd", "benchmarks/../.env", "docs/w12/openapi.json"],
)
def test_eval_suite_path_rejects_outside_benchmarks(raw: str) -> None:
    with pytest.raises(KnowledgeNotFoundError):
        _resolve_suite_path(raw)


def test_eval_suite_path_accepts_repo_benchmark() -> None:
    resolved = _resolve_suite_path("benchmarks/w10/suite-v2.json")
    assert resolved.is_file()
    assert "benchmarks" in resolved.as_posix()


# ---- SEC-03 -----------------------------------------------------------------
def test_scan_reports_truncation(tmp_path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("y = 2\n", encoding="utf-8")
    result = scan_repository(RepoScanConfig(repo_root=tmp_path, max_files=1))
    assert result.inventory.truncated is True
    assert any("覆盖不完整" in item for item in result.inventory.warnings)
    assert result.to_summary()["coverage_incomplete"] is True


# ---- SEC-04 -----------------------------------------------------------------
def test_gateway_close_is_idempotent_and_closes_adapter() -> None:
    class _Adapter:
        provider = "fake"
        adapter_version = "v1"
        model_name = "fake-model"

        def __init__(self) -> None:
            self.closed = 0

        def complete(self, request):  # pragma: no cover - 协议占位
            raise NotImplementedError

        def close(self) -> None:
            self.closed += 1

    adapter = _Adapter()
    gateway = ModelGateway(ModelRoleRouter(adapter))
    gateway.close()
    gateway.close()
    assert adapter.closed == 1


# ---- SEC-05 -----------------------------------------------------------------
def test_login_failure_does_not_leak_user_id(monkeypatch: pytest.MonkeyPatch) -> None:
    service = AuthService(object(), _settings())  # type: ignore[arg-type]
    row = {
        "user_id": "user_042",
        "status": "ACTIVE",
        "password_hash": "scrypt$16384$8$1$AAAA$BBBB",
        "display_name": "nobody",
    }
    monkeypatch.setattr(service._repository, "get_user", lambda name: row)
    with pytest.raises(AuthInvalidError) as excinfo:
        service.login("anyone", "wrong-password")
    assert "user_id" not in (excinfo.value.details or {})


# ---- SEC-06 -----------------------------------------------------------------
def test_health_probes_are_rate_limited() -> None:
    assert api_main._is_rate_limited_path("/healthz/db") is True
    assert api_main._is_rate_limited_path("/healthz/pg") is True
    assert api_main._is_rate_limited_path("/healthz") is False
