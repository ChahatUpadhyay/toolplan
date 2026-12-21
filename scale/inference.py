"""Single-turn, read-only Codex inference for the isolated benchmark."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from time import perf_counter_ns


MODEL = "gpt-6.2-sol"
EFFORT = "low"
_SCRATCH = Path(__file__).resolve().parents[1] / ".scratch"
_COUNTS = ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_output_tokens")


def _invalid_constant(_):
    raise ValueError("invalid JSON number")


def _unique_fields(items):
    out = {}
    for key, value in items:
        if key in out:
            raise ValueError("duplicate field")
        out[key] = value
    return out


def _decode(raw):
    return json.loads(raw, parse_constant=_invalid_constant, object_pairs_hook=_unique_fields)


def _counts(usage):
    if not isinstance(usage, dict):
        return {}
    counts = {k: usage[k] for k in _COUNTS if k in usage}
    if any(type(n) is not int or n < 0 for n in counts.values()):
        return {}
    if any(k not in counts for k in _COUNTS[:2]):
        return {}
    if (counts.get("cached_input_tokens", 0) > counts["input_tokens"]
            or counts.get("reasoning_output_tokens", 0) > counts["output_tokens"]):
        return {}
    return counts


def _parse(stdout, elapsed_ms, error=None):
    # Scan through the entire event stream even after failure. Token counts may
    # still be available for a failed answer or unexpected tool invocation.
    messages, completions = [], []
    model = None
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", errors="replace")
    for line in (stdout or "").splitlines():
        if not line.strip():
            continue
        try:
            event = _decode(line)
        except (ValueError, RecursionError):
            event = None
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            error = error or "malformed CLI event"
            continue
        kind = event["type"]
        for meta in (event, event.get("turn"), event.get("thread"), event.get("metadata")):
            if not isinstance(meta, dict):
                continue
            for field in ("model", "model_id", "model_slug", "to_model"):
                reported = meta.get(field)
                if reported is None:
                    continue
                if reported != MODEL:
                    error = error or "model mismatch"
                if isinstance(reported, str) and reported.startswith("gpt-") and len(reported) <= 64:
                    model = reported
            for field in ("reasoning_effort", "model_reasoning_effort"):
                if meta.get(field) not in (None, EFFORT):
                    error = error or "reasoning effort mismatch"
        if kind in ("turn.completed", "turn.failed"):
            completions.append(_counts(event.get("usage")))
        if kind in ("turn.failed", "error"):
            error = error or "CLI turn failed"
        elif kind in ("model.changed", "model.rerouted", "model_switched"):
            error = error or "model switched"
        elif kind.startswith("item."):
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") not in ("agent_message", "reasoning"):
                error = error or "unexpected CLI activity"
            elif kind == "item.completed" and item["type"] == "agent_message":
                messages.append(item.get("text"))
        elif kind not in ("thread.started", "turn.started", "turn.completed"):
            error = error or "unexpected CLI event"
    usage = completions[0] if len(completions) == 1 else {}
    if len(completions) != 1 or len(messages) != 1:
        error = error or "expected one turn and one answer"
    if not usage:
        error = error or "missing or invalid token usage"
    response = None
    if not error:
        try:
            response = _decode(messages[0])
            if response is None:
                error = "empty JSON answer"
        except (TypeError, ValueError, RecursionError):
            error = "invalid JSON answer"
    return {"response": response, "usage": usage, "elapsed_ms": elapsed_ms,
            "error": error, "reported_model": model}


def generate(payload: dict) -> dict:
    """Run one fresh CLI process. Retain no thread identifiers or diagnostic logs."""
    cli = shutil.which("codex")
    if not cli:
        return _parse("", 0.0, "Codex CLI unavailable")
    try:
        data = json.dumps(payload, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        return _parse("", 0.0, "invalid JSON request")
    argv = [cli, "exec", "--model", MODEL, "-c", f'model_reasoning_effort="{EFFORT}"',
            "--ephemeral", "--ignore-user-config", "--skip-git-repo-check", "--no-subagents",
            "--sandbox", "read-only", "--json", "-"]
    start = perf_counter_ns()
    try:
        _SCRATCH.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=_SCRATCH, prefix="infer-") as cwd:
            start = perf_counter_ns()
            proc = subprocess.run(argv, cwd=cwd, input=data, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=120)
            elapsed = (perf_counter_ns() - start) / 1e6
    except subprocess.TimeoutExpired as exc:
        return _parse(exc.stdout, (perf_counter_ns() - start) / 1e6, "CLI timeout")
    except OSError:
        return _parse("", (perf_counter_ns() - start) / 1e6, "CLI execution failed")
    error = f"CLI exited with status {proc.returncode}" if proc.returncode else None
    return _parse(proc.stdout, elapsed, error)
