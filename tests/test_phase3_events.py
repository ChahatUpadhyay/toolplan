"""Exercise the event harness on synthetic inputs, with no MovieLens download."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys

import pytest

from scale import phase3_events as events
from scale.token_cache import prepare


def test_preserves_prior_results_and_rejects_unverified_archives(tmp_path, monkeypatch):
    output = tmp_path / "prior.json"
    output.write_bytes(b"prior")
    monkeypatch.setattr(sys, "argv", ["phase3_events", "--output", str(output)])
    with pytest.raises(SystemExit):
        events.main()
    assert output.read_bytes() == b"prior"
    with pytest.raises(ValueError, match="MovieLens"):
        events.workload(output, tmp_path / "never.sqlite")
    assert not (tmp_path / "never.sqlite").exists()


def test_all_six_arms_check_repeats_order_targeted_requests_and_receipts(tmp_path):
    path = tmp_path / "synthetic.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE records(id INTEGER PRIMARY KEY, category INTEGER, value INTEGER, note TEXT)")
        db.executemany("INSERT INTO records VALUES(?,?,?,?)",
                       [(i, 2, 1989 if i % 2 else 1990, "private-payload") for i in range(1, 35)])
    batches = [[1], [3, 4, 3, 1], [33, *range(1, 34)]]
    expected = [[i for i in ids if i % 2] for ids in batches]
    data = {"schedule": events.schedule(len(batches))}
    assert data["schedule"] == events.schedule(len(batches))
    assert all(sorted(order) == sorted(events.ARMS) for order in data["schedule"])
    archive = os.environ.get("TOOLPLAN_V3_ARCHIVE")
    events.measure(data, path, Path(archive) if archive else None, prepare(), batches, expected)
    assert "private-payload" not in json.dumps(data)
    assert set(data["summary"]) == set(events.ARMS)
    assert all(meta["peak_rss_bytes"] > 0 for meta in data["setup"].values())
    for name, samples in data["samples"].items():
        assert len(samples) == 3
        assert data["summary"][name] == events.summarize(samples)
        assert all(s["input_tokens"] + s["output_tokens"] == s["total_tokens"] for s in samples)
    totals = data["summary"]
    assert totals["candidate"]["routes"] == {"scalar": 1, "push": 2}
    assert totals["candidate"]["api"] == totals["native"]["api"] == totals["mcp_query"]["api"] == 4
    assert totals["candidate"]["sql"] == 7 and totals["candidate"]["mcp"] == 0
    assert totals["mcp_tools"]["mcp"] == totals["mcp_tools"]["api"] == sum(map(len, batches))
    assert totals["mcp_query"]["mcp"] == 3
    assert totals["native"]["total_tokens"] == totals["mcp_query"]["total_tokens"]
    assert totals["v2_chunks"]["total_tokens"] == totals["v3"]["total_tokens"] == totals["candidate"]["total_tokens"]
    assert data["vs_native"] == {"extra_attempt_windows": 0, "over_110_percent_body_windows": 1}


def test_per_window_replay_audit_detects_offsetting_errors():
    history = events._history()["samples"]
    counts = {}
    for name in events.ARMS:
        control = {"candidate": "v3", "native": "mcp_query"}.get(name, name)
        counts[name] = [{"total_tokens": trial["tokens"]} for trial in history[control]]
    events.check_replay(counts)
    counts["candidate"][0]["total_tokens"] += 1
    counts["candidate"][1]["total_tokens"] -= 1
    with pytest.raises(AssertionError, match="candidate"):
        events.check_replay(counts)
