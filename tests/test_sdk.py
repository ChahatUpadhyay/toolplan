"""Versioned public API tests. No CLI subprocess, credentials or external service."""

import asyncio
import json
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from toolplan import ReadPolicy, Toolplan, ToolplanError, schema
from toolplan._schemas import definitions
from toolplan.bindings import native_bindings
from toolplan.resilience import with_retries
from toolplan.runtime import Runtime


def lookup(n: int) -> dict[str, Any]:
    return {"id": n, "next": [n, n + 1, n]}


def plan():
    return {"version": "1", "steps": [
        {"id": "first", "tool": "lookup", "args": {"n": 2}},
        {"id": "more", "tool": "lookup", "each": "$first.next", "args": {"n": "$item"}},
    ], "output": {"source": "more", "select": "id"}}


def check(kind, data):
    Draft202012Validator(schema(kind)).validate(data)


def test_packaged_schemas_match_generator():
    for kind, body in definitions():
        Draft202012Validator.check_schema(body)
        assert schema(kind) == body
    check("plan", plan())
    first = schema("plan")
    first.clear()
    assert schema("plan")
    with pytest.raises(ValueError):
        schema("../other")


def test_inspection_does_not_invoke_tools_or_provider_hooks():
    def fail(*args):
        pytest.fail("inspection contacted provider")

    def lookup(n: int):
        fail()

    app = Toolplan().register(lookup, read_only=True, bulk=fail,
                              policy=ReadPolicy("fixture", push=fail, supports=fail))
    assert app.validate(plan()) == {"version": "1", "valid": True, "legacy": False}
    details = app.explain(plan())
    check("explanation", details)
    first, second = details["stages"]
    assert first[0]["logicalCalls"] == 1
    assert second[0]["logicalCalls"] is None
    assert second[0]["references"] == ["$first.next", "$item"]
    assert second[0]["reuseAllowed"]
    doc = plan()
    doc["steps"][1]["each"] = [1, 2]
    app.explain(doc)
    assert app.catalog(["lookup"])[0]["bulkLimit"] == 256


@pytest.mark.parametrize("invalid", ["2", "1.0", False, None, [], 1, {}])
def test_version_rejected_by_both_entry_points_before_any_write(invalid):
    def charge():
        pytest.fail("unexpected write")
    doc = {"version": invalid, "steps": [{"id": "s", "tool": "charge"}],
           "output": {"source": "s"}}
    with pytest.raises(ToolplanError) as error:
        asyncio.run(Toolplan().register(charge).run(doc))
    assert error.value.code == "unsupported_version"
    check("error", error.value.to_dict())
    with pytest.raises(ValueError):
        Runtime(native_bindings([charge], reads=set())).compile(doc)


def test_legacy_is_explicit_and_registration_is_atomic():
    app = Toolplan(allow_legacy=False).register(lookup, read_only=True)
    doc = plan()
    del doc["version"]
    with pytest.raises(ToolplanError, match="Explicit"):
        app.validate(doc)
    assert Toolplan().register(lookup, read_only=True).validate(doc)["legacy"]
    for kwargs in [{"read_only": "false"}, {"policy": ReadPolicy("bad")}, {"read_only": True}]:
        with pytest.raises(ToolplanError) as exc:
            app.register(lookup, **kwargs)
        assert exc.value.code == "invalid_binding"
    assert app.catalog()[0]["readOnly"] is True
    with pytest.raises(ToolplanError) as error:
        app.catalog(["unknown"])
    assert error.value.code == "unknown_tool"


def test_prepared_program_and_compact_result_do_not_leak_intermediates():
    app = Toolplan().register(lookup, read_only=True, policy=ReadPolicy("fixture"))
    doc = plan()
    program = app.compile(doc)
    doc["steps"][0]["args"]["n"] = 99
    for _ in range(2):
        result = asyncio.run(program.run())
        assert result.to_dict() == {"version": "1", "value": [2, 3, 2], "operations": {"lookup": 4}}
        assert [d.calls for d in result.decisions] == [1, 1]
        receipt = result.to_dict(trace=True)
        check("result", receipt)
        check("trace", receipt["trace"])
        assert "next" not in json.dumps(receipt)
        assert "trace" not in result.to_dict()


def test_catalog_scoping_and_literal_fast_path():
    def echo(name: str) -> str:
        return name

    app = Toolplan().register(echo, read_only=True).register(lookup, read_only=True)
    only = app.catalog(["echo"])
    assert len(only) == 1 and only[0]["name"] == "echo"
    check("binding", only[0])
    only[0]["inputSchema"].clear()
    assert app.catalog("echo")[0]["inputSchema"]
    assert asyncio.run(app.call("echo", name="$literal")) == "$literal"
    with pytest.raises(ToolplanError) as exc:
        asyncio.run(app.call("echo", name=42))
    assert exc.value.code == "invalid_arguments"


def test_bulk_limit_reuse_and_argument_budget():
    seen = []
    def batch(rows):
        seen.append(len(rows))
        return [lookup(**row) for row in rows]

    app = Toolplan().register(lookup, read_only=True, bulk=batch, bulk_limit=2,
                              policy=ReadPolicy("v1"))
    doc = {"steps": [{"id": "r", "tool": "lookup", "each": [1, 2, 3, 1],
                      "args": {"n": "$item"}}], "output": {"source": "r", "select": "id"}}
    assert asyncio.run(app.run(doc)).value == [1, 2, 3, 1]
    assert seen == [2]
    with pytest.raises(ToolplanError, match="budget"):
        Toolplan(max_calls=3).register(lookup, read_only=True).validate(doc)


def test_unknown_write_outcome_stays_distinct_and_cancellation_propagates():
    def submit():
        raise TimeoutError("private provider message")

    def cancel():
        raise asyncio.CancelledError()

    app = Toolplan().bind(with_retries(native_bindings([submit], reads=set())["submit"]))
    app.register(cancel)
    with pytest.raises(ToolplanError) as error:
        asyncio.run(app.call("submit"))
    assert error.value.code == "outcome_unknown"
    assert "private" not in json.dumps(error.value.to_dict())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(app.call("cancel"))


def test_mcp_session_inspection_is_local_and_execution_uses_only_allowed_tools():
    from toolplan.bridge import connect_http, loopback

    async def exercise():
        async with loopback([lookup]) as url, connect_http(url) as client:
            app = Toolplan().register_mcp(client, allowed={"lookup"}, reads={"lookup"},
                                          policies={"lookup": ReadPolicy("frozen")})
            before = client.counts.copy()
            app.validate(plan())
            app.explain(plan())
            with pytest.raises(ToolplanError):
                await app.run(dict(plan(), version="next"))
            assert client.counts == before
            result = await app.run(plan())
            assert result.value == [2, 3, 2]
            assert client.counts["tools/call"] == 2
            async with app.session("lookup") as session:
                assert (await session.run(session.compact(plan())))["value"] == [2, 3, 2]
            assert (await app.call("lookup", n=3))["id"] == 3
            assert client.counts["tools/call"] == 5
            with pytest.raises(ToolplanError):
                app.register_mcp(client, allowed={"other"}, reads=set())
            assert len(app.catalog()) == 1

    asyncio.run(exercise())
