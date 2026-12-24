"""Provider replies must satisfy the declared wire contract before entering state."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Annotated
from unittest.mock import AsyncMock

import pytest
from pydantic import Field

from toolplan import Toolplan, ToolplanError
from toolplan.bindings import (
    InvalidOutput, can_project, mcp_bindings, native_bindings, validate_projection,
    with_bulk, with_output_schema,
)
from toolplan.optimizer import Optimizer, ReadPolicy
from toolplan.runtime import Output, Runtime


def read(key: int) -> dict[str, int]:
    return {"key": key}


def binding():
    return native_bindings([read], reads={"read"})["read"]


def same_key(args, row):
    return row["key"] == args["key"]


def read_then_write(source, *, many=False):
    effects = []

    def store():
        effects.append("write")

    table = {"read": source, **native_bindings([store], reads=set())}
    step = {"id": "source", "tool": "read", "args": {"key": 1}}
    if many:
        step.update(each=[1, 2], args={"key": "$item"})
    plan = {"steps": [step, {"id": "after", "tool": "store"}], "output": {"source": "source"}}
    return effects, table, plan


@pytest.mark.parametrize("bad", [False, 1.0, "1", -1, None])
def test_native_annotation_is_strict_and_validation_preserves_constraints(bad):
    async def lookup(key: int) -> Annotated[int, Field(ge=0)]:
        return bad

    tool = native_bindings([lookup], reads={"lookup"})["lookup"]
    with pytest.raises(InvalidOutput):
        asyncio.run(tool.call({"key": 1}))


def test_native_scalar_malformed_row_cannot_release_write_barrier():
    source = replace(binding(), invoke=AsyncMock(return_value={"key": "secret-value"}))
    effects, table, plan = read_then_write(source)
    with pytest.raises(InvalidOutput) as error:
        asyncio.run(Runtime(table).compile(plan).run())
    assert "secret-value" not in str(error.value)
    assert effects == []


def test_sdk_direct_and_planned_calls_use_the_same_host_output_contract():
    def lookup(key: int):
        return {"key": key + 1 if key else "private-provider-data"}

    schema = {"type": "object", "properties": {"key": {"type": "integer"}}, "required": ["key"]}
    app = Toolplan().register(lookup, output_schema=schema, read_only=True, correlate=same_key)
    for key in (0, 1):
        plan = {"steps": [{"id": "a", "tool": "lookup", "args": {"key": key}}],
                "output": {"source": "a"}}
        for run in (lambda: app.call("lookup", key=key), lambda: app.run(plan)):
            with pytest.raises(ToolplanError) as exc:
                asyncio.run(run())
            assert exc.value.code == "invalid_output"
            assert exc.value.report.outcomes == ("failed",)
            assert exc.value.report.attempts == 1
            assert "private" not in str(exc.value.to_dict())


@pytest.mark.parametrize("rows", [
    [{"key": 1}], [{"key": 2}, {"key": 1}], [{"key": 1}, {"key": 1}],
    [{"key": 1}, {"key": "2"}], [{"key": 1}, {}],
])
def test_missing_reordered_duplicate_or_malformed_batch_cannot_release_write_barrier(rows):
    async def batch(args):
        return rows

    source = with_bulk(replace(binding(), correlate=same_key), batch)
    effects, table, plan = read_then_write(source, many=True)
    original = Runtime(table).compile(plan)
    optimized = Optimizer(table, policies={"read": ReadPolicy("snapshot")}).compile(plan)
    for program in (original, optimized):
        with pytest.raises(InvalidOutput):
            asyncio.run(program.run())
        assert effects == []


def test_mutating_position_check_cannot_change_results_or_inputs():
    def check(args, row):
        args.clear()
        row.clear()
        return True

    tool = replace(binding(), correlate=check)
    args = {"key": 2}
    assert asyncio.run(tool.call(args)) == args == {"key": 2}


def test_discovered_mcp_output_contract_is_pinned_and_blocks_following_write():
    schema = {"type": "object", "properties": {"key": {"type": "integer"}}, "required": ["key"]}
    bridge = SimpleNamespace(
        call=AsyncMock(return_value={"key": "1"}),
        tools={"read": {"inputSchema": binding().validator.schema, "outputSchema": schema}},
    )
    source = mcp_bindings(bridge, allowed={"read"}, reads={"read"})["read"]
    schema.clear()
    effects, table, plan = read_then_write(source)
    with pytest.raises(InvalidOutput):
        asyncio.run(Runtime(table).compile(plan).run())
    bridge.call.assert_awaited_once_with("read", {"key": 1})
    assert effects == []


def test_alternate_cannot_weaken_primary_output_contract():
    def read(key: int):
        return {"key": str(key)}

    alternate = native_bindings([read], reads={"read"})["read"]
    policy = ReadPolicy("snapshot", alternatives=(("alternate", alternate),))
    _, table, plan = read_then_write(binding())
    plan["steps"].pop()  # Forced calibration is restricted to read-only plans.
    program = Optimizer(table, policies={"read": policy}).compile(plan)
    with pytest.raises(InvalidOutput):
        asyncio.run(program.run(force="alternate"))


def test_explicit_schema_preserves_local_refs_during_push_and_never_fetches_external_refs():
    schema = {
        "$defs": {"positive": {"type": "integer", "minimum": 1}},
        "properties": {"key": {"$ref": "#/$defs/positive"}},
        "additionalProperties": False,
    }
    tool = with_output_schema(binding(), schema)
    schema.clear()
    args = [{"key": 1}]
    result = Output(source="step", select="key")
    policy = SimpleNamespace(correlate_push=None)
    assert can_project(tool, "key")
    assert not can_project(tool, "other")
    validate_projection(tool, args, [(True, 1)], result, policy)
    with pytest.raises(InvalidOutput):
        validate_projection(tool, args, [(True, 0)], result, policy)
    remote = with_output_schema(binding(), {"$ref": "urn:example:absent"})
    assert not can_project(remote, "key")
    with pytest.raises(InvalidOutput):
        remote.validate_output({"key": 1})


@pytest.mark.parametrize("rows", [
    [(True, 1), (True, "2")], [(True, 2), (True, 1)],
    [(True, 1), (False, None)], [(True, 1)],
])
def test_optimized_push_rejects_wrong_type_order_and_unfiltered_omissions(rows):
    args = [{"key": 1}, {"key": 2}]
    tool = replace(binding(), correlate=same_key)
    _, table, plan = read_then_write(tool, many=True)
    plan["steps"].pop()
    plan["output"]["select"] = "key"
    push = AsyncMock(return_value=rows)
    policy = ReadPolicy("snapshot", push=push, supports=lambda out: True,
                        correlate_push=lambda arg, row, out: not row[0] or arg[out.select] == row[1])
    program = Optimizer(table, policies={"read": policy}).compile(plan)
    with pytest.raises(InvalidOutput):
        asyncio.run(program.run(force="push"))
    push.assert_awaited_once()
    assert push.await_args.args[0] == args


def test_projection_receives_explicit_filter_misses_and_requires_its_own_correlation():
    tool = replace(binding(), correlate=same_key)
    result = Output(source="step", select="key", where={"field": "key", "op": "lt", "value": 2})
    rows = [(True, 1), (False, None)]
    args = [{"key": 1}, {"key": 2}]
    with pytest.raises(InvalidOutput):
        validate_projection(tool, args, rows, result, SimpleNamespace(correlate_push=None))
    seen = []

    def check(arg, row, out):
        seen.append(row)
        return row == ((True, arg["key"]) if arg["key"] < out.where.value else (False, None))

    validate_projection(tool, args, rows, result, SimpleNamespace(correlate_push=check))
    assert seen == rows
    with pytest.raises(InvalidOutput):
        validate_projection(binding(), args, [(True, 1), (True, 2)], result,
                            SimpleNamespace(correlate_push=None))
