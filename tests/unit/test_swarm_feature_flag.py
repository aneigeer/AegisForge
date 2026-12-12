"""蜂群总开关：DG_SWARM_ENABLED=false 时控制面与画布不注册。

默认开启，保证既有部署行为不变；关闭后 /v1/swarm/* 与 /swarm/ 均不暴露。
测试只检查路由表结构，不依赖 MySQL/Docker。
"""

from __future__ import annotations

from fastapi import FastAPI

from apps.api.main import create_app
from core.config import get_settings


def _reset_settings() -> None:
    get_settings.cache_clear()


def _api_paths(app: FastAPI) -> set[str]:
    return set(app.openapi().get("paths", {}))


def _mount_paths(app: FastAPI) -> set[str]:
    return {
        getattr(route, "path", "")
        for route in app.routes
        if type(route).__name__ == "Mount"
    }


def test_swarm_enabled_by_default(monkeypatch) -> None:
    monkeypatch.setenv("DG_RO_DSN", "mysql://dg_ro:p@127.0.0.1:3306/dg_lab")
    monkeypatch.setenv("DG_RW_DSN", "mysql://dg_rw:p@127.0.0.1:3306/dg_lab")
    _reset_settings()
    try:
        app = create_app()
        assert any(path.startswith("/v1/swarm") for path in _api_paths(app))
        assert "/swarm" in _mount_paths(app)
    finally:
        _reset_settings()


def test_swarm_disabled_hides_api_and_canvas(monkeypatch) -> None:
    monkeypatch.setenv("DG_RO_DSN", "mysql://dg_ro:p@127.0.0.1:3306/dg_lab")
    monkeypatch.setenv("DG_RW_DSN", "mysql://dg_rw:p@127.0.0.1:3306/dg_lab")
    monkeypatch.setenv("DG_SWARM_ENABLED", "false")
    _reset_settings()
    try:
        app = create_app()
        assert not any(path.startswith("/v1/swarm") for path in _api_paths(app))
        assert "/swarm" not in _mount_paths(app)
    finally:
        _reset_settings()
