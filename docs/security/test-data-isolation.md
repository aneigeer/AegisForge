# 测试数据隔离与清理（M-11）

## 问题

历史集成测试直接使用本机 `.env` 中的 `DG_CONTROL_DSN`，在 `dg_system` 留下
`auth_*` 测试账号与会话（本次核查实测 157 个账号、130 个会话）。这不构成远程
漏洞，但会让生产/演示库混入测试主体，且难以审计"哪些账号是真实的"。

## 规则

1. **CI**：`mysql-integration` / `postgres-integration` 使用 GitHub Actions
   service container，测试库随 job 销毁，不存在污染生产库的问题。
2. **本地**：建议为测试单独起一个 MySQL 实例/端口，并让
   `DG_CONTROL_DSN` 指向它；不要复用演示库。
3. **命名**：测试账号必须使用 `auth_` / `auth_disabled_` / `mfa_selftest_` 前缀，
   便于清理脚本识别。
4. **清理**：使用 `scripts/cleanup_test_artifacts.py`（默认 dry-run）：

   ```bash
   python scripts/cleanup_test_artifacts.py
   python scripts/cleanup_test_artifacts.py --apply
   ```

   脚本只删除上述前缀的账号及其 `auth_sessions` / `memberships`，
   不删除 `task_events` / `security_events` 审计记录。

## 上线前动作

- 在目标环境执行一次 `--apply`，确认 `matched_users=0`；
- 用 `scripts/bootstrap_auth.py` 创建真实管理员（强密码 + MFA）；
- 确认 `security_events` 中能看到本次账号创建/授权变更事件。
