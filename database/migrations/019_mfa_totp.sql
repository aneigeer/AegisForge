-- 019：MFA（TOTP）字段挂在 users 上，避免新增表带来的运行时授权缺口。
-- 密文由 DG_SECRET_MASTER_KEY 派生 Fernet 加密；恢复码只存 scrypt 哈希。

ALTER TABLE dg_system.users
    ADD COLUMN mfa_secret_cipher VARCHAR(512) NULL,
    ADD COLUMN mfa_enabled TINYINT(1) NOT NULL DEFAULT 0,
    ADD COLUMN mfa_recovery_json JSON NULL,
    ADD COLUMN mfa_confirmed_at DATETIME(6) NULL,
    ADD COLUMN mfa_last_used_at DATETIME(6) NULL,
    ADD COLUMN mfa_failed_attempts INT NOT NULL DEFAULT 0,
    ADD COLUMN mfa_locked_until DATETIME(6) NULL;
