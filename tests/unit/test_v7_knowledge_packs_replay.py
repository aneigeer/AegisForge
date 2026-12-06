"""V7-05C 单测：三层热加载知识包、版本签名与 ReplayManifest 确定性重放。"""

from __future__ import annotations

import json

import pytest

from core.plugins.knowledge_packs import (
    KnowledgePackError,
    KnowledgePackRegistry,
    KnowledgePackSignatureError,
    ReplayManifest,
    parse_knowledge_pack,
    sign_rulepack_payload,
)

SECRET = "unit-test-rulepack-secret"


def _payload(*, version: str = "1.0.0", extra_rule: bool = False) -> dict:
    rules = [
        {
            "rule_id": "PY-SQLI",
            "title": "Python 字符串拼接 SQL",
            "severity": "P1",
            "patterns": ["execute(\"SELECT", "execute('SELECT"],
            "remediation": "使用参数化查询",
        }
    ]
    if extra_rule:
        rules.append(
            {
                "rule_id": "PY-CMDI",
                "title": "shell=True 命令注入",
                "severity": "P1",
                "patterns": ["shell=true", "os.system("],
                "remediation": "使用参数数组并禁止 shell",
            }
        )
    return {
        "pack_id": "appsec-python-core",
        "version": version,
        "domain": "appsec",
        "framework": "python",
        "rules": rules,
    }


def _write_pack(root, payload: dict, *, relative: str = "appsec/python/core.json") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    body = dict(payload)
    body["signature"] = sign_rulepack_payload(payload, SECRET)
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")


def _registry(root) -> KnowledgePackRegistry:
    return KnowledgePackRegistry(root, signing_secret=SECRET)


def test_knowledge_pack_loads_layered_domain_framework_rule(tmp_path) -> None:
    _write_pack(tmp_path, _payload())
    registry = _registry(tmp_path)
    snapshot = registry.snapshot()
    assert snapshot["domains"] == ["appsec"]
    assert snapshot["frameworks"] == ["python"]
    assert snapshot["rules"] == 1
    assert snapshot["signature"]["signature_verified"] == 1
    rule = registry.resolve("PY-SQLI")
    assert rule is not None
    assert rule.domain == "appsec" and rule.framework == "python"
    assert registry.match("cursor.execute(\"SELECT * FROM users\")")[0].rule_id == "PY-SQLI"


def test_hot_reload_takes_effect_for_later_scans_and_changes_digest(tmp_path) -> None:
    _write_pack(tmp_path, _payload())
    registry = _registry(tmp_path)
    before_digest = registry.versions_digest()
    assert registry.resolve("PY-CMDI") is None

    _write_pack(tmp_path, _payload(version="1.0.1", extra_rule=True))
    snapshot = registry.reload()

    assert snapshot["generation"] >= 2
    assert registry.versions_digest() != before_digest
    assert registry.resolve("PY-CMDI") is not None
    assert registry.match("subprocess.run(cmd, shell=True)")[0].rule_id == "PY-CMDI"
    assert registry.snapshot()["signature"]["signature_verified"] == 1


def test_signature_tamper_and_missing_signature_fail_closed(tmp_path) -> None:
    payload = _payload()
    path = tmp_path / "appsec" / "python" / "core.json"
    path.parent.mkdir(parents=True)
    tampered = dict(payload)
    tampered["signature"] = "0" * 64
    path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(KnowledgePackSignatureError):
        _registry(tmp_path)

    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(KnowledgePackSignatureError):
        KnowledgePackRegistry(tmp_path, require_signature=True)


def test_duplicate_and_malformed_rules_are_rejected() -> None:
    payload = _payload(extra_rule=True)
    payload["rules"].append(dict(payload["rules"][0]))
    with pytest.raises(KnowledgePackError):
        parse_knowledge_pack(payload)

    missing_title = _payload()
    missing_title["rules"][0]["title"] = ""
    with pytest.raises(KnowledgePackError):
        parse_knowledge_pack(missing_title)


def test_replay_manifest_is_deterministic_and_diffs(tmp_path) -> None:
    _write_pack(tmp_path, _payload())
    registry = _registry(tmp_path)
    params = {"dpi": 96, "max_pages": 10}
    first = ReplayManifest.create(
        repo_commit_hash="a58f961",
        db_schema="CREATE TABLE customers (id INT, email VARCHAR(255));",
        rulepacks=registry,
        engine_params=params,
    )
    again = ReplayManifest.create(
        repo_commit_hash="a58f961",
        db_schema="CREATE TABLE customers (id INT, email VARCHAR(255));",
        rulepacks=registry,
        engine_params=params,
    )
    assert first.to_dict() == again.to_dict()
    assert first.matches(again) is True
    assert first.diff(again) == {}

    changed = ReplayManifest.create(
        repo_commit_hash="e836881",
        db_schema="CREATE TABLE customers (id INT, email VARCHAR(255), phone VARCHAR(20));",
        rulepacks=registry.versions_digest(),
        engine_params={"dpi": 72, "max_pages": 10},
    )
    changes = first.diff(changed)
    assert set(changes) == {
        "repo_commit_hash",
        "db_schema_digest",
        "engine_params_digest",
    }
    assert changes["repo_commit_hash"]["before"] == "a58f961"
    assert changes["repo_commit_hash"]["after"] == "e836881"
    assert first.matches(changed) is False

    _write_pack(tmp_path, _payload(version="2.0.0", extra_rule=True))
    registry.reload()
    new_rules = ReplayManifest.create(
        repo_commit_hash="a58f961",
        db_schema="CREATE TABLE customers (id INT, email VARCHAR(255));",
        rulepacks=registry,
        engine_params=params,
    )
    assert new_rules.rulepack_versions_digest != first.rulepack_versions_digest
    assert "rulepack_versions_digest" in first.diff(new_rules)


def test_replay_manifest_without_db_schema_is_honest() -> None:
    manifest = ReplayManifest.create(
        repo_commit_hash="abc123",
        db_schema=None,
        rulepacks=None,
        engine_params={},
    )
    assert manifest.db_schema_digest == "NO_DB_SCHEMA"
    assert manifest.to_dict()["schema_version"] == "7.0"