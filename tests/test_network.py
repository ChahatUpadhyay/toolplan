"""Matched HTTP routes, rolled-up request counts and failure evidence."""

import asyncio
import json

import pytest

from toolplan.network import LOW, ROUTES, measure_http, save_http


def test_real_http_run_counts_all_layers(tmp_path):
    data = asyncio.run(measure_http(runs=1, warmups=0, delay_ms=0, relay_ms=0))
    assert data["setup"] == {"server/discover": 1, "tools/list": 1}
    assert data["session_requests"]["tools/call"] == 64
    assert set(data["samples"]) == set(ROUTES)
    assert data["faults"]["read_503"] == {
        "answer": LOW, "http_requests": 32, "retries": [["inventory_get", 2]]
    }
    assert data["faults"]["lost_ack"] == {"events": ["committed"], "outcome": "unknown"}
    expected = {"mcp_tools": (31, 31), "mcp_compiled": (31, 31), "native": (0, 31),
                "mcp_plan": (1, 31), "mcp_bulk": (1, 1), "native_bulk": (0, 1)}
    for row in data["summary"]:
        assert expected[row["route"]] == (row["mcp"], row["api"])
        sample, = data["samples"][row["route"]]
        assert sample["value"] == LOW and 1 <= sample["peak"] <= 8
        assert row["p50_ms"] == row["p95_ms"] == sample["ns"] / 1e6
        assert row["tokens"]["model_turns"] == 2
    report = save_http(tmp_path, data)
    assert (tmp_path / "HTTP.md").read_text(encoding="utf-8") == report
    assert json.loads((tmp_path / "http.json").read_text(encoding="utf-8")) == data


@pytest.mark.parametrize("kw", [{"runs": 0}, {"warmups": -1}, {"relay_ms": float("inf")}])
def test_invalid_settings(kw):
    with pytest.raises(ValueError):
        asyncio.run(measure_http(**kw))
