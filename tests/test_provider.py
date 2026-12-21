import asyncio
from collections import Counter
from unittest.mock import AsyncMock, Mock, call

import pytest

from toolplan.provider import inventory_service
from toolplan.resilience import TransientReadError


def test_loopback_concurrent_reads_and_one_ordered_bulk_request(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")

    async def exercise():
        async with inventory_service(delay_ms=50) as service:
            # A Windows event loop may wake a timer up to one clock tick early.
            # Observe actual sleep requests while still exercising the network.
            delay = AsyncMock(wraps=asyncio.sleep)
            monkeypatch.setattr("toolplan.provider.asyncio", Mock(wraps=asyncio, sleep=delay))
            skus = [31, 5, 1, 5]
            rows = await asyncio.gather(*(service.fetch(sku) for sku in skus))
            assert delay.await_args_list == [call(0.050)] * 4
            assert service.requests == 4
            assert service.counts == Counter(skus)
            assert 2 <= service.peak <= 4
            assert [(row["sku"], row["units"]) for row in rows] == [
                (31, 0), (5, 4), (1, 7), (5, 4)
            ]
            assert all(row["notes"] for row in rows)

            service.reset()
            assert service.requests == service.peak == 0
            assert not service.counts
            delay.reset_mock()
            assert await service.fetch_many(skus) == rows
            delay.assert_awaited_once_with(0.050)
            assert service.requests == service.peak == 1
            assert service.counts == Counter(skus)

    asyncio.run(exercise())


def test_single_failure_is_atomic_and_rearmed_by_reset():
    async def exercise():
        async with inventory_service(delay_ms=10, fail_once=5) as service:
            results = await asyncio.gather(
                service.fetch(5), service.fetch(5), return_exceptions=True
            )
            assert sum(isinstance(r, TransientReadError) for r in results) == 1
            assert sum(isinstance(r, dict) and r["sku"] == 5 for r in results) == 1
            assert service.requests == service.counts[5] == 2
            service.reset()
            with pytest.raises(TransientReadError, match="503"):
                await service.fetch(5)
            assert (await service.fetch(5))["units"] == 4
            assert service.requests == service.counts[5] == 2

    asyncio.run(exercise())


def test_invalid_arguments_rejected_before_network_and_cleanup_on_error():
    async def exercise():
        for options in ({"delay_ms": -1}, {"delay_ms": float("nan")}, {"fail_once": 32}):
            with pytest.raises(ValueError):
                async with inventory_service(**options):
                    pytest.fail("invalid service configuration")
        with pytest.raises(RuntimeError, match="test exit"):
            async with inventory_service(delay_ms=0) as service:
                for bad in (True, 0, 32, -1, "3", 1.0, None):
                    with pytest.raises(ValueError):
                        await service.fetch(bad)
                    with pytest.raises(ValueError):
                        await service.fetch_many([1, bad])
                assert service.requests == 0
                assert not service.counts
                raise RuntimeError("test exit")
        with pytest.raises(RuntimeError, match="closed"):
            await service.fetch(1)

    asyncio.run(exercise())
