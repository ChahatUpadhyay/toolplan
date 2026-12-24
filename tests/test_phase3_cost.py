"""Validate Phase 3 replay and paired accounting without a timing threshold or Git history."""

import asyncio
import json
import sys
import zipfile

import pytest

import toolplan
from scale import phase3_cost as cost
from scale.baseline import ROOT


def test_existing_output_is_preserved(tmp_path, monkeypatch):
    output = tmp_path / "session.json"
    output.write_bytes(b"prior")
    monkeypatch.setattr(sys, "argv", ["phase3_cost", "--output", str(output)])
    with pytest.raises(SystemExit) as exc:
        cost.main()
    assert exc.value.code == 2 and output.read_bytes() == b"prior"


def test_package_names_sizes_and_comment_are_insufficient(tmp_path):
    archive = tmp_path / "invalid.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.comment = cost.PHASE2.encode()
        z.writestr("toolplan/__init__.py", b"raise RuntimeError('unverified')".ljust(205_012))
        for i in range(32):
            z.writestr(f"toolplan/f{i}.py", b"")
    with pytest.raises(ValueError, match="package bytes"):
        with cost.pinned(archive):
            pytest.fail("Unexpected code loaded")


def test_identical_control_preserves_phase2_tokens_and_provider_work():
    # Only this test supplies the same SDK twice. The CLI requires a pinned reference.
    data = asyncio.run(cost.measure(toolplan, runs=2, warmups=1, seed=40102))
    old = json.loads((ROOT / "evidence/phase2/cost-40102.json").read_bytes())["cases"]
    assert data.keys() == old.keys()
    for task, case in data.items():
        prior = old[task]
        assert case["logical_reads"] == prior["logical_reads"]
        assert case["dispatch"] == prior["dispatch"]
        assert case["paired_ns"].keys() == case["schedule"].keys() == case["dispatch"].keys()
        for label, samples in case["paired_ns"].items():
            names = {"phase2", "phase3"}
            if label.startswith("async"):
                names.update({"phase2_authorized", "phase3_authorized"})
            schedule = case["schedule"][label]
            assert set(samples) == set(schedule["names"]) == names
            assert len(schedule["orders"]) == 3
            assert all(sorted(row) == list(range(len(names))) for row in schedule["orders"])
            for name, ns in samples.items():
                reference = name.replace("phase3", "phase2")
                assert len(ns) == 2 and min(ns) > 0
                summary = case["warm_native"][label][name]
                assert summary == cost.summary(ns, samples[reference])
                assert "paired_delta_vs_phase2_p50_us" in summary
                routes = case["routes"][label][name]
                if label.endswith("direct"):
                    assert routes == {"direct": 2}
                elif label == "sync_batch":
                    assert routes["batch"] == 2
                else:
                    assert sum(routes.values()) >= 2
        for key in (("replay",) if task == "single" else ("replay", "batch_replay")):
            assert set(case[key]) == set(case["paired_ns"]["async_plan" if key == "replay" else "sync_batch"])
            for name, usage in case[key].items():
                assert usage == prior[key][name.replace("phase3", "phase2")]
