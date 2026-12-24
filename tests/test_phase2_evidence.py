"""Audit both paired sessions independently of the local machine's timing."""

import json
from math import ceil
from statistics import median

from scale.baseline import ROOT
from scale.phase2_cost import PHASE1, TREE, summarize


def test_saved_samples_and_report_agree():
    folder = ROOT / "evidence/phase2"
    report = (ROOT / "docs/PHASE_2.md").read_text(encoding="utf-8")
    prior = json.loads((ROOT / "evidence/phase1/contract-cost.json").read_bytes())["cases"]
    sessions = []
    for seed in (40102, 40104):
        data = json.loads((folder / f"cost-{seed}.json").read_bytes())
        assert data["seed"] == seed and data["runs"] == 500 and data["warmups"] == 30
        assert data["baseline"] == PHASE1 and data["baseline_package_id"] == TREE
        assert data["candidate_head"] in report and data["candidate_source_id"] in report
        assert set(data["cases"]) == set(prior)
        sessions.append(data["cases"])
        for task, case in data["cases"].items():
            for policy in ("scoped_primitive", "plan_receipt", "plan_value_only"):
                expected = prior[task]["replay"][policy]
                for counts in case["replay"].values():
                    assert counts[policy] == expected
                assert f"{expected['total_tokens']:,} / {expected['peak_input_tokens']:,}" in report
            if task != "single":
                assert case["batch_replay"]["phase1"] == case["batch_replay"]["phase2"]
                assert case["dispatch"]["sync_batch"]["attempts"] == 1
            for arm, samples in case["paired_ns"].items():
                for name, series in samples.items():
                    assert len(series) == 500 and min(series) > 0
                    assert summarize(series, samples["phase1"]) == case["warm_native"][arm][name]
    first, second = sessions
    for task, case in first.items():
        assert case["dispatch"] == second[task]["dispatch"]
        assert case["replay"] == second[task]["replay"]
        for arm, samples in case["paired_ns"].items():
            for name, series in samples.items():
                combined = sorted(series + second[task]["paired_ns"][arm][name])
                p95 = combined[ceil(.95 * len(combined)) - 1] / 1000
                assert f"{median(combined) / 1000:,.2f} / {p95:,.2f}" in report
