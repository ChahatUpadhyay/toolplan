"""Offline reproducibility and failure semantics of the Phase 6 gates."""

import json
import math
import random
from statistics import median

import pytest

from scale import phase6_stats as stats


def lookup(ms, **overrides):
    return {"ok": True, "ns": int(ms * 1_000_000), "api": 1, "bytes": 100, **overrides}


def metered(uncached=100, **overrides):
    return dict({"ok": True, "ns": 10_000_000, "input_tokens": uncached + 20,
                 "output_tokens": 10, "peak_input_tokens": uncached + 20,
                 "cached_input_tokens": 20, "model_turns": 2, "usage_complete": True,
                 "retries": 0, "cost_usd": 0.005, "case": "fare", "cohort": "constrained",
                 "model": "offline-fixture"}, **overrides)


def test_complete_design_inclusive_margins_and_nearest_rank():
    # 5% of observations are large outliers. p95 is the last inlier.
    a = [[lookup(22, bytes=110)] * 38 + [lookup(500)] * 2 for _ in range(25)]
    b = [[lookup(20)] * 40 for _ in range(25)]
    result = stats.execution_gate(a, b)
    assert result["status"] == "pass" and result["pairs"] == 1000
    assert result["bootstrap"] == {"unit": "session", "draws": 10000, "seed": 40103}
    assert result["candidate"]["max_ms"] == 500 and result["candidate"]["p95_ms"] == 22
    assert result["p50"] == result["p95"] == {
        "excess_ms": 0, "ci95_ms": [0, 0], "status": "pass"}
    assert result["extra_attempts"] == result["excess_bytes"] == 0


def test_latencies_bootstrap_whole_paired_sessions_and_recompute_tolerance():
    # Both timing and the tolerance depend on which *sessions* are resampled.
    a = [[lookup(ms), lookup(ms + 1)] for ms in (7, 20, 30, 40)]
    b = [[lookup(ms), lookup(ms + 1)] for ms in (5, 23, 27, 39)]
    actual = stats.execution_gate(a, b)
    assert actual["status"] == "inconclusive"
    assert actual["candidate"]["p50_ms"] == 25.5
    assert actual["p50"]["status"] == actual["p95"]["status"] == "inconclusive"
    rng = random.Random(40103)
    excess = []
    for _ in range(10_000):
        chosen = rng.choices(range(4), k=4)
        x, y = (median(row["ns"] for i in chosen for row in arm[i]) / 1e6 for arm in (a, b))
        excess.append(x - y - max(1, 0.1 * y))
    excess.sort()
    assert actual["p50"]["ci95_ms"] == pytest.approx([excess[249], excess[9749]])


def test_per_trace_failures_cannot_average_away():
    x = [lookup(1, api=2, bytes=50), lookup(2, api=0, bytes=111), lookup(100, ok=False)]
    y = [lookup(4), lookup(2), lookup(4)]
    report = stats.execution_gate([x], [y])
    assert report["extra_attempts"] == report["excess_bytes"] == 1
    assert report["candidate"]["failures"] == 1 and report["candidate"]["max_ms"] == 100
    assert report["status"] == "fail" and report["error_free_pairs"] == 2
    assert "deterministic_failure" in report["reasons"]


def test_invalid_or_unpaired_rows_are_never_a_pass():
    result = stats.execution_gate([[lookup(2, bytes=None, ns=None)]], [[lookup(1)]])
    assert "missing_time" in result["reasons"] and "missing_bytes" in result["reasons"]
    x = [[lookup(1, task_id=7)]]
    for y in ([], [[]], [[lookup(1), lookup(2)]], [[lookup(2, task_id=8)]]):
        bad = stats.execution_gate(x, y)
        assert bad["status"] == "inconclusive" and "incomplete_pairs" in bad["reasons"]
        assert bad["p95"]["ci95_ms"] is None
        json.dumps(bad, allow_nan=False)


def test_exact_paired_lower_bound_has_uncertainty_even_at_perfect_ties():
    assert stats.success_bound(0, 0, 2) == pytest.approx(math.sqrt(0.025) - 1)
    assert stats.success_bound(1, 0, 1) == pytest.approx(-0.95)
    assert stats.success_bound(0, 0, 182) <= -0.02 < stats.success_bound(0, 0, 183)
    # With 2 wins and 1 loss of 3, the one-sided lower win probability p solves
    # 3*p^2 - 2*p^3 = .025 and the upper loss probability is its complement.
    p = (stats.success_bound(2, 1, 3) + 1) / 2
    assert 3 * p**2 - 2 * p**3 == pytest.approx(0.025)
    with pytest.raises(ValueError):
        stats.success_bound(2, 1, 2)


def test_live_totals_include_uncached_failed_repair_usage():
    candidate = [[metered(30)], [metered(25, ok=False, retries=1, model_turns=4)]]
    reference = [[metered()], [metered()]]
    result = stats.live_gate(candidate, reference)
    c = result["candidate"]
    assert c["input_tokens"] == 95 and c["cached_input_tokens"] == 40
    assert c["uncached_input_tokens"] == 55 and c["total_tokens"] == 115
    assert c["peak_input_tokens"] == 50 and c["model_turns"] == 6
    assert c["correct"] == 1 and c["retries"] == 1 and c["failures"] == 1
    assert c["per_correct"]["cost_usd"] == 0.01 and c["per_correct"]["total_tokens"] == 115
    assert result["token_savings"]["estimate"] == 0.45
    assert result["token_savings"]["valid_draws"] < 10000
    assert result["token_savings"]["ci95"] is None
    assert result["success"]["reference_only"] == 1
    assert result["planning"]["zero_discordance_min_pairs"] == 183
    assert result["planning"]["token_pairs"] is None
    assert result["status"] == "inconclusive" and "pilot_only" in result["reasons"]
    json.dumps(result, allow_nan=False)


def test_live_pilot_and_holdout_have_separate_decisions():
    a = [[metered(80, block=i)] for i in range(183)]
    b = [[metered(block=i)] for i in range(183)]
    assert stats.live_gate(a[:2], b[:2])["status"] == "inconclusive"
    held = stats.live_gate(a, b, pilot=False)
    assert held["token_savings"]["ci95"] == [0.2, 0.2]
    assert held["elapsed_ratio"]["ci95"] == [1.0, 1.0]
    assert held["status"] == "pass"


@pytest.mark.parametrize("change,reason", [
    ({"simulated": True}, "simulated"),
    ({"model": "different-fixture"}, "mixed_or_missing_model"),
    ({"cohort": "autonomous"}, "mixed_or_missing_cohort"),
    ({"case": "other"}, "mixed_or_missing_case"),
    ({"cached_input_tokens": None}, "missing_usage"),
    ({"usage_complete": False}, "missing_usage"),
    ({"cached_input_tokens": 150}, "missing_usage"),
    ({"ns": 0}, "missing_time"),
    ({"session_id": "duplicate"}, "dependent_sessions"),
])
def test_live_mixed_cohorts_and_missing_metering(change, reason):
    a = [[metered(30, **change)] for _ in range(2)]
    b = [[metered()] for _ in range(2)]
    assert reason in stats.live_gate(a, b)["reasons"]


def test_live_zero_denominators_and_sizing():
    a = [[metered(30, ok=False)] for _ in range(2)]
    b = [[metered(0)] for _ in range(2)]
    r = stats.live_gate(a, b)
    assert r["status"] == "fail" and "zero_correct_candidate" in r["reasons"]
    assert "undefined_reference" in r["reasons"]
    assert r["candidate"]["per_correct"]["cost_usd"] is None
    assert r["token_savings"]["estimate"] is None
    assert stats.live_gate([], [])["status"] == "inconclusive"
    varied = [[metered(30)], [metered(65, ns=12_000_000)]]
    pilot = stats.live_gate(varied, [[metered()], [metered()]])
    assert pilot["planning"]["token_pairs"] >= 2
    assert pilot["planning"]["time_pairs"] is None  # No favorable margin at equality.
    assert "time_bound" in pilot["reasons"]
