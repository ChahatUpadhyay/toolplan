"""Exercise both user-facing profiles and the real local MCP comparison."""

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

import pytest

from toolplan.evaluate import measure_points
from toolplan.trace import prepare_events, replay_events
from toolplan.v3 import run_v3


def example(name):
    path = Path(__file__).resolve().parents[1] / "examples" / (name + ".json")
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def records(tmp_path):
    path = tmp_path / "tiny.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE records(id INTEGER PRIMARY KEY, category INTEGER, value INTEGER, note TEXT)")
        db.executemany("INSERT INTO records VALUES(?,?,?,?)",
                       [(i, 2, (i % 3) * 200, "example") for i in range(1, 601)])
        db.commit()
    return path


def test_demo_does_not_share_read_results_across_runs_or_repeat_writes():
    result = asyncio.run(run_v3(example("reuse"), repeat=2))
    assert result["value"] == [5, 9, 9, 18, 5]
    assert result["operations"] == {"inventory_get": 8}
    assert [sum(d["calls"] for d in run) for run in result["runs"]] == [4, 4]
    with pytest.raises(ValueError, match="read-only"):
        asyncio.run(run_v3(example("checkout"), repeat=2))
    with pytest.raises(ValueError, match="between"):
        asyncio.run(run_v3(example("reuse"), repeat=0))


def test_records_example_uses_deterministic_projection_without_probes(records):
    doc = example("records")
    result = asyncio.run(run_v3(doc, records, repeat=3))
    ids = doc["steps"][0]["each"]
    assert result["value"] == [i for i in ids if i % 3 != 2]
    assert [run[0]["route"] for run in result["runs"]] == ["push"] * 3
    assert {run[0]["reason"] for run in result["runs"]} == {"no_profile"}
    assert result["provider_totals"]["ids"] == 3 * len(set(ids))
    assert result["provider_totals"]["requests"] == 6


def test_point_benchmark_checks_traffic_and_counts_same_plan_tokens(records):
    data = asyncio.run(measure_points(records, 300, runs=1, calibration=1))
    assert data["protocol"]
    for case, modes in data["summary"].items():
        assert modes["v2"]["tokens"] == modes["v3"]["tokens"]
        assert modes["mcp_query"]["mcp"] == 1
        assert modes["v3"]["rows"] == modes["mcp_query"]["rows"]
        assert len(data["samples"][case]["v3"]) == 1
    repeated = data["summary"]["repeated"]
    assert repeated["mcp_tools"]["mcp"] == repeated["v2"]["api"] == 96
    assert repeated["v2_chunks"]["api"] == 3
    assert repeated["v3_batch"]["api"] == repeated["v3_push"]["api"] == 1
    assert repeated["v3_push"]["rows"] == 12


def test_replay_preserves_time_order_ties_and_plan_boundaries(tmp_path):
    source = tmp_path / "events.zip"
    path = tmp_path / "records.sqlite"
    with ZipFile(source, "w") as archive:
        archive.writestr("ml-1m/movies.dat", "2::Two (1986)::A|B\n8::Eight (1990)::B\n")
        archive.writestr("ml-1m/ratings.dat", "1::8::4::302\n1::2::3::301\n1::8::1::301\n"
                         + "1::2::5::12\n" * 257)
    with ZipFile(source) as archive:
        batches, count = prepare_events(archive, path, 2, 42)
    assert batches == [[2] * 256, [2], [2, 8, 8]]
    assert count == 2
    data = asyncio.run(replay_events(path, batches[1:], 42))
    assert data["ids"] == 4 and data["distinct_per_plan"] == 3
    assert data["summary"]["mcp_tools"]["mcp"] == 4
    assert data["summary"]["v3"]["tokens"] == data["summary"]["v2"]["tokens"]
