import json
import subprocess
import sys
from pathlib import Path

import pytest

from scale.baseline_metrics import _live, scorecard


ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "scale" / "results"


def test_offline_scorecard_matches_published_raw_evidence():
    # -S disables third-party packages, including MCP, DuckDB and tiktoken.
    command = [sys.executable, "-B", "-S", "-m", "scale.baseline_metrics", "--out", str(RESULTS)]
    card = json.loads(subprocess.check_output(command, cwd=ROOT))
    assert card == scorecard(RESULTS)
    live = card["live"]
    v3 = live["v3"]
    assert (v3["attempts"], v3["correct"], v3["turns"]) == (3, 3, 6)
    assert v3["input_tokens"] == 80_901 and v3["output_tokens"] == 326
    assert v3["total_tokens"] == 81_227 and v3["peak_input_tokens"] == 13_653
    assert v3["cached_input_tokens"] == 53_760 and v3["uncached_input_tokens"] == 27_141
    assert v3["uncached_input_tokens_per_correct"] == 9_047
    assert live["mcp"]["uncached_input_tokens_per_correct"] == 28_003 / 3
    assert live["mcp_query"]["failed_cases"] == ["distance"]
    assert live["mcp_query"]["total_tokens_per_correct"] == 79_277 / 2
    assert live["mcp_query"]["uncached_input_tokens_per_correct"] == 30_940 / 2

    execution = card["execution"]
    assert sum(cell["trials"] for size in execution.values()
               for shape in size.values() for cell in shape.values()) == 405
    full = execution["100m"]["full"]
    assert full["v3"]["p50_ms"] == 252.7122
    assert full["v3"]["p95_ms"] == full["v3"]["max_ms"] == 810.3263
    assert full["v3"]["mean_replay_tokens"] == full["v2_tuned"]["mean_replay_tokens"] == 1_226
    assert full["mcp"]["mean_mcp_calls"] == 20
    assert full["v3"]["mean_sql_statements"] == 3
    assert execution["100m"]["one"]["v3"]["mean_mcp_calls"] == 1 / 9


@pytest.fixture
def failure():
    block = json.loads((RESULTS / "live-distance.json").read_text(encoding="utf-8"))
    return next(r for r in block["runs"] if not r["correct"])


def test_failed_attempt_alone_has_no_per_correct_denominator(failure):
    row = _live([failure])
    assert row["total_tokens"] == 26_250
    assert row["total_tokens_per_correct"] is None
    assert row["uncached_input_tokens_per_correct"] is None


def test_missing_or_inconsistent_usage_cannot_appear_as_savings(failure):
    failure["usage_complete"] = False
    with pytest.raises(ValueError, match="Incomplete live usage"):
        _live([failure])
    failure["usage_complete"] = True
    usage = failure["turns"][0]["usage"]
    usage["output_tokens"] += 1
    with pytest.raises(ValueError, match="disagrees"):
        _live([failure])
    usage.pop("input_tokens")
    with pytest.raises(ValueError, match="turn usage"):
        _live([failure])


def test_cached_tokens_cannot_exceed_input_or_be_negative(failure):
    usage = failure["turns"][0]["usage"]
    for invalid in (usage["input_tokens"] + 1, -1, False):
        usage["cached_input_tokens"] = invalid
        with pytest.raises(ValueError, match="turn usage"):
            _live([failure])


def test_failed_turn_cannot_be_scored_as_correct(failure):
    failure.update(correct=True, error=None)
    with pytest.raises(ValueError, match="outcome"):
        _live([failure])


def test_missing_trial_rejected_even_when_summary_is_unchanged(tmp_path):
    live = RESULTS / "live-fare.json"
    (tmp_path / live.name).write_bytes(live.read_bytes())
    bench = RESULTS / "bench-10m.json"
    data = json.loads(bench.read_text(encoding="utf-8"))
    data["observations"]["full"].pop()
    (tmp_path / bench.name).write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid trials"):
        scorecard(tmp_path)
