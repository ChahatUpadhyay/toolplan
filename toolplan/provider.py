"""A delayed inventory service on a real, ephemeral loopback HTTP socket."""

import asyncio
import math
import socket
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext

import httpx2
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .resilience import TransientReadError


def _check_skus(skus: list[int]) -> None:
    if not isinstance(skus, list) or any(type(s) is not int or not 1 <= s <= 31 for s in skus):
        raise ValueError("Expected a list of integer SKUs from 1 to 31")


class InventoryService:
    """Pooled client and counters observed inside the local request handler."""

    def __init__(self, client: httpx2.AsyncClient, delay: float, fail_once: int | None):
        self._client = client
        self._delay = delay
        self._fail_once = fail_once
        self._active = 0
        self.counts: Counter[int] = Counter()
        self.reset()

    def reset(self) -> None:
        """Clear measurements and re-arm the single-read failure between runs."""
        if self._active:
            raise RuntimeError("Cannot reset while inventory requests are active")
        self.counts.clear()
        self.requests = self.peak = 0
        self._pending_failure = self._fail_once

    async def fetch(self, sku: int) -> dict:
        _check_skus([sku])
        response = await self._client.get(f"/inventory/{sku}")
        if response.status_code == 503:
            raise TransientReadError(f"Inventory HTTP 503 for SKU {sku}")
        response.raise_for_status()
        return response.json()

    async def fetch_many(self, skus: list[int]) -> list[dict]:
        """One provider round trip, preserving the caller's order and duplicates."""
        _check_skus(skus)
        response = await self._client.post("/inventory", json=skus)
        response.raise_for_status()
        return response.json()

    async def _handle(self, request: Request) -> JSONResponse:
        self.requests += 1
        self._active += 1
        self.peak = max(self.peak, self._active)
        try:
            bulk = request.method == "POST"
            try:
                skus = await request.json() if bulk else [request.path_params["sku"]]
                _check_skus(skus)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)

            self.counts.update(skus)
            # Claim the injected failure before yielding to simultaneous requests.
            fail = not bulk and skus[0] == self._pending_failure
            if fail:
                self._pending_failure = None
            await asyncio.sleep(self._delay)
            if fail:
                return JSONResponse({"error": "Temporarily unavailable"}, status_code=503)
            rows = [
                {"sku": sku, "units": (sku * 7) % 31, "notes": f"West depot, bin {sku:02d}."}
                for sku in skus
            ]
            return JSONResponse(rows if bulk else rows[0])
        finally:
            self._active -= 1


class _EmbeddedServer(uvicorn.Server):
    def capture_signals(self):
        # The host owns process signals, including Ctrl+C during a benchmark.
        return nullcontext()


@asynccontextmanager
async def inventory_service(
    delay_ms: float = 80, fail_once: int | None = None
) -> AsyncIterator[InventoryService]:
    """Start an isolated provider and close both connection pool and listener on exit."""
    if type(delay_ms) not in (int, float) or not math.isfinite(delay_ms) or delay_ms < 0:
        raise ValueError("delay_ms must be finite and nonnegative")
    if fail_once is not None:
        _check_skus([fail_once])
    delay = delay_ms / 1000
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        async with httpx2.AsyncClient(
            base_url=f"http://{host}:{port}", trust_env=False, timeout=delay + 5
        ) as client:
            service = InventoryService(client, delay, fail_once)
            app = Starlette(routes=[
                Route("/inventory/{sku:int}", service._handle, methods=["GET"]),
                Route("/inventory", service._handle, methods=["POST"]),
            ])
            config = uvicorn.Config(
                app, host=host, port=port, log_config=None, workers=1,
                lifespan="off", ws="none", proxy_headers=False, timeout_graceful_shutdown=2,
            )
            server = _EmbeddedServer(config)
            task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                while not server.started:
                    if task.done():
                        raise RuntimeError("Inventory provider stopped during startup")
                    await asyncio.sleep(0.001)
                yield service
            finally:
                server.should_exit = True
                await task
