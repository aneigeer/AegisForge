#!/bin/bash
# 控制库 dg_system 角色（在 02_harness_core.sql 建表之后执行）。
# 事件/证据表只授予 SELECT + INSERT，保证数据库级只追加。
set -euo pipefail

: "${DG_CONTROL_PASSWORD:?DG_CONTROL_PASSWORD is required}"

mysql --protocol=socket -uroot -p"${MYSQL_ROOT_PASSWORD}" --default-character-set=utf8mb4 <<-EOSQL
CREATE USER IF NOT EXISTS 'dg_ctl'@'%' IDENTIFIED BY '${DG_CONTROL_PASSWORD}';
ALTER USER 'dg_ctl'@'%' IDENTIFIED BY '${DG_CONTROL_PASSWORD}';

REVOKE ALL PRIVILEGES, GRANT OPTION FROM 'dg_ctl'@'%';
GRANT SELECT, INSERT ON dg_system.* TO 'dg_ctl'@'%';
-- M-10：运行时账号不含 DDL；迁移由独立迁移账号执行（见 scripts/migrate.py）。
GRANT UPDATE, DELETE ON dg_system.tasks TO 'dg_ctl'@'%';
GRANT UPDATE, DELETE ON dg_system.task_steps TO 'dg_ctl'@'%';
GRANT UPDATE, DELETE ON dg_system.tool_calls TO 'dg_ctl'@'%';
GRANT UPDATE, DELETE ON dg_system.checkpoints TO 'dg_ctl'@'%';
GRANT UPDATE, DELETE ON dg_system.tenants TO 'dg_ctl'@'%';
GRANT UPDATE, DELETE ON dg_system.users TO 'dg_ctl'@'%';
GRANT UPDATE, DELETE ON dg_system.memberships TO 'dg_ctl'@'%';
GRANT UPDATE, DELETE ON dg_system.environments TO 'dg_ctl'@'%';
GRANT UPDATE, DELETE ON dg_system.auth_sessions TO 'dg_ctl'@'%';
GRANT UPDATE ON dg_system.worker_leases TO 'dg_ctl'@'%';
GRANT UPDATE ON dg_system.approvals TO 'dg_ctl'@'%';
GRANT UPDATE, DELETE ON dg_system.tenant_model_providers TO 'dg_ctl'@'%';
-- 020 蜂群：events/interventions 只追加；状态表仅 UPDATE，无 DELETE。
GRANT UPDATE ON dg_system.swarm_missions TO 'dg_ctl'@'%';
GRANT UPDATE ON dg_system.swarm_runs TO 'dg_ctl'@'%';
GRANT UPDATE ON dg_system.swarm_tasks TO 'dg_ctl'@'%';
GRANT UPDATE ON dg_system.swarm_agents TO 'dg_ctl'@'%';
GRANT UPDATE ON dg_system.swarm_leases TO 'dg_ctl'@'%';
GRANT UPDATE ON dg_system.swarm_edges TO 'dg_ctl'@'%';
GRANT UPDATE (delivered_at, ack_at) ON dg_system.swarm_messages TO 'dg_ctl'@'%';
GRANT UPDATE ON dg_system.swarm_blackboard TO 'dg_ctl'@'%';
GRANT UPDATE ON dg_system.swarm_resident_status TO 'dg_ctl'@'%';
GRANT UPDATE ON dg_system.swarm_scheduler_leases TO 'dg_ctl'@'%';
GRANT UPDATE ON dg_system.swarm_metrics_daily TO 'dg_ctl'@'%';
GRANT UPDATE ON dg_system.swarm_tenant_quotas TO 'dg_ctl'@'%';

FLUSH PRIVILEGES;
EOSQL

echo "[init] MySQL control roles created: dg_ctl (append-only events/evidence)"
