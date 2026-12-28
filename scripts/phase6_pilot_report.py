"""Summarize a complete Phase 6 pilot or rehearsal locally. Never launch a pilot."""

import argparse
from decimal import Decimal
import json
from math import isfinite
from pathlib import Path
import re
from statistics import median

from scale import phase6_live as pilot
from scale.phase6_stats import live_gate
from scale.provenance import fingerprint, sha

REPLAY = ("replay_input_tokens", "replay_wire_tokens", "replay_output_tokens")
USAGE = (*pilot.COUNTS, "uncached_input_tokens", "total_tokens", "cost_usd")
PAIRS = (("compact_persistent", "mcp"), ("compact_persistent", "full_persistent"),
         ("compact_fresh", "full_fresh"))


def require(test):
    if not test:
        raise ValueError("Incomplete or inconsistent pilot evidence")


def count(value):
    return type(value) is int and 0 <= value < 2**63


def fields(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def price(value):
    require(type(value) is str and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,24})?", value))
    return Decimal(value)


def check_row(row, job, index, scripted, budget):
    require(all(type(row[k]) is type(v) and row[k] == v for k, v in job.items()))
    require(row["cohort"] == "constrained" and row["task_id"] == job["case"]
            and row["simulated"] is scripted and row["model"] == ("scripted" if scripted else pilot.MODEL)
            and count(row["session_id"]) and row["session_id"] == index
            and count(row["retries"]) and row["retries"] == 0 and count(row["ns"]) and row["ns"] > 0)
    turns = row["turns"]
    require(type(turns) is list and 1 <= len(turns) <= 2
            and type(row["ok"]) is bool and row["ok"] == (row["error"] is None)
            and row["error"] in (None, "wrong_answer", "invalid_plan", "provider_failed")
            and (row["error"] == "provider_failed" or len(turns) == (1 if row["error"] == "invalid_plan" else 2)))
    fresh = job["arm"].endswith("_fresh")
    for i, turn in enumerate(turns):
        require(turn["mode"] == ("fresh" if fresh else ("start", "delta")[i])
                and count(turn["ns"]) and turn["ns"] <= row["ns"])
        if scripted:
            require(all(count(turn[k]) for k in REPLAY) and
                    turn["replay_wire_tokens"] <= turn["replay_input_tokens"]
                    and not any(k in turn for k in USAGE))
        else:
            require(not any(k in turn for k in REPLAY)
                    and turn["reported_model"] == pilot.MODEL
                    and all(count(turn[k]) for k in pilot.COUNTS))
            # Reprice raw usage under the frozen caps. Never trust a cached total.
            budget.reserve()
            recomputed = {}
            budget.settle(pilot.Reply(None, pilot.MODEL, pilot.EFFORT,
                                      **{k: turn[k] for k in pilot.COUNTS}), recomputed)
            require(type(turn["cost_usd"]) in (int, float) and isfinite(turn["cost_usd"])
                    and turn["cost_usd"] == recomputed["cost_usd"])
    checked = dict(row)
    pilot._totals(checked)
    for key in (*USAGE, "usage_complete", "model_turns", "peak_input_tokens", "model_ns", "tool_ns"):
        require(type(row[key]) is type(checked[key]) and row[key] == checked[key])
    require(count(row["tool_ns"]) and row["tool_ns"] <= row["ns"]
            and sum(t["ns"] for t in turns) <= row["ns"])


def validate(data):
    if data.get("status") != "complete":
        raise ValueError("Halted or partial captures cannot be scored")
    scripted = data["simulated"]
    jobs = pilot.schedule()
    require(type(scripted) is bool and data["cohort"] == "constrained" and data["autonomous"] == "not_run"
            and data["baseline"] == pilot.REVISION and data["requested_model"] == pilot.MODEL
            and data["effort"] == pilot.EFFORT and data["order_seed"] == pilot.SEED
            and data["schedule"] == jobs and data["schedule_id"] == fingerprint(jobs)
            and fingerprint(data["schedule"]) == data["schedule_id"]
            and data["source"]["head"] == data["candidate_head"]
            and re.fullmatch(r"[0-9a-f]{40}", data["candidate_head"])
            and fingerprint(data["source"]) == data["candidate_source_id"]
            and data["caps"] == {"input": pilot.MAX_INPUT, "output": pilot.MAX_OUTPUT, "turns": 96}
            and data["rates_usd_per_million"] == {k: str(v) for k, v in pilot.RATES.items()}
            and price(data["reserve_usd_per_turn"]) == pilot.RESERVE)
    ceiling = price(data["approved_usd"])
    require(ceiling == 0 if scripted else pilot.RESERVE <= ceiling <= pilot.LIMIT)
    if not scripted:
        require(data["sizes"] == {name: task[0] for name, task in pilot.CASES.items()}
                and data["database_sha256"] == pilot._read(pilot.SOURCES)["database_sha256"]
                and set(data["oracle_ids"]) == set(pilot.CASES)
                and all(re.fullmatch("[a-f0-9]{64}", v) for v in data["oracle_ids"].values())
                and data["adapter_version"])
    budget = pilot.Budget(ceiling)
    rows = data["attempts"]
    require(type(rows) is list and len(rows) == len(jobs))
    for i, (row, job) in enumerate(zip(rows, jobs, strict=True)):
        check_row(row, job, i, scripted, budget)
    require(count(data["provider_turns"]) and data["provider_turns"] == budget.turns
            and price(data["charged_usd"]) == budget.charged and price(data["outstanding_reservation_usd"]) == 0)


def arm_report(rows, scripted):
    correct = sum(r["ok"] for r in rows)
    base = {"attempts": len(rows), "correct": correct, "failures": len(rows) - correct,
            "turns": sum(r["model_turns"] for r in rows), "retries": sum(r["retries"] for r in rows)}
    if scripted:
        turns = [t for r in rows for t in r["turns"]]
        metrics = {k: sum(t[k] for t in turns) for k in REPLAY}
        return {**base, **metrics,
                "replay_total_tokens": metrics["replay_input_tokens"] + metrics["replay_output_tokens"],
                "peak_replay_input_tokens": max(t["replay_input_tokens"] for t in turns)}
    totals = {k: sum(row[k] for row in rows) for k in USAGE}
    totals["elapsed_ms"] = sum(r["ns"] for r in rows) / 1e6
    return {**base, **totals, "peak_input_tokens": max(row["peak_input_tokens"] for row in rows),
            "p50_ms": median(row["ns"] for row in rows) / 1e6,
            "per_correct": {k: v / correct if correct else None for k, v in totals.items()}}


def report(data):
    validate(data)
    scripted = data["simulated"]
    by_case = {}
    for case in pilot.CASES:
        groups = {arm: [r for r in data["attempts"] if r["case"] == case and r["arm"] == arm]
                  for arm in pilot.ARMS}
        arms = {arm: arm_report(rows, scripted) for arm, rows in groups.items()}
        result = by_case[case] = {"arms": arms}
        if scripted:
            continue
        pairs = result["pairs"] = []
        for a, b in PAIRS:
            gate = live_gate([[r] for r in groups[a]], [[r] for r in groups[b]], pilot=True)
            gaps = {}
            for key in ("uncached_input_tokens", "total_tokens", "cost_usd"):
                left, right = arms[a]["per_correct"][key], arms[b]["per_correct"][key]
                gaps[key] = left - right if left is not None and right is not None else None
            pairs.append({"comparison": "primary" if (a, b) == PAIRS[0] else "exploratory",
                          "candidate_arm": a, "reference_arm": b, "gap_per_correct": gaps,
                          "pilot": gate})
    return {"mode": "scripted_replay" if scripted else "metered_pilot", "cohort": "constrained",
            "autonomous": "not_run", "head": data["candidate_head"], "schedule_id": data["schedule_id"],
            "model": None if scripted else pilot.MODEL, "by_case": by_case}


def fmt(value):
    return "unknown" if value is None else f"{value:.7g}"


def markdown(result):
    scripted = result["mode"] == "scripted_replay"
    yield "# Phase 6 scripted rehearsal" if scripted else "# Phase 6 constrained pilot"
    yield "Constrained tasks only. Autonomous work was outside this study."
    if scripted:
        yield "Offline replay only. No model inference, measured provider usage, latency or billing."
        yield "Full input includes repeated context. Wire input models one logical envelope per turn."
    else:
        yield "The host checks correctness. This report recalculates accounting, including failed work."
        yield "Per-correct values are undefined when no task succeeded."
        yield "Only persistent compact versus scoped MCP is primary. This pilot cannot certify release."
    for case, values in result["by_case"].items():
        yield f"\n## {case}\n"
        if scripted:
            yield "| Arm | Scripted correct | Turns | Full input | Wire input | Output | Peak input |"
            yield "|---|---:|---:|---:|---:|---:|---:|"
        else:
            yield ("| Arm | Correct | Turns | Retries | Input | Cached | Output | Peak input | "
                   "Uncached / correct | Total / correct | USD / correct | Median ms |")
            yield "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"
        for arm, r in values["arms"].items():
            prefix = f"| {arm} | {r['correct']}/{r['attempts']} | {r['turns']} | "
            if scripted:
                metrics = [r[k] for k in (*REPLAY, "peak_replay_input_tokens")]
            else:
                pc = r["per_correct"]
                metrics = [r["retries"], r["input_tokens"], r["cached_input_tokens"], r["output_tokens"],
                           r["peak_input_tokens"], pc["uncached_input_tokens"], pc["total_tokens"],
                           pc["cost_usd"], r["p50_ms"]]
            yield prefix + " | ".join(map(fmt, metrics)) + " |"
        if not scripted:
            yield "\nGaps subtract the reference from the candidate per correct task.\n"
            yield "| Comparison | Candidate | Reference | Uncached gap | USD gap | Median time ratio | Decision |"
            yield "|---|---|---|---:|---:|---:|---|"
            for pair in values["pairs"]:
                p, gap = pair["pilot"], pair["gap_per_correct"]
                yield (f"| {pair['comparison']} | {pair['candidate_arm']} | {pair['reference_arm']} | "
                       f"{fmt(gap['uncached_input_tokens'])} | {fmt(gap['cost_usd'])} | "
                       f"{fmt(p['elapsed_ratio']['estimate'])} | {p['status']} |")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--output", type=Path, help="Also write a new JSON report")
    args = parser.parse_args(argv)
    try:
        require(args.capture.is_file())
        with args.capture.open("rb") as source:
            raw = source.read(4_000_001)
        require(len(raw) <= 4_000_000)
        data = json.loads(raw, object_pairs_hook=fields, parse_constant=lambda _: require(False))
        result = report(data)
        result["capture_sha256"] = sha(raw)
        payload = json.dumps(result, allow_nan=False, indent=2)
    except (ValueError, ArithmeticError, KeyError, TypeError, AttributeError, RecursionError,
            pilot.Stop, OSError):
        parser.error("A complete, consistent Phase 6 capture is required")
    if args.output:
        try:
            with args.output.open("x", encoding="utf-8", newline="\n") as out:
                out.write(payload + "\n")
        except OSError:
            parser.error("Choose a new output file in an existing directory")
    print("\n".join(markdown(result)))


if __name__ == "__main__":
    main()
