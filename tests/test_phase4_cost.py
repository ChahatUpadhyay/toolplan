"""Check paired offline diagnostics without timing thresholds or Git history."""

import asyncio
import json
import sys
import zipfile

import pytest

import toolplan
from scale import phase4_cost as cost
from scale.baseline import ROOT
from toolplan.tokens import replay


def test_preserve_existing_output(tmp_path, monkeypatch):
    output = tmp_path / "run.json"
    output.write_bytes(b"prior")
    monkeypatch.setattr(sys, "argv", ["phase4_cost", "--output", str(output)])
    with pytest.raises(SystemExit) as exc:
        cost.main()
    assert exc.value.code == 2 and output.read_bytes() == b"prior"


def test_check_archive_bytes_before_import(tmp_path):
    archive = tmp_path / "invalid.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.comment = cost.PHASE3.encode()
        z.writestr("toolplan/__init__.py", b"raise RuntimeError('unverified')".ljust(226_520))
        for i in range(33):
            z.writestr(f"toolplan/f{i}.py", b"")
    with pytest.raises(ValueError, match="package bytes"):
        with cost.pinned(archive):
            pytest.fail("Loaded a modified archive")


def test_stable_replay_substitutes_for_live_handles():
    secret = "live-handle".ljust(22, "x")
    pages = [{"next": secret, "value": [1]}, {"value": [2]}]
    waves = cost.page_waves("events", {"count": 2}, pages)
    substitute = waves[0][0][2]["next"]
    assert len(substitute) == len(secret) and secret not in json.dumps(waves)
    assert waves[1] == [("page", {"handle": substitute}, pages[1])]
    assert pages[0]["next"] == secret
    pages[0]["next"] = "y" * len(secret)
    assert waves == cost.page_waves("events", {"count": 2}, pages)


def test_schedule_and_paired_tail():
    orders = cost.schedule(2, 1, 40102)
    assert orders == cost.schedule(2, 1, 40102) != cost.schedule(2, 1, 40104)
    assert set(orders) == set(cost.ANSWERS)
    for blocks in orders.values():
        assert len(blocks) == 3
        assert all(sorted(row) == ["phase3", "phase4"] for row in blocks)
    ns = [1000 * i for i in range(20)]
    assert cost.summary(ns, ns[::-1]) == {
        "p50_us": 9.5, "p95_us": 18, "max_us": 19, "paired_delta_vs_phase3_p50_us": 0,
    }


def test_control_replays_every_turn_and_preserves_provider_work():
    # Tests use two separate apps from this checkout. The CLI requires the pinned reference.
    data = {"schedule": cost.schedule(2, 1, 40102), "warmups": 1}
    asyncio.run(cost.measure(toolplan, data))
    old = json.loads((ROOT / "evidence/phase3/cost-40102.json").read_bytes())["cases"]
    assert set(data["cases"]) == set(cost.ATTEMPTS)
    for name, case in data["cases"].items():
        samples, work = case["paired_ns"], case["work"]
        assert set(samples) == {"phase3", "phase4"}
        for arm, ns in samples.items():
            assert len(ns) == 2 and min(ns) > 0
            assert case["warm_native"][arm] == cost.summary(ns, samples["phase3"])
        assert work["provider_attempts"] == cost.ATTEMPTS[name]
        assert work["provider_bytes"] > 0
        assert work["page_calls"] == (3 if name == "exhaustive" else 0)
        assert work["phase4_partial"] == (name == "prefix")
        waves, tools = case["phase4_waves"], case["tools"]
        assert work["phase4_page_bytes"] == [cost.nbytes(w[0][2]) for w in waves]
        assert max(work["phase4_page_bytes"]) <= cost.PAGE_BYTES
        if name not in cost.DIRECT:
            assert cost.normalize(case["plan"]) == cost.normalize(case["expanded"])
            assert waves[0][0][:2] == ("plan", case["compact"])
            assert len(tools["phase4"]) == 1 and tools["phase4"][0]["description"]
        if name in old:
            prior = old[name]["replay"]["phase3_authorized"]
            if name == "single":
                assert case["replay"]["phase3"] == prior["scoped_primitive"]
            else:
                assert case["replay"]["phase3"] == prior["plan_value_only"]
                assert case["replay"]["phase3_receipt"] == prior["plan_receipt"]
        current = case["replay"]["phase4"]
        assert current["model_turns"] == 2 + work["page_calls"]
        assert current["total_tokens"] == current["input_tokens"] + current["output_tokens"]
        initial = replay(case["prompt"], tools["phase4"], waves, case["answer"])
        if name in {"prefix", "exhaustive"}:
            assert [t["name"] for t in tools["paging"]] == ["events", "page"]
            paged = replay(case["prompt"], tools["paging"], waves, case["answer"])
            assert current["turns"] == initial["turns"][:1] + paged["turns"][1:]
            assert current["input_tokens"] > initial["input_tokens"]
        else:
            assert tools["paging"] is None
            assert current == initial

    growth = data["catalog_growth"]
    assert [row["registered"] for row in growth] == [1, 16, 64, 256]
    first = data["cases"]["single"]["replay"]
    assert growth[0]["phase3_full"] == first["phase3"]
    assert growth[-1]["phase3_full"]["catalog_tokens"] > first["phase3"]["catalog_tokens"]
    for row in growth:
        assert row["phase3_scoped"] == first["phase3"]
        assert row["phase4_scoped"] == first["phase4"]

    repeated = data["cases"]["reuse"]["work"]
    assert repeated["logical_operations"] == {"inventory_get": 8}
    assert repeated["provider_attempts"] == 4
    full = data["cases"]["exhaustive"]
    control = data["dedicated_query"]
    assert control["task"] == "exhaustive"
    assert control["provider_attempts"] == 1
    assert control["provider_bytes"] == 2 < full["work"]["provider_bytes"]
    for arm in cost.ARMS:
        assert control["replay"][arm] == replay(
            full["prompt"], control["tools"][arm], control["waves"][arm], full["answer"])
        assert control["replay"][arm]["model_turns"] == 2
