"""Tiny tables only. Integration with the real trip database is a separate opt-in run."""

import asyncio
from collections import Counter
from pathlib import Path
import os
from tempfile import TemporaryDirectory

import duckdb

from scale import phase5_taxi as taxi
from scale.contract_cost import pinned
from scale.prepare import SCHEMA
from scale.token_cache import prepare


def database(path):
    with duckdb.connect(str(path)) as db:
        db.execute(SCHEMA)
        db.execute("""INSERT INTO trips
            SELECT i, 1, 2, 1, CASE WHEN i % 3 != 0 THEN i * 55 END, i * 17
            FROM range(1, 81) r(i)""")


def test_fixed_orders_and_controlled_predicates():
    rows = taxi.schedule()
    assert rows == taxi.schedule() and len(rows) == 135
    assert Counter((r["size"], r["shape"]) for r in rows) == {
        (size, shape): 9 for size in taxi.SIZES for shape in (*taxi.WORKLOADS, *taxi.CONTROL)}
    for r in rows:
        assert sorted(r["order"]) == sorted(taxi.ARMS)
        if r["shape"] == "fare_twice":
            assert r["task"]["metric"] == "fare"
            assert r["task"]["parts"] == list(range(1, 21)) + list(range(20, 0, -1))
            assert r["task"]["threshold"] == 2000 + 50 * r["trial"]


def test_analytical_arms_exact_answers_and_calls(tmp_path, monkeypatch):
    path = tmp_path / "small.duckdb"
    database(path)
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(prepare()))
    with TemporaryDirectory() as tmp:
        old = pinned(Path(tmp), os.environ.get("TOOLPLAN_V3_ARCHIVE"))

        async def exercise():
            rows = taxi.schedule(sizes=[80], runs=1)
            for row in rows:
                row["samples"] = {}
            for mode in taxi.ARMS:
                legacy = old if mode in ("v3", "v2_tuned", "v2_project") else None
                async with taxi.opened(mode, path, 80, legacy) as (h, scoped, setup):
                    for row in rows:
                        t = row["task"]
                        task = taxi.Task(tuple(t["parts"]), t["metric"], t["threshold"])
                        expected = h.source.oracle(task)
                        sample = await taxi.trial(h, scoped, mode, task, expected, setup["catalog"])
                        row["samples"][mode] = sample
                        assert sample["total_tokens"] == sample["input_tokens"] + sample["output_tokens"]
                        if mode == "candidate":
                            assert sample["projection_sizes"] == ([] if row["shape"] == "one" else [4, 8, 8])
            summary = taxi.summary(rows)
            assert summary["fare_twice"]["mcp"]["mcp"] == 40
            assert summary["fare_twice"]["candidate"]["ranges"] == 20
            assert summary["full"]["mcp_query"]["sql"] == 3

        asyncio.run(exercise())
