"""Recalculate the v3 scorecard from saved, scored trials only. No model or DB required.

This measures the supplied files. Verify their provenance with the historical audit.
The two diagnostic attempts outside the scored matrix never replace failed trials.
"""
import argparse
import json
import math
from pathlib import Path
from statistics import mean, median


# Freeze the original study design independently of the candidate runtime.
CASES = {"fare": 10, "distance": 50, "card": 100}
LIVE = ("mcp", "v2_tuned", "v3", "mcp_query")
ARMS = (*LIVE, "v2_project")
SHAPES = ("one", "full", "repeat")
USAGE = ("input_tokens", "cached_input_tokens", "output_tokens")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _live(rows):
    """Charge every scored turn, including failures, to the successful answers."""
    tokens = dict.fromkeys(USAGE, 0)
    peak = turns = 0
    for row in rows:
        receipt = row["turns"]
        if row["usage_complete"] is not True or not receipt:
            raise ValueError("Incomplete live usage")
        success = row["error"] is None
        if row["correct"] is not success or (
            success and (len(receipt) != 2 or any(turn["error"] for turn in receipt))
        ):
            raise ValueError("Inconsistent live outcome")
        totals = dict.fromkeys(USAGE, 0)
        for turn in receipt:
            usage = turn.get("usage")
            if (not isinstance(usage, dict)
                    or any(type(usage.get(k)) is not int or usage[k] < 0 for k in USAGE)
                    or usage["cached_input_tokens"] > usage["input_tokens"]):
                raise ValueError("Invalid or incomplete turn usage")
            peak = max(peak, usage["input_tokens"])
            turns += 1
            for k in USAGE:
                totals[k] += usage[k]
        for k in USAGE:
            if totals[k] != row["usage"][k]:
                raise ValueError("Live usage disagrees with turn receipts")
            tokens[k] += totals[k]

    correct = sum(row["correct"] for row in rows)
    uncached = tokens["input_tokens"] - tokens["cached_input_tokens"]
    total = tokens["input_tokens"] + tokens["output_tokens"]
    return {
        "attempts": len(rows), "correct": correct, "turns": turns,
        "failed_cases": [r["case"] for r in rows if not r["correct"]],
        **tokens, "uncached_input_tokens": uncached, "total_tokens": total,
        "peak_input_tokens": peak,
        "uncached_input_tokens_per_correct": uncached / correct if correct else None,
        "total_tokens_per_correct": total / correct if correct else None,
        "tool_ms": round(sum(r["tool_ms"] for r in rows), 6),
        "total_ms": round(sum(r["total_ms"] for r in rows), 6),
    }


def _execution(samples):
    for s in samples:
        for key in ("ns", "tokens", "mcp", "sql", "ranges"):
            if type(s[key]) is not int or s[key] < (0 if key == "mcp" else 1):
                raise ValueError(f"Invalid {key} in benchmark sample")
    times = sorted(s["ns"] for s in samples)
    return {
        "trials": len(times),
        "p50_ms": median(times) / 1e6,
        "p95_ms": times[math.ceil(.95 * len(times)) - 1] / 1e6,
        "max_ms": times[-1] / 1e6,
        "mean_mcp_calls": mean(s["mcp"] for s in samples),
        "mean_sql_statements": mean(s["sql"] for s in samples),
        "mean_ranges": mean(s["ranges"] for s in samples),
        "mean_replay_tokens": mean(s["tokens"] for s in samples),
    }


def scorecard(folder: Path) -> dict:
    """Summarize 12 live attempts and 405 execution trials without mixing token sources."""
    runs = {arm: [] for arm in LIVE}
    execution = {}
    for case, size in CASES.items():
        block = _read(folder / f"live-{case}.json")
        if (block["case"] != case or block["size"] != size * 1_000_000
                or sorted(r["arm"] for r in block["runs"]) != sorted(LIVE)
                or any(r["case"] != case for r in block["runs"])):
            raise ValueError(f"Invalid live matrix for {case}")
        for row in block["runs"]:
            runs[row["arm"]].append(row)

        bench = _read(folder / f"bench-{size}m.json")
        if (bench["size"] != block["size"] or bench["runs"] != 9
                or set(bench["observations"]) != set(SHAPES)):
            raise ValueError(f"Invalid execution matrix for {size}m")
        table = execution[f"{size}m"] = {}
        for shape, trials in bench["observations"].items():
            if (sorted(row["trial"] for row in trials) != list(range(9))
                    or any(sorted(row["order"]) != sorted(ARMS) for row in trials)):
                raise ValueError(f"Invalid trials for {size}m {shape}")
            table[shape] = {arm: _execution([r[arm] for r in trials]) for arm in ARMS}
    return {"live": {arm: _live(rows) for arm, rows in runs.items()}, "execution": execution}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="Existing v3 scale/results folder to read")
    args = parser.parse_args()
    try:
        print(json.dumps(scorecard(args.out), sort_keys=True, indent=2, allow_nan=False))
    except (KeyError, OSError, TypeError, ValueError) as exc:
        parser.error(f"Unable to score v3 evidence: {exc}")
