-- 020 回滚：逆序删除蜂群表与 tasks 关联列。
-- 仅由 DG_ADMIN_DSN / DG_MIGRATE_DSN 人工执行；运行时账号 dg_ctl 无 DROP 权限。
-- 注意：回滚会删除所有蜂群运行/事件/审批关联索引，执行前必须停写并备份。

DROP TABLE IF EXISTS dg_system.swarm_metrics_daily;
DROP TABLE IF EXISTS dg_system.swarm_tenant_quotas;
DROP TABLE IF EXISTS dg_system.swarm_scheduler_leases;
DROP TABLE IF EXISTS dg_system.swarm_resident_status;
DROP TABLE IF EXISTS dg_system.swarm_interventions;
DROP TABLE IF EXISTS dg_system.swarm_events;
DROP TABLE IF EXISTS dg_system.swarm_blackboard;
DROP TABLE IF EXISTS dg_system.swarm_messages;
DROP TABLE IF EXISTS dg_system.swarm_edges;
DROP TABLE IF EXISTS dg_system.swarm_leases;
DROP TABLE IF EXISTS dg_system.swarm_agents;
DROP TABLE IF EXISTS dg_system.swarm_tasks;
DROP TABLE IF EXISTS dg_system.swarm_runs;
DROP TABLE IF EXISTS dg_system.swarm_missions;

ALTER TABLE dg_system.tasks
    DROP KEY idx_tasks_swarm,
    DROP COLUMN swarm_agent_id,
    DROP COLUMN swarm_run_id;
