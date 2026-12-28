"""Only mock HTTP. No API key, model or outbound requests."""

import asyncio
import json
from decimal import Decimal

import httpx2
import pytest

from scale.phase6_live import Budget, MAX_INPUT, MAX_OUTPUT, RESERVE, Stop
from scripts.phase6_responses import Responses, _counts, _reply, run_pilot


START = [{"role": "system", "content": "strict JSON"}, {"role": "user", "content": "which?"}]
TOOLS = [{"name": "plan"}]
DELTA = [{"role": "tool", "content": [{"value": [9, 3]}]}]
LIMITS = {"max_input_tokens": MAX_INPUT, "max_output_tokens": MAX_OUTPUT}


def result(text='{"calls":[]}'):
    return {"id": "resp_first", "model": "gpt-6.2-sol", "status": "completed",
            "service_tier": "default", "reasoning": {"effort": "low"},
            "usage": {"input_tokens": 100, "output_tokens": 11, "total_tokens": 111,
                      "input_tokens_details": {"cached_tokens": 20, "cache_write_tokens": 15,
                                               "cache_write_tokens_details": {
                                                   "ttl_30m_tokens": 5, "ttl_12h_tokens": 10}}},
            "output": [{"type": "reasoning"}, {"type": "message", "role": "assistant",
                       "content": [{"type": "output_text", "text": text}]}]}


def mock(monkeypatch, *, count=100, status=200):
    requests = []
    client = httpx2.AsyncClient

    def handle(request):
        assert request.headers["authorization"] == "Bearer fake-key"
        assert request.method == "POST" and request.url.host == "api.openai.com"
        assert "fake-key" not in request.content.decode()
        requests.append((request.url.path, json.loads(request.content)))
        data = ({"object": "response.input_tokens", "input_tokens": count}
                if request.url.path.endswith("/input_tokens") else result())
        return httpx2.Response(status, stream=httpx2.ByteStream(json.dumps(data).encode()))

    def build(**kwargs):
        assert kwargs["trust_env"] is kwargs["follow_redirects"] is False
        return client(transport=httpx2.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx2, "AsyncClient", build)
    return Responses(lambda: "fake-key", standard_pricing_confirmed=True), requests


def test_fresh_and_persistent_history_and_counts(monkeypatch):
    adapter, requests = mock(monkeypatch)

    async def run():
        session = await adapter.open(persistent=True)
        reply = await session.send(START, tools=TOOLS, **LIMITS)
        assert reply.content == {"calls": []}
        budget = Budget(RESERVE)
        budget.reserve()
        budget.settle(reply, {})
        assert budget.charged == Decimal("0.0003045")
        await session.send(DELTA, tools=None, **LIMITS)
        with pytest.raises(Stop, match="invalid_turn"):
            await session.send(DELTA, tools=None, **LIMITS)
        await session.close()
        fresh = await adapter.open(persistent=False)
        history = START + [{"role": "assistant", "content": reply.content}] + DELTA
        await fresh.send(history, tools=TOOLS, **LIMITS)
        await fresh.close()

    asyncio.run(run())
    assert len(requests) == 6
    for (path, count), (sent, generation) in zip(requests[::2], requests[1::2], strict=True):
        assert path == "/v1/responses/input_tokens" and sent == "/v1/responses"
        assert generation == {**count, "store": generation["store"], "max_output_tokens": 1024,
                              "truncation": "disabled", "service_tier": "default"}
        assert "tools" not in generation and count["model"] == adapter.model
    first, second, fresh = (req for _, req in requests[1::2])
    assert first["store"] and not second["store"] and not fresh["store"]
    assert "previous_response_id" not in first and "previous_response_id" not in fresh
    assert second["previous_response_id"] == "resp_first" and len(second["input"]) == 1
    assert fresh["input"][:2] == first["input"] and fresh["input"][3:] == second["input"]
    assert json.loads(second["input"][0]["content"]) == {"tool_data": DELTA[0]["content"]}


@pytest.mark.parametrize("count,status", [(True, 200), (0, 200), (MAX_INPUT + 1, 200),
                                           (100, 307), (100, 429), (100, 503)])
def test_unverifiable_preflight_stops_before_generation(monkeypatch, count, status):
    adapter, requests = mock(monkeypatch, count=count, status=status)

    async def run():
        session = await adapter.open(persistent=True)
        with pytest.raises(Stop):
            await session.send(START, tools=TOOLS, **LIMITS)
        await session.close()

    asyncio.run(run())
    assert len(requests) == 1


def test_invalid_json_still_charged_but_missing_usage_and_wrong_tier_halt():
    assert _reply(result('{"calls": [], "calls": []}'), 100).failed
    assert _reply(result("non-JSON"), 100).output_tokens == 11
    with pytest.raises(Stop, match="count_mismatch"):
        _reply(result(), 99)
    with pytest.raises(Stop, match="tier"):
        _reply(dict(result(), service_tier="priority"), 100)
    with pytest.raises(Stop, match="cache"):
        _reply(dict(result(), usage={}), 100)
    broken = result()
    broken["usage"]["input_tokens_details"]["cache_write_tokens"] = 0
    with pytest.raises(Stop, match="cache"):
        _reply(broken, 100)
    with pytest.raises(PermissionError):
        Responses(lambda: pytest.fail("premature credential lookup"))


def test_project_only_verified_counts():
    assert _counts([{"hits": 17, "cents": 53, "note": "omit"}]) == [{"hits": 17}]
    assert _counts([{"value": [7, 7], "source": "omit"}]) == [{"value": [7, 7]}]
    for payload in ([], [{"hits": True}], [{"value": [-1]}], [{"hits": "text"}], [{}]):
        with pytest.raises(Stop):
            _counts(payload)


def test_no_pilot_without_authorization(tmp_path):
    with pytest.raises(PermissionError):
        asyncio.run(run_pilot(tmp_path / "db", tmp_path / "capture.json", approval=None,
                              credential=lambda: pytest.fail("premature credential lookup"),
                              standard_pricing_confirmed=True))
    assert not list(tmp_path.iterdir())


def test_unsettled_numeric_usage_retained_without_content(monkeypatch):
    adapter, requests = mock(monkeypatch, count=99)
    records = []
    adapter._audit = records.append

    async def run():
        connection = await adapter.open(persistent=True)
        with pytest.raises(Stop, match="count_mismatch"):
            await connection.send(START, tools=TOOLS, **LIMITS)
        await connection.close()

    asyncio.run(run())
    assert len(requests) == 2 and records[-1]["reported"]["input_tokens"] == 100
    assert not any(key in json.dumps(records) for key in ("fake-key", "resp_first", "which?", "calls"))
