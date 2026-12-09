-- M-10：从运行时账号 dg_ctl 收回 DDL（需管理员账号执行）。
-- 执行前确认已改用 DG_MIGRATE_DSN/DG_ADMIN_DSN 跑迁移，否则后续迁移会失败。
-- 幂等性说明：MySQL 对"未授予的权限"执行 REVOKE 会报 1141；若报错说明已收回，
-- 可忽略并继续执行 SHOW GRANTS 核验。推荐做法是重跑 scripts/bootstrap_mysql.py
-- （会先 REVOKE ALL 再按最新白名单重授）。
REVOKE CREATE, ALTER, INDEX, REFERENCES, DROP ON dg_system.* FROM 'dg_ctl'@'%';
FLUSH PRIVILEGES;

-- 核验：应只剩 SELECT/INSERT + 白名单表的 UPDATE/DELETE。
SHOW GRANTS FOR 'dg_ctl'@'%';
