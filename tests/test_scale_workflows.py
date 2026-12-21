import asyncio
from types import SimpleNamespace

import duckdb
import pytest

from scale.bench import ratio_ci, totals, workload
from scale.harness import ARMS, session
from scale.live import CASES, LIVE_ARMS, expected_final, request, same, workflow


def generation(value):
    return {"response": value, "elapsed_ms": 25, "usage": {"input_tokens": 10,
            "output_tokens": 2, "cached_input_tokens": 7}, "error": None, "reported_model": None}


def test_bad_plans_fail_before_dispatch_and_retain_usage():
    h = SimpleNamespace(catalog=lambda arm: [])
    for wrong in [{"calls": []}, {"calls": [{"name": "read_stats", "arguments": {}}]}]:
        result = asyncio.run(workflow(h, "card", "mcp", [9]*20, lambda _: generation(wrong)))
        assert not result["correct"] and result["traffic"] is None
        assert result["usage"]["input_tokens"] == 10 and result["total_ms"] == 25
    assert not same({"value": [True]}, {"value": [1]})


@pytest.mark.parametrize("case", list(CASES))
def test_replay_both_turns_with_real_tools_and_generated_fixture(case):
    async def run():
        with duckdb.connect() as db:
            db.execute("CREATE TABLE trips AS SELECT i id,1 pickup,1 dropoff,1 payment,"
                       "3000 fare,500 distance FROM range(1,101) t(i)")
            async with session(db, 100) as h:
                _, task, _, extreme = CASES[case]
                expected = [5]*len(task.parts)
                assert h.source.oracle(task) == expected
                truth = {"count": 5, "parts": list(task.parts)}
                assert truth == expected_final(task, expected, extreme)
                assert request(case, "v3", h.catalog("v3")) == request(case, "v2_tuned", h.catalog("v2_tuned"))
                for arm in LIVE_ARMS:
                    turns = iter([generation({"calls": task.calls(arm)}), generation(truth)])
                    record = await workflow(h, case, arm, expected, lambda _: next(turns))
                    assert record["correct"] and record["cli_ms"] == 50
                    assert record["usage"]["input_tokens"] == 20
                    assert record["usage"]["cached_input_tokens"] == 14
                turns = iter([generation({"calls": task.calls("v3")}), generation({"count": -1, "parts": []})])
                failure = await workflow(h, case, "v3", expected, lambda _: next(turns))
                assert not failure["correct"] and failure["error"] == "incorrect final answer"
                assert failure["traffic"] and failure["usage_complete"]
    asyncio.run(run())


def test_paired_interval_and_physical_counts():
    samples = [{arm: {"route": arm, "ns": i * (2 if arm == "mcp" else 1),
                      "mcp": 0, "sql": 1, "ranges": 1, "tokens": 800} for arm in ARMS}
               for i in [1, 2, 3, 4, 5]]
    assert ratio_ci(samples, "mcp") == [2, 2, 2]
    assert totals(samples)["v3"]["ranges"] == 1
    assert len(workload("full", 0).parts) == 20
    assert len(workload("repeat", 0).parts) == 40
    assert len(set(workload("repeat", 0).parts)) == 20
