"""C-SPOOL@1 有界磁盘 Spool 单元测试。"""

from __future__ import annotations

import json

import pytest

from core.audit.spool import BoundedDiskSpool, SpoolCapacityExceeded, SpoolEntry


def test_append_returns_monotonic_seq_and_peek_fifo(tmp_path):
    spool = BoundedDiskSpool(tmp_path)
    assert spool.append({"kind": "otlp", "body": "a"}) == 1
    assert spool.append({"kind": "otlp", "body": "b"}) == 2
    assert spool.append({"kind": "otlp", "body": "c"}) == 3

    entries = spool.peek()
    assert [e.seq for e in entries] == [1, 2, 3]
    assert all(isinstance(e, SpoolEntry) for e in entries)
    assert entries[0].payload == {"kind": "otlp", "body": "a"}
    assert entries[0].size_bytes > 0
    assert spool.pending_count() == 3
    assert spool.pending_bytes() == sum(e.size_bytes for e in entries)


def test_peek_limit(tmp_path):
    spool = BoundedDiskSpool(tmp_path)
    for i in range(5):
        spool.append({"i": i})
    assert [e.seq for e in spool.peek(limit=2)] == [1, 2]
    assert spool.peek(limit=0) == []


def test_ack_is_idempotent_and_removes_from_pending(tmp_path):
    spool = BoundedDiskSpool(tmp_path)
    spool.append({"i": 1})
    spool.append({"i": 2})
    spool.ack(1)
    assert spool.pending_count() == 1
    # 再次 ack 同一 seq 不报错且不改变状态
    spool.ack(1)
    assert spool.pending_count() == 1
    # ack 不存在的 seq 为无害幂等
    spool.ack(999)
    assert spool.pending_count() == 1
    assert [e.seq for e in spool.peek()] == [2]


def test_restart_recovery(tmp_path):
    spool = BoundedDiskSpool(tmp_path)
    spool.append({"n": 1})
    spool.append({"n": 2})
    spool.append({"n": 3})
    spool.ack(1)
    spool.close()

    reopened = BoundedDiskSpool(tmp_path)
    assert [e.seq for e in reopened.peek()] == [2, 3]
    assert reopened.pending_count() == 2
    # seq 单调递增跨重启保持
    assert reopened.append({"n": 4}) == 4


def test_capacity_entries_fail_closed_no_partial_write(tmp_path):
    spool = BoundedDiskSpool(tmp_path, max_entries=2)
    spool.append({"i": 1})
    spool.append({"i": 2})
    with pytest.raises(SpoolCapacityExceeded):
        spool.append({"i": 3})
    assert spool.pending_count() == 2

    # 落盘日志同样只含 2 行，未发生部分写入
    lines = [ln for ln in (tmp_path / "spool.jsonl").read_text(encoding="utf-8").splitlines() if ln]
    assert len(lines) == 2


def test_capacity_bytes_fail_closed(tmp_path):
    one = len(json.dumps({"seq": 1, "payload": {"pad": "x"}}, ensure_ascii=False,
                         separators=(",", ":"))) + 1
    spool = BoundedDiskSpool(tmp_path, max_bytes=one + 2)
    spool.append({"pad": "x"})
    with pytest.raises(SpoolCapacityExceeded):
        spool.append({"pad": "y"})


def test_journal_and_acked_layout(tmp_path):
    spool = BoundedDiskSpool(tmp_path)
    spool.append({"kind": "siem", "url": "http://x", "event": {"a": 1}})
    spool.ack(1)

    journal_lines = [
        ln for ln in (tmp_path / "spool.jsonl").read_text(encoding="utf-8").splitlines() if ln
    ]
    record = json.loads(journal_lines[0])
    assert record["seq"] == 1
    assert record["payload"]["kind"] == "siem"

    acked = json.loads((tmp_path / "acked.json").read_text(encoding="utf-8"))
    assert 1 in acked


def test_compaction_after_threshold_keeps_seq_monotonic(tmp_path):
    spool = BoundedDiskSpool(tmp_path)
    total = 132
    for i in range(total):
        spool.append({"i": i})
    for seq in range(1, 129):  # 128 次 ack 触发压缩
        spool.ack(seq)

    remaining = [e.seq for e in spool.peek(limit=total)]
    assert remaining == [129, 130, 131, 132]
    # 压缩后日志仅剩未确认条目
    lines = [ln for ln in (tmp_path / "spool.jsonl").read_text(encoding="utf-8").splitlines() if ln]
    assert len(lines) == 4

    spool.close()
    reopened = BoundedDiskSpool(tmp_path)
    assert [e.seq for e in reopened.peek()] == [129, 130, 131, 132]
    # 重启后继续单调递增
    assert reopened.append({"i": 999}) == 133