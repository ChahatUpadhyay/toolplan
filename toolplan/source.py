"""Read-only SQLite record provider with measured loopback HTTP traffic."""

import asyncio
import json
import operator
import socket
import sqlite3
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx2
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .provider import _EmbeddedServer
from .runtime import Output


_MAX_ID = 2**63 - 1
_MAX_BATCH = 4096
_MAX_BODY = 128 * 1024
_INTEGER = {"id": "r.id", "category": "r.category", "value": "r.value"}
_SELECT = {**_INTEGER, "note": "r.note"}
_OP = {"lt": "<", "eq": "="}
_COMPARE = {"lt": operator.lt, "eq": operator.eq}


@asynccontextmanager
async def _snapshot(path):
    """Serialize queries on one worker and drain it before closing its snapshot."""
    uri = Path(path).resolve(strict=True).as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, check_same_thread=False)
    worker = ThreadPoolExecutor(max_workers=1)

    async def read(query, *args):
        return await asyncio.get_running_loop().run_in_executor(worker, query, db, *args)

    def close():
        worker.shutdown(cancel_futures=True)
        db.close()

    try:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        yield db, read
    finally:
        await asyncio.to_thread(close)


def _valid_field(field, value):
    if field == "note":
        return type(value) is str
    return type(value) is int and -2**63 <= value <= _MAX_ID


def supports(output: Output) -> bool:
    """Only project known columns and compare signed 64-bit integer operands."""
    if not isinstance(output, Output) or output.select not in _SELECT:
        return False
    where = output.where
    return where is None or (
        where.field in _INTEGER and where.op in _OP
        and type(where.value) is int and -2**63 <= where.value <= _MAX_ID
    )


def _check_ids(ids, limit: int) -> None:
    if not isinstance(ids, list) or not 1 <= len(ids) <= limit:
        raise ValueError(f"expected a batch of 1 to {limit} IDs")
    if any(type(key) is not int or not 1 <= key <= _MAX_ID for key in ids):
        raise ValueError("expected positive SQLite integer IDs")


def _query(db: sqlite3.Connection, ids: list[int], output: Output | None) -> list:
    # json_each gives every occurrence its own ordinal, including repeated IDs.
    # The SQL text uses only fixed fragments. All values are bound parameters.
    values = [json.dumps(ids)]
    columns = "r.id, r.category, r.value, r.note"
    condition = ""
    if output is not None:
        if not supports(output):
            raise ValueError("unsupported output")
        columns = "w.key, " + _SELECT[output.select]
        where = output.where
        if where is not None:
            # An absent ID must fail even when its absence looks like a nonmatch.
            missing = db.execute(
                "SELECT 1 FROM json_each(?) w LEFT JOIN records r ON r.id = w.value "
                "WHERE r.id IS NULL LIMIT 1", values,
            ).fetchone()
            if missing is not None:
                raise ValueError("missing record ID")
            condition = f" WHERE {_INTEGER[where.field]} {_OP[where.op]} ?"
            values.append(where.value)
    cursor = db.execute(
        f"SELECT {columns} FROM json_each(?) w JOIN records r ON r.id = w.value"
        f"{condition} ORDER BY w.key", values,
    )
    rows = [dict(row) for row in cursor] if output is None else [tuple(row) for row in cursor]
    if not condition and len(rows) != len(ids):
        raise ValueError("missing record ID")
    return rows


async def _payload(request: Request, limit: int) -> tuple[list[int], Output | None]:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_BODY:
            raise ValueError("request too large")
        body.extend(chunk)
    data = json.loads(body)
    if not isinstance(data, dict) or data.keys() - {"ids", "output"}:
        raise ValueError("invalid payload")
    ids = data.get("ids")
    _check_ids(ids, limit)
    output = Output.model_validate(data["output"]) if "output" in data else None
    if output is not None and not supports(output):
        raise ValueError("unsupported output")
    return ids, output


class RecordService:
    """One pooled HTTP client and provider counters, with no cached records."""

    def __init__(self, client, db, delay_ms, batch_limit, read):
        self._client = client
        self._db = db
        self._read = read
        self._delay = delay_ms / 1000
        self.batch_limit = batch_limit
        self._active = 0
        self.reset()

    def reset(self) -> None:
        if self._active:
            raise RuntimeError("cannot reset during a request")
        self.requests = self.rows = self.response_bytes = 0

    async def _handle(self, request: Request) -> JSONResponse:
        self.requests += 1
        self._active += 1
        try:
            try:
                ids, output = await _payload(request, self.batch_limit)
            except (ValueError, RecursionError):
                response = JSONResponse({"error": "invalid record request"}, status_code=400)
            else:
                self.rows += len(ids)
                if self._delay:
                    await asyncio.sleep(self._delay)
                try:
                    response = JSONResponse(await self._read(_query, ids, output))
                except ValueError as exc:
                    response = JSONResponse({"error": str(exc)}, status_code=400)
            self.response_bytes += len(response.body)
            return response
        finally:
            self._active -= 1

    async def _post(self, args: list[dict], output: Output | None) -> list:
        if not isinstance(args, list) or not 1 <= len(args) <= self.batch_limit:
            raise ValueError(f"expected a batch of 1 to {self.batch_limit} arguments")
        if any(not isinstance(arg, dict) or arg.keys() != {"id"} for arg in args):
            raise ValueError("each argument must contain exactly one id")
        ids = [arg["id"] for arg in args]
        _check_ids(ids, self.batch_limit)
        payload = {"ids": ids}
        if output is not None:
            payload["output"] = output.model_dump()
        response = await self._client.post("/records", json=payload)
        if response.status_code == 400:
            raise ValueError(response.json()["error"])
        response.raise_for_status()
        return response.json()

    async def fetch(self, id: int) -> dict[str, Any]:
        """Fetch one complete record by its positive integer ID."""
        return (await self.batch([{"id": id}]))[0]

    async def batch(self, args: list[dict]) -> list[dict]:
        rows = await self._post(args, None)
        if not isinstance(rows, list) or len(rows) != len(args):
            raise ValueError("unexpected record count")
        for row, arg in zip(rows, args, strict=True):
            if (not isinstance(row, dict) or row.keys() != _SELECT.keys()
                    or row["id"] != arg["id"]
                    or any(not _valid_field(k, v) for k, v in row.items())):
                raise ValueError("unexpected record shape or order")
        return rows

    async def push(self, args: list[dict], output: Output) -> list[tuple[bool, object]]:
        if not supports(output):
            raise ValueError("unsupported output")
        matches = await self._post(args, output)
        if (not isinstance(matches, list) or len(matches) > len(args)
                or (output.where is None and len(matches) != len(args))):
            raise ValueError("unexpected projection count")
        result = [(False, None)] * len(args)
        previous = -1
        for pair in matches:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("unexpected projection shape")
            ordinal, value = pair
            if (type(ordinal) is not int or not previous < ordinal < len(args)
                    or not _valid_field(output.select, value)
                    or (output.select == "id" and value != args[ordinal]["id"])):
                raise ValueError("unexpected projection value or order")
            result[ordinal] = (True, value)
            previous = ordinal
        # The client knows every ID. Check the full mask for ID predicates
        # and returned values for predicates on the projected column.
        where = output.where
        if where and where.field in ("id", output.select):
            compare = _COMPARE[where.op]
            for arg, (keep, value) in zip(args, result, strict=True):
                if where.field == "id":
                    valid = keep == compare(arg["id"], where.value)
                else:
                    valid = not keep or compare(value, where.value)
                if not valid:
                    raise ValueError("unexpected projection match")
        return result


@asynccontextmanager
async def record_service(
    path: str | Path, delay_ms: float = 0, batch_limit: int = 32
) -> AsyncIterator[RecordService]:
    """Serve one read-only SQLite snapshot on a temporary IPv4 loopback port."""
    if type(batch_limit) is not int or not 1 <= batch_limit <= _MAX_BATCH:
        raise ValueError(f"batch_limit must be between 1 and {_MAX_BATCH}")
    if type(delay_ms) not in (int, float) or not 0 <= delay_ms <= 3_600_000:
        raise ValueError("delay_ms must be between zero and one hour")
    async with _snapshot(path) as (db, read):
        query = "SELECT id, category, value, note FROM records LIMIT 0"
        await read(lambda conn: conn.execute(query).fetchall())
        async with _serve(db, read, delay_ms, batch_limit) as service:
            yield service


@asynccontextmanager
async def _serve(db, read, delay_ms, batch_limit):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        async with httpx2.AsyncClient(
            base_url=f"http://{host}:{port}", trust_env=False, timeout=delay_ms / 1000 + 5
        ) as client:
            service = RecordService(client, db, delay_ms, batch_limit, read)
            app = Starlette(routes=[Route("/records", service._handle, methods=["POST"])])
            server = _EmbeddedServer(uvicorn.Config(
                app, host=host, port=port, log_config=None, access_log=False, workers=1,
                lifespan="off", ws="none", proxy_headers=False, timeout_graceful_shutdown=2,
            ))
            task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                while not server.started:
                    if task.done():
                        raise RuntimeError("record provider stopped during startup")
                    await asyncio.sleep(0.001)
                yield service
            finally:
                server.should_exit = True
                await task
