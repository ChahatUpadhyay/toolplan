"""Replay the published MovieLens event windows on six local, isolated arms.

Supply an existing verified MovieLens 1M ZIP. No downloads, inference, or dataset
rows in the report. See docs/EVALUATION.md for the scope of this regression.
"""

import argparse
import asyncio
from collections import Counter
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, closing, contextmanager
from importlib import import_module
import json
import math
from multiprocessing import get_context
import os
from pathlib import Path
import platform
import random
import sqlite3
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from typing import Any
from unittest.mock import patch
from zipfile import ZipFile

from toolplan import optimizer
from toolplan.benchmark import _summary
from toolplan.bindings import native_bindings
from toolplan.bridge import connect_http, loopback
from toolplan.datasets import SOURCES
from toolplan.demo import plan_tool
from toolplan.evaluate import LIMIT, WIDTH, _oracle, _reference, _usage, document
from toolplan.runtime import Output
from toolplan.source import record_service, supports
from toolplan.tokens import ENCODING_NAME
from toolplan.trace import PILOT_SEED, PILOT_SIZE, THRESHOLD, prepare_events
from .baseline import REVISION, ROOT, checked_bytes, manifest
from .contract_cost import pinned
from .provenance import fingerprint, sha, snapshot
from .token_cache import prepare

ARMS = ("candidate", "v3", "v2_chunks", "native", "mcp_tools", "mcp_query")
WINDOWS, INPUT_SEED, ORDER_SEED = 240, 1207, 40102
MOVIELENS = SOURCES["movielens"]


def _history():
    name = "results/events.json"
    return json.loads(checked_bytes((ROOT / name).read_bytes(), manifest()["files"][name], name))


def check_replay(samples):
    """An identical host policy must reproduce *every* historical window's token count."""
    baseline = _history()["samples"]
    for mode in ARMS:
        control = {"candidate": "v3", "native": "mcp_query"}.get(mode, mode)
        if [r["total_tokens"] for r in samples[mode]] != [r["tokens"] for r in baseline[control]]:
            raise AssertionError(f"historical replay mismatch for {mode}")


def workload(dataset, path):
    if sha(dataset.read_bytes()) != MOVIELENS["sha256"]:
        raise ValueError("MovieLens 1M archive hash mismatch")
    with ZipFile(dataset) as z:
        batches, population = prepare_events(z, path, WINDOWS, INPUT_SEED, exclude_pilot=True)
    history = _history()
    if (population != history["population"] or len(batches) != WINDOWS
            or [len(b) for b in batches] != [s["rows"] for s in history["samples"]["mcp_tools"]]
            or [len(set(b)) for b in batches] != [s["rows"] for s in history["samples"]["v3"]]):
        raise ValueError("Windows differ from the verified historical trace")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        answers = [_oracle(db, ids, THRESHOLD) for ids in batches]
    return batches, answers, population


def schedule(count):
    rng = random.Random(ORDER_SEED)
    return [rng.sample(ARMS, len(ARMS)) for _ in range(count)]


def _compiler(module, source, client):
    bindings = import_module(module.__package__ + ".bindings")
    reads = {"fetch"}
    tools = bindings.native_bindings([source.fetch], reads=reads)
    tools["fetch"] = bindings.with_bulk(tools["fetch"], source.batch, limit=LIMIT)
    alt = bindings.mcp_bindings(client, allowed=reads, reads=reads)["fetch"]

    # The verified v3 package and candidate have different Output identities.
    # Cross the same typed adapter in both arms against the same provider code.
    def accepts(out):
        return supports(Output.model_validate(out.model_dump()))

    async def push(rows, out):
        return await source.push(rows, Output.model_validate(out.model_dump()))

    policy = module.ReadPolicy("events", push, accepts, LIMIT, (("mcp", alt),))
    return module.Optimizer(tools, policies={"fetch": policy}), plan_tool(module.Runtime(tools))


@asynccontextmanager
async def session(mode, path, module):
    """Keep one independent SQLite worker, HTTP client, compiler and selector per arm."""
    sql = 0

    def count_selects(statement):
        nonlocal sql
        if statement.startswith("SELECT"):
            sql += 1

    async with record_service(path, delay_ms=0, batch_limit=LIMIT) as source, AsyncExitStack() as stack:
        source._db.execute("SELECT sum(value) FROM records").fetchone()
        source._db.set_trace_callback(count_selects)

        async def query(ids: list[int], threshold: int) -> dict[str, Any]:
            """Return matching ids for value < threshold in order, retaining duplicates."""
            out = Output.model_validate(document(ids, threshold)["output"])
            keys = list(dict.fromkeys(ids))
            chunks = await asyncio.gather(*(
                source.push([{"id": i} for i in keys[s:s + LIMIT]], out)
                for s in range(0, len(keys), LIMIT)
            ))
            hits = {value for chunk in chunks for keep, value in chunk if keep}
            return {"ids": [i for i in ids if i in hits]}

        # Discover the same host-facing contracts, including for transcript-only use.
        server = plan_tool(optimizer.Runtime(native_bindings([source.fetch], reads={"fetch"})))
        url = await stack.enter_async_context(loopback([source.fetch, server, query]))
        client = await stack.enter_async_context(connect_http(url))
        engine, chunked = _compiler(module, source, client)
        meta = {"protocol": client.protocol, "discovery": dict(client.counts),
                "catalog_id": fingerprint(client.tools)}

        async def trial(ids, expected):
            nonlocal sql
            doc = document(ids, THRESHOLD)
            source.reset()
            sql = 0
            before = client.counts.copy()
            route, rows, decision = mode, None, None
            start = perf_counter_ns()
            if mode == "mcp_tools":
                answer, rows = await _reference(client, ids, THRESHOLD)
            elif mode == "mcp_query":
                answer = (await client.call("query", {"ids": ids, "threshold": THRESHOLD}))["ids"]
            elif mode == "native":
                answer = (await query(ids, THRESHOLD))["ids"]
            elif mode == "v2_chunks":
                parts = await asyncio.gather(*(
                    chunked(document(ids[i:i + LIMIT], THRESHOLD)) for i in range(0, len(ids), LIMIT)
                ))
                answer = [value for part in parts for value in part["value"]]
            else:
                result = await engine.compile(doc).run()
                answer = result.value
                decision, = result.decisions
                route = decision.route
            elapsed = perf_counter_ns() - start
            if answer != expected or any(type(key) is not int for key in answer):
                raise AssertionError("independent scalar SQLite answer mismatch")
            distinct = len(set(ids))
            count = len(ids) if mode in ("mcp_tools", "v2_chunks") else distinct
            grouped = route in ("batch", "push", "native", "mcp_query", "v2_chunks")
            attempts = math.ceil(count / LIMIT) if grouped else count
            rpc = count if route in ("mcp_tools", "mcp") else int(mode == "mcp_query")
            projected = route in ("push", "native", "mcp_query")
            if (source.rows != count or source.requests != attempts
                    or sql != attempts * (2 if projected else 1)
                    or client.counts - before != Counter({"tools/call": rpc})):
                raise AssertionError("provider, SQL or MCP traffic mismatch")
            if decision and (decision.logical, decision.dispatched, decision.calls) != (
                    len(ids), distinct, attempts):
                raise AssertionError("decision and physical dispatch disagree")
            if mode == "candidate":
                if (route != ("scalar" if distinct == 1 else "push")
                        or decision.reason != "no_profile" or result.report.attempts != attempts):
                    raise AssertionError("unexpected candidate serving route or extra dispatch")
            # The native control exposes the same dedicated interface as the MCP query.
            usage = _usage(client.tools, "mcp_query" if mode == "native" else mode, doc, answer, rows)
            return {"ns": elapsed, "route": route, "mcp": rpc, "api": attempts, "rows": count,
                    "sql": sql, "bytes": source.response_bytes, "waves": math.ceil(attempts / WIDTH),
                    **{k: usage[k] for k in ("input_tokens", "output_tokens", "total_tokens",
                                            "peak_input_tokens", "model_turns")}}

        yield trial, meta


def _peak_rss():
    """Whole worker process, including startup, HTTP stack, archive loading and replay."""
    if os.name != "nt":
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return rss if platform.system() == "Darwin" else rss * 1024

    import ctypes as c

    class Counters(c.Structure):
        _fields_ = [("size", c.c_ulong), ("faults", c.c_ulong), ("peak", c.c_size_t),
                    ("remaining", c.c_size_t * 7)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = c.c_void_p
    read = kernel.K32GetProcessMemoryInfo
    read.argtypes = [c.c_void_p, c.POINTER(Counters), c.c_ulong]
    values = Counters(c.sizeof(Counters))
    if not read(kernel.GetCurrentProcess(), c.byref(values), values.size):
        raise c.WinError(c.get_last_error())
    return values.peak


def _worker(pipe, mode, path, archive, cache):
    """One fresh interpreter per arm. Parent IPC stays outside the measured interval."""
    async def serve(module):
        async with session(mode, path, module) as (trial, meta):
            pipe.send(meta)
            while (request := await asyncio.to_thread(pipe.recv)) is not None:
                pipe.send(await trial(*request))
        pipe.send({"peak_rss_bytes": _peak_rss()})

    try:
        os.environ["TIKTOKEN_CACHE_DIR"] = str(cache)
        with TemporaryDirectory() as tmp, patch("tiktoken.load.read_file", side_effect=RuntimeError):
            module = pinned(Path(tmp), archive) if mode in ("v3", "v2_chunks") else optimizer
            asyncio.run(serve(module))
    except BaseException as exc:
        # Provider messages may contain rows. Identify only the failing stage and class.
        pipe.send({"error": type(exc).__name__})
    finally:
        pipe.close()


@contextmanager
def arm(mode, path, archive, cache):
    ctx = get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=_worker, args=(child, mode, path, archive, cache))
    start = perf_counter_ns()
    proc.start()
    child.close()

    def receive():
        if not parent.poll(90):
            raise TimeoutError(f"{mode} timed out")
        response = parent.recv()
        if "error" in response:
            raise RuntimeError(f"{mode} failed with {response['error']}")
        return response

    def trial(ids, expected):
        parent.send((ids, expected))
        return receive()

    try:
        meta = receive()
        meta["startup_ns"] = perf_counter_ns() - start
        yield trial, meta
        parent.send(None)
        meta.update(receive())
    finally:
        parent.close()
        proc.join(10)
        if proc.is_alive():
            proc.terminate()
            proc.join()
        proc.close()


def summarize(samples):
    times = [row["ns"] for row in samples]
    return {**_summary(times), "max_ms": max(times) / 1e6, "total_ms": sum(times) / 1e6,
            "routes": dict(Counter(row["route"] for row in samples)),
            "peak_input_tokens": max(row["peak_input_tokens"] for row in samples),
            **{k: sum(row[k] for row in samples) for k in (
                "api", "mcp", "rows", "sql", "bytes", "waves", "input_tokens",
                "output_tokens", "total_tokens", "model_turns")}}


def measure(data, path, archive, cache, batches, answers):
    samples = data["samples"] = {mode: [] for mode in ARMS}
    setup = data["setup"] = {}
    trials = {}
    with ExitStack() as stack:
        for mode in ARMS:
            trials[mode], setup[mode] = stack.enter_context(arm(mode, path, archive, cache))
        if len({meta["catalog_id"] for meta in setup.values()}) != 1:
            raise AssertionError("catalogs differ between arms")
        for i, (ids, expected) in enumerate(zip(batches, answers, strict=True)):
            for mode in data["schedule"][i]:
                data["active"] = {"window": i, "arm": mode}
                samples[mode].append(trials[mode](ids, expected))
        del data["active"]
    data["summary"] = {mode: summarize(rows) for mode, rows in samples.items()}
    data["vs_native"] = {
        "extra_attempt_windows": sum(c["api"] > r["api"]
                                      for c, r in zip(samples["candidate"], samples["native"], strict=True)),
        "over_110_percent_body_windows": sum(
            10 * c["bytes"] > 11 * r["bytes"]
            for c, r in zip(samples["candidate"], samples["native"], strict=True)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path(".scratch/movielens.zip"))
    parser.add_argument("--archive", type=Path, default=os.environ.get("TOOLPLAN_V3_ARCHIVE"))
    parser.add_argument("--output", type=Path, required=True, help="New file for this run")
    args = parser.parse_args()
    if args.output.exists() or not args.output.parent.is_dir():
        parser.error("Choose a new output path in an existing directory")
    cache = prepare()
    source = snapshot()
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "events.sqlite"
        batches, answers, population = workload(args.dataset, path)
        data = {
            "baseline": REVISION, "candidate_head": source["head"], "candidate_source_id": fingerprint(source),
            "platform": platform.platform(), "cpu": platform.processor(), "logical_cpus": os.cpu_count(),
            "python": source["python"], "packages": source["packages"], "sqlite": sqlite3.sqlite_version,
            "protocol_sha256": source["files"]["docs/EVALUATION.md"],
            "lock_sha256": source["files"]["requirements.lock"],
            "dataset": {k: MOVIELENS[k] for k in ("source", "sha256", "citation", "terms")},
            "windows": WINDOWS, "population": population, "excluded_seed": PILOT_SEED,
            "excluded_size": PILOT_SIZE, "seed": INPUT_SEED, "order_seed": ORDER_SEED,
            "threshold": THRESHOLD, "batch_limit": LIMIT, "concurrency": WIDTH,
            "input_digest": fingerprint(batches), "oracle_digest": fingerprint(answers),
            "ids": sum(map(len, batches)), "distinct_per_plan": sum(len(set(ids)) for ids in batches),
            "schedule": schedule(WINDOWS),
            "method": "Chronological event regression, independent processes and persistent loopback "
                      "connections per arm. SQLite worker per arm, no injected delays. Candidate uses "
                      "default serving and no calibration. Archived v3 uses its original online selector. "
                      "One session. Includes compilation, dispatch and assembly. Excludes setup, parent "
                      "IPC, token replay and oracle checks. Bytes count provider HTTP response bodies. "
                      "Waves count sequential dispatch groups at concurrency eight.",
            "tokens": f"Deterministic {ENCODING_NAME} replay using the historical catalog and host "
                      "receipts. Native and MCP query use the dedicated query contract. No inference.",
            "status": "started",
        }
        # Preserve the schedule before timing, and retain completed trials on failure.
        with args.output.open("x+", encoding="utf-8", newline="\n") as output:
            json.dump(data, output, indent=2)
            output.flush()
            try:
                measure(data, path, args.archive, cache, batches, answers)
                check_replay(data["samples"])
                if snapshot() != source:
                    raise RuntimeError("Source changed during measurement")
                data["status"] = "complete"
            except BaseException as exc:
                data["status"] = "failed"
                data["error"] = type(exc).__name__
                raise
            finally:
                output.seek(0)
                json.dump(data, output, indent=2, allow_nan=False)
                output.write("\n")
                output.truncate()


if __name__ == "__main__":
    main()
