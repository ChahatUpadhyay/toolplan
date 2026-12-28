"""Recompute the complete published Phase 6 study from the public capture."""

import gzip
import json

from scale.baseline import ROOT
from scale.provenance import fingerprint, sha
from scripts import phase6_score as scoring, phase6_pilot_report as pilot


BASE = ROOT / "evidence/phase6"
FROZEN = "6259412346b611fd72aa05fa3f990b7bf7b54e80"


def test_paired_evidence_including_all_sessions_and_bootstrap():
    folder = BASE / "study"
    raw = (folder / "manifest.json").read_bytes()
    doc = json.loads(raw)
    saved = json.loads((BASE / "scorecard.json").read_bytes())
    assert sha(raw) == saved["manifest_sha256"] == "10bc12f0834a9920d2e1430dced13e7a579dca3f0bbcee6815c4bdce98298ac3"
    assert doc["source"]["head"] == saved["candidate_head"] == FROZEN
    assert fingerprint(doc["source"]) == doc["source_id"] == saved["source_id"]
    assert saved["artifacts"] == doc["artifacts"] == {
        name: sha((folder / name).read_bytes()) for name in scoring.ARTIFACTS}
    assert doc["status"] == saved["status"] == "complete"
    assert not doc["failures"] and not saved["failures"] and "active" not in doc
    assert doc["counts"] == saved["counts"] == saved["observed"] == scoring.study.BUDGET
    assert sum(doc["counts"].values()) == 33190 and doc["elapsed_s"] < 14400
    jobs = json.loads(gzip.decompress((folder / "schedule.json.gz").read_bytes()))
    assert scoring.check_schedule(jobs, doc, None) == "captured_oracle_digests"
    assert saved["schedule_id"] == doc["schedule_id"] and saved["oracle"] == "rebuilt_from_zip"
    with gzip.open(folder / "trials.jsonl.gz") as log:
        groups, counts, failed = scoring.partition(jobs["lookups"], map(json.loads, log), True)
    assert not failed and sum(counts.values()) == 32380
    for name, value in scoring.lookups(doc, groups).items():
        assert saved[name] == value
    assert saved["execution_status"] == "fail" and saved["token_status"] == "inconclusive"
    assert saved["model_time"] is None
    assert all(g["status"] == "fail" and g["pairs"] == 1000 and g["extra_attempts"] == 0
               for g in saved["gates"].values())
    assert saved["gates"]["1"]["excess_bytes"] == 1000
    assert sum(c["matched"] for c in saved["matches"]["diagnostics"].values()) == 210
    assert saved["matches"]["events"]["matched"] == 240
    taxi = json.loads((folder / "taxi.json").read_bytes())
    assert scoring.analytical(taxi, jobs["taxi"]) == saved["taxi"]
    for arm, tokens in (("candidate", 77509), ("mcp", 171943), ("mcp_query", 60661)):
        assert sum(size["original"][arm]["total_tokens"] for size in saved["taxi"].values()) == tokens


def test_scripted_capture_is_separate_from_observed_usage():
    raw = (BASE / "rehearsal.json").read_bytes()
    data = json.loads(raw)
    saved = json.loads((BASE / "rehearsal-report.json").read_bytes())
    assert sha(raw) == saved.pop("capture_sha256") == "7965edd95858f5cec7afb07d99ba9ea207230631936e108af26fbd8b79d13a30"
    assert saved == pilot.report(data)
    assert data["simulated"] and data["candidate_head"] == FROZEN
    assert data["sizes"] == {"fare": 100, "distance": 500, "card": 1000}
    assert data["provider_turns"] == 0 and data["charged_usd"] == "0"
    assert len(data["attempts"]) == 48 and all(r["ok"] for r in data["attempts"])
    assert data["summary"] == pilot.pilot.summary(data["attempts"], True)
    for arm, tokens in (("compact_persistent", 6502), ("mcp", 8866), ("full_persistent", 12880)):
        assert sum(c["arms"][arm]["replay_input_tokens"] for c in saved["by_case"].values()) == tokens
