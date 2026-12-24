"""Offline checks for paired timings and model-facing replay, independent of Git history."""

import asyncio
import json
import sys
import zipfile

import pytest

import toolplan
from scale import phase2_cost as cost
from scale.baseline import ROOT


def test_output_never_replaces_an_existing_run(tmp_path, monkeypatch):
    output = tmp_path / "existing.json"
    output.write_bytes(b"old")
    monkeypatch.setattr(sys, "argv", ["phase2_cost", "--output", str(output)])
    with pytest.raises(SystemExit) as exc:
        cost.main()
    assert exc.value.code == 2 and output.read_bytes() == b"old"


def test_archive_comment_alone_cannot_authorize_import(tmp_path):
    archive = tmp_path / "wrong.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.comment = cost.PHASE1.encode()
        # Match both the comment and total byte count. The content digest must still fail.
        z.writestr("toolplan/__init__.py", b"raise AssertionError('unexpected import')".ljust(176_244))
    with pytest.raises(ValueError, match="package bytes"):
        with cost.pinned(archive):
            pytest.fail("Unexpected source accepted")


def test_diagnostic_uses_paired_differences_and_nearest_rank():
    # The paired median here differs from the difference of medians.
    times = [1_000, 2_000, 13_000]
    assert cost.summarize(times, [1_000, 12_000, 4_000]) == {
        "p50_us": 2.0, "p95_us": 13.0, "paired_delta_vs_phase1_p50_us": 0.0}
    assert cost.summarize(range(1, 21), range(1, 21))["p95_us"] == .019


def test_same_sdk_control_and_authorized_replay():
    # This control uses the candidate on both sides. The CLI requires verified
    # Phase 1 source for a real comparison and never substitutes the candidate.
    control = asyncio.run(cost.measure(toolplan, runs=2, warmups=1, seed=40102, raw=True))
    phase1 = json.loads((ROOT / "evidence/phase1/contract-cost.json").read_bytes())["cases"]
    assert control.keys() == phase1.keys()
    for task, case in control.items():
        assert case["logical_reads"] == phase1[task]["logical_reads"]
        calls = phase1[task]["provider_calls_per_timed_arm"]
        row_bytes = {"single": 129, "reuse": 519, "inventory": 3127}[task]
        labels = {"async_plan", "sync_plan"}
        if task == "single":
            labels.update({"async_direct", "sync_direct"})
        else:
            labels.add("sync_batch")
            assert case["batch_replay"]["phase1"] == case["batch_replay"]["phase2"]
        assert set(case["warm_native"]) == set(case["paired_ns"]) == set(case["dispatch"]) == labels
        for label, samples in case["paired_ns"].items():
            # Brackets and commas add n + 1 bytes to a batch of n rows.
            expected = ({"attempts": 1, "returned_bytes": row_bytes + calls + 1}
                        if label == "sync_batch" else {"attempts": calls, "returned_bytes": row_bytes})
            assert case["dispatch"][label] == expected
            assert set(samples) == ({"phase1", "phase2", "phase2_authorized"}
                                    if label.startswith("async") else {"phase1", "phase2"})
            for arm, ns in samples.items():
                assert len(ns) == 2 and min(ns) > 0
                assert case["warm_native"][label][arm] == cost.summarize(ns, samples["phase1"])
        assert set(case["replay"]) == {"phase1", "phase2", "phase2_authorized"}
        for replay in case["replay"].values():
            assert set(replay) == {"scoped_primitive", "plan_receipt", "plan_value_only"}
            for policy, counts in replay.items():
                assert counts == phase1[task]["replay"][policy]
