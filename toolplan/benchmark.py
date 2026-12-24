"""Matched workloads using a real MCP server. Timing never includes token counting."""

import asyncio
import json
import math
import platform
import random
import sys
from collections import Counter, defaultdict
from importlib.metadata import version
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from .bridge import connect
from .demo import ALLOWED, native, plan_tool, receipt, remote
from .runtime import Execution
from .tokens import ENCODING_NAME, replay, transcript

EXAMPLES = Path(__file__).resolve().parent / "examples"
if not EXAMPLES.is_dir():  # The source checkout keeps examples beside the package.
    EXAMPLES = EXAMPLES.parent.parent / "examples"
MODES = ("mcp_tools", "mcp_compiled", "mcp_plan", "native")
PROMPTS = {
    "inventory": "Read SKUs 1 through 24. Return an ordered array of SKUs with fewer than 5 units.",
    "repository": "Search for legacy_total, read each hit and return paths containing "
                  "the literal 'import legacy_total' in search order.",
    "checkout": "Open a quote cart. Add 3 of SKU 5, then 2 of SKU 9. Check out the latest "
                "revision and return total cents and items.",
}
EXPECTED = {
    "inventory": {"value": [5, 9, 18], "operations": {"inventory_get": 24}},
    "repository": {
        "value": ["src/checkout.py", "tests/test_checkout.py"],
        "operations": {"repo_search": 1, "repo_read": 3},
    },
    "checkout": {
        "value": {"items": 5, "total": 1825},
        "operations": {"cart_open": 1, "cart_add": 2, "cart_checkout": 1},
    },
}


async def reference(bridge, task: str) -> Execution:
    """Handwritten, concurrent MCP host independent of the plan compiler."""
    waves = []

    async def wave(name, arguments):
        if len(arguments) == 1:
            results = [await bridge.call(name, arguments[0])]
        else:
            results = await asyncio.gather(*(bridge.call(name, arg) for arg in arguments))
        waves.append([(name, arg, result) for arg, result in zip(arguments, results, strict=True)])
        return results

    if task == "inventory":
        rows = []
        for start in (1, 9, 17):
            rows.extend(await wave("inventory_get", [{"sku": i} for i in range(start, start + 8)]))
        value = [row["sku"] for row in rows if row["units"] < 5]
    elif task == "repository":
        hits, = await wave("repo_search", [{"term": "legacy_total"}])
        files = await wave("repo_read", [{"path": path} for path in hits["paths"]])
        value = [row["path"] for row in files if "import legacy_total" in row["content"]]
    elif task == "checkout":
        cart, = await wave("cart_open", [{}])
        for sku, quantity in [(5, 3), (9, 2)]:
            cart, = await wave("cart_add", [{
                "cart_id": cart["cart_id"], "sku": sku, "quantity": quantity,
            }])
        value, = await wave("cart_checkout", [{
            "cart_id": cart["cart_id"], "revision": cart["revision"],
        }])
    else:
        raise ValueError(f"unknown task: {task}")
    return Execution(value, waves)


def _summary(samples):
    ordered = sorted(samples)
    return {
        "p50_ms": round(median(ordered) / 1e6, 6),
        "p95_ms": round(ordered[math.ceil(len(ordered) * .95) - 1] / 1e6, 6),
    }


async def measure(runs: int, warmups: int, seed: int = 42):
    if runs < 1 or warmups < 0:
        raise ValueError("runs must be positive and warmups non-negative")
    rng = random.Random(seed)
    documents = {key: json.loads((EXAMPLES / f"{key}.json").read_text(encoding="utf-8"))
                 for key in PROMPTS}
    timings = defaultdict(list)
    calls, traces, setup = {}, {}, {}
    compile_ns = {}
    before = perf_counter_ns()
    local = native()
    setup["native_bind_ms"] = (perf_counter_ns() - before) / 1e6
    before = perf_counter_ns()
    async with connect(sys.executable, ["-m", "toolplan.server"]) as bridge:
        setup["mcp_start_and_discover_ms"] = (perf_counter_ns() - before) / 1e6
        setup["requests"] = dict(bridge.counts)
        setup["protocol"] = bridge.protocol
        before = perf_counter_ns()
        client = remote(bridge)
        setup["adapter_bind_ms"] = (perf_counter_ns() - before) / 1e6
        catalog = [bridge.tools[name] for name in sorted(ALLOWED)]
        macro = bridge.tools["execute_plan"]
        for task, doc in documents.items():
            for label, runtime in [("native", local), ("mcp_compiled", client)]:
                before = perf_counter_ns()
                runtime.compile(doc)
                compile_ns[f"{task}/{label}"] = perf_counter_ns() - before
        compiled = {"native": plan_tool(local), "mcp_compiled": plan_tool(client)}
        order = [(task, mode) for task in PROMPTS for mode in MODES]
        for index in range(-warmups, runs):
            rng.shuffle(order)
            for task, mode in order:
                key = f"{task}/{mode}"
                doc = documents[task]
                prior = bridge.counts.copy()
                before = perf_counter_ns()
                if mode == "mcp_tools":
                    execution = await reference(bridge, task)
                    result = receipt(execution)
                elif mode == "mcp_plan":
                    result = await bridge.call("execute_plan", {"plan": doc})
                else:
                    result = await compiled[mode](doc)
                elapsed = perf_counter_ns() - before
                observed = bridge.counts - prior
                if result != EXPECTED[task]:
                    raise AssertionError(f"{key}: expected {EXPECTED[task]}, got {result}")
                expected_calls = {"native": 0, "mcp_plan": 1}.get(
                    mode, sum(result["operations"].values())
                )
                if observed != Counter({"tools/call": expected_calls}):
                    raise AssertionError(f"unexpected SDK request count for {key}: {observed}")
                if index >= 0:
                    timings[key].append(elapsed)
                    calls[key] = dict(observed)
                    # Keep the first measured transcript. Cart IDs vary but have fixed width.
                    if index == 0:
                        traces[key] = execution.waves if mode == "mcp_tools" else [
                            [("execute_plan", {"plan": doc}, result)]
                        ]
        setup["session_requests_including_warmups"] = dict(bridge.counts)

    # Account for the full tool vocabulary on BOTH sides. Plans also pay for the
    # plan grammar. Re-run with an oracle shortlist to test catalog sensitivity.
    rows, audit = [], {}
    for task, prompt in PROMPTS.items():
        relevant = [tool for tool in catalog if tool["name"] in EXPECTED[task]["operations"]]
        for mode in MODES:
            key = f"{task}/{mode}"
            extra = [] if mode == "mcp_tools" else [macro]
            answer = EXPECTED[task]["value"]
            waves = traces[key]
            # The model can propose every independent inventory call at once.
            # The host, not the model, enforces the limit of eight in flight.
            if task == "inventory" and mode == "mcp_tools":
                waves = [[call for wave in waves for call in wave]]
            params = (prompt, catalog + extra, waves, answer)
            tokens = replay(*params)
            audit[key] = transcript(*params)
            rows.append({
                "task": task, "mode": mode, **_summary(timings[key]),
                "mcp_requests": calls[key], "round_trips": sum(calls[key].values()),
                "tokens": tokens,
                "scoped_total_tokens": replay(prompt, relevant + extra, waves, answer)["total_tokens"],
                "per_wave_total_tokens": replay(prompt, catalog + extra, traces[key], answer)["total_tokens"],
            })
    data = {
        "environment": {
            "python": platform.python_version(), "os": platform.system(),
            "architecture": platform.machine(), "sdk": version("mcp"),
            "tiktoken": version("tiktoken"), "encoding": ENCODING_NAME,
        },
        "runs_per_variant": runs, "warmups_per_variant": warmups, "shuffle_seed": seed,
        "setup": setup, "first_compile_ns": compile_ns,
        "expected": EXPECTED, "results": rows, "elapsed_ns": dict(timings),
    }
    return data, audit


def report(data: dict) -> str:
    setup, env = data["setup"], data["environment"]
    lines = [
        "# Toolplan benchmark",
        "",
        f"{data['runs_per_variant']} measured runs and {data['warmups_per_variant']} warm-ups "
        f"per row on {env['os']} {env['architecture']}, Python {env['python']}. "
        f"Official Python MCP SDK {env['sdk']} over stdio, protocol {setup['protocol']}.",
        "",
        "Each MCP round trip is an observed request with a successful response. Concurrent "
        "requests count separately. Turns and tokens describe a deterministic transcript "
        "replay with a final answer. Latency measures execution only.",
        "",
        "| Workflow | Route | MCP trips | Turns | Input | Output | Total | Scoped total | p50 ms | p95 ms |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in data["results"]:
        t = r["tokens"]
        lines.append(f"| {r['task']} | {r['mode']} | {r['round_trips']} | {t['model_turns']} "
                     f"| {t['input_tokens']:,} | {t['output_tokens']:,} | {t['total_tokens']:,} "
                     f"| {r['scoped_total_tokens']:,} | {r['p50_ms']:.3f} | {r['p95_ms']:.3f} |")
    lines += [
        "",
        "## What the routes measure",
        "",
        "- `mcp_tools` is a hand-written host using the six primitive tools. It groups independent calls.",
        "- `mcp_compiled` runs the plan on the client and dispatches each primitive over MCP.",
        "- `mcp_plan` sends one plan to an actual MCP tool that runs the same native compiler on the server.",
        "- `native` runs the plan in the host process without a protocol exchange.",
        "",
        "## Measurement boundaries",
        "",
        f"One server launch and catalog discovery took {setup['mcp_start_and_discover_ms']:.2f} ms "
        f"and {sum(setup['requests'].values())} requests once per session. Native binding construction took "
        f"{setup['native_bind_ms']:.2f} ms and client adapter binding took {setup['adapter_bind_ms']:.2f} ms. "
        "These one-off observations are separate from the table.",
        "",
        "All paths check the same final value and primitive counts after each run. "
        "The inventory run uses three waves of eight reads. Repository search precedes "
        "three overlapping reads. The cart performs four dependent operations. "
        "All tools run on deterministic in-memory data. No network service, model inference, "
        "prompt processing, or human wait is timed. These results characterize local dispatch "
        "and the chosen host policy, not production response times.",
        "",
        "The baseline model can issue all 24 inventory reads in one action. The host executes "
        "them eight at a time. If the model instead chose each group of eight separately, "
        f"the inventory baseline would use {data['results'][0]['per_wave_total_tokens']:,} tokens. "
        "Each compiled workflow uses one plan action and a final answer.",
        "",
        f"Token counts use tiktoken {env['tiktoken']} with `{env['encoding']}` on the first measured "
        "transcript. Each turn includes the whole prior history and the six discovered tool "
        "definitions. Compiled routes also include the plan schema, instructions and generated plan. "
        "Scoped total instead exposes only the relevant primitive definitions, assuming perfect routing. "
        "There is no provider framing, hidden reasoning or caching adjustment. These are exact counts "
        "for the serialized examples, not provider usage reports.",
        "",
        f"Variant order is shuffled in each block with seed {data['shuffle_seed']}. "
        "p50 is the median and p95 uses nearest rank. Timings include plan cache lookup, "
        "argument checks, execution and aggregation. First client compilation is recorded separately. "
        "A positive warm-up count primes the server plan cache.",
        "",
        "[Raw measurements and checks](measurements.json) · [Tokenized conversation inputs and outputs](transcripts.json)",
        "",
    ]
    return "\n".join(lines)


def save(directory: Path, data: dict, audit: dict):
    directory.mkdir(parents=True, exist_ok=True)
    for filename, obj in [("measurements.json", data), ("transcripts.json", audit)]:
        (directory / filename).write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (directory / "REPORT.md").write_text(report(data), encoding="utf-8")
