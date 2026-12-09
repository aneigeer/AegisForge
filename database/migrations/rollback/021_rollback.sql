-- 021 回滚：还原 020 定义的列宽度并删除 021 新增列。
-- 仅由 DG_ADMIN_DSN / DG_MIGRATE_DSN 人工执行；运行时账号 dg_ctl 无 ALTER/DROP 权限。
-- 注意：回滚前必须确认 swarm_events 中不存在 seq > 2147483647 的记录，否则宽度还原会失败。

ALTER TABLE dg_system.swarm_events
    MODIFY COLUMN seq INT NOT NULL;

ALTER TABLE dg_system.swarm_tasks
    DROP KEY idx_swarm_tasks_retry,
    DROP COLUMN compensation_approval_id,
    DROP COLUMN dlq_reason,
    DROP COLUMN retry_after;

ALTER TABLE dg_system.swarm_agents
    DROP COLUMN tool_calls_used;

ALTER TABLE dg_system.swarm_runs
    DROP COLUMN tool_calls_used;
