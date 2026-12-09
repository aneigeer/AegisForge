"""应用数据库迁移（幂等）。

M-10：迁移会执行 CREATE/ALTER/REFERENCES，必须使用**独立迁移账号**，
不能用运行时账号 `dg_ctl`。优先读取 `DG_MIGRATE_DSN`，其次 `DG_ADMIN_DSN`。

用法：
    DG_MIGRATE_DSN=mysql://dg_migrator:******@127.0.0.1:3306/dg_system \
        python scripts/migrate.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.config import Settings  # noqa: E402
from database.migrations import ensure_migrations  # noqa: E402
from database.mysql.connection import MysqlClient  # noqa: E402
from database.mysql.dsn import parse_mysql_dsn  # noqa: E402


def _migration_dsn() -> str:
    for name in ("DG_MIGRATE_DSN", "DG_ADMIN_DSN"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    raise SystemExit(
        "缺少迁移账号：请设置 DG_MIGRATE_DSN（推荐）或 DG_ADMIN_DSN；"
        "运行时账号 dg_ctl 不再拥有 DDL 权限"
    )


def main() -> None:
    settings = Settings()
    parsed = parse_mysql_dsn(_migration_dsn())
    client = MysqlClient(
        parsed,
        database_id="dg_system",
        read_only=False,
        connect_timeout_s=settings.connect_timeout_s,
        statement_timeout_ms=settings.statement_timeout_ms,
    )
    try:
        versions = ensure_migrations(client)
    finally:
        client.close()
    print("migrations applied:", ",".join(versions) if versions else "(none, up to date)")


if __name__ == "__main__":
    main()
