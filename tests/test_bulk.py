"""Full-map dispatch preserves scalar validation, projection and trace semantics."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from toolplan.bindings import native_bindings, with_bulk
from toolplan.runtime import Runtime


def _read(sku: int):
    return {"sku": sku, "units": sku * 7 % 31}


def _mapped(items, *, concurrency=2):
    return {
        "steps": [{"id": "s", "tool": "_read", "each": items, "args": {"sku": "$item"}}],
        "output": {"source": "s"},
        "concurrency": concurrency,
    }


def _bindings(bulk, *, limit=3):
    table = native_bindings([_read], reads={"_read"})
    table["_read"] = with_bulk(table["_read"], bulk, limit=limit)
    return table


def test_full_map_is_one_dispatch_with_ordered_logical_trace_and_projection():
    items = [9, 1, 9]
    args = [{"sku": i} for i in items]
    bulk = Mock(side_effect=lambda rows: [_read(**row) for row in rows])
    document = _mapped(items, concurrency=1)
    document["output"].update(
        where={"field": "units", "op": "lt", "value": 5}, select="sku"
    )
    result = asyncio.run(Runtime(_bindings(bulk)).compile(document).run())
    bulk.assert_called_once_with(args)
    assert result.value == [9, 9]
    assert result.waves == [[("_read", row, _read(**row)) for row in args]]


def test_async_bulk_on_dynamic_map_respects_validation_and_logical_budget():
    items = [2, 4]

    def source():
        return {"items": items}

    bulk = AsyncMock(return_value=[_read(2), _read(4)])
    table = _bindings(bulk) | native_bindings([source], reads={"source"})
    document = _mapped("$src.items")
    document["steps"].insert(0, {"id": "src", "tool": "source"})
    with pytest.raises(ValueError, match="budget"):
        asyncio.run(Runtime(table, max_calls=2).compile(document).run())
    program = Runtime(table, max_calls=3).compile(document)
    items[1] = "invalid"
    with pytest.raises(ValueError, match="integer"):
        asyncio.run(program.run())
    bulk.assert_not_awaited()
    items[1] = 4
    result = asyncio.run(program.run())
    bulk.assert_awaited_once_with([{"sku": 2}, {"sku": 4}])
    assert result.value == [_read(2), _read(4)]
    assert [len(wave) for wave in result.waves] == [1, 2]


@pytest.mark.parametrize(("items", "sizes"), [
    ([], []), ([4], [1]), ([1, 2, 3, 4, 5], [2, 2, 1]),
])
def test_empty_singleton_and_over_limit_keep_original_schedule(items, sizes):
    bulk = Mock()
    result = asyncio.run(Runtime(_bindings(bulk)).compile(_mapped(items)).run())
    assert result.value == [_read(i) for i in items]
    assert [len(wave) for wave in result.waves] == sizes
    bulk.assert_not_called()


def test_shared_stage_keeps_original_schedule():
    bulk = Mock()
    document = _mapped([1, 2, 3])
    document["steps"].append({"id": "t", "tool": "_read", "args": {"sku": 4}})
    result = asyncio.run(Runtime(_bindings(bulk)).compile(document).run())
    assert [len(wave) for wave in result.waves] == [2, 2]
    assert result.value == [_read(1), _read(2), _read(3)]
    bulk.assert_not_called()


@pytest.mark.parametrize("response", [None, {}, [1], [1, 2, 3], (1, 2)])
def test_invalid_result_shape_aborts_without_scalar_replay(response):
    bulk = Mock(return_value=response)
    program = Runtime(_bindings(bulk)).compile(_mapped([1, 2]))
    with pytest.raises(ValueError, match="bulk results"):
        asyncio.run(program.run())
    bulk.assert_called_once()


def test_provider_failure_propagates_without_scalar_replay():
    bulk = AsyncMock(side_effect=RuntimeError("second row unavailable"))
    program = Runtime(_bindings(bulk)).compile(_mapped([1, 2]))
    with pytest.raises(RuntimeError, match="second row unavailable"):
        asyncio.run(program.run())
    bulk.assert_awaited_once()


def test_mutating_bulk_cannot_corrupt_inputs_or_cached_calls():
    def read(values: list[int]):
        return values

    def mutate(rows):
        rows[0]["values"].append(7)
        return [row["values"] for row in rows]

    table = native_bindings([read], reads={"read"})
    table["read"] = with_bulk(table["read"], mutate)
    program = Runtime(table).compile({
        "steps": [{"id": "s", "tool": "read", "args": {"values": [1]}, "each": [1, 2]}],
        "output": {"source": "s"},
    })
    for _ in range(2):
        result = asyncio.run(program.run())
        assert result.value == [[1, 7], [1]]
        assert [args for _, args, _ in result.waves[0]] == [{"values": [1]}, {"values": [1]}]


def test_bulk_requires_a_read_and_valid_limit():
    effectful = native_bindings([_read], reads=set())["_read"]
    with pytest.raises(ValueError, match="read-only"):
        with_bulk(effectful, Mock())
    with pytest.raises(ValueError, match="limit"):
        _bindings(Mock(), limit=1)
