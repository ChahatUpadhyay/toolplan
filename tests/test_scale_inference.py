"""Offline CLI measurement tests. Never launch Codex or inspect user settings."""

import json
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

from scale import inference


USAGE = {"input_tokens": 120, "cached_input_tokens": 100, "output_tokens": 25,
         "reasoning_output_tokens": 15}


def stream(*extras, answer='{"calls":[]}', usage=USAGE):
    events = [
        {"type": "thread.started", "thread_id": "private-id"},
        {"type": "turn.started"},
        *extras,
        {"type": "item.completed", "item": {"type": "reasoning", "text": "private-text"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
        {"type": "turn.completed", "usage": usage},
    ]
    return "\n".join(map(json.dumps, events))


@pytest.fixture(autouse=True)
def cli(monkeypatch, tmp_path):
    monkeypatch.setattr(inference, "_SCRATCH", tmp_path / ".scratch")
    monkeypatch.setattr(inference.shutil, "which", lambda cmd: "mock-codex")
    runner = Mock(return_value=subprocess.CompletedProcess([], 0, stream(), "private-log"))
    monkeypatch.setattr(inference.subprocess, "run", runner)
    return runner


def test_invocation_and_usage(cli):
    payload = {"prompt": "Give me the qualifying IDs"}
    dirs = []
    def run(argv, **kwargs):
        cwd = Path(kwargs["cwd"])
        assert cwd.is_dir() and not list(cwd.iterdir())
        assert cwd.parent == inference._SCRATCH
        dirs.append(cwd)
        assert argv == ["mock-codex", "exec", "--model", "gpt-6.2-sol", "-c",
                        'model_reasoning_effort="low"', "--ephemeral", "--ignore-user-config",
                        "--skip-git-repo-check", "--no-subagents", "--sandbox", "read-only", "--json", "-"]
        assert json.loads(kwargs["input"]) == payload
        assert kwargs["timeout"] > 0
        return cli.return_value
    cli.side_effect = run
    for _ in range(2):
        result = inference.generate(payload)
        assert result["response"] == {"calls": []}
        assert result["reported_model"] is result["error"] is None
        assert result["usage"] == USAGE
        assert isinstance(result["elapsed_ms"], float) and result["elapsed_ms"] >= 0
        assert "private-" not in json.dumps(result)
    assert dirs[0] != dirs[1] and all(not d.exists() for d in dirs)


def test_explicit_model_without_optional_usage(cli):
    meta = {"type": "turn.started", "turn": {"model": inference.MODEL, "reasoning_effort": "low"}}
    counts = {"input_tokens": 1, "output_tokens": 0}
    cli.return_value.stdout = stream(meta, answer="[1,2]", usage={**counts, "id": "private-id"})
    result = inference.generate({})
    assert result["reported_model"] == inference.MODEL
    assert result["response"] == [1, 2]
    assert result["usage"] == counts


@pytest.mark.parametrize("bad", ["oops", "null", "NaN", '{"id":1,"id":2}', None])
def test_invalid_answers_keep_usage(cli, bad):
    cli.return_value.stdout = stream(answer=bad)
    result = inference.generate({})
    assert result["response"] is None and result["error"]
    assert result["usage"] == USAGE


@pytest.mark.parametrize("extra", [
    {"type": "item.started", "item": {"type": "command_execution"}},
    {"type": "item.completed", "item": {"type": "mcp_tool_call"}},
    {"type": "model.rerouted", "to_model": "gpt-5.4"},
    {"type": "turn.started", "model": "gpt-5.4"},
    {"type": "turn.started", "model_reasoning_effort": "high"},
    {"type": "error", "message": "private-log"},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "[]"}},
])
def test_unexpected_events(cli, extra):
    cli.return_value.stdout = stream(extra)
    result = inference.generate({})
    assert result["response"] is None and result["error"]
    assert result["usage"] == USAGE
    assert "private-" not in json.dumps(result)


@pytest.mark.parametrize("usage", [None, {"input_tokens": 1}, {**USAGE, "output_tokens": True},
                                   {**USAGE, "cached_input_tokens": 121},
                                   {**USAGE, "reasoning_output_tokens": -1}])
def test_usage_integrity(cli, usage):
    cli.return_value.stdout = stream(usage=usage)
    result = inference.generate({})
    assert result["usage"] == {} and result["error"]
    assert result["response"] is None


def test_cli_errors_redact_and_preserve_reported_usage(cli):
    cli.return_value.returncode = 1
    cli.return_value.stdout += "\nprivate-log"
    failed = inference.generate({})
    cli.side_effect = subprocess.TimeoutExpired("private-cmd", 1, output=stream().encode())
    timed_out = inference.generate({})
    for result in (failed, timed_out):
        assert result["error"] and result["response"] is None
        assert result["usage"] == USAGE
        assert "private-" not in json.dumps(result)
    cli.side_effect = OSError("private-log")
    failed = inference.generate({})
    assert failed["error"] and failed["usage"] == {}
    assert "private-" not in json.dumps(failed)


def test_missing_cli_never_invokes_subprocess(cli, monkeypatch):
    monkeypatch.setattr(inference.shutil, "which", lambda _: None)
    result = inference.generate({})
    assert result["response"] is None and result["usage"] == {} and result["error"]
    cli.assert_not_called()
