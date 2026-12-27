"""Pilot rehearsal and metering checks. Never open an external model connection."""

import asyncio
from dataclasses import replace
from decimal import Decimal
import json
import os
from types import SimpleNamespace

import pytest

from scale import phase6_live as pilot


def approval():
    return pilot.Approval(True, pilot.MODEL, pilot.RESERVE * 96, pilot.fingerprint(pilot.schedule()))


def response(**fields):
    return replace(pilot.Reply({}, pilot.MODEL, "low", 120, 20, 10, 15, 5), **fields)


def test_frozen_tasks_and_complete_schedule():
    jobs = pilot.schedule()
    assert len(jobs) == 48 and jobs == pilot.schedule()
    assert {(j["block"], j["case"], j["arm"]) for j in jobs} == {
        (b, c, a) for b in range(2) for c in ("fare", "distance", "card") for a in pilot.ARMS}
    assert len(pilot.ARMS) == 8
    assert pilot.RESERVE == Decimal("0.09216") and pilot.RESERVE * 96 == Decimal("8.84736")


def test_invalid_or_missing_approval_and_unverified_adapter_never_launch(tmp_path):
    async def forbidden(**kwargs):
        pytest.fail("no transport before approval")

    adapter = SimpleNamespace(open=forbidden, verified_limits=True, version="test", model=pilot.MODEL,
                              effort=pilot.EFFORT)
    for bad in (None, replace(approval(), approved=False), replace(approval(), schedule_id="old"),
                replace(approval(), ceiling_usd=Decimal("25.01")), replace(approval(), model="other")):
        with pytest.raises(PermissionError):
            asyncio.run(pilot.run_live(tmp_path / "missing", tmp_path / "out",
                                       approval=bad, adapter=adapter))
    adapter.verified_limits = False
    with pytest.raises(PermissionError):
        asyncio.run(pilot.run_live(tmp_path / "missing", tmp_path / "out",
                                   approval=approval(), adapter=adapter))
    assert not list(tmp_path.iterdir())


def test_meter_reads_and_writes_separately_and_reserves_before_send():
    budget = pilot.Budget(pilot.RESERVE)
    budget.reserve()
    assert budget.reserved == pilot.RESERVE
    turn = {}
    budget.settle(response(), turn)
    assert budget.charged == Decimal("0.0004435") and budget.reserved == 0
    assert turn["write_30m_tokens"] == 15 and turn["cached_input_tokens"] == 10
    with pytest.raises(pilot.Stop, match="budget_exhausted"):
        budget.reserve()
    budget = pilot.Budget(pilot.LIMIT)
    for _ in range(96):
        budget.reserve()
        budget.settle(response(input_tokens=pilot.MAX_INPUT, output_tokens=pilot.MAX_OUTPUT,
                               cached_input_tokens=0, write_30m_tokens=0, write_12h_tokens=16384), {})
    with pytest.raises(pilot.Stop, match="budget_exhausted"):
        budget.reserve()
    assert budget.charged == pilot.RESERVE * 96


@pytest.mark.parametrize("fields,code", [
    (dict(cached_input_tokens=None), "missing_usage"),
    (dict(write_12h_tokens=None), "missing_usage"),
    (dict(output_tokens=False), "missing_usage"),
    (dict(cached_input_tokens=101), "inconsistent_cache_counts"),
    (dict(input_tokens=16385), "meter_limit_violation"),
    (dict(output_tokens=1025), "meter_limit_violation"),
    (dict(model="other"), "model_or_effort_changed"),
    (dict(effort="higher"), "model_or_effort_changed"),
])
def test_meter_halts_even_on_failed_turn(fields, code):
    budget = pilot.Budget(pilot.LIMIT)
    budget.reserve()
    with pytest.raises(pilot.Stop, match=code):
        budget.settle(response(failed=True, **fields), {})
    assert (budget.reserved or budget.charged) > 0


def test_rehearsal_dispatches_all_interfaces_without_inference(tmp_path, monkeypatch):
    jobs = pilot.schedule()[:8]
    monkeypatch.setattr(pilot, "schedule", lambda: jobs)
    monkeypatch.setattr(pilot, "snapshot", lambda: {"head": "test"})
    path = tmp_path / "scripted.json"
    data = asyncio.run(pilot.dry_run(path, os.environ.get("TOOLPLAN_V3_ARCHIVE")))
    assert data == json.loads(path.read_bytes())
    assert data["status"] == "complete" and data["simulated"]
    assert data["provider_turns"] == 0 and data["charged_usd"] == "0"
    rows = data["attempts"]
    assert {row["arm"] for row in rows} == set(pilot.ARMS)
    for row in rows:
        assert row["ok"] and row["traffic"]["sql"] >= 1 and row["model_turns"] == 2
        assert row["model_ns"] is row["total_tokens"] is row["cost_usd"] is None
        first, second = row["turns"]
        if row["arm"].endswith("_fresh"):
            assert first["mode"] == second["mode"] == "fresh"
            assert second["replay_wire_tokens"] == second["replay_input_tokens"]
        else:
            assert first["mode"] == "start" and second["mode"] == "delta"
            assert second["replay_wire_tokens"] < second["replay_input_tokens"]
    with pytest.raises(FileExistsError):
        asyncio.run(pilot.dry_run(path))


class Adapter:
    def __init__(self, replies):
        self.calls, self.replies, self.closed = [], iter(replies), 0

    async def open(self, *, persistent):
        assert persistent
        return self

    async def send(self, messages, *, tools, max_input_tokens, max_output_tokens):
        assert (max_input_tokens, max_output_tokens) == (16384, 1024)
        self.calls.append((messages, tools))
        return next(self.replies)

    async def close(self):
        self.closed += 1


def test_validated_action_only_and_failed_attempt_usage_retained():
    async def exercise():
        case = "fare"
        n, task, _, _ = pilot.CASES[case]
        expected = [3] * len(task.parts)
        results = [{"value": expected}]
        calls = []

        async def trial(arm, current, oracle, proposed):
            calls.append(proposed)
            return {"ns": 1}, results

        h = SimpleNamespace(source=SimpleNamespace(size=n), catalog=lambda _: [{"name": "query"}],
                            trial=trial)
        row = {"arm": "mcp_query", "case": case, "simulated": False, "turns": [], "ok": False}
        bad = Adapter([response(content={"calls": [{"name": "other", "arguments": {"x": "secret"}}]})])
        await pilot.attempt(row, h, None, task, expected, pilot.Budget(Decimal(1)), bad, lambda: None)
        pilot._totals(row)
        assert row["error"] == "invalid_plan" and not calls and row["model_turns"] == 1
        assert row["input_tokens"] == 120 and row["uncached_input_tokens"] == 110
        assert "secret" not in json.dumps(row)
        row["turns"] = []
        adapter = Adapter([response(content={"calls": task.calls("mcp_query")}),
                           response(content={"count": 3, "parts": list(task.parts)})])
        await pilot.attempt(row, h, None, task, expected, pilot.Budget(Decimal(1)), adapter, lambda: None)
        pilot._totals(row)
        assert row["ok"] and row["total_tokens"] == 280 and adapter.closed == 1
        assert calls == [task.calls("mcp_query")]
        assert adapter.calls[-1] == ([{"role": "tool", "content": results}], None)
        assert [m["role"] for m in adapter.calls[0][0]] == ["system", "user"]

    asyncio.run(exercise())


def test_untrusted_provider_fields_cannot_leave_the_host():
    with pytest.raises(pilot.Stop, match="unexpected_aggregate"):
        pilot.aggregate([{"hits": 1, "extra": "secret"}], "mcp")
    with pytest.raises(pilot.Stop, match="unexpected_aggregate"):
        pilot.aggregate([{"value": [4], "extra": "secret"}], "mcp_query")
