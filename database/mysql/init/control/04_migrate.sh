#!/bin/bash
# 控制库初始化：先按序应用 002–019 迁移，再由 05_roles.sh 授予运行时权限。
#
# 为什么需要：00_roles.sh 里有大量**表级** GRANT，MySQL 要求表已存在；
# 原编排只挂载 001，表级 GRANT 会在 tenants/users/auth_sessions 处失败并中止。
# 本脚本把迁移目录挂到 /migrations（只读），逐支执行并写入 schema_migrations，
# 保证后续 scripts/migrate.py 不会重复执行已应用的迁移。
set -euo pipefail

: "${MYSQL_ROOT_PASSWORD:?MYSQL_ROOT_PASSWORD is required}"

run_sql() {
    mysql --protocol=socket -uroot -p"${MYSQL_ROOT_PASSWORD}" \
        --default-character-set=utf8mb4 "$@"
}

run_sql -e "CREATE TABLE IF NOT EXISTS dg_system.schema_migrations (
    version VARCHAR(128) PRIMARY KEY,
    applied_at DATETIME(6) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"

# 001 已由 docker-entrypoint 的 02_harness_core.sql 执行。
run_sql -e "INSERT IGNORE INTO dg_system.schema_migrations (version, applied_at)
    VALUES ('001_harness_core', UTC_TIMESTAMP(6))"

for file in /migrations/*.sql; do
    name="$(basename "${file}")"
    case "${name}" in
        001_*) continue ;;
    esac
    version="${name%.sql}"
    echo "[init] applying ${version}"
    run_sql dg_system < "${file}"
    run_sql -e "INSERT IGNORE INTO dg_system.schema_migrations (version, applied_at)
        VALUES ('${version}', UTC_TIMESTAMP(6))"
done

echo "[init] migrations applied through 020"
