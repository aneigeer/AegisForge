"""FastAPI 入口（W01 最小骨架，W04 接入 Agent 循环与启动恢复）。"""

from __future__ import annotations

import re
import secrets
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError

from core import __version__
from core.audit.worm import build_archive_dispatcher
from core.config import Settings, get_settings
from core.errors import ConfigError, DBGuardianError
from core.logging import configure_logging, get_logger
from core.telemetry.kpi import KpiStore
from core.telemetry.tracing import build_siem_sender
from core.tasks.repository import TaskRepository
from core.tasks.service import TaskService
from database.mysql.connection import MysqlClient
from database.observers import build_observer_registry
from database.postgres.connection import PgClient

from apps.api.errors import (
    TRACE_ID_HEADER,
    error_response,
    new_trace_id,
    validation_error_response,
)
from apps.api.routes.adapters import router as adapters_router
from apps.api.routes.eval import router as eval_router
from apps.api.routes.knowledge import router as knowledge_router
from apps.api.routes.model_providers import router as model_providers_router
from apps.api.routes.secops import router as secops_router
from apps.api.routes.swarm import router as swarm_router
from apps.api.routes.agent import router as agent_router
from apps.api.routes.approvals import router as approvals_router
from apps.api.routes.audit import router as audit_router
from apps.api.routes.auth import router as auth_router
from apps.api.routes.tasks import router as tasks_router
from apps.api.routes.v1 import router as v1_router

logger = get_logger(__name__)

# 启动恢复失败的结构化告警标记。
ALERT_STARTUP_RECOVERY_FAILED = "STARTUP_RECOVERY_FAILED"
# X-Trace-Id 只允许 ASCII 字母数字与 -_.，长度 1..64。
_TRACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# V7-01B：速率限制保护的敏感端点前缀（登录/审批/Agent 运行/任务写路径）。
# SEC-05：/healthz/db、/healthz/pg 每次都会真实建连，必须与其它敏感端点同列限流。
# HB-04：/v1/swarm 此前完全漏保，创建 Mission、Kill、配额变更都可被无限刷。
_RATE_LIMIT_PROTECTED_PREFIXES = (
    "/v1/auth",
    "/v1/approvals",
    "/v1/agent",
    "/v1/swarm",
    "/healthz/db",
    "/healthz/pg",
    "/tasks",
)
# SSE 是单条长连接（并发由 swarm_tenant_quotas.max_sse_connections 管），
# 走 HTTP 次数限流会给正常订阅误伤，因此按路径豁免。
_RATE_LIMIT_EXEMPT_SUFFIXES = ("/stream",)
# 健康检查、指标与控制台静态资源不参与限流（避免探针被误伤）。
# SEC-05：仅豁免轻量 /healthz 本身，带 DB 连接的探针不豁免。
_RATE_LIMIT_WHITELIST_PREFIXES = ("/metrics", "/console")
# SEC-05：DB 探针并发上限，防止未认证请求把控制库连接池打满。
_PROBE_CONCURRENCY = threading.BoundedSemaphore(4)


class SlidingWindowRateLimiter:
    """纯标准库滑动窗口限流器（按来源 IP + 端点桶计数）。"""

    def __init__(self, max_requests: int, window_s: float = 60.0) -> None:
        self._max_requests = max(1, int(max_requests))
        self._window_s = float(window_s)
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str, now: float | None = None) -> tuple[bool, float]:
        """返回 (是否放行, 建议 Retry-After 秒)。"""
        current = time.monotonic() if now is None else now
        with self._lock:
            if len(self._events) > 4096:
                # L-4：不只清理空桶，同时把每个桶的过期事件弹出，避免长期运行后
                # "唯一 IP×路径" 把字典撑大。
                for stale_key in list(self._events):
                    stale_bucket = self._events[stale_key]
                    while (
                        stale_bucket
                        and current - stale_bucket[0] >= self._window_s
                    ):
                        stale_bucket.popleft()
                    if not stale_bucket:
                        self._events.pop(stale_key, None)
            bucket = self._events.get(key)
            if bucket is None:
                bucket = deque()
                self._events[key] = bucket
            while bucket and current - bucket[0] >= self._window_s:
                bucket.popleft()
            if len(bucket) >= self._max_requests:
                retry_after = self._window_s - (current - bucket[0])
                return False, max(1.0, retry_after)
            bucket.append(current)
            return True, 0.0


def _is_rate_limited_path(path: str) -> bool:
    # SEC-05：轻量健康检查本身保持豁免；/healthz/db 与 /healthz/pg 走限流。
    if path == "/healthz":
        return False
    if any(path == prefix or path.startswith(prefix + "/") for prefix in _RATE_LIMIT_WHITELIST_PREFIXES):
        return False
    if any(path.endswith(suffix) for suffix in _RATE_LIMIT_EXEMPT_SUFFIXES):
        return False
    return any(
        path == prefix or path.startswith(prefix + "/")
        for prefix in _RATE_LIMIT_PROTECTED_PREFIXES
    )


def _metrics_auth_enforced(current: Settings) -> bool:
    """None = 按环境：prod 必须鉴权，dev/test 保持向后兼容。"""
    if current.metrics_auth_required is not None:
        return bool(current.metrics_auth_required)
    return current.env == "prod"


def _metrics_token_valid(request: Request, current: Settings) -> bool:
    expected = current.metrics_token.get_secret_value() if current.metrics_token else ""
    if not expected:
        return False
    supplied = request.headers.get("X-Metrics-Token", "")
    return bool(supplied) and secrets.compare_digest(supplied, expected)


def _metrics_principal_valid(request: Request, current: Settings) -> bool:
    """复用 API 认证链验证 Bearer Principal（失败一律拒绝，不泄漏细节）。"""
    try:
        from apps.api.deps import get_control_client
        from apps.api.security import get_principal

        get_principal(request, get_control_client(), current)
        return True
    except Exception:
        return False


def _is_valid_trace_id(value: str) -> bool:
    """校验客户端传入的 X-Trace-Id，拒绝空值、超长与非法字符集。"""
    return bool(_TRACE_ID_PATTERN.fullmatch(value))


def _load_settings() -> Settings | None:
    """加载配置并输出 dev_local 安全告警；配置缺失时仅告警不中断。"""
    settings = None
    try:
        settings = get_settings()
        configure_logging(settings.log_level, json_format=settings.log_json)
    except DBGuardianError as exc:
        # 允许 /healthz 在配置缺失时仍可访问，便于诊断部署问题。
        logger.warning("配置加载失败：%s", exc)

    # SEC-01：dev_local 等于"无认证 + 本地 Administrator"，必须在启动时显式告警，
    # 且默认只允许回环来源（见 apps/api/security.py）。
    # 若同时放开了远程来源，则等同于"未认证管理员对网络开放"，按 ERROR 级记录。
    if settings is not None and settings.auth_mode == "dev_local":
        allow_remote = bool(getattr(settings, "dev_local_allow_remote", False))
        log = logger.error if allow_remote else logger.warning
        log(
            "dev_local 认证已启用：本进程不做身份校验"
            + ("，且已放行非回环来源；严禁用于生产或共享宿主" if allow_remote else "，仅允许回环来源访问"),
            extra={
                "alert": "DEV_LOCAL_AUTH_ENABLED",
                "severity": "critical" if allow_remote else "warning",
                "env": settings.env,
                "allow_remote": allow_remote,
            },
        )
    return settings


def _build_fastapi(settings: Settings | None) -> FastAPI:
    """构造 FastAPI 实例；生产关闭 OpenAPI/Swagger/ReDoc。"""
    # M-4：生产环境关闭 OpenAPI/Swagger/ReDoc，避免泄露完整 API Schema；
    # dev/test 保留，便于联调。环境未知时按 dev 处理（不阻断本地启动）。
    _env = settings.env if settings is not None else "dev"
    _docs_enabled = _env != "prod"
    return FastAPI(
        title="DBGuardian API",
        version=__version__,
        description="MySQL 8 专业数据库诊断、故障恢复与持续进化 Agent（Alpha）",
        lifespan=_build_lifespan(settings),
        docs_url="/docs" if _docs_enabled else None,
        redoc_url="/redoc" if _docs_enabled else None,
        openapi_url="/openapi.json" if _docs_enabled else None,
    )


def _init_app_state(app: FastAPI, settings: Settings | None) -> None:
    """初始化应用状态（lifespan 会覆盖恢复/归档相关字段）。"""
    # 启动恢复状态初始值；lifespan 会覆盖为 ok / failed / skipped。
    app.state.recovery_status = "skipped"
    # M-5：登录失败节流（进程内）。多副本部署时应替换为 Redis 实现。
    from core.auth.throttle import LoginThrottle

    if settings is not None:
        app.state.login_throttle = LoginThrottle(
            max_failures_per_identity=settings.login_max_failures_per_identity,
            max_failures_per_ip=settings.login_max_failures_per_ip,
            window_s=settings.login_failure_window_s,
            lockout_s=settings.login_lockout_s,
        )
    else:
        app.state.login_throttle = None
    # V7-04B：归档/SIEM 初始值；lifespan 装配成功后覆盖。
    app.state.audit_archive = None
    app.state.siem_sender = None
    # V7-06B：企业运营 KPI 记录仓储（可由 Worker/审计链路写入）。
    app.state.kpi_store = KpiStore()
    # HB-04：SSE 并发计数必须跨线程安全（多副本时由网关层再兜底），
    # 并在 stream_run 中按 swarm_tenant_quotas.max_sse_connections 判定上限。
    app.state.swarm_sse_lock = threading.Lock()
    app.state.swarm_sse_counts = {}


def _startup_recovery_client(settings: Settings) -> MysqlClient:
    return MysqlClient(
        settings.control_mysql_dsn(),
        database_id="dg_system",
        read_only=False,
        connect_timeout_s=settings.connect_timeout_s,
        statement_timeout_ms=settings.statement_timeout_ms,
        max_result_rows=settings.max_result_rows,
        pool_max_size=settings.db_pool_max_size,
        pool_idle_timeout_s=settings.db_pool_idle_timeout_s,
        ssl_ca=settings.mysql_ssl_ca,
        ssl_verify_cert=settings.mysql_ssl_verify_cert,
        ssl_verify_identity=settings.mysql_ssl_verify_identity,
    )


def _startup_audit_client(settings: Settings) -> MysqlClient:
    return MysqlClient(
        settings.control_mysql_dsn(),
        database_id="dg_system",
        read_only=False,
        connect_timeout_s=settings.connect_timeout_s,
        statement_timeout_ms=settings.statement_timeout_ms,
    )


def _wire_startup_archive(
    application: FastAPI, settings: Settings | None
) -> object | None:
    """装配审计归档与 SIEM；失败不阻断启动。"""
    archive = None
    if settings is not None:
        try:
            archive = build_archive_dispatcher(settings)
            application.state.audit_archive = archive
            application.state.siem_sender = build_siem_sender(settings)
        except Exception:  # noqa: BLE001 - 归档装配失败不得阻断控制面启动
            application.state.audit_archive = None
            application.state.siem_sender = None
            logger.exception(
                "审计归档/SIEM 装配失败，控制面继续启动",
                extra={"alert": "ARCHIVE_WIRING_FAILED"},
            )
    else:
        application.state.audit_archive = None
        application.state.siem_sender = None
    return archive


def _run_startup_recovery(application: FastAPI, settings: Settings | None) -> None:
    """启动时恢复未完成任务；EXECUTING 任务只标记待人工核对，不自动续跑。"""
    if settings is not None and settings.recover_on_startup:
        try:
            service = TaskService(
                TaskRepository(_startup_recovery_client(settings)),
                build_observer_registry(),
            )
            recovered = service.recover_unfinished_tasks(
                max_tasks=settings.recover_max_tasks,
                budget_s=settings.recover_budget_s,
            )
            application.state.recovery_status = "ok"
            logger.info(
                "启动恢复完成",
                extra={"recovered_tasks": len(recovered)},
            )
        except Exception:  # 数据库不可用不应阻止 API 启动
            application.state.recovery_status = "failed"
            logger.exception(
                "启动恢复失败，API 继续启动",
                extra={"alert": ALERT_STARTUP_RECOVERY_FAILED},
            )
    else:
        application.state.recovery_status = "skipped"


def _emit_startup_security_snapshot(settings: Settings | None) -> None:
    """记录本次启动的安全配置指纹（不含密钥）。"""
    if settings is None:
        return
    try:
        audit_client = _startup_audit_client(settings)
        try:
            from core.audit.security import (
                SecurityAuditService,
                SecurityEventType,
            )

            SecurityAuditService(audit_client, fail_closed=False).emit(
                SecurityEventType.CONFIG_SECURITY_CHANGED,
                actor_user_id="system:startup",
                details={
                    "env": settings.env,
                    "auth_mode": settings.auth_mode,
                    "dev_local_allow_remote": bool(
                        settings.dev_local_allow_remote
                    ),
                    "rate_limit_per_minute": settings.rate_limit_per_minute,
                    "hsts_max_age_s": settings.hsts_max_age_s,
                    "cors_origin_count": len(settings.cors_allowed_origins),
                    "metrics_auth_required": settings.metrics_auth_required,
                    "security_audit_fail_closed": settings.security_audit_required,
                    "mfa_required_for_admin": settings.mfa_required_for_admin,
                    "login_max_failures_per_identity": settings.login_max_failures_per_identity,
                    "recover_on_startup": settings.recover_on_startup,
                },
            )
        finally:
            audit_client.close()
    except Exception:  # noqa: BLE001 - 配置审计失败不得阻断启动
        logger.warning(
            "安全配置快照写入失败",
            extra={"alert": "SECURITY_CONFIG_AUDIT_FAILED"},
        )


def _shutdown_archive(archive: object | None) -> None:
    """优雅停机：冲刷归档缓冲；S3 归档同时关闭 HTTP 客户端。"""
    if archive is not None:
        try:
            archive.flush()
            close = getattr(archive, "close", None)
            if callable(close):
                close()
        except Exception:  # noqa: BLE001 - 停机清理不得影响进程退出
            logger.warning(
                "审计归档停机冲刷失败", extra={"alert": "ARCHIVE_WRITE_FAILED"}
            )


def _build_lifespan(settings: Settings | None):
    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        archive = _wire_startup_archive(application, settings)
        _run_startup_recovery(application, settings)
        _emit_startup_security_snapshot(settings)
        yield
        _shutdown_archive(archive)

    return lifespan


def _install_middlewares(app: FastAPI, settings: Settings | None) -> None:
    @app.middleware("http")
    async def attach_trace_id(request: Request, call_next):
        trace_id = request.headers.get(TRACE_ID_HEADER)
        if not trace_id or not _is_valid_trace_id(trace_id):
            trace_id = new_trace_id()
        request.state.trace_id = trace_id
        response = await call_next(request)
        response.headers[TRACE_ID_HEADER] = trace_id
        return response

    # V7-01B：轻量纯标准库速率限制（保护登录/审批/Agent 运行端点）。
    rate_limiter: SlidingWindowRateLimiter | None = None
    if settings is not None and settings.rate_limit_per_minute > 0:
        rate_limiter = SlidingWindowRateLimiter(settings.rate_limit_per_minute)

    @app.middleware("http")
    async def enforce_rate_limit(request: Request, call_next):
        if rate_limiter is not None and _is_rate_limited_path(request.url.path):
            client_ip = request.client.host if request.client else "unknown"
            allowed, retry_after = rate_limiter.check(
                f"{client_ip}:{request.url.path}"
            )
            if not allowed:
                from fastapi.responses import JSONResponse

                return JSONResponse(
                    status_code=429,
                    content={"detail": "rate limit exceeded"},
                    headers={"Retry-After": str(max(1, int(retry_after)))},
                )
        return await call_next(request)

    # V7-01B：安全响应头中间件（nosniff / 点击劫持 / Referrer / 按需 HSTS）。
    @app.middleware("http")
    async def attach_security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        # L-1：控制台是单文件内联脚本，需允许 inline；API 响应一律 default-src 'none'。
        if request.url.path.startswith("/swarm-next"):
            # G09：React Flow 需要 inline style 做节点定位；脚本仍只允许同源。
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'none'",
            )
        elif request.url.path.startswith("/swarm"):
            # 蜂群画布使用外部 JS/CSS，不允许 inline，避免把 /console 的宽松策略带过来。
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'none'",
            )
        elif request.url.path.startswith("/console"):
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                "connect-src 'self'; object-src 'none'; base-uri 'none'; "
                "frame-ancestors 'none'",
            )
        else:
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
            )
        # L-3：认证响应含 Token/恢复码，禁止任何缓存。
        if request.url.path.startswith("/v1/auth"):
            response.headers.setdefault("Cache-Control", "no-store")
            response.headers.setdefault("Pragma", "no-cache")
        if settings is not None and settings.hsts_max_age_s > 0:
            response.headers.setdefault(
                "Strict-Transport-Security",
                f"max-age={settings.hsts_max_age_s}; includeSubDomains",
            )
        return response

    # V7-01B：可配置 CORS（空 = 不启用，生产默认禁止跨域）。最后注册 → 最外层。
    if settings is not None and settings.cors_allowed_origins:
        from fastapi.middleware.cors import CORSMiddleware

        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_allowed_origins),
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )


def _install_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(DBGuardianError)
    async def handle_dbguardian_error(request: Request, exc: DBGuardianError):
        return error_response(exc, request)

    @app.exception_handler(RequestValidationError)
    async def handle_request_validation(
        request: Request, exc: RequestValidationError
    ):
        return validation_error_response(exc, request)


def _register_routes(app: FastAPI, settings: Settings | None) -> None:
    @app.get("/healthz")
    async def healthz(request: Request) -> dict[str, str]:
        return {
            "status": "ok",
            "service": "dbguardian",
            "version": __version__,
            "recovery_status": str(
                getattr(request.app.state, "recovery_status", "unknown")
            ),
        }

    app.include_router(auth_router)
    app.include_router(approvals_router)
    app.include_router(audit_router)
    app.include_router(tasks_router)
    app.include_router(agent_router)
    app.include_router(adapters_router)
    app.include_router(model_providers_router)
    app.include_router(knowledge_router)
    app.include_router(eval_router)
    # V3.0 / P4-T2：多 Agent SecOps 跨栈报告（SARIF）与插件能力矩阵。
    app.include_router(secops_router)
    # 蜂群总开关：关闭时整个 /v1/swarm 控制面不注册，避免暴露未启用的能力。
    if settings is None or settings.swarm_enabled:
        app.include_router(swarm_router)
    # P4-T3：Prometheus 文本导出（无外部依赖；只暴露白名单指标）。
    from fastapi import Response

    from core.telemetry.metrics import METRICS

    @app.get("/metrics", include_in_schema=False)
    def metrics_endpoint(request: Request) -> Response:
        current = settings or get_settings()
        if _metrics_auth_enforced(current):
            authorized = _metrics_token_valid(request, current) or _metrics_principal_valid(
                request, current
            )
            if not authorized:
                raise HTTPException(
                    status_code=401, detail="metrics authentication required"
                )
        return Response(
            content=METRICS.render(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    # P3-T3：单页控制台（静态资源，无需构建链）。
    from pathlib import Path as _Path

    from fastapi.staticfiles import StaticFiles

    web_dir = _Path(__file__).resolve().parents[1] / "web"
    if web_dir.is_dir():
        app.mount("/console", StaticFiles(directory=str(web_dir), html=True), name="console")
    swarm_web_dir = web_dir / "swarm"
    if (settings is None or settings.swarm_enabled) and swarm_web_dir.is_dir():
        app.mount("/swarm", StaticFiles(directory=str(swarm_web_dir), html=True), name="swarm")
    # G09：React Flow 画布（Vite 构建产物）。与旧静态页并存，便于灰度切换。
    swarm_next_dir = web_dir / "swarm-react" / "dist"
    if (settings is None or settings.swarm_enabled) and swarm_next_dir.is_dir():
        app.mount(
            "/swarm-next",
            StaticFiles(directory=str(swarm_next_dir), html=True),
            name="swarm-next",
        )
    app.include_router(v1_router)

    @app.get("/healthz/db")
    async def healthz_db() -> dict[str, str]:
        current = settings or get_settings()
        if not _PROBE_CONCURRENCY.acquire(blocking=False):
            # SEC-05：探测并发已满，直接拒绝而不是排队把控制库连接池打满。
            raise HTTPException(status_code=503, detail="probe busy")
        client = MysqlClient(
            current.ro_dsn,
            database_id=current.database_id,
            read_only=True,
            connect_timeout_s=current.connect_timeout_s,
            statement_timeout_ms=current.statement_timeout_ms,
            pool_max_size=current.db_pool_max_size,
            pool_idle_timeout_s=current.db_pool_idle_timeout_s,
            ssl_ca=current.mysql_ssl_ca,
            ssl_verify_cert=current.mysql_ssl_verify_cert,
            ssl_verify_identity=current.mysql_ssl_verify_identity,
        )
        try:
            # 仅探测连通性；数据库指纹（user/database/server_version 等）一律不回显。
            client.identity()
            return {"status": "ok"}
        finally:
            client.close()
            _PROBE_CONCURRENCY.release()

    @app.get("/healthz/pg")
    async def healthz_pg() -> dict[str, str]:
        current = settings or get_settings()
        if current.pg_ro_dsn is None:
            raise ConfigError(
                "未配置 PostgreSQL LAB", details={"field": "pg_ro_dsn"}
            )
        if not _PROBE_CONCURRENCY.acquire(blocking=False):
            raise HTTPException(status_code=503, detail="probe busy")
        client = PgClient(
            current.pg_ro_dsn,
            database_id=current.pg_database_id,
            read_only=True,
            connect_timeout_s=current.connect_timeout_s,
            statement_timeout_ms=current.statement_timeout_ms,
            max_result_rows=current.max_result_rows,
            pool_max_size=current.db_pool_max_size,
            pool_idle_timeout_s=current.db_pool_idle_timeout_s,
        )
        try:
            # 仅探测连通性；数据库指纹（user/database/server_version 等）一律不回显。
            client.identity()
            return {"status": "ok"}
        finally:
            client.close()
            _PROBE_CONCURRENCY.release()


def create_app() -> FastAPI:
    """装配 FastAPI 应用：配置、状态、中间件、异常处理、路由与静态站点。"""
    settings = _load_settings()
    app = _build_fastapi(settings)
    _init_app_state(app, settings)
    _install_middlewares(app, settings)
    _install_exception_handlers(app)
    _register_routes(app, settings)
    return app


app = create_app()