"""V8.2 CI 质量收口契约：工作流结构、双版本矩阵、PG 覆盖、前端 dist 一致性与环境自检分支。

V8.3 追加：frontend-build-check 必须执行前端单测（npm test），根目录 .dockerignore 必须
拦截密钥/虚拟环境/依赖目录且不排除 dist。

全部断言纯只读（yaml.safe_load / tomllib / evaluate 纯函数），不启动 subprocess、
不触碰网络或真实数据库，保证离线自洽且单文件执行耗时远低于 1 秒。
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import yaml

from scripts.check_python_env import evaluate

ROOT = Path(__file__).resolve().parents[2]


def load_ci_workflow() -> dict[str, Any]:
    """纯只读解析 .github/workflows/ci.yml，供各契约断言复用。"""
    return yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return list(job["steps"])


def _run_text(job: dict[str, Any]) -> str:
    return "\n".join(str(step.get("run", "")) for step in _steps(job))


def _setup_python_version(job: dict[str, Any]) -> str:
    for step in _steps(job):
        if str(step.get("uses", "")).startswith("actions/setup-python@"):
            return str(step["with"]["python-version"])
    raise AssertionError("job 缺少 actions/setup-python 步骤")


def test_ci_unit_jobs_cover_distinct_python_versions() -> None:
    """unit-and-config 用 3.13、unit-python-floor 固定 3.12，二者均跑单测与 compose 校验。"""
    jobs = load_ci_workflow()["jobs"]
    main_job = jobs["unit-and-config"]
    floor_job = jobs["unit-python-floor"]
    assert _setup_python_version(floor_job) == "3.12", "下界 job 必须固定 requires-python 下界 3.12"
    main_version = _setup_python_version(main_job)
    assert main_version == "3.13", f"主力单测 job 应使用 3.13 形成双版本覆盖: {main_version}"
    assert main_version != _setup_python_version(floor_job)
    for name, job in (("unit-and-config", main_job), ("unit-python-floor", floor_job)):
        text = _run_text(job)
        assert "pytest tests/unit" in text, f"{name} 必须执行全量单测"
        assert "docker compose config" in text, f"{name} 必须保留 compose 静态校验"


def test_ci_postgres_api_has_mysql_control_database() -> None:
    """PG 工具通过真实 API 调用，需要先初始化 MySQL 控制库。"""
    job = load_ci_workflow()["jobs"]["postgres-integration"]
    assert job["services"]["mysql"]["image"].startswith("mysql:")
    run = _run_text(job)
    assert run.index("python scripts/bootstrap_mysql.py") < run.index("test_adapter_api.py")


def test_ci_postgres_job_covers_pg_adapter_and_health_checks() -> None:
    """postgres-integration 末步须同时覆盖 PG 连接/MCP/适配器注册表/健康检查四类用例。"""
    job = load_ci_workflow()["jobs"]["postgres-integration"]
    run = str(_steps(job)[-1]["run"])
    for expected in (
        "tests/integration/test_pg_connection.py",
        "tests/integration/test_postgres_mcp.py",
        "tests/integration/test_adapter_registry.py",
        "tests/integration/test_api_health.py",
        "-k postgres",
        "-k test_healthz_pg_returns_ok_without_fingerprint",
    ):
        assert expected in run, f"postgres-integration 测试命令缺少: {expected}"


def test_ci_frontend_build_check_guards_dist_sync() -> None:
    """frontend-build-check 须在 Node 22 + npm 缓存下执行 tsc/build 并校验 dist 不漂移。"""
    job = load_ci_workflow()["jobs"]["frontend-build-check"]
    steps = _steps(job)
    node_steps = [s for s in steps if str(s.get("uses", "")).startswith("actions/setup-node@")]
    assert node_steps, "缺少 actions/setup-node 步骤"
    with_ = node_steps[0]["with"]
    assert str(with_["node-version"]) == "22"
    assert with_["cache"] == "npm", "必须启用 npm 依赖缓存缩短 Runner 时间"
    assert with_["cache-dependency-path"] == "apps/web/swarm-react/package-lock.json"
    frontend_steps = [s for s in steps if s.get("working-directory") == "apps/web/swarm-react"]
    frontend_run = "\n".join(str(s.get("run", "")) for s in frontend_steps)
    for expected in ("npm ci", "npx tsc --noEmit", "npm run build"):
        assert expected in frontend_run, f"apps/web/swarm-react 下缺少命令: {expected}"
    assert any(
        "git diff --exit-code apps/web/swarm-react/dist" in str(s.get("run", ""))
        and s.get("working-directory") in (None, ".")
        for s in steps
    ), "必须在仓库根目录校验 dist 与已提交产物一致，不得跳过"


def test_ci_core_minimal_smoke_preserves_zero_deps() -> None:
    """core-minimal-smoke 保留 pip install --no-deps . 零依赖门禁，且核心 dependencies 为空。"""
    job = load_ci_workflow()["jobs"]["core-minimal-smoke"]
    text = _run_text(job)
    assert "pip install --no-deps ." in text, "零核心依赖安装门禁不得移除"
    assert "pip install -e" not in text, "不得放宽为可编辑全量安装"
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["dependencies"] == [], "核心 dependencies 必须保持为空"


def test_check_python_env_evaluate_all_branches() -> None:
    """evaluate 四个版本分支的 status/property_tests 与字段结构必须与契约一致。"""
    cases = [
        ((3, 11, 9), "ERROR", "ok"),
        ((3, 12, 10), "OK", "ok"),
        ((3, 13, 2), "NOTE", "ok"),
        ((3, 14, 7), "WARN", "at_risk"),
    ]
    expected_keys = {"python_version", "recommended", "status", "message", "property_tests"}
    for version, status, property_tests in cases:
        result = evaluate(version)
        assert set(result) == expected_keys, f"字段结构不完整: {result}"
        assert result["python_version"] == ".".join(str(part) for part in version)
        assert result["recommended"] == "3.12"
        assert result["status"] == status, f"{version} 应返回 {status}: {result}"
        assert result["property_tests"] == property_tests
        assert isinstance(result["message"], str) and result["message"]
    note = evaluate((3, 13, 2))
    assert "CI" in str(note["message"]) and "3.12" in str(note["message"]), (
        "3.13 文案须说明 CI 已覆盖 3.13 验证且关键收口仍推荐 3.12"
    )
    warn = evaluate((3, 14, 7))
    assert "3.12" in str(warn["message"]), "3.14+ 提示不得伪造全量安全，须引导回 3.12"


def test_ci_workflow_keeps_minimal_permissions_and_concurrency() -> None:
    """顶层最小权限与同分支并发取消防护不得回退。"""
    data = load_ci_workflow()
    assert data["permissions"] == {"contents": "read"}
    assert data["concurrency"]["cancel-in-progress"] is True
    assert "github.ref" in str(data["concurrency"]["group"])


def test_ci_unit_and_config_keeps_compile_and_secret_scan() -> None:
    """主力单测 job 的 compileall 与 Secret scan 门禁不得被裁剪。"""
    text = _run_text(load_ci_workflow()["jobs"]["unit-and-config"])
    assert "python -m compileall" in text
    assert "Secret scan failed" in text and "PRIVATE KEY" in text


def test_ci_mysql_integration_keeps_host_datadir_mount() -> None:
    """mysql-integration 的 host datadir 挂载与占位口令口径不得回退。"""
    job = load_ci_workflow()["jobs"]["mysql-integration"]
    text = _run_text(job)
    assert "-v /var/lib/mysql:/var/lib/mysql" in text, "host datadir 挂载逻辑不得破坏"
    assert "MYSQL_ROOT_PASSWORD=CHANGE_ME_CI_ROOT" in text, "CI 口令必须使用 CHANGE_ME* 占位"


def test_ci_frontend_runs_npm_test_and_dockerignore_protects_secrets() -> None:
    """frontend-build-check 须执行前端单测；根 .dockerignore 须拦截密钥与依赖但保留 dist。

    两段断言均纯只读：前者解析 ci.yml 的 frontend-build-check 步骤，后者读取根目录
    .dockerignore 的生效行，用于锁定 V8.3 的前端测试门禁与构建上下文边界。
    """
    job = load_ci_workflow()["jobs"]["frontend-build-check"]
    frontend_steps = [
        step
        for step in _steps(job)
        if step.get("working-directory") == "apps/web/swarm-react"
    ]
    assert frontend_steps, "frontend-build-check 缺少 apps/web/swarm-react 工作目录步骤"
    frontend_run = "\n".join(str(step.get("run", "")) for step in frontend_steps)
    for expected in ("npm ci", "npx tsc --noEmit", "npm test", "npm run build"):
        assert expected in frontend_run, f"apps/web/swarm-react 下缺少命令: {expected}"

    dockerignore = ROOT / ".dockerignore"
    assert dockerignore.is_file(), "仓库根目录缺少 .dockerignore"
    raw_lines = [
        line.strip() for line in dockerignore.read_text(encoding="utf-8").splitlines()
    ]
    # 仅统计生效行：跳过空行与注释
    patterns = [line for line in raw_lines if line and not line.startswith("#")]
    normalized = {pattern.rstrip("/") for pattern in patterns}

    for required in (
        ".env",
        ".env.*",
        "!.env.example",
        ".git",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        "runs",
        "项目规划",
        "*.pyc",
        "apps/web/swarm-react/node_modules",
    ):
        assert required in normalized, f".dockerignore 缺少排除项: {required}"

    # dist 供 API 镜像挂载 /swarm-next，不得被任何排除（或重排除）规则命中
    dist_rules = [
        pattern
        for pattern in patterns
        if "swarm-react/dist" in pattern or pattern.rstrip("/") == "dist"
    ]
    assert dist_rules == [], f".dockerignore 不得排除 dist: {dist_rules}"


def test_ci_unifies_python_versions_and_runs_property_tests() -> None:
    """CI 所有 job 的 Python 版本须收敛为 3.12/3.13 双版本，且两个单测 job 均执行 tests/property。"""
    jobs = load_ci_workflow()["jobs"]
    seen_versions: set[str] = set()
    for job_name, job in jobs.items():
        for step in _steps(job):
            if str(step.get("uses", "")).startswith("actions/setup-python@"):
                version = str(step["with"]["python-version"])
                seen_versions.add(version)
                assert version in {"3.12", "3.13"}, (
                    f"{job_name} 使用了未约定的 Python 版本: {version}"
                )
    assert seen_versions == {"3.12", "3.13"}, f"CI Python 版本矩阵漂移: {seen_versions}"

    for job_name in ("unit-and-config", "unit-python-floor"):
        run_text = _run_text(jobs[job_name])
        assert "pytest tests/property" in run_text, (
            f"{job_name} 必须执行 tests/property（双版本覆盖）"
        )


def test_ci_builds_docker_images_and_asserts_dist_and_secret_boundaries() -> None:
    """docker-image-build 须真实构建 API/Worker 镜像并断言 dist 存在、密钥与依赖不入镜像。"""
    job = load_ci_workflow()["jobs"]["docker-image-build"]
    text = _run_text(job)
    for expected in (
        "docker build -f deploy/Dockerfile.api",
        "docker build -f deploy/Dockerfile.worker",
        "/app/apps/web/swarm-react/dist/index.html",
        "test ! -e /app/.env",
        "test ! -d /app/apps/web/swarm-react/node_modules",
    ):
        assert expected in text, f"docker-image-build 缺少断言/命令: {expected}"


def test_ci_postgres_job_expands_pg_only_coverage() -> None:
    """postgres-integration 须覆盖 PG-only 适配器 API 与故障注入用例，且不引入 MySQL-only 用例。"""
    job = load_ci_workflow()["jobs"]["postgres-integration"]
    run = str(_steps(job)[-1]["run"])
    for expected in (
        "tests/integration/test_adapter_api.py -k postgres",
        "tests/integration/test_fault_injection.py -k pg_slow_query",
    ):
        assert expected in run, f"postgres-integration 缺少新增 PG-only 覆盖: {expected}"


def test_ci_frontend_audits_production_dependencies() -> None:
    """frontend-build-check 须对生产依赖执行 npm audit 门禁（开发链告警不阻断）。"""
    job = load_ci_workflow()["jobs"]["frontend-build-check"]
    frontend_steps = [
        step
        for step in _steps(job)
        if step.get("working-directory") == "apps/web/swarm-react"
    ]
    frontend_run = "\n".join(str(step.get("run", "")) for step in frontend_steps)
    assert "npm audit --omit=dev --audit-level=high" in frontend_run, (
        "frontend-build-check 必须对生产依赖执行 npm audit 门禁"
    )