"""The regression can be checked offline without a large TLC installation."""

import asyncio
from collections import Counter

import duckdb
import pytest

from scale import phase3_probe as probe
from scale.prepare import SCHEMA, digest, validate
from toolplan.routing import RouteSelector


def test_archived_order_reproduces_probe_and_default_avoids_exploration():
    rows = asyncio.run(probe.replay_choices())["rows"]
    assert len(rows) == 27
    assert [row["shape"] for row in rows[:3]] == ["one", "repeat", "full"]
    full = [row for row in rows if row["shape"] == "full"]
    assert full[0]["trial"] == 0 and full[0]["v3_observed_ns"] == 810_326_300
    assert [row["v3_route"] for row in full] == ["batch"] + 8 * ["push"]
    assert Counter(row["v3_route"] for row in rows) == {
        "mcp": 1, "batch": 2, "push": 23, "scalar": 1}
    for row in rows:
        assert "candidate_ns" not in row
        assert row["reason"] == "no_profile"
        assert row["candidate_route"] == ("scalar" if row["shape"] == "one" else "push")
        assert row["candidate_calls"] == (1 if row["shape"] == "one" else 3)


def test_requests_reject_mismatched_order():
    record = probe._read(probe.BENCH)
    record["observations"]["repeat"][0]["order"].reverse()
    with pytest.raises(ValueError, match="order"):
        list(probe._requests(record))


def test_reject_wrong_snapshot_before_calibration(tmp_path):
    path = tmp_path / "partial.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute(SCHEMA)
    with pytest.raises(ValueError, match="100000000"):
        probe.verify_database(path, probe._read(probe.SOURCES))


def test_miniature_isolated_duckdb_arms_match_and_use_one_frozen_selection(tmp_path, monkeypatch):
    path = tmp_path / "tiny.duckdb"
    count = probe.PARTS * 4
    monkeypatch.setattr(probe, "TARGET", count)
    with duckdb.connect(str(path)) as db:
        db.execute(SCHEMA)
        db.execute("INSERT INTO trips SELECT i, 2, 3, 1, 50 * i, 250 FROM range(1, ?) t(i)", [count + 1])
        meta = {"rows": count, "summary": validate(db, count), "prefix_fingerprints": {}}
    database_id = probe.verify_database(path, meta)
    assert database_id == digest(path)

    async def run():
        identity = {"provider": "duckdb", "version": "test", "permissions": "read-only"}
        cal = RouteSelector.calibration(**identity)
        async with probe._arm(path, cal, database_id) as arm:
            for threshold in probe.TRAIN:
                task = probe.Task(tuple(range(1, probe.PARTS + 1)), "fare", threshold)
                answer = arm[0].source.oracle(task)
                for route in ("batch", "push"):
                    sample = await probe._trial(arm, task, answer, force=route)
                    assert sample["route"] == route and sample["reason"] == "calibration"
        selector = RouteSelector.serving(**identity, profiles=cal.freeze())
        async with probe._arm(path, selector, database_id) as arm:
            task = probe.workload("full", 0)
            answer = arm[0].source.oracle(task)
            decision = await probe._trial(arm, task, answer)
            assert decision["reason"] == "profile"
            assert set(decision["estimates_ms"]) == {"push", "batch"}
            assert decision["estimated_attempts"] == 3 and decision["estimated_bytes"] > 0
            assert decision["ranges"] == probe.PARTS and decision["sql"] == 3
            assert decision["tokens"] > 0 and decision["mcp"] == 0
        async with probe._arm(path, None, database_id) as arm:
            fallback = await probe._trial(arm, task, answer)
            assert fallback["reason"] == "no_profile" and not fallback["estimates_ms"]
            assert fallback["route"] == "push" and fallback["tokens"] == decision["tokens"]

    asyncio.run(run())
    assert digest(path) == database_id
