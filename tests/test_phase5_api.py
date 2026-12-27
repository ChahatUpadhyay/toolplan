"""Synthetic, unscored API contracts. Never contacts a remote endpoint."""

import asyncio
import copy
import json
from time import time

import httpx2
import pytest

from scale import phase5_api as api


def test_credential_preflight_and_cap():
    assert asyncio.run(api.preflight()) == {
        "expired_requests": 0, "denied_status": 403, "oversized_status": 400,
    }


@pytest.mark.parametrize("endpoint,loopback", [
    ("http://example.test/v1/stock", False), ("http://127.0.0.1:80/v1/stock", False),
    ("https://name@host/v1/stock", False), ("https://host/v1/stock?secret=1", False),
    ("https://host/other", False), ("http://127.0.0.2:80/v1/stock", True),
    ("http://localhost:80/v1/stock", True), ("http://127.0.0.1:80/v1/stock#x", True),
])
def test_endpoint_policy(endpoint, loopback):
    def source():
        pytest.fail("Credential evaluated for an invalid endpoint")

    with pytest.raises(PermissionError):
        api.StockClient(endpoint, approved={endpoint}, credential=source, loopback=loopback)
    with pytest.raises(PermissionError):
        api.StockClient("https://other.test/v1/stock", approved={endpoint}, credential=source)


def test_host_credentials_redaction_redirects_and_malformed_replies(monkeypatch):
    replies = [
        (307, b"{}", {"Location": "https://other.test/"}),
        (200, b'[{"id":2,"units":10,"note":""}]', {}),
        (429, b"{}", {"Retry-After": "60"}),
        (200, b"x" * 65537, {}),
    ]
    seen = []
    key = "synthetic-test-token"

    async def handler(request):
        assert request.headers["authorization"] == "Bearer " + key
        seen.append(str(request.url))
        code, body, headers = replies.pop(0)
        return httpx2.Response(code, stream=httpx2.ByteStream(body), headers=headers)

    real = httpx2.AsyncClient

    def stub(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return real(transport=httpx2.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx2, "AsyncClient", stub)

    async def run():
        url = "https://example.test/v1/stock"
        credential = api.Credential(key, time() + 10)
        async with api.StockClient(url, approved={url}, credential=lambda: credential) as client:
            for error in (RuntimeError, ValueError, RuntimeError, ValueError):
                with pytest.raises(error):
                    await client.fetch([1])
            assert seen == [url] * 4
            assert key not in json.dumps(client.attempts) and key not in repr(credential)
            for invalid in ([], [True], [0], [1] * 33):
                with pytest.raises(ValueError):
                    await client.fetch(invalid)
            assert len(client.attempts) == 4

    asyncio.run(run())


@pytest.mark.parametrize("fault", [None, "disconnect", "429"])
def test_loopback_scalar_batch_relay_contract(fault):
    ids = list(range(1, 35)) + [1, 7]
    case = {"case": "contract", "ids": ids, "note_bytes": 7, "concurrency": 2, "fault": fault}

    async def run():
        samples = [await api.sample(case, arm) for arm in api.ARMS]
        scalar, direct, relay = samples
        assert scalar["answer"] == direct["answer"] == relay["answer"]
        assert scalar["answer"][-2:] == [1, 7]
        assert scalar["provider_attempts"] == len(ids) + bool(fault)
        assert direct["provider_attempts"] == relay["provider_attempts"] == 2 + bool(fault)
        assert direct["tokens"] == relay["tokens"]
        for sample in samples:
            assert sample["tokens"] == api._recount(case, sample["arm"])
        assert relay["relay_response_bytes"] == direct["provider_response_bytes"]
        assert direct["relay_request_bytes"] == 0 < relay["relay_request_bytes"]
        assert api._LOCAL not in json.dumps(samples) and api._RELAY not in json.dumps(samples)
        tampered = copy.deepcopy(relay)
        tampered["origin_log"][0]["response_sha256"] = "0"
        with pytest.raises(AssertionError):
            api.check_sample(case, tampered)

    asyncio.run(run())


def test_schedule_fixed_matrix_and_separate_oracle():
    rows = api.schedule()
    assert len(rows) == 11 and rows == api.schedule()
    assert [len(case["ids"]) for case in rows[:6]] == [1, 31, 32, 33, 96, 256]
    assert len(set(rows[6]["ids"])) == 12 and len(rows[6]["ids"]) == 96
    for case in rows:
        assert case["expected"] == [i for i in case["ids"] if api.STOCK[i - 1] < 30]
        assert sorted(case["arms"]) == sorted(api.ARMS)
