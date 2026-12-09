-- 020：蜂群内核（P0）。严格采用 specs/蜂群架构完整规格_v1.1.json 第六节扩展 DDL。
-- 约束：
-- - 所有 swarm 表带 tenant_id，并使用 (tenant_id, ...) 复合外键；
-- - swarm_events 使用按 run_id 连续递增的 seq（0 起步，无 AUTO_INCREMENT）+ previous_event_hash 防叉链；
-- - 运行账号 dg_ctl 仅获得 SELECT/INSERT 与白名单 UPDATE，不授予 DELETE/DDL。
-- - cost 字段允许 NULL，配合 cost_available，未配置单价时不估算（INV-06）。

CREATE TABLE IF NOT EXISTS dg_system.swarm_missions (
  mission_id     VARCHAR(64) PRIMARY KEY,
  tenant_id      VARCHAR(64) NOT NULL,
  name           VARCHAR(128) NOT NULL,
  trigger_json   JSON NOT NULL,
  scope_json     JSON NOT NULL,
  policy_json    JSON NOT NULL,
  status         VARCHAR(16) NOT NULL DEFAULT 'ACTIVE',
  last_run_at    DATETIME(6) NULL,
  next_run_at    DATETIME(6) NULL,
  created_by     VARCHAR(64) NOT NULL,
  created_at     DATETIME(6) NOT NULL,
  updated_at     DATETIME(6) NOT NULL,
  UNIQUE KEY uq_swarm_missions_tenant (tenant_id, mission_id),
  KEY idx_swarm_missions_sched (status, next_run_at),
  KEY idx_swarm_missions_tenant_upd (tenant_id, updated_at),
  CONSTRAINT fk_swarm_missions_tenant FOREIGN KEY (tenant_id) REFERENCES dg_system.tenants(tenant_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dg_system.swarm_runs (
  run_id          VARCHAR(64) PRIMARY KEY,
  mission_id      VARCHAR(64) NOT NULL,
  tenant_id       VARCHAR(64) NOT NULL,
  parent_run_id   VARCHAR(64) NULL,
  correlation_id  VARCHAR(64) NOT NULL,
  dedup_key       VARCHAR(128) NULL,
  trigger_type    VARCHAR(24) NOT NULL,
  trigger_payload JSON NULL,
  status          VARCHAR(32) NOT NULL DEFAULT 'QUEUED',
  state_version   INT NOT NULL DEFAULT 1,
  kill_requested  TINYINT(1) NOT NULL DEFAULT 0,
  root_agent_id   VARCHAR(64) NULL,
  budget_json     JSON NOT NULL,
  tokens_used     INT NOT NULL DEFAULT 0,
  cost_used       DECIMAL(12,4) NULL,
  cost_available  TINYINT(1) NOT NULL DEFAULT 0,
  error_code      VARCHAR(64) NULL,
  error_message   VARCHAR(512) NULL,
  started_at      DATETIME(6) NOT NULL,
  ended_at        DATETIME(6) NULL,
  summary_json    JSON NULL,
  metrics_json    JSON NULL,
  UNIQUE KEY uq_swarm_runs_tenant (tenant_id, run_id),
  KEY idx_swarm_runs_tenant_status (tenant_id, status, started_at),
  KEY idx_swarm_runs_mission (tenant_id, mission_id, started_at),
  KEY idx_swarm_runs_dedup (tenant_id, dedup_key, started_at),
  CONSTRAINT fk_swarm_runs_mission FOREIGN KEY (tenant_id, mission_id) REFERENCES dg_system.swarm_missions(tenant_id, mission_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dg_system.swarm_tasks (
  swarm_task_id   VARCHAR(64) PRIMARY KEY,
  tenant_id       VARCHAR(64) NOT NULL,
  run_id          VARCHAR(64) NOT NULL,
  node_key        VARCHAR(64) NOT NULL,
  role            VARCHAR(32) NOT NULL,
  domain          VARCHAR(32) NULL,
  asset_id        VARCHAR(64) NULL,
  depends_on_json JSON NOT NULL,
  status          VARCHAR(32) NOT NULL DEFAULT 'PENDING',
  attempt         INT NOT NULL DEFAULT 1,
  max_attempts    INT NOT NULL DEFAULT 3,
  active_agent_id VARCHAR(64) NULL,
  linked_task_id  VARCHAR(64) NULL,
  idempotency_key VARCHAR(128) NOT NULL,
  input_json      JSON NULL,
  output_json     JSON NULL,
  error_code      VARCHAR(64) NULL,
  created_at      DATETIME(6) NOT NULL,
  updated_at      DATETIME(6) NOT NULL,
  UNIQUE KEY uq_swarm_tasks_run_node (run_id, node_key),
  UNIQUE KEY uq_swarm_tasks_tenant (tenant_id, swarm_task_id),
  KEY idx_swarm_tasks_sched (tenant_id, run_id, status),
  KEY idx_swarm_tasks_asset (tenant_id, asset_id, status),
  CONSTRAINT fk_swarm_tasks_run FOREIGN KEY (tenant_id, run_id) REFERENCES dg_system.swarm_runs(tenant_id, run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dg_system.swarm_agents (
  agent_id          VARCHAR(64) PRIMARY KEY,
  tenant_id         VARCHAR(64) NOT NULL,
  run_id            VARCHAR(64) NOT NULL,
  role              VARCHAR(32) NOT NULL,
  parent_agent_id   VARCHAR(64) NULL,
  status            VARCHAR(24) NOT NULL DEFAULT 'SPAWNING',
  current_task_id   VARCHAR(64) NULL,
  capabilities_json JSON NOT NULL,
  model_json        JSON NOT NULL,
  tokens_used       INT NOT NULL DEFAULT 0,
  cost_used         DECIMAL(12,4) NULL,
  spawned_by        VARCHAR(64) NOT NULL,
  created_at        DATETIME(6) NOT NULL,
  ended_at          DATETIME(6) NULL,
  UNIQUE KEY uq_swarm_agents_tenant (tenant_id, agent_id),
  KEY idx_swarm_agents_run_status (tenant_id, run_id, status),
  KEY idx_swarm_agents_parent (parent_agent_id),
  CONSTRAINT fk_swarm_agents_run FOREIGN KEY (tenant_id, run_id) REFERENCES dg_system.swarm_runs(tenant_id, run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dg_system.swarm_leases (
  lease_id             VARCHAR(64) PRIMARY KEY,
  tenant_id            VARCHAR(64) NOT NULL,
  run_id               VARCHAR(64) NOT NULL,
  swarm_task_id        VARCHAR(64) NOT NULL,
  agent_id             VARCHAR(64) NOT NULL,
  worker_id            VARCHAR(128) NOT NULL,
  fencing_token        BIGINT NOT NULL,
  status               VARCHAR(16) NOT NULL DEFAULT 'ACTIVE',
  heartbeat_interval_s INT NOT NULL DEFAULT 10,
  max_missed           INT NOT NULL DEFAULT 3,
  reassign_policy      VARCHAR(16) NOT NULL DEFAULT 'RETRY',
  issued_at            DATETIME(6) NOT NULL,
  heartbeat_at         DATETIME(6) NOT NULL,
  expires_at           DATETIME(6) NOT NULL,
  released_at          DATETIME(6) NULL,
  active_task_key      VARCHAR(64) GENERATED ALWAYS AS (CASE WHEN status='ACTIVE' THEN swarm_task_id ELSE NULL END) STORED,
  UNIQUE KEY uq_swarm_leases_active_task (active_task_key),
  UNIQUE KEY uq_swarm_leases_task_fencing (swarm_task_id, fencing_token),
  KEY idx_swarm_leases_expiry (status, expires_at),
  CONSTRAINT fk_swarm_leases_task FOREIGN KEY (tenant_id, swarm_task_id) REFERENCES dg_system.swarm_tasks(tenant_id, swarm_task_id),
  CONSTRAINT fk_swarm_leases_agent FOREIGN KEY (tenant_id, agent_id) REFERENCES dg_system.swarm_agents(tenant_id, agent_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dg_system.swarm_edges (
  edge_id        VARCHAR(64) PRIMARY KEY,
  tenant_id      VARCHAR(64) NOT NULL,
  run_id         VARCHAR(64) NOT NULL,
  from_agent_id  VARCHAR(64) NOT NULL,
  to_agent_id    VARCHAR(64) NOT NULL,
  type           VARCHAR(24) NOT NULL,
  correlation_id VARCHAR(64) NOT NULL,
  payload_json   JSON NULL,
  created_at     DATETIME(6) NOT NULL,
  KEY idx_swarm_edges_run (tenant_id, run_id, created_at),
  KEY idx_swarm_edges_from (from_agent_id),
  KEY idx_swarm_edges_to (to_agent_id),
  CONSTRAINT fk_swarm_edges_run FOREIGN KEY (tenant_id, run_id) REFERENCES dg_system.swarm_runs(tenant_id, run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dg_system.swarm_messages (
  message_id     VARCHAR(64) PRIMARY KEY,
  tenant_id      VARCHAR(64) NOT NULL,
  run_id         VARCHAR(64) NOT NULL,
  from_agent_id  VARCHAR(64) NOT NULL,
  to_agent_id    VARCHAR(64) NOT NULL,
  kind           VARCHAR(24) NOT NULL,
  correlation_id VARCHAR(64) NOT NULL,
  hop_count      TINYINT NOT NULL DEFAULT 0,
  visited_json   JSON NULL,
  payload_json   JSON NOT NULL,
  created_at     DATETIME(6) NOT NULL,
  delivered_at   DATETIME(6) NULL,
  ack_at         DATETIME(6) NULL,
  KEY idx_swarm_msg_run (tenant_id, run_id, created_at),
  KEY idx_swarm_msg_inbox (tenant_id, to_agent_id, ack_at, created_at),
  KEY idx_swarm_msg_corr (correlation_id),
  CONSTRAINT fk_swarm_msg_run FOREIGN KEY (tenant_id, run_id) REFERENCES dg_system.swarm_runs(tenant_id, run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dg_system.swarm_blackboard (
  tenant_id     VARCHAR(64) NOT NULL,
  run_id        VARCHAR(64) NOT NULL,
  `key`         VARCHAR(128) NOT NULL,
  value_json    JSON NOT NULL,
  version       INT NOT NULL DEFAULT 1,
  updated_by    VARCHAR(64) NOT NULL,
  fencing_token BIGINT NOT NULL DEFAULT 0,
  updated_at    DATETIME(6) NOT NULL,
  ttl_s         INT NULL,
  PRIMARY KEY (run_id, `key`),
  KEY idx_swarm_bb_tenant_upd (tenant_id, run_id, updated_at),
  CONSTRAINT fk_swarm_bb_run FOREIGN KEY (tenant_id, run_id) REFERENCES dg_system.swarm_runs(tenant_id, run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dg_system.swarm_events (
  event_id            VARCHAR(64) PRIMARY KEY,
  tenant_id           VARCHAR(64) NOT NULL,
  run_id              VARCHAR(64) NOT NULL,
  seq                 INT NOT NULL,
  type                VARCHAR(48) NOT NULL,
  actor_agent_id      VARCHAR(64) NULL,
  correlation_id      VARCHAR(64) NULL,
  payload_json        JSON NOT NULL,
  previous_event_hash CHAR(64) NOT NULL,
  event_hash          CHAR(64) NOT NULL,
  created_at          DATETIME(6) NOT NULL,
  UNIQUE KEY uq_swarm_events_run_seq (run_id, seq),
  UNIQUE KEY uq_swarm_events_run_prev (run_id, previous_event_hash),
  KEY idx_swarm_events_tenant_type (tenant_id, type, created_at),
  CONSTRAINT fk_swarm_events_run FOREIGN KEY (tenant_id, run_id) REFERENCES dg_system.swarm_runs(tenant_id, run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dg_system.swarm_interventions (
  intervention_id VARCHAR(64) PRIMARY KEY,
  tenant_id       VARCHAR(64) NOT NULL,
  run_id          VARCHAR(64) NOT NULL,
  target_agent_id VARCHAR(64) NULL,
  kind            VARCHAR(24) NOT NULL,
  actor_user_id   VARCHAR(64) NOT NULL,
  reason          VARCHAR(512) NULL,
  payload_json    JSON NULL,
  created_at      DATETIME(6) NOT NULL,
  KEY idx_swarm_interv_run (tenant_id, run_id, created_at),
  CONSTRAINT fk_swarm_interv_run FOREIGN KEY (tenant_id, run_id) REFERENCES dg_system.swarm_runs(tenant_id, run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dg_system.swarm_resident_status (
  tenant_id          VARCHAR(64) NOT NULL,
  role_id            VARCHAR(32) NOT NULL,
  health_status      VARCHAR(16) NOT NULL DEFAULT 'HEALTHY',
  last_patrol_at     DATETIME(6) NULL,
  watched_assets     INT NOT NULL DEFAULT 0,
  active_incidents   INT NOT NULL DEFAULT 0,
  summary_json       JSON NULL,
  updated_at         DATETIME(6) NOT NULL,
  PRIMARY KEY (tenant_id, role_id),
  CONSTRAINT fk_swarm_resident_tenant FOREIGN KEY (tenant_id) REFERENCES dg_system.tenants(tenant_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dg_system.swarm_scheduler_leases (
  lock_name   VARCHAR(64) PRIMARY KEY,
  holder_id   VARCHAR(128) NOT NULL,
  fencing_gen BIGINT NOT NULL DEFAULT 1,
  expires_at  DATETIME(6) NOT NULL,
  updated_at  DATETIME(6) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dg_system.swarm_tenant_quotas (
  tenant_id                 VARCHAR(64) PRIMARY KEY,
  tier                      VARCHAR(24) NOT NULL DEFAULT 'Assist',
  max_concurrent_runs       INT NOT NULL DEFAULT 2,
  max_agents_per_run        INT NOT NULL DEFAULT 8,
  max_daily_tokens          BIGINT NOT NULL DEFAULT 500000,
  max_daily_cost_usd        DECIMAL(12,4) NULL,
  max_assets                INT NOT NULL DEFAULT 20,
  max_sse_connections       INT NOT NULL DEFAULT 10,
  retention_days            INT NOT NULL DEFAULT 30,
  updated_at                DATETIME(6) NOT NULL,
  CONSTRAINT fk_swarm_quotas_tenant FOREIGN KEY (tenant_id) REFERENCES dg_system.tenants(tenant_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dg_system.swarm_metrics_daily (
  day                 DATE NOT NULL,
  tenant_id           VARCHAR(64) NOT NULL,
  runs_total          INT NOT NULL DEFAULT 0,
  auto_fixed          INT NOT NULL DEFAULT 0,
  approval_wait_s_p95 INT NOT NULL DEFAULT 0,
  mttr_s_p95          INT NOT NULL DEFAULT 0,
  tokens_total        BIGINT NOT NULL DEFAULT 0,
  cost_usd            DECIMAL(12,4) NULL,
  false_positive_rate DECIMAL(6,4) NOT NULL DEFAULT 0,
  PRIMARY KEY (day, tenant_id),
  CONSTRAINT fk_swarm_metrics_tenant FOREIGN KEY (tenant_id) REFERENCES dg_system.tenants(tenant_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

ALTER TABLE dg_system.tasks
    ADD COLUMN swarm_run_id VARCHAR(64) NULL,
    ADD COLUMN swarm_agent_id VARCHAR(64) NULL,
    ADD KEY idx_tasks_swarm (tenant_id, swarm_run_id);
