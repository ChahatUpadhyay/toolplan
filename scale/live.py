"""Two-turn, non-agentic model calls. Only allowlisted, exactly checked reads execute."""

import argparse
import asyncio
import json
import random
import subprocess
from pathlib import Path

from .harness import Task, open_db, session
from .inference import MODEL, EFFORT, generate
from .provenance import start_capture

LIVE_ARMS = ("v3", "mcp", "v2_tuned", "mcp_query")
CASES = {
    "fare": (10_000_000, Task((1, 4, 5, 6, 9, 10, 11, 14, 15, 17, 19, 20), "fare", 2500),
             "fare amount of at least $25.00", "highest"),
    "distance": (50_000_000, Task((7, 1, 12, 20, 7, 3, 10, 1, 3, 10, 20, 12), "distance", 500),
                 "trip distance of at least 5.00 miles", "lowest"),
    "card": (100_000_000, Task(tuple(range(1, 21)), "payment", 1),
             "payment code equal to 1", "highest"),
}
BASE = ("Return strict JSON only, with no Markdown. Do not run commands, inspect files, or use "
        "any tools yourself. This is a separate read-only analytics engine.")


def user_question(case):
    size, task, description, extreme = CASES[case]
    return (f"The first {size:,} real NYC taxi records are split into 20 equal ordinal partitions. "
            f"For the ordered list {list(task.parts)}, count trips with {description} "
            f"in each partition. Return the {extreme} count and all partition IDs tying for it "
            "in input order. Preserve every repeated position.")


def request(case, arm, tools):
    detail = {
        "mcp": "Call read_stats once per part, in order including duplicates, in one calls array.",
        "mcp_query": "Call query once with the complete ordered parts array including repeats.",
    }.get(arm, "Call execute_plan once. Its arguments have just the key plan. Use one mapped step "
          "with id stats, tool read_stats, each as the literal list of part numbers including repeats, "
          'and args mapping part to "$item", metric to a string and threshold to an integer. '
          'Set plan concurrency to 8 and output to {"source":"stats","select":"hits"}.')
    return {"instruction": BASE + ' Choose read operations. Return {"calls":[{"name":"...",'
            '"arguments":{...}}]}. ' + detail, "user": user_question(case), "tools": tools}


def expected_final(task, values, extreme):
    hit = (max if extreme == "highest" else min)(values)
    return {"count": hit, "parts": [p for p, v in zip(task.parts, values, strict=True) if v == hit]}


def same(a, b):
    return json.dumps(a, sort_keys=True, allow_nan=False) == json.dumps(b, sort_keys=True, allow_nan=False)


def has_usage(turn):
    usage = turn["usage"]
    return (all(type(usage.get(key)) is int and usage[key] >= 0
                for key in ("input_tokens", "output_tokens", "cached_input_tokens"))
            and usage["cached_input_tokens"] <= usage["input_tokens"])


async def workflow(h, case, arm, expected, infer=generate):
    _, task, _, extreme = CASES[case]
    payload = request(case, arm, h.catalog(arm))
    first = await asyncio.to_thread(infer, payload)
    turns = [dict(first, prompt=payload)]
    failure = first["error"] or (None if has_usage(first) else "incomplete token usage")
    traffic = None
    if not failure and not same(first["response"], {"calls": task.calls(arm)}):
        failure = "planner did not match allowlisted reads"
    if not failure:
        traffic, replies = await h.trial(arm, task, expected, first["response"]["calls"])
        followup = {
            "instruction": BASE + ' Use only these actual tool results. Respond as '
                           '{"count":INTEGER,"parts":[INTEGER,...]}. Hits, or the value array, '
                           "are qualifying counts in input order. Do not sum duplicate partitions.",
            "user": user_question(case), "tools": payload["tools"], "action": first["response"],
            "results": replies,
        }
        second = await asyncio.to_thread(infer, followup)
        turns.append(dict(second, prompt=followup))
        failure = second["error"] or (None if has_usage(second) else "incomplete token usage")
        if not failure and not same(second["response"], expected_final(task, expected, extreme)):
            failure = "incorrect final answer"
    cli = sum(r["elapsed_ms"] for r in turns)
    tool = traffic["ns"] / 1e6 if traffic else 0
    usage = {key: sum(t["usage"].get(key, 0) for t in turns)
             for key in ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_output_tokens")}
    return {"case": case, "arm": arm, "correct": not failure, "error": failure,
            "expected": expected_final(task, expected, extreme), "turns": turns, "traffic": traffic,
            "usage": usage, "usage_complete": all(has_usage(t) for t in turns),
            "cli_ms": cli, "tool_ms": tool, "total_ms": cli + tool}


async def run(args):
    path = args.out / ("live-" + args.case + ".json")
    source_id = start_capture(args.out)
    if path.exists():
        raise FileExistsError("Use a fresh output folder to retain all previous attempts")
    size, task, _, _ = CASES[args.case]
    order = list(LIVE_ARMS)
    random.Random(args.seed + list(CASES).index(args.case)).shuffle(order)
    data = {"requested_model": MODEL, "reasoning_effort": EFFORT, "seed": args.seed,
            "version": subprocess.check_output(["codex", "--version"], text=True).strip(),
            "size": size, "order": order, "case": args.case, "runs": [], "source_id": source_id}
    with open_db(args.db) as db:
        if db.execute("SELECT count(*) FROM trips WHERE id BETWEEN 1 AND ?", [size]).fetchone()[0] != size:
            raise ValueError("Incomplete database")
        async with session(db, size) as h:
            data["protocol"] = h.client.protocol
            expected = h.source.oracle(task)
            for arm in order:
                print("Running", args.case, arm, flush=True)
                result = await workflow(h, args.case, arm, expected)
                data["runs"].append(result)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                tmp.replace(path)
                print(arm, result["error"] or "verified", round(result["total_ms"]), "ms", flush=True)
                if result["error"] and not result["usage_complete"]:
                    raise RuntimeError("Live generation failed without usage. Stopping this case.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=CASES)
    parser.add_argument("--db", type=Path, default=Path(".data/trips.duckdb"))
    parser.add_argument("--out", type=Path, default=Path("runs/scale"))
    parser.add_argument("--seed", type=int, default=47)
    asyncio.run(run(parser.parse_args()))
