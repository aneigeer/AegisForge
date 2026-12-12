"""应用配置：环境变量 / .env，密钥使用 SecretStr。"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Literal

import secrets

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from core.errors import ConfigError, SsrfBlockedError
from core.models.ssrf import validate_base_url
from database.mysql.dsn import DsnParseError, MysqlDsn, parse_mysql_dsn
from database.postgres.dsn import PgDsn, PgDsnParseError, parse_pg_dsn

_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
# 仅开发环境 fallback：进程内临时签名密钥，重启/多进程间不共享。生产必须显式配置。
_DEV_GATEWAY_KEY = secrets.token_bytes(32)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="DG_",
        case_sensitive=False,
        extra="ignore",
    )

    env: Literal["dev", "test", "prod"] = "dev"
    app_name: str = "DBGuardian"
    log_level: str = "INFO"
    log_json: bool = True

    database_id: str = Field(default="lab_mysql_01", min_length=1)

    # 只读诊断账号 DSN
    ro_dsn: SecretStr
    # 隔离沙箱写账号 DSN（仅故障注入/修复路径使用）
    rw_dsn: SecretStr

    # PostgreSQL LAB（W01 双引擎）；未配置时 PG 功能显式不可用。
    pg_database_id: str = Field(default="lab_pg_01", min_length=1)
    pg_ro_dsn: SecretStr | None = None
    pg_rw_dsn: SecretStr | None = None

    # 控制库（任务/证据/审计）独立账号；未配置时回退到 rw_dsn（仅兼容旧测试）。
    control_dsn: SecretStr | None = None

    # 仅初始化/测试清理使用；应用运行时不读取。
    admin_dsn: SecretStr | None = None

    # W03 租户/环境（W05 接入 Principal 前的服务端默认归属，不接受客户端指定）
    default_tenant_id: str = Field(default="tenant_local", min_length=1)
    default_environment_id: str = Field(default="env_mysql_local", min_length=1)
    default_pg_environment_id: str = Field(default="env_pg_local", min_length=1)
    resume_evidence_max_age_s: float = Field(default=3600.0, gt=0, le=86_400)

    connect_timeout_s: float = Field(default=5.0, gt=0, le=60)
    statement_timeout_ms: int = Field(default=30_000, ge=100, le=600_000)
    max_result_rows: int = Field(default=500, ge=1, le=100_000)

    # ---- V7-01A：数据库连接池与 MySQL TLS ------------------------------
    # 实测：每条 SQL 新建连接在本机约 35–45ms，20 条列表因此要 900ms。
    # 默认 4 = 进程内复用（取用前 ping，归还时会话重置）；置 1 回到旧语义。
    db_pool_max_size: int = Field(default=4, ge=1, le=64)
    db_pool_idle_timeout_s: float = Field(default=300.0, gt=0, le=86_400)
    # MySQL TLS：配置 CA 后新建连接启用证书校验（可选链校验/主机名校验）。
    mysql_ssl_ca: str | None = None
    mysql_ssl_verify_cert: bool = False
    mysql_ssl_verify_identity: bool = False

    # ---- V7-01B：API 网关安全中间件 ------------------------------------
    # 允许的跨域来源（逗号分隔）；空 = 不启用 CORS（生产默认禁止跨域）。
    cors_allowed_origins: Annotated[tuple[str, ...], NoDecode] = ()
    # >0 时响应附带 Strict-Transport-Security（HSTS）头。
    hsts_max_age_s: int = Field(default=0, ge=0, le=63_072_000)
    # 每分钟每来源 IP 最大请求数（0 = 不限流）；只保护登录/审批/Agent 运行端点。
    rate_limit_per_minute: int = Field(default=0, ge=0, le=1_000_000)
    # /metrics 鉴权：None = 按环境（prod 必须鉴权，dev/test 向后兼容不鉴权）。
    metrics_auth_required: bool | None = None
    # 专属 metrics 令牌（与 Principal 二选一；不得写入源码/配置文件）。
    metrics_token: SecretStr | None = None

    # ---- V7-04：沙箱 / WORM / OTLP / SIEM / KMS ------------------------------
    sandbox_runtime: Literal["auto", "docker", "podman", "dry_run"] = "auto"
    sandbox_image: str = "alpine:3.20"
    sandbox_pids_limit: int = Field(default=128, ge=16, le=4096)

    # WORM：local = 本地追加式哈希链；s3_object_lock = S3/MinIO 合规对象锁。
    worm_backend: Literal["local", "s3_object_lock"] = "local"
    worm_local_path: str = "runs/audit-archive.jsonl"
    worm_s3_endpoint: str | None = None
    worm_s3_bucket: str | None = None
    worm_s3_access_key: SecretStr | None = None
    worm_s3_secret_key: SecretStr | None = None
    worm_s3_region: str = "us-east-1"
    worm_s3_prefix: str = "audit-worm"
    worm_retention_mode: Literal["GOVERNANCE", "COMPLIANCE"] = "COMPLIANCE"
    worm_retention_days: int = Field(default=730, ge=1, le=36_500)
    worm_batch_size: int = Field(default=20, ge=1, le=1_000)
    worm_flush_interval_s: float = Field(default=5.0, gt=0, le=3_600)
    # V7-04B：有界磁盘 Spool（None = 保持纯内存、不做持久化）。
    worm_spool_dir: str | None = None
    worm_spool_max_bytes: int = Field(default=16_777_216, ge=1)

    # OTLP/HTTP JSON 导出与 SIEM Webhook（必须通过 SSRF 校验）。
    otel_exporter_otlp_endpoint: str | None = None
    otel_export_timeout_s: float = Field(default=10.0, gt=0, le=60)
    siem_webhook_url: str | None = None
    siem_webhook_secret: SecretStr | None = None
    # V7-04B：OTLP/SIEM 失败重试的有界磁盘 Spool 目录（None = 仅内存）。
    telemetry_spool_dir: str | None = None

    # KMS：local = 多版本 Fernet 信封；http_vault = 外接 Vault Transit。
    kms_provider: Literal["local", "http_vault"] = "local"
    kms_current_version: str = Field(default="v1", min_length=1, max_length=32)
    kms_key_versions: dict[str, SecretStr] = Field(default_factory=dict)
    kms_vault_url: str | None = None
    kms_vault_token: SecretStr | None = None

    @field_validator("otel_exporter_otlp_endpoint", "siem_webhook_url", "kms_vault_url")
    @classmethod
    def _validate_outbound_url(cls, value: object, info: object) -> str | None:
        """V7-04B/C：出站 URL 必须通过 SSRF 校验（DNS 解析前置于连接）。"""
        if value is None or not str(value).strip():
            return None
        data = getattr(info, "data", {}) or {}
        env = str(data.get("env", "dev"))
        allowlist = data.get("byok_allowed_hosts", ()) or ()
        # 测试/开发允许用假解析器验证结构化 URL；生产必须走真实 DNS 判定。
        resolver = None if env == "prod" else (lambda host, port: ("203.0.113.10",))
        try:
            validate_base_url(
                str(value),
                allowlist=allowlist,
                allow_http=env != "prod",
                resolver=resolver,
            )
        except SsrfBlockedError as exc:
            raise ValueError(f"出站 URL 未通过 SSRF 校验：{exc.message}") from exc
        return str(value)

    @field_validator("cors_allowed_origins", mode="before")
    @classmethod
    def _blank_cors_origins_is_empty(cls, value: object) -> object:
        """空串/None 视为禁用 CORS；逗号分隔字符串拆为 tuple。"""
        if value is None:
            return ()
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return ()
            return tuple(part.strip() for part in text.split(",") if part.strip())
        return value

    # ---- Model Gateway（W04）-----------------------------------------
    # fake：确定性桩适配器，用于测试与本地演示；openai_compat：OpenAI 兼容 HTTP 服务。
    model_provider: Literal["fake", "openai_compat", "disabled"] = "fake"
    model_name: str = "fake-diagnostic-1"
    model_base_url: str | None = None
    model_api_key: SecretStr | None = None
    model_timeout_s: float = Field(default=30.0, gt=0, le=300)
    model_max_tokens: int = Field(default=1024, ge=1, le=32_768)
    # P1-T1 角色路由：{"planner": "...", "classifier": "...", "evaluator": "..."}。
    # 未列出的角色回落到 `model_name`；`embedding` 暂无 HTTP 传输实现，映射即报错。
    model_role_models: dict[str, str] = Field(default_factory=dict)
    # 计价（每 1K token，美元）。未配置 → 成本恒 None（**不估算**，INV-06）。
    model_input_price_per_1k: float | None = Field(default=None, ge=0)
    model_output_price_per_1k: float | None = Field(default=None, ge=0)
    # 结构化输出是否下发 `json_schema`（严格模式）。端点不支持时置 false 退回
    # `json_object`；Pydantic 校验在两种模式下都生效。
    @field_validator(
        "secret_master_key",
        "model_base_url",
        "model_api_key",
        "model_input_price_per_1k",
        "model_output_price_per_1k",
        "byok_max_calls_per_task",
        "byok_max_tokens_per_task",
        mode="before",
    )
    @classmethod
    def _blank_master_key_is_none(cls, value: object) -> object:
        """空串视为"未配置"：兼容直接复制 `.env.example` 的空值行并避免整型/密钥校验报错。"""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    model_use_json_schema: bool = True
    # P2-T1：流式读取。本地单 worker 端点上，非流式请求在超时后仍会继续生成并阻塞队列；
    # 评测/长输出场景建议开启（超时即断连、端点中止生成）。
    model_stream: bool = False

    # ---- P1-BYOK：租户级供应商 --------------------------------
    # 主密钥用于 Fernet 加密 BYOK api_key；未配置时供应商管理端点返回 SECRET_KEY_MISSING。
    secret_master_key: SecretStr | None = None
    # SSRF：允许 http（仅 dev）与显式 allowlist 主机（运维声明，不自动放行私网）。
    byok_allow_http: bool = False
    byok_allowed_hosts: Annotated[tuple[str, ...], NoDecode] = ()
    # 每租户默认配额（None = 不限；可按租户在供应商记录外另行覆盖，当前取全局默认）。
    byok_max_calls_per_task: int | None = None
    byok_max_tokens_per_task: int | None = None

    @field_validator("byok_allowed_hosts", mode="before")
    @classmethod
    def _blank_allowed_hosts_is_empty(cls, value: object) -> object:
        """空串/None 视为空白名单；逗号分隔字符串拆为 tuple，避免 .env 空值解析失败。"""
        if value is None:
            return ()
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return ()
            return tuple(part.strip() for part in text.split(",") if part.strip())
        return value

    # ---- P3-T2：任务后知识沉淀 --------------------------------
    # 默认关闭：开启后每次诊断结束会生成一条 PROPOSED 草稿（仍需两级人工确认才可检索）。
    memory_auto_draft: bool = False

    # ---- Agent Loop 预算（W04）---------------------------------------
    # P6-T1：inline=进程内只读连接（开发/单测默认）；remote_worker=API 只写控制库派发队列，
    # 由独立 Worker 在 lab_net 执行只读工具并脱敏回传，实现 API 零 lab_net 网络隔离。
    agent_execution_mode: Literal["inline", "remote_worker"] = "inline"
    agent_dispatch_timeout_s: float = Field(default=30.0, gt=0, le=300)
    trajectory_dir: str = "runs"
    agent_max_steps: int = Field(default=8, ge=1, le=50)
    agent_max_tool_calls: int = Field(default=10, ge=1, le=50)
    agent_max_model_calls: int = Field(default=20, ge=1, le=100)
    agent_max_tokens: int = Field(default=20_000, ge=0)
    agent_max_seconds: float = Field(default=300.0, gt=0, le=3_600)
    agent_max_duplicate_calls: int = Field(default=2, ge=1, le=10)
    agent_no_progress_threshold: int = Field(default=2, ge=1, le=10)
    # G23：小模型档位的跨维度观测步数强化。默认 0 = 保持通用提示行为；
    # 显式配置 >0 时才要求“stop 前至少完成 N 次不同维度只读观测”。
    agent_planner_cross_domain_min_observations: int = Field(
        default=0, ge=0, le=5
    )
    recover_on_startup: bool = True
    # 启动恢复护栏：单次启动最多恢复多少任务、最多花多少秒（防止历史积压拖垮启动）。
    recover_max_tasks: int = Field(default=100, ge=1, le=10_000)
    recover_budget_s: float = Field(default=10.0, gt=0, le=300)

    # ---- 蜂群总开关 --------------------------------------------------
    # 关闭时不注册 /v1/swarm 路由、不挂载 /swarm 画布，控制面回到非蜂群模式。
    # 后台 swarmd 容器需运维侧同步停止（或使用 compose profile），否则仍会调度。
    swarm_enabled: bool = True

    # ---- 蜂群 SLA / 自动授信（Wave 4）--------------------------------
    # SLA 目标只用于月报的"是否达标"判定，不改变任何运行时行为。
    swarm_sla_target: float = Field(default=0.99, gt=0, le=1)
    # L3/L4 自动授信默认**关闭**：即使 Mission 策略里写了 auto_approve，
    # 没有这个总开关也只记录请求并拒绝，绝不自动批准写操作。
    swarm_auto_approve_enabled: bool = False

    # ---- W05 身份认证与策略底座 -------------------------------------
    # SEC-01：默认改为 token（fail closed）。dev_local 仅开发/测试显式开启，
    # 且默认只允许回环来源（见 dev_local_allow_remote）。历史默认 dev_local 会让
    # "忘记配置"直接等于匿名 Administrator。
    # token：Bearer Token（本地账户登录签发），生产环境必须使用。
    auth_mode: Literal["dev_local", "token", "oidc"] = "token"
    # SEC-01：dev_local 默认只允许回环来源（127.0.0.1/::1/localhost/TestClient）。
    # 非回环请求一律拒绝，避免"忘配 DG_ENV=prod"时把 Administrator 暴露到网络。
    # 仅在明确知情的情况下置 true（如容器内反向代理调试），启动会打安全告警。
    dev_local_allow_remote: bool = False
    # ---- P4-T1：OIDC / SSO --------------------------------------
    # 授权仍只来自 DB（memberships）；以下仅决定"令牌怎么验"。
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_jwks_uri: str | None = None
    oidc_leeway_s: int = Field(default=60, ge=0, le=600)
    oidc_jwks_ttl_s: int = Field(default=300, ge=30, le=3600)
    auth_token_ttl_s: float = Field(default=3600.0, gt=0, le=604_800)
    # G21：登录同时写 httpOnly Cookie，前端无需把 token 放进 localStorage。
    auth_cookie_enabled: bool = True
    auth_cookie_name: str = "dg_session"
    auth_token_max_ttl_s: float = Field(default=86_400.0, gt=0, le=604_800)
    # 安全审计（认证/账号/权限/配置）写失败时的策略：
    # None = 按环境（prod fail-closed，dev/test 仅告警）；显式 true/false 可覆盖。
    security_audit_fail_closed: bool | None = None
    # M-5：登录失败节流（进程内；多副本需 Redis 实现同一接口）。
    login_max_failures_per_identity: int = Field(default=5, ge=1, le=100)
    login_max_failures_per_ip: int = Field(default=20, ge=1, le=1000)
    login_failure_window_s: float = Field(default=300.0, gt=0, le=86_400)
    login_lockout_s: float = Field(default=900.0, gt=0, le=86_400)
    # M-1：是否强制 Administrator 启用 MFA。默认 false，避免升级即锁死现有管理员；
    # 生产建议在完成注册后置 true（启动配置审计会记录该值）。
    mfa_required_for_admin: bool = False
    # Gateway 执行信封 HMAC 密钥；生产环境必填，开发环境可临时生成进程内密钥。
    gateway_signing_key: SecretStr | None = None
    gateway_envelope_ttl_s: float = Field(default=60.0, gt=0, le=600)
    worker_lease_ttl_s: float = Field(default=30.0, gt=0, le=600)
    worker_heartbeat_interval_s: float = Field(default=10.0, gt=0, le=300)
    policy_version: str = Field(default="w06-v1", min_length=1, max_length=64)

    # ---- W06 审批事务与追加式审计 -------------------------------------
    # 审批有效期：默认 30 分钟、上限 120 分钟（LAB 阶段决策）。
    # 有效期比较只使用服务端时间，不接受客户端时间。
    approval_ttl_s: float = Field(default=1800.0, gt=0, le=7200)
    approval_max_ttl_s: float = Field(default=7200.0, gt=0, le=7200)
    # 操作摘要算法版本；变更视为不兼容变更（旧审批全部失效）。
    action_digest_version: str = Field(default="w06-v1", min_length=1, max_length=64)

    # ---- W07 收口：独立 Worker 载体（process carrier）------------------
    # Worker 身份用于租约归属与审计；多副本部署时必须保证全局唯一。
    worker_id: str = Field(default="worker_local_01", min_length=1, max_length=128)
    # 空闲轮询间隔；只有"没有候选"时才等待这么久，不会推迟已就绪的执行。
    worker_poll_interval_s: float = Field(default=5.0, gt=0, le=300)
    # 优雅停机窗口：收到 SIGTERM 后等待在途工具返回的上限。
    # 必须 >= 单次工具 timeout（写工具 timeout_ms=5000，即 5s），
    # 否则"优雅"停机可能在写到一半时切断连接，制造未知结果。
    worker_shutdown_grace_s: float = Field(default=30.0, gt=0, le=300)
    # 默认固定为 1：跨任务并发会放大 R2 写风险，必须显式打开多并发开关
    # （`worker_multi_concurrency_enabled`）并通过资产级写锁/fencing_token 评审。
    worker_max_concurrency: int = Field(default=1, ge=1, le=64)
    worker_multi_concurrency_enabled: bool = False
    # 执行主体（写入信封的 `actor_user_id`）：默认取审批的 `requested_by`。
    # 本项仅作显式覆盖/兜底（审批申请人字段为空时），**不用于**"换个主体重试"——
    # 审批消费用的是服务端构造的 `worker:<id>` 主体，与 actor 无关。
    worker_actor_user_id: str = Field(
        default="system:worker", min_length=1, max_length=64
    )

    # ---- W08 独立验证与恢复：核对调度与性能采样 ------------------------
    # Reconciler 扫描间隔：Worker 每周期调用一次 sweep，不推迟已就绪执行。
    reconcile_interval_s: float = Field(default=60.0, gt=0, le=3600)
    # 只核对「早于该窗口」的未知结果任务，避免把刚写入的在途任务误判为 UNKNOWN。
    reconcile_older_than_s: float = Field(default=60.0, gt=0, le=3600)
    # 性能统计采样数（P50/P95 的 N）。ge=1 保证配置层不出现 N=0；
    # 运行期 percentile([]) 的「N=0 抛 REQUEST_INVALID」由调用侧（T02 perf）校验。
    verification_perf_samples: int = Field(default=5, ge=1, le=50)

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        upper = value.upper()
        if upper not in _LOG_LEVELS:
            raise ValueError("log_level 必须是 DEBUG/INFO/WARNING/ERROR/CRITICAL")
        return upper

    @field_validator("ro_dsn", "rw_dsn")
    @classmethod
    def _validate_dsn(cls, value: SecretStr) -> SecretStr:
        try:
            parse_mysql_dsn(value.get_secret_value())
        except DsnParseError as exc:
            raise ValueError(str(exc)) from exc
        return value

    @field_validator("pg_ro_dsn", "pg_rw_dsn")
    @classmethod
    def _validate_pg_dsn(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None or not value.get_secret_value().strip():
            return None
        try:
            parse_pg_dsn(value.get_secret_value())
        except PgDsnParseError as exc:
            raise ValueError(str(exc)) from exc
        return value

    @field_validator("control_dsn", "admin_dsn")
    @classmethod
    def _validate_control_dsn(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None or not value.get_secret_value().strip():
            return None
        try:
            parse_mysql_dsn(value.get_secret_value())
        except DsnParseError as exc:
            raise ValueError(str(exc)) from exc
        return value

    @model_validator(mode="after")
    def _validate_security_mode(self) -> "Settings":
        if self.auth_token_ttl_s > self.auth_token_max_ttl_s:
            raise ValueError("auth_token_ttl_s 不能超过 auth_token_max_ttl_s")
        if self.approval_ttl_s > self.approval_max_ttl_s:
            raise ValueError("approval_ttl_s 不能超过 approval_max_ttl_s")
        # SEC-01：`dev_local_allow_remote` 只在 dev_local 下有语义。
        # 遗留开关若在 token/oidc 下仍为 true，说明部署配置未清理干净，直接拒绝启动，
        # 避免"以为已经切到 token、实际仍保留远程放行开关"的配置漂移。
        if self.auth_mode != "dev_local" and self.dev_local_allow_remote:
            raise ValueError(
                "dev_local_allow_remote 仅在 auth_mode=dev_local 时允许；"
                "请删除该开关或改回回环访问"
            )
        if self.auth_mode == "oidc":
            missing = [
                name
                for name, value in (
                    ("oidc_issuer", self.oidc_issuer),
                    ("oidc_audience", self.oidc_audience),
                    ("oidc_jwks_uri", self.oidc_jwks_uri),
                )
                if not str(value or "").strip()
            ]
            if missing:
                raise ValueError(f"auth_mode=oidc 需要配置：{', '.join(missing)}")
        if self.env == "prod":
            if self.auth_mode not in {"token", "oidc"}:
                raise ValueError("生产环境禁止 dev_local 认证绕过")
            if self.gateway_signing_key is None or not self.gateway_signing_key.get_secret_value().strip():
                raise ValueError("生产环境必须配置 gateway_signing_key")
            # SEC-08：生产必须开启限流，否则登录/审批等敏感端点无暴力破解阈值。
            if self.rate_limit_per_minute <= 0:
                raise ValueError(
                    "生产环境必须开启限流：rate_limit_per_minute 需 > 0"
                    "（例如 DG_RATE_LIMIT_PER_MINUTE=120）"
                )
            # M-24：生产必须下发 HSTS；仅靠反代配置容易漏。
            if self.hsts_max_age_s <= 0:
                raise ValueError(
                    "生产环境必须配置 HSTS：DG_HSTS_MAX_AGE_S 需 > 0"
                    "（例如 31536000）"
                )
        self._validate_v704_options()
        return self

    def _validate_v704_options(self) -> None:
        """V7-04：WORM/Object Lock 与 KMS 的合规配置校验（fail closed）。"""

        if self.worm_backend == "s3_object_lock":
            missing = [
                name
                for name, value in (
                    ("worm_s3_endpoint", self.worm_s3_endpoint),
                    ("worm_s3_bucket", self.worm_s3_bucket),
                    ("worm_s3_access_key", self.worm_s3_access_key),
                    ("worm_s3_secret_key", self.worm_s3_secret_key),
                )
                if value is None or not str(
                    value.get_secret_value() if hasattr(value, "get_secret_value") else value
                ).strip()
            ]
            if missing:
                raise ValueError(f"worm_backend=s3_object_lock 需要配置：{', '.join(missing)}")
            if (
                self.worm_retention_mode == "COMPLIANCE"
                and self.worm_retention_days < 730
            ):
                raise ValueError(
                    "S3 Object Lock COMPLIANCE 模式 retention_days 必须 >= 730 天"
                )
        if self.kms_provider == "http_vault":
            missing_kms = [
                name
                for name, value in (
                    ("kms_vault_url", self.kms_vault_url),
                    ("kms_vault_token", self.kms_vault_token),
                )
                if value is None or not str(
                    value.get_secret_value() if hasattr(value, "get_secret_value") else value
                ).strip()
            ]
            if missing_kms:
                raise ValueError(f"kms_provider=http_vault 需要配置：{', '.join(missing_kms)}")

    @property
    def security_audit_required(self) -> bool:
        """安全审计是否 fail-closed：生产默认是，dev/test 默认仅告警。"""
        if self.security_audit_fail_closed is None:
            return self.env == "prod"
        return bool(self.security_audit_fail_closed)

    def gateway_key(self) -> bytes:
        """返回 Gateway 信封签名密钥；开发环境未配置时使用进程内临时密钥。"""
        if self.gateway_signing_key is not None:
            value = self.gateway_signing_key.get_secret_value().strip()
            if value:
                return value.encode("utf-8")
        if self.auth_mode == "oidc":
            missing = [
                name
                for name, value in (
                    ("oidc_issuer", self.oidc_issuer),
                    ("oidc_audience", self.oidc_audience),
                    ("oidc_jwks_uri", self.oidc_jwks_uri),
                )
                if not str(value or "").strip()
            ]
            if missing:
                raise ValueError(f"auth_mode=oidc 需要配置：{', '.join(missing)}")
        if self.env == "prod":
            raise ConfigError(
                "生产环境缺少 Gateway 签名密钥", details={"field": "gateway_signing_key"}
            )
        return _DEV_GATEWAY_KEY

    def ro_mysql_dsn(self) -> MysqlDsn:
        return parse_mysql_dsn(self.ro_dsn.get_secret_value())

    def rw_mysql_dsn(self) -> MysqlDsn:
        return parse_mysql_dsn(self.rw_dsn.get_secret_value())

    def pg_ro_pg_dsn(self) -> PgDsn | None:
        if self.pg_ro_dsn is None:
            return None
        return parse_pg_dsn(self.pg_ro_dsn.get_secret_value())

    def pg_rw_pg_dsn(self) -> PgDsn | None:
        if self.pg_rw_dsn is None:
            return None
        return parse_pg_dsn(self.pg_rw_dsn.get_secret_value())

    def control_mysql_dsn(self) -> MysqlDsn:
        if self.control_dsn is None:
            raise ConfigError(
                "未配置控制库账号，禁止回退到沙箱写账号",
                details={"field": "control_dsn"},
            )
        return parse_mysql_dsn(self.control_dsn.get_secret_value())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        # 只暴露字段名，绝不回显字段取值（可能包含 DSN 密码）。
        fields = sorted({".".join(str(part) for part in err["loc"]) for err in exc.errors()})
        raise ConfigError(
            "环境配置缺失或非法；请复制 .env.example 为 .env 并填写",
            details={"fields": fields},
        ) from None
