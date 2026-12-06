"""V7-04C：BYOK 旧密文批量重加密 CLI（默认仅预览，``--apply`` 才写入）。

用法：
    aegisforge-kms-rotate --tenant-id tenant_local
    aegisforge-kms-rotate --tenant-id tenant_local --apply

安全口径：只输出统计摘要（扫描/轮换/跳过/失败数），绝不输出任何明文或密文。
"""

from __future__ import annotations

import argparse
import json
from typing import Sequence

from core.config import get_settings
from core.models.provider_registry import ModelProviderRepository
from core.security.kms import build_kms_provider
from database.mysql.connection import MysqlClient


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AegisForge V7.0 KMS 旧密文批量重加密（默认 dry-run）"
    )
    parser.add_argument("--tenant-id", default=None, help="租户 ID；默认取配置 default_tenant_id")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="实际写入新 revision；缺省仅预览不落库",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    kms = build_kms_provider(settings)
    if kms is None:
        print(json.dumps({"error": "KMS_NOT_CONFIGURED"}, ensure_ascii=False))
        return 1
    client = MysqlClient(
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
    repository = ModelProviderRepository(
        client,
        kms=kms,
        allowlist=settings.byok_allowed_hosts,
        allow_http=settings.byok_allow_http,
    )
    tenant_id = (args.tenant_id or settings.default_tenant_id).strip()
    summary = repository.rotate_tenant_ciphers(tenant_id, apply=bool(args.apply))
    summary["kms_current_version"] = kms.current_version
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())