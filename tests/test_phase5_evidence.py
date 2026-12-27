"""Recheck captured Phase 5 counters, typed outcomes and transcript costs offline."""

import json
import re
from statistics import median

from scale import phase5_api as api, phase5_checkout as orders, phase5_power as power
from scale import phase5_repository as repo, phase5_taxi as taxi
from scale.baseline import ROOT, REVISION
from scale.phase5 import FIXTURES
from scale.provenance import fingerprint
from toolplan.tokens import replay


BASE = ROOT / "evidence/phase5"


def load(name):
    obs = json.loads((BASE / f"{name}.json").read_bytes())
    assert obs["status"] == "complete" and obs["fixture"] == name
    assert obs["candidate_source_id"] == fingerprint(obs["candidate_source"]) == "7752f5a04ce8ddeb05f28ddcfcc2b5c7fd776950432a62a5a6837f09d6ef8bf6"
    assert obs["candidate_source"]["head"] == "b585e12775af7750b33746d7811a31b69cd7a885"
    if name != "checkout":
        module = {"api": api, "repository": repo, "taxi": taxi, "power": power}[name]
        assert obs["planned_schedule_id"] == fingerprint(module.schedule())
    return obs["result"]


def test_attempt_one_excluded_and_revision_preserved():
    for name in FIXTURES:
        d = json.loads((BASE / "attempt-1" / f"{name}.json").read_bytes())
        assert d["status"] == "failed" and d["error"] == "RuntimeError"
        assert d["candidate_source"]["head"] == "e34dcaab4b2a35e7f88cb1ae56a790a4f083908d"
        assert d["candidate_source_id"] == fingerprint(d["candidate_source"])


def test_http_oracle_and_per_leg_bytes():
    data = load("api")
    api.check(data)
    assert len(data["samples"]) == 33
    for case in data["schedule"]:
        rows = {r["arm"]: r for r in data["samples"] if r["case"] == case["case"]}
        assert rows["direct"]["tokens"] == rows["relay"]["tokens"]
        assert rows["direct"]["provider_response_bytes"] == rows["relay"]["provider_response_bytes"]
        assert rows["scalar"]["provider_attempts"] == len(case["ids"]) + bool(case["fault"])


def test_checkout_effects_and_complete_transcripts():
    data = load("checkout")
    cases = data["cases"]
    for name, (code, outcomes, balances, ledger) in orders.CASES.items():
        row = cases[name]
        assert row["code"] == code and row["report"]["outcomes"] == outcomes
        assert row["report"]["attempts"] == len(row["calls"])
        assert row["state"]["balances"] == balances and row["state"]["ledger"] == ledger
        if code == "outcome_unknown":
            assert row["recovery"]["state"] == cases["success"]["state"]
            assert row["calls"] + row["recovery"]["calls"] == cases["success"]["calls"]
    for case in ("direct", "success"):
        r = cases[case]["replay"]
        assert replay(data["prompt"], r["tools"], r["waves"], orders.ANSWER) == r["tokens"]


def test_repository_citations_and_pages():
    data = load("repository")
    assert data["revision"] == repo.REVISION and data["archive_sha256"] == repo.ARCHIVE_SHA256
    assert data["schedule"] == repo.schedule() and sum(data["members"].values()) == 5076
    assert data["edge_cases"]["stale_handle_rejected"] and data["edge_cases"]["stale_index_rejected"]
    for symbol in repo.QUERIES:
        case = data["cases"][symbol]
        assert case["replay"] == replay(case["prompt"], data["catalog"], case["waves"], case["answer"])
        assert [ref for wave in case["waves"] for ref in wave[0][2]["value"]] == case["answer"]
        assert case["answer"] == sorted(case["answer"]) and len(case["answer"]) == case["hits"]
        assert case["hits"] == sum(case["work"]["page_rows"])
        assert max(case["work"]["page_bytes"]) <= 4096
        for arm in repo.ARMS:
            samples = case["paired_ns"][arm]
            assert len(samples) == 5 and min(samples) > 0
            assert case["median_ns"][arm] == median(samples)


def test_sqlite_answers_and_replay():
    data = load("power")
    meta = data["data"]
    assert meta["archive_sha256"] == power.SOURCE["sha256"]
    assert sum(meta["rows_by_hour"]) == meta["rows"] == 2075259
    assert sum(meta["nulls_by_hour"]) == meta["nulls"] > 0
    assert data["schedule"] == power.schedule()
    for pair, row in zip(data["schedule"], data["samples"], strict=True):
        assert row["task"] == pair["task"] and row["trial"] == pair["trial"]
        task = data["tasks"][pair["task"]]
        for arm in power.ARMS:
            obs = row[arm]
            assert obs["ns"] > 0 and obs["sql"] == int(bool(task["hours"]))
            assert obs["waves"][0][0][2]["value"] == task["answer"]
            assert obs["tokens"] == replay(task["prompt"], data["tools"][arm], obs["waves"], task["answer"])
    assert data["tasks"]["absent"]["answer"][1] is None and data["tasks"]["empty"]["answer"] == []
    for threshold in power.THRESHOLDS:
        ordered = data["tasks"][f"ordered-{threshold}"]["answer"]
        assert data["tasks"][f"repeated-{threshold}"]["answer"] == ordered + ordered[::-1]
    assert sum(data["tasks"]["ordered-0"]["answer"]) == meta["rows"] - meta["nulls"]


def check_taxi_transcript(job, arm, sample, catalog):
    # Primitive MCP returns extra aggregates. Only their digests are stored.
    t = job["task"]
    task = taxi.Task(tuple(t["parts"]), t["metric"], t["threshold"])
    prompt = ("Count matching trips in each partition, preserving order and repeats. "
              f"{task.metric} >= {task.threshold}, partitions {list(task.parts)}.")
    if arm == "candidate":
        tag = re.match(r"v=([0-9a-f]{12})\.", catalog[0]["description"])[1]
        name = "plan"
        args = {"v": tag, "s": [[0, {"part": "$", **task.params()}, list(task.parts)]],
                "o": [0, "hits"], "c": 8}
        reply = {"source": tag + ".0", "value": job["answer"], "truncated": False}
    else:
        call, = task.calls(arm)
        name, args = call["name"], call["arguments"]
        reply = {"value": job["answer"]}
        if arm != "mcp_query":
            reply["operations"] = {"read_stats": len(task.parts)}
    assert sample["reply_digest"] == fingerprint([reply])
    counts = replay(prompt, catalog, [[(name, args, reply)]], job["answer"])
    for field in ("input_tokens", "output_tokens", "total_tokens", "peak_input_tokens", "model_turns"):
        assert counts[field] == sample[field]


def test_duckdb_paired_matrix_and_independent_archived_oracle():
    data = load("taxi")
    assert data["reference"] == REVISION
    assert data["database_sha256"] == taxi._read(taxi.SOURCES)["database_sha256"]
    assert len(data["schedule"]) == 135
    assert [{k: v for k, v in row.items() if k != "answer"} for row in data["schedule"]] == taxi.schedule()
    for size in taxi.SIZES:
        history = taxi._read(f"scale/results/bench-{size // 1000000}m.json")["observations"]
        result = data["by_size"][str(size)]
        assert len(result["observations"]) == 45
        assert result["summary"] == taxi.summary(result["observations"])
        for row in result["observations"]:
            job = data["schedule"][row["schedule_index"]]
            assert job["size"] == size and job["shape"] == row["shape"]
            shape = "full" if job["shape"] in taxi.CONTROL else job["shape"]
            answer = history[shape][job["trial"]]["answer"]
            assert job["answer"] == (answer + answer[::-1] if job["shape"] == "fare_twice" else answer)
            assert list(row["samples"]) == job["order"]
            ids = job["task"]["parts"]
            for arm, sample in row["samples"].items():
                n = len(ids) if arm == "mcp" else len(set(ids))
                assert sample["ranges"] == n and sample["ns"] > 0
                assert sample["sql"] == (n if sample["route"] in ("mcp", "scalar") else (n + 7) // 8)
                assert sample["mcp"] == (n if sample["route"] == "mcp" else int(arm == "mcp_query"))
                assert sample["input_tokens"] + sample["output_tokens"] == sample["total_tokens"]
                if arm != "mcp":
                    check_taxi_transcript(job, arm, sample, result["setup"][arm]["catalog"])
            current = row["samples"]["candidate"]
            assert current["projection_sizes"] == ([] if len(ids) == 1 else [4, 8, 8])
