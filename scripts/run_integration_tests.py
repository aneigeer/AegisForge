"""隔离集成测试环境引导（P2-02）。

用法（Docker Desktop / Docker Engine 可用时）：
    .venv/Scripts/python.exe scripts/run_integration_tests.py --check
    .venv/Scripts/python.exe scripts/run_integration_tests.py
    .venv/Scripts/python.exe scripts/run_integration_tests.py --keep   # 保留容器排障

行为：
- 使用 `docker-compose.yml` + `docker-compose.integration-test.yml` 组合与独立
  project name/端口/卷，只启动 control_db / mysql_lab / pg_lab 三个测试服务；
- 测试账号/密码均为一次性测试值，不读取、也不改写生产 `.env`；
- 启动后设置 DG_* DSN 环境变量，串行执行 `pytest tests/integration`；
- 结束（含异常）默认 `down -v` 清理测试卷，便于干净复跑。

环境不可用时输出 `NOT_VERIFIED`，默认退出 0（本地引导不误报失败）；`--strict`
时退出 2，供发布门禁显式拦截。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILES = (
    "docker-compose.yml",
    "docker-compose.integration-test.yml",
)
PROJECT_NAME = "dbguardian-integration-test"
TEST_SERVICES = ("control_db", "mysql_lab", "pg_lab")

TEST_ENV: dict[str, str] = {
    "DG_CONTROL_PORT": "13308",
    "DG_MYSQL_PORT": "13307",
    "DG_PG_PORT": "15432",
    "DG_CONTROL_ROOT_PASSWORD": "it_control_root",
    "DG_CONTROL_PASSWORD": "it_control",
    "DG_MYSQL_ROOT_PASSWORD": "it_mysql_root",
    "DG_RO_PASSWORD": "it_ro",
    "DG_RW_PASSWORD": "it_rw",
    "DG_PG_RO_PASSWORD": "it_pg_ro",
    "DG_PG_RW_PASSWORD": "it_pg_rw",
    "DG_GATEWAY_SIGNING_KEY": "integration_test_signing_key_0123456789",
    "DG_WORM_ROOT_USER": "it_minio_root",
    "DG_WORM_ROOT_PASSWORD": "it_minio_root_password",
    "DG_WORM_APP_ACCESS_KEY": "it_minio_app",
    "DG_WORM_APP_SECRET_KEY": "it_minio_app_password",
    "DG_REDIS_PASSWORD": "it_redis_password",
    "DG_CONTROL_DSN": (
        "mysql://dg_ctl:it_control@127.0.0.1:13308/dg_system?charset=utf8mb4"
    ),
    "DG_RO_DSN": (
        "mysql://dg_ro:it_ro@127.0.0.1:13307/dg_lab?charset=utf8mb4"
    ),
    "DG_RW_DSN": (
        "mysql://dg_rw:it_rw@127.0.0.1:13307/dg_lab?charset=utf8mb4"
    ),
    "DG_ADMIN_DSN": (
        "mysql://root:it_control_root@127.0.0.1:13308/mysql?charset=utf8mb4"
    ),
    "DG_PG_RO_DSN": (
        "postgresql://dg_ro_pg:it_pg_ro@127.0.0.1:15432/dg_lab_pg?sslmode=disable"
    ),
    "DG_PG_RW_DSN": (
        "postgresql://dg_rw_pg:it_pg_rw@127.0.0.1:15432/dg_lab_pg?sslmode=disable"
    ),
    "DG_DATABASE_ID": "it_mysql_01",
    "DG_DEFAULT_ENVIRONMENT_ID": "env_mysql_local",
    "DG_RECOVER_ON_STARTUP": "false",
}


def _compose(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    command = ["docker", "compose"]
    for name in COMPOSE_FILES:
        command.extend(["-f", str(ROOT / name)])
    command.extend(["-p", PROJECT_NAME, *args])
    return subprocess.run(
        command,
        cwd=str(ROOT),
        env=env,
        text=True,
        capture_output=True,
    )


def _docker_ready() -> tuple[bool, str]:
    if shutil.which("docker") is None:
        return False, "docker CLI 未安装"
    try:
        result = subprocess.run(
            ["docker", "info"],
            cwd=str(ROOT),
            text=True,
            capture_output=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"docker info 执行失败：{exc}"
    if result.returncode != 0:
        return False, "docker daemon 不可达"
    return True, "ok"


def _report(ok: bool, reason: str, *, strict: bool, check_only: bool) -> int:
    payload = {
        "status": "OK" if ok else "NOT_VERIFIED",
        "reason": reason,
        "project": PROJECT_NAME,
        "services": list(TEST_SERVICES),
        "check_only": check_only,
    }
    print(json.dumps(payload, ensure_ascii=False))
    if not ok:
        print(
            "NOT_VERIFIED: 隔离集成环境未启动；请先启动 Docker Desktop/Engine "
            "后重跑本脚本。",
            file=sys.stderr,
        )
        return 2 if strict else 0
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="隔离集成测试环境引导")
    parser.add_argument("--check", action="store_true", help="仅检查 Docker 可用性")
    parser.add_argument("--keep", action="store_true", help="结束后保留测试容器/卷")
    parser.add_argument("--strict", action="store_true", help="环境不可用时退出 2")
    args = parser.parse_args(argv)

    ready, reason = _docker_ready()
    if not ready:
        return _report(False, reason, strict=args.strict, check_only=args.check)
    if args.check:
        return _report(True, "docker daemon ready", strict=args.strict, check_only=True)

    env = dict(os.environ)
    env.update(TEST_ENV)
    # 先清理上一次可能残留的测试卷，保证"清理后复跑"。
    _compose(["down", "-v", "--remove-orphans"], env)

    exit_code = 0
    try:
        up = _compose(["up", "-d", "--wait", *TEST_SERVICES], env)
        if up.returncode != 0:
            print(up.stdout, end="")
            print(up.stderr, end="", file=sys.stderr)
            return _report(
                False,
                "docker compose up --wait 失败（需 Compose v2.20+）",
                strict=args.strict,
                check_only=False,
            )
        env["PYTHONUNBUFFERED"] = "1"
        pytest_result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/integration",
                "-o",
                "addopts=",
                "-q",
                "-p",
                "no:cacheprovider",
            ],
            cwd=str(ROOT),
            env=env,
        )
        exit_code = pytest_result.returncode
    finally:
        if not args.keep:
            down = _compose(["down", "-v", "--remove-orphans"], env)
            if down.returncode != 0:
                print(down.stderr, end="", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())