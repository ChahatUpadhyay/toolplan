"""Replay the archived 810 ms routing probe. Optionally time the verified TLC snapshot.

The replay restores the original randomized request order and uses only known
v3 costs. It makes no assumptions about the latency of an unobserved route.
"""

import argparse
import asyncio
from collections import Counter
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from importlib import import_module
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import random
from statistics import median
import tempfile
from time import perf_counter_ns
from unittest.mock import patch

from toolplan import Authorization, optimizer
from toolplan.bindings import mcp_bindings
from toolplan.routing import RouteSelector
from toolplan.tokens import replay
from .baseline import REVISION, ROOT, checked_bytes, manifest
from .bench import ARMS, WORKLOADS, workload
from .contract_cost import pinned
from .harness import CAP, PARTS, WIDTH, Metric, Task, bindings, open_db, session
from .prepare import TARGET, digest, fingerprints, validate
from .provenance import fingerprint, snapshot
from .token_cache import prepare

BENCH = "scale/results/bench-100m.json"
SOURCES = "scale/results/sources.json"
ORDER_SEED = 40102
TRAIN = (1750, 1850, 1950)
ARMS_NOW = ("fallback", "frozen")


def _read(name):
    return json.loads(checked_bytes((ROOT / name).read_bytes(), manifest()["files"][name], name))


def _requests(data):
    # Shape and arm shuffles consumed the same generator in the v3 benchmark.
    rng = random.Random(data["seed"] + data["size"])
    for i in range(data["runs"]):
        for shape in rng.sample(WORKLOADS, len(WORKLOADS)):
            row = data["observations"][shape][i]
            task = workload(shape, i)
            if (row["trial"] != i or row["order"] != rng.sample(ARMS, len(ARMS))
                    or row["task"] != json.loads(json.dumps(asdict(task)))):
                raise ValueError("Historical workload or order disagrees with v3")
            yield shape, task, row


def _policy(module, push, alternate):
    return module.ReadPolicy(f"tlc/{TARGET}", push,
                             lambda out: out.select == "hits" and out.where is None,
                             CAP, (("mcp", alternate),))


class _Replay:
    """Answer each plan position from the archived independent oracle."""

    def __init__(self, module):
        api = import_module(module.__package__ + ".bindings")
        reads = {"read_stats"}

        async def read_stats(part: int, metric: Metric, threshold: int) -> dict[str, int]:
            return self._fetch("scalar", [dict(part=part, metric=metric, threshold=threshold)])[0]

        async def alternate(part: int, metric: Metric, threshold: int) -> dict[str, int]:
            return self._fetch("mcp", [dict(part=part, metric=metric, threshold=threshold)])[0]

        async def bulk(args):
            return self._fetch("batch", args)

        async def push(args, output):
            return [(True, row["hits"]) for row in self._fetch("push", args)]

        alternate.__name__ = "read_stats"
        alt = api.native_bindings([alternate], reads=reads)["read_stats"]
        table = api.native_bindings([read_stats], reads=reads)
        table["read_stats"] = api.with_bulk(table["read_stats"], bulk, limit=CAP)
        self.engine = module.Optimizer(table, policies={"read_stats": _policy(module, push, alt)})

    def _fetch(self, route, args):
        self.routes.append(route)
        if not 1 <= len(args) <= CAP:
            raise AssertionError("Provider cap exceeded")
        self.parts.extend(arg["part"] for arg in args)
        return [{"hits": self.counts[arg["part"]]} for arg in args]

    async def run(self, task, row):
        self.routes, self.parts = [], []
        self.counts = dict(zip(task.parts, row["answer"], strict=True))
        result = await self.engine.compile(task.doc()).run()
        decision, = result.decisions
        if (result.value != row["answer"] or Counter(self.parts) != Counter(self.counts.keys())
                or self.routes != [decision.route] * decision.calls):
            raise AssertionError("Selection replay differed in answer, coverage or dispatch count")
        return decision


async def replay_choices(archive=None):
    data = _read(BENCH)
    with tempfile.TemporaryDirectory(prefix="toolplan-probe-") as tmp:
        old = pinned(Path(tmp), archive or os.environ.get("TOOLPLAN_V3_ARCHIVE"))
        original = _Replay(old)
        candidate = _Replay(optimizer)
        observe = original.engine.selector.observe
        rows = []
        for shape, task, row in _requests(data):
            # Only whole-operation wall times survived. Restore feedback after
            # confirming the original optimizer chose the archived route.
            def recorded(key, name, _elapsed):
                if name != row["v3"]["route"]:
                    raise AssertionError("Archived selector diverged from historical choice")
                observe(key, name, row["v3"]["ns"] / 1e6)

            original.engine.selector.observe = recorded
            prior = await original.run(task, row)
            current = await candidate.run(task, row)
            if prior.route != row["v3"]["route"] or prior.calls != row["v3"]["sql"]:
                raise AssertionError("Historical traffic mismatch")
            rows.append({"shape": shape, "trial": row["trial"], "v3_route": prior.route,
                         "v3_observed_ns": row["v3"]["ns"], "candidate_route": current.route,
                         "candidate_calls": current.calls, "reason": current.reason})
    return {"method": "Archived v3 wall times feed only the verified v3 selector in original order. "
                      "Both optimizers dispatch to local answer fixtures. No candidate timing.",
            "rows": rows}


def verify_database(path, meta):
    with open_db(path) as db:
        if (meta["rows"] != TARGET or validate(db, TARGET) != meta["summary"]
                or fingerprints(db, TARGET) != meta["prefix_fingerprints"]):
            raise ValueError("Unexpected taxi database or prefix fingerprints")
    return digest(path)


@asynccontextmanager
async def _arm(path, selector, database_id):
    with open_db(path) as db:
        async with session(db, TARGET) as h:
            names = {"read_stats"}
            alt = mcp_bindings(h.client, allowed=names, reads=names)["read_stats"]
            grant = Authorization("bench", names, "trips", database_id,
                                  lambda _, name, args: args["metric"] == "fare"
                                  and 1 <= args["part"] <= PARTS)
            engine = optimizer.Optimizer(
                bindings(h.source), selector=selector, authorization=grant,
                policies={"read_stats": _policy(optimizer, h.source.push, alt)})
            yield h, engine


async def _trial(arm, task, expected, *, force=None):
    h, engine = arm
    h.source.reset()
    before = h.client.counts.copy()
    doc = task.doc()
    start = perf_counter_ns()
    result = await engine.compile(doc).run(force=force)
    ns = perf_counter_ns() - start
    d, = result.decisions
    n = math.ceil(PARTS / CAP)
    if (result.value != expected or result.report.outcomes != ("completed",)
            or h.source.ranges != PARTS or d.returned_bytes != result.report.returned_bytes
            or not n == d.calls == d.attempts == result.report.attempts == h.source.statements
            or d.route not in {"batch", "push"} or (force and force != d.route)
            or before != h.client.counts):
        raise AssertionError("Wrong answer, route, coverage or traffic on full scan")

    # Match the archived v3 catalog and legacy host receipt. No route telemetry
    # is sent to the model. Tokenization and oracle checks are outside the timer.
    prompt = ("Count matching trips in each partition, preserving order and repeats. "
              f"{task.metric} >= {task.threshold}, partitions {list(task.parts)}.")
    receipt = {"value": result.value, "operations": result.operations}
    exchanges = [[("execute_plan", {"plan": doc}, receipt)]]
    tokens = replay(prompt, h.catalog("v3"), exchanges, expected)
    return {"ns": ns, "route": d.route, "reason": d.reason, "drift": d.drift,
            "mcp": 0, "sql": h.source.statements, "ranges": h.source.ranges,
            "elapsed_group_ms": d.elapsed_ms, "estimates_ms": d.estimates_ms,
            "estimated_attempts": d.estimated_attempts, "estimated_bytes": d.estimated_bytes,
            "returned_bytes": result.report.returned_bytes, "tokens": tokens["total_tokens"],
            "peak_input": tokens["peak_input_tokens"]}


def _summary(rows, name):
    samples = [row[name] for row in rows]
    elapsed = [s["ns"] for s in samples]
    return {"p50_ms": median(elapsed) / 1e6, "p95_ms": max(elapsed) / 1e6,
            "min_ms": min(elapsed) / 1e6, "max_ms": max(elapsed) / 1e6,
            "routes": dict(Counter(s["route"] for s in samples)),
            "reasons": dict(Counter(s["reason"] for s in samples)),
            "total_tokens": sum(s["tokens"] for s in samples)}


async def measure(path):
    meta, data = _read(SOURCES), _read(BENCH)
    database_id = verify_database(path, meta)
    if version("duckdb") != meta["duckdb"]:
        raise ValueError("DuckDB version differs from the pinned fingerprint producer")
    identity = {"provider": "duckdb", "version": meta["duckdb"], "permissions": "read-stats-v1"}
    rng = random.Random(ORDER_SEED)
    train = [(threshold, rng.sample(("push", "batch"), 2)) for threshold in TRAIN]
    schedule = [(workload("full", i), row, rng.sample(ARMS_NOW, 2))
                for i, row in enumerate(data["observations"]["full"])]
    if set(TRAIN) & {task.threshold for task, _, _ in schedule}:
        raise ValueError("Calibration and scored thresholds overlap")

    cal = RouteSelector.calibration(**identity)
    calibration = []
    async with _arm(path, cal, database_id) as arm:
        for threshold, order in train:
            task = Task(tuple(range(1, PARTS + 1)), "fare", threshold)
            expected = arm[0].source.oracle(task)
            for route in order:
                sample = await _trial(arm, task, expected, force=route)
                calibration.append({"threshold": threshold, **sample})
    profiles = cal.freeze(ttl_s=3600, min_samples=len(TRAIN))
    frozen = RouteSelector.serving(**identity, profiles=profiles)

    observations = []
    async with AsyncExitStack() as stack:
        arms = {name: await stack.enter_async_context(_arm(path, selector, database_id))
                for name, selector in (("fallback", None), ("frozen", frozen))}
        for task, row, order in schedule:
            expected = arms["fallback"][0].source.oracle(task)
            if expected != row["answer"]:
                raise AssertionError("Grouped oracle disagrees with published answers")
            record = {"trial": row["trial"], "threshold": task.threshold, "order": order}
            for name in order:
                sample = await _trial(arms[name], task, expected)
                if name == "fallback" and (sample["reason"], sample["route"]) != ("no_profile", "push"):
                    raise AssertionError("Unexpected fallback choice")
                if name == "frozen" and not observations and sample["reason"] != "profile":
                    raise AssertionError("Frozen calibration did not match the full-scan shape")
                if sample["tokens"] != row["v3"]["tokens"]:
                    raise AssertionError("Model-visible replay changed")
                record[name] = sample
            observations.append(record)
    if digest(path) != database_id:
        raise ValueError("Database changed during measurement")
    return {"database_sha256": database_id, "same_file_bytes": database_id == meta["database_sha256"],
            "prefix_fingerprints": meta["prefix_fingerprints"], "rows": TARGET, "threads": 4,
            "width": WIDTH, "cap": CAP, "order_seed": ORDER_SEED,
            "timing": "Warm DuckDB with compilation and execution. Distinct arm connections. "
                      "Oracle, setup, discovery and tokenization excluded. Nine pairs only. "
                      "Nearest-rank p95 equals the maximum. Descriptive diagnostic.",
            "calibration": calibration, "observations": observations,
            "paired_frozen_over_fallback": [
                row["frozen"]["ns"] / row["fallback"]["ns"] for row in observations],
            "summary": {name: _summary(observations, name) for name in ARMS_NOW}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Optional verified v3 Git ZIP")
    parser.add_argument("--database", type=Path, help="Optional read-only 100M DuckDB snapshot")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists() or not args.output.parent.is_dir():
        parser.error("--output requires a new file in an existing folder")
    if Path(optimizer.__file__).resolve().parent != ROOT / "toolplan":
        raise RuntimeError("Wrong candidate checkout")
    source = snapshot()
    data = {"baseline": REVISION, "candidate_head": source["head"],
            "candidate_source_id": fingerprint(source), "platform": source["platform"],
            "python": source["python"], "packages": source["packages"],
            "pins": {name: manifest()["files"][name] for name in (BENCH, SOURCES)},
            "replay": asyncio.run(replay_choices(args.archive))}
    if args.database is not None:
        original = os.environ.get("TIKTOKEN_CACHE_DIR")
        os.environ["TIKTOKEN_CACHE_DIR"] = str(prepare())
        try:
            with patch("tiktoken.load.read_file", side_effect=RuntimeError("offline cache miss")):
                data["measured"] = asyncio.run(measure(args.database))
        finally:
            if original is None:
                os.environ.pop("TIKTOKEN_CACHE_DIR", None)
            else:
                os.environ["TIKTOKEN_CACHE_DIR"] = original
    if source != snapshot():
        raise RuntimeError("Candidate changed during measurement")
    with args.output.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(data, out, indent=2, allow_nan=False)
        out.write("\n")


if __name__ == "__main__":
    main()
