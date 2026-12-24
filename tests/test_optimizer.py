"""V3 rewrites must preserve v2 results, order, validation and effect boundaries."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from toolplan.bindings import native_bindings, with_bulk
from toolplan.optimizer import Optimizer, ReadPolicy
from toolplan.routing import RouteSelector
from toolplan.runtime import Runtime


def plan(*steps, concurrency=2, **output):
    return {
        "steps": list(steps),
        "output": {"source": steps[-1]["id"], **output},
        "concurrency": concurrency,
    }


def one(name, key):
    return {"id": name, "tool": "read", "args": {"key": key}}


def many(name, keys):
    return {**one(name, "$item"), "each": keys}


def read(key: int):
    return {"key": key, "neighbors": [key, key + 1, key, key + 1]}


def table():
    return native_bindings([read], reads={"read"})


def test_cross_step_reuse_dynamic_partial_hits_duplicates_and_run_isolation():
    document = plan(
        one("a", 5), one("b", 5), one("c", "$b.key"), many("d", "$c.neighbors")
    )
    expected = asyncio.run(Runtime(table()).compile(document).run()).value
    calls = Mock(side_effect=lambda args: read(**args))
    bindings = {"read": replace(table()["read"], invoke=calls)}
    program = Optimizer(bindings, policies={"read": ReadPolicy("snapshot")}).compile(document)
    first = asyncio.run(program.run())
    assert first.value == expected
    assert first.operations == {"read": 7}
    assert [(d.route, d.logical, d.dispatched, d.calls) for d in first.decisions] == [
        ("scalar", 2, 1, 1), ("reuse", 1, 0, 0), ("scalar", 4, 1, 1)
    ]
    first.value[0]["neighbors"].clear()
    assert first.value[2] == expected[2]
    assert asyncio.run(program.run()).value == expected
    assert [c.args[0]["key"] for c in calls.call_args_list] == [5, 6, 5, 6]


def test_no_scope_means_no_dedup_or_batch_even_for_a_read_with_bulk():
    scalar, batch = Mock(side_effect=lambda args: read(**args)), Mock()
    binding = with_bulk(replace(table()["read"], invoke=scalar), batch)
    runtime = Optimizer({"read": binding}, policies={})
    result = asyncio.run(runtime.compile(plan(many("a", [1, 1, 2]))).run())
    assert result.value == [read(1), read(1), read(2)]
    assert scalar.call_count == 3
    batch.assert_not_called()
    assert asyncio.run(runtime.compile(plan(many("a", []))).run()).value == []
    assert scalar.call_count == 3


def test_only_approved_reads_can_be_rewritten_or_calibrated():
    binding = table()["read"]
    effect = replace(binding, read_only=False)
    with pytest.raises(ValueError, match="read-only"):
        Optimizer({"read": effect}, policies={"read": ReadPolicy("snapshot")})
    for alternative in (("alt", effect), ("push", binding), ("alt", replace(binding, name="other"))):
        policy = ReadPolicy("snapshot", alternatives=(alternative,))
        with pytest.raises(ValueError, match="alternate"):
            Optimizer(table(), policies={"read": policy})
    with pytest.raises(ValueError, match="scope"):
        ReadPolicy(" ")


def test_identical_writes_execute_in_order_and_invalidate_prior_reads():
    events = []

    def read(key: int):
        version = events.count("write")
        events.append(f"read {key} v{version}")
        return {"version": version}

    def write():
        events.append("write")

    bindings = native_bindings([read, write], reads={"read"})
    document = plan(
        one("a", 7), {"id": "b", "tool": "write"},
        {"id": "c", "tool": "write"}, one("d", 7)
    )
    program = Optimizer(bindings, policies={"read": ReadPolicy("s")}).compile(document)
    with pytest.raises(ValueError, match="writes"):
        asyncio.run(program.run(force="scalar"))
    assert events == []
    assert asyncio.run(program.run()).value == {"version": 2}
    assert events == ["read 7 v0", "write", "write", "read 7 v2"]


@pytest.mark.parametrize(("keys", "error"), [([1, 1, 1, 1], "budget"), ([1, "1"], "integer")])
def test_dynamic_inputs_checked_before_rewrites_or_provider_calls(keys, error):
    def source():
        return {"keys": keys}

    bindings = native_bindings([source, read], reads={"source", "read"})
    scalar, batch = Mock(), Mock()
    bindings["read"] = with_bulk(replace(bindings["read"], invoke=scalar), batch)
    runtime = Optimizer(bindings, policies={"read": ReadPolicy("s")}, max_calls=4)
    document = plan({"id": "ids", "tool": "source"}, many("a", "$ids.keys"))
    with pytest.raises(ValueError, match=error):
        asyncio.run(runtime.compile(document).run())
    scalar.assert_not_called()
    batch.assert_not_called()


def test_chunk_limits_global_concurrency_and_reassembly_across_read_groups():
    gate = asyncio.Event()
    active = peak = 0
    started, finished = [], []

    async def batch(args):
        nonlocal active, peak
        keys = [row["key"] for row in args]
        started.append(keys)
        active += 1
        peak = max(active, peak)
        if keys[0] == 3:
            await gate.wait()
        else:
            gate.set()
        await asyncio.sleep(0)
        finished.append(keys)
        active -= 1
        return [read(key) for key in keys]

    binding = with_bulk(table()["read"], batch, limit=2)
    bindings = {"read": binding, "other": replace(binding, name="other")}
    policies = {name: ReadPolicy("same-snapshot") for name in bindings}
    keys = [3, 1, 3, 4, 5, 2, 6, 7]
    document = plan(
        many("a", keys), {**many("b", [8, 9, 10]), "tool": "other"},
        source="a", select="key", concurrency=2,
    )
    program = Optimizer(bindings, policies=policies).compile(document)
    result = asyncio.run(asyncio.wait_for(program.run(force="batch"), timeout=5))
    assert result.value == keys
    assert peak == 2
    # The scalar binding handles the single leftover key for each group.
    assert sorted(started) == sorted([[3, 1], [4, 5], [2, 6], [8, 9]])
    assert finished.index([4, 5]) < finished.index([3, 1])
    assert {d.tool: d.calls for d in result.decisions} == {"read": 4, "other": 2}


def test_filtered_pushdown_preserves_ordinals_repeats_and_chunk_boundaries():
    document = plan(
        many("a", [5, 2, 4, 2, 7, 1]), select="key",
        where={"field": "key", "op": "lt", "value": 4},
    )
    chunks = []

    async def push(args, output):
        keys = [row["key"] for row in args]
        chunks.append(keys)
        threshold = output.where.value
        output.where.value = 100  # Changes must not escape the callback.
        return [(True, key) if key < threshold else (False, None) for key in keys]

    policy = ReadPolicy("s", push=push, supports=lambda out: out.select == "key", limit=2)
    program = Optimizer(table(), policies={"read": policy}).compile(document)
    expected = asyncio.run(Runtime(table()).compile(document).run()).value
    for _ in range(2):
        chunks.clear()
        result = asyncio.run(program.run(force="push"))
        assert result.value == expected == [2, 2, 1]
        assert sorted(chunks) == sorted([[5, 2], [4, 7], [1]])
        assert result.decisions[0].calls == 3


@pytest.mark.parametrize("document", [
    plan(many("a", [1, 2])),  # Complete rows are required.
    plan(many("a", [1, 2]), select="neighbors"),  # Unsupported field.
    plan(one("a", 1), many("b", [1, 2]), select="key"),  # Mixed group.
    plan(one("a", 1), many("b", "$a.neighbors"), select="key"),  # Partial memo hit.
    plan(many("a", [1, 2]), one("b", 3), one("c", "$b.key"), source="a", select="key"),
])
def test_only_supported_unmixed_terminal_maps_can_push(document):
    push = AsyncMock()
    policy = ReadPolicy("s", push=push, supports=lambda output: output.select == "key")
    expected = asyncio.run(Runtime(table()).compile(document).run()).value
    program = Optimizer(table(), policies={"read": policy}).compile(document)
    assert asyncio.run(program.run()).value == expected
    push.assert_not_awaited()


@pytest.mark.parametrize("reply", [
    None, [(True, 1)], [(True, 1), (False, "leaked")], [(1, 1), (False, None)],
    [(True, 1), (False,)], [(True, 1), None],
])
def test_partial_or_malformed_pushdown_aborts_without_fallback(reply):
    scalar, push = Mock(), AsyncMock(return_value=reply)
    bindings = {"read": replace(table()["read"], invoke=scalar)}
    policy = ReadPolicy("s", push=push, supports=lambda _: True)
    program = Optimizer(bindings, policies={"read": policy}).compile(
        plan(many("a", [1, 2]), select="key")
    )
    with pytest.raises(ValueError, match="position"):
        asyncio.run(program.run(force="push"))
    scalar.assert_not_called()
    push.assert_awaited_once()


def test_failed_chunk_cancels_sibling_and_stops_dependent_writes_without_replay():
    started, stopped = asyncio.Event(), asyncio.Event()
    effects = []

    def commit():
        effects.append("write")

    async def batch(args):
        if args[0]["key"] == 3:
            await started.wait()
            raise ValueError("partial provider failure")
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    scalar = Mock()
    bindings = native_bindings([read, commit], reads={"read"})
    bindings["read"] = with_bulk(replace(bindings["read"], invoke=scalar), batch, limit=2)
    document = plan(many("a", [1, 2, 3, 4]), {"id": "w", "tool": "commit"})
    program = Optimizer(bindings, policies={"read": ReadPolicy("s")}).compile(document)
    with pytest.raises(ExceptionGroup) as exc:
        asyncio.run(asyncio.wait_for(program.run(), timeout=5))
    assert "partial provider failure" in str(exc.value.exceptions[0])
    assert stopped.is_set() and not effects
    scalar.assert_not_called()


def test_forced_calibration_freezes_choice_and_separates_other_snapshot(monkeypatch):
    # The prior favors a batch. Measured timings favor scalar. Subsequent
    # held-out timings reverse the outcome but cannot influence selection.
    ticks = iter([0, 1, 1, 9, 9, 50, 50, 100, 100, 101])
    monkeypatch.setattr("toolplan.optimizer.perf_counter_ns", lambda: next(ticks) * 1_000_000)
    bindings = {"read": with_bulk(table()["read"], lambda args: [read(**a) for a in args])}
    selector = RouteSelector(explore=True)  # Exercise the legacy v3 research selector explicitly.
    document = plan(many("a", [3, 1, 2, 3]), concurrency=1)

    def compile_for(scope):
        return Optimizer(
            bindings, policies={"read": ReadPolicy(scope)}, selector=selector
        ).compile(document)

    program = compile_for("first")
    for route in ("scalar", "batch"):
        assert asyncio.run(program.run(force=route)).decisions[0].route == route
    selector.freeze()
    for _ in range(2):
        decision = asyncio.run(program.run()).decisions[0]
        assert decision.estimates_ms == {"scalar": 1, "batch": 8}
        assert decision.route == "scalar"
    assert asyncio.run(compile_for("second").run()).decisions[0].route == "batch"


def test_narrower_alternate_is_eligible_only_when_all_inputs_fit():
    from jsonschema import Draft202012Validator

    calls = Mock(side_effect=lambda args: read(**args))
    validator = Draft202012Validator({"properties": {"key": {"maximum": 3}}})
    alternate = replace(table()["read"], invoke=calls, validator=validator)
    policy = ReadPolicy("s", alternatives=(("remote", alternate),))
    optimizer = Optimizer(table(), policies={"read": policy})
    wide = optimizer.compile(plan(many("a", [1, 4, 1])))
    with pytest.raises(ValueError, match="ineligible"):
        asyncio.run(wide.run(force="remote"))
    assert asyncio.run(wide.run()).value == [read(1), read(4), read(1)]
    calls.assert_not_called()
    narrow = optimizer.compile(plan(many("a", [1, 2, 1])))
    assert asyncio.run(narrow.run(force="remote")).value == [read(1), read(2), read(1)]
    assert calls.call_count == 2


def test_supports_probe_cannot_change_output_or_force_unsupported_push():
    def unsupported(output):
        output.select = "neighbors"
        return False

    push = Mock()
    policy = ReadPolicy("s", push=push, supports=unsupported)
    program = Optimizer(table(), policies={"read": policy}).compile(
        plan(many("a", [2, 2, 1]), select="key")
    )
    with pytest.raises(ValueError, match="ineligible"):
        asyncio.run(program.run(force="push"))
    assert asyncio.run(program.run()).value == [2, 2, 1]
    assert program.output.select == "key"
    push.assert_not_called()
