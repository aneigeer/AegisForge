"""V7-02A 单测：仓库攻击面测绘（ThreatModelManifest）与 CycloneDX 1.5 SBOM。"""

from __future__ import annotations

import json
from pathlib import Path

from core.scanners.attack_surface import (
    build_cyclonedx_sbom,
    build_threat_model,
    evaluate_sca_reachability,
    is_test_path,
    load_advisory_db,
)
from core.scanners.repo_scanner import RepoScanConfig, scan_repository

FASTAPI_APP = '''from fastapi import FastAPI, UploadFile
app = FastAPI()

@app.get("/orders")
def list_orders(q: str = ""):
    return {"q": q}

@app.post("/upload")
def upload(file: UploadFile):
    return {"ok": True}
'''

FLASK_APP = '''from flask import Flask, request
app = Flask(__name__)

@app.route("/items/<int:item_id>", methods=["GET", "POST"])
def item_detail(item_id):
    return request.args.get("x", "")
'''

DJANGO_URLS = '''from django.urls import path
from . import views

urlpatterns = [
    path("orders/", views.order_list),
    path("health/", views.healthcheck),
]
'''


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_threat_model_extracts_fastapi_and_flask_routes() -> None:
    sources = {
        "app/main.py": FASTAPI_APP,
        "app/flask_app.py": FLASK_APP,
    }
    manifest = build_threat_model("asset-1", sources)
    routes = [entry for entry in manifest.entry_points if entry.kind == "http_route"]
    paths = {entry.name for entry in routes}
    assert "/orders" in paths
    assert "/upload" in paths
    assert "/items/<int:item_id>" in paths
    assert any(entry.kind == "file_upload" for entry in manifest.entry_points)


def test_threat_model_extracts_django_routes() -> None:
    manifest = build_threat_model("asset-1", {"app/urls.py": DJANGO_URLS})
    django_routes = [
        entry for entry in manifest.entry_points if entry.framework == "django"
    ]
    assert {entry.name for entry in django_routes} == {"orders/", "health/"}


def test_threat_model_extracts_mq_cron_rpc() -> None:
    source = '''from my_mq import consumer

@consumer("orders")
def handle_order(message):
    pass

@scheduled(cron="0 * * * *")
def hourly_cleanup():
    pass

@rpc.method
def get_profile():
    pass
'''
    manifest = build_threat_model("asset-1", {"app/jobs.py": source})
    kinds = {entry.kind for entry in manifest.entry_points}
    assert {"mq_consumer", "scheduled_job", "rpc"} <= kinds


def test_threat_model_identifies_test_files_and_dead_code() -> None:
    sources = {
        "app/service.py": '''def used_function():
    return 1


def dead_function():
    return 2


def main():
    return used_function()
''',
        "tests/test_service.py": "def test_x():\n    assert True\n",
        "app/test_helpers.py": "def test_y():\n    assert True\n",
    }
    manifest = build_threat_model("asset-1", sources)
    assert "tests/test_service.py" in manifest.test_files
    assert "app/test_helpers.py" in manifest.test_files
    assert any("dead_function" in item for item in manifest.dead_code)
    assert not any("used_function" in item for item in manifest.dead_code)


def test_is_test_path_covers_repo_conventions() -> None:
    """HOTFIX-02：测试路径判定与威胁模型共用同一口径。"""
    assert is_test_path("tests/test_orders.py")
    assert is_test_path("app/tests/helpers.py")
    assert is_test_path("pkg/orders_test.py")
    assert is_test_path("web/orders.spec.ts")
    assert not is_test_path("app/orders.py")
    assert not is_test_path("core/scanners/attack_surface.py")


def test_threat_model_parses_dockerfile_exposures() -> None:
    dockerfile = """FROM python:3.12-slim
EXPOSE 8000 8443
USER appuser
"""
    privileged = """FROM ubuntu:22.04
EXPOSE 22
"""
    manifest = build_threat_model(
        "asset-1",
        {},
        dockerfiles={"Dockerfile": dockerfile, "Dockerfile.legacy": privileged},
    )
    exposures = {item["path"]: item for item in manifest.docker_exposures}
    assert exposures["Dockerfile"]["exposed_ports"] == ["8000", "8443"]
    assert exposures["Dockerfile"]["runs_as_root"] is False
    assert exposures["Dockerfile.legacy"]["runs_as_root"] is True


def test_cyclonedx_sbom_is_valid_1_5() -> None:
    deps = [
        {"name": "requests", "version": "2.19.0", "source": "requirements.txt",
         "cve": "CVE-2023-32681", "fixed_version": "2.31.0", "sca_reachable": True},
        {"name": "lodash", "version": "4.17.15", "source": "package.json:dependencies",
         "cve": "CVE-2020-8203", "fixed_version": "4.17.19", "sca_reachable": False},
    ]
    sbom = build_cyclonedx_sbom("asset-1", deps)
    assert sbom["bomFormat"] == "CycloneDX"
    assert sbom["specVersion"] == "1.5"
    assert sbom["version"] == 1
    assert sbom["serialNumber"].startswith("urn:uuid:")
    assert sbom["metadata"]["component"]["name"] == "asset-1"
    assert len(sbom["components"]) == 2
    assert sbom["components"][0]["purl"].startswith("pkg:pypi/requests@")
    assert sbom["components"][1]["purl"].startswith("pkg:npm/lodash@")
    assert {item["id"] for item in sbom["vulnerabilities"]} == {
        "CVE-2023-32681",
        "CVE-2020-8203",
    }


def test_sbom_distinguishes_reachable_and_unreachable() -> None:
    sources = {"app/main.py": "import requests\n\nrequests.get('https://example.com')\n"}
    deps = evaluate_sca_reachability(
        [
            {"name": "requests", "version": "2.19.0", "source": "requirements.txt"},
            {"name": "django", "version": "3.2.0", "source": "requirements.txt"},
        ],
        sources,
    )
    assert deps[0]["sca_reachable"] is True
    assert deps[1]["sca_reachable"] is False
    sbom = build_cyclonedx_sbom("asset-1", deps)
    props = {
        component["name"]: {
            item["name"]: item["value"] for item in component["properties"]
        }
        for component in sbom["components"]
    }
    assert props["requests"]["sca_reachable"] == "true"
    assert props["django"]["sca_reachable"] == "false"


def test_advisory_db_loads_external_index(tmp_path: Path, monkeypatch) -> None:
    index_file = tmp_path / "advisories.json"
    index_file.write_text(
        json.dumps(
            {
                "advisories": [
                    {
                        "package": "flask",
                        "version": "2.0.0",
                        "cve": "CVE-2023-30861",
                        "fixed_version": "2.3.2",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DG_ADVISORY_DB_PATH", str(index_file))
    index, warnings = load_advisory_db(seed={})
    assert index["flask"]["2.0.0"] == ("CVE-2023-30861", "2.3.2")
    assert any("已加载" in warning for warning in warnings)


def test_advisory_db_missing_file_falls_back_with_warning(tmp_path: Path) -> None:
    index, warnings = load_advisory_db(tmp_path / "missing.json", seed={"requests": {"2.19.0": ("CVE-2023-32681", "2.31.0")}})
    assert index["requests"]["2.19.0"][0] == "CVE-2023-32681"
    assert warnings and "不存在" in warnings[0]


def test_scan_repository_returns_threat_model_and_sbom(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root / "app" / "main.py", FASTAPI_APP)
    _write(root / "requirements.txt", "requests==2.19.0\n")
    _write(
        root / "Dockerfile",
        "FROM python:3.12\nEXPOSE 8000\nUSER app\n",
    )
    result = scan_repository(RepoScanConfig(repo_root=root))
    assert result.threat_model is not None
    assert any(entry.name == "/orders" for entry in result.threat_model.entry_points)
    assert result.sbom is not None
    assert result.sbom["specVersion"] == "1.5"
    summary = result.to_summary()
    assert summary["threat_model"]["entry_point_count"] >= 2
    assert summary["sbom"]["component_count"] == 1
    sca = next(item for item in result.findings if item.category == "SCA_VULN")
    assert "sca_unreachable" in sca.tags  # 源码未 import requests
    assert "sca_reachable=false" in sca.evidence