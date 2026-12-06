"""有界磁盘 Spool：WORM / OTLP / SIEM 共用的纯标准库持久化 FIFO。

设计要点（对应 C-SPOOL@1）：
- 追加式 JSONL 日志 ``spool.jsonl``（每行 ``{"seq", "payload"}``）+ ``acked.json`` 保存已确认 seq；
- 构造时重放日志、剔除已 ack 条目实现重启恢复；
- 单实例内以 ``threading.RLock`` 串行化，seq 单调递增跨重启保持；
- 容量（条目数 / 字节数）fail-closed：不足即抛 ``SpoolCapacityExceeded``，绝不部分写入；
- ``fsync=True`` 时每次追加 flush + ``os.fsync``，ack 满 128 条后原子压缩（tmp + ``os.replace``）。
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

_ACK_COMPACT_THRESHOLD = 128


class SpoolCapacityExceeded(RuntimeError):
    """容量上限触达；调用方应据此告警并停止追加（fail-closed）。"""


@dataclass(frozen=True)
class SpoolEntry:
    seq: int
    payload: dict[str, Any]
    size_bytes: int


def _encode_line(seq: int, payload: Mapping[str, Any]) -> bytes:
    return (
        json.dumps({"seq": int(seq), "payload": payload}, ensure_ascii=False, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")


class BoundedDiskSpool:
    def __init__(
        self,
        directory: str | Path,
        *,
        max_bytes: int = 16_777_216,
        max_entries: int = 10_000,
        fsync: bool = True,
    ) -> None:
        self._dir = Path(directory)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._journal_path = self._dir / "spool.jsonl"
        self._acked_path = self._dir / "acked.json"
        self._max_bytes = int(max_bytes)
        self._max_entries = int(max_entries)
        self._fsync = bool(fsync)

        self._lock = threading.RLock()
        self._pending: list[SpoolEntry] = []
        self._pending_bytes = 0
        self._acked: set[int] = set()
        self._next_seq = 1
        self._acks_since_compact = 0
        self._closed = False

        self._recover()

    # ------------------------------------------------------------------ recovery
    def _recover(self) -> None:
        acked_seqs, acked_max = self._load_acked()
        self._acked = set(acked_seqs)

        max_seq = acked_max
        if self._journal_path.exists():
            with self._journal_path.open("rb") as fh:
                for raw in fh:
                    if not raw.strip():
                        continue
                    try:
                        record = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        # 截断/损坏的尾行视为不完整写入，跳过并不再计入。
                        continue
                    seq = int(record["seq"])
                    max_seq = max(max_seq, seq)
                    if seq in self._acked:
                        continue
                    payload = record.get("payload") or {}
                    entry = SpoolEntry(seq=seq, payload=dict(payload), size_bytes=len(raw))
                    self._pending.append(entry)
                    self._pending_bytes += entry.size_bytes

        self._next_seq = max_seq + 1

    def _load_acked(self) -> tuple[list[int], int]:
        if not self._acked_path.exists():
            return [], 0
        try:
            data = json.loads(self._acked_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return [], 0
        if not isinstance(data, list):
            return [], 0
        seqs = sorted({int(x) for x in data if isinstance(x, int)})
        return seqs, (seqs[-1] if seqs else 0)

    # ------------------------------------------------------------------ public API
    def append(self, payload: Mapping[str, Any]) -> int:
        with self._lock:
            self._ensure_open()
            line = _encode_line(self._next_seq, payload)
            size = len(line)
            if (
                len(self._pending) + 1 > self._max_entries
                or self._pending_bytes + size > self._max_bytes
            ):
                raise SpoolCapacityExceeded(
                    f"spool capacity exceeded (entries={len(self._pending)}/{self._max_entries}, "
                    f"bytes={self._pending_bytes + size}/{self._max_bytes})"
                )

            seq = self._next_seq
            with self._journal_path.open("ab") as fh:
                fh.write(line)
                fh.flush()
                if self._fsync:
                    os.fsync(fh.fileno())

            self._pending.append(SpoolEntry(seq=seq, payload=dict(payload), size_bytes=size))
            self._pending_bytes += size
            self._next_seq = seq + 1
            return seq

    def peek(self, limit: int = 50) -> list[SpoolEntry]:
        with self._lock:
            self._ensure_open()
            if limit <= 0:
                return []
            return [
                SpoolEntry(seq=e.seq, payload=dict(e.payload), size_bytes=e.size_bytes)
                for e in self._pending[:limit]
            ]

    def ack(self, seq: int) -> None:
        with self._lock:
            self._ensure_open()
            target = int(seq)
            if target in self._acked:
                return
            remaining: list[SpoolEntry] = []
            found = False
            for entry in self._pending:
                if entry.seq == target:
                    found = True
                    self._pending_bytes -= entry.size_bytes
                    continue
                remaining.append(entry)
            if not found:
                # 不存在的 seq：无害幂等，直接返回。
                return
            self._pending = remaining
            self._acked.add(target)
            self._acks_since_compact += 1
            self._persist_acked()
            if self._acks_since_compact >= _ACK_COMPACT_THRESHOLD:
                self._compact()

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def pending_bytes(self) -> int:
        with self._lock:
            return self._pending_bytes

    def close(self) -> None:
        with self._lock:
            self._closed = True

    # ------------------------------------------------------------------ internals
    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("spool is closed")

    def _persist_acked(self) -> None:
        self._atomic_write_json(self._acked_path, sorted(self._acked))

    def _compact(self) -> None:
        tmp = self._journal_path.with_suffix(".jsonl.tmp")
        with tmp.open("wb") as fh:
            for entry in self._pending:
                fh.write(_encode_line(entry.seq, entry.payload))
            fh.flush()
            if self._fsync:
                os.fsync(fh.fileno())
        os.replace(tmp, self._journal_path)

        # 压缩后只保留最高已 ack seq 作为跨重启的 seq 高水位哨兵，
        # 否则全部条目被 ack 后重启会丢失单调递增的基准。
        high_water = max(self._acked) if self._acked else 0
        self._acked = {high_water} if self._acked else set()
        self._atomic_write_json(self._acked_path, sorted(self._acked))
        self._acks_since_compact = 0

    def _atomic_write_json(self, path: Path, obj: Any) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            if self._fsync:
                os.fsync(fh.fileno())
        os.replace(tmp, path)