"""Verify the scripted model session capture without credentials or live calls."""

import json
import sys

import pytest
import tiktoken

from scale import phase4_sessions as sessions
from scale.provenance import fingerprint


@pytest.fixture(scope="module")
def captured(tmp_path_factory):
    output = tmp_path_factory.mktemp("sessions") / "capture.json"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "argv", ["phase4_sessions", "--output", str(output)])
        sessions.main()
    return json.loads(output.read_bytes())


def test_identical_actions_coverage_and_effect_after_loss(captured):
    assert captured["encoding"] == "o200k_base"
    cases = captured["cases"]
    assert set(cases) == {"fresh", "persistent", "dropped_delta"}
    assert captured["candidate_source_id"]
    fresh = cases["fresh"]["attempts"]
    persistent = cases["persistent"]["attempts"]
    dropped = cases["dropped_delta"]["attempts"]
    assert [a["connection"] for a in fresh] == [0, 1]
    assert [a["connection"] for a in persistent] == [0, 0]
    assert [a["connection"] for a in dropped] == [0, 0, 1]
    assert [a["ok"] for a in dropped] == [True, False, True]
    assert "reply" not in dropped[1] and "context_id" not in dropped[1]
    assert fresh[1]["request"] == dropped[2]["request"]
    assert persistent[1]["request"] == dropped[1]["request"]
    assert persistent[1]["request"]["tools"] is None
    assert [m["role"] for m in persistent[1]["request"]["messages"]] == ["tool"]
    for case in cases.values():
        assert case["writes"] == case["pages"] == 1 and case["complete"]
        assert case["value"] == {"receipt": 1, "remaining": 23}
        assert all(value is None for value in case["usage"].values())
        replies = [a for a in case["attempts"] if a["ok"]]
        assert [a["reply"] for a in replies] == [sessions.ACTION, {"answer": case["value"]}]
        assert [a["context_id"] for a in replies] == [fingerprint(a["request"]) for a in fresh]


def test_recount_every_attempt_and_full_context_independently(captured):
    encoder = tiktoken.get_encoding(captured["encoding"])

    def count(value):
        text = json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
        return len(text.encode("utf-8")), len(encoder.encode_ordinary(text))

    cases = captured["cases"]
    for case in cases.values():
        rows = case["attempts"]
        for row in rows:
            assert count(row["request"]) == (row["request_bytes"], row["request_tokens"])
            if row["ok"]:
                assert count(row["reply"])[1] == row["reply_tokens"]
        for field in ("request_bytes", "request_tokens", "reply_tokens"):
            assert case[field] == sum(row.get(field, 0) for row in rows)
        for unit in ("bytes", "tokens"):
            assert case["accepted_context_" + unit] == cases["fresh"]["request_" + unit]
        assert case["peak_context_tokens"] == max(row.get("context_tokens", 0) for row in rows)
    assert cases["persistent"]["request_tokens"] < cases["fresh"]["request_tokens"]
    stale = cases["dropped_delta"]
    assert stale["request_tokens"] == cases["fresh"]["request_tokens"] + stale["attempts"][1]["request_tokens"]


def test_existing_evidence_stays_unchanged(tmp_path, monkeypatch):
    prior = tmp_path / "saved.json"
    prior.write_bytes(b"previous")
    monkeypatch.setattr(sys, "argv", ["phase4_sessions", "--output", str(prior)])
    monkeypatch.setattr(sessions, "capture", lambda: pytest.fail("Must refuse before measurement"))
    with pytest.raises(SystemExit):
        sessions.main()
    assert prior.read_bytes() == b"previous"
