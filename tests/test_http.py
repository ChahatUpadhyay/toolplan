"""Exercise the SDK over real TCP, including transport and shutdown behavior."""

import asyncio
import socket
from collections import Counter
from urllib.parse import urlsplit

import pytest

from toolplan.bridge import connect_http, loopback


def test_loopback_requests(monkeypatch):
    # Even with a broken system proxy, these calls must stay on the local machine.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:0")
    monkeypatch.setenv("NO_PROXY", "")

    async def exercise():
        rendezvous = asyncio.Barrier(4)

        async def lookup(key: int) -> dict[str, int]:
            """Look up a key."""
            if key > 0:
                # Require four independent calls to enter the server before returning.
                await asyncio.wait_for(rendezvous.wait(), timeout=5)
            return {"key": key}

        async with loopback([lookup]) as url, connect_http(url) as bridge:
            assert urlsplit(url).hostname == "127.0.0.1"
            assert bridge.protocol == "2026-07-28"
            assert bridge.tools["lookup"]["description"] == "Look up a key."
            expected = Counter({"server/discover": 1, "tools/list": 1})
            assert bridge.counts == expected
            assert await bridge.call("lookup", {"key": 0}) == {"key": 0}
            rows = await asyncio.gather(
                *(bridge.call("lookup", {"key": i}) for i in range(1, 5))
            )
            assert rows == [{"key": i} for i in range(1, 5)]
            with pytest.raises(RuntimeError, match="lookup"):
                await bridge.call("lookup", {})
            expected["tools/call"] = 6
            assert bridge.counts == expected

    asyncio.run(exercise())


def test_loopback_releases_port_when_caller_fails():
    async def exercise():
        with pytest.raises(ValueError, match="interrupted"):
            async with loopback([]) as url:
                endpoint = urlsplit(url)
                raise ValueError("interrupted")
        with socket.socket() as listener:
            listener.bind((endpoint.hostname, endpoint.port))

    asyncio.run(exercise())
