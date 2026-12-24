"""Offline diagnostic comparing Phase 1 with the bounded SDK on identical inputs.

Run python -m scale.phase2_cost from a checkout. Times warm native calls only.
The replay includes actual SDK replies, never the host's internal bookkeeping.
This is a single-process diagnostic and does not decide either release gate.
"""

import argparse
import asyncio
from collections import Counter
from contextlib import contextmanager
from importlib import util
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import random
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter_ns
from typing import TypedDict
from unittest.mock import patch
import zipfile

import toolplan
from toolplan.tokens import ENCODING_NAME, replay
from .baseline import ROOT
from .contract_cost import BRIEF, PROMPTS, TOOL, lookup
from .provenance import fingerprint, sha, snapshot
from .token_cache import prepare


PHASE1 = "d72af4f9d0149f522440f1b0f126f34935c210f5"
# Canonical SHA-256 of the sorted path -> SHA-256 map of the archived package.
TREE = "5838cb7c46262a13702711ddf4c1f192ebd9f7098f5d406d566a521a64a4d8ab"


def unpack(archive, root):
    with zipfile.ZipFile(archive) as src:
        files = [i for i in src.infolist() if i.filename.startswith("toolplan/") and not i.is_dir()]
        # Check the pinned package size before decompressing a supplied ZIP.
        if src.comment != PHASE1.encode() or sum(i.file_size for i in files) != 176_244:
            raise ValueError("Phase 1 archive revision or package bytes do not match")
        body = {i.filename: src.read(i) for i in files}
        digest = fingerprint({name: sha(data) for name, data in body.items()})
        if len(files) != len(body) or digest != TREE:
            raise ValueError("Phase 1 archive revision or package bytes do not match")
    # Write only verified files and never extract other members of a supplied ZIP.
    for name, data in body.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


@contextmanager
def pinned(archive=None):
    with tempfile.TemporaryDirectory(prefix="toolplan-phase1-") as tmp:
        root = Path(tmp)
        if archive is None:
            archive = root / "phase1.zip"
            subprocess.run(["git", "--no-replace-objects", "archive", "--format=zip",
                            f"--output={archive}", PHASE1, "toolplan"], cwd=ROOT, check=True,
                           env=dict(os.environ, GIT_NO_LAZY_FETCH="1"))
        unpack(archive, root)
        name = "_toolplan_pinned_phase1"
        spec = util.spec_from_file_location(name, root / "toolplan/__init__.py")
        package = sys.modules[name] = util.module_from_spec(spec)
        try:
            spec.loader.exec_module(package)
            yield package
        finally:
            for key in tuple(sys.modules):
                if key == name or key.startswith(name + "."):
                    del sys.modules[key]


class Stock(TypedDict):
    sku: int
    units: int
    notes: str


def apps(old, seen, provider):
    def stock(sku: int) -> Stock:
        seen.append(sku)
        return lookup(sku)

    async def inventory_get(sku: int) -> Stock:
        return stock(sku)

    def batch(rows):
        ids = [row["sku"] for row in rows]
        seen.append(ids)
        return [lookup(n) for n in ids]

    stock.__name__ = TOOL
    fn = inventory_get if provider == "async" else stock
    arms = {"phase1": old.Toolplan(), "phase2": toolplan.Toolplan()}
    if provider == "async":
        auth = toolplan.Authorization(principal="bench", allowed_tools={TOOL}, resource="inventory",
                                      snapshot="frozen", check=lambda _, name, args: 1 <= args["sku"] <= 24)
        arms["phase2_authorized"] = toolplan.Toolplan(authorization=auth)
    for name, app in arms.items():
        module = old if name == "phase1" else toolplan
        app.register(fn, read_only=True, policy=module.ReadPolicy("frozen"),
                     bulk=batch if provider == "sync_batch" else None)
    return arms


async def transcripts(app, case, waves, plan, result):
    """Include the same scoped primitive catalog and final answer for every policy."""
    catalog = app.catalog([TOOL])
    calls = []
    for ids in waves:
        calls.append([(TOOL, {"sku": n}, await app.call(TOOL, sku=n)) for n in ids])
        if [reply for _, _, reply in calls[-1]] != [lookup(n) for n in ids]:
            raise AssertionError("Incorrect primitive reply")
    answer = result.value["units"] if case == "single" else result.value
    macro = {"name": "execute_plan", "description": BRIEF, "inputSchema": {
        "type": "object", "required": ["plan"], "properties": {"plan": {"type": "object"}}}}

    def submit(reply):
        return replay(PROMPTS[case], [*catalog, macro], [[("execute_plan", {"plan": plan}, reply)]], answer)

    return {"scoped_primitive": replay(PROMPTS[case], catalog, calls, answer),
            "plan_receipt": submit(result.to_dict()), "plan_value_only": submit(result.value)}


def summarize(samples, reference):
    deltas = (a - b for a, b in zip(samples, reference, strict=True))
    return {"p50_us": median(samples) / 1000,
            "p95_us": sorted(samples)[math.ceil(.95 * len(samples)) - 1] / 1000,
            "paired_delta_vs_phase1_p50_us": median(deltas) / 1000}


async def measure(old, runs, warmups, seed, raw):
    rng = random.Random(seed)
    cases = {}
    for case, waves, expected in (
        ("single", [[5]], lookup(5)),
        ("reuse", [[5, 5, 9, 9, 18, 5, 21], [5]], [5, 9, 9, 18, 5]),
        ("inventory", [list(range(1, 25))], [5, 9, 18]),
    ):
        doc = ({"steps": [{"id": "stock", "tool": TOOL, "args": {"sku": 5}}],
                "output": {"source": "stock"}} if case == "single"
               else json.loads((ROOT / "examples" / f"{case}.json").read_bytes()))
        plan = {"version": "1", **doc}
        logical = sum(map(len, waves))
        distinct = set(n for ids in waves for n in ids)
        seen = []
        stats = cases[case] = {"logical_reads": logical, "dispatch": {}, "warm_native": {}}
        providers = ("async", "sync") if case == "single" else ("async", "sync", "sync_batch")
        for provider in providers:
            arms = apps(old, seen, provider)
            batched = provider == "sync_batch"
            rows = [lookup(n) for n in distinct]
            responses = [rows] if batched else rows
            response_bytes = sum(len(json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                                     .encode("utf-8")) for row in responses)
            for mode in (("plan", "direct") if case == "single" else ("plan",)):
                label = provider if batched else f"{provider}_{mode}"
                stats["dispatch"][label] = {"attempts": len(responses), "returned_bytes": response_bytes}
                samples = {name: [] for name in arms}
                results = {}
                schedule = [rng.sample(list(arms), len(arms)) for _ in range(warmups + runs)]
                for block, order in enumerate(schedule):
                    for name in order:
                        app = arms[name]
                        seen.clear()
                        start = perf_counter_ns()
                        result = await app.run(plan) if mode == "plan" else await app.call(TOOL, sku=5)
                        ns = perf_counter_ns() - start
                        value = result.value if mode == "plan" else result
                        if len(seen) != len(responses):
                            raise AssertionError(f"{case}/{label}/{name}: wrong physical call count")
                        if value != expected or Counter(seen[0] if batched else seen) != Counter(distinct):
                            raise AssertionError(f"{case}/{label}/{name}: wrong value or provider calls")
                        if mode == "plan" and result.operations != {TOOL: logical}:
                            raise AssertionError(f"{case}/{label}/{name}: wrong logical count")
                        if mode == "plan" and name != "phase1":
                            report = result.report
                            if report.writes or report.outcomes != ("completed",) * len(plan["steps"]):
                                raise AssertionError(f"{case}/{label}/{name}: incorrect step outcomes")
                            if (report.attempts, report.returned_bytes) != (len(seen), response_bytes):
                                raise AssertionError(f"{case}/{label}/{name}: incorrect dispatch accounting")
                        if block >= warmups:
                            samples[name].append(ns)
                            results[name] = result
                stats["warm_native"][label] = {k: summarize(v, samples["phase1"]) for k, v in samples.items()}
                if raw:
                    stats.setdefault("paired_ns", {})[label] = samples
                if label in ("async_plan", "sync_batch"):
                    key = "batch_replay" if batched else "replay"
                    stats[key] = {}
                    for name, app in arms.items():
                        stats[key][name] = await transcripts(app, case, waves, plan, results[name])
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Local git archive --format=zip of " + PHASE1)
    parser.add_argument("--runs", type=int, default=500)
    parser.add_argument("--warmups", type=int, default=30)
    parser.add_argument("--seed", type=int, default=40102)
    parser.add_argument("--raw", action="store_true", help="Include paired observations in block order")
    parser.add_argument("--output", type=Path, help="Write UTF-8 JSON to a new file instead of stdout")
    args = parser.parse_args()
    if min(args.runs, args.warmups) < 1:
        parser.error("runs and warmups must be positive")
    if args.output is not None and (args.output.exists() or not args.output.parent.is_dir()):
        parser.error("--output requires a new path in an existing directory")
    source = snapshot()
    original = os.environ.get("TIKTOKEN_CACHE_DIR")
    os.environ["TIKTOKEN_CACHE_DIR"] = str(prepare())
    try:
        with pinned(args.archive) as old, patch(
            "tiktoken.load.read_file", side_effect=RuntimeError("offline cache miss")
        ):
            cases = asyncio.run(measure(old, args.runs, args.warmups, args.seed, args.raw))
    finally:
        # Clearing and recreating the full environment can discard empty Git values on Windows.
        if original is None:
            os.environ.pop("TIKTOKEN_CACHE_DIR", None)
        else:
            os.environ["TIKTOKEN_CACHE_DIR"] = original
    if source != snapshot():
        raise RuntimeError("Source changed during measurement")
    text = json.dumps({
        "baseline": PHASE1, "baseline_package_id": TREE, "candidate_head": source["head"],
        "candidate_source_id": fingerprint(source), "platform": source["platform"], "python": source["python"],
        "packages": {**source["packages"], **{p: version(p) for p in ("jsonschema", "pydantic")}},
        "seed": args.seed, "runs": args.runs, "warmups": args.warmups,
        "timing": "Same-process warm SDK calls with randomized order per block. Includes cached compilation "
                  "for plans. Excludes registration, external checks, token replay and receipt formatting. "
                  "Async provider returns immediately. Sync provider uses the default binding behavior of "
                  "each revision. The extra async arm checks principal-scoped access to SKUs 1 through 24. "
                  "sync_batch uses one provider call for all distinct reads. Bytes are compact JSON reply "
                  "lengths including any batch framing, verified against every Phase 2 plan report.",
        "tokens": f"{ENCODING_NAME} offline replay of async and batch SDK replies. Scoped primitives "
                  "return full rows. Plans return a receipt or value. The batch catalog advertises "
                  "bulkLimit. No inference, billing or cached-input estimate.",
        "cases": cases,
    }, indent=2, allow_nan=False)
    if args.output is None:
        print(text)
    else:
        with args.output.open("x", encoding="utf-8", newline="\n") as out:
            out.write(text + "\n")


if __name__ == "__main__":
    main()
