"""Controlled HTTP workload with independently observed MCP and provider traffic."""

import asyncio
import json
import math
import random
from collections import Counter
from contextlib import asynccontextmanager
from importlib.metadata import version
from pathlib import Path
from time import perf_counter_ns
from typing import Any

from .benchmark import _summary
from .bindings import mcp_bindings, native_bindings, with_bulk
from .bridge import connect_http, loopback
from .demo import plan_tool
from .provider import inventory_service
from .resilience import OutcomeUnknown, with_retries
from .runtime import Runtime
from .tokens import replay


SKUS = list(range(1, 32))
LOW = [5, 9, 18, 27, 31]
PROMPT = "Read SKUs 1 through 31. Return all SKUs with fewer than 5 units, in SKU order."
ROUTES = ("mcp_tools", "mcp_compiled", "mcp_plan", "native", "mcp_bulk", "native_bulk")
PLAN = {
    "steps": [{"id": "stock", "tool": "inventory_get", "each": SKUS, "args": {"sku": "$item"}}],
    "concurrency": 8,
    "output": {"source": "stock", "where": {"field": "units", "op": "lt", "value": 5},
               "select": "sku"},
}
CALLS = [{"name": "inventory_get", "arguments": {"sku": sku}} for sku in SKUS]


class _Relay:
    """A configurable wait on the MCP path, outside the shared provider."""

    def __init__(self, bridge, delay_ms):
        self.bridge = bridge
        self.tools = bridge.tools
        self.delay = delay_ms / 1000

    async def call(self, name, args):
        if self.delay:
            await asyncio.sleep(self.delay)
        return await self.bridge.call(name, args)


def _inventory_binding(service):
    async def inventory_get(sku: int) -> dict[str, Any]:
        """Read one SKU from 1 through 31. Returns an object with sku, units and notes."""
        return await service.fetch(sku)

    return inventory_get, native_bindings([inventory_get], reads={"inventory_get"})


@asynccontextmanager
async def session(delay_ms=80, relay_ms=5):
    if not math.isfinite(relay_ms) or relay_ms < 0:
        raise ValueError("relay_ms must be finite and nonnegative")
    async with inventory_service(delay_ms) as service:
        get, bindings = _inventory_binding(service)

        async def batch(args):
            ids = [record["sku"] for record in args]
            rows = await service.fetch_many(ids)
            if [r["sku"] for r in rows] != ids:
                raise ValueError("provider returned unexpected SKU order")
            return rows

        fused = {"inventory_get": with_bulk(bindings["inventory_get"], batch, limit=31)}
        macro = plan_tool(Runtime(bindings))
        bulk = plan_tool(Runtime(fused))
        bulk.__name__ = "execute_bulk_plan"
        async with loopback([get, macro, bulk]) as url, connect_http(url) as bridge:
            relay = _Relay(bridge, relay_ms)
            names = {"inventory_get"}
            adapter = mcp_bindings(relay, allowed=names, reads=names)
            programs = {"native": plan_tool(Runtime(bindings)), "native_bulk": plan_tool(Runtime(fused)),
                        "mcp_compiled": plan_tool(Runtime(adapter))}

            async def run(route, *, plan=PLAN, calls=CALLS):
                service.reset()
                start = bridge.counts.copy()
                before = perf_counter_ns()
                if route == "mcp_tools":
                    results = []
                    for i in range(0, len(calls), 8):
                        results.extend(await asyncio.gather(*(
                            relay.call(c["name"], c["arguments"]) for c in calls[i:i + 8]
                        )))
                    answer = [r["sku"] for r in results if r["units"] < 5]
                else:
                    name = "execute_bulk_plan" if route == "mcp_bulk" else "execute_plan"
                    if route in programs:
                        receipt = await programs[route](plan)
                    elif route in ("mcp_plan", "mcp_bulk"):
                        receipt = await relay.call(name, {"plan": plan})
                    else:
                        raise ValueError(f"unknown route {route}")
                    answer = receipt["value"]
                elapsed = perf_counter_ns() - before
                observed = bridge.counts - start
                expected = {"mcp_tools": 31, "mcp_compiled": 31, "mcp_plan": 1, "mcp_bulk": 1}
                if observed != Counter({"tools/call": expected.get(route, 0)}):
                    raise AssertionError(f"{route} unexpected MCP traffic: {observed}")
                if service.requests != (1 if route.endswith("_bulk") else 31):
                    raise AssertionError(f"{route} unexpected provider traffic")
                if service.counts != Counter(SKUS) or answer != LOW or service.peak > 8:
                    raise AssertionError(f"{route} incorrect reads, concurrency or answer")
                if route == "mcp_tools":
                    actions = [(c["name"], c["arguments"], r) for c, r in zip(calls, results, strict=True)]
                else:
                    if receipt["operations"] != {"inventory_get": 31}:
                        raise AssertionError("wrong logical read count")
                    actions = [(name, {"plan": plan}, receipt)]
                return {"ns": elapsed, "mcp": observed.total(), "api": service.requests,
                        "peak": service.peak, "value": answer}, actions

            yield bridge, run


async def fault_checks():
    """Recover a single HTTP 503 and stop an in-memory write after an ambiguous commit."""
    retries = []
    async with inventory_service(delay_ms=0, fail_once=5) as service:
        _, tools = _inventory_binding(service)
        tools["inventory_get"] = with_retries(
            tools["inventory_get"], on_retry=lambda name, n: retries.append([name, n])
        )
        result = await Runtime(tools).compile(PLAN).run()
        if (result.value != LOW or service.counts != Counter([*SKUS, 5])
                or retries != [["inventory_get", 2]]):
            raise AssertionError("failed read was not recovered exactly once")
        reads = {"http_requests": service.requests, "retries": retries, "answer": result.value}

    events = []

    def commit():
        events.append("committed")
        raise TimeoutError("lost acknowledgement")

    def downstream():
        events.append("dependent write")

    tools = native_bindings([commit, downstream], reads=set())
    tools["commit"] = with_retries(tools["commit"], attempts=3)
    doc = {"steps": [{"id": "a", "tool": "commit"}, {"id": "b", "tool": "downstream"}],
           "output": {"source": "b"}}
    try:
        await Runtime(tools).compile(doc).run()
    except OutcomeUnknown:
        if events != ["committed"]:
            raise AssertionError(events)
        return {"read_503": reads, "lost_ack": {"outcome": "unknown", "events": events}}
    raise AssertionError("an unverified write was treated as confirmed")


async def measure_http(runs=20, warmups=2, delay_ms=80, relay_ms=5, seed=42):
    if runs < 1 or warmups < 0:
        raise ValueError("expected positive runs and nonnegative warmups")
    samples = {key: [] for key in ROUTES}
    usage = {}
    rng = random.Random(seed)
    async with session(delay_ms, relay_ms) as (bridge, run):
        discovery = dict(bridge.counts)
        order = list(ROUTES)
        for n in range(-warmups, runs):
            rng.shuffle(order)
            for route in order:
                stats, actions = await run(route)
                if n >= 0:
                    samples[route].append(stats)
                if n == 0:
                    tools = [bridge.tools["inventory_get"]]
                    if route != "mcp_tools":
                        tools.append(bridge.tools[actions[0][0]])
                    usage[route] = replay(PROMPT, tools, [actions], LOW)
        total = dict(bridge.counts)
    rows = []
    for name, trials in samples.items():
        rows.append({"route": name, "tokens": usage[name], "mcp": trials[0]["mcp"],
                     "api": trials[0]["api"], "peak": max(t["peak"] for t in trials),
                     **_summary([t["ns"] for t in trials])})
    return {"runs": runs, "warmups": warmups, "provider_ms": delay_ms, "relay_ms": relay_ms,
            "seed": seed, "plan": PLAN, "sdk": version("mcp"), "protocol": bridge.protocol,
            "setup": discovery, "session_requests": total, "summary": rows, "samples": samples,
            "faults": await fault_checks()}


def save_http(directory: Path, data):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "http.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    lines = [
        "# Stock lookup over HTTP", "",
        f"31 reads, concurrency 8, {data['runs']} measured runs and {data['warmups']} warm-ups per "
        f"route. The inventory service waits {data['provider_ms']} ms per HTTP request. "
        f"The MCP client adds {data['relay_ms']} ms per tool invocation to simulate a relay.", "",
        "| Route | MCP calls | Provider requests | Peak provider concurrency | Replay tokens | p50 ms | p95 ms |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in data["summary"]:
        lines.append(f"| {r['route']} | {r['mcp']} | {r['api']} | {r['peak']} | "
                     f"{r['tokens']['total_tokens']:,} | {r['p50_ms']:.2f} | {r['p95_ms']:.2f} |")
    lines += [
        "", "All routes read every SKU once and returned 5, 9, 18, 27 and 31. "
        "The first four routes use single-item GETs. The final two use the provider's explicit "
        "bulk POST, which accepts the entire mapped read. The compiler only combines reads "
        "when the host registers a compatible bulk binding.", "",
        f"Python MCP SDK {data['sdk']} uses Streamable HTTP {data['protocol']}. The client, MCP "
        "server and provider share one process and event loop. Both HTTP links use real loopback "
        "TCP sockets. Configured waits are artificial. Counts exclude startup and discovery. "
        "Tokens use o200k_base replay with the relevant schemas and one grouped action plus "
        "a final response. Latency excludes model inference and token counting.", "",
        "## Fault injection", "",
        "An injected 503 on SKU 5 caused one extra read and a correct final result. "
        "A separate simulated write committed in memory and lost its acknowledgement. "
        "The runtime reported an unknown outcome, did not repeat the write and stopped its dependent step.",
        "", "[Full samples, request counts and fault results](http.json)", "",
    ]
    report = "\n".join(lines)
    (directory / "HTTP.md").write_text(report, encoding="utf-8")
    return report
