"""Recompute the frozen offline scorecard. No network, model or timed requests."""

import argparse
from collections import Counter, defaultdict
import gzip
import json
from math import ceil
from pathlib import Path
import re
from statistics import median
from tempfile import TemporaryDirectory

from scale import phase3_events as events, phase5_taxi as taxi, phase6 as study
from scale.phase6_stats import execution_gate
from scale.provenance import fingerprint, sha
from toolplan import FrozenProfiles

ARTIFACTS = {"schedule.json.gz", "trials.jsonl.gz", "taxi.json"}
REPLAY = ("input_tokens", "output_tokens", "total_tokens", "model_turns", "reply_bytes")
LOOKUP = ("logical", "distinct", "api", "rows", "mcp", "sql", "bytes", "waves", "retries")
TAXI = ("logical", "distinct", "ranges", "sql", "mcp", "waves", "retries")
PLANS = {"candidate", "no_reuse", "no_batch", "no_push", "no_profile", "mcp_plan"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(value):
    return type(value) is str and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def number(row, *fields):
    return all(type(row.get(k)) is int and row[k] >= 0 for k in fields)


def read(folder):
    manifest = (folder / "manifest.json").read_bytes()
    run = json.loads(manifest)
    require(run["status"] in ("complete", "failed"), "Capture has not finished")
    require(fingerprint(run["source"]) == run["source_id"]
            and run["source"]["files"] == study.identity()["files"]
            and re.fullmatch("[a-f0-9]{40}", run["source"]["head"])
            and run["v3"] == study.REVISION,
            "Source identity differs. Use the recorded candidate checkout.")
    require(run["input_seed"] == study.INPUT_SEED and run["order_seed"] == study.ORDER_SEED
            and run["concurrency"] == 8 and run["batch_limit"] == 32
            and run["duckdb_threads"] == 4 and run["sqlite_workers"] == 1
            and run["budget"] == study.BUDGET and set(run["counts"]) == set(study.BUDGET)
            and all(0 <= n <= study.BUDGET[k] for k, n in run["counts"].items()),
            "Capture settings or budget changed")
    names = set(run["artifacts"])
    require(names == {name for name in ARTIFACTS if (folder / name).is_file()},
            "Unexpected artifact inventory")
    raw = {name: (folder / name).read_bytes() for name in names}
    require({name: sha(body) for name, body in raw.items()} == run["artifacts"],
            "Artifact digest mismatch")
    if run["status"] == "complete":
        require(not run["failures"] and names == ARTIFACTS and run["counts"] == study.BUDGET
                and "active" not in run, "Incomplete capture cannot be scored")
    else:
        require(run["failures"], "Missing failure log")
    return run, sha(manifest), raw


def check_schedule(data, run, dataset):
    meta = run["dataset"]
    require(fingerprint(data) == run["schedule_id"] and meta["rows"] == events.MOVIELENS["source_rows"]
            and meta["archive_sha256"] == events.MOVIELENS["sha256"]
            and meta["rating_threshold"] == 3 and meta["event_threshold"] == events.THRESHOLD
            and meta["events_seed"] == events.INPUT_SEED
            and data["taxi"] == taxi.schedule(seed=study.ORDER_SEED), "Schedule or source mismatch")
    if dataset is not None:
        # Rebuild private inputs and both scalar oracles only from the pinned MovieLens ZIP.
        with TemporaryDirectory() as tmp:
            jobs, _, _, rebuilt = study.prepare_tasks(dataset, Path(tmp).resolve())
        require(study.public_schedule(jobs) == data["lookups"]
                and all(meta[k] == v for k, v in rebuilt.items() if not k.endswith("_db_sha256")),
                "Rebuilt schedule or SQL answers differ")
        return "rebuilt_from_zip"
    base = study.schedule(meta["rows"])
    historical = events._history()["samples"]
    for j, order in enumerate(events.schedule(events.WINDOWS)):
        base.append({"stage": "events", "shape": "chronological", "block": 0, "order": order,
                     "logical": historical["mcp_tools"][j]["rows"],
                     "distinct": historical["v3"][j]["rows"]})
    for i, (job, expected) in enumerate(zip(data["lookups"], base, strict=True)):
        if "ids" in expected:
            ids = expected.pop("ids")
            expected.update(input_id=fingerprint(ids), logical=len(ids), distinct=len(set(ids)))
        require(job["id"] == i and all(job[k] == v for k, v in expected.items())
                and digest(job["input_id"]) and digest(job["answer_id"])
                and 0 <= job["matches"] <= job["logical"], f"Invalid scheduled task {i}")
    return "captured_oracle_digests"


def check_measurement(row, replay):
    require(number(row, "ns", "compile_ns") and 0 < row["ns"] and row["compile_ns"] <= row["ns"],
            "Invalid execution or compile timing")
    require(replay == ("total_tokens" in row), "Unexpected replay stage")
    if replay:
        require(number(row, *REPLAY, "peak_input_tokens") and row["model_turns"] == 2
                and row["input_tokens"] + row["output_tokens"] == row["total_tokens"]
                and 0 < row["peak_input_tokens"] <= row["input_tokens"]
                and digest(row.get("reply_id", row.get("reply_digest"))), "Invalid replay accounting")


def check_lookup(job, row):
    arm, route = row["arm"], row["route"]
    if arm in PLANS:
        require(route in ("push", "batch", "scalar")
                and (arm != "no_push" or route != "push")
                and (arm != "no_batch" or route != "batch")
                and (arm != "no_profile" or row["reason"] != "profile")
                and (row["reason"] == "calibration") == (job["stage"] == "calibration")
                and row["reason"] not in ("research", "override"), "Unexpected serving choice")
    elif arm == "v3":
        require(route in ("push", "batch", "scalar", "mcp"), "Unexpected v3 route")
    else:
        require(route == arm, "Unexpected control route")
    logical, distinct = job["logical"], job["distinct"]
    n = logical if arm in ("v2_chunks", "mcp_tools", "no_reuse") else distinct
    batched = route in ("push", "batch", "native", "mcp_query", "v2_chunks") and arm != "no_batch"
    requests = ceil(n / 32) if batched else n
    sql = requests * (2 if route in ("push", "native", "mcp_query") else 1)
    calls = n if route in ("mcp", "mcp_tools") else int(arm in ("mcp_plan", "mcp_query"))
    expected = (logical, distinct, requests, n, calls, sql, row["bytes"], ceil(requests / 8), 0)
    require(number(row, *LOOKUP) and tuple(row[k] for k in LOOKUP) == expected,
            "Physical lookup traffic differs from scheduled work")
    check_measurement(row, job["stage"] in ("diagnostics", "events"))


def partition(schedule, records, complete):
    """A failed log can only be a prefix of the schedule. Preserve every observed row."""
    groups = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    planned = ((j, arm) for j in schedule for arm in j["order"])
    failed = []
    counts = Counter()
    for row in records:
        require(not failed, "Observed a replacement after failure")
        task = next(planned, None)
        require(task is not None, "Unscheduled observation")
        job, arm = task
        require(arm == row["arm"] and type(row["ok"]) is bool and
                all(row[k] == job[k] for k in ("stage", "shape", "id", "block")),
                "Mismatched trial identity or order")
        if row["ok"]:
            check_lookup(job, row)
        else:
            require(row.get("failure"), "Missing failed trial detail")
            failed.append(row)
        groups[row["stage"]][row["shape"]][arm].append(row)
        counts[row["stage"]] += 1
    if complete:
        require(not failed and next(planned, None) is None, "Missing or failed trial")
    return groups, counts, failed


def summarize(rows, *, analytical=False):
    """Summarize completed, checked rows. Never substitute zero for missing metering."""
    times = sorted(r["ns"] for r in rows)
    n = len(rows)
    result = {"n": n, "failures": 0, "p50_ms": median(times) / 1e6,
              "p95_ms": times[(95 * n - 1) // 100] / 1e6, "max_ms": times[-1] / 1e6,
              "total_ms": sum(times) / 1e6,
              "compile_p50_ms": median(r["compile_ns"] for r in rows) / 1e6,
              "compile_total_ms": sum(r["compile_ns"] for r in rows) / 1e6,
              "outside_compile_p50_ms": median(r["ns"] - r["compile_ns"] for r in rows) / 1e6,
              "routes": dict(Counter(r["route"] for r in rows))}
    if not analytical:
        result["reasons"] = dict(Counter(r["reason"] for r in rows))
        result["drifts"] = sum(r["drift"] for r in rows)
    keys = TAXI if analytical else LOOKUP
    if "provider_result_bytes" in rows[0]:
        keys += ("provider_result_bytes",)
    if "total_tokens" in rows[0]:
        keys += REPLAY
        result["peak_input_tokens"] = max(r["peak_input_tokens"] for r in rows)
    result.update({k: sum(r[k] for r in rows) for k in keys})
    return result


def transport(left, right, *, same_route):
    """Retain the denominator. Compare transport only with identical work and payload."""
    keys = ("reply_id", "reply_bytes", "api", "rows", "sql", "bytes", "waves",
            "retries", "logical", "distinct", "input_tokens", "output_tokens")
    if same_route:
        keys += ("route",)
    matched, rejected = [], Counter()
    for a, b in zip(left, right, strict=True):
        require(a["id"] == b["id"], "Cross-task transport comparison")
        differences = [k for k in keys if a[k] != b[k]]
        if differences:
            rejected.update(differences)
        else:
            matched.append((a["ns"], b["ns"]))
    n = len(matched)
    return {"pairs": len(left), "matched": n, "rate": n / len(left), "mismatch_counts": dict(rejected),
            "left_p50_ms": median(a for a, _ in matched) / 1e6 if n else None,
            "right_p50_ms": median(b for _, b in matched) / 1e6 if n else None,
            "paired_delta_p50_ms": median(b - a for a, b in matched) / 1e6 if n else None}


def setup(rows, *, analytical=False):
    keys = ("startup_ns", "discovery_ns") + (("warm_prefix_ns",) if analytical else (
        "registry_ns", "server_start_ns", "provider_start_ns", "warm_db_ns", "hash_db_ns"))
    require(all(number(r, *keys, "peak_rss_bytes") and r["peak_rss_bytes"] > 0
                and r["discovery_ns"] <= r["startup_ns"] for r in rows), "Invalid setup counters")
    return {"sessions": len(rows), "peak_rss_bytes": max(r["peak_rss_bytes"] for r in rows),
            **{k[:-3] + "_p50_ms": median(r[k] for r in rows) / 1e6 for k in keys}}


def lookup_setup(run):
    summaries = {}
    for stage, arms in (("calibration", study.CORE), ("critical", study.CORE),
                        ("diagnostics", study.DIAGNOSTIC), ("events", study.EVENTS)):
        sessions = run["sessions"][stage]
        require(len(sessions) == (25 if stage == "critical" else 1)
                and all(set(s) == set(arms) for s in sessions), "Wrong worker inventory")
        database = run["dataset"][("events" if stage == "events" else "ratings") + "_db_sha256"]
        threshold = events.THRESHOLD if stage == "events" else 3
        for session in sessions:
            for r in session.values():
                require(r["database_sha256"] == database and r["threshold"] == threshold
                        and r["snapshot_id"] == fingerprint([threshold, database])
                        and r["replay_tokens"] == (stage in ("events", "diagnostics"))
                        and r["discovery"].get("tools/list") == 1, "Worker snapshot or discovery differs")
        summaries[stage] = {a: setup([s[a] for s in sessions]) for a in arms}
    return summaries


def check_taxi(job, mode, row):
    parts = job["task"]["parts"]
    n = len(parts) if mode == "mcp" else len(set(parts))
    route = row["route"]
    if mode == "candidate":
        require(route == ("scalar" if n == 1 else "push")
                and row["projection_sizes"] == ([] if n == 1 else [4, 8, 8]),
                "Unexpected candidate partition coverage")
    elif mode == "v3":
        require(route in ("mcp", "push", "batch", "scalar"), "Unexpected v3 partition route")
    else:
        require(route == mode, "Unexpected partition control")
    calls = n if route == "mcp" else int(mode == "mcp_query")
    sql = n if route in ("mcp", "scalar") else ceil(n / taxi.CAP)
    waves = ceil(calls / 8) if route == "mcp" else (
        sql if mode in ("v2_tuned", "v2_project", "mcp_query") else 1)
    require(number(row, "ranges", "sql", "mcp", "waves", "retries")
            and (row["ranges"], row["sql"], row["mcp"], row["waves"], row["retries"]) ==
            (n, sql, calls, waves, 0), "Unexpected partition traffic")
    check_measurement(row, True)


def analytical(data, schedule):
    pin = taxi._read(taxi.SOURCES)
    require(data["database_sha256"] == pin["database_sha256"]
            and data["prefixes"] == pin["prefix_fingerprints"] and data["seed"] == study.ORDER_SEED
            and data["reference"] == study.REVISION and data["cap"] == taxi.CAP
            and data["threads"] == taxi.THREADS and data["memory_limit"] == taxi.MEMORY
            and data["concurrency"] == taxi.WIDTH and "active" not in data
            and set(data["by_size"]) == set(map(str, taxi.SIZES)), "Unexpected taxi configuration")
    history = {size: taxi._read(f"scale/results/bench-{size // 1000000}m.json")["observations"]
               for size in taxi.SIZES}
    for job, expected in zip(data["schedule"], schedule, strict=True):
        shape = "full" if job["shape"] in taxi.CONTROL else job["shape"]
        answer = history[job["size"]][shape][job["trial"]]["answer"]
        if job["shape"] == "fare_twice":
            answer = answer + answer[::-1]
        require(job == {**expected, "answer": answer}, "Archived taxi oracle differs")
    results = {}
    for size, rows in data["by_size"].items():
        require(set(rows["setup"]) == set(taxi.ARMS), "Missing taxi setup")
        observations = rows["observations"]
        indices = [i for i, job in enumerate(schedule) if job["size"] == int(size)]
        require([r["schedule_index"] for r in observations] == indices,
                "Duplicated, missing or reordered taxi task")
        grouped = defaultdict(lambda: defaultdict(list))
        for obs in observations:
            job = schedule[obs["schedule_index"]]
            require(obs["shape"] == job["shape"] and list(obs["samples"]) == job["order"],
                    "Taxi task or arm order mismatch")
            parts = job["task"]["parts"]
            for mode, row in obs["samples"].items():
                check_taxi(job, mode, row)
                item = {**row, "logical": len(parts), "distinct": len(set(parts))}
                grouped[job["shape"]][mode].append(item)
                block = "controlled" if job["shape"] in taxi.CONTROL else "original"
                grouped[block][mode].append(item)
        require(taxi.summary(observations) == rows["summary"], "Taxi raw and summary disagree")
        def totals(group):
            return {arm: summarize(samples, analytical=True) for arm, samples in group.items()}
        results[size] = {"original": totals(grouped.pop("original")),
                         "controlled": totals(grouped.pop("controlled")),
                         "summary": {k: totals(group) for k, group in grouped.items()},
                         "setup": {m: setup([s], analytical=True) for m, s in rows["setup"].items()}}
    return results


def lookups(run, groups):
    calibration = groups["calibration"]
    references = study.select_references([r for shape in calibration.values()
                                          for arm in shape.values() for r in arm])
    require(references == run["references"], "Changed calibration references")
    bundle = FrozenProfiles.from_dict(run["profiles"])
    require(len(bundle.profiles) == len(study.SHAPES)
            and all(len(p.costs) == 2 and all(c.samples == 10 for c in p.costs)
                    for p in bundle.profiles), "Wrong calibration sample inventory")
    for shape, rows in calibration.items():
        other = "scalar" if shape == "1" else "batch"
        require([r["route"] for r in rows["candidate"]] == ["push", other] * 10,
                "Changed calibration alternation")
    windows = groups["events"]["chronological"]
    events.check_replay(windows)
    matches = {"events": transport(windows["native"], windows["mcp_query"], same_route=False),
               "diagnostics": {shape: transport(rows["candidate"], rows["mcp_plan"], same_route=True)
                               for shape, rows in groups["diagnostics"].items()}}
    gates = {}
    for shape, rows in groups["critical"].items():
        def sessions(arm):
            blocks = [[] for _ in range(25)]
            for row in rows[arm]:
                blocks[row["block"]].append(row)
            return blocks
        gates[shape] = execution_gate(sessions("candidate"), sessions(references[shape]["arm"]))
    status = {gate["status"] for gate in gates.values()}
    decision = "fail" if "fail" in status else ("pass" if status == {"pass"} else "inconclusive")
    return {"references": references, "setup": lookup_setup(run), "matches": matches, "gates": gates,
            "execution_status": decision,
            "stages": {stage: {shape: {arm: summarize(samples) for arm, samples in rows.items()}
                               for shape, rows in table.items()} for stage, table in groups.items()}}


def score(folder, dataset=None):
    run, manifest_id, raw = read(folder)
    complete = run["status"] == "complete"
    result = {"status": run["status"], "manifest_sha256": manifest_id, "source_id": run["source_id"],
              "candidate_head": run["source"]["head"], "artifacts": run["artifacts"],
              "schedule_id": run.get("schedule_id"), "counts": run["counts"],
              "failures": run["failures"], "execution_status": "inconclusive",
              "token_status": "inconclusive", "model_time": None,
              "notes": "Offline replay only. Startup includes setup and discovery. Compilation is "
                       "inside elapsed time. Tail gates apply only to the critical lookup sessions. "
                       "Matched comparisons are native vs dedicated MCP for events and candidate vs "
                       "whole-plan MCP for diagnostics. Paired deltas are right minus left."}
    if "schedule.json.gz" not in raw:
        require(not complete and not sum(run["counts"].values()), "Schedule missing")
        return result
    schedule = json.loads(gzip.decompress(raw["schedule.json.gz"]))
    result["oracle"] = check_schedule(schedule, run, dataset)
    records = (json.loads(line) for line in gzip.decompress(raw.get("trials.jsonl.gz", b"")).splitlines())
    groups, counts, failed = partition(schedule["lookups"], records, complete)
    taxi_data = json.loads(raw.get("taxi.json", b"{}"))
    counts["taxi"] = sum(len(r["samples"]) for batch in taxi_data.get("by_size", {}).values()
                         for r in batch["observations"])
    result["observed"] = dict(counts)
    if not complete:
        require(all(r in run["failures"] for r in failed)
                and all(counts[k] <= n for k, n in run["counts"].items()), "Failure log mismatch")
        result["reserved_without_observation"] = {k: n - counts[k] for k, n in run["counts"].items()}
        return result
    require(dict(counts) == study.BUDGET, "Workflow count mismatch")
    result["taxi"] = analytical(taxi_data, schedule["taxi"])
    result.update(lookups(run, groups))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--dataset", type=Path, help="Optionally rebuild the private MovieLens oracles")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists() or not args.output.parent.is_dir():
        parser.error("Choose a new output file in an existing directory")
    result = score(args.folder, args.dataset)
    with args.output.open("x", encoding="utf8", newline="\n") as stream:
        json.dump(result, stream, allow_nan=False, indent=2)
        stream.write("\n")
    print("Offline execution gate", result["execution_status"])


if __name__ == "__main__":
    main()
