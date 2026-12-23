"""Isolation and provenance checks. Never edit the real checkout or contact a model."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile
from types import SimpleNamespace

import pytest

from scale import baseline, bench, live, provenance


@pytest.fixture(scope="module")
def archive(tmp_path_factory):
    if os.environ.get("TOOLPLAN_V3_ARCHIVE"):
        return Path(os.environ["TOOLPLAN_V3_ARCHIVE"]).resolve(strict=True)
    dest = tmp_path_factory.mktemp("git") / "toolplan.zip"
    subprocess.run(["git", "archive", "--format=zip", f"--output={dest}", baseline.REVISION],
                   cwd=baseline.ROOT, check=True, env=dict(os.environ, GIT_NO_LAZY_FETCH="1"))
    return dest


def test_pinned_v3_runs_when_current_runtime_cannot_import(tmp_path, archive):
    # Use the candidate launcher and metrics with a deliberately broken runtime.
    (tmp_path / "scale").mkdir()
    for name in ("__init__.py", "baseline.py", "baseline_metrics.py"):
        shutil.copyfile(baseline.ROOT / "scale" / name, tmp_path / "scale" / name)
    shutil.copytree(baseline.BUNDLE, tmp_path / "evidence" / "v3")
    (tmp_path / "toolplan").mkdir()
    (tmp_path / "toolplan/__init__.py").write_text("raise RuntimeError('wrong checkout')")
    result = subprocess.check_output(
        [sys.executable, "-B", "-m", "scale.baseline", "--archive", str(archive)],
        cwd=tmp_path, text=True, env=dict(os.environ, PYTHONPATH=str(tmp_path)))
    assert baseline.REVISION in result and "Verified 23 runtime files" in result


@pytest.mark.parametrize("name", ["toolplan/runtime.py", "scale/audit.py", "requirements.lock",
                                  "scale/results/live-card.json", "results/events.json"])
def test_altered_archive_fails_before_execution(tmp_path, archive, name, monkeypatch):
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive) as original, zipfile.ZipFile(bad, "w") as out:
        out.comment = original.comment
        for info in original.infolist():
            out.writestr(info, original.read(info) + (b" " if info.filename == name else b""))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("archive executed"))
    with pytest.raises(ValueError, match="integrity mismatch"):
        baseline.verify(archive=bad)


def test_extra_file_rejected(tmp_path, archive):
    bad = tmp_path / "extra.zip"
    shutil.copyfile(archive, bad)
    with zipfile.ZipFile(bad, "a") as out:
        out.writestr("toolplan/extra.py", b"")
    with pytest.raises(ValueError, match="inventory"):
        baseline.unpack(bad, tmp_path / "tree")


def test_mirror_catches_changed_receipt(tmp_path, monkeypatch):
    for folder in ("results", "scale/results"):
        shutil.copytree(baseline.ROOT / folder, tmp_path / folder)
    monkeypatch.setattr(baseline, "ROOT", tmp_path)
    baseline.verify_mirror()
    (tmp_path / "scale/results/live-fare.json").write_text("{}")
    with pytest.raises(ValueError, match="live-fare"):
        baseline.verify_mirror()


def test_old_evidence_cannot_be_claimed_by_new_candidate(tmp_path):
    run = tmp_path / "run"
    shutil.copytree(provenance.PUBLISHED, run)
    with pytest.raises(ValueError, match="mismatch"):
        provenance.start_capture(run)
    (run / "runtime.json").unlink()
    with pytest.raises(ValueError, match="empty"):
        provenance.start_capture(run)
    fresh = tmp_path / "fresh"
    provenance.start_capture(fresh)
    shutil.copyfile(run / "bench-10m.json", fresh / "bench-10m.json")
    with pytest.raises(ValueError, match="Unbound"):
        provenance.check_capture(fresh)


def test_source_edit_or_added_module_invalidates_candidate(tmp_path, monkeypatch):
    src = tmp_path / "src"
    for name in ("toolplan/runtime.py", "scale/results/sources.json", "requirements.lock",
                 "requirements.txt", "docs/EVALUATION.md"):
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(baseline.ROOT / name, src / name)
    monkeypatch.setattr(provenance, "ROOT", src)
    run = tmp_path / "capture"
    identity = provenance.start_capture(run)
    assert provenance.check_capture(run) == identity
    module = src / "toolplan/runtime.py"
    original = module.read_bytes()
    module.write_bytes(original + b"\n")
    with pytest.raises(ValueError, match="mismatch"):
        provenance.check_capture(run)
    module.write_bytes(original)
    assert provenance.check_capture(run) == identity
    (src / "toolplan/extra.py").touch()
    with pytest.raises(ValueError, match="mismatch"):
        provenance.check_capture(run)


def test_published_paths_are_read_only():
    for folder in [provenance.PUBLISHED, provenance.PUBLISHED / "attempts",
                   baseline.ROOT / "results", baseline.BUNDLE]:
        with pytest.raises(ValueError, match="read-only"):
            provenance.candidate_dir(folder)


def test_bench_records_identity_and_refuses_overwrite(tmp_path, monkeypatch):
    from contextlib import nullcontext

    class TinyDB:
        def execute(self, sql, args):
            return SimpleNamespace(fetchone=lambda: [args[0]])

    async def fake(*args):
        return {"fixture": True}

    monkeypatch.setattr(bench, "open_db", lambda path: nullcontext(TinyDB()))
    monkeypatch.setattr(bench, "measure", fake)
    args = SimpleNamespace(out=tmp_path, db=None, runs=1, seed=0, sizes=[10_000_000])
    asyncio.run(bench.run(args))
    record = json.loads((tmp_path / "bench-10m.json").read_bytes())
    assert record["source_id"] == provenance.check_capture(tmp_path)
    with pytest.raises(FileExistsError):
        asyncio.run(bench.run(args))


def test_mixed_source_fails_before_live_cli(tmp_path, monkeypatch):
    provenance.start_capture(tmp_path)
    (tmp_path / "bench-10m.json").write_text('{"source_id":"wrong"}')
    monkeypatch.setattr(live, "workflow", lambda *a: pytest.fail("unexpected inference"))
    with pytest.raises(ValueError, match="mixed"):
        asyncio.run(live.run(SimpleNamespace(out=tmp_path, case="card")))


def test_missing_cache_count_stops_before_dispatch():
    h = SimpleNamespace(catalog=lambda arm: [])
    first = {"response": {"calls": live.CASES["card"][1].calls("v3")}, "error": None,
             "usage": {"input_tokens": 12, "output_tokens": 4}, "elapsed_ms": 1}
    record = asyncio.run(live.workflow(h, "card", "v3", [0] * 20, lambda _: first))
    assert not record["usage_complete"] and not record["correct"]
    assert record["traffic"] is None and record["error"] == "incomplete token usage"
    assert record["usage"]["input_tokens"] == 12


def test_report_rejects_missing_cache_even_if_receipt_claims_complete(tmp_path):
    from scale.report import render
    shutil.copytree(provenance.PUBLISHED, tmp_path, dirs_exist_ok=True)
    path = tmp_path / "live-card.json"
    data = json.loads(path.read_bytes())
    del data["runs"][0]["turns"][0]["usage"]["cached_input_tokens"]
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="token accounting"):
        render(tmp_path)


def test_offline_candidate_audit_recomputes_answers_without_live_files(tmp_path, monkeypatch):
    import duckdb
    from scale import audit, prepare, report

    # Shrink only the database, sizes and source metadata. Use the real client,
    # provider, selector, measurement writer, source binding and SQL checks.
    path = tmp_path / "fixture.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE trips AS SELECT i id, 1 pickup, 2 dropoff, 1 payment, "
                   "2500 fare, 500 distance FROM range(1, 101) t(i)")
        meta = {"files": [{"first_id": 1, "last_id": 100, "selected_rows": 100, "source_rows": 100}],
                "rows": 100, "summary": prepare.validate(db, 100), "prefix_fingerprints": {}}
    monkeypatch.setattr(bench, "SIZES", (100,))
    read = report.read
    monkeypatch.setattr(report, "read", lambda folder, name:
                        meta if name == "sources.json" else read(folder, name))
    args = SimpleNamespace(out=tmp_path / "run", db=path, runs=1, seed=842,
                           sizes=bench.SIZES, tools_only=True, summary_only=False)
    asyncio.run(bench.run(args))
    audit.audit(args)
    assert not list(args.out.glob("live-*.json"))
    sample = args.out / "bench-0m.json"
    data = json.loads(sample.read_bytes())
    data["observations"]["full"][0]["answer"][0] += 1
    sample.write_text(json.dumps(data))
    with pytest.raises(AssertionError):
        audit.audit(args)
