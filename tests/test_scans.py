import asyncio
import sqlite3
from contextlib import closing
from threading import get_ident

from toolplan.scans import _Scan, measure_scans


def test_full_scan_uneven_windows_including_empty_matches(tmp_path, monkeypatch):
    threads = set()
    query = _Scan._query

    def observe(*args):
        threads.add(get_ident())
        return query(*args)

    monkeypatch.setattr(_Scan, "_query", observe)
    path = tmp_path / "sample.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, value INTEGER NOT NULL)")
        db.executemany("INSERT INTO records VALUES (?, ?)", [(i + 1, i % 7) for i in range(71)])
    summary = asyncio.run(measure_scans(path, threshold=2, runs=1))
    assert len(threads) == 1 and get_ident() not in threads
    expected = [0] * 32
    for i in range(71):
        expected[i * 32 // 71] += int(i % 7 < 2)
    assert summary["counts"] == expected and summary["total"] == sum(expected)
    assert summary["blocks"] == 32 and summary["rows"] == 71
    rows = {row["route"]: row for row in summary["summary"]}
    assert rows["mcp_tools"]["mcp"] == rows["mcp_tools"]["sql"] == 32
    assert rows["v2"]["mcp"] == rows["v3"]["mcp"] == 0
    assert rows["v2"]["sql"] == 1
    assert set(summary["calibration"]) == {"scalar", "batch", "push"}
    assert summary["calibration_ms"] > 0
    for row in rows.values():
        assert row["p50_ms"] == row["p95_ms"] > 0
        assert sum(row["routes"].values()) == 1
