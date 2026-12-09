-- 021：蜂群 Wave 1 加固（预算/成本/回放深度所需的增量列）。
-- 约束：
-- - 只做增量 DDL，不新增表、不改变既有列语义；
-- - 运行账号 dg_ctl 对这些表已有表级 UPDATE 授权（swarm_events 仍为仅追加），
--   因此本迁移不新增任何 GRANT，也不授予 DELETE/DDL；
-- - cost 列继续允许 NULL，配合 cost_available 表达"未配置单价不估算"（INV-06）。

ALTER TABLE dg_system.swarm_runs
    ADD COLUMN tool_calls_used INT NOT NULL DEFAULT 0 AFTER tokens_used;

ALTER TABLE dg_system.swarm_agents
    ADD COLUMN tool_calls_used INT NOT NULL DEFAULT 0 AFTER tokens_used;

ALTER TABLE dg_system.swarm_tasks
    ADD COLUMN retry_after DATETIME(6) NULL,
    ADD COLUMN dlq_reason VARCHAR(128) NULL,
    ADD COLUMN compensation_approval_id VARCHAR(64) NULL,
    ADD KEY idx_swarm_tasks_retry (status, retry_after);

ALTER TABLE dg_system.swarm_events
    MODIFY COLUMN seq BIGINT NOT NULL;
