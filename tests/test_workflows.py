"""Compare full call sequences and verify the measurements independently."""

import asyncio
import json
import re
import sys

import tiktoken

from toolplan.benchmark import EXAMPLES, EXPECTED, measure, reference, report, save
from toolplan.bridge import connect
from toolplan.demo import native, receipt, remote


def _normalize(waves):
    # Cart IDs are deliberately unique for each execution. All other arguments
    # and returned fields, including revisions and subtotal, must match exactly.
    return re.sub(r"cart-\d{9}", "<cart>", json.dumps(waves, sort_keys=True))


def test_identical_workflows_across_transports():
    async def exercise():
        async with connect(sys.executable, ["-m", "toolplan.server"]) as bridge:
            local, client = native(), remote(bridge)
            for task, expected in EXPECTED.items():
                plan = json.loads((EXAMPLES / f"{task}.json").read_text(encoding="utf-8"))
                baseline = await reference(bridge, task)
                assert receipt(baseline) == expected
                for runtime in (local, client):
                    execution = await runtime.compile(plan).run()
                    assert receipt(execution) == expected
                    assert _normalize(execution.waves) == _normalize(baseline.waves)
                result = await bridge.call("execute_plan", {"plan": plan})
                assert result == expected
            assert bridge.counts["tools/call"] == 67

    asyncio.run(exercise())


def test_real_benchmark_round_trips_and_token_audit(tmp_path):
    data, audit = asyncio.run(measure(2, 1))
    save(tmp_path, data, audit)
    assert json.loads((tmp_path / "measurements.json").read_text(encoding="utf-8")) == data
    assert (tmp_path / "REPORT.md").read_text(encoding="utf-8") == report(data)
    assert len(data["results"]) == 12
    assert data["setup"]["session_requests_including_warmups"]["tools/call"] == 3 * 67
    encoder = tiktoken.get_encoding("o200k_base")
    for row in data["results"]:
        key = row["task"] + "/" + row["mode"]
        assert len(data["elapsed_ns"][key]) == 2
        assert 0 < row["p50_ms"] <= row["p95_ms"]
        expected = 24 if row["task"] == "inventory" else 4
        assert row["round_trips"] == {"native": 0, "mcp_plan": 1}.get(row["mode"], expected)
        tokens = row["tokens"]
        assert tokens["model_turns"] == len(audit[key])
        for kind in ("input", "output"):
            assert tokens[kind + "_tokens"] == sum(
                len(encoder.encode_ordinary(turn[kind])) for turn in audit[key]
            )
        if row["mode"] != "mcp_tools":
            assert audit[key] == audit[row["task"] + "/native"]


def test_mixed_bindings():
    from toolplan.bindings import mcp_bindings, native_bindings
    from toolplan.runtime import Runtime

    def double(number: int):
        return number * 2

    async def exercise():
        async with connect(sys.executable, ["-m", "toolplan.server"]) as bridge:
            tools = mcp_bindings(bridge, allowed={"inventory_get"}, reads={"inventory_get"})
            tools.update(native_bindings([double], reads={"double"}))
            program = Runtime(tools).compile({
                "steps": [
                    {"id": "stock", "tool": "inventory_get", "args": {"sku": 5}},
                    {"id": "twice", "tool": "double", "args": {"number": "$stock.units"}},
                ],
                "output": {"source": "twice"},
            })
            assert (await program.run()).value == 8
            assert bridge.counts["tools/call"] == 1

    asyncio.run(exercise())
