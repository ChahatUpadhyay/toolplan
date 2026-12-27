"""Recompute offline replay, provider work and latency from the committed Phase 4 captures."""

import json

from scale import phase4_cost as cost, phase4_sessions as sessions
from scale.baseline import ROOT
from scale.provenance import fingerprint


def load(name):
    row = json.loads((ROOT / "evidence" / "phase4" / name).read_bytes())
    assert row["candidate_head"] == "72432bf2654e51ffd48796d37797720bd76c1af8"
    assert row["candidate_source_id"] == "6ee876d97c848a2f0ae760d11a6eb95703fc8fbdca1999961082bc4e44d15972"
    return row


def test_paired_cost_and_token_records():
    for seed in (40102, 40104):
        data = load(f"cost-{seed}.json")
        assert data["status"] == "complete" and data["baseline"] == cost.PHASE3
        assert fingerprint(data["candidate_source"]) == data["candidate_source_id"]
        assert data["schedule"] == cost.schedule(500, 30, seed)
        assert set(data["cases"]) == set(cost.ANSWERS)
        for name, case in data["cases"].items():
            assert case["answer"] == cost.ANSWERS[name]
            assert case["work"]["provider_attempts"] == cost.ATTEMPTS[name]
            assert case["work"]["phase4_partial"] == (name == "prefix")
            assert max(case["work"]["phase4_page_bytes"]) <= cost.PAGE_BYTES
            if name in cost.DIRECT:
                op, args = cost.DIRECT[name]
            else:
                op, args = "execute_plan", {"plan": case["plan"]}
                assert cost.normalize(case["plan"]) == cost.normalize(case["expanded"])
            tools = case["tools"]
            assert case["replay"]["phase3"] == cost.replay(
                name, tools["phase3"], [[(op, args, case["phase3_value"])]])
            assert case["replay"]["phase4"] == cost.replay(
                name, tools["phase4"], case["phase4_waves"], tools["paging"])
            for arm in cost.ARMS:
                samples = case["paired_ns"][arm]
                assert len(samples) == 500 and min(samples) > 0
                assert case["warm_native"][arm] == cost.summary(samples, case["paired_ns"]["phase3"])
                control = data["dedicated_query"]
                assert control["replay"][arm] == cost.replay(
                    "exhaustive", control["tools"][arm], control["waves"][arm])

        workflows = [c for name, c in data["cases"].items() if name not in cost.DIRECT]
        for arm, tokens in (("phase3", 2938), ("phase4", 2349)):
            assert sum(c["replay"][arm]["total_tokens"] for c in workflows) == tokens


def test_model_session_capture_matches_replayed_transport():
    data = load("sessions.json")
    assert data["cases"] == sessions.capture()["cases"]
    for case in data["cases"].values():
        assert case["writes"] == 1 and case["usage"]["total_tokens"] is None
        assert case["accepted_context_tokens"] == 287
