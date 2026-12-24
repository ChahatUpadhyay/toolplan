"""Paired, held-out v3 evaluation. Nothing in this module calls a model."""

import asyncio
import json
import platform
import random
import sqlite3
from collections import Counter
from contextlib import asynccontextmanager, closing
from importlib.metadata import version
from pathlib import Path
from time import perf_counter_ns
from typing import Any

from .benchmark import _summary
from .bindings import mcp_bindings, native_bindings, with_bulk
from .bridge import connect_http, loopback
from .demo import plan_tool
from .optimizer import Optimizer, ReadPolicy
from .routing import RouteSelector
from .runtime import Output, Runtime
from .source import record_service, supports
from .tokens import replay


CASES = {"single": (1, 1), "fits": (24, 24), "wide": (96, 96), "repeated": (96, 12)}
MODES = ("mcp_tools", "v2", "v3", "mcp_query", "v2_chunks", "v3_batch", "v3_push")
LIMIT = 32
WIDTH = 8


def document(ids, threshold):
    return {"steps": [{"id": "rows", "tool": "fetch", "each": ids, "args": {"id": "$item"}}],
            "concurrency": WIDTH,
            "output": {"source": "rows", "select": "id",
                       "where": {"field": "value", "op": "lt", "value": threshold}}}


def _workload(rng, case, size, training):
    # Reserve the first fifth of the ID space for calibration only.
    cutoff = size // 5
    pool = range(1, cutoff + 1) if training else range(cutoff + 1, size + 1)
    count, distinct = CASES[case]
    ids = rng.sample(pool, distinct) * (count // distinct)
    rng.shuffle(ids)
    return ids


def _oracle(db, ids, threshold):
    # Independent scalar truth, computed outside timers. Preserve repeated positions.
    values = {key: db.execute("SELECT value FROM records WHERE id=?", (key,)).fetchone()[0]
              for key in set(ids)}
    return [key for key in ids if values[key] < threshold]


async def _reference(client, ids, threshold):
    rows = []
    for start in range(0, len(ids), WIDTH):
        rows.extend(await asyncio.gather(*(
            client.call("fetch", {"id": i}) for i in ids[start:start + WIDTH]
        )))
    return [row["id"] for row in rows if row["value"] < threshold], rows


def _usage(catalog, mode, doc, answer, rows):
    ids = doc["steps"][0]["each"]
    threshold = doc["output"]["where"]["value"]
    prompt = f"Return IDs in input order, preserving duplicates, where value < {threshold}. IDs: {ids}"
    if mode == "mcp_tools":
        tools = [catalog["fetch"]]
        actions = [("fetch", {"id": i}, row) for i, row in zip(ids, rows, strict=True)]
    elif mode == "mcp_query":
        tools = [catalog["query"]]
        actions = [("query", {"ids": ids, "threshold": threshold}, {"ids": answer})]
    else:
        tools = [catalog["fetch"], catalog["execute_plan"]]
        actions = [("execute_plan", {"plan": doc},
                    {"value": answer, "operations": {"fetch": len(ids)}})]
    return replay(prompt, tools, [actions], answer)


@asynccontextmanager
async def lookup_session(path: Path, delay_ms: float, modes=MODES):
    """Use one instrumented provider, one real MCP client and isolated compiler caches."""
    async with record_service(path, delay_ms=delay_ms, batch_limit=LIMIT) as source:
        reads = {"fetch"}
        bindings = native_bindings([source.fetch], reads=reads)
        bindings["fetch"] = with_bulk(bindings["fetch"], source.batch, limit=LIMIT)
        v2 = plan_tool(Runtime(bindings))
        chunked = plan_tool(Runtime(bindings))

        async def query(ids: list[int], threshold: int) -> dict[str, Any]:
            """Return matching ids for value < threshold in order, retaining duplicates."""
            out = Output.model_validate(document(ids, threshold)["output"])
            # Strong comparison: a dedicated MCP endpoint also coalesces keys
            # and pushes filtering down. It needs no general plan interpreter.
            keys = list(dict.fromkeys(ids))
            chunks = await asyncio.gather(*(
                source.push([{"id": i} for i in keys[s:s + LIMIT]], out)
                for s in range(0, len(keys), LIMIT)
            ))
            hits = {value for chunk in chunks for keep, value in chunk if keep}
            return {"ids": [key for key in ids if key in hits]}

        async with loopback([source.fetch, v2, query]) as url, connect_http(url) as client:
            alt = mcp_bindings(client, allowed=reads, reads=reads)["fetch"]
            policy = ReadPolicy(path.stem, source.push, supports, LIMIT, (("mcp", alt),))
            # Each timed arm gets an independent compiler cache, even the
            # forced strategy controls. Only the v3 arm uses learned costs.
            optimizers = {
                mode: Optimizer(bindings, policies={"fetch": policy},
                                selector=RouteSelector(explore=True, explore_fanout=mode == "v3_unbounded"))
                for mode in modes if mode.startswith("v3")
            }

            async def trial(mode, doc, expected, forced=None):
                ids = doc["steps"][0]["each"]
                threshold = doc["output"]["where"]["value"]
                source.reset()
                prior = client.counts.copy()
                selected, rows = mode, None
                start = perf_counter_ns()
                if mode == "mcp_tools":
                    answer, rows = await _reference(client, ids, threshold)
                elif mode == "mcp_query":
                    answer = (await client.call("query", {"ids": ids, "threshold": threshold}))["ids"]
                elif mode == "v2":
                    answer = (await v2(doc))["value"]
                elif mode == "v2_chunks":
                    # A tuned host can partition the map for the v2 compiler.
                    # It preserves ordering but does not deduplicate or change predicates.
                    parts = await asyncio.gather(*(chunked(document(ids[i:i + LIMIT], threshold))
                                                  for i in range(0, len(ids), LIMIT)))
                    answer = [value for part in parts for value in part["value"]]
                else:
                    result = await optimizers[mode].compile(doc).run(force=forced)
                    answer = result.value
                    decision, = result.decisions
                    selected = decision.route
                elapsed = perf_counter_ns() - start
                if answer != expected:
                    raise AssertionError(f"result mismatch for {mode}, strategy {selected}")
                count = len(ids) if mode in ("mcp_tools", "v2", "v2_chunks") else len(set(ids))
                batched = (selected in ("batch", "push", "mcp_query", "v2_chunks") or
                           (mode == "v2" and count <= LIMIT))
                physical = (count + LIMIT - 1) // LIMIT if batched else count
                rpc = client.counts - prior
                trips = count if selected in ("mcp", "mcp_tools") else int(mode == "mcp_query")
                if (source.rows != count or source.requests != physical
                        or rpc != Counter({"tools/call": trips})):
                    raise AssertionError(f"unexpected {mode} traffic: {rpc}, {source.rows}, {source.requests}")
                return {"ns": elapsed, "route": selected, "mcp": rpc.total(), "api": source.requests,
                        "rows": source.rows, "bytes": source.response_bytes}, rows

            yield trial, client, optimizers


async def measure_points(path: Path, threshold: int, *, runs=20, calibration=3, seed=42, delay_ms=0):
    if runs < 1 or calibration < 1:
        raise ValueError("runs and calibration must be positive")
    rng = random.Random(seed)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        size, lo, hi = db.execute("SELECT count(*),min(id),max(id) FROM records").fetchone()
        if size < 480 or lo != 1 or hi != size:
            raise ValueError("expected at least 480 records with contiguous IDs starting at 1")
        async with lookup_session(path, delay_ms) as (trial, client, optimizers):
            setup = dict(client.counts)
            training = {case: [] for case in CASES}
            for case, (_, distinct) in CASES.items():
                routes = ["scalar", "push", "mcp"] + (["batch"] if distinct > 1 else [])
                for _ in range(calibration):
                    ids = _workload(rng, case, size, True)
                    expected = _oracle(db, ids, threshold)
                    rng.shuffle(routes)
                    for route in routes:
                        stats, _ = await trial("v3", document(ids, threshold), expected, route)
                        training[case].append(stats)
            for optimizer in optimizers.values():
                optimizer.selector.freeze()
            cases = {case: {mode: [] for mode in MODES if not (
                mode == "v3_batch" and case == "single")} for case in CASES}
            tokens = {case: {} for case in CASES}
            for index in range(runs):
                tasks = list(CASES)
                rng.shuffle(tasks)
                for case in tasks:
                    ids = _workload(rng, case, size, False)
                    doc = document(ids, threshold)
                    expected = _oracle(db, ids, threshold)
                    modes = list(cases[case])
                    rng.shuffle(modes)
                    for mode in modes:
                        force = {"v3_batch": "batch", "v3_push": "push"}.get(mode)
                        stats, rows = await trial(mode, doc, expected, force)
                        cases[case][mode].append(stats)
                        if index == 0:
                            tokens[case][mode] = _usage(client.tools, mode, doc, expected, rows)
            total = dict(client.counts)
    summary = {}
    for case, modes in cases.items():
        summary[case] = {}
        for name, samples in modes.items():
            summary[case][name] = {
                **_summary([s["ns"] for s in samples]), "routes": dict(Counter(s["route"] for s in samples)),
                **{key: sum(s[key] for s in samples) / runs for key in ("rows", "mcp", "api", "bytes")},
                "tokens": tokens[case][name]["total_tokens"],
            }
    return {"runs": runs, "seed": seed, "delay_ms": delay_ms, "sdk": version("mcp"),
            "protocol": client.protocol, "setup": setup, "session_requests": total,
            "training": training, "tokens": tokens, "summary": summary, "samples": cases}


async def evaluate(root: Path, directory: Path, *, runs=25, scan_runs=8, calibration=3,
                   seed=42, delay_ms=0):
    from .datasets import prepare
    from .scans import measure_scans

    if runs < 1 or scan_runs < 1 or calibration < 1:
        raise ValueError("all run counts must be positive")
    directory.mkdir(parents=True, exist_ok=True)
    manifest = prepare(root)
    report = {"python": platform.python_version(), "os": platform.system(),
              "sqlite": sqlite3.sqlite_version, "datasets": manifest, "points": {}, "scans": {}}
    for name, meta in manifest.items():
        path = root / meta["file"]
        print(f"{name} · {meta['rows']:,} rows · calibrating and measuring lookups", flush=True)
        report["points"][name] = await measure_points(
            path, meta["threshold"], runs=runs, calibration=calibration, seed=seed, delay_ms=delay_ms
        )
        print(f"{name} · measuring whole-table scans", flush=True)
        full = await measure_scans(path, meta["threshold"], runs=scan_runs, seed=seed)
        if full["rows"] != meta["rows"] or full["total"] != meta["matching_rows"]:
            raise AssertionError("full scan differs from imported data")
        report["scans"][name] = full
    (directory / "v3.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report
