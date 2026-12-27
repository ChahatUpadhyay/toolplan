"""One read-only worker per taxi arm and prefix. See docs/PHASE_5_PROTOCOL.md."""

import asyncio
from collections import Counter
from contextlib import asynccontextmanager, contextmanager, ExitStack
from dataclasses import asdict, replace
from importlib import import_module
import json
from multiprocessing import get_context
import os
from pathlib import Path
import random
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
import traceback
from unittest.mock import patch

import duckdb

from toolplan import Authorization, PageLimits, ReadPolicy, Toolplan
from toolplan.tokens import replay
from .baseline import REVISION
from .bench import SIZES, WORKLOADS, workload
from .contract_cost import pinned
from .harness import ARMS as ORIGINAL, CAP, WIDTH, PARTS, Metric, Provider, Task, bindings, session
from .phase3_events import _peak_rss
from .phase3_probe import _read, SOURCES, verify_database
from .provenance import fingerprint

ARMS = ("candidate", *ORIGINAL)
CONTROL = ("fare_once", "fare_twice")
SEED = 40104
THREADS, MEMORY = 4, "448MB"


def schedule(sizes=SIZES, runs=9, *, seed=SEED):
    rng = random.Random(seed)
    rows = []
    for size in sizes:
        for shapes in (WORKLOADS, CONTROL):
            for i in range(runs):
                for shape in rng.sample(shapes, len(shapes)):
                    task = workload("full" if shape in CONTROL else shape, i)
                    if shape == "fare_twice":
                        task = replace(task, parts=task.parts + task.parts[::-1])
                    rows.append({"size": size, "shape": shape, "trial": i,
                                 "task": {**asdict(task), "parts": list(task.parts)},
                                 "order": rng.sample(ARMS, len(ARMS))})
    return rows


def install_reference(h, name, old):
    """Use archived Python runtimes under the same bounded SQL and HTTP provider."""
    api = import_module(old.__package__ + ".bindings")
    runtime = import_module(old.__package__ + ".runtime")
    source = h.source
    reads = {"read_stats"}

    async def projected(part: int, metric: Metric, threshold: int) -> dict[str, int]:
        args = [dict(part=part, metric=metric, threshold=threshold)]
        return (await asyncio.to_thread(source.fetch, args, True))[0]

    projected.__name__ = "read_stats"
    project = name == "v2_project"
    table = api.native_bindings([projected if project else source.read_stats], reads=reads)
    bulk = (lambda args: source.fetch(args, True)) if project else source.batch
    table["read_stats"] = api.with_bulk(table["read_stats"], bulk, limit=CAP)
    if name == "v3":
        alternate = api.mcp_bindings(h.client, allowed=reads, reads=reads)["read_stats"]
        policy = old.ReadPolicy(f"tlc/{source.size}", source.push,
                                lambda out: out.select == "hits" and out.where is None,
                                CAP, (("mcp", alternate),))
        h.v3 = old.Optimizer(table, policies={"read_stats": policy})
    else:
        h.v2[name] = runtime.Runtime(table)


def candidate(source, projections):
    names = {"read_stats"}
    grant = Authorization("bench", names, "trips", f"tlc/{source.size}",
                          lambda _, name, args: args["metric"] in ("fare", "distance")
                          and 1 <= args["part"] <= PARTS)
    def projected(args, output):
        reply = source.push(args, output)
        projections.append(len(args))
        return reply

    policy = ReadPolicy(f"tlc/{source.size}", projected,
                        lambda out: out.select == "hits" and out.where is None, CAP)
    app = Toolplan(authorization=grant).bind(bindings(source)["read_stats"], policy=policy)
    return app.session(names, pages=PageLimits(max_items=2 * PARTS))


def db_for(path):
    return duckdb.connect(str(path.resolve(strict=True)), read_only=True,
                          config={"threads": THREADS, "memory_limit": MEMORY})


@asynccontextmanager
async def opened(mode, path, size, old):
    with db_for(path) as db:
        start = perf_counter_ns()
        n, _ = db.execute("""SELECT count(*), sum(id + coalesce(fare, 0) + coalesce(distance, 0))
                             FROM trips WHERE id BETWEEN 1 AND ?""", [size]).fetchone()
        if n != size:
            raise ValueError("Incomplete prefix")
        warm = perf_counter_ns() - start
        projections = []
        async with session(db, size) as h, candidate(h.source, projections) as task:
            h.projections = projections
            if old is not None:
                install_reference(h, mode, old)
            catalog = task.tools() if mode == "candidate" else h.catalog(mode)
            meta = {"setup": dict(h.client.counts), "protocol": h.client.protocol,
                    "catalog": catalog, "warm_prefix_ns": warm}
            yield h, task, meta


async def trial(h, scoped, mode, task, expected, catalog):
    prompt = ("Count matching trips in each partition, preserving order and repeats. "
              f"{task.metric} >= {task.threshold}, partitions {list(task.parts)}.")
    if mode == "candidate":
        # Author the short action directly. Validation and expansion stay inside the timer.
        action = {"v": scoped.tag, "s": [[0, {"part": "$", **task.params()}, list(task.parts)]],
                  "o": [0, "hits"], "c": WIDTH}
        h.source.reset()
        h.projections.clear()
        before = h.client.counts.copy()
        start = perf_counter_ns()
        page = await scoped.run(action)
        ns = perf_counter_ns() - start
        report = scoped.last_report
        unique = len(set(task.parts))
        statements = (unique + CAP - 1) // CAP
        if (page["truncated"] or page["value"] != expected or h.client.counts != before
                or sum(h.projections) != (0 if unique == 1 else unique)
                or report.outcomes != ("completed",) or h.source.ranges != unique
                or statements != h.source.statements or statements != report.attempts):
            raise AssertionError("Wrong candidate coverage, answer or traffic")
        sample = {"ns": ns, "route": "push" if h.projections else "scalar",
                  "projection_sizes": sorted(h.projections),
                  "ranges": unique, "sql": statements, "mcp": 0,
                  "provider_result_bytes": report.returned_bytes}
        wave = [("plan", action, page)]
    else:
        calls = task.calls(mode)
        sample, results = await h.trial(mode, task, expected, calls)
        wave = [(c["name"], c["arguments"], result)
                for c, result in zip(calls, results, strict=True)]
    counts = replay(prompt, catalog, [wave], expected)
    return {**sample, "reply_bytes": len(json.dumps([r for _, _, r in wave], ensure_ascii=False,
                                                    separators=(",", ":")).encode()),
            "reply_digest": fingerprint([r for _, _, r in wave]),
            **{k: counts[k] for k in ("input_tokens", "output_tokens", "total_tokens",
                                      "model_turns", "peak_input_tokens")}}


def _worker(pipe, mode, path, size, archive, cache):
    async def serve(old):
        from toolplan import bridge
        catalog = bridge._catalog
        discovery = 0

        async def discover(client):
            nonlocal discovery
            start = perf_counter_ns()
            result = await catalog(client)
            discovery += perf_counter_ns() - start
            return result

        with patch.object(bridge, "_catalog", discover):
            await measure(old, lambda: discovery)

    async def measure(old, elapsed):
        async with opened(mode, path, size, old) as (h, scoped, setup):
            setup["discovery_ns"] = elapsed()
            engine = (scoped._app._engine if mode == "candidate" else
                      h.v3 if mode == "v3" else h.v2.get(mode))
            compile_ns = 0
            if engine is not None:
                compile_plan = engine.compile

                def timed(doc):
                    nonlocal compile_ns
                    start = perf_counter_ns()
                    result = compile_plan(doc)
                    compile_ns += perf_counter_ns() - start
                    return result

                engine.compile = timed
            pipe.send(setup)
            while (request := await asyncio.to_thread(pipe.recv)) is not None:
                current, expected = request
                compile_ns = 0
                row = await trial(h, scoped, mode, current, expected, setup["catalog"])
                route = row["route"]
                waves = ((row["mcp"] + WIDTH - 1) // WIDTH if route == "mcp"
                         else row["sql"] if mode in ("v2_tuned", "v2_project", "mcp_query") else 1)
                pipe.send(dict(row, compile_ns=compile_ns, waves=waves, retries=0))
        pipe.send({"peak_rss_bytes": _peak_rss()})

    try:
        os.environ["TIKTOKEN_CACHE_DIR"] = str(cache)
        with TemporaryDirectory() as tmp, patch("tiktoken.load.read_file", side_effect=RuntimeError):
            old = pinned(Path(tmp), archive) if mode in ("v3", "v2_tuned", "v2_project") else None
            asyncio.run(serve(old))
    except BaseException as exc:
        traceback.print_exc()
        pipe.send({"error": type(exc).__name__})
    finally:
        pipe.close()


@contextmanager
def arm(name, path, size, archive, cache):
    ctx = get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=_worker, args=(child, name, path, size, archive, cache))
    start = perf_counter_ns()
    proc.start()
    child.close()

    def receive():
        if not parent.poll(120):
            raise TimeoutError(f"Worker timeout on {name}")
        result = parent.recv()
        if "error" in result:
            raise RuntimeError(f"{name} failed with {result['error']}")
        return result

    def execute(task, answer):
        parent.send((task, answer))
        return receive()

    try:
        meta = receive()
        meta["startup_ns"] = perf_counter_ns() - start
        yield execute, meta
        parent.send(None)
        meta.update(receive())
    finally:
        parent.close()
        proc.join(8)
        if proc.is_alive():
            proc.terminate()
            proc.join()
        proc.close()


def summary(rows):
    def totals(samples):
        times = [r["ns"] for r in samples]
        return {"p50_ms": median(times) / 1e6, "max_ms": max(times) / 1e6,
                "total_ms": sum(times) / 1e6, "routes": dict(Counter(r["route"] for r in samples)),
                **{k: sum(r[k] for r in samples) for k in ("sql", "ranges", "mcp", "reply_bytes",
                    "input_tokens", "output_tokens", "total_tokens", "model_turns")}}
    return {shape: {mode: totals([r["samples"][mode] for r in rows if r["shape"] == shape])
                    for mode in ARMS} for shape in sorted({r["shape"] for r in rows})}


def capture(path, archive, cache, data, checkpoint, *, seed=SEED, before=None):
    meta = _read(SOURCES)
    if verify_database(path, meta) != meta["database_sha256"]:
        raise ValueError("Pinned TLC file digest mismatch")
    data.update(database_sha256=meta["database_sha256"], prefixes=meta["prefix_fingerprints"],
                reference=REVISION, threads=THREADS, memory_limit=MEMORY, concurrency=WIDTH,
                cap=CAP, seed=seed, schedule=schedule(seed=seed), by_size={})
    # Resolve all independently verified answers before any timed request.
    with db_for(path) as db:
        for row in data["schedule"]:
            t = row["task"]
            row["answer"] = Provider(db, row["size"]).oracle(
                Task(tuple(t["parts"]), t["metric"], t["threshold"]))
    checkpoint()
    for size in SIZES:
        results = data["by_size"][str(size)] = {"setup": {}, "observations": []}
        trials = {}
        with ExitStack() as stack:
            for mode in ARMS:
                trials[mode], results["setup"][mode] = stack.enter_context(
                    arm(mode, path, size, archive, cache))
            for i, row in enumerate(data["schedule"]):
                if row["size"] != size:
                    continue
                t = row["task"]
                task = Task(tuple(t["parts"]), t["metric"], t["threshold"])
                obs = {"schedule_index": i, "shape": row["shape"], "samples": {}}
                results["observations"].append(obs)
                for mode in row["order"]:
                    data["active"] = {"index": i, "mode": mode}
                    if before is not None:
                        before()
                    obs["samples"][mode] = trials[mode](task, row["answer"])
                checkpoint()
                if len(results["observations"]) % 9 == 0:
                    print(f"{size:,} rows: {len(results['observations'])} of 45 pairs", flush=True)
        results["summary"] = summary(results["observations"])
    del data["active"]
