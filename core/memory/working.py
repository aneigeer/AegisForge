"""W09 T04 进程内工作态（``WORKING``）：生命周期 = 一次 ``AgentLoop.run``。

设计 §5.1：``WORKING`` 存于进程内、**不落库**、不可索引。对象不持
``tool_registry`` / ``gateway`` / DSN，也不导入任何数据库驱动。

v9.1：补齐假设状态演进（open / confirmed / refuted）、待办完成标记与按
``max_chars`` 预算裁剪的提示词导出（优先保留未完成待办、最新活跃假设与最近证据 ID）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

_HYPOTHESIS_STATUSES = frozenset({"open", "confirmed", "refuted"})


@dataclass(frozen=True)
class WorkingSnapshot:
    """工作态快照（只读、可序列化），供上下文构建或排障使用。"""

    hypotheses: tuple[dict[str, Any], ...] = ()
    todos: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    completed_todos: tuple[str, ...] = ()


class WorkingSet:
    """一次运行内的工作记忆；进程内、不持久化、不授权任何执行。"""

    def __init__(self) -> None:
        self._hypotheses: list[dict[str, Any]] = []
        self._hypothesis_updated: list[int] = []
        self._todos: list[str] = []
        self._completed_todo_indices: set[int] = set()
        self._evidence_ids: list[str] = []
        self._seq = 0

    def add_hypothesis(self, *, statement: str, confidence: str = "UNKNOWN") -> None:
        if not statement or not statement.strip():
            raise ValueError("假设陈述不能为空")
        self._hypotheses.append(
            {
                "statement": statement.strip(),
                "confidence": confidence,
                "status": "open",
            }
        )
        self._seq += 1
        self._hypothesis_updated.append(self._seq)

    def update_hypothesis(
        self,
        index: int,
        *,
        status: str,
        confidence: str | None = None,
        evidence_id: str | None = None,
    ) -> None:
        """更新假设生命周期状态（open / confirmed / refuted）与可选属性。"""
        self._validate_index(index, len(self._hypotheses), "假设")
        normalized = str(status or "").strip().lower()
        if normalized not in _HYPOTHESIS_STATUSES:
            raise ValueError(
                "假设状态必须是 open / confirmed / refuted 之一"
            )
        item = self._hypotheses[index]
        item["status"] = normalized
        if confidence is not None:
            text = str(confidence).strip()
            if not text:
                raise ValueError("confidence 不能为空")
            item["confidence"] = text
        if evidence_id is not None:
            self.add_evidence(evidence_id)
            item["evidence_id"] = evidence_id.strip()
        self._seq += 1
        self._hypothesis_updated[index] = self._seq

    def add_todo(self, text: str) -> None:
        if not text or not text.strip():
            raise ValueError("待办不能为空")
        self._todos.append(text.strip())

    def complete_todo(self, index: int) -> None:
        """标记指定待办为已完成（幂等；越界抛 IndexError）。"""
        self._validate_index(index, len(self._todos), "待办")
        self._completed_todo_indices.add(index)

    def add_evidence(self, evidence_id: str) -> None:
        if not evidence_id or not evidence_id.strip():
            raise ValueError("evidence_id 不能为空")
        clean = evidence_id.strip()
        if clean not in self._evidence_ids:
            self._evidence_ids.append(clean)

    def snapshot(self) -> WorkingSnapshot:
        return WorkingSnapshot(
            hypotheses=tuple(
                self._hypothesis_view(index) for index in range(len(self._hypotheses))
            ),
            todos=tuple(self._todos),
            evidence_ids=tuple(self._evidence_ids),
            completed_todos=tuple(
                self._todos[index]
                for index in sorted(self._completed_todo_indices)
            ),
        )

    def to_prompt_dict(self, *, max_chars: int = 2000) -> dict[str, Any]:
        """按 ``max_chars`` 预算裁剪的提示词导出（JSON 序列化长度不超预算）。

        优先级：未完成待办 → 最新活跃假设（open/confirmed）→ 最近证据 ID →
        已完成待办 / 已否定假设。预算不足时优先保留前三类，并以 ``truncated=True``
        标记发生了裁剪；全过程确定性、不修改状态。
        """
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 2:
            raise ValueError("max_chars 必须为 >= 2 的整数")

        payload: dict[str, Any] = {
            "hypotheses": [],
            "todos": [],
            "evidence_ids": [],
            "truncated": False,
        }
        if _json_length(payload) > max_chars:
            minimal = {"truncated": True}
            if _json_length(minimal) <= max_chars:
                return minimal
            return {}

        truncated = False

        def try_add(key: str, value: Any) -> bool:
            current = payload.get(key)
            if current is None:
                trial_list = [value]
            else:
                trial_list = [*current, value]
            trial = dict(payload)
            trial[key] = trial_list
            if _json_length(trial) <= max_chars:
                payload[key] = trial_list
                return True
            return False

        def add_hypothesis(index: int) -> bool:
            nonlocal truncated
            full = self._hypothesis_view(index)
            if try_add("hypotheses", full):
                return True
            compact = {
                "statement": full["statement"],
                "status": full.get("status", "open"),
            }
            if compact != full:
                truncated = True
                if try_add("hypotheses", compact):
                    return True
            # 极端预算：退化为紧凑字符串，至少保留陈述文本。
            short = f"[{full.get('status', 'open')}] {full['statement']}"
            if try_add("hypotheses", short):
                return True
            return False

        pending_todo_indices = [
            index
            for index in range(len(self._todos))
            if index not in self._completed_todo_indices
        ]
        completed_todo_indices = [
            index
            for index in range(len(self._todos))
            if index in self._completed_todo_indices
        ]
        active_hypotheses = sorted(
            (
                index
                for index, item in enumerate(self._hypotheses)
                if item.get("status") != "refuted"
            ),
            key=lambda index: (-self._hypothesis_updated[index], index),
        )
        refuted_hypotheses = sorted(
            (
                index
                for index, item in enumerate(self._hypotheses)
                if item.get("status") == "refuted"
            ),
            key=lambda index: (-self._hypothesis_updated[index], index),
        )
        recent_evidence = list(reversed(self._evidence_ids))

        # 第一轮：每类优先保留一个代表，确保未完成待办、活跃假设与最近证据都有机会出现。
        if pending_todo_indices:
            first = pending_todo_indices.pop(0)
            if not try_add("todos", self._todos[first]):
                truncated = True
        if active_hypotheses:
            first = active_hypotheses.pop(0)
            if not add_hypothesis(first):
                truncated = True
        if recent_evidence:
            first = recent_evidence.pop(0)
            if not try_add("evidence_ids", first):
                truncated = True

        for index in pending_todo_indices:
            if not try_add("todos", self._todos[index]):
                truncated = True
        for index in active_hypotheses:
            if not add_hypothesis(index):
                truncated = True
        for evidence_id in recent_evidence:
            if not try_add("evidence_ids", evidence_id):
                truncated = True
        for index in completed_todo_indices:
            if not try_add("completed_todos", self._todos[index]):
                truncated = True
        for index in refuted_hypotheses:
            if not add_hypothesis(index):
                truncated = True

        if truncated:
            payload["truncated"] = True
        return payload

    def clear(self) -> None:
        self._hypotheses.clear()
        self._hypothesis_updated.clear()
        self._todos.clear()
        self._completed_todo_indices.clear()
        self._evidence_ids.clear()
        self._seq = 0

    # ---- internals -------------------------------------------------------
    @staticmethod
    def _validate_index(index: int, length: int, label: str) -> None:
        if isinstance(index, bool) or not isinstance(index, int):
            raise IndexError(f"{label}索引必须是整数")
        if index < 0 or index >= length:
            raise IndexError(f"{label}索引越界: {index}")

    def _hypothesis_view(self, index: int) -> dict[str, Any]:
        item = self._hypotheses[index]
        view: dict[str, Any] = {
            "statement": item["statement"],
            "confidence": item.get("confidence", "UNKNOWN"),
            "status": item.get("status", "open"),
        }
        evidence_id = item.get("evidence_id")
        if evidence_id:
            view["evidence_id"] = evidence_id
        return view


def _json_length(value: Any) -> int:
    """按最坏序列化形态（默认 ensure_ascii=True + 默认分隔符）计算长度上界。"""
    return len(json.dumps(value, ensure_ascii=True))


__all__ = ["WorkingSet", "WorkingSnapshot"]
