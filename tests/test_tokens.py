import json

import pytest
import tiktoken

from toolplan.tokens import replay, transcript


def test_counts_are_reproducible_from_visible_inputs_and_outputs():
    prompt = "Find café stock."
    tools = [{"name": "stock", "description": "Read units"}]
    wave = [("stock", {"id": 5}, {"units": 4}), ("stock", {"id": 9}, {"units": 1})]
    answer = {"low": [5, 9]}
    expected_inputs = [
        '{"messages":[{"content":"Find café stock.","role":"user"}],'
        '"tools":[{"description":"Read units","name":"stock"}]}',
        '{"messages":[{"content":"Find café stock.","role":"user"},'
        '{"content":{"calls":[{"arguments":{"id":5},"name":"stock"},'
        '{"arguments":{"id":9},"name":"stock"}]},"role":"assistant"},'
        '{"content":[{"units":4},{"units":1}],"role":"tool"}],'
        '"tools":[{"description":"Read units","name":"stock"}]}',
    ]
    expected_outputs = [
        '{"calls":[{"arguments":{"id":5},"name":"stock"},{"arguments":{"id":9},"name":"stock"}]}',
        '{"low":[5,9]}',
    ]
    assert transcript(prompt, tools, [wave], answer) == [
        {"input": i, "output": o} for i, o in zip(expected_inputs, expected_outputs)
    ]
    enc = tiktoken.get_encoding("o200k_base")
    inputs = [len(enc.encode(s)) for s in expected_inputs]
    outputs = [len(enc.encode(s)) for s in expected_outputs]
    assert replay(prompt, tools, [wave], answer) == {
        "input_tokens": sum(inputs),
        "output_tokens": sum(outputs),
        "total_tokens": sum(inputs + outputs),
        "peak_input_tokens": max(inputs),
        "catalog_tokens": len(enc.encode('[{"description":"Read units","name":"stock"}]')),
        "model_turns": 2,
        "turns": [
            {"input_tokens": i, "output_tokens": o} for i, o in zip(inputs, outputs)
        ],
    }


def test_grouping_changes_full_replay_without_changing_data():
    first = ("read", {"id": 1}, {"data": "a" * 100})
    second = ("read", {"id": 2}, {"data": "<|endoftext|>"})
    serial = replay("read both", [], [[first], [second]], "ok")
    parallel = replay("read both", [], [[first, second]], "ok")
    assert (serial["model_turns"], parallel["model_turns"]) == (3, 2)
    assert serial["input_tokens"] > parallel["input_tokens"]
    trace = transcript("read both", [], [[first], [second]], "ok")
    assert "<|endoftext|>" not in trace[1]["input"]
    assert json.loads(trace[-1]["input"])["messages"][-1]["content"] == [second[2]]


def test_no_tools_still_requires_a_final_turn():
    assert replay("hello", [], [], "hi")["model_turns"] == 1
    with pytest.raises(ValueError, match="wave"):
        transcript("hello", [], [[]], "hi")
