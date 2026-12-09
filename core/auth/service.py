"""本地身份认证服务（W05）。

安全原则：
- 角色只来自控制库 memberships，绝不读取请求中的 role/tenant 权限声明；
- 登录成功后只返回一次 raw token，数据库仅保存 SHA-256 摘要；
- 所有异常 details 只包含 user_id/session_id 等安全字段，不记录 token/password；
- dev_local 主体只允许非生产环境，且必须由控制库 memberships 支撑。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from core.auth.repository import AuthRepository, new_session_id
from core.auth.throttle import LoginThrottle
from core.audit.security import SecurityAuditService, SecurityEventType
from core.config import Settings
from core.errors import AuthExpiredError, AuthInvalidError, AuthLockedError, ConfigError
from core.security.models import AuthMethod, Principal
from core.security.passwords import verify_password
from core.security.roles import Role
from core.security.tokens import hash_token, new_session_token
from core.security.totp import MfaService
from database.mysql.connection import MysqlClient

_ACTIVE = "ACTIVE"
_DEV_USER_ID = "user_local"


@dataclass(frozen=True)
class LoginResult:
    """登录/轮换结果；token 不进 repr，避免被日志意外记录。"""

    principal: Principal
    token: str = field(repr=False)
    expires_at: datetime


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _status(value: object) -> str:
    return str(value).upper()


class AuthService:
    def __init__(
        self,
        control_client: MysqlClient,
        settings: Settings,
        audit: SecurityAuditService | None = None,
        throttle: LoginThrottle | None = None,
    ) -> None:
        self._repository = AuthRepository(control_client)
        self._settings = settings
        self._throttle = throttle
        self._audit = audit or SecurityAuditService(
            control_client,
            fail_closed=bool(getattr(settings, "security_audit_required", False)),
        )

    @property
    def repository(self) -> AuthRepository:
        return self._repository

    @property
    def audit(self) -> SecurityAuditService:
        return self._audit

    def _test_lock(self, source_ip: str | None, username: str) -> None:
        if self._throttle is None:
            return
        decision = self._throttle.check(source_ip, username)
        if decision.allowed:
            return
        self._audit.emit(
            SecurityEventType.AUTH_LOGIN_LOCKED,
            result="FAILURE",
            source_ip=source_ip,
            details={
                "username": username,
                "retry_after_s": decision.retry_after_s,
                "scope": decision.scope,
            },
        )
        raise AuthLockedError(
            "登录失败次数过多，请稍后重试",
            details={
                "retry_after_s": decision.retry_after_s,
                "scope": decision.scope,
            },
        )

    def _note_failure(self, source_ip: str | None, username: str) -> None:
        if self._throttle is None:
            return
        decision = self._throttle.record_failure(source_ip, username)
        if not decision.allowed:
            self._audit.emit(
                SecurityEventType.AUTH_LOGIN_LOCKED,
                result="FAILURE",
                source_ip=source_ip,
                details={
                    "username": username,
                    "retry_after_s": decision.retry_after_s,
                    "scope": decision.scope,
                },
            )
            raise AuthLockedError(
                "登录失败次数过多，请稍后重试",
                details={
                    "retry_after_s": decision.retry_after_s,
                    "scope": decision.scope,
                },
            )

    def _audit_failed_login(
        self,
        *,
        username: str,
        reason: str,
        tenant_id: str | None,
        source_ip: str | None,
        user_agent: str | None,
    ) -> None:
        self._audit.emit(
            SecurityEventType.AUTH_LOGIN_FAILED,
            result="FAILURE",
            tenant_id=tenant_id,
            source_ip=source_ip,
            user_agent=user_agent,
            details={"username": username, "reason": reason},
        )

    # ---- login ---------------------------------------------------------
    def login(
        self,
        username: str,
        password: str,
        tenant_id: str | None = None,
        *,
        otp: str | None = None,
        source_ip: str | None = None,
        user_agent: str | None = None,
    ) -> LoginResult:
        username_text = username if isinstance(username, str) else ""
        self._test_lock(source_ip, username_text)
        user = self._repository.get_user(username) if username_text else None
        if user is None:
            # 用户不存在也执行一次 dummy scrypt，减小时序差异。
            verify_password(password if isinstance(password, str) else "", None)
            self._audit_failed_login(
                username=username_text,
                reason="USER_NOT_FOUND",
                tenant_id=tenant_id,
                source_ip=source_ip,
                user_agent=user_agent,
            )
            self._note_failure(source_ip, username_text)
            raise AuthInvalidError("用户名或密码无效")

        if _status(user["status"]) != _ACTIVE or not user.get("password_hash"):
            verify_password(password if isinstance(password, str) else "", None)
            # SEC-05：不返回 user_id——否则可与"用户不存在"分支对比枚举有效账号。
            self._audit_failed_login(
                username=username_text,
                reason="USER_DISABLED_OR_NO_PASSWORD",
                tenant_id=tenant_id,
                source_ip=source_ip,
                user_agent=user_agent,
            )
            self._note_failure(source_ip, username_text)
            raise AuthInvalidError("用户名或密码无效")

        if not verify_password(
            password if isinstance(password, str) else "", str(user["password_hash"])
        ):
            self._audit_failed_login(
                username=username_text,
                reason="INVALID_CREDENTIALS",
                tenant_id=tenant_id,
                source_ip=source_ip,
                user_agent=user_agent,
            )
            self._note_failure(source_ip, username_text)
            raise AuthInvalidError("用户名或密码无效")

        memberships = self._memberships_by_tenant(user["user_id"])
        try:
            tenant = self._select_tenant(memberships, tenant_id, user["user_id"])
        except AuthInvalidError as exc:
            self._audit_failed_login(
                username=username_text,
                reason=f"TENANT_REJECTED:{exc.details.get('reason', 'UNKNOWN')}",
                tenant_id=tenant_id,
                source_ip=source_ip,
                user_agent=user_agent,
            )
            self._note_failure(source_ip, username_text)
            raise
        roles = memberships[tenant]

        # M-1：启用 MFA 的账号必须通过第二因子；未启用但被策略要求的管理员
        # 直接拒绝登录，提示先完成注册（避免升级后静默绕过）。
        if user.get("mfa_enabled"):
            if not otp:
                self._audit_failed_login(
                    username=username_text,
                    reason="MFA_REQUIRED",
                    tenant_id=tenant,
                    source_ip=source_ip,
                    user_agent=user_agent,
                )
                raise AuthInvalidError(
                    "需要动态验证码",
                    details={"reason": "MFA_REQUIRED"},
                )
            try:
                MfaService(self._repository, self._settings).verify(
                    user["user_id"], otp
                )
            except (AuthInvalidError, AuthLockedError) as exc:
                self._audit_failed_login(
                    username=username_text,
                    reason=f"MFA_REJECTED:{exc.details.get('reason', 'INVALID')}",
                    tenant_id=tenant,
                    source_ip=source_ip,
                    user_agent=user_agent,
                )
                raise
        elif (
            bool(getattr(self._settings, "mfa_required_for_admin", False))
            and Role.ADMINISTRATOR in roles
        ):
            self._audit_failed_login(
                username=username_text,
                reason="MFA_ENROLLMENT_REQUIRED",
                tenant_id=tenant,
                source_ip=source_ip,
                user_agent=user_agent,
            )
            raise AuthInvalidError(
                "管理员必须先启用 MFA",
                details={"reason": "MFA_ENROLLMENT_REQUIRED"},
            )

        now = _now()
        expires_at = now + timedelta(seconds=self._settings.auth_token_ttl_s)
        raw_token, token_hash = new_session_token()
        session_id = self._new_session_id()
        self._repository.insert_session(
            session_id,
            user["user_id"],
            tenant,
            token_hash,
            AuthMethod.PASSWORD,
            now,
            expires_at,
        )
        principal = Principal(
            user_id=user["user_id"],
            tenant_id=tenant,
            roles=roles,
            display_name=user["display_name"],
            session_id=session_id,
            auth_method=AuthMethod.PASSWORD,
        )
        if self._throttle is not None:
            self._throttle.record_success(source_ip, username_text)
        try:
            self._audit.emit(
                SecurityEventType.AUTH_LOGIN_SUCCEEDED,
                actor_user_id=user["user_id"],
                tenant_id=tenant,
                source_ip=source_ip,
                user_agent=user_agent,
                details={
                    "session_id": session_id,
                    "auth_method": AuthMethod.PASSWORD.value,
                },
            )
        except Exception:
            # 审计 fail-closed：不留可用会话，避免"登录成功但无审计"。
            self._repository.revoke_session(session_id)
            raise
        return LoginResult(principal=principal, token=raw_token, expires_at=expires_at)

    # ---- authenticate --------------------------------------------------
    def authenticate(self, token: str) -> Principal:
        token_hash = self._hash_or_invalid(token)
        session = self._repository.get_session_by_token_hash(token_hash)
        if session is None:
            raise AuthInvalidError("Token 无效")
        session_id = session["session_id"]
        if _status(session["status"]) != _ACTIVE:
            raise AuthInvalidError("Token 已失效", details={"session_id": session_id})

        expires_at = session["expires_at"]
        if expires_at is not None and _now() >= expires_at:
            raise AuthExpiredError(
                "Token 已过期", details={"session_id": session_id}
            )

        user = self._repository.get_user(session["user_id"])
        if user is None or _status(user["status"]) != _ACTIVE:
            raise AuthInvalidError(
                "用户不存在或已停用", details={"user_id": session["user_id"]}
            )

        # M-2：密码轮换后，旧会话必须立即失效。
        # 不新增列：直接用 users.password_updated_at 与 session.created_at 比较；
        # 同一微秒也判定失效（保守），避免"改密与登录同刻"的边界漏网。
        password_updated = user.get("password_updated_at")
        session_created = session.get("created_at")
        if (
            isinstance(password_updated, datetime)
            and isinstance(session_created, datetime)
            and session_created <= password_updated
        ):
            self._repository.revoke_session(session_id)
            raise AuthInvalidError(
                "Token 已失效",
                details={"session_id": session_id, "reason": "PASSWORD_ROTATED"},
            )

        memberships = self._memberships_by_tenant(user["user_id"])
        roles = memberships.get(session["tenant_id"])
        if not roles:
            raise AuthInvalidError(
                "用户已不属于该租户",
                details={"user_id": user["user_id"], "tenant_id": session["tenant_id"]},
            )

        self._repository.touch_last_used(session_id)
        return Principal(
            user_id=user["user_id"],
            tenant_id=session["tenant_id"],
            roles=roles,
            display_name=user["display_name"],
            session_id=session_id,
            auth_method=AuthMethod.TOKEN,
        )

    # ---- logout --------------------------------------------------------
    def logout(
        self,
        token: str,
        *,
        source_ip: str | None = None,
        user_agent: str | None = None,
    ) -> bool:
        try:
            token_hash = hash_token(token)
        except ValueError:
            self._audit.emit(
                SecurityEventType.AUTH_LOGOUT,
                result="FAILURE",
                source_ip=source_ip,
                user_agent=user_agent,
                details={"reason": "TOKEN_MALFORMED"},
            )
            return False
        session = self._repository.get_session_by_token_hash(token_hash)
        if session is None:
            self._audit.emit(
                SecurityEventType.AUTH_LOGOUT,
                result="FAILURE",
                source_ip=source_ip,
                user_agent=user_agent,
                details={"reason": "SESSION_NOT_FOUND"},
            )
            return False
        revoked = self._repository.revoke_session(session["session_id"]) > 0
        self._audit.emit(
            SecurityEventType.AUTH_LOGOUT,
            result="SUCCESS" if revoked else "FAILURE",
            actor_user_id=session["user_id"],
            tenant_id=session["tenant_id"],
            source_ip=source_ip,
            user_agent=user_agent,
            details={"session_id": session["session_id"]},
        )
        return revoked

    # ---- rotate --------------------------------------------------------
    def rotate(
        self,
        token: str,
        *,
        source_ip: str | None = None,
        user_agent: str | None = None,
    ) -> LoginResult:
        principal = self.authenticate(token)
        if principal.session_id is None:
            raise AuthInvalidError("Token 无效")
        old_session_id = principal.session_id

        now = _now()
        expires_at = now + timedelta(seconds=self._settings.auth_token_ttl_s)
        raw_token, token_hash = new_session_token()
        new_session_id = self._new_session_id()
        if not self._repository.rotate_session(
            old_session_id, new_session_id, token_hash, now, expires_at
        ):
            raise AuthInvalidError(
                "Token 已失效", details={"session_id": old_session_id}
            )
        rotated = principal.model_copy(update={"session_id": new_session_id})
        self._audit.emit(
            SecurityEventType.AUTH_TOKEN_ROTATED,
            actor_user_id=rotated.user_id,
            tenant_id=rotated.tenant_id,
            source_ip=source_ip,
            user_agent=user_agent,
            details={
                "old_session_id": old_session_id,
                "new_session_id": new_session_id,
            },
        )
        return LoginResult(principal=rotated, token=raw_token, expires_at=expires_at)

    # ---- dev_local -----------------------------------------------------
    def dev_principal(self) -> Principal:
        if self._settings.auth_mode != "dev_local" or self._settings.env == "prod":
            raise ConfigError(
                "dev_local 认证未启用",
                details={"auth_mode": self._settings.auth_mode, "env": self._settings.env},
            )

        user = self._repository.get_user(_DEV_USER_ID)
        if user is None or _status(user["status"]) != _ACTIVE:
            raise ConfigError(
                "本地开发主体不存在或已停用", details={"user_id": _DEV_USER_ID}
            )

        memberships = self._memberships_by_tenant(_DEV_USER_ID)
        if not memberships:
            raise ConfigError(
                "本地开发主体缺少租户成员关系", details={"user_id": _DEV_USER_ID}
            )

        if self._settings.default_tenant_id in memberships:
            tenant = self._settings.default_tenant_id
        elif len(memberships) == 1:
            tenant = next(iter(memberships))
        else:
            raise ConfigError(
                "本地开发主体存在多个租户，需显式配置 default_tenant_id",
                details={"user_id": _DEV_USER_ID},
            )

        return Principal(
            user_id=user["user_id"],
            tenant_id=tenant,
            roles=memberships[tenant],
            display_name=user["display_name"],
            session_id=None,
            auth_method=AuthMethod.DEV_LOCAL,
        )

    # ---- helpers -------------------------------------------------------
    def _memberships_by_tenant(self, user_id: str) -> dict[str, tuple[Role, ...]]:
        grouped: dict[str, list[Role]] = {}
        for membership in self._repository.get_memberships(user_id):
            try:
                role = Role(str(membership["role"]))
            except ValueError:
                # 服务端脏数据不应被静默提升；跳过未知角色。
                continue
            grouped.setdefault(str(membership["tenant_id"]), []).append(role)
        return {
            tenant: tuple(sorted(roles, key=lambda item: item.value))
            for tenant, roles in grouped.items()
            if roles
        }

    @staticmethod
    def _select_tenant(
        memberships: dict[str, tuple[Role, ...]],
        tenant_id: str | None,
        user_id: str,
    ) -> str:
        if tenant_id is not None:
            if tenant_id not in memberships:
                raise AuthInvalidError(
                    "用户不属于该租户", details={"user_id": user_id}
                )
            return tenant_id
        if not memberships:
            raise AuthInvalidError(
                "用户未加入任何租户", details={"user_id": user_id}
            )
        if len(memberships) > 1:
            raise AuthInvalidError(
                "用户属于多个租户，必须显式指定租户",
                details={"user_id": user_id, "tenant_count": len(memberships)},
            )
        return next(iter(memberships))

    @staticmethod
    def _hash_or_invalid(token: str) -> str:
        try:
            return hash_token(token)
        except ValueError:
            raise AuthInvalidError("Token 无效") from None

    @staticmethod
    def _new_session_id() -> str:
        return new_session_id()


__all__ = ["AuthService", "LoginResult"]
