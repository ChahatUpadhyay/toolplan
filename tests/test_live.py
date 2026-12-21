"""The ordinary test suite never invokes a paid planner."""

import asyncio
from copy import deepcopy
import json

import pytest

from toolplan.live import _extract, live, save_live, validate_action
from toolplan.network import CALLS, LOW, PLAN


def _action():
    return {"calls": [{"name": "execute_plan", "arguments": {"plan": deepcopy(PLAN)}}]}


def test_cli_filters_usage_and_refuses_unexpected_actions():
    events = [
        {"type": "thread.started", "thread_id": "ignore"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "[1,2]"}},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 4}},
    ]
    assert _extract(events) == ([1, 2], {"input_tokens": 10, "output_tokens": 4})
    with pytest.raises(ValueError):
        _extract(events[:-1])
    with pytest.raises(ValueError):
        _extract([{"type": "item.completed", "item": {"type": "command_execution"}}, *events])


def test_live_validates_read_set_and_projection_before_execution():
    with pytest.raises(ValueError):
        validate_action({"calls": CALLS[:-1]}, "mcp_tools")
    for change in [{"tool": "cart_add"}, {"each": [1, 1, 5]}, {"args": {"sku": 1}}]:
        action = _action()
        action["calls"][0]["arguments"]["plan"]["steps"][0].update(change)
        with pytest.raises(ValueError):
            validate_action(action, "native")
    action = _action()
    action["calls"][0]["arguments"]["plan"]["output"]["select"] = "notes"
    with pytest.raises(ValueError):
        validate_action(action, "native")


def test_two_turn_loop_with_fixture_generations_and_real_http(tmp_path):
    outputs = iter([{"calls": CALLS}, LOW, _action(), []])

    def fixture(request):
        return {"request": request, "response": next(outputs), "elapsed_ms": 1.0,
                "usage": {"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 10}}

    records = asyncio.run(live(fixture))
    assert records["mcp_tools"]["correct"]
    assert not records["native"]["correct"]
    assert len(records["mcp_tools"]["turns"][1]["request"]["results"]) == 31
    assert len(records["native"]["turns"][1]["request"]["results"]) == 1
    for r in records.values():
        assert r["usage"]["input_tokens"] == 200
        assert r["usage"]["cached_input_tokens"] == 120
        assert r["usage"]["output_tokens"] == 20
    save_live(tmp_path, records)
    assert json.loads((tmp_path / "live.json").read_text(encoding="utf-8")) == records
