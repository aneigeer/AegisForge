"""P3-T2：Hybrid 检索（结构化硬过滤 + BM25 词法打分 + 可选语义融合）。

为什么不是向量检索：本环境**没有** embedding 传输（`model_role_models` 的
`embedding` 角色在注册期即被拒绝），凭空造一个"语义相似度"就是伪能力（INV-06）。
因此这里实现的是**可解释的混合检索**：

1. **结构化先筛**（交给 `MemoryConflictResolver`）：租户 / 引擎 / 版本 / Adapter /
   能力 / 环境指纹 / 风险 / 可索引 / 有效期，任一不符即出局；冲突条目同样出局；
2. **BM25 再排**：确定性 Okapi BM25（k1=1.5, b=0.75），对查询与条目 `content`
   的分词（ASCII 词 + 中文 2-gram）按词频、文档长度与逆文档频率打分；支持可选注入
   `semantic_scorer`，得分钳位到 [0.0, 1.0] 后按 `semantic_weight` 线性融合。
   无随机、无系统时钟、无外部网络、无跨调用可变缓存；同分按 `validation_level` →
   `revision` → `knowledge_id` 确定排序；
3. **防守复核**：即使上游过滤有漏，也再次校验租户/引擎/状态/两级确认，
   不满足直接以 `RETRIEVER_GUARD_*` 出局（纵深防御，不依赖单一层）。

检索结果**只是知识引用**：调用方必须把它渲染为"参考知识（不可执行）"，
不得当作工具输出或授权依据（INV-07）。
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from core.memory.models import (
    VALIDATION_LEVEL_RANK,
    KnowledgeEntry,
    KnowledgeStatus,
    MemoryQuery,
    ValidationLevel,
)
from core.memory.resolver import MemoryConflictResolver

_ASCII_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
#: 停用词极少：只去掉明显无信息量的英文词，避免把查询打成碎片。
_STOPWORDS = frozenset({"the", "and", "for", "with", "from", "that", "this", "is", "of"})

_BM25_K1 = 1.5
_BM25_B = 0.75


def _token_frequencies(text: str) -> dict[str, int]:
    """确定性词频统计：ASCII 词（≥2 字符）+ 中文 2-gram，计数保留重复出现。"""
    lowered = str(text or "").lower()
    counts: dict[str, int] = {}
    for token in _ASCII_RE.findall(lowered):
        if token in _STOPWORDS:
            continue
        counts[token] = counts.get(token, 0) + 1
    cjk = _CJK_RE.findall(lowered)
    for index in range(len(cjk) - 1):
        gram = cjk[index] + cjk[index + 1]
        counts[gram] = counts.get(gram, 0) + 1
    return counts


def tokenize(text: str) -> frozenset[str]:
    """确定性分词：ASCII 词（≥2 字符）+ 中文 2-gram。"""
    return frozenset(_token_frequencies(text))


def _flatten(value: Any) -> str:
    if isinstance(value, dict):
        return " ".join(f"{key} {_flatten(item)}" for key, item in value.items())
    if isinstance(value, (list, tuple, set)):
        return " ".join(_flatten(item) for item in value)
    return str(value)


def _clamp_weight(value: object) -> float:
    try:
        weight = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(weight):
        return 0.0
    return max(0.0, min(1.0, weight))


def _clamp_semantic(value: object) -> float:
    try:
        score = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(score):
        return 0.0
    return max(0.0, min(1.0, score))


def _bm25_score(
    matched_terms: tuple[str, ...],
    term_counts: dict[str, int],
    doc_len: int,
    idf: dict[str, float],
    avgdl: float,
) -> float:
    """标准 Okapi BM25 线性累加；空匹配/空文档直接 0.0。"""
    if not matched_terms or doc_len <= 0 or avgdl <= 0.0:
        return 0.0
    norm = _BM25_K1 * (1.0 - _BM25_B + _BM25_B * (doc_len / avgdl))
    score = 0.0
    for term in matched_terms:
        tf = term_counts.get(term, 0)
        if tf <= 0:
            continue
        score += idf.get(term, 0.0) * (tf * (_BM25_K1 + 1.0)) / (tf + norm)
    return score


@dataclass(frozen=True)
class RetrievalHit:
    """一条可引用的知识（附带打分明细，便于解释"为什么是它"）。"""

    knowledge_id: str
    revision: int
    kind: str
    validation_level: str
    db_engine: str | None
    content: dict[str, Any]
    score: float
    matched_terms: tuple[str, ...] = ()

    def as_citation(self) -> dict[str, Any]:
        """渲染给上下文/报告的最小引用形状（**不含** registry/gateway/DSN）。"""
        return {
            "knowledge_id": self.knowledge_id,
            "revision": self.revision,
            "kind": self.kind,
            "validation_level": self.validation_level,
            "db_engine": self.db_engine,
            "score": round(self.score, 4),
            "content": self.content,
        }


@dataclass(frozen=True)
class RetrievalOutcome:
    hits: tuple[RetrievalHit, ...] = ()
    excluded: tuple[tuple[str, str], ...] = ()
    considered: int = 0


@dataclass(frozen=True)
class HybridRetriever:
    """结构化过滤 + BM25 打分；无随机、无系统时钟（`now` 由调用方注入）。"""

    max_hits: int = 5
    min_score: float = 0.0
    resolver: MemoryConflictResolver = field(default_factory=MemoryConflictResolver)

    def __post_init__(self) -> None:
        if self.max_hits < 1:
            raise ValueError("max_hits 必须 >= 1")

    def search(
        self,
        *,
        query: MemoryQuery,
        entries: Sequence[KnowledgeEntry],
        now: datetime | None = None,
        semantic_scorer: Callable[[str, KnowledgeEntry], float] | None = None,
        semantic_weight: float = 0.0,
    ) -> RetrievalOutcome:
        resolution = self.resolver.resolve(query=query, entries=list(entries), now=now)
        excluded: list[tuple[str, str]] = list(resolution.excluded)

        query_terms = tokenize(query.text)
        # 先完成防守复核并在本地构建候选语料（不跨调用缓存，保证无全局可变状态）。
        candidates: list[tuple[KnowledgeEntry, dict[str, int], int]] = []
        for entry in resolution.available:
            guard = self._guard(entry, query)
            if guard is not None:
                excluded.append((entry.knowledge_id, guard))
                continue
            term_counts = _token_frequencies(_flatten(entry.content))
            candidates.append((entry, term_counts, sum(term_counts.values())))

        corpus_size = len(candidates)
        avgdl = (
            sum(doc_len for _, _, doc_len in candidates) / corpus_size
            if corpus_size
            else 0.0
        )
        # 文档频率与 IDF 仅按查询词计算；排序遍历保证浮点累加顺序确定。
        doc_freq: dict[str, int] = {}
        for _, term_counts, _ in candidates:
            for term in term_counts:
                doc_freq[term] = doc_freq.get(term, 0) + 1
        idf: dict[str, float] = {}
        for term in sorted(query_terms):
            frequency = doc_freq.get(term, 0)
            if frequency > 0:
                idf[term] = math.log(
                    1.0 + (corpus_size - frequency + 0.5) / (frequency + 0.5)
                )
            else:
                idf[term] = 0.0

        weight = _clamp_weight(semantic_weight)
        use_semantic = semantic_scorer is not None and weight > 0.0

        scored: list[RetrievalHit] = []
        for entry, term_counts, doc_len in candidates:
            matched = tuple(sorted(term for term in query_terms if term in term_counts))
            lexical = _bm25_score(matched, term_counts, doc_len, idf, avgdl)
            if use_semantic:
                try:
                    raw_semantic = semantic_scorer(query.text, entry)
                except Exception:  # noqa: BLE001 - 外部打分器异常按 0 处理，不阻断检索
                    raw_semantic = 0.0
                semantic = _clamp_semantic(raw_semantic)
                score = (1.0 - weight) * lexical + weight * semantic
            else:
                score = lexical
            if (query_terms or use_semantic) and score < self.min_score:
                excluded.append((entry.knowledge_id, "BELOW_MIN_SCORE"))
                continue
            scored.append(
                RetrievalHit(
                    knowledge_id=entry.knowledge_id,
                    revision=entry.revision,
                    kind=entry.kind.value,
                    validation_level=entry.validation_level.value,
                    db_engine=entry.db_engine,
                    content=dict(entry.content),
                    score=score,
                    matched_terms=matched,
                )
            )

        scored.sort(key=self._sort_key)
        return RetrievalOutcome(
            hits=tuple(scored[: self.max_hits]),
            excluded=tuple(excluded),
            considered=len(entries),
        )

    # ---- internals -------------------------------------------------------
    @staticmethod
    def _sort_key(hit: RetrievalHit) -> tuple[Any, ...]:
        """分数优先；同分按可信度、revision、id 确定性排序（升序 id）。"""
        return (
            -round(hit.score, 6),
            -VALIDATION_LEVEL_RANK[ValidationLevel(hit.validation_level)],
            -hit.revision,
            hit.knowledge_id,
        )

    @staticmethod
    def _guard(entry: KnowledgeEntry, query: MemoryQuery) -> str | None:
        """防守复核：上游若漏放，这里以 `RETRIEVER_GUARD_*` 出局。"""
        if entry.tenant_id != query.tenant_id:
            return "RETRIEVER_GUARD_TENANT"
        if entry.db_engine != query.db_engine:
            return "RETRIEVER_GUARD_ENGINE"
        if entry.status is not KnowledgeStatus.INDEXED:
            return "RETRIEVER_GUARD_STATUS"
        if not entry.is_multi_confirmed:
            return "RETRIEVER_GUARD_UNCONFIRMED"
        return None


__all__ = ["HybridRetriever", "RetrievalHit", "RetrievalOutcome", "tokenize"]
