"""Deterministic model-facing transcripts, independent of the execution transport.

Count the ordinary o200k_base tokens of compact, key-sorted UTF-8 JSON. Each
model input contains the catalog once and the entire conversation so far. Each
wave generates one list of calls, with results paired by position. The last turn
generates the JSON answer. This measures a replay policy, excluding provider
framing, caching, hidden reasoning, and MCP wire envelopes. No inference runs.
"""

import json
from collections.abc import Iterator

import tiktoken

ENCODING_NAME = "o200k_base"
Exchanges = list[list[tuple[str, dict, object]]]


def _json(value: object) -> str:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def _turns(
    prompt: str, tools: list[dict], exchanges: Exchanges, answer: object
) -> Iterator[dict[str, str]]:
    messages: list[dict] = [{"role": "user", "content": prompt}]
    request = {"tools": tools, "messages": messages}
    for wave in exchanges:
        if not wave:
            raise ValueError("A model action wave must contain at least one call")
        action = {"calls": [{"name": name, "arguments": args} for name, args, _ in wave]}
        yield {"input": _json(request), "output": _json(action)}
        messages.append({"role": "assistant", "content": action})
        messages.append({"role": "tool", "content": [result for _, _, result in wave]})
    yield {"input": _json(request), "output": _json(answer)}


def transcript(
    prompt: str, tools: list[dict], exchanges: Exchanges, answer: object
) -> list[dict[str, str]]:
    """Return the exact input and output strings for independent inspection."""
    return list(_turns(prompt, tools, exchanges, answer))


def replay(prompt: str, tools: list[dict], exchanges: Exchanges, answer: object) -> dict:
    """Sum full inputs and generated outputs. Standalone catalog size is diagnostic."""
    encoding = tiktoken.get_encoding(ENCODING_NAME)

    def count(text: str) -> int:
        # Tool data can legitimately contain literal text like <|endoftext|>.
        return len(encoding.encode_ordinary(text))

    turns = [
        {"input_tokens": count(turn["input"]), "output_tokens": count(turn["output"])}
        for turn in _turns(prompt, tools, exchanges, answer)
    ]
    inputs = sum(turn["input_tokens"] for turn in turns)
    outputs = sum(turn["output_tokens"] for turn in turns)
    return {
        "input_tokens": inputs,
        "output_tokens": outputs,
        "total_tokens": inputs + outputs,
        "peak_input_tokens": max(turn["input_tokens"] for turn in turns),
        "catalog_tokens": count(_json(tools)),
        "model_turns": len(turns),
        "turns": turns,
    }
