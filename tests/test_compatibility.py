"""Guard the model-facing v3 examples and actual transport counts."""

import asyncio
import json

from scale.baseline import REVISION
from scale.compatibility import FIXTURE, ROOT, capture


def test_candidate_matches_pinned_v3_contract(monkeypatch, tmp_path):
    # A caller's PYTHONPATH must never select the implementation under test.
    (tmp_path / "tiktoken.py").write_text("raise AssertionError('unexpected override')")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    expected = json.loads(FIXTURE.read_bytes())
    actual = {"revision": REVISION, **capture()}
    assert actual == expected
    # Python considers True == 1. Keep the serialized types as well.
    assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def test_public_sdk_accepts_legacy_and_explicitly_versioned_demo_plans():
    from toolplan import ReadPolicy, Toolplan
    from toolplan.demo import READS
    from toolplan.fixtures import FUNCTIONS

    async def run():
        app = Toolplan()
        for fn in FUNCTIONS:
            read = fn.__name__ in READS
            app.register(fn, read_only=read, policy=ReadPolicy("demo") if read else None)
        examples = json.loads(FIXTURE.read_bytes())["examples"]
        for name in ("inventory", "repository", "reuse", "checkout"):
            example = examples[name]
            plan = json.loads((ROOT / "examples" / f"{name}.json").read_bytes())
            for document in (plan, {"version": "1", **plan}):
                assert app.validate(document)["legacy"] == ("version" not in document)
                result = await app.run(document)
                assert result.to_dict() == {"version": "1", **example["receipt"]}
                assert sum(d.calls for d in result.decisions) == example["physical"]["v3"]["python_calls"]

    asyncio.run(run())


def test_compiled_replays_match_the_earlier_stdio_study():
    data = json.loads((ROOT / "results/measurements.json").read_bytes())
    examples = json.loads(FIXTURE.read_bytes())["examples"]
    for row in data["results"]:
        if row["mode"] == "mcp_tools":
            continue  # Primitive exchanges use a different model-facing transcript.
        example = examples[row["task"]]
        assert example["receipt"] == data["expected"][row["task"]]
        for field, value in example["tokens"].items():
            assert row["tokens"][field] == value
        if row["mode"] != "native":
            mode = "stdio" if row["mode"] == "mcp_compiled" else "stdio_plan"
            assert row["mcp_requests"] == example["physical"][mode]


def test_duplicate_reads_and_failure_boundaries():
    reference = json.loads(FIXTURE.read_bytes())
    examples = reference["examples"]
    assert set(examples) == {"inventory", "repository", "checkout", "reuse", "records"}
    reuse = examples["reuse"]
    assert reuse["logical_calls"] == 8
    assert reuse["physical"]["v3"]["python_calls"] == 4
    assert reuse["receipt"]["value"] == [5, 9, 9, 18, 5]
    records = examples["records"]
    assert records["logical_calls"] == 40
    assert records["physical"]["v3_record_http"] == {"provider_requests": 2, "ranges": 36}
    assert records["receipt"]["value"] == list(range(542, 577, 2)) + [554, 572]
    for transport in ("stdio", "http"):
        # A client-side invalid literal fails before sending any tool request.
        # A whole-plan server receives the plan before it can reject that literal.
        literal = reference["errors"]["bad_literal"]
        assert literal[transport]["mcp_calls"] == 0
        assert literal[transport + "_plan"]["mcp_calls"] == 1
        assert reference["errors"]["bad_sku"][transport]["mcp_calls"] == 1
