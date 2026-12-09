"""清理集成测试遗留在控制库的测试账号与会话（M-11）。

只处理带明确测试前缀的账号，绝不触碰业务账号：

- `auth_%` / `auth_disabled_%`（W05/W09 认证夹具）
- `mfa_selftest_user`（MFA 冒烟）

默认 dry-run；确认后加 `--apply`。需要 `DG_ADMIN_DSN`（或 `--dsn`）具备
`dg_system.auth_sessions/memberships/users` 的 DELETE 权限。

用法：
    python scripts/cleanup_test_artifacts.py
    python scripts/cleanup_test_artifacts.py --apply
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts._env_helper import load_dotenv  # noqa: E402

from database.mysql.connection import MysqlClient  # noqa: E402
from database.mysql.dsn import parse_mysql_dsn  # noqa: E402

_PREFIXES = ("auth_", "mfa_selftest_")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="清理控制库中的测试账号")
    parser.add_argument("--dsn", default=None, help="管理员 DSN；默认读 DG_ADMIN_DSN")
    parser.add_argument("--apply", action="store_true", help="真正执行删除（默认 dry-run）")
    return parser.parse_args(argv)


def _like_clauses(column: str) -> tuple[str, list[str]]:
    clauses = " OR ".join(f"{column} LIKE %s" for _ in _PREFIXES)
    return clauses, [f"{prefix}%" for prefix in _PREFIXES]


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    load_dotenv(ROOT / ".env")
    dsn = (args.dsn or os.environ.get("DG_ADMIN_DSN", "")).strip()
    if not dsn:
        raise SystemExit("缺少管理员 DSN：设置 DG_ADMIN_DSN 或传 --dsn")

    client = MysqlClient(parse_mysql_dsn(dsn), database_id="dg_admin", read_only=False)
    where, params = _like_clauses("user_id")
    try:
        users = client.fetch_all(
            f"SELECT user_id, status FROM dg_system.users WHERE {where} ORDER BY user_id",
            tuple(params),
        )
        print(f"matched_users={len(users)}")
        for row in users[:20]:
            print(f"  {row['user_id']} ({row['status']})")
        if len(users) > 20:
            print(f"  ... {len(users) - 20} more")
        if not args.apply:
            print("dry-run：未删除。确认后加 --apply。")
            return 0
        if not users:
            return 0
        ids = [str(row["user_id"]) for row in users]
        placeholders = ",".join(["%s"] * len(ids))
        deleted_sessions = client.execute(
            f"DELETE FROM dg_system.auth_sessions WHERE user_id IN ({placeholders})",
            tuple(ids),
        )
        deleted_memberships = client.execute(
            f"DELETE FROM dg_system.memberships WHERE user_id IN ({placeholders})",
            tuple(ids),
        )
        deleted_users = client.execute(
            f"DELETE FROM dg_system.users WHERE user_id IN ({placeholders})",
            tuple(ids),
        )
        print(
            f"deleted sessions={deleted_sessions} memberships={deleted_memberships} "
            f"users={deleted_users}"
        )
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
