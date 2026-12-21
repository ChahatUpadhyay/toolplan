"""Replay MovieLens event windows against metadata reads without route calibration."""

import argparse
import asyncio
import json
import random
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from .benchmark import _summary
from .datasets import SOURCES, _archive
from .evaluate import LIMIT, _oracle, _usage, document, lookup_session


MODES = ("mcp_tools", "v2", "v3", "v3_unbounded", "v3_priors", "v2_chunks", "mcp_query")
THRESHOLD = 1990
PILOT_SEED = 905
PILOT_SIZE = 240


def _events(archive):
    with archive.open("ml-1m/ratings.dat") as stream:
        for row in stream:
            _, movie, _, timestamp = row.split(b"::")
            yield int(timestamp), int(movie)


def prepare_events(archive, path, windows, seed, *, exclude_pilot=False):
    """Sample nonempty five-minute bins uniformly. Ties keep the file order."""
    bins = sorted({timestamp // 300 for timestamp, _ in _events(archive)})
    if exclude_pilot:
        pilot = set(random.Random(PILOT_SEED).sample(bins, PILOT_SIZE))
        bins = [b for b in bins if b not in pilot]
    if not 1 <= windows <= len(bins):
        raise ValueError(f"expected between 1 and {len(bins)} windows")
    chosen = set(random.Random(seed).sample(bins, windows))
    events = defaultdict(list)
    for timestamp, movie in _events(archive):
        if timestamp // 300 in chosen:
            events[timestamp // 300].append((timestamp, movie))
    batches = []
    for key in sorted(events):
        ids = [movie for _, movie in sorted(events[key], key=lambda item: item[0])]
        batches.extend(ids[i:i + 256] for i in range(0, len(ids), 256))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE records(id INTEGER PRIMARY KEY, category INTEGER, value INTEGER, note TEXT)")
        with archive.open("ml-1m/movies.dat") as stream:
            for line in stream:
                movie, title, genres = line.decode("latin-1").rstrip().split("::")
                match = re.search(r"\(([0-9]{4})\)\s*$", title)
                if not match:
                    raise ValueError("missing movie year")
                db.execute("INSERT INTO records VALUES(?,?,?,?)",
                           (int(movie), len(genres.split("|")), int(match[1]), title + " | " + genres))
    return batches, len(bins)


async def replay_events(path, batches, seed):
    """Keep requests chronological and shuffle execution arms within each request."""
    rng = random.Random(seed)
    samples = {mode: [] for mode in MODES}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        async with lookup_session(path, 0, MODES) as (trial, client, optimizers):
            optimizers["v3_priors"].selector.freeze()
            for ids in batches:
                expected = _oracle(db, ids, THRESHOLD)
                doc = document(ids, THRESHOLD)
                for mode in rng.sample(MODES, len(MODES)):
                    stats, rows = await trial(mode, doc, expected)
                    stats["tokens"] = _usage(client.tools, mode, doc, expected, rows)["total_tokens"]
                    samples[mode].append(stats)
    summary = {}
    for mode, values in samples.items():
        times = [s["ns"] for s in values]
        summary[mode] = {
            **_summary(times), "total_ms": sum(times) / 1e6,
            **{k: sum(s[k] for s in values) for k in ("mcp", "api", "bytes", "tokens")},
            "routes": dict(Counter(s["route"] for s in values)),
        }
    return {"summary": summary, "samples": samples, "seed": seed, "sdk": version("mcp"),
            "protocol": client.protocol, "plans": len(batches), "ids": sum(map(len, batches)),
            "distinct_per_plan": sum(len(set(b)) for b in batches),
            "oversize": sum(len(b) > LIMIT for b in batches)}


def render(data):
    lines = [
        "# V3 with a cold routing history", "",
        f"After excluding the {PILOT_SIZE} [pilot](PILOT.md) windows, sampled {data['windows']} "
        f"of the remaining {data['population']:,} nonempty five-minute windows from "
        f"[MovieLens 1M](https://grouplens.org/datasets/movielens/1m/) using seed {data['seed']}. "
        "Each rating triggers a metadata lookup. Return the movie IDs released before 1990, in event "
        "order with duplicates. The timestamps and movie IDs come from the data. The query, grouping "
        "and host configuration are experimental choices. Timing gaps between events are omitted.", "",
        f"{data['plans']} plans, {data['ids']:,} reads and {data['distinct_per_plan']:,} distinct "
        f"reads summed within plans. {data['oversize']} plans exceed the {LIMIT}-record provider limit. "
        "Windows longer than 256 events are split in order at the plan limit. Tied timestamps keep "
        "file order. Every route matched an independent SQLite answer and all traffic checks.", "",
        "| Route | Total ms | p50 ms | p95 ms | MCP calls | Provider calls | Body bytes | Replay tokens |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for mode, row in data["summary"].items():
        lines.append(f"| {mode} | {row['total_ms']:,.1f} | {row['p50_ms']:.2f} | {row['p95_ms']:.2f} | "
                     f"{row['mcp']:,} | {row['api']:,} | {row['bytes']:,} | {row['tokens']:,} |")
    lines += ["", "## What the selector tried", ""]
    for mode in ("v3", "v3_unbounded", "v3_priors"):
        counts = data["summary"][mode]["routes"]
        lines.append(f"- {mode} used " + ", ".join(f"{v} {k}" for k, v in counts.items()) + ".")
    lines += ["", "V3 starts with empty timing history and learns on the measured requests. Cold "
              "routes are limited to those requiring the fewest provider calls. The v3_unbounded control "
              "also explores routes requiring extra calls, as in the pilot. The v3_priors control uses "
              "the same limit as v3 and fixes costs at their initial estimates. No arm receives calibration. Each arm has its "
              "own compiler cache. Requests run in chronological order, with method order shuffled per "
              "request. This is one sample on shared loopback HTTP. Discovery and token counting are "
              "outside timers. Tokens use an o200k_base transcript replay for every plan. Bytes count "
              "provider response bodies only. Totals sum service time, excluding idle time.", "",
              "[Methods](../V3.md) · [Observations](events.json) · "
              "[MovieLens terms](https://files.grouplens.org/datasets/movielens/ml-1m-README.txt). "
              "MovieLens provided by GroupLens. [Harper and Konstan, 2015](https://doi.org/10.1145/2827872).", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(".benchdata"))
    parser.add_argument("--out", type=Path, default=Path("results"))
    parser.add_argument("--windows", type=int, default=240)
    parser.add_argument("--seed", type=int, default=1207)
    args = parser.parse_args()
    args.root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.root) as tmp:
        path = Path(tmp) / "metadata.sqlite"
        source = args.root / "movielens.zip"
        _archive(source, SOURCES["movielens"], Path(tmp))
        with ZipFile(source) as archive:
            batches, population = prepare_events(archive, path, args.windows, args.seed, exclude_pilot=True)
        data = asyncio.run(replay_events(path, batches, args.seed))
    data.update(windows=args.windows, population=population, excluded_seed=PILOT_SEED, excluded_size=PILOT_SIZE)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "events.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    (args.out / "EVENTS.md").write_text(render(data), encoding="utf-8")
    print(f"Report saved to {args.out / 'EVENTS.md'}")


if __name__ == "__main__":
    main()
