"""V7-04B 集成测试：WORM 归档 / OTLP / SIEM 接入有界磁盘 Spool。

覆盖断网 600 条不丢、进程重启后按 FIFO 回放、哈希链根连续，以及
OTLP/SIEM 失败落盘后 flush_pending 续传。
"""

from __future__ import annotations

import json
from pathlib import Path

from core.audit.spool import BoundedDiskSpool
from core.audit.worm import ArchiveDispatcher, LocalArchiveSink
from core.config import Settings
from core.telemetry.tracing import SiemWebhookSender, export_otlp, flush_pending


class _FailingSink:
    def append(self, records):
        raise RuntimeError("sink down")

    def verify(self, ref) -> bool:
        return False


def _resolver(host, port):
    return ("203.0.113.10",)


def _settings(**overrides) -> Settings:
    values = {
        "ro_dsn": "mysql://dg_ro:secret_ro@127.0.0.1:3306/dg_lab",
        "rw_dsn": "mysql://dg_rw:secret_rw@127.0.0.1:3306/dg_lab",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_settings_expose_spool_fields() -> None:
    defaults = _settings()
    assert defaults.worm_spool_dir is None
    assert defaults.worm_spool_max_bytes == 16_777_216
    assert defaults.telemetry_spool_dir is None

    configured = _settings(
        worm_spool_dir="runs/worm-spool",
        worm_spool_max_bytes=4096,
        telemetry_spool_dir="runs/telemetry-spool",
    )
    assert configured.worm_spool_dir == "runs/worm-spool"
    assert configured.worm_spool_max_bytes == 4096
    assert configured.telemetry_spool_dir == "runs/telemetry-spool"


def _archive_records(path: Path) -> list[dict]:
    records: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        records.extend(json.loads(line)["records"])
    return records


def test_archive_spools_600_records_then_replays_with_continuous_chain(
    tmp_path: Path,
) -> None:
    spool_dir = tmp_path / "worm-spool"
    archive_path = tmp_path / "archive.jsonl"

    spool = BoundedDiskSpool(spool_dir, max_bytes=64 * 1024 * 1024)
    dispatcher = ArchiveDispatcher(
        _FailingSink(), batch_size=20, flush_interval_s=0, spool=spool
    )
    for index in range(600):
        dispatcher.submit({"event_id": f"e{index}"})
    dispatcher.flush()
    assert dispatcher.status()["failed_flushes"] >= 1
    assert spool.pending_count() > 0
    spool.close()

    # 模拟进程重启：新 Spool 从磁盘恢复未确认条目。
    replay_spool = BoundedDiskSpool(spool_dir, max_bytes=64 * 1024 * 1024)
    assert replay_spool.pending_count() > 0

    sink = LocalArchiveSink(archive_path)
    replay = ArchiveDispatcher(
        sink, batch_size=20, flush_interval_s=0, spool=replay_spool
    )
    refs = replay.flush()
    assert refs
    assert replay_spool.pending_count() == 0

    records = _archive_records(archive_path)
    assert len(records) == 600
    assert {record["event_id"] for record in records} == {f"e{i}" for i in range(600)}

    # 链根连续：每批 previous_root 等于上一批 root，最终 verify 通过。
    nodes = [
        json.loads(line)
        for line in archive_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    previous_root = None
    for node in nodes:
        assert node["previous_root"] == previous_root
        previous_root = node["root"]
    assert sink.verify(refs[-1]) is True
    replay_spool.close()


def test_archive_dispatcher_spills_failed_batch_to_spool(tmp_path: Path) -> None:
    spool = BoundedDiskSpool(tmp_path / "spool")
    dispatcher = ArchiveDispatcher(
        _FailingSink(), batch_size=10, flush_interval_s=0, spool=spool
    )
    for index in range(40):
        dispatcher.submit({"event_id": f"o{index}"})
    dispatcher.flush()
    assert dispatcher.status()["failed_flushes"] >= 1
    assert spool.pending_count() == 4
    spool.close()


def test_siem_sender_spools_failure_and_flushes_after_recovery(tmp_path: Path) -> None:
    def boom(url, body, headers, timeout_s):
        raise OSError("network down")

    def ok(url, body, headers, timeout_s):
        return 202

    spool = BoundedDiskSpool(tmp_path / "siem-spool")
    failing = SiemWebhookSender(
        "https://siem.example.com/webhook",
        "secret",
        transport=boom,
        resolver=_resolver,
        spool=spool,
    )
    assert failing.send({"event": "login"}).delivered is False
    assert spool.pending_count() == 1

    recovered = SiemWebhookSender(
        "https://siem.example.com/webhook",
        "secret",
        transport=ok,
        resolver=_resolver,
        spool=spool,
    )
    result = recovered.flush_pending()
    assert result["flushed"] == 1
    assert result["pending"] == 0
    spool.close()


def test_export_otlp_spools_failure_and_flush_pending(tmp_path: Path) -> None:
    def boom(url, body, headers, timeout_s):
        raise OSError("collector down")

    def ok(url, body, headers, timeout_s):
        return 200

    spool = BoundedDiskSpool(tmp_path / "otlp-spool")
    result = export_otlp(
        "https://otel.example.com:4318",
        spans=[
            {
                "name": "tool.execute",
                "duration_ms": 1.0,
                "status": "OK",
                "attributes": {"tool": "x"},
            }
        ],
        transport=boom,
        resolver=_resolver,
        spool=spool,
    )
    assert result["exported"] is False
    assert result["spooled"] is True
    assert spool.pending_count() == 1

    flushed = flush_pending(spool, transport=ok, timeout_s=5.0)
    assert flushed["flushed"] == 1
    assert flushed["pending"] == 0
    spool.close()