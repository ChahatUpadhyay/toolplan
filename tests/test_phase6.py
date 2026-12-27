"""Frozen schedule checks. No measured workloads."""

from collections import Counter
from pathlib import Path

import pytest

from scale import phase6 as study


def test_schedule_counts_and_disjoint_holdout():
    size = 1_000_209
    jobs = study.schedule(size)
    assert jobs == study.schedule(size)
    count = Counter()
    for task in jobs:
        stage, keys = task["stage"], task["ids"]
        n, distinct = study.SHAPES[task["shape"]]
        assert len(keys) == n and len(set(keys)) == distinct
        assert set(Counter(keys).values()) == {n // distinct}
        assert min(keys) >= 1 and max(keys) <= size
        if stage in ("calibration", "warmup"):
            assert max(keys) <= size // 5
        else:
            assert min(keys) > size // 5
        modes = study.DIAGNOSTIC if stage == "diagnostics" else study.CORE
        assert sorted(task["order"]) == sorted(modes)
        count[stage] += len(modes)
    assert dict(count) == {k: study.BUDGET[k] for k in count}
    assert sum(study.BUDGET.values()) == 33190
    for session in range(25):
        subset = [j for j in jobs if j["block"] == session and j["stage"] in ("warmup", "critical")]
        assert [j["stage"] for j in subset] == ["warmup"] * 7 + ["critical"] * 280


def test_answers_kept_private_and_calibration_tie_break():
    jobs = study.schedule(2000, sessions=1, repetitions=1, calibration=1, diagnostics=1)
    data = study.public_schedule([dict(j, answer=[456]) for j in jobs])
    assert all("ids" not in r and "answer" not in r and r["matches"] == 1 for r in data)
    observations = [{"arm": arm, "ns": 10, "shape": shape} for arm in study.CORE for shape in study.SHAPES]
    assert all(c["arm"] == "native" for c in study.select_references(observations).values())
    for row in observations:
        if row["arm"] == "v2_chunks" and row["shape"] == "31":
            row["ns"] = 9
    assert study.select_references(observations)["31"]["arm"] == "v2_chunks"


def test_existing_folder_cannot_be_reused(tmp_path):
    with pytest.raises(FileExistsError):
        study.run(tmp_path, Path("missing"), Path("missing"))
