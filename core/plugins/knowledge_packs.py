"""V7-05C：三层可热加载专家知识规则包 + 确定性重放版本戳（纯标准库）。

目录布局（Domain -> Framework -> Rule）::

    <root>/<domain>/<framework>/<pack>.json

单个规则包 JSON::

    {
      "pack_id": "appsec-python-core",
      "version": "1.0.0",
      "domain": "appsec",
      "framework": "python",
      "rules": [
        {"rule_id": "PY-SQLI", "title": "...", "severity": "P1",
         "patterns": ["..."], "remediation": "..."}
      ],
      "signature": "<canonical payload 的 HMAC-SHA256 hex>"
    }

设计目标：

- 核心路径零重型依赖（仅标准库 ``hashlib`` / ``hmac`` / ``json``）；
- ``reload()`` 原子替换规则快照，后续扫描立即使用新版本，无需重编 StateGraph；
- 每个包带版本号与签名，汇总成 ``versions_digest``；
- :class:`ReplayManifest` 固化 repo/db/rulepack/engine 四类摘要，支持确定性重放与差异比对。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

MANIFEST_SCHEMA_VERSION = "7.0"
SIGNATURE_FIELD = "signature"


class KnowledgePackError(ValueError):
    """知识规则包格式或内容非法。"""


class KnowledgePackSignatureError(KnowledgePackError):
    """知识规则包签名缺失、不匹配或无法校验。"""


def canonical_json(payload: Any) -> str:
    """稳定 JSON 序列化（按 key 排序、无多余空白），用于摘要与签名。"""

    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sign_rulepack_payload(payload: Mapping[str, Any], secret: str | bytes) -> str:
    """对不含 ``signature`` 字段的规则包 payload 计算 HMAC-SHA256。"""

    body = {key: value for key, value in payload.items() if key != SIGNATURE_FIELD}
    key = secret.encode("utf-8") if isinstance(secret, str) else secret
    return hmac.new(key, canonical_json(body).encode("utf-8"), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class KnowledgeRule:
    """漏洞规则层：一条可声明、可版本化、可热加载的专家规则。"""

    rule_id: str
    title: str
    severity: str = "P2"
    domain: str = ""
    framework: str = ""
    language: str = ""
    patterns: tuple[str, ...] = ()
    remediation: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "title": self.title,
            "severity": self.severity,
            "domain": self.domain,
            "framework": self.framework,
            "language": self.language,
            "patterns": list(self.patterns),
            "remediation": self.remediation,
            "metadata": dict(self.metadata),
        }

    def matches(self, text: str) -> bool:
        lowered = str(text or "").lower()
        return any(pattern.lower() in lowered for pattern in self.patterns if pattern)


@dataclass(frozen=True)
class KnowledgePack:
    """框架语言层：一个已签名、带版本号的知识包。"""

    pack_id: str
    version: str
    domain: str
    framework: str
    rules: tuple[KnowledgeRule, ...]
    signature: str = ""
    signature_verified: bool = False
    source: str = ""

    def payload(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "version": self.version,
            "domain": self.domain,
            "framework": self.framework,
            "rules": [rule.to_dict() for rule in self.rules],
        }

    def content_digest(self) -> str:
        return sha256_text(canonical_json(self.payload()))

    def version_stamp(self) -> str:
        return f"{self.pack_id}@{self.version}:{self.content_digest()}"


def _parse_rule(raw: Mapping[str, Any], *, domain: str, framework: str, source: str) -> KnowledgeRule:
    rule_id = str(raw.get("rule_id") or "").strip()
    if not rule_id:
        raise KnowledgePackError(f"规则缺少 rule_id：{source}")
    title = str(raw.get("title") or raw.get("name") or "").strip()
    if not title:
        raise KnowledgePackError(f"规则 {rule_id} 缺少 title：{source}")
    patterns = raw.get("patterns") or ()
    if isinstance(patterns, str):
        patterns = (patterns,)
    if not isinstance(patterns, (list, tuple)):
        raise KnowledgePackError(f"规则 {rule_id} 的 patterns 必须是数组：{source}")
    metadata = raw.get("metadata") or {}
    if not isinstance(metadata, Mapping):
        raise KnowledgePackError(f"规则 {rule_id} 的 metadata 必须是对象：{source}")
    return KnowledgeRule(
        rule_id=rule_id,
        title=title,
        severity=str(raw.get("severity") or "P2").upper(),
        domain=str(raw.get("domain") or domain),
        framework=str(raw.get("framework") or framework),
        language=str(raw.get("language") or ""),
        patterns=tuple(str(item) for item in patterns),
        remediation=str(raw.get("remediation") or ""),
        metadata=dict(metadata),
    )


def parse_knowledge_pack(
    payload: Mapping[str, Any],
    *,
    source: str = "<memory>",
    signing_secret: str | bytes | None = None,
    require_signature: bool = False,
) -> KnowledgePack:
    """解析并校验一个规则包 payload（可独立用于测试/发布流水线）。"""

    if not isinstance(payload, Mapping):
        raise KnowledgePackError(f"规则包必须是 JSON 对象：{source}")
    pack_id = str(payload.get("pack_id") or "").strip()
    version = str(payload.get("version") or "").strip()
    domain = str(payload.get("domain") or "").strip()
    framework = str(payload.get("framework") or "").strip()
    if not pack_id or not version or not domain or not framework:
        raise KnowledgePackError(f"规则包缺少 pack_id/version/domain/framework：{source}")
    raw_rules = payload.get("rules") or []
    if not isinstance(raw_rules, (list, tuple)) or not raw_rules:
        raise KnowledgePackError(f"规则包 {pack_id} 的 rules 不能为空：{source}")

    signature = str(payload.get(SIGNATURE_FIELD) or "").strip()
    signature_verified = False
    if signing_secret is not None:
        if not signature:
            raise KnowledgePackSignatureError(f"规则包 {pack_id} 缺少签名：{source}")
        expected = sign_rulepack_payload(payload, signing_secret)
        if not hmac.compare_digest(signature, expected):
            raise KnowledgePackSignatureError(f"规则包 {pack_id} 签名不匹配：{source}")
        signature_verified = True
    elif require_signature:
        raise KnowledgePackSignatureError(f"规则包 {pack_id} 未配置签名密钥，无法校验：{source}")
    elif signature:
        raise KnowledgePackSignatureError(
            f"规则包 {pack_id} 带签名但未配置校验密钥，拒绝静默跳过：{source}"
        )

    rules: list[KnowledgeRule] = []
    seen: set[str] = set()
    for raw in raw_rules:
        if not isinstance(raw, Mapping):
            raise KnowledgePackError(f"规则包 {pack_id} 的规则必须是对象：{source}")
        rule = _parse_rule(raw, domain=domain, framework=framework, source=source)
        if rule.rule_id in seen:
            raise KnowledgePackError(f"规则包 {pack_id} 存在重复 rule_id={rule.rule_id}: {source}")
        seen.add(rule.rule_id)
        rules.append(rule)
    return KnowledgePack(
        pack_id=pack_id,
        version=version,
        domain=domain,
        framework=framework,
        rules=tuple(rules),
        signature=signature,
        signature_verified=signature_verified,
        source=source,
    )


class KnowledgePackRegistry:
    """领域层 -> 框架语言层 -> 漏洞规则层的热加载注册表（线程安全）。"""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        signing_secret: str | bytes | None = None,
        require_signature: bool = False,
        packs: Iterable[KnowledgePack] | None = None,
    ) -> None:
        self._root = Path(root) if root is not None else None
        self._signing_secret = signing_secret
        self._require_signature = require_signature
        self._lock = threading.RLock()
        self._packs: tuple[KnowledgePack, ...] = ()
        self._rules: tuple[KnowledgeRule, ...] = ()
        self._by_id: dict[str, KnowledgeRule] = {}
        self._generation = 0
        if packs is not None:
            self._install(tuple(packs))
        elif self._root is not None:
            self.reload()

    # -- 生命周期 ------------------------------------------------------
    def reload(self) -> dict[str, Any]:
        """重新扫描目录并原子替换规则快照；失败时保留旧快照并抛出。"""

        with self._lock:
            packs = self._scan(self._root) if self._root is not None else list(self._packs)
            self._install(tuple(packs))
            return self.snapshot()

    def add_pack(self, pack: KnowledgePack) -> None:
        """运行时热添加单个规则包（等价于发布目录后 reload）。"""

        with self._lock:
            self._install(self._packs + (pack,))

    def _install(self, packs: Sequence[KnowledgePack]) -> None:
        rules: list[KnowledgeRule] = []
        by_id: dict[str, KnowledgeRule] = {}
        for pack in packs:
            for rule in pack.rules:
                if rule.rule_id in by_id:
                    raise KnowledgePackError(
                        f"规则 ID 冲突：{rule.rule_id}（{pack.pack_id}）"
                    )
                by_id[rule.rule_id] = rule
                rules.append(rule)
        self._packs = tuple(packs)
        self._rules = tuple(rules)
        self._by_id = by_id
        self._generation += 1

    def _scan(self, root: Path) -> list[KnowledgePack]:
        if not root.exists():
            raise KnowledgePackError(f"知识包目录不存在：{root}")
        if not root.is_dir():
            raise KnowledgePackError(f"知识包根路径不是目录：{root}")
        packs: list[KnowledgePack] = []
        for path in sorted(root.rglob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise KnowledgePackError(f"读取知识包失败 {path}: {exc}") from exc
            if not isinstance(payload, Mapping):
                raise KnowledgePackError(f"知识包必须是 JSON 对象：{path}")
            relative = path.relative_to(root)
            parts = relative.parts
            if len(parts) >= 2:
                payload = dict(payload)
                payload.setdefault("domain", parts[0])
                payload.setdefault("framework", parts[1] if len(parts) >= 3 else "")
            packs.append(
                parse_knowledge_pack(
                    payload,
                    source=str(path),
                    signing_secret=self._signing_secret,
                    require_signature=self._require_signature,
                )
            )
        return packs

    # -- 查询 ----------------------------------------------------------
    @property
    def generation(self) -> int:
        return self._generation

    @property
    def packs(self) -> tuple[KnowledgePack, ...]:
        return self._packs

    def rules(
        self, *, domain: str | None = None, framework: str | None = None
    ) -> tuple[KnowledgeRule, ...]:
        with self._lock:
            return tuple(
                rule
                for rule in self._rules
                if (domain is None or rule.domain == domain)
                and (framework is None or rule.framework == framework)
            )

    def resolve(self, rule_id: str) -> KnowledgeRule | None:
        with self._lock:
            return self._by_id.get(rule_id)

    def match(
        self, text: str, *, domain: str | None = None, framework: str | None = None
    ) -> tuple[KnowledgeRule, ...]:
        """按规则 patterns 对文本做确定性匹配（后续扫描热加载后立即生效）。"""

        return tuple(
            rule
            for rule in self.rules(domain=domain, framework=framework)
            if rule.matches(text)
        )

    def versions_digest(self) -> str:
        with self._lock:
            stamps = "\n".join(
                sorted(pack.version_stamp() for pack in self._packs)
            )
        return sha256_text(stamps)

    def signature_report(self) -> dict[str, int]:
        with self._lock:
            signed = sum(1 for pack in self._packs if pack.signature_verified)
            return {
                "packs": len(self._packs),
                "signature_verified": signed,
                "unsigned": len(self._packs) - signed,
            }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            domains = sorted({pack.domain for pack in self._packs})
            frameworks = sorted({pack.framework for pack in self._packs})
            return {
                "generation": self._generation,
                "packs": len(self._packs),
                "rules": len(self._rules),
                "domains": domains,
                "frameworks": frameworks,
                "versions_digest": self.versions_digest(),
                "signature": self.signature_report(),
            }


@dataclass(frozen=True)
class ReplayManifest:
    """V7-05C：确定性重放版本戳（repo / DB schema / rulepack / engine 参数）。"""

    repo_commit_hash: str
    db_schema_digest: str
    rulepack_versions_digest: str
    engine_params_digest: str
    schema_version: str = MANIFEST_SCHEMA_VERSION
    #: V8-06B：范围路由判定摘要（缺省空串保持 V7 构造与重放契约兼容）。
    scope_routing_digest: str = ""

    @classmethod
    def create(
        cls,
        *,
        repo_commit_hash: str,
        db_schema: str | bytes | None,
        rulepacks: KnowledgePackRegistry | str | None,
        engine_params: Mapping[str, Any] | None = None,
        scope_routing_digest: str = "",
    ) -> "ReplayManifest":
        if isinstance(db_schema, bytes):
            db_digest = hashlib.sha256(db_schema).hexdigest()
        elif db_schema is None:
            db_digest = "NO_DB_SCHEMA"
        else:
            db_digest = sha256_text(str(db_schema))
        if isinstance(rulepacks, KnowledgePackRegistry):
            rulepack_digest = rulepacks.versions_digest()
        elif isinstance(rulepacks, str) and rulepacks:
            rulepack_digest = rulepacks
        else:
            rulepack_digest = sha256_text(canonical_json({}))
        return cls(
            repo_commit_hash=str(repo_commit_hash or "UNKNOWN"),
            db_schema_digest=db_digest,
            rulepack_versions_digest=rulepack_digest,
            engine_params_digest=sha256_text(canonical_json(dict(engine_params or {}))),
            scope_routing_digest=str(scope_routing_digest or ""),
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "schema_version": self.schema_version,
            "repo_commit_hash": self.repo_commit_hash,
            "db_schema_digest": self.db_schema_digest,
            "rulepack_versions_digest": self.rulepack_versions_digest,
            "engine_params_digest": self.engine_params_digest,
            "scope_routing_digest": self.scope_routing_digest,
        }

    def diff(self, other: "ReplayManifest") -> dict[str, dict[str, str]]:
        """返回两次运行之间有差异的字段（确定性重放差异比对）。"""

        keys = (
            "repo_commit_hash",
            "db_schema_digest",
            "rulepack_versions_digest",
            "engine_params_digest",
            "scope_routing_digest",
        )
        changes: dict[str, dict[str, str]] = {}
        for key in keys:
            before = getattr(self, key)
            after = getattr(other, key)
            if before != after:
                changes[key] = {"before": before, "after": after}
        return changes

    def matches(self, other: "ReplayManifest") -> bool:
        return not self.diff(other)


__all__ = [
    "MANIFEST_SCHEMA_VERSION",
    "KnowledgePack",
    "KnowledgePackError",
    "KnowledgePackRegistry",
    "KnowledgePackSignatureError",
    "KnowledgeRule",
    "ReplayManifest",
    "canonical_json",
    "parse_knowledge_pack",
    "sha256_text",
    "sign_rulepack_payload",
]