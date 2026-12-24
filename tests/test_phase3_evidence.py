"""Recompute Phase 3 summaries from saved observations without model or database access."""

import json
from statistics import median

from scale import phase3_cost as cost, phase3_events as events, phase3_probe as probe
from scale.baseline import ROOT, REVISION


def captured(name):
    data = json.loads((ROOT / "evidence" / "phase3" / name).read_bytes())
    assert data["candidate_head"] == "81066b79268281816af4e97d2e3a47ba28d794af"
    assert data["candidate_source_id"] == "0c3b3ee1a9a58faad5465c77acab4881a01c20237cb3e1ec4445c3c0abc173cf"
    return data


def test_phase3_event_counts_and_per_window_replay():
    data = captured("events.json")
    assert data["baseline"] == REVISION and data["status"] == "complete"
    assert data["schedule"] == events.schedule(240)
    samples = data["samples"]
    events.check_replay(samples)
    for name in events.ARMS:
        assert len(samples[name]) == 240
        assert data["summary"][name] == events.summarize(samples[name])
    candidate = data["summary"]["candidate"]
    assert candidate["routes"] == {"push": 201, "scalar": 39}
    assert candidate["rows"] == 4227 and candidate["api"] == 295
    assert candidate["total_tokens"] == 243341 and candidate["bytes"] == 19127
    assert data["summary"]["mcp_tools"]["mcp"] == 4263
    for item, native in zip(samples["candidate"], samples["native"], strict=True):
        assert item["api"] == native["api"] and item["mcp"] == 0
        assert (10 * item["bytes"] > 11 * native["bytes"]) == (item["route"] == "scalar")


def test_phase3_original_probe_and_new_scan_samples():
    data = captured("probe.json")
    assert data["baseline"] == REVISION
    rows = data["replay"]["rows"]
    assert len(rows) == 27
    original = [r for r in rows if r["v3_observed_ns"] == 810326300]
    assert len(original) == 1 and original[0]["v3_route"] == "batch"
    assert original[0]["candidate_route"] == "push"
    fresh = data["measured"]
    assert fresh["rows"] == 100_000_000 and fresh["same_file_bytes"]
    assert len(fresh["calibration"]) == 6
    assert len(fresh["observations"]) == 9
    for name in ("fallback", "frozen"):
        result = probe._summary(fresh["observations"], name)
        assert result == fresh["summary"][name] and result["routes"] == {"push": 9}
        assert result["total_tokens"] == 11034
        for pair in fresh["observations"]:
            assert pair[name]["sql"] == 3 and pair[name]["ranges"] == 20
            assert pair[name]["tokens"] == pair["fallback"]["tokens"]
            assert pair[name]["reason"] == ("profile" if name == "frozen" else "no_profile")


def test_phase3_synthetic_pairing_and_visible_cost():
    sessions = []
    for seed in (40102, 40104):
        data = captured(f"cost-{seed}.json")
        assert data["baseline"] == cost.PHASE2 and data["baseline_package_id"] == cost.TREE
        assert data["runs"] == 500 and data["seed"] == seed and data["warmups"] == 30
        cases = data["cases"]
        sessions.append(cases)
        for case in cases.values():
            for item in ("replay", "batch_replay"):
                if item in case:
                    assert all(r == case[item]["phase2"] for r in case[item].values())
            for label, arms in case["paired_ns"].items():
                for name, series in arms.items():
                    ref = "phase2_authorized" if name.endswith("_authorized") else "phase2"
                    assert len(series) == 500 and min(series) > 0
                    assert cost.summary(series, arms[ref]) == case["warm_native"][label][name]
    text = (ROOT / "docs/PHASE_3.md").read_text(encoding="utf-8")
    for task, case in sessions[0].items():
        for label, arms in case["paired_ns"].items():
            for name, series in arms.items():
                samples = sorted(series + sessions[1][task]["paired_ns"][label][name])
                assert f"{median(samples)/1000:,.2f} / {samples[949]/1000:,.2f}" in text
