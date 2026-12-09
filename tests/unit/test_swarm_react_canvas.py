"""G09：React Flow 画布挂载与 CSP。

验证构建产物可访问、脚本来源仍限同源、仅为节点定位放宽 inline style。
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from apps.api.main import create_app


def test_react_canvas_is_served() -> None:
    client = TestClient(create_app())
    response = client.get("/swarm-next/")
    assert response.status_code == 200
    assert 'id="root"' in response.text


def test_react_canvas_csp_allows_inline_style_but_not_inline_script() -> None:
    client = TestClient(create_app())
    csp = client.get("/swarm-next/").headers.get("Content-Security-Policy", "")
    assert "script-src 'self'" in csp
    assert "script-src 'self' 'unsafe-inline'" not in csp
    assert "style-src 'self' 'unsafe-inline'" in csp
