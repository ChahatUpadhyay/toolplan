"""Compare fresh, persistent and stale model connections using an offline scripted write."""

import argparse
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import tiktoken

import toolplan
from toolplan import ModelClient, ModelReply, SessionUnavailable, Toolplan
from toolplan.tokens import ENCODING_NAME
from .baseline import ROOT
from .provenance import fingerprint, snapshot
from .token_cache import prepare


PROMPT = "Reserve two units of SKU 5 once. Return the receipt and remaining stock."
ACTION = {"name": "reserve", "arguments": {"sku": 5, "quantity": 2}}
EXPECTED = {"receipt": 1, "remaining": 23}
MODES = {
    "fresh": ["fresh", "fresh"],
    "persistent": ["start", "delta"],
    "dropped_delta": ["start", "delta", "fallback"],
}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)


def size(value, encoder):
    raw = canonical(value)
    return len(raw.encode("utf-8")), len(encoder.encode_ordinary(raw))


async def trial(case, encoder):
    attempts, effects, opened, closed = [], [], [], []

    async def reserve(sku: int, quantity: int) -> dict[str, int]:
        # Deliberately non-idempotent. A repeated call changes both answer fields.
        effects.append((sku, quantity))
        return {"receipt": len(effects), "remaining": 25 - sum(n for _, n in effects)}

    async def factory():
        connection = len(opened)
        opened.append(connection)
        history, catalog = [], None

        async def send(messages, *, tools):
            nonlocal catalog
            request = {"messages": messages, "tools": tools}
            nbytes, tokens = size(request, encoder)
            row = {"connection": connection, "request": request, "request_bytes": nbytes,
                   "request_tokens": tokens}
            attempts.append(row)
            if tools is None:
                if not history or [m["role"] for m in messages] != ["tool"]:
                    raise AssertionError("Continuation must submit only new tool data")
                if case == "dropped_delta":
                    if effects != [(5, 2)] or len(attempts) != 2:
                        raise AssertionError("Session loss must follow the first write exactly once")
                    # Count the serialized attempt, but no accepted context or generated answer.
                    raise SessionUnavailable()
            else:
                if history or "reserve" not in {tool["name"] for tool in tools}:
                    raise AssertionError("A new model connection needs a full tool catalog")
                catalog = tools

            history.extend(messages)
            context = {"messages": history, "tools": catalog}
            context_bytes, context_tokens = size(context, encoder)
            if history[-1]["role"] == "user":
                if effects:
                    raise AssertionError("Planner was called again after the effect")
                reply = ACTION
            else:
                result = history[-1]["content"]
                if (history[-1]["role"] != "tool" or result["value"] != EXPECTED
                        or result["truncated"] or effects != [(5, 2)]):
                    raise AssertionError("The answer requires a complete, confirmed receipt")
                reply = {"answer": result["value"]}
            row.update(context_id=fingerprint(context), context_bytes=context_bytes,
                       context_tokens=context_tokens, reply=reply, reply_tokens=size(reply, encoder)[1])
            history.append({"role": "assistant", "content": reply})
            return ModelReply(reply)  # Provider usage deliberately remains unknown.

        async def close():
            closed.append(connection)

        return SimpleNamespace(send=send, close=close)

    client = ModelClient(factory, persistent=case != "fresh")
    app = Toolplan().register(reserve)
    async with app.session(tools={"reserve"}, model=client) as session:
        answer = await session.ask(PROMPT, mode="direct", max_pages=1)

    if (effects != [(5, 2)] or answer.value != EXPECTED or not answer.complete
            or answer.pages != 1 or answer.report.attempts != 1
            or answer.report.writes != (0,) or answer.report.outcomes != ("completed",)):
        raise AssertionError("Expected exactly one completed write")
    if (opened != closed or [attempt.mode for attempt in client.attempts] != MODES[case]
            or client.usage.total_tokens is not None):
        raise AssertionError("Unexpected model connection lifecycle or invented usage")
    for attempt, row in zip(client.attempts, attempts, strict=True):
        if attempt.input_bytes != row["request_bytes"] or attempt.ok != ("reply" in row):
            raise AssertionError("Request and adapter accounting disagree")
        row.update(mode=attempt.mode, ok=attempt.ok)

    def total(key):
        return sum(row.get(key, 0) for row in attempts)

    return {"attempts": attempts, "connections": len(opened), "writes": len(effects),
            "value": answer.value, "complete": answer.complete, "pages": answer.pages,
            "usage": client.usage.to_dict(), "request_bytes": total("request_bytes"),
            "request_tokens": total("request_tokens"), "accepted_context_bytes": total("context_bytes"),
            "accepted_context_tokens": total("context_tokens"), "reply_tokens": total("reply_tokens"),
            "peak_context_tokens": max(row.get("context_tokens", 0) for row in attempts)}


async def measure(encoder):
    cases = {case: await trial(case, encoder) for case in MODES}

    def accepted(case):
        return [(row["context_id"], row["reply"]) for row in cases[case]["attempts"] if row["ok"]]

    if not accepted("fresh") == accepted("persistent") == accepted("dropped_delta"):
        raise AssertionError("Accepted model contexts or replies changed")
    return cases


def capture():
    source = snapshot()
    original = os.environ.get("TIKTOKEN_CACHE_DIR")
    os.environ["TIKTOKEN_CACHE_DIR"] = str(prepare())
    try:
        with patch("tiktoken.load.read_file", side_effect=RuntimeError("offline cache miss")):
            cases = asyncio.run(measure(tiktoken.get_encoding(ENCODING_NAME)))
    finally:
        if original is None:
            os.environ.pop("TIKTOKEN_CACHE_DIR", None)
        else:
            os.environ["TIKTOKEN_CACHE_DIR"] = original
    if source != snapshot():
        raise RuntimeError("Source changed during capture")
    return {"candidate_head": source["head"], "candidate_source_id": fingerprint(source),
            "platform": source["platform"], "python": source["python"], "packages": source["packages"],
            "protocol_sha256": source["files"]["docs/EVALUATION.md"],
            "lock_sha256": source["files"]["requirements.lock"],
            "encoding": ENCODING_NAME, "prompt": PROMPT,
            "method": "Real ToolSession.ask using an isolated in-memory write and scripted model "
                      "adapter. Each attempt counts compact sorted UTF-8 JSON messages and tools at "
                      "the adapter boundary, including tools=null on deltas and a lost delta. "
                      "Accepted context counts reconstruct full history plus the tool catalog at "
                      "each successful turn. Replies counted separately. No provider framing, "
                      "inference, cache credit or billing estimate. Unknown usage remains null.",
            "cases": cases}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New file in an existing directory")
    args = parser.parse_args()
    if args.output.exists() or not args.output.parent.is_dir():
        parser.error("Choose a new output file in an existing directory")
    if Path(toolplan.__file__).resolve().parent != ROOT / "toolplan":
        raise RuntimeError("Wrong candidate installation")
    data = capture()
    with args.output.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(data, out, ensure_ascii=False, indent=2, allow_nan=False)
        out.write("\n")


if __name__ == "__main__":
    main()
