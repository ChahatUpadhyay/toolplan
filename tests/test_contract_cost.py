"""Audit the saved Phase 1 diagnostic and verify model-visible replay independently of timing."""

import asyncio
import json
import math
from statistics import median

from scale import contract_cost
from scale.baseline import ROOT, REVISION
from toolplan import optimizer


def test_saved_phase1_timing_summaries():
    data = json.loads((ROOT / "evidence/phase1/contract-cost.json").read_bytes())
    assert data["baseline"] == REVISION and data["runs"] == 500
    assert set(data["cases"]) == {"single", "reuse", "inventory"}
    for case in data["cases"].values():
        samples = case["paired_ns"]
        assert set(samples) == set(case["warm_native"])
        for name, ns in samples.items():
            reference = samples["pinned_v3"]
            assert len(ns) == data["runs"] and min(ns) > 0
            stats = case["warm_native"][name]
            assert stats["p50_us"] == median(ns) / 1000
            assert stats["p95_us"] == sorted(ns)[math.ceil(len(ns) * .95) - 1] / 1000
            paired = [x - y for x, y in zip(ns, reference, strict=True)]
            assert stats["paired_delta_vs_v3_p50_us"] == median(paired) / 1000


def test_replay_totals_and_peak_are_reproducible():
    data = json.loads((ROOT / "evidence/phase1/contract-cost.json").read_bytes())
    # Recompute just the transcript policies. The pinned-source comparison is
    # covered by the independent archive fixture. Never gate on wall time here.
    fresh = asyncio.run(contract_cost.measure(optimizer, 1, 1, data["seed"], False))
    for name, case in fresh.items():
        expected = data["cases"][name]
        for key in ("logical_reads", "provider_calls_per_timed_arm", "replay"):
            assert case[key] == expected[key]
        for replay in case["replay"].values():
            assert replay["total_tokens"] == sum(
                t["input_tokens"] + t["output_tokens"] for t in replay["turns"])
            assert replay["peak_input_tokens"] == max(t["input_tokens"] for t in replay["turns"])
