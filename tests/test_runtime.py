"""Compiler and executor tests using actual native bindings."""

import asyncio
from graphlib import CycleError

import pytest

from toolplan.bindings import native_bindings
from toolplan.fixtures import cart_open, inventory_get, repo_read, repo_search
from toolplan.runtime import Runtime


def plan(*steps, **output):
    return {"steps": list(steps), "output": {"source": steps[-1]["id"], **output}}


def stock(name, sku, **options):
    return {"id": name, "tool": "inventory_get", "args": {"sku": sku}, **options}


@pytest.fixture(scope="module")
def bindings():
    return native_bindings(
        [inventory_get, repo_search, repo_read, cart_open],
        reads={"inventory_get", "repo_search", "repo_read"},
    )


@pytest.mark.parametrize(("document", "error"), [
    (plan({"id": "w", "tool": "shell"}), "unavailable tool"),
    (plan({"id": "read", "tool": "inventory_get"}), "missing arguments"),
    (plan({"id": "w", "tool": "cart_open", "args": {"admin": True}}), "unknown arguments"),
    (plan(stock("x", True)), "invalid literal"),
    (plan(stock("x", "$item")), "requires each"),
    (plan(stock("x", "$missing.sku")), "unknown references"),
    (plan(stock("x", "$x[0]")), "invalid reference"),
    (plan(stock("x", 1), stock("x", 2)), "unique"),
    (plan(stock("item", 1)), "item"),
    (plan({"id": "w", "tool": "cart_open", "each": [1, 2]}), "read-only"),
    (plan(stock("x", 1), source="absent"), "output source"),
    (plan(stock("x", 1)) | {"concurrency": 0}, "concurrency"),
    (plan(stock("x", 1)) | {"concurrency": 33}, "concurrency"),
    (plan(stock("x", 1, code="forbidden")), "Extra inputs"),
])
def test_bad_plans_rejected_at_compile_time(bindings, document, error):
    with pytest.raises(ValueError, match=error):
        Runtime(bindings).compile(document)


def test_cycles_and_forward_dependencies(bindings):
    runtime = Runtime(bindings)
    first = stock("first", "$later.sku")
    with pytest.raises(CycleError):
        runtime.compile(plan(first, stock("later", "$first.sku")))
    program = runtime.compile(plan(first, stock("later", 5), source="first"))
    result = asyncio.run(program.run())
    assert result.value == inventory_get(5)
    assert [len(wave) for wave in result.waves] == [1, 1]


@pytest.mark.parametrize(("term", "expected"), [
    ("legacy_total", ["src/cart.py", "src/checkout.py", "tests/test_checkout.py"]),
    ("no_such_name", []),
])
def test_map_resolves_prior_list_and_projects_in_order(bindings, term, expected):
    document = plan(
        {"id": "find", "tool": "repo_search", "args": {"term": term}},
        {"id": "read", "tool": "repo_read", "each": "$find.paths", "args": {"path": "$item"}},
        where={"field": "content", "op": "contains", "value": "legacy_total("},
        select="path",
    )
    result = asyncio.run(Runtime(bindings).compile(document).run())
    assert result.value == expected
    assert [len(wave) for wave in result.waves] == ([1, 3] if expected else [1])


def test_budget_checked_at_compile_and_again_after_expansion(bindings):
    runtime = Runtime(bindings, max_calls=3)
    with pytest.raises(ValueError, match="budget"):
        runtime.compile(plan(stock("s", "$item", each=[1, 2, 3, 4])))
    document = plan(
        {"id": "find", "tool": "repo_search", "args": {"term": "legacy_total"}},
        {"id": "read", "tool": "repo_read", "each": "$find.paths", "args": {"path": "$item"}},
    )
    program = runtime.compile(document)
    with pytest.raises(ValueError, match="budget"):
        asyncio.run(program.run())


def test_validate_all_resolved_inputs_before_invoking_a_wave():
    seen = []

    def read(sku: int):
        seen.append(sku)

    runtime = Runtime(native_bindings([read], reads={"read"}))
    document = plan({
        "id": "read", "tool": "read", "each": [{"sku": 1}, {"sku": "2"}],
        "args": {"sku": "$item.sku"},
    })
    with pytest.raises(ValueError, match="integer"):
        asyncio.run(runtime.compile(document).run())
    assert seen == []


def test_cache_reuses_code_without_reusing_effects_or_receipts():
    calls = []

    def write(label: str):
        calls.append(label)
        return len(calls)

    document = plan({"id": "op", "tool": "write", "args": {"label": "$$literal"}})
    runtime = Runtime(native_bindings([write], reads=set()), max_calls=1)
    program = runtime.compile(document)
    assert program is runtime.compile(dict(reversed(document.items())))
    document["steps"][0]["args"]["label"] = "changed"
    assert runtime.compile(document) is not program
    assert calls == []
    assert asyncio.run(program.run()).value == 1
    assert asyncio.run(program.run()).value == 2
    assert calls == ["$literal", "$literal"]
    with pytest.raises(ValueError, match="unavailable"):
        Runtime({}).compile(document)


def test_native_mutations_cannot_leak_into_cached_literals_or_prior_results():
    def append(values: list[int]):
        values.append(42)
        return {"values": values}

    document = plan(
        {"id": "a", "tool": "append", "args": {"values": [1]}},
        {"id": "b", "tool": "append", "args": {"values": "$a.values"}},
    )
    program = Runtime(native_bindings([append], reads=set())).compile(document)
    first = asyncio.run(program.run())
    second = asyncio.run(program.run())
    assert first.value == second.value == {"values": [1, 42, 42]}
    assert first.waves[0][0][2] == {"values": [1, 42]}
    first.value["values"].clear()
    assert second.value == {"values": [1, 42, 42]}


def test_writes_are_barriers_even_without_explicit_dependencies():
    events = []

    async def read(label: str):
        await asyncio.sleep(0)
        events.append(label)

    def write(label: str):
        events.append(label)

    runtime = Runtime(native_bindings([read, write], reads={"read"}))
    kinds = ["read", "read", "write", "read", "write"]
    steps = [
        {"id": f"s{i}", "tool": kind, "args": {"label": str(i)}}
        for i, kind in enumerate(kinds)
    ]
    result = asyncio.run(runtime.compile(plan(*steps)).run())
    assert [len(wave) for wave in result.waves] == [2, 1, 1, 1]
    assert set(events[:2]) == {"0", "1"}
    assert events[2:] == ["2", "3", "4"]


def test_parallel_read_limit_and_result_order_without_timing_thresholds():
    finished = []
    gates = [asyncio.Event(), asyncio.Event()]

    async def read(index: int):
        gate = gates[index // 2]
        if index % 2:
            gate.set()
        else:
            await gate.wait()
        finished.append(index)
        return {"index": index}

    document = plan(
        {"id": "s", "tool": "read", "each": [0, 1, 2, 3], "args": {"index": "$item"}},
        select="index",
    )
    document["concurrency"] = 2
    program = Runtime(native_bindings([read], reads={"read"})).compile(document)
    result = asyncio.run(asyncio.wait_for(program.run(), timeout=5))
    assert finished == [1, 0, 3, 2]
    assert [len(wave) for wave in result.waves] == [2, 2]
    assert result.value == [0, 1, 2, 3]


def test_failed_parallel_read_cancels_sibling_and_stops_later_effects():
    started = asyncio.Event()
    events = []

    async def read(index: int):
        if index:
            await started.wait()
            raise ValueError("read failed")
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            events.append("sibling stopped")

    def write():
        events.append("write")

    document = plan(
        {"id": "s", "tool": "read", "each": [0, 1], "args": {"index": "$item"}},
        {"id": "effect", "tool": "write"},
    )
    program = Runtime(native_bindings([read, write], reads={"read"})).compile(document)
    with pytest.raises(ExceptionGroup) as error:
        asyncio.run(asyncio.wait_for(program.run(), timeout=5))
    assert "read failed" in str(error.value.exceptions[0])
    assert events == ["sibling stopped"]
