"""V7-06B：企业运营北极星指标（MTTR / 有效告警精确率 / 重复引入率 / 成本）。

纯计算模块，不依赖数据库；输入为任务/扫描记录，输出可 JSON 序列化快照。
没有样本时返回 ``None`` 而不是伪造 0，保持指标诚实。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping


def _to_epoch(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class KpiRecord:
    """一条任务/扫描记录（可由控制面查询结果映射而来）。"""

    task_id: str
    created_at: Any
    closed_at: Any = None
    confirmed: bool = False
    false_positive: bool = False
    fingerprint: str = ""
    scan_cost: float | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reintroduced: bool | None = None
    #: Token 字段是否真实测量过；控制库聚合没有 Token 列时必须标 False，
    #: 避免把"缺字段"当成 0 Token 写成假指标。
    tokens_measured: bool = True
    #: V8-05A：代码域与开发者反馈（旧构造方零改动）。
    domain: str = ""
    action_outcome: str = ""  # accepted | dismissed | false_positive | ""
    #: 是否来自"干净 PR"（该 PR 合入前无已知遗留缺陷）；无样本时不伪造指标。
    clean_pr: bool = False

    @classmethod
    def from_mapping(cls, row: Mapping[str, Any]) -> "KpiRecord":
        return cls(
            task_id=str(row.get("task_id") or ""),
            created_at=row.get("created_at"),
            closed_at=row.get("closed_at") or row.get("finished_at"),
            confirmed=bool(row.get("confirmed", False)),
            false_positive=bool(row.get("false_positive", False)),
            fingerprint=str(row.get("fingerprint") or ""),
            scan_cost=(
                float(row["scan_cost"])
                if row.get("scan_cost") is not None
                else None
            ),
            prompt_tokens=int(row.get("prompt_tokens") or 0),
            completion_tokens=int(row.get("completion_tokens") or 0),
            reintroduced=(
                bool(row["reintroduced"])
                if row.get("reintroduced") is not None
                else None
            ),
            domain=str(row.get("domain") or ""),
            action_outcome=str(row.get("action_outcome") or ""),
            clean_pr=bool(row.get("clean_pr", False)),
        )


class KpiCalculator:
    """确定性 KPI 计算器（无随机、无 IO）。"""

    def __init__(self, records: Iterable[KpiRecord | Mapping[str, Any]]) -> None:
        self._records = tuple(
            record if isinstance(record, KpiRecord) else KpiRecord.from_mapping(record)
            for record in records
        )

    @property
    def records(self) -> tuple[KpiRecord, ...]:
        return self._records

    def mttr_seconds(self) -> float | None:
        durations: list[float] = []
        for record in self._records:
            created = _to_epoch(record.created_at)
            closed = _to_epoch(record.closed_at)
            if created is None or closed is None:
                continue
            duration = closed - created
            if duration >= 0:
                durations.append(duration)
        if not durations:
            return None
        return round(sum(durations) / len(durations), 3)

    def precision(self) -> float | None:
        confirmed = sum(1 for record in self._records if record.confirmed)
        false_positive = sum(1 for record in self._records if record.false_positive)
        denominator = confirmed + false_positive
        if denominator == 0:
            return None
        return round(confirmed / denominator, 4)

    def reintroduction_rate(self) -> float | None:
        explicit = [record for record in self._records if record.reintroduced is not None]
        if explicit:
            repeated = sum(1 for record in explicit if record.reintroduced)
            return round(repeated / len(explicit), 4) if explicit else None
        fingerprints = [record.fingerprint for record in self._records if record.fingerprint]
        if not fingerprints:
            return None
        unique = set(fingerprints)
        repeated = {
            fingerprint
            for fingerprint in unique
            if fingerprints.count(fingerprint) > 1
        }
        return round(len(repeated) / len(unique), 4)

    def average_scan_cost(self) -> float | None:
        costs = [
            float(record.scan_cost)
            for record in self._records
            if record.scan_cost is not None
        ]
        if not costs:
            return None
        return round(sum(costs) / len(costs), 6)

    def average_total_tokens(self) -> float | None:
        totals = [
            int(record.prompt_tokens) + int(record.completion_tokens)
            for record in self._records
            if record.tokens_measured
        ]
        if not totals:
            return None
        return round(sum(totals) / len(totals), 2)

    # -- V8-05A：分域质量指标 -----------------------------------------
    def acceptance_rate(self) -> float | None:
        """开发者采纳率 = accepted / (accepted + dismissed + false_positive)。"""
        actionable = [
            record
            for record in self._records
            if record.action_outcome in {"accepted", "dismissed", "false_positive"}
        ]
        if not actionable:
            return None
        accepted = sum(1 for record in actionable if record.action_outcome == "accepted")
        return round(accepted / len(actionable), 4)

    def clean_pr_false_positive_rate(self) -> float | None:
        """干净 PR 上的误报率；没有干净 PR 样本时诚实返回 None。"""
        clean = [record for record in self._records if record.clean_pr]
        if not clean:
            return None
        false_positives = sum(
            1
            for record in clean
            if record.false_positive or record.action_outcome == "false_positive"
        )
        return round(false_positives / len(clean), 4)

    def by_domain_snapshot(self) -> dict[str, dict[str, Any]]:
        """按 backend/frontend/contract/iac/db_migration 独立汇总，互不摊平。"""
        domains = sorted({record.domain for record in self._records if record.domain})
        return {
            domain: KpiCalculator(
                [record for record in self._records if record.domain == domain]
            ).snapshot(include_by_domain=False)
            for domain in domains
        }

    def snapshot(self, *, include_by_domain: bool = True) -> dict[str, Any]:
        return {
            "sample_count": len(self._records),
            "mttr_seconds": self.mttr_seconds(),
            "precision": self.precision(),
            "reintroduction_rate": self.reintroduction_rate(),
            "average_scan_cost": self.average_scan_cost(),
            "average_total_tokens": self.average_total_tokens(),
            "acceptance_rate": self.acceptance_rate(),
            "clean_pr_false_positive_rate": self.clean_pr_false_positive_rate(),
            "by_domain": self.by_domain_snapshot() if include_by_domain else {},
        }


#: V7.0.1 HOTFIX-03：只读聚合已关闭任务（参数化 LIMIT，绝不拼接外部输入）。
CONTROL_TASKS_QUERY = (
    "SELECT task_id, created_at, finished_at, status "
    "FROM dg_system.tasks "
    "WHERE status IN ('COMPLETED', 'FAILED', 'CANCELLED') "
    "ORDER BY created_at DESC LIMIT %s"
)


def load_kpi_records_from_control_client(client: Any, *, limit: int = 1000) -> list[KpiRecord]:
    """从控制库只读聚合已关闭任务，生成可计算 MTTR 的 KPI 记录。

    口径诚实：本查询只能提供任务耗时与样本数，因此**不写** fingerprint /
    confirmed / false_positive / 成本 / Token，相关指标由 :class:`KpiCalculator`
    继续返回 ``None``，绝不把"控制库没有该字段"伪造成 0。
    """
    fetch_all = getattr(client, "fetch_all", None)
    if not callable(fetch_all):
        raise TypeError("控制库客户端必须提供只读 fetch_all(sql, params)")
    capped_limit = max(1, min(int(limit), 10_000))
    rows = fetch_all(CONTROL_TASKS_QUERY, (capped_limit,))
    records: list[KpiRecord] = []
    for row in rows or ():
        task_id = str(row.get("task_id") or "").strip()
        if not task_id:
            continue
        records.append(
            KpiRecord(
                task_id=task_id,
                created_at=row.get("created_at"),
                closed_at=row.get("finished_at"),
                tokens_measured=False,
            )
        )
    return records


class KpiStore:
    """线程安全的内存 KPI 记录仓储（供 API/Worker 装配注入）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._records: list[KpiRecord] = []

    def record(self, row: KpiRecord | Mapping[str, Any]) -> KpiRecord:
        record = row if isinstance(row, KpiRecord) else KpiRecord.from_mapping(row)
        with self._lock:
            self._records.append(record)
        return record

    def extend(self, rows: Iterable[KpiRecord | Mapping[str, Any]]) -> int:
        count = 0
        for row in rows:
            self.record(row)
            count += 1
        return count

    def clear(self) -> None:
        with self._lock:
            self._records.clear()

    def records(self) -> tuple[KpiRecord, ...]:
        with self._lock:
            return tuple(self._records)

    def snapshot(self) -> dict[str, Any]:
        return KpiCalculator(self.records()).snapshot()


__all__ = [
    "CONTROL_TASKS_QUERY",
    "KpiCalculator",
    "KpiRecord",
    "KpiStore",
    "load_kpi_records_from_control_client",
]