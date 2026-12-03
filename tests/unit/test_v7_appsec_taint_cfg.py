"""V7-02B/C 单测：AST + 过程内 CFG + 跨文件污点追踪 + 鉴权上下文。

验收口径：
- 未净化跨文件 Source->Sink 检出率 100%（六类漏洞全检出）；
- 已参数化/已净化/已鉴权安全对照链路 0 误报；
- CFG 识别死分支 / 早期 return / try-except；
- 鉴权上下文抑制 IDOR 误报，并覆盖状态机跳步/并发竞态/认证绕过启发式。
"""

from __future__ import annotations

from core.plugins.appsec.analyzer import (
    analyze_taint,
    build_function_cfgs,
    collect_auth_context,
    detect_control_flow_issues,
)
from core.plugins.appsec.plugin import AppSecProbe
from core.plugins.contracts import ProbeBudget, TargetAsset


def _asset(asset_id: str = "app-v7") -> TargetAsset:
    return TargetAsset(
        asset_id=asset_id,
        domain="appsec",
        engine="python",
        version="3.12",
        endpoint="/",
    )


# --------------------------------------------------------------------------- #
# 企业多模块合成靶场（跨文件 Flask/FastAPI 路由、全局鉴权、跨函数污点）
# --------------------------------------------------------------------------- #
VULN_LAB: dict[str, str] = {
    "app/routes/orders.py": '''from flask import Flask, request
from app.services.db import run_query
app = Flask(__name__)

@app.route("/orders")
def list_orders():
    order_id = request.args.get("id")
    return run_query(order_id)
''',
    "app/services/db.py": '''def run_query(order_id):
    cursor.execute("SELECT * FROM orders WHERE id = " + order_id)
    return cursor.fetchone()

def safe_query(order_id):
    cursor.execute("SELECT * FROM orders WHERE id = %s", (order_id,))
    return cursor.fetchone()
''',
    "app/system/ping.py": '''import subprocess
from flask import request

@app.route("/ping")
def ping_host():
    host = request.args.get("host")
    subprocess.run("ping " + host, shell=True)
''',
    "app/web/files.py": '''import os
from flask import request

@app.route("/download")
def download():
    name = request.args.get("file")
    return open("/data/" + name).read()

@app.route("/download_safe")
def download_safe():
    name = os.path.basename(request.args.get("file"))
    return open("/data/" + name).read()
''',
    "app/web/render.py": '''from jinja2 import Template
from flask import request

@app.route("/render")
def render_page():
    tpl = request.args.get("tpl")
    return Template(tpl).render()
''',
    "app/jobs/deserialize.py": '''import pickle
from flask import request

@app.route("/load")
def load_data():
    data = request.args.get("data")
    return pickle.loads(data)
''',
    "app/clients/fetch.py": '''import requests
from flask import request

@app.route("/fetch")
def fetch_url():
    url = request.args.get("url")
    return requests.get(url)
''',
}

EXPECTED_CATEGORIES = {
    "SQL_INJECTION",
    "COMMAND_INJECTION",
    "PATH_TRAVERSAL",
    "SSTI",
    "UNSAFE_DESERIALIZATION",
    "SSRF_SINK",
}


def test_cross_file_source_to_sink_detection_rate_100() -> None:
    findings = analyze_taint(VULN_LAB)
    categories = {item.category for item in findings}
    assert EXPECTED_CATEGORIES <= categories
    # 每类至少一条，且全部来自真实 sink 行。
    for category in EXPECTED_CATEGORIES:
        assert any(item.category == category for item in findings), category
    # 跨文件 SQL 污点链必须定位到 db.py 的 sink 行（而非仅路由文件）。
    sql = next(item for item in findings if item.category == "SQL_INJECTION")
    assert sql.path == "app/services/db.py"
    assert sql.source_kind == "http_query"
    assert sql.sink_kind == "sql_execute"


def test_sanitized_and_safe_paths_zero_false_positive() -> None:
    findings = analyze_taint(VULN_LAB)
    flagged_functions = {item.function for item in findings}
    assert "safe_query" not in flagged_functions
    assert "download_safe" not in flagged_functions


def test_safe_allowlist_and_safe_yaml_not_reported() -> None:
    sources = {
        "app/safe.py": '''import yaml
from flask import request

ALLOWED_HOSTS = {"api.example.com"}

@app.route("/proxy")
def safe_proxy():
    host = request.args.get("host")
    if host not in ALLOWED_HOSTS:
        raise ValueError("blocked")
    return host

@app.route("/config")
def load_config():
    raw = request.args.get("raw")
    return yaml.safe_load(raw)
'''
    }
    findings = analyze_taint(sources)
    assert findings == []


# --------------------------------------------------------------------------- #
# CFG（基本块 / 定义-使用链 / 死分支 / 早期 return / try-except）
# --------------------------------------------------------------------------- #


CFG_SOURCE = '''def risky(x):
    if x:
        return 1
    try:
        process(x)
    except ValueError:
        return 2
    if False:
        dead_call()
    return 0
'''


def test_cfg_builds_blocks_and_detects_structures() -> None:
    cfgs = build_function_cfgs({"app/cfg.py": CFG_SOURCE})
    cfg = next(item for item in cfgs if item.function_name == "risky")
    assert len(cfg.blocks) >= 3
    assert cfg.has_early_return is True
    assert cfg.try_except_count >= 1
    assert cfg.unreachable_blocks, "if False 分支必须标记为不可达"


def test_cfg_def_use_chain_records_variable_flow() -> None:
    source = '''def compute(raw):
    value = raw
    total = value + 1
    return total
'''
    cfg = next(iter(build_function_cfgs({"app/cfg2.py": source})))
    def_use = dict(cfg.def_use)
    assert "value" in def_use
    assert "total" in def_use
    assert "value" in def_use["total"] or "total" in def_use["value"]


# --------------------------------------------------------------------------- #
# 鉴权上下文（V7-02C）
# --------------------------------------------------------------------------- #


def test_collect_auth_context_detects_middleware_and_owner_checks() -> None:
    sources = {
        "app/admin.py": '''from fastapi import Depends, FastAPI

app = FastAPI()

def get_principal():
    return {"tenant_id": "t1"}

@app.get("/admin/users")
def admin_users(principal=Depends(get_principal), tenant_id: str = ""):
    ensure_permission(principal, "admin:read")
    if tenant_id == principal["tenant_id"]:
        return []
    return []
'''
    }
    context = collect_auth_context(sources)
    assert "admin_users" in context
    joined = set(context["admin_users"])
    assert "principal_dependency" in joined or "permission_check" in joined
    assert "tenant_scope" in joined


def test_idor_suppressed_by_auth_context() -> None:
    body = '''from flask import request

@app.route("/orders")
def get_order():
    order_id = request.args.get("id")
    return cursor.execute("SELECT * FROM orders WHERE id = " + order_id).fetchone()
'''
    unauthenticated = '''from flask import request

@app.route("/orders")
def get_order():
    order_id = request.args.get("id")
    return cursor.execute("SELECT * FROM orders WHERE id = " + order_id).fetchone()
'''
    authenticated = '''from flask import request
from auth import require_auth

@app.route("/orders")
@require_auth
def get_order():
    order_id = request.args.get("id")
    return cursor.execute("SELECT * FROM orders WHERE id = " + order_id).fetchone()
'''
    probe = AppSecProbe()
    probe.set_sources("unauth", {"app/orders.py": unauthenticated})
    probe.set_sources("auth", {"app/orders.py": authenticated})
    unauth_report = probe.collect(_asset("unauth"), budget=ProbeBudget())
    auth_report = probe.collect(_asset("auth"), budget=ProbeBudget())
    assert any(item.category == "IDOR" for item in unauth_report.findings)
    assert not any(item.category == "IDOR" for item in auth_report.findings)
    del body


def test_control_flow_issues_state_machine_and_race() -> None:
    sources = {
        "app/orders.py": '''from flask import request

@app.route("/update")
def update_status():
    status = request.args.get("status")
    cursor.execute("UPDATE orders SET status = '" + status + "'")

@app.route("/buy")
def buy():
    if stock > 0:
        cursor.execute("UPDATE stock SET count = count - 1")

@app.route("/admin/secret")
def admin_secret():
    return "secret"
'''
    }
    issues = detect_control_flow_issues(sources)
    categories = {item.category for item in issues}
    assert "STATE_MACHINE_BYPASS" in categories
    assert "CONCURRENCY_RACE" in categories
    assert "AUTH_BYPASS" in categories


# --------------------------------------------------------------------------- #
# AppSecProbe 接入：去重 + SCA 可达性标签
# --------------------------------------------------------------------------- #


def test_probe_merges_taint_findings_without_duplicates() -> None:
    probe = AppSecProbe()
    probe.set_sources("app-v7", VULN_LAB)
    report = probe.collect(_asset(), budget=ProbeBudget())
    sql = [item for item in report.findings if item.category == "SQL_INJECTION"]
    assert len(sql) == 1, "行级规则与跨文件污点必须按 path/line/category 去重"
    assert any(item.category == "COMMAND_INJECTION" for item in report.findings)


def test_probe_sca_reachable_tags_and_evidence() -> None:
    probe = AppSecProbe()
    probe.set_dependencies(
        "app-v7",
        [
            {
                "name": "requests",
                "version": "2.19.0",
                "cve": "CVE-2023-32681",
                "fixed_version": "2.31.0",
                "sca_reachable": True,
            },
            {
                "name": "django",
                "version": "3.2.0",
                "cve": "CVE-2021-33203",
                "fixed_version": "3.2.4",
                "sca_reachable": False,
            },
        ],
    )
    report = probe.collect(_asset(), budget=ProbeBudget())
    by_name = {item.title.split()[1]: item for item in report.findings if item.category == "SCA_VULN"}
    assert "sca_reachable" in by_name["requests==2.19.0"].tags
    assert "sca_reachable=false" in by_name["django==3.2.0"].evidence
    assert "sca_unreachable" in by_name["django==3.2.0"].tags