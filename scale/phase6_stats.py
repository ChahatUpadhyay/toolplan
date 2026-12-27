"""Frozen release gates for one workload at a time. See docs/EVALUATION.md.

Rows are paired by position within independent sessions. Quantiles use nearest
rank except for the ordinary median. Each bootstrap draw replaces whole paired
sessions, preserving all tasks and their original weights within the session.
"""

from itertools import chain
import math
import random
from statistics import median, stdev

DRAWS, SEED = 10_000, 40103
SESSIONS, TASKS = 25, 40
NS_PER_MS = 1_000_000


def _count(n):
    return type(n) is int and n >= 0


def _draws(n):
    rng = random.Random(SEED)
    for _ in range(DRAWS):
        yield rng.choices(range(n), k=n)


def _interval(values):
    # Dropping undefined draws (e.g. zero correct answers) biases an interval.
    if len(values) != DRAWS:
        return None
    values.sort()
    return [values[DRAWS // 40 - 1], values[39 * DRAWS // 40 - 1]]


def _paired(left, right):
    if not left or len(left) != len(right):
        return False
    for a, b in zip(left, right, strict=True):
        if not a or len(a) != len(b):
            return False
        for x, y in zip(a, b, strict=True):
            if any(x.get(k) != y.get(k) for k in ("task_id", "case", "block", "trial")):
                return False
    return True


def _percentiles(ordered):
    n = len(ordered)
    mid = n // 2
    p50 = ordered[mid] if n % 2 else (ordered[mid - 1] + ordered[mid]) / 2
    return p50, ordered[(95 * n - 1) // 100]


def _time(rows):
    times = sorted(r["ns"] for r in rows if _count(r.get("ns")) and r["ns"] > 0)
    complete = bool(times) and len(times) == len(rows)
    p50, p95 = _percentiles(times) if complete else (None, None)
    return {"attempts": len(rows), "failures": sum(r.get("ok") is not True for r in rows),
            "timed": len(times), "p50_ms": p50 / NS_PER_MS if complete else None,
            "p95_ms": p95 / NS_PER_MS if complete else None,
            "max_ms": times[-1] / NS_PER_MS if complete else None}


def _excess(c, r):
    return (c - r - max(NS_PER_MS, r / 10)) / NS_PER_MS


def _bootstrap_times(candidate, reference):
    # Sorting the small groups once lets Timsort merge their runs in C.
    a, b = ([sorted(r["ns"] for r in group) for group in arm]
            for arm in (candidate, reference))
    p50, p95 = [], []
    for indices in _draws(len(a)):
        c50, c95 = _percentiles(sorted(chain.from_iterable(a[i] for i in indices)))
        r50, r95 = _percentiles(sorted(chain.from_iterable(b[i] for i in indices)))
        p50.append(_excess(c50, r50))
        p95.append(_excess(c95, r95))
    return _interval(p50), _interval(p95)


def _sum(rows, key):
    if not rows or any(not _count(r.get(key)) for r in rows):
        return None
    return sum(r[key] for r in rows)


def _work(rows):
    return {**_time(rows), **{k: _sum(rows, k) for k in
            ("api", "bytes", "mcp", "sql", "waves", "retries", "logical", "rows")}}


def execution_gate(candidate, reference):
    """Score a single critical pattern after calibration locks its reference.

    Each arm is 25 lists of 40 ordered trials. Required fields are ok (bool),
    ns (elapsed nanoseconds), api (physical attempts) and bytes (response bodies).
    A failure always stays in the timing distribution when a duration is known.
    """
    a, b = list(chain.from_iterable(candidate)), list(chain.from_iterable(reference))
    c, r = _work(a), _work(b)
    paired = _paired(candidate, reference)
    full = paired and len(candidate) == SESSIONS and all(len(g) == TASKS for g in candidate)
    reasons = []
    if not paired:
        reasons.append("incomplete_pairs")
    elif not full:
        reasons.append("incomplete_design")
    if any(type(row.get("ok")) is not bool for row in a + b):
        reasons.append("missing_outcome")
    failed = any(row.get("ok") is False for row in a + b)
    if failed:
        reasons.append("deterministic_failure")
    checks = {"extra_attempts": None, "excess_bytes": None, "error_free_pairs": 0}
    if paired:
        good = [(x, y) for x, y in zip(a, b, strict=True)
                if x.get("ok") is True and y.get("ok") is True]
        checks["error_free_pairs"] = len(good)
        for key, name, limit in (("api", "extra_attempts", 10), ("bytes", "excess_bytes", 11)):
            if any(not _count(row.get(key)) for pair in good for row in pair):
                reasons.append("missing_" + key)
                continue
            checks[name] = sum(10 * x[key] > limit * y[key] for x, y in good)
            if checks[name]:
                reasons.append(name)
                failed = True
    timed = c["p50_ms"] is not None and r["p50_ms"] is not None
    if not timed:
        reasons.append("missing_time")
    bootstrap = paired and timed and len(candidate) > 1
    ci = _bootstrap_times(candidate, reference) if bootstrap else (None, None)
    result = {"sessions": len(candidate), "pairs": len(a) if paired else 0,
              "candidate": c, "reference": r, **checks,
              "bootstrap": {"draws": DRAWS if bootstrap else 0, "seed": SEED, "unit": "session"}}
    for name, interval in zip(("p50", "p95"), ci, strict=True):
        status = "inconclusive"
        if full and interval:
            if interval[1] <= 0:
                status = "pass"
            elif interval[0] > 0:
                failed, status = True, "fail"
            if status != "pass":
                reasons.append(name + "_" + status)
        key = name + "_ms"
        result[name] = {"status": status, "ci95_ms": interval,
                        "excess_ms": _excess(c[key] * NS_PER_MS, r[key] * NS_PER_MS)
                        if timed and paired else None}
    return {**result, "status": "fail" if failed else ("inconclusive" if reasons else "pass"),
            "reasons": reasons}


def _upper(k, n):
    """One-sided Clopper-Pearson upper limit from P(X <= k) = 0.025."""
    if k == 0:
        return -math.expm1(math.log(0.025) / n)
    if k == n:
        return 1.0
    low, high = k / n, 1.0
    log_choose = math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)
    for _ in range(60):
        p = (low + high) / 2
        if p == low or p == high:
            break
        # Start at k, then sum decreasing terms toward zero. No large binomial coefficients.
        term = math.exp(log_choose + k * math.log(p) + (n - k) * math.log1p(-p))
        tail = term
        for i in range(k, 0, -1):
            term *= i * (1 - p) / ((n - i + 1) * p)
            if tail + term == tail:
                break
            tail += term
        if tail > 0.025:
            low = p
        else:
            high = p
    return high


def success_bound(wins, losses, n):
    """Conservative lower limit of the paired success-rate difference."""
    if not all(_count(x) for x in (wins, losses, n)) or not n or wins + losses > n:
        raise ValueError("Invalid discordant counts")
    lower_wins = 1 - _upper(n - wins, n)
    return lower_wins - _upper(losses, n)


def _usage(rows):
    report = _time(rows)
    correct = len(rows) - report["failures"]
    keys = ("input_tokens", "cached_input_tokens", "output_tokens", "model_turns", "retries")
    totals = {k: _sum(rows, k) for k in keys}
    valid = bool(rows) and all(r.get("usage_complete") is True
                               and _count(r.get("peak_input_tokens"))
                               and all(_count(r.get(k)) for k in keys)
                               and r["cached_input_tokens"] <= r["input_tokens"]
                               and r["peak_input_tokens"] <= r["input_tokens"]
                               and type(r.get("cost_usd")) in (int, float)
                               and 0 <= r["cost_usd"] < math.inf for r in rows)
    totals["uncached_input_tokens"] = (
        totals["input_tokens"] - totals["cached_input_tokens"] if valid else None)
    totals["total_tokens"] = totals["input_tokens"] + totals["output_tokens"] if valid else None
    totals["cost_usd"] = math.fsum(row["cost_usd"] for row in rows) if valid else None
    totals["elapsed_ms"] = sum(row["ns"] for row in rows) / NS_PER_MS if report["p50_ms"] else None
    return {**report, **totals, "correct": correct, "usage_complete": valid,
            "peak_input_tokens": max(r["peak_input_tokens"] for r in rows) if valid else None,
            "per_correct": {k: v / correct if correct and v is not None else None
                            for k, v in totals.items()}}


def _live_draws(a, b, valid, timed):
    saved, ratios = [], []
    for indices in _draws(len(a)):
        x, y = [a[i] for i in indices], [b[i] for i in indices]
        if timed:
            ratios.append(median(r["ns"] for r in x) / median(r["ns"] for r in y))
        if valid:
            cx, cy = sum(r["ok"] for r in x), sum(r["ok"] for r in y)
            ux = sum(r["input_tokens"] - r["cached_input_tokens"] for r in x)
            uy = sum(r["input_tokens"] - r["cached_input_tokens"] for r in y)
            if cx and cy and uy:
                # Subtract counts before division so an exact 20% reaches the inclusive cutoff.
                saved.append((uy * cx - ux * cy) / (uy * cx))
    return saved, ratios


def _size(n, values, gap):
    """Approximate planning count only, assuming inverse-root-n uncertainty."""
    if len(values) != DRAWS or gap is None or gap <= 0 or n < 2:
        return None
    spread = stdev(values)
    return max(n, math.ceil(n * (1.96 * spread / gap) ** 2)) if spread else None


def live_gate(candidate, reference, *, pilot=True):
    """One case, cohort and actual model, one independent task per paired session.

    Each row includes tokens and cost across ALL turns, including failures. Input
    includes cached input. The host supplies exact metered totals, not replay.
    Pilot intervals and sample-size hints are descriptive only.
    """
    a, b = list(chain.from_iterable(candidate)), list(chain.from_iterable(reference))
    c, r = _usage(a), _usage(b)
    reasons = ["pilot_only"] if pilot else []
    paired = _paired(candidate, reference) and all(len(g) == 1 for g in candidate)
    if not paired:
        reasons.append("incomplete_pairs")
    for k in ("case", "cohort", "model"):
        labels = {row.get(k) for row in a + b}
        if len(labels) != 1 or not all(type(v) is str and v for v in labels):
            reasons.append("mixed_or_missing_" + k)
            paired = False
    for arm in a, b:
        ids = [row.get("session_id") for row in arm]
        if any(i is not None for i in ids) and (None in ids or len(set(ids)) != len(ids)):
            reasons.append("dependent_sessions")
            paired = False
            break
    if any(row.get("simulated") for row in a + b):
        reasons.append("simulated")
    if any(type(row.get("ok")) is not bool for row in a + b):
        reasons.append("missing_outcome")
        paired = False
    valid = c["usage_complete"] and r["usage_complete"]
    timed = c["p50_ms"] is not None and r["p50_ms"] is not None
    if not valid:
        reasons.append("missing_usage")
    if not timed:
        reasons.append("missing_time")
    failed = bool(a) and all(row.get("ok") is False for row in a)
    if failed:
        reasons.append("zero_correct_candidate")
    if not r["correct"] or not r["uncached_input_tokens"]:
        reasons.append("undefined_reference")
    result = {"candidate": c, "reference": r, "pairs": len(a) if paired else 0,
              "bootstrap": {"draws": 0, "seed": SEED, "unit": "session"}}
    if paired:
        n = len(a)
        wins = sum(x["ok"] and not y["ok"] for x, y in zip(a, b, strict=True))
        losses = sum(y["ok"] and not x["ok"] for x, y in zip(a, b, strict=True))
        lower = success_bound(wins, losses, n)
        result["success"] = {"candidate_only": wins, "reference_only": losses,
                             "difference": (wins - losses) / n, "lower95": lower}
        if lower <= -0.02:
            reasons.append("success_bound")
        saving = ratio = None
        if valid and c["correct"] and r["correct"] and r["uncached_input_tokens"]:
            denominator = r["uncached_input_tokens"] * c["correct"]
            saving = (denominator - c["uncached_input_tokens"] * r["correct"]) / denominator
        if timed:
            ratio = c["p50_ms"] / r["p50_ms"]
        if n > 1:
            savings, times = _live_draws(a, b, valid, timed)
            result["bootstrap"]["draws"] = DRAWS
        else:
            savings, times = [], []
        tokens_ci, time_ci = _interval(savings), _interval(times)
        result["token_savings"] = {"estimate": saving, "ci95": tokens_ci,
                                   "valid_draws": len(savings)}
        result["elapsed_ratio"] = {"estimate": ratio, "ci95": time_ci}
        if not tokens_ci or tokens_ci[0] < 0.20:
            reasons.append("token_bound")
        if not time_ci or time_ci[1] >= 1.10:
            reasons.append("time_bound")
        if pilot:
            result["planning"] = {
                "zero_discordance_min_pairs": math.floor(math.log(0.025) / math.log(0.98)) + 1,
                "token_pairs": _size(n, savings, saving - 0.20 if saving is not None else None),
                "time_pairs": _size(n, times, 1.10 - ratio if ratio is not None else None),
                "method": "Provisional 1.96 × bootstrap SD scaled by inverse square root of n. "
                          "Null when variance or favorable margin is absent. Freeze a separate holdout.",
            }
        elif valid and not any(row.get("simulated") for row in a + b):
            if ((tokens_ci and tokens_ci[1] < 0.20)
                    or (time_ci and time_ci[0] >= 1.10)):
                failed = True
    result.update(reasons=reasons, status="fail" if failed else ("inconclusive" if reasons else "pass"))
    return result
