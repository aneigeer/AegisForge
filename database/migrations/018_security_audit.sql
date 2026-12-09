-- 018：安全审计事件（认证、账号、权限、配置、审计读取）。
-- 与 task_events 分离：安全事件没有 task_id，不能复用按 task 的哈希链。
-- 链式约束：previous_hash 唯一 => 同一前驱只能有一个后继，天然阻止并发叉链；
-- 运行账号只需要 SELECT + INSERT（不授予 UPDATE/DELETE），事件只追加。

CREATE TABLE IF NOT EXISTS dg_system.security_events (
    seq            BIGINT NOT NULL,
    event_id       VARCHAR(64) PRIMARY KEY,
    tenant_id      VARCHAR(64) NULL,
    actor_user_id  VARCHAR(64) NULL,
    event_type     VARCHAR(64) NOT NULL,
    result         VARCHAR(16) NOT NULL,
    source_ip      VARCHAR(64) NULL,
    user_agent     VARCHAR(255) NULL,
    details_json   JSON NULL,
    created_at     DATETIME(6) NOT NULL,
    previous_hash  CHAR(64) NOT NULL,
    event_hash     CHAR(64) NOT NULL,
    UNIQUE KEY uq_security_events_seq (seq),
    UNIQUE KEY uq_security_events_previous (previous_hash),
    KEY idx_security_events_created (created_at),
    KEY idx_security_events_type (event_type, created_at),
    KEY idx_security_events_actor (actor_user_id, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
