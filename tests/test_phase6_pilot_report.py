"""Local pilot reporting tests. Construct records only and never invoke a provider."""

from decimal import Decimal
import json

import pytest

from scale import phase6_live as pilot
from scale import phase6_stats as stats
from scale.provenance import fingerprint
from scripts import phase6_pilot_report as report


def capture(scripted):
    jobs = pilot.schedule()
    budget = pilot.Budget(Decimal(0) if scripted else pilot.RESERVE * 96)
    rows = []
    for i, job in enumerate(jobs):
        failed = job["arm"] == "compact_persistent" and job["block"] == 1
        turns = []
        for n in range(1 if failed else 2):
            mode = "fresh" if job["arm"].endswith("_fresh") else ("start", "delta")[n]
            t = {"ns": 100, "mode": mode}
            if scripted:
                t.update(replay_input_tokens=300, replay_wire_tokens=50 if mode == "delta" else 300,
                         replay_output_tokens=12)
            else:
                budget.reserve()
                budget.settle(pilot.Reply({}, pilot.MODEL, pilot.EFFORT, 300, 12, 20, 25, 5), t)
            turns.append(t)
        row = dict(job, ok=not failed, task_id=job["case"], session_id=i, cohort="constrained",
                   ns=1_000_000, turns=turns, retries=0, simulated=scripted,
                   model="scripted" if scripted else pilot.MODEL, error="invalid_plan" if failed else None)
        if not failed:
            row["traffic"] = {"ns": 300}
        pilot._totals(row)
        rows.append(row)
    source = {"head": "1" * 40, "private": "never-print-this-value"}
    return {"status": "complete", "cohort": "constrained", "autonomous": "not_run",
            "sizes": {k: v[0] for k, v in pilot.CASES.items()},
            "adapter_version": "test",
            "database_sha256": pilot._read(pilot.SOURCES)["database_sha256"],
            "oracle_ids": dict.fromkeys(pilot.CASES, "a" * 64),
            "schedule": jobs, "schedule_id": fingerprint(jobs), "baseline": pilot.REVISION,
            "order_seed": pilot.SEED, "simulated": scripted, "attempts": rows,
            "requested_model": pilot.MODEL, "effort": pilot.EFFORT,
            "caps": {"input": pilot.MAX_INPUT, "output": pilot.MAX_OUTPUT, "turns": 96},
            "source": source, "candidate_head": source["head"], "candidate_source_id": fingerprint(source),
            "rates_usd_per_million": {k: str(v) for k, v in pilot.RATES.items()},
            "approved_usd": str(budget.ceiling), "charged_usd": str(budget.charged),
            "reserve_usd_per_turn": str(pilot.RESERVE), "outstanding_reservation_usd": str(budget.reserved),
            "provider_turns": budget.turns, "summary": {"do_not_trust": "never-print-this-value"}}


def test_redacted_metered_totals_and_pairing_include_failed_work(monkeypatch):
    monkeypatch.setattr(stats, "DRAWS", 40)
    result = report.report(capture(False))
    assert "never-print-this" not in json.dumps(result)
    for case in pilot.CASES:
        table = result["by_case"][case]
        arm = table["arms"]["compact_persistent"]
        assert arm["correct"] == arm["failures"] == 1 and arm["turns"] == 3
        assert arm["per_correct"]["uncached_input_tokens"] == 840
        assert arm["per_correct"]["total_tokens"] == 936
        assert arm["per_correct"]["cost_usd"] == pytest.approx(3 * 0.0007095)
        assert arm["peak_input_tokens"] == 300 and arm["p50_ms"] == 1
        primary, persistent, fresh = table["pairs"]
        assert primary["reference_arm"] == "mcp" and primary["comparison"] == "primary"
        assert primary["gap_per_correct"]["uncached_input_tokens"] == 280
        assert persistent["reference_arm"] == "full_persistent" and fresh["reference_arm"] == "full_fresh"
        assert all(p["pilot"]["status"] != "pass" and p["pilot"]["pairs"] == 2 for p in table["pairs"])
    assert "exploratory" in "\n".join(report.markdown(result))


def test_zero_success_has_no_per_correct_estimate(monkeypatch):
    monkeypatch.setattr(stats, "DRAWS", 40)
    data = capture(False)
    for row in data["attempts"]:
        if row["arm"] == "compact_persistent" and row["ok"]:
            row.update(ok=False, error="wrong_answer")
    result = report.report(data)["by_case"]["card"]
    assert result["arms"]["compact_persistent"]["per_correct"]["cost_usd"] is None
    assert result["pairs"][0]["gap_per_correct"]["cost_usd"] is None


def test_rehearsal_cannot_produce_live_comparisons_or_costs(tmp_path, capsys):
    source, output = tmp_path / "scripted.json", tmp_path / "result.json"
    source.write_text(json.dumps(capture(True)), encoding="utf-8")
    argv = [str(source), "--output", str(output)]
    report.main(argv)
    text = capsys.readouterr().out
    assert "Offline replay only" in text and "never-print-this" not in text
    result = json.loads(output.read_bytes())
    assert result["mode"] == "scripted_replay" and result["model"] is None
    case = result["by_case"]["fare"]
    assert "pairs" not in case and "cost_usd" not in json.dumps(result)
    assert case["arms"]["full_persistent"]["replay_input_tokens"] == 1200
    assert case["arms"]["full_persistent"]["replay_wire_tokens"] == 700
    assert case["arms"]["full_fresh"]["replay_wire_tokens"] == 1200
    original = output.read_bytes()
    with pytest.raises(SystemExit):
        report.main(argv)
    assert output.read_bytes() == original


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(status="halted"),
    lambda d: d.update(status="started"),
    lambda d: d["attempts"].pop(),
    lambda d: d["attempts"].reverse(),
    lambda d: d["attempts"][0].update(session_id=1),
    lambda d: d["attempts"][0].update(cohort="autonomous"),
    lambda d: d["attempts"][0].update(simulated=True),
    lambda d: d["attempts"][0].update(usage_complete=False),
    lambda d: d["attempts"][0].update(cost_usd=0),
    lambda d: d["attempts"][0]["turns"][0].update(cost_usd=1),
    lambda d: d["attempts"][0]["turns"][0].update(reported_model="other"),
    lambda d: d["attempts"][0]["turns"][0].update(input_tokens=99999),
    lambda d: d.update(charged_usd="0"),
    lambda d: d.update(outstanding_reservation_usd="0.09216"),
    lambda d: d["source"].update(head="2" * 40),
])
def test_unsafe_captures_cannot_be_scored(mutate):
    data = capture(False)
    mutate(data)
    with pytest.raises((ValueError, pilot.Stop)):
        report.report(data)


@pytest.mark.parametrize("raw", ['{"a":1,"a":2}', '{"secret":NaN}', '{"status":"halted","secret":1}'])
def test_rejected_input_does_not_leak_values_or_write_a_report(tmp_path, capsys, raw):
    source, target = tmp_path / "input.json", tmp_path / "out.json"
    source.write_text(raw)
    with pytest.raises(SystemExit):
        report.main([str(source), "--output", str(target)])
    assert "secret" not in capsys.readouterr().err
    assert not target.exists()
