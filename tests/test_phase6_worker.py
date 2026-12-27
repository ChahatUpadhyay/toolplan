"""Exercise the real lookup worker using a tiny local fixture. No scored inputs."""

import asyncio
from contextlib import closing
import json
import os
import sqlite3
from tempfile import TemporaryDirectory
from pathlib import Path

import pytest

from scale.contract_cost import pinned
from scale.phase6_worker import MODES, PLANS, session
from scale.token_cache import use_verified_cache
from toolplan import ReadPolicy, Toolplan


def test_reuse_can_be_disabled_independently_of_bulk_and_projection():
    with pytest.raises(ValueError):
        ReadPolicy("local", reuse=1)
    calls = []

    async def fetch(id: int) -> dict:
        calls.append([id])
        return {"id": id}

    async def batch(rows):
        calls.append([r["id"] for r in rows])
        return rows

    app = Toolplan().register(fetch, read_only=True, bulk=batch,
                              policy=ReadPolicy("local", reuse=False))
    plan = {"steps": [{"id": "one", "tool": "fetch", "args": {"id": 7}},
                      {"id": "all", "tool": "fetch", "each": [4, 4, 4],
                       "args": {"id": "$one.id"}}], "output": {"source": "all", "select": "id"}}
    assert not app.explain(plan)["stages"][0][0]["reuseAllowed"]
    result = asyncio.run(app.run(plan))
    assert calls == [[7], [7, 7, 7]] and result.value == [7, 7, 7]
    assert [d.route for d in result.decisions] == ["scalar", "batch"]


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "rows.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE records(id INTEGER PRIMARY KEY, category INTEGER, value INTEGER, note TEXT)")
        db.executemany("INSERT INTO records VALUES (?,1,?,'public test')",
                       ((i, i % 5) for i in range(1, 351)))
    return path


def answer(ids):
    return [i for i in ids if i % 5 < 3]


def test_lookup_worker_traffic_ablation_and_replay(database):
    async def exercise(old):
        # Compact, scoped controls must match their equivalent loopback endpoints.
        ids = [17, 4, 10] * 13
        expected = answer(ids)
        results = {}
        for mode in MODES:
            async with session(mode, database, old, replay_tokens=True) as (trial, setup, freeze):
                assert setup["discovery_ns"] > 0 and setup["protocol"]
                assert setup["discovery"]["tools/list"] == 1
                sample = results[mode] = await trial(ids, expected)
                assert sample["ns"] > sample["compile_ns"] >= 0
                assert sample["logical"] == 39 and sample["distinct"] == 3
                assert sample["bytes"] > 0 and sample["retries"] == 0
                assert sample["input_tokens"] + sample["output_tokens"] == sample["total_tokens"]
                assert sample["model_turns"] == 2
                assert freeze() is None
                if mode in PLANS:
                    assert sample["reason"] == "no_profile"
                    assert sample["compile_ns"] > 0
                if mode in ("v2_chunks", "mcp_tools", "no_reuse"):
                    assert sample["rows"] == 39
                else:
                    assert sample["rows"] == 3
                if mode == "mcp_tools":
                    assert sample["mcp"] == sample["api"] == 39 and sample["waves"] == 5
                if mode in ("mcp_plan", "mcp_query"):
                    assert sample["mcp"] == 1
                if mode in ("candidate", "mcp_plan", "v3", "no_batch", "v2_chunks"):
                    wide = list(range(1, 257))
                    largest = await trial(wide, answer(wide))
                    assert largest["api"] == (256 if mode == "no_batch" else 8)
                    assert largest["waves"] == (32 if mode == "no_batch" else 1)
                    assert (await trial([7], [7]))["api"] == 1
        assert results["no_batch"]["api"] == 3
        assert results["no_push"]["route"] == "batch" and results["no_push"]["sql"] == 1
        assert results["candidate"]["route"] == "push" and results["candidate"]["sql"] == 2
        for left, right in (("native", "mcp_query"), ("candidate", "mcp_plan")):
            for key in ("rows", "bytes", "api", "sql", "total_tokens", "reply_id", "reply_bytes"):
                assert results[left][key] == results[right][key]

    with TemporaryDirectory() as folder, use_verified_cache():
        old = pinned(Path(folder), os.environ.get("TOOLPLAN_V3_ARCHIVE"))
        asyncio.run(exercise(old))


def test_calibration_freezes_matching_shapes_and_does_not_override_ablations(database):
    async def exercise():
        async with session("candidate", database, None, calibration=True) as (trial, _, freeze):
            for count in (1, 4):
                for first in range(1, 7):
                    ids = list(range(first, first + count))
                    row = await trial(ids, answer(ids))
                    assert row["reason"] == "calibration" and "input_tokens" not in row
            profiles = json.loads(json.dumps(freeze()))
            assert len(profiles["profiles"]) == 2
            for shape in profiles["profiles"]:
                assert len(shape["costs"]) == 2
                assert all(c["samples"] == 3 for c in shape["costs"])

        for mode in ("candidate", "no_push", "no_profile", "no_batch", "mcp_plan"):
            async with session(mode, database, None, profiles) as (trial, _, freeze):
                ids = [74, 88, 42, 56]
                sample = await trial(ids, answer(ids))
                expected = {"no_batch": "no_matching_profile", "no_profile": "no_profile"}
                assert sample["reason"] == expected.get(mode, "profile")
                if mode == "no_push":
                    assert sample["route"] == "batch"
                assert freeze() is None
                with pytest.raises(AssertionError) as exc:
                    await trial([82], [9])
                assert exc.value.sample["api"] == 1

        async with session("candidate", database, None, profiles, threshold=1990,
                           replay_tokens=True) as (trial, _, _):
            row = await trial([87], [87])
            assert row["reason"] == "no_matching_profile" and row["input_tokens"] > 0

    with use_verified_cache():
        asyncio.run(exercise())
