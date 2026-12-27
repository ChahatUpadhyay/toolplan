"""Frozen Phase 6 offline evaluation. No model endpoint or credentials are used here."""

import argparse
import asyncio
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
import gzip
from importlib.metadata import version
import json
import multiprocessing
import os
from pathlib import Path
import platform
import random
import sqlite3
from statistics import median
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter_ns
from unittest.mock import patch
from zipfile import ZipFile

from .baseline import ROOT, REVISION
from .provenance import fingerprint, sha, snapshot
from .token_cache import prepare

CORE = ("candidate", "v3", "v2_chunks", "native")
DIAGNOSTIC = ("candidate", "no_reuse", "no_batch", "no_push", "no_profile",
              "mcp_tools", "mcp_plan", "mcp_query")
EVENTS = (*CORE, "mcp_tools", "mcp_query")
SHAPES = {str(n): (n, n) for n in (1, 31, 32, 33, 96, 256)} | {"96x12": (96, 12)}
INPUT_SEED, ORDER_SEED = 40101, 40102
BUDGET = {"calibration": 560, "warmup": 700, "critical": 28000,
          "diagnostics": 1680, "events": 1440, "taxi": 810}
HOURS = 4
PROTOCOL = ROOT / "docs/PHASE_6_PROTOCOL.md"


def write(path, value):
    tmp = path.with_suffix(".partial")
    tmp.write_text(json.dumps(value, allow_nan=False, separators=(",", ":")) + "\n",
                   encoding="utf8", newline="\n")
    tmp.replace(path)


def schedule(size, *, sessions=25, repetitions=40, calibration=20, diagnostics=30):
    """V3 sampling rule. Draw every warmup before the first held-out identifier."""
    rng, order = random.Random(INPUT_SEED), random.Random(ORDER_SEED)
    cutoff = size // 5
    pool = (range(cutoff + 1, size + 1), range(1, cutoff + 1))

    def task(stage, block, shape, arms):
        n, distinct = SHAPES[shape]
        ids = rng.sample(pool[stage in ("calibration", "warmup")], distinct) * (n // distinct)
        rng.shuffle(ids)
        return {"stage": stage, "block": block, "shape": shape, "ids": ids,
                "order": order.sample(arms, len(arms))}

    rows = [task("calibration", 0, shape, CORE) for shape in SHAPES for _ in range(calibration)]
    warm = [[task("warmup", i, shape, CORE) for shape in SHAPES] for i in range(sessions)]
    for i, primers in enumerate(warm):
        rows.extend(primers)
        rows.extend(task("critical", i, shape, CORE) for shape in SHAPES for _ in range(repetitions))
    rows.extend(task("diagnostics", 0, shape, DIAGNOSTIC)
                for shape in SHAPES for _ in range(diagnostics))
    return rows


def prepare_tasks(dataset, root):
    from toolplan.datasets import _build, _movielens, _sha256, SOURCES
    from toolplan.evaluate import _oracle
    from . import phase3_events as events

    source = SOURCES["movielens"]
    if _sha256(dataset) != source["sha256"]:
        raise ValueError("MovieLens archive differs from the frozen input")
    path, history = root / "ratings.sqlite", root / "events.sqlite"
    with ZipFile(dataset) as archive:
        size, hits = _build(path, _movielens(archive), 3)
    if size != source["source_rows"]:
        raise ValueError("Incomplete MovieLens snapshot")
    jobs = schedule(size)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        for row in jobs:
            row["answer"] = _oracle(db, row["ids"], 3)
    batches, answers, population = events.workload(dataset, history)
    for ids, answer, order in zip(batches, answers, events.schedule(len(batches)), strict=True):
        jobs.append({"stage": "events", "shape": "chronological", "block": 0,
                     "order": order, "ids": ids, "answer": answer})
    return jobs, path, history, {
        "rows": size, "hits": hits, "archive_sha256": source["sha256"],
        "ratings_db_sha256": _sha256(path), "events_db_sha256": _sha256(history),
        "event_population": population, "events_seed": events.INPUT_SEED,
        "rating_threshold": 3, "event_threshold": events.THRESHOLD,
        "logical_input_digest": fingerprint([job["ids"] for job in jobs]),
        "oracle_digest": fingerprint([job["answer"] for job in jobs])}


def public_schedule(jobs):
    """Keep the order and committed input/answer digests. Rebuild private rows from the ZIP."""
    return [{k: job[k] for k in ("stage", "shape", "block", "order")} | {
        "id": i, "input_id": fingerprint(job["ids"]), "answer_id": fingerprint(job["answer"]),
        "logical": len(job["ids"]), "distinct": len(set(job["ids"])), "matches": len(job["answer"])}
        for i, job in enumerate(jobs)]


def _worker(pipe, name, path, archive, cache, stage, profiles):
    async def serve(old):
        from .phase6_worker import session
        from .phase3_events import _peak_rss
        calibrating = stage == "calibration" and name == "candidate"
        async with session(name, path, old, profiles=profiles, calibration=calibrating,
                           threshold=1990 if stage == "events" else 3,
                           replay_tokens=stage in ("diagnostics", "events")) as (trial, meta, freeze):
            pipe.send(meta)
            while (request := await asyncio.to_thread(pipe.recv)) is not None:
                try:
                    row = await trial(*request)
                    pipe.send({**row, "ok": True})
                except Exception as exc:
                    pipe.send({**getattr(exc, "sample", {}), "ok": False, "failure": type(exc).__name__})
            bundle = freeze() if calibrating else None
        pipe.send({"peak_rss_bytes": _peak_rss(), "bundle": bundle})

    try:
        os.environ["TIKTOKEN_CACHE_DIR"] = str(cache)
        from .contract_cost import pinned
        with TemporaryDirectory() as tmp, patch("tiktoken.load.read_file", side_effect=RuntimeError):
            old = pinned(Path(tmp), archive) if name in ("v2_chunks", "v3") else None
            asyncio.run(serve(old))
    except BaseException as exc:
        # No movie titles, source values or local paths in persisted errors.
        pipe.send({"worker_error": type(exc).__name__})
        raise
    finally:
        pipe.close()


@contextmanager
def arm(name, path, archive, cache, stage, profiles):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=_worker, args=(child, name, path, archive, cache, stage, profiles))
    start = perf_counter_ns()
    proc.start()
    child.close()

    def receive():
        if not parent.poll(90):
            raise TimeoutError(f"{name} exceeded 90 seconds")
        data = parent.recv()
        if "worker_error" in data:
            raise RuntimeError(f"{name} worker failed with {data['worker_error']}")
        return data

    def execute(job):
        parent.send((job["ids"], job["answer"]))
        return receive()

    try:
        setup = receive()
        setup["startup_ns"] = perf_counter_ns() - start
        yield execute, setup
        parent.send(None)
        setup.update(receive())
    finally:
        parent.close()
        proc.join(8)
        if proc.is_alive():
            proc.terminate()
            proc.join()
        proc.close()


def select_references(rows):
    choices = {}
    for shape in SHAPES:
        times = {mode: median(r["ns"] for r in rows if r["shape"] == shape and r["arm"] == mode)
                 for mode in ("native", "v2_chunks")}
        choices[shape] = {"arm": min(times, key=times.get), "median_ns": times}
    return choices


def evaluate(jobs, database, history, archive, cache, data, out, reserve):
    from itertools import groupby
    profiles = None
    calibration = []

    def group(item):
        job = item[1]
        return ("critical" if job["stage"] == "warmup" else job["stage"], job["block"])

    with gzip.open(out / "trials.jsonl.gz", "xt", encoding="utf8", newline="\n") as log:
        for (stage, block), tasks in groupby(enumerate(jobs), group):
            setups = data["sessions"].setdefault(stage, [])
            meta = {}
            setups.append(meta)
            modes = {"diagnostics": DIAGNOSTIC, "events": EVENTS}.get(stage, CORE)
            path = history if stage == "events" else database
            with ExitStack() as stack:
                trials = {}
                for mode in modes:
                    frozen = profiles if stage in ("critical", "diagnostics") and mode in (
                        "candidate", "no_reuse", "no_batch", "no_push", "mcp_plan") else None
                    trials[mode], meta[mode] = stack.enter_context(
                        arm(mode, path, archive, cache, stage, frozen))
                for i, task in tasks:
                    for mode in task["order"]:
                        reserve(task["stage"], i, mode)
                        row = {"id": i, "shape": task["shape"], "stage": task["stage"],
                               "block": block, "arm": mode}
                        try:
                            row.update(trials[mode](task))
                        except Exception as exc:
                            row.update(ok=False, failure=type(exc).__name__)
                        log.write(json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n")
                        if not row["ok"]:
                            data["failures"].append(row)
                            raise RuntimeError(f"Stopped after failed task {i} on {mode}: {row['failure']}")
                        if stage == "calibration":
                            calibration.append(row)
                    if i % 100 == 0:
                        log.flush()
            if stage == "calibration":
                profiles = meta["candidate"].pop("bundle")
                if not profiles:
                    raise ValueError("Missing candidate calibration")
                data["references"] = select_references(calibration)
                data["profiles"] = profiles
            log.flush()
            write(out / "manifest.json", data)
            print(f"{stage} session {block + 1} complete, {sum(data['counts'].values()):,} workflows",
                  flush=True)


def identity():
    source = snapshot()
    source["files"]["docs/PHASE_6_PROTOCOL.md"] = sha(PROTOCOL.read_bytes())
    return source


def run(out, dataset, taxi, archive=None):
    from . import phase5_taxi
    from .phase3_probe import SOURCES, _read
    from .prepare import digest
    from .contract_cost import pinned

    if out.exists():
        raise FileExistsError("Choose a fresh directory")
    start = monotonic()
    source = identity()
    if source["head"] is None:
        raise RuntimeError("A Git checkout is required")
    cache = prepare()
    data = {"source": source, "source_id": fingerprint(source), "v3": REVISION,
            "utc": datetime.now(timezone.utc).isoformat(), "host": platform.platform(),
            "cpu": platform.processor(), "logical_cpus": os.cpu_count(),
            "sqlite": sqlite3.sqlite_version, "httpx2": version("httpx2"),
            "concurrency": 8, "batch_limit": 32, "sqlite_workers": 1, "duckdb_threads": 4,
            "input_seed": INPUT_SEED, "order_seed": ORDER_SEED, "budget": BUDGET,
            "counts": dict.fromkeys(BUDGET, 0), "sessions": {}, "failures": [], "status": "preparing"}
    out.mkdir(parents=True, exist_ok=False)
    manifest = out / "manifest.json"
    write(manifest, data)

    def reserve(stage, index, mode):
        if monotonic() - start >= HOURS * 3600 or data["counts"][stage] >= BUDGET[stage]:
            raise RuntimeError("Study budget exhausted")
        data["counts"][stage] += 1
        data["active"] = [stage, index, mode]

    try:
        with TemporaryDirectory(prefix="toolplan-p6-") as tmp:
            root = Path(tmp).resolve()
            pinned(root, archive)
            if digest(taxi) != _read(SOURCES)["database_sha256"]:
                raise ValueError("Taxi snapshot differs from Phase 5")
            jobs, database, history, data["dataset"] = prepare_tasks(dataset, root)
            schedule_doc = {"lookups": public_schedule(jobs),
                            "taxi": phase5_taxi.schedule(seed=ORDER_SEED)}
            data["schedule_id"] = fingerprint(schedule_doc)
            with gzip.open(out / "schedule.json.gz", "xt", encoding="utf8") as stream:
                json.dump(schedule_doc, stream, separators=(",", ":"))
            data["status"] = "running"
            write(manifest, data)
            evaluate(jobs, database, history, archive, cache, data, out, reserve)
            taxi_data = {}
            save_taxi = lambda: write(out / "taxi.json", taxi_data)
            try:
                def before():
                    active = taxi_data["active"]
                    reserve("taxi", active["index"], active["mode"])
                phase5_taxi.capture(taxi, archive, cache, taxi_data, save_taxi,
                                    seed=ORDER_SEED, before=before)
            finally:
                save_taxi()
            if identity() != source or data["counts"] != BUDGET:
                raise ValueError("Source changed or incomplete budget")
            data.pop("active", None)
            data["status"] = "complete"
    except BaseException as exc:
        data.update(status="failed", error=type(exc).__name__)
        if not data["failures"]:
            data["failures"].append({"active": data.get("active"), "failure": type(exc).__name__})
        raise
    finally:
        data["elapsed_s"] = monotonic() - start
        data["artifacts"] = {f.name: sha(f.read_bytes()) for f in out.iterdir()
                             if f != manifest and f.is_file()}
        write(manifest, data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--dataset", required=True, type=Path, help="MovieLens 1M ZIP")
    parser.add_argument("--taxi", required=True, type=Path, help="Verified 100M database")
    parser.add_argument("--archive", type=Path, default=os.environ.get("TOOLPLAN_V3_ARCHIVE"))
    args = parser.parse_args()
    run(args.output, args.dataset.resolve(), args.taxi.resolve(), args.archive)


if __name__ == "__main__":
    main()
