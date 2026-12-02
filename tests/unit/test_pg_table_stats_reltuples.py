"""OPT-01B 回归：pg_class.reltuples = -1（从未 ANALYZE）时不得返回负行数。

新灌入的 PostgreSQL 表在首次 ANALYZE 前 reltuples = -1，旧实现直接转成
estimated_rows = -1，导致 test_postgres_mcp.py:110 断言 >= 0 失败（RC-CI-03）。
本测试用假客户端直接驱动 _table_stats，不依赖真实数据库。
"""

from __future__ import annotations

from typing import Any

from adapters.postgres_mcp.tools import TableStatsInput, _table_stats


class _RelTupleClient:
    """最小化的 PgClient 替身：fetch_all 返回一行含指定 reltuples 的统计。"""

    def __init__(self, reltuples: float) -> None:
        self.reltuples = reltuples

    def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        return [
            {
                "schema_name": "public",
                "table_name": "orders",
                "relkind": "r",
                "estimated_rows": self.reltuples,
                "pages": 0,
                "seq_scan": 0,
                "seq_tup_read": 0,
                "idx_scan": 0,
                "idx_tup_fetch": 0,
                "n_live_tup": 0,
                "n_dead_tup": 0,
                "last_vacuum": None,
                "last_autovacuum": None,
                "last_analyze": None,
                "total_bytes": 0,
                "heap_bytes": 0,
                "index_bytes": 0,
            }
        ]


def test_table_stats_clamps_negative_reltuples_to_zero() -> None:
    outcome = _table_stats(_RelTupleClient(-1.0), TableStatsInput(table="orders"))
    assert outcome.data is not None
    first = outcome.data["tables"][0]
    assert first["estimated_rows"] >= 0
    assert first["estimated_rows"] == 0
    # 原始值保留用于诊断，元数据仍标记"估计值"。
    assert first["estimated_rows_raw"] == -1
    assert first["estimated_rows_is_estimate"] is True
    assert outcome.data["estimated_rows"] == 0


def test_table_stats_keeps_positive_reltuples_unchanged() -> None:
    outcome = _table_stats(_RelTupleClient(200.0), TableStatsInput(table="orders"))
    assert outcome.data is not None
    first = outcome.data["tables"][0]
    assert first["estimated_rows"] == 200
    assert first["estimated_rows_raw"] == 200
