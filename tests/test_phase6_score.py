"""Small invented captures only. No real benchmark or dataset is read here."""

import gzip
import json
import sys

import pytest

from scripts import phase6_score as score
from scale.provenance import fingerprint, sha


def lookup(name="candidate", **update):
    row = dict(id=0, stage="diagnostics", block=0, arm=name, shape="33", route="push",
               reason="profile", drift=False, ok=True, mcp=int(name == "mcp_plan"), api=2,
               rows=33, bytes=101, waves=1, retries=0, sql=4, logical=33, distinct=33,
               ns=2_000_000, compile_ns=200_000, input_tokens=60, output_tokens=20,
               total_tokens=80, model_turns=2, peak_input_tokens=50,
               reply_bytes=99, reply_id="1" * 64)
    return {**row, **update}


def scheduled():
    return [{"id": 0, "stage": "diagnostics", "block": 0, "shape": "33",
             "logical": 33, "distinct": 33, "order": ["candidate", "mcp_plan"]}]


def test_boundaries_and_transport_denominator():
    a, b = lookup(), lookup("mcp_plan", ns=3_000_000)
    grouped, counts, failures = score.partition(scheduled(), [a, b], True)
    assert grouped["diagnostics"]["33"]["candidate"] == [a] and not failures
    assert counts == {"diagnostics": 2}
    report = score.summarize([a, b])
    assert report["p50_ms"] == 2.5 and report["p95_ms"] == report["max_ms"] == 3
    assert report["outside_compile_p50_ms"] == 2.3 and report["compile_p50_ms"] == 0.2
    assert report["total_tokens"] == 160 and report["peak_input_tokens"] == 50
    assert report["bytes"] == 202 and report["mcp"] == 1 and report["retries"] == 0
    mismatch = dict(b, reply_id="2" * 64)
    match = score.transport([a, a], [b, mismatch], same_route=True)
    assert (match["pairs"], match["matched"], match["rate"]) == (2, 1, 0.5)
    assert match["paired_delta_p50_ms"] == 1 and match["mismatch_counts"] == {"reply_id": 1}
    assert score.transport([a], [mismatch], same_route=True)["left_p50_ms"] is None
    native, query = dict(a, route="native"), dict(b, route="mcp_query")
    assert score.transport([native], [query], same_route=False)["rate"] == 1
    assert score.transport([a], [dict(b, route="batch")], same_route=True)["rate"] == 0


@pytest.mark.parametrize("change", [
    {"api": 1}, {"mcp": 1}, {"waves": 2}, {"sql": 3}, {"retries": 1}, {"logical": 31},
    {"distinct": 1}, {"id": 1}, {"block": 1}, {"arm": "mcp_plan"},
    {"total_tokens": 1}, {"compile_ns": 2_000_001}, {"reason": "calibration"},
])
def test_wrong_job_or_physical_work_rejected(change):
    with pytest.raises(ValueError):
        score.partition(scheduled(), [lookup(**change), lookup("mcp_plan")], True)


def test_failed_prefix_never_replaced_or_completed():
    fail = lookup(ok=False, failure="TimeoutError")
    _, counts, failed = score.partition(scheduled(), [fail], False)
    assert failed == [fail] and counts == {"diagnostics": 1}
    for rows in ([lookup()], [fail, lookup("mcp_plan")], [lookup(), lookup("mcp_plan"), lookup()]):
        with pytest.raises(ValueError):
            score.partition(scheduled(), rows, True)


def test_aggregate_setup_reports_max_resident_memory():
    row = {"startup_ns": 8_000_000, "discovery_ns": 1_000_000,
           "warm_prefix_ns": 500_000, "peak_rss_bytes": 700}
    data = score.setup([row, dict(row, peak_rss_bytes=900)], analytical=True)
    assert data == {"sessions": 2, "peak_rss_bytes": 900, "startup_p50_ms": 8,
                    "discovery_p50_ms": 1, "warm_prefix_p50_ms": 0.5}
    with pytest.raises(ValueError):
        score.setup([dict(row, discovery_ns=9_000_000)], analytical=True)


def test_calibration_lock_and_independent_session_order(monkeypatch):
    monkeypatch.setattr(score.study, "SHAPES", {"33": (33, 33)})
    monkeypatch.setattr(score, "lookup_setup", lambda run: {})
    monkeypatch.setattr(score.events, "check_replay", lambda windows: None)
    candidate = [lookup(block=i, id=i * 40 + j) for i in range(25) for j in range(40)]
    groups = {
        "calibration": {"33": {
            "candidate": [lookup(route=route) for route in ("push", "batch") * 10],
            "native": [lookup("native")] * 20, "v2_chunks": [lookup("v2_chunks")] * 20}},
        "critical": {"33": {"candidate": candidate,
                             "native": [dict(row, arm="native") for row in candidate]}},
        "events": {"chronological": {"native": [lookup("native", route="native")],
                                     "mcp_query": [lookup("mcp_query", route="mcp_query")]}},
        "diagnostics": {"33": {"candidate": [lookup()], "mcp_plan": [lookup("mcp_plan")]}},
    }
    costs = [{"route": route, "samples": 10, "attempts": 2, "elapsed_ms": 1.0,
              "returned_bytes": 100} for route in ("batch", "push")]
    run = {"references": {"33": {"arm": "native", "median_ns": {
               "native": 2_000_000, "v2_chunks": 2_000_000}}},
           "profiles": {"version": "1", "created": 1.0, "expires": 2.0,
                        "profiles": [{"key": "a" * 64, "costs": costs}]}}

    def fake_gate(a, b):
        for i, (left, right) in enumerate(zip(a, b, strict=True)):
            for arm in (left, right):
                assert [r["id"] for r in arm] == list(range(40 * i, 40 * (i + 1)))
        return {"status": "inconclusive"}

    monkeypatch.setattr(score, "execution_gate", fake_gate)
    result = score.lookups(run, groups)
    assert result["execution_status"] == "inconclusive"
    assert result["stages"]["critical"]["33"]["native"]["n"] == 1000
    assert result["matches"]["events"]["rate"] == 1
    assert result["matches"]["diagnostics"]["33"]["rate"] == 1
    run["references"]["33"]["arm"] = "v2_chunks"
    with pytest.raises(ValueError, match="calibration references"):
        score.lookups(run, groups)


def test_synthetic_taxi_rebuild_and_archived_answer_check(monkeypatch):
    module = score.taxi
    monkeypatch.setattr(module, "SIZES", (80,))
    monkeypatch.setattr(module, "ARMS", ("candidate",))
    original = list(range(20))
    def reference(name):
        if name == module.SOURCES:
            return {"database_sha256": "f" * 64, "prefix_fingerprints": {"80": 5}}
        return {"observations": {"full": [{"answer": original}]}}

    monkeypatch.setattr(module, "_read", reference)
    parts = list(range(1, 21))
    scheduled = [{"task": {"parts": parts}, "trial": 0,
                  "order": ["candidate"], "shape": "full", "size": 80},
                 {"task": {"parts": parts + parts[::-1]}, "trial": 0,
                  "order": ["candidate"], "shape": "fare_twice", "size": 80}]
    setup = {"startup_ns": 90000, "discovery_ns": 500, "peak_rss_bytes": 30, "warm_prefix_ns": 100}
    rows = [{"schedule_index": i, "shape": job["shape"],
             "samples": {"candidate": lookup(sql=3, ranges=20, projection_sizes=[4, 8, 8])}}
            for i, job in enumerate(scheduled)]
    obs = {"setup": {"candidate": setup}, "observations": rows, "summary": module.summary(rows)}
    data = {"database_sha256": "f" * 64, "prefixes": {"80": 5}, "seed": score.study.ORDER_SEED,
            "reference": score.study.REVISION, "cap": module.CAP,
            "threads": module.THREADS, "memory_limit": module.MEMORY, "concurrency": module.WIDTH,
            "by_size": {"80": obs}, "schedule": [dict(scheduled[0], answer=original),
                                                dict(scheduled[1], answer=original + original[::-1])]}
    result = score.analytical(data, scheduled)
    arm = result["80"]["controlled"]["candidate"]
    assert arm["logical"] == 40 and arm["distinct"] == 20 and arm["sql"] == 3
    data["schedule"][1]["answer"] = original * 2
    with pytest.raises(ValueError, match="oracle"):
        score.analytical(data, scheduled)


def test_cli_preserves_failures_and_refuses_mixed_data(monkeypatch, tmp_path):
    source = {"head": "a" * 40, "files": {"toolplan/sdk.py": "0" * 64}}
    monkeypatch.setattr(score.study, "identity", lambda: source)
    manifest = {"source": source, "source_id": fingerprint(source), "v3": score.study.REVISION,
                "input_seed": score.study.INPUT_SEED, "order_seed": score.study.ORDER_SEED,
                "concurrency": 8, "batch_limit": 32, "duckdb_threads": 4, "sqlite_workers": 1,
                "status": "failed", "failures": [{"failure": "TimeoutError"}], "artifacts": {},
                "budget": score.study.BUDGET, "counts": dict.fromkeys(score.study.BUDGET, 0)}
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    output = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", ["phase6_score", str(tmp_path), "--output", str(output)])
    score.main()
    report = json.loads(output.read_bytes())
    assert report["failures"] == manifest["failures"] and "gates" not in report
    assert report["execution_status"] == report["token_status"] == "inconclusive"
    with pytest.raises(SystemExit):
        score.main()
    raw = gzip.compress(b"[]")
    (tmp_path / "schedule.json.gz").write_bytes(raw)
    manifest["artifacts"] = {"schedule.json.gz": sha(b"changed")}
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="Artifact digest"):
        score.score(tmp_path)
    manifest.update(artifacts={"schedule.json.gz": sha(raw)}, source_id="1" * 64)
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="Source identity"):
        score.score(tmp_path)
