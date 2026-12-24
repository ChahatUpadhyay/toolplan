"""Offline correctness checks with a tiny DuckDB snapshot and official loopback MCP."""

import asyncio
from collections import Counter
from threading import get_ident

import duckdb
import pytest

from scale.harness import ARMS, CAP, PARTS, Provider, Task, session
from scale.prepare import SCHEMA


SIZE = 3 * PARTS
# Nine unique partitions leave a singleton tail after the eight-item bulk call.
ORDER = (20, 1, 2, 3, 1, 4, 5, 6, 20, 7, 8, 1)


@pytest.fixture
def db():
    with duckdb.connect(":memory:", config={"threads": 1}) as conn:
        conn.execute(SCHEMA)
        rows = [
            (1, 5, 5, 1, 150, 103),
            (2, 2, 7, 1, -50, 99),
            (3, None, None, 2, 100, None),
            *[(i, None, None, None, None, None) for i in range(4, 7)],
            *[(i, 3, 3, 2, 100, 100) for i in range(7, 10)],
            *[(i, 2, 3, 1, 0, 0) for i in range(10, SIZE)],
            (SIZE, 1, 2, 2, 999, 101),
            # The following record is outside the chosen prefix.
            (SIZE + 1, 1, 1, 2, 999, 101),
        ]
        conn.executemany("INSERT INTO trips VALUES (?, ?, ?, ?, ?, ?)", rows)
        yield conn


def test_provider_mixed_metrics_exact_boundaries_and_nulls(db):
    provider = Provider(db, SIZE)
    args = [
        {"part": 1, "metric": "fare", "threshold": 100},
        {"part": 2, "metric": "distance", "threshold": -1},
        {"part": 1, "metric": "payment", "threshold": 1},
        {"part": 3, "metric": "distance", "threshold": 100},
        {"part": 20, "metric": "fare", "threshold": 999},
    ]
    rows = provider.batch(args)
    assert rows[0] == rows[2] == dict(hits=2, rides=3, cents=200, hundredths=202, card=2, same_zone=1)
    assert rows[1] == dict(hits=0, rides=3, cents=0, hundredths=0, card=0, same_zone=0)
    assert rows[3] == dict(hits=3, rides=3, cents=300, hundredths=300, card=0, same_zone=3)
    assert rows[4] == dict(hits=1, rides=3, cents=999, hundredths=101, card=2, same_zone=0)
    assert provider.fetch(args, True) == [{"hits": i} for i in (2, 0, 2, 3, 1)]
    assert (provider.statements, provider.ranges) == (2, 10)
    provider.reset()
    assert (provider.statements, provider.ranges) == (0, 0)
    assert provider.oracle(Task((1, 2, 3), "fare", -50)) == [3, 0, 3]


def test_parallel_chunks_and_singletons_share_one_connection_off_loop(db, monkeypatch):
    async def run():
        provider = Provider(db, SIZE)
        fetch = provider.fetch
        threads = set()

        def observe(*args):
            threads.add(get_ident())
            return fetch(*args)

        monkeypatch.setattr(provider, "fetch", observe)
        task = Task(ORDER, "fare", 100)
        expected = provider.oracle(task)
        args = [dict(part=p, **task.params()) for p in ORDER[:CAP]]
        chunk, projected, *singletons = await asyncio.gather(
            asyncio.to_thread(provider.batch, args),
            asyncio.to_thread(provider.push, args, None),
            *(provider.read_stats(p, **task.params()) for p in ORDER),
        )
        assert [row["hits"] for row in singletons] == expected
        assert [row["hits"] for row in chunk] == expected[:CAP]
        assert projected == [(True, count) for count in expected[:CAP]]
        assert (provider.statements, provider.ranges) == (len(ORDER) + 2, len(ORDER) + CAP * 2)
        assert threads and get_ident() not in threads
        provider.close()
        with pytest.raises(RuntimeError, match="closed"):
            await provider.read_stats(1, **task.params())

    asyncio.run(run())


def test_all_arms_reconstruct_order_and_charge_actual_traffic(db):
    async def run():
        async with session(db, SIZE) as bench:
            assert bench.client.protocol
            assert bench.client.counts["tools/list"] == 1
            assert set(ARMS) == {"mcp", "mcp_query", "v2_tuned", "v2_project", "v3"}
            for metric, threshold, first in [("fare", 100, 2), ("distance", 100, 1), ("payment", 2, 1)]:
                task = Task(ORDER, metric, threshold)
                expected = [1, first, 0, 3, first, 0, 0, 0, 1, 0, 0, first]
                assert bench.source.oracle(task) == expected
                for arm in ARMS:
                    catalog = {tool["name"] for tool in bench.catalog(arm)}
                    calls = task.calls(arm)
                    assert all(call["name"] in catalog for call in calls)
                    before = bench.client.counts.copy()
                    stats, results = await bench.trial(arm, task, expected, calls)
                    requests = 12 if arm == "mcp" else int(arm == "mcp_query")
                    statements, ranges = (12, 12) if arm == "mcp" else (2, 9)
                    assert bench.client.counts - before == Counter({"tools/call": requests})
                    assert (stats["mcp"], stats["sql"], stats["ranges"]) == (requests, statements, ranges)
                    assert (bench.source.statements, bench.source.ranges) == (statements, ranges)
                    if arm == "mcp":
                        assert [row["hits"] for row in results] == expected
                    elif arm == "mcp_query":
                        assert results == [{"value": expected}]
                    else:
                        assert results == [{"value": expected, "operations": {"read_stats": 12}}]
                    if arm == "v3":
                        assert stats["route"] in {"push", "batch"}
    asyncio.run(run())


def test_v3_alternate_mcp_deduplicates_and_rejects_unsupported_push(db):
    async def run():
        async with session(db, SIZE) as bench:
            doc = Task((3, 1, 3, 2), "fare", 100).doc()
            doc["output"]["select"] = "cents"
            program = bench.v3.compile(doc)
            with pytest.raises(ValueError, match="ineligible"):
                await program.run(force="push")
            assert (bench.source.statements, bench.source.ranges) == (0, 0)
            before = bench.client.counts.copy()
            answer = await program.run(force="mcp")
            assert answer.value == [300, 200, 300, 0]
            assert bench.client.counts - before == Counter({"tools/call": 3})
            assert (bench.source.statements, bench.source.ranges) == (3, 3)
            doc["output"].update(select="hits", where={"field": "rides", "op": "lt", "value": 3})
            with pytest.raises(ValueError, match="ineligible"):
                await bench.v3.compile(doc).run(force="push")
    asyncio.run(run())


@pytest.mark.parametrize("parts", [(), (0,), (21,), (1.0,), (False,), ("1",), (1,) * 257])
def test_invalid_partition_lists(parts):
    with pytest.raises(ValueError, match="partitions"):
        Task(parts, "fare", 100)


@pytest.mark.parametrize("metric, threshold", [("cost", 1), ("fare", 1.0), ("payment", True),
                                               ("distance", "10")])
def test_invalid_predicates(metric, threshold):
    with pytest.raises(ValueError, match="predicate"):
        Task((1,), metric, threshold)


def test_empty_invalid_and_oversize_requests_never_run_sql(db):
    for size in (0, SIZE + 1, True):
        with pytest.raises(ValueError):
            Provider(db, size)
    provider = Provider(db, SIZE)
    args = {"part": 1, "metric": "fare", "threshold": 0}
    for invalid in ([], [args] * (CAP + 1), [args, {**args, "part": True}]):
        with pytest.raises(ValueError):
            provider.batch(invalid)
    assert (provider.statements, provider.ranges) == (0, 0)
