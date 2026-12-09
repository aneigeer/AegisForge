"""企业级全栈代码审查 Harness（V8）。

本子域与运维四域插件（``database/k8s/host/appsec``）完全隔离：
这里定义的是**代码审查**域（backend/frontend/contract/iac/db_migration）
与独立编排器，不进入 ``KNOWN_DOMAINS`` / ``/v1/secops/plugins`` 合同。
"""

from __future__ import annotations

from core.review.scope_router import (
    DOMAIN_REVIEWERS,
    REVIEW_DOMAIN_BACKEND,
    REVIEW_DOMAIN_CONTRACT,
    REVIEW_DOMAIN_DB_MIGRATION,
    REVIEW_DOMAIN_FRONTEND,
    REVIEW_DOMAIN_IAC,
    REVIEW_DOMAINS,
    ScopeRoutingDecision,
    expand_contract_scope,
    route_scope,
)

__all__ = [
    "DOMAIN_REVIEWERS",
    "REVIEW_DOMAIN_BACKEND",
    "REVIEW_DOMAIN_CONTRACT",
    "REVIEW_DOMAIN_DB_MIGRATION",
    "REVIEW_DOMAIN_FRONTEND",
    "REVIEW_DOMAIN_IAC",
    "REVIEW_DOMAINS",
    "ScopeRoutingDecision",
    "expand_contract_scope",
    "route_scope",
]
