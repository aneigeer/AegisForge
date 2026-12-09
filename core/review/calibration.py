"""V8-05C：开发者反馈回流、精确率/召回率/Wilson 置信区间与 Probation 闭环。

纯标准库 + JSON 文件持久化；PROBATION 规则只保留内部观测，不进入阻断与
对外 PR 评论，直到人工校准恢复 ACTIVE。
"""

from __future__ import annotations

import json
import math
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

ACTION_ACCEPTED = "ACCEPTED"
ACTION_DISMISSED = "DISMISSED"
ACTION_FALSE_POSITIVE = "FALSE_POSITIVE"
VALID_ACTIONS = frozenset({ACTION_ACCEPTED, ACTION_DISMISSED, ACTION_FALSE_POSITIVE})
VALID_TRUTH = frozenset({"TP", "FP", "FN", "TN"})


@dataclass(frozen=True)
class FeedbackRecord:
    rule_id: str
    action: str
    truth_label: str = ""
    workflow_run_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RuleStats:
    rule_id: str
    samples: int
    tp: int
    fp: int
    fn: int
    tn: int
    precision: float | None
    recall: float | None
    false_positive_rate: float | None
    wilson95: tuple[float, float] | None
    status: str
    consecutive_false_positives: int


def wilson_interval(successes: int, trials: int, *, z: float = 1.96) -> tuple[float, float] | None:
    """Wilson Score 95% 置信区间；无样本返回 None（不伪造 0）。"""
    if trials <= 0:
        return None
    phat = successes / trials
    denominator = 1 + z * z / trials
    centre = (phat + z * z / (2 * trials)) / denominator
    margin = (
        z
        * math.sqrt(phat * (1 - phat) / trials + z * z / (4 * trials * trials))
        / denominator
    )
    return (round(max(0.0, centre - margin), 4), round(min(1.0, centre + margin), 4))


class RuleCalibrationStore:
    """线程安全反馈仓储；状态变化可同步到知识包规则的 metadata。"""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        min_samples: int = 5,
        fpr_threshold: float = 0.4,
        consecutive_fp_threshold: int = 3,
    ) -> None:
        self._path = Path(path) if path is not None else None
        self._min_samples = max(1, int(min_samples))
        self._fpr_threshold = float(fpr_threshold)
        self._consecutive_fp = max(1, int(consecutive_fp_threshold))
        self._lock = threading.RLock()
        self._feedback: list[FeedbackRecord] = []
        self._status_overrides: dict[str, str] = {}
        self._observations: dict[str, int] = {}
        #: V8.1：记录 Probation 触发原因，避免只留状态不留证据。
        self._reasons: dict[str, str] = {}
        if self._path is not None and self._path.is_file():
            self._load()

    # -- 反馈与状态 ------------------------------------------------------
    def record_feedback(
        self,
        rule_id: str,
        action: str,
        *,
        truth_label: str = "",
        workflow_run_id: str = "",
    ) -> FeedbackRecord:
        normalized = str(action).upper()
        if normalized not in VALID_ACTIONS:
            raise ValueError(f"不支持的反馈动作：{action}")
        truth = str(truth_label).upper()
        if truth and truth not in VALID_TRUTH:
            raise ValueError(f"不支持的真值标签：{truth_label}")
        record = FeedbackRecord(rule_id, normalized, truth, workflow_run_id)
        with self._lock:
            self._feedback.append(record)
            self._persist()
        return record

    def record_observation(self, rule_id: str) -> int:
        """PROBATION 期间的内部观测计数（不计入对外评论）。"""
        with self._lock:
            self._observations[rule_id] = self._observations.get(rule_id, 0) + 1
            return self._observations[rule_id]

    def restore(self, rule_id: str) -> None:
        """人工校准恢复 ACTIVE。"""
        with self._lock:
            self._status_overrides[rule_id] = "ACTIVE"
            self._reasons[rule_id] = "MANUAL_RESTORE"
            self._persist()

    def set_probation(self, rule_id: str, *, reason: str = "MANUAL") -> None:
        with self._lock:
            self._status_overrides[rule_id] = "PROBATION"
            self._reasons[rule_id] = str(reason or "MANUAL")[:200]
            self._persist()

    def reason(self, rule_id: str) -> str:
        """返回当前抑制/恢复原因（内部观测，不对外发布）。"""
        with self._lock:
            return self._reasons.get(rule_id, "")

    def status(self, rule_id: str) -> str:
        with self._lock:
            override = self._status_overrides.get(rule_id)
            if override:
                return override
            stats = self._compute(rule_id)
            probation = (
                stats.samples >= self._min_samples
                and stats.false_positive_rate is not None
                and stats.false_positive_rate > self._fpr_threshold
            ) or stats.consecutive_false_positives >= self._consecutive_fp
            return "PROBATION" if probation else "ACTIVE"

    def should_suppress(self, rule_id: str) -> bool:
        return self.status(rule_id) == "PROBATION"

    def suppressed_rules(self) -> tuple[str, ...]:
        with self._lock:
            ids = {record.rule_id for record in self._feedback}
            ids.update(self._status_overrides)
            return tuple(sorted(rule_id for rule_id in ids if self.should_suppress(rule_id)))

    def stats(self, rule_id: str) -> RuleStats:
        with self._lock:
            return self._compute(rule_id)

    def bind_suppression(self, registry: Any) -> int:
        """把 PROBATION 状态同步到知识包规则 metadata（不改变规则正文）。"""
        count = 0
        for rule_id in self.suppressed_rules():
            rule = registry.resolve(rule_id) if hasattr(registry, "resolve") else None
            if rule is not None and hasattr(rule, "metadata"):
                rule.metadata["status"] = "PROBATION"
                count += 1
        return count

    # -- internals ------------------------------------------------------
    def _compute(self, rule_id: str) -> RuleStats:
        records = [record for record in self._feedback if record.rule_id == rule_id]
        tp = fp = fn = tn = 0
        consecutive_fp = 0
        for record in records:
            truth = record.truth_label or {
                ACTION_ACCEPTED: "TP",
                ACTION_DISMISSED: "TN",
                ACTION_FALSE_POSITIVE: "FP",
            }[record.action]
            if truth == "TP":
                tp += 1
                consecutive_fp = 0
            elif truth == "FP":
                fp += 1
                consecutive_fp += 1
            elif truth == "FN":
                fn += 1
                consecutive_fp = 0
            else:
                tn += 1
                consecutive_fp = 0
        precision = round(tp / (tp + fp), 4) if tp + fp else None
        recall = round(tp / (tp + fn), 4) if tp + fn else None
        fpr = round(fp / (tp + fp + tn + fn), 4) if records else None
        override = self._status_overrides.get(rule_id, "")
        status = override or (
            "PROBATION"
            if (
                len(records) >= self._min_samples and fpr is not None and fpr > self._fpr_threshold
            )
            or consecutive_fp >= self._consecutive_fp
            else "ACTIVE"
        )
        return RuleStats(
            rule_id=rule_id,
            samples=len(records),
            tp=tp,
            fp=fp,
            fn=fn,
            tn=tn,
            precision=precision,
            recall=recall,
            false_positive_rate=fpr,
            wilson95=wilson_interval(tp, tp + fp),
            status=status,
            consecutive_false_positives=consecutive_fp,
        )

    def _load(self) -> None:
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))  # type: ignore[union-attr]
        except (OSError, json.JSONDecodeError):
            return
        self._feedback = [
            FeedbackRecord(
                str(item.get("rule_id", "")),
                str(item.get("action", "")),
                str(item.get("truth_label", "")),
                str(item.get("workflow_run_id", "")),
            )
            for item in payload.get("feedback", [])
            if isinstance(item, Mapping)
        ]
        self._status_overrides = {
            str(key): str(value) for key, value in (payload.get("status_overrides") or {}).items()
        }
        self._observations = {
            str(key): int(value) for key, value in (payload.get("observations") or {}).items()
        }
        self._reasons = {
            str(key): str(value) for key, value in (payload.get("reasons") or {}).items()
        }

    def _persist(self) -> None:
        if self._path is None:
            return
        payload = {
            "feedback": [item.to_dict() for item in self._feedback],
            "status_overrides": dict(self._status_overrides),
            "observations": dict(self._observations),
            "reasons": dict(self._reasons),
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )


__all__ = [
    "ACTION_ACCEPTED",
    "ACTION_DISMISSED",
    "ACTION_FALSE_POSITIVE",
    "FeedbackRecord",
    "RuleCalibrationStore",
    "RuleStats",
    "wilson_interval",
]
