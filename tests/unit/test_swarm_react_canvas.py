"""G09：React Flow 画布挂载与 CSP。

验证构建产物可访问、脚本来源仍限同源、仅为节点定位放宽 inline style。
"""

from __future__ import annotations

import re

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


def test_react_canvas_bundle_wires_sse_edges_and_cookie_auth() -> None:
    client = TestClient(create_app())
    html = client.get("/swarm-next/").text
    match = re.search(r'src="(/swarm-next/assets/[^"]+\.js)"', html)
    assert match is not None, f"未找到 Vite 构建脚本引用: {html}"
    bundle = client.get(match.group(1))
    assert bundle.status_code == 200
    text = bundle.text
    assert "from_agent_id" in text
    assert "depends_on_json" in text
    assert "/stream" in text
    assert "/v1/auth/login" in text
    assert "/billing" in text
    assert "/reports/monthly" in text
    assert "/v1/secops/plugins" in text
    assert "localStorage" not in text
