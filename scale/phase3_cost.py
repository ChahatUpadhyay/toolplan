"""Paired, offline Phase 2 and Phase 3 SDK diagnostic. No model or network calls.

Use separate processes and output files for separate seeds. The default route is
measured without a frozen profile. These synthetic cases do not decide release gates.
"""

import argparse
import asyncio
from collections import Counter
from contextlib import contextmanager
from importlib import util
from importlib.metadata import version
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
from time import perf_counter_ns
from unittest.mock import patch
import zipfile

import toolplan
from toolplan.tokens import ENCODING_NAME
from .baseline import ROOT
from .contract_cost import TOOL, lookup
from .phase2_cost import Stock, summarize, transcripts
from .provenance import fingerprint, sha, snapshot
from .token_cache import prepare


PHASE2 = "49e3ed3c76ca04327ad8500030a904a6e5d97088"
TREE = "36586878135b3598dec98722ce6c16a1b049e46aa9830bd02ed8912e67ef9944"


def unpack(archive, root):
    """Verify the Git revision and package inventory before writing any file."""
    with zipfile.ZipFile(archive) as src:
        files = [i for i in src.infolist() if i.filename.startswith("toolplan/") and not i.is_dir()]
        if (src.comment != PHASE2.encode() or len(files) != 33
                or sum(i.file_size for i in files) != 205_012):
            raise ValueError("Wrong Phase 2 revision or package inventory")
        body = {i.filename: src.read(i) for i in files}
        if len(files) != len(body) or fingerprint({k: sha(v) for k, v in body.items()}) != TREE:
            raise ValueError("Wrong Phase 2 package bytes")
    for name, data in body.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


@contextmanager
def pinned(archive=None):
    with tempfile.TemporaryDirectory(prefix="toolplan-phase2-") as tmp:
        root = Path(tmp)
        if archive is None:
            archive = root / "phase2.zip"
            subprocess.run(["git", "--no-replace-objects", "archive", "--format=zip",
                            f"--output={archive}", PHASE2, "toolplan"], cwd=ROOT, check=True,
                           env=dict(os.environ, GIT_NO_LAZY_FETCH="1"))
        unpack(archive, root)
        name = "_toolplan_pinned_phase2"
        spec = util.spec_from_file_location(name, root / "toolplan/__init__.py")
        package = sys.modules[name] = util.module_from_spec(spec)
        try:
            spec.loader.exec_module(package)
            yield package
        finally:
            for key in tuple(sys.modules):
                if key == name or key.startswith(name + "."):
                    del sys.modules[key]


def apps(old, seen, provider):
    """Identical typed functions and live predicates for the paired revisions."""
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
    arms = {}
    for name, module in (("phase2", old), ("phase3", toolplan)):
        grants = {"": None}
        if provider == "async":
            grants["_authorized"] = module.Authorization(
                "bench", {TOOL}, "inventory", "frozen", lambda _, name, args: 1 <= args["sku"] <= 24)
        for suffix, auth in grants.items():
            app = module.Toolplan(authorization=auth)
            app.register(fn, read_only=True, policy=module.ReadPolicy("frozen"),
                         bulk=batch if provider == "sync_batch" else None)
            arms[name + suffix] = app
    return arms


def summary(samples, reference):
    result = summarize(samples, reference)
    result["paired_delta_vs_phase2_p50_us"] = result.pop("paired_delta_vs_phase1_p50_us")
    return result


async def measure(old, runs, warmups, seed):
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
        rows = [lookup(n) for n in distinct]
        seen = []
        stats = cases[case] = {"logical_reads": logical, "dispatch": {}, "warm_native": {},
                               "schedule": {}, "paired_ns": {}, "routes": {}}
        providers = ("async", "sync") if case == "single" else ("async", "sync", "sync_batch")
        for provider in providers:
            arms = apps(old, seen, provider)
            batched = provider == "sync_batch"
            responses = [rows] if batched else rows
            nbytes = sum(len(json.dumps(v, ensure_ascii=False, separators=(",", ":")).encode())
                         for v in responses)
            counts = {"attempts": len(responses), "returned_bytes": nbytes}
            for mode in (("plan", "direct") if case == "single" else ("plan",)):
                label = provider if batched else f"{provider}_{mode}"
                stats["dispatch"][label] = counts
                samples = stats["paired_ns"][label] = {name: [] for name in arms}
                routes = stats["routes"][label] = {name: Counter() for name in arms}
                names = list(arms)
                orders = [rng.sample(range(len(arms)), len(arms)) for _ in range(warmups + runs)]
                stats["schedule"][label] = {"names": names, "orders": orders}
                results = {}
                for block, order in enumerate(orders):
                    for index in order:
                        name = names[index]
                        app = arms[name]
                        seen.clear()
                        start = perf_counter_ns()
                        result = await app.run(plan) if mode == "plan" else await app.call(TOOL, sku=5)
                        ns = perf_counter_ns() - start
                        value = result.value if mode == "plan" else result
                        if (len(seen) != len(responses) or value != expected
                                or Counter(seen[0] if batched else seen) != Counter(distinct)):
                            raise AssertionError(f"{case}/{label}/{name}: incorrect value or provider work")
                        if mode == "plan":
                            report = result.report
                            if (result.operations != {TOOL: logical} or report.writes
                                    or report.outcomes != ("completed",) * len(plan["steps"])
                                    or (report.attempts, report.returned_bytes) != (len(seen), nbytes)):
                                raise AssertionError(f"{case}/{label}/{name}: incorrect execution report")
                        if block >= warmups:
                            samples[name].append(ns)
                            results[name] = result
                            if mode == "plan":
                                routes[name].update(d.route for d in result.decisions)
                            else:
                                routes[name]["direct"] += 1
                stats["warm_native"][label] = {
                    name: summary(series, samples["phase2_authorized" if name.endswith("_authorized")
                                                  else "phase2"])
                    for name, series in samples.items()
                }
                if label in ("async_plan", "sync_batch"):
                    key = "batch_replay" if batched else "replay"
                    stats[key] = {name: await transcripts(app, case, waves, plan, results[name])
                                  for name, app in arms.items()}
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Local Git archive at " + PHASE2)
    parser.add_argument("--runs", type=int, default=500)
    parser.add_argument("--warmups", type=int, default=30)
    parser.add_argument("--seed", type=int, default=40102)
    parser.add_argument("--output", type=Path, required=True, help="New UTF-8 JSON file")
    args = parser.parse_args()
    if min(args.runs, args.warmups) < 1:
        parser.error("runs and warmups must be positive")
    if args.output.exists() or not args.output.parent.is_dir():
        parser.error("--output requires a new path in an existing directory")
    if Path(toolplan.__file__).resolve().parent != ROOT / "toolplan":
        raise RuntimeError("Wrong candidate installation")
    source = snapshot()
    original = os.environ.get("TIKTOKEN_CACHE_DIR")
    os.environ["TIKTOKEN_CACHE_DIR"] = str(prepare())
    try:
        with pinned(args.archive) as old, patch(
            "tiktoken.load.read_file", side_effect=RuntimeError("offline cache miss")
        ):
            cases = asyncio.run(measure(old, args.runs, args.warmups, args.seed))
    finally:
        if original is None:
            os.environ.pop("TIKTOKEN_CACHE_DIR", None)
        else:
            os.environ["TIKTOKEN_CACHE_DIR"] = original
    if source != snapshot():
        raise RuntimeError("Source changed during measurement")
    data = {
        "baseline": PHASE2, "baseline_package_id": TREE, "candidate_head": source["head"],
        "candidate_source_id": fingerprint(source), "platform": source["platform"], "python": source["python"],
        "packages": {**source["packages"], **{p: version(p) for p in ("jsonschema", "pydantic")}},
        "seed": args.seed, "runs": args.runs, "warmups": args.warmups,
        "timing": "Warm SDK runs including cached plan compilation. No frozen profile. "
                  "Arm indices in each schedule include warm-ups before timed samples. Both revisions "
                  "use the same synthetic provider, typed outputs and optional authorization. "
                  "Bytes count compact JSON responses. Route counts include every scored decision "
                  "including reuse. Checks and replay run outside timers.",
        "tokens": f"{ENCODING_NAME} offline replay using actual successful SDK receipts and values. "
                  "No inference or billing. The batch catalog advertises bulkLimit.",
        "cases": cases,
    }
    with args.output.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(data, out, separators=(",", ":"), allow_nan=False)
        out.write("\n")


if __name__ == "__main__":
    main()
