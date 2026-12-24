"""Local Phase 1 diagnostic. From a checkout, run python -m scale.contract_cost.

Time warm native execution only. Replay the same logical task under different
host presentation policies after timing. No model, external service or billing.
These paired microbenchmarks do not establish either release criterion.
"""

import argparse
import asyncio
from collections import Counter
from importlib import import_module, util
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
from unittest.mock import patch

from toolplan import ReadPolicy, Toolplan, schema
from toolplan import optimizer
from toolplan.fixtures import inventory_get as lookup
from toolplan.tokens import ENCODING_NAME, replay
from .baseline import REVISION, ROOT, unpack
from .provenance import fingerprint, snapshot
from .token_cache import prepare

TOOL = "inventory_get"
PROMPTS = {
    "single": "Read SKU 5 and return its number of units.",
    "reuse": "Read SKU 5, then its returned SKU. Independently check [5,9,9,18,5,21]. "
             "Return SKUs with fewer than 5 units in that list, in order with repeats.",
    "inventory": "Read SKUs 1 through 24. Return SKUs with fewer than 5 units in order.",
}
BRIEF = ('Submit {"version":"1","steps":[{"id":str,"tool":str,"args":object,"each"?:array}],'
         '"output":{"source":id,"where"?:{"field":str,"op":"lt","value":number},"select"?:str},'
         '"concurrency"?:integer}. Use $item for mapped reads and $id.field for earlier results.')


def pinned(tmp, archive):
    if not archive:
        archive = tmp / "v3.zip"
        subprocess.run(["git", "--no-replace-objects", "archive", "--format=zip",
                        f"--output={archive}", REVISION], cwd=ROOT, check=True,
                       env=dict(os.environ, GIT_NO_LAZY_FETCH="1"))
    unpack(archive, tmp / "src")
    # Load archived relative imports separately from the candidate package.
    name = "_toolplan_pinned_v3"
    spec = util.spec_from_file_location(name, tmp / "src/toolplan/__init__.py")
    pkg = sys.modules[name] = util.module_from_spec(spec)
    spec.loader.exec_module(pkg)
    return import_module(name + ".optimizer")


def make_optimizer(module, fn):
    bindings = import_module(module.__package__ + ".bindings")
    table = bindings.native_bindings([fn], reads={TOOL})
    return module.Optimizer(table, policies={TOOL: module.ReadPolicy("demo")})


def tokens(app, case, plan, result, waves):
    """Charge the same primitive catalog and final answer to every strategy."""
    prompt = PROMPTS[case]
    catalog = app.catalog([TOOL])
    answer = result.value["units"] if case == "single" else result.value
    calls = [[(TOOL, {"sku": n}, lookup(n)) for n in ids] for ids in waves]

    def count(tools, exchanges):
        return replay(prompt, tools, exchanges, answer)

    def generic(plan_schema, reply, *, legacy=False):
        brief = BRIEF.replace('"version":"1",', '') if legacy else BRIEF
        payload = {k: v for k, v in plan.items() if k != "version"} if legacy else plan
        macro = {"name": "execute_plan", "description": brief, "inputSchema": {
            "type": "object", "required": ["plan"], "properties": {"plan": plan_schema}}}
        return count([*catalog, macro], [[("execute_plan", {"plan": payload}, reply)]])

    # The host can forward only the selected value while retaining counts locally.
    obj = {"type": "object"}
    return {"scoped_primitive": count(catalog, calls),
            "legacy_receipt": generic(obj, {"value": result.value, "operations": result.operations},
                                      legacy=True),
            "plan_receipt": generic(obj, result.to_dict(trace=False)),
            "plan_value_only": generic(obj, result.value),
            "plan_full_schema": generic(schema("plan"), result.to_dict(trace=False))}


def summarize(samples, reference):
    ordered = sorted(samples)
    return {"p50_us": median(samples) / 1000,
            "p95_us": ordered[math.ceil(.95 * len(samples)) - 1] / 1000,
            "paired_delta_vs_v3_p50_us": median(a - b for a, b in zip(samples, reference, strict=True)) / 1000}


async def measure(old, runs, warmups, seed, raw):
    seen = []

    def inventory_get(sku: int) -> dict:
        seen.append(sku)
        return lookup(sku)

    v3, candidate = (make_optimizer(m, inventory_get) for m in (old, optimizer))
    app = Toolplan()
    app.register(inventory_get, read_only=True, policy=ReadPolicy("demo"))
    rng = random.Random(seed)
    cases = {}
    single = {"steps": [{"id": "stock", "tool": TOOL, "args": {"sku": 5}}],
              "output": {"source": "stock"}}
    for case, waves, expected in (
        ("single", [[5]], lookup(5)),
        ("reuse", [[5, 5, 9, 9, 18, 5, 21], [5]], [5, 9, 9, 18, 5]),
        ("inventory", [list(range(1, 25))], [5, 9, 18]),
    ):
        doc = single if case == "single" else json.loads(
            (ROOT / "examples" / f"{case}.json").read_text(encoding="utf-8"))
        plan = {"version": "1", **doc}
        logical = sum(map(len, waves))
        unique = set(n for ids in waves for n in ids)
        runners = {
            "pinned_v3": lambda: v3.compile(doc).run(),
            "candidate_optimizer": lambda: candidate.compile(doc).run(),
            "sdk_v1": lambda: app.run(plan),
        }
        if case == "single":
            runners["sdk_direct"] = lambda: app.call(TOOL, sku=5)

        samples = {key: [] for key in runners}
        for block in range(-warmups, runs):
            for key in rng.sample(list(runners), len(runners)):
                seen.clear()
                run = runners[key]
                start = perf_counter_ns()
                outcome = await run()
                ns = perf_counter_ns() - start
                if key == "sdk_v1":
                    sdk_result = outcome
                value = outcome if key == "sdk_direct" else outcome.value
                if value != expected or Counter(seen) != Counter(unique):
                    raise AssertionError(f"{case}/{key}: wrong output or calls")
                if key != "sdk_direct" and outcome.operations != {TOOL: logical}:
                    raise AssertionError(f"{case}/{key}: wrong logical count")
                if block >= 0:
                    samples[key].append(ns)

        cases[case] = {"logical_reads": logical, "provider_calls_per_timed_arm": len(unique),
                       "warm_native": {k: summarize(v, samples["pinned_v3"]) for k, v in samples.items()},
                       "replay": tokens(app, case, plan, sdk_result, waves)}
        if raw:
            cases[case]["paired_ns"] = samples
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=os.environ.get("TOOLPLAN_V3_ARCHIVE"))
    parser.add_argument("--runs", type=int, default=200)
    parser.add_argument("--warmups", type=int, default=20)
    parser.add_argument("--seed", type=int, default=40101)
    parser.add_argument("--raw", action="store_true", help="include paired observations in block order")
    args = parser.parse_args()
    if min(args.runs, args.warmups) < 1:
        parser.error("runs and warmups must be positive")
    source = snapshot()
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, TIKTOKEN_CACHE_DIR=str(prepare())), \
         patch("tiktoken.load.read_file", side_effect=RuntimeError("offline cache miss")):
        old = pinned(Path(tmp), args.archive)
        cases = asyncio.run(measure(old, args.runs, args.warmups, args.seed, args.raw))
    print(json.dumps({
        "baseline": REVISION, "candidate_head": source["head"], "candidate_source_id": fingerprint(source),
        "python": source["python"], "platform": source["platform"], "packages": source["packages"],
        "seed": args.seed, "runs": args.runs, "warmups": args.warmups,
        "timing": "Warm compile and execution, same process, randomized arm order within each block. "
                  "Excludes registration, replay, serialization and checks. Direct calls omit compilation.",
        "tokens": f"{ENCODING_NAME} replay only. Scoped primitive returns full rows. Plan returns a "
                  "receipt or only the value. Legacy omits version tags under the same host policy. "
                  "Full schema adds the canonical plan schema to brief instructions.",
        "cases": cases,
    }, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
