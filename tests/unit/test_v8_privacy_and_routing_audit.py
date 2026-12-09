"""V8-06：上下文 Fail-Closed 守卫与不可篡改范围/裁决审计链。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from core.audit.events import AuditEventType
from core.audit.worm import LocalArchiveSink
from core.review.context_guard import ContextAccessDeniedError, ContextAccessGuard
from core.review.orchestrator import FullStackReviewHarness


def test_guard_denies_ignored_paths_and_unavailable_redaction() -> None:
    guard = ContextAccessGuard(None, aegisignore_patterns=("secrets/",))
    with pytest.raises(ContextAccessDeniedError):
        guard.guard_context({"sources": {"secrets/key.py": "secret = 1"}})

    class _BrokenClient:
        def guard_outbound(self, *_: object, **__: object) -> object:
            raise RuntimeError("redaction backend down")

    guard = ContextAccessGuard(_BrokenClient(), aegisignore_patterns=())
    with pytest.raises(ContextAccessDeniedError):
        guard.guard_context({"sources": {"app.py": "token = 'CHANGE_ME'"}})


def test_guard_passes_masked_context_and_harness_never_calls_model_on_failure(tmp_path: Path) -> None:
    (tmp_path / "api" / "x.py").parent.mkdir(parents=True)
    (tmp_path / "api" / "x.py").write_text("def f():\n    return 1\n", encoding="utf-8")

    class _GoodClient:
        def guard_outbound(self, payload: str, **_: object) -> object:
            return SimpleNamespace(
                allowed=True,
                masked_payload=payload.replace("CHANGE_ME", "[REDACTED_SECRET]"),
                audit_digest="digest",
                reason="NO_BLOCKING_POLICY_HIT",
            )

    called = {"count": 0}

    def reviewer(ctx: dict) -> list:
        called["count"] += 1
        return []

    verdict = FullStackReviewHarness(
        {"backend": reviewer},  # type: ignore[dict-item]
        context_guard=ContextAccessGuard(_GoodClient()),
    ).review(tmp_path, changed_files=["api/x.py"])
    assert called["count"] == 1
    assert verdict.review_completeness == "COMPLETE"

    class _BrokenClient:
        def guard_outbound(self, *_: object, **__: object) -> object:
            raise RuntimeError("down")

    called["count"] = 0
    verdict = FullStackReviewHarness(
        {"backend": reviewer},  # type: ignore[dict-item]
        context_guard=ContextAccessGuard(_BrokenClient()),
    ).review(tmp_path, changed_files=["api/x.py"])
    assert called["count"] == 0, "脱敏失败时模型审查器绝不能被调用"
    assert verdict.review_completeness == "INCOMPLETE_REVIEW"


def test_worm_chain_records_routing_migration_verdict_and_human_override(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "api").mkdir(parents=True)
    (repo / "database" / "migrations").mkdir(parents=True)
    (repo / "api" / "x.py").write_text(
        'def f():\n    cursor.execute("SELECT * FROM t WHERE id=" + str(1))\n',
        encoding="utf-8",
    )
    (repo / "database" / "migrations" / "001.sql").write_text(
        "ALTER TABLE users ADD COLUMN email VARCHAR(64);", encoding="utf-8"
    )
    archive_path = tmp_path / "audit.jsonl"
    archive = LocalArchiveSink(archive_path)
    harness = FullStackReviewHarness(archive=archive)
    verdict = harness.review(repo, changed_files=["api/x.py", "database/migrations/001.sql"])

    guard = ContextAccessGuard(None, archive=archive)
    guard.override_context({"sources": {}}, reason="manual reviewed", approved_by="security-owner")

    nodes = [__import__("json").loads(line) for line in archive_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    event_types = {node["records"][0]["event_type"] for node in nodes}
    required = {
        AuditEventType.SCOPE_ROUTING_DECISION.value,
        AuditEventType.MIGRATION_GATE_EVALUATED.value,
        AuditEventType.REVIEW_VERDICT_RECORDED.value,
        AuditEventType.REVIEW_CONTEXT_OVERRIDE.value,
    }
    assert required <= event_types

    last_ref = archive.append([{"event_type": "VERIFY_ANCHOR", "value": "ok"}])
    assert archive.verify(last_ref) is True

    raw = archive_path.read_text(encoding="utf-8")
    archive_path.write_text(raw.replace("manual reviewed", "tampered reviewed"), encoding="utf-8")
    assert archive.verify(last_ref) is False
    assert verdict.findings
