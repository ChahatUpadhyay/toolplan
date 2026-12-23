"""Randomized paired, online trials. Each repetition changes the predicate."""

import argparse
import asyncio
import json
import platform
import random
import statistics
from collections import Counter
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path

from toolplan.benchmark import _summary
from toolplan.tokens import replay
from .harness import ARMS, CAP, PARTS, WIDTH, Task, open_db, session
from .provenance import start_capture

SIZES = (10_000_000, 50_000_000, 100_000_000)
WORKLOADS = ("one", "full", "repeat")


def workload(shape, trial):
    ordered = tuple(range(1, PARTS + 1))
    if shape == "one":
        return Task((1 + trial % PARTS,), "fare", 1800 + 50*trial)
    if shape == "full":
        return Task(ordered, "fare", 2000 + 50*trial)
    if shape == "repeat":
        return Task(ordered + ordered[::-1], "distance", 250 + 25*trial)
    raise ValueError("unknown shape")


def totals(samples):
    return {arm: {**_summary([s[arm]["ns"] for s in samples]),
                  "total_ms": sum(s[arm]["ns"] for s in samples) / 1e6,
                  "route": dict(Counter(s[arm]["route"] for s in samples)),
                  **{k: statistics.mean(s[arm][k] for s in samples)
                     for k in ("mcp", "sql", "ranges", "tokens")}} for arm in ARMS}


def ratio_ci(samples, arm):
    # Resample requests, not individual timings. Chronological correlation remains.
    rng = random.Random(871)
    def ratio(rows):
        return statistics.median(r[arm]["ns"] for r in rows) / statistics.median(r["v3"]["ns"] for r in rows)
    values = sorted(ratio(rng.choices(samples, k=len(samples))) for _ in range(2000))
    return [values[49], ratio(samples), values[1949]]


async def measure(db, size, runs, seed):
    rng = random.Random(seed + size)
    observations = {case: [] for case in WORKLOADS}
    async with session(db, size) as h:
        # Discovery is done. Warm token vocabulary and SQL engine before timing.
        setup = dict(h.client.counts)
        for trial in range(runs):
            for shape in rng.sample(WORKLOADS, len(WORKLOADS)):
                task = workload(shape, trial)
                expected = h.source.oracle(task)
                prompt = (f"Count matching trips in each partition, preserving order and repeats. "
                          f"{task.metric} >= {task.threshold}, partitions {list(task.parts)}.")
                order = rng.sample(ARMS, len(ARMS))
                row = {"task": asdict(task), "trial": trial, "order": order, "answer": expected}
                for arm in order:
                    calls = task.calls(arm)
                    sample, results = await h.trial(arm, task, expected, calls)
                    exchanges = [[(c["name"], c["arguments"], r)
                                  for c, r in zip(calls, results, strict=True)]]
                    sample["tokens"] = replay(prompt, h.catalog(arm), exchanges, expected)["total_tokens"]
                    row[arm] = sample
                observations[shape].append(row)
            print(f"{size:,} rows, paired repetition {trial + 1} of {runs}", flush=True)
        return {"size": size, "runs": runs, "seed": seed, "protocol": h.client.protocol,
                "setup": setup, "observations": observations,
                "summary": {k: totals(v) for k, v in observations.items()},
                "ratios": {k: {arm: ratio_ci(v, arm) for arm in ARMS if arm != "v3"}
                           for k, v in observations.items()}}


async def run(args):
    if args.runs < 1 or args.runs > 100:
        raise ValueError("runs must be in 1..100")
    source_id = start_capture(args.out)
    if len(set(args.sizes)) != len(args.sizes) or any(
            (args.out / f"bench-{size//1_000_000}m.json").exists() for size in args.sizes):
        raise FileExistsError("Use a fresh folder or request only unmeasured sizes")
    meta = {key: version(key) for key in ("duckdb", "mcp", "tiktoken")}
    meta.update(os=platform.system(), python=platform.python_version(), threads=4,
                partitions=PARTS, provider_cap=CAP, concurrency=WIDTH)
    with open_db(args.db) as db:
        for size in args.sizes:
            if db.execute("SELECT count(*) FROM trips WHERE id BETWEEN 1 AND ?", [size]).fetchone()[0] != size:
                raise ValueError("Database incomplete")
            result = await measure(db, size, args.runs, args.seed)
            path = args.out / f"bench-{size//1_000_000}m.json"
            with path.open("x", encoding="utf-8") as out:
                json.dump(dict(result, environment=meta, source_id=source_id), out, indent=2)
                out.write("\n")


if __name__ == "__main__":
    import os
    import tiktoken
    from .token_cache import prepare

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(".data/trips.duckdb"))
    parser.add_argument("--out", type=Path, default=Path("runs/scale"))
    parser.add_argument("--sizes", type=int, choices=SIZES, nargs="+", default=SIZES)
    parser.add_argument("--runs", type=int, default=9)
    parser.add_argument("--seed", type=int, default=842)
    args = parser.parse_args()
    os.environ["TIKTOKEN_CACHE_DIR"] = str(prepare())
    tiktoken.get_encoding("o200k_base")
    asyncio.run(run(args))
