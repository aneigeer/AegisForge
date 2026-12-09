"""本地账户认证 API（W05）：登录、登出、刷新与当前身份。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from apps.api.deps import get_auth_service, get_principal
from apps.api.security import extract_bearer_token
from core.audit.security import SecurityEventType
from core.auth.service import AuthService, LoginResult
from core.config import Settings, get_settings
from core.errors import AuthInvalidError, AuthRequiredError
from core.security.authz import ensure_permission
from core.security.models import Principal
from core.security.passwords import verify_password
from core.security.roles import Permission
from core.security.totp import MfaService

router = APIRouter(prefix="/v1/auth", tags=["auth"])


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=1)
    tenant_id: str | None = Field(default=None, min_length=1, max_length=64)
    # M-1：启用 MFA 的账号必须携带 6 位动态码（或恢复码）。
    otp: str | None = Field(default=None, min_length=6, max_length=32)


def _client_meta(request: Request) -> tuple[str | None, str | None]:
    """提取审计所需的来源 IP 与 UA；不信任 X-Forwarded-For（由反代显式注入）。"""
    host = getattr(getattr(request, "client", None), "host", None)
    user_agent = request.headers.get("User-Agent")
    return (str(host) if host else None, user_agent)


def _login_payload(result: LoginResult) -> dict[str, Any]:
    return {
        "token": result.token,
        "token_type": "bearer",
        "expires_at": result.expires_at,
        "principal": result.principal.to_public_dict(),
    }


def _set_session_cookie(
    response: Response, settings: Settings, result: LoginResult
) -> None:
    if not settings.auth_cookie_enabled:
        return
    # G21：httpOnly 会话，前端不再需要把 token 存 localStorage。
    max_age = max(
        1, int((result.expires_at - datetime.now(timezone.utc)).total_seconds())
    )
    response.set_cookie(
        key=settings.auth_cookie_name,
        value=result.token,
        max_age=max_age,
        httponly=True,
        samesite="strict",
        secure=settings.env == "prod",
        path="/",
    )


@router.post("/login")
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict[str, Any]:
    # 密码只在进程内以明文传给 AuthService；不写日志、不回显。
    source_ip, user_agent = _client_meta(request)
    result = auth_service.login(
        body.username,
        body.password.get_secret_value(),
        body.tenant_id,
        otp=body.otp,
        source_ip=source_ip,
        user_agent=user_agent,
    )
    _set_session_cookie(response, settings, result)
    return _login_payload(result)


@router.post("/logout")
def logout(
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict[str, bool]:
    header = request.headers.get("Authorization")
    has_cookie = bool(request.cookies.get(settings.auth_cookie_name))
    # dev_local 没有会话可撤销；无 Bearer 且无 Cookie 时返回未登出。
    if (
        settings.auth_mode == "dev_local"
        and not (header and header.strip())
        and not has_cookie
    ):
        return {"logged_out": False}
    token = extract_bearer_token(request, settings)
    source_ip, user_agent = _client_meta(request)
    logged_out = auth_service.logout(
        token, source_ip=source_ip, user_agent=user_agent
    )
    # 无论会话是否仍有效，都清掉浏览器端 Cookie。
    response.delete_cookie(settings.auth_cookie_name, path="/")
    return {"logged_out": logged_out}


@router.post("/refresh")
def refresh(
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict[str, Any]:
    if settings.auth_mode != "token":
        raise AuthRequiredError("dev_local 模式不支持刷新 Token")
    token = extract_bearer_token(request, settings)
    source_ip, user_agent = _client_meta(request)
    result = auth_service.rotate(
        token, source_ip=source_ip, user_agent=user_agent
    )
    _set_session_cookie(response, settings, result)
    return _login_payload(result)


@router.get("/me")
def me(principal: Principal = Depends(get_principal)) -> dict[str, Any]:
    return principal.to_public_dict()


class MfaCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=6, max_length=32)


class MfaDisableRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: SecretStr = Field(min_length=1)
    code: str | None = Field(default=None, min_length=6, max_length=32)


@router.get("/mfa/status")
def mfa_status(
    principal: Principal = Depends(get_principal),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict[str, Any]:
    user = auth_service.repository.get_user(principal.user_id) or {}
    return {
        "enabled": bool(user.get("mfa_enabled")),
        "confirmed_at": user.get("mfa_confirmed_at"),
    }


@router.post("/mfa/enroll")
def mfa_enroll(
    request: Request,
    principal: Principal = Depends(get_principal),
    auth_service: AuthService = Depends(get_auth_service),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """生成 TOTP 密钥；密钥只在本响应出现一次，确认前 MFA 不生效。"""
    return MfaService(auth_service.repository, settings).enroll(
        principal.user_id, principal.user_id
    )


@router.post("/mfa/confirm")
def mfa_confirm(
    body: MfaCodeRequest,
    request: Request,
    principal: Principal = Depends(get_principal),
    auth_service: AuthService = Depends(get_auth_service),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    codes = MfaService(auth_service.repository, settings).confirm(
        principal.user_id, body.code
    )
    source_ip, user_agent = _client_meta(request)
    auth_service.audit.emit(
        SecurityEventType.AUTH_MFA_ENROLLED,
        actor_user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        source_ip=source_ip,
        user_agent=user_agent,
        details={"method": "TOTP", "recovery_codes": len(codes)},
    )
    return {"enabled": True, "recovery_codes": codes}


@router.post("/mfa/disable")
def mfa_disable(
    body: MfaDisableRequest,
    request: Request,
    principal: Principal = Depends(get_principal),
    auth_service: AuthService = Depends(get_auth_service),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """关闭 MFA 需要密码 + 当前动态码/恢复码，防止 token 失窃后直接关闸。"""
    user = auth_service.repository.get_user(principal.user_id)
    if user is None or not verify_password(
        body.password.get_secret_value(), user.get("password_hash")
    ):
        raise AuthInvalidError("密码无效", details={"reason": "INVALID_CREDENTIALS"})
    service = MfaService(auth_service.repository, settings)
    if user.get("mfa_enabled"):
        if not body.code:
            raise AuthInvalidError("需要动态验证码", details={"reason": "MFA_REQUIRED"})
        service.verify(principal.user_id, body.code)
    service.disable(principal.user_id)
    auth_service.repository.revoke_all_sessions(principal.user_id)
    source_ip, user_agent = _client_meta(request)
    auth_service.audit.emit(
        SecurityEventType.AUTH_MFA_DISABLED,
        actor_user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        source_ip=source_ip,
        user_agent=user_agent,
        details={"sessions_revoked": True},
    )
    return {"enabled": False}


@router.post("/users/{user_id}/disable")
def disable_user(
    user_id: str,
    request: Request,
    principal: Principal = Depends(get_principal),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict[str, Any]:
    """停用账号并撤销全部会话（M-12）；不能停用自己。"""
    ensure_permission(principal, Permission.USER_MANAGE)
    if user_id == principal.user_id:
        raise AuthInvalidError("不能停用当前账号", details={"reason": "SELF_DISABLE"})
    if auth_service.repository.get_user(user_id) is None:
        raise AuthInvalidError("用户不存在", details={"reason": "USER_NOT_FOUND"})
    auth_service.repository.set_user_status(user_id, "DISABLED")
    revoked = auth_service.repository.revoke_all_sessions(user_id)
    source_ip, user_agent = _client_meta(request)
    auth_service.audit.emit(
        SecurityEventType.USER_DISABLED,
        actor_user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        source_ip=source_ip,
        user_agent=user_agent,
        details={"target_user_id": user_id, "sessions_revoked": revoked},
    )
    return {"user_id": user_id, "status": "DISABLED", "sessions_revoked": revoked}


@router.delete("/users/{user_id}")
def purge_user(
    user_id: str,
    request: Request,
    principal: Principal = Depends(get_principal),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict[str, Any]:
    """彻底删除账号与会话（M-12）；审计事件保留，不随账号删除。"""
    ensure_permission(principal, Permission.USER_MANAGE)
    if user_id == principal.user_id:
        raise AuthInvalidError("不能删除当前账号", details={"reason": "SELF_DELETE"})
    if auth_service.repository.get_user(user_id) is None:
        raise AuthInvalidError("用户不存在", details={"reason": "USER_NOT_FOUND"})
    source_ip, user_agent = _client_meta(request)
    auth_service.audit.emit(
        SecurityEventType.USER_DELETED,
        actor_user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        source_ip=source_ip,
        user_agent=user_agent,
        details={"target_user_id": user_id, "purge": True},
    )
    counts = auth_service.repository.purge_user(user_id)
    return {"user_id": user_id, "deleted": counts}


__all__ = ["router"]
