# MFA（TOTP）使用与运维（M-1）

## 能力

- `POST /v1/auth/mfa/enroll`：生成 TOTP 密钥与 `otpauth://` URI（密钥只返回一次）；
- `POST /v1/auth/mfa/confirm`：提交 6 位码，启用 MFA，返回 10 个一次性恢复码；
- `POST /v1/auth/mfa/disable`：需当前密码 + 动态码/恢复码，成功后撤销全部会话；
- 登录：`POST /v1/auth/login` 增加可选字段 `otp`；启用 MFA 的账号缺少 `otp`
  返回 `AUTH_INVALID`（`reason=MFA_REQUIRED`），验证失败 5 次锁定 5 分钟；
- 恢复码只存 scrypt 哈希，使用一次即从列表移除。

## 强制策略

`DG_MFA_REQUIRED_FOR_ADMIN=true` 时，未注册 MFA 的 Administrator 登录会被拒绝
（`reason=MFA_ENROLLMENT_REQUIRED`）。默认关闭，避免升级即锁死现有管理员。

上线顺序：

1. 管理员登录 → `enroll` → 扫码 → `confirm`；
2. 保存恢复码到密码管理器/离线介质；
3. 确认可正常登录后，再把 `DG_MFA_REQUIRED_FOR_ADMIN` 置 true 并重启；
4. 启动配置审计（`security_events` 的 `CONFIG_SECURITY_CHANGED`）会记录该值。

## 密钥依赖

- TOTP 密钥用 `DG_SECRET_MASTER_KEY` 派生 Fernet 加密后存 `users.mfa_secret_cipher`；
- 主密钥轮换会导致旧 MFA 密钥无法解密（登录 fail closed），轮换前必须先关闭 MFA
  或重新注册；KMS 多版本轮换流程见 `core/security/kms.py`。
