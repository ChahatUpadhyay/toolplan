"""A synthetic read-only API over pooled HTTP/1.1. capture() binds loopback only.

An approved external trial can construct StockClient with an exact HTTPS allowlist
and a host-owned credential callback. The evidence harness never takes a URL.
"""

import asyncio
from collections import Counter
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
import json
import math
import os
import random
import re
from time import perf_counter_ns, time
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx2

from toolplan import Authorization, Limits, PageLimits, ReadPolicy, Toolplan, with_retries
from toolplan.bindings import native_bindings, with_bulk
from toolplan.resilience import TransientReadError
from toolplan.tokens import replay
from .token_cache import prepare

CAP = 32
PATH = "/v1/stock"
ARMS = ("scalar", "direct", "relay")
REVISION = "stock-v1"


def _body(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode()


def _sha(data):
    return sha256(data).hexdigest()


def _valid(ids):
    return (type(ids) is list and 1 <= len(ids) <= CAP
            and all(type(i) is int and 1 <= i <= 4096 for i in ids))


@dataclass(frozen=True, slots=True)
class Credential:
    token: str = field(repr=False)
    expires_at: float


class StockClient:
    """One fixed route per pool. Credentials never enter tool arguments or metrics."""

    def __init__(self, endpoint, *, approved, credential, loopback=False):
        if (type(endpoint) is not str or type(approved) not in (set, frozenset)
                or endpoint not in approved or not callable(credential)):
            raise PermissionError("Endpoint or credential source denied")
        url = urlsplit(endpoint)
        if loopback is True:
            valid = re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}/v1/stock", endpoint)
        else:
            valid = re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?/v1/stock", endpoint)
        if not valid or not url.hostname or url.port == 0:
            raise PermissionError("Endpoint denied")
        self._endpoint = endpoint
        self._credential = credential
        self._client = httpx2.AsyncClient(trust_env=False, follow_redirects=False, timeout=5,
                                          limits=httpx2.Limits(max_connections=8, max_keepalive_connections=8))
        self.attempts = []

    async def __aenter__(self):
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *args):
        await self._client.__aexit__(*args)

    def _token(self):
        try:
            c = self._credential()
            if (isinstance(c, Credential) and type(c.expires_at) in (int, float)
                    and math.isfinite(c.expires_at) and c.expires_at > time()
                    and re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,4096}", c.token)):
                return c.token
        except Exception:
            pass
        raise PermissionError("Credential unavailable or expired")

    async def _send(self, body):
        headers = {"Authorization": "Bearer " + self._token(), "Content-Type": "application/json",
                   "Accept-Encoding": "identity"}
        event = {"status": 0, "request_bytes": len(body), "response_bytes": 0}
        self.attempts.append(event)
        data = bytearray()
        try:
            async with self._client.stream("POST", self._endpoint, content=body, headers=headers) as res:
                event["status"] = res.status_code
                async for chunk in res.aiter_raw():
                    event["response_bytes"] += len(chunk)
                    if event["response_bytes"] > 65536:
                        raise ValueError("Response too large")
                    data.extend(chunk)
                if res.status_code == 429 and res.headers.get("Retry-After") != "0":
                    raise RuntimeError("Request deferred by provider")
                return res.status_code, bytes(data)
        except (httpx2.RemoteProtocolError, httpx2.ReadError):
            return 0, b""
        except httpx2.HTTPError:
            pass
        raise RuntimeError("Provider connection failed")

    async def fetch(self, ids):
        if not _valid(ids):
            raise ValueError("Invalid stock request")
        status, body = await self._send(_body(ids))
        if status in (0, 429, 502):
            raise TransientReadError("Retryable read")
        if status in (401, 403):
            raise PermissionError("Access denied")
        if status != 200:
            raise RuntimeError("Unexpected provider status")
        try:
            rows = json.loads(body)
        except (ValueError, RecursionError):
            rows = None
        if (type(rows) is not list or len(rows) != len(ids)
                or any(type(r) is not dict or r.keys() != {"id", "units", "note"}
                       or type(r["id"]) is not int or r["id"] != key
                       or type(r["units"]) is not int or not 0 <= r["units"] <= 100
                       or type(r["note"]) is not str or len(r["note"]) > 1024
                       for key, r in zip(ids, rows))):
            raise ValueError("Invalid or misordered provider response")
        return rows


def _stock():
    value = 3
    for _ in range(4096):
        value = (value + 17) % 101
        yield value


STOCK = tuple(_stock())
# Disposable, deliberately non-secret loopback labels. No ambient credentials.
_LOCAL = "fixture-stock"
_RELAY = "fixture-relay"


def _local(endpoint, token):
    return StockClient(endpoint, approved={endpoint}, loopback=True,
                       credential=lambda: Credential(token, time() + 60))


class _Server:
    """Minimal loopback fixture for fixed-length requests and physical disconnects."""

    def __init__(self, note_bytes=32, upstream=None):
        self.upstream = upstream
        self.note = "x" * note_bytes
        self.fault = None
        self.log = []
        self.connections = 0
        self.writers = set()

    async def serve(self, body, auth):
        if auth != "Bearer " + (_RELAY if self.upstream else _LOCAL):
            return 403, b"{}"
        ids = json.loads(body)
        if not _valid(ids):
            return 400, b"{}"
        if self.upstream:
            status, reply = await self.upstream._send(body)
            return status or 502, reply
        fault, self.fault = self.fault, None
        if fault == "429":
            return 429, b"{}"
        if fault == "disconnect":
            return 0, b""
        return 200, _body([{"id": i, "units": STOCK[i-1], "note": self.note} for i in ids])

    async def handle(self, reader, writer):
        self.connections += 1
        connection = self.connections
        self.writers.add(writer)
        try:
            while await reader.readline() == b"POST /v1/stock HTTP/1.1\r\n":
                headers = {}
                while line := (await reader.readline()).strip():
                    key, _, value = line.decode("ascii").partition(":")
                    headers[key.lower()] = value.strip()
                size = int(headers["content-length"])
                if not 0 < size <= 1024:
                    return
                body = await reader.readexactly(size)
                status, reply = await self.serve(body, headers.get("authorization"))
                self.log.append({"status": status, "request_bytes": size, "response_bytes": len(reply),
                                 "connection": connection, "request_sha256": _sha(body),
                                 "response_sha256": _sha(reply)})
                if not status:
                    return  # Socket closes before the client receives any response.
                retry = "Retry-After: 0\r\n" if status == 429 else ""
                writer.write((f"HTTP/1.1 {status} Result\r\nContent-Length: {len(reply)}\r\n"
                              f"Content-Type: application/json\r\n{retry}\r\n").encode() + reply)
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError, ValueError, KeyError):
            return
        finally:
            writer.close()
            self.writers.discard(writer)

    @asynccontextmanager
    async def listen(self):
        server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            try:
                yield f"http://127.0.0.1:{port}{PATH}"
            finally:
                for writer in tuple(self.writers):
                    writer.close()


async def preflight():
    """No scored timers start until credential and cap checks pass."""
    server = _Server()
    async with server.listen() as url:
        async with StockClient(url, approved={url}, loopback=True,
                               credential=lambda: Credential(_LOCAL, 1)) as expired:
            try:
                await expired.fetch([1])
            except PermissionError:
                if expired.attempts or server.log:
                    raise AssertionError("Expired credential dispatched")
            else:
                raise AssertionError("Expired credential accepted")
        async with _local(url, "denied") as denied:
            try:
                await denied.fetch([1])
            except PermissionError:
                pass
            else:
                raise AssertionError("Denied credential accepted")
        async with _local(url, _LOCAL) as client:
            await client._send(_body(list(range(1, CAP + 2))))
    if [r["status"] for r in server.log] != [403, 400]:
        raise AssertionError("Grant or batch check failed")
    return {"expired_requests": 0, "denied_status": 403, "oversized_status": 400}


def schedule():
    gen, order = random.Random(40101), random.Random(40102)
    cases = []
    for n in (1, 31, 32, 33, 96, 256):
        ids = gen.sample(range(1, 4097), n)
        cases.append((str(n), ids, 8, 32, None))
    ids = gen.sample(range(1, 4097), 12) * 8
    gen.shuffle(ids)
    cases.extend([("duplicates", ids, 8, 32, None), ("large", cases[4][1], 8, 1024, None),
                  ("serial", cases[4][1], 1, 32, None), ("429", cases[3][1], 8, 32, "429"),
                  ("disconnect", cases[3][1], 8, 32, "disconnect")])
    return [{"case": case, "ids": ids, "concurrency": limit, "note_bytes": size, "fault": fault,
             "arms": order.sample(ARMS, len(ARMS)), "expected": _expected(ids)}
            for case, ids, limit, size, fault in cases]


def _expected(ids):
    return [i for i in ids if (i * 17 + 3) % 101 < 30]


def _app(client, case):
    async def lookup(id: int) -> dict:
        return (await client.fetch([id]))[0]

    async def bulk(rows):
        return await client.fetch([r["id"] for r in rows])

    grant = Authorization("fixture", {"lookup"}, "stock", REVISION,
                          lambda _, name, args: _valid([args["id"]]))
    app = Toolplan(authorization=grant, limits=Limits(max_concurrency=case["concurrency"]))
    binding = native_bindings([lookup], reads={"lookup"})["lookup"]
    return app.bind(with_retries(with_bulk(binding, bulk, limit=CAP)), policy=ReadPolicy(REVISION))


def _prompt(ids):
    return ("Read the stock for these IDs and return IDs with units below 30 in input order, "
            "preserving duplicates. " + _body(ids).decode())


def _request(tag, case):
    return {"v": tag, "s": [[0, {"id": "$"}, case["ids"]]],
            "o": [0, "id", ["units", "lt", 30]], "c": case["concurrency"]}


def _oracle_rows(ids, case):
    return [{"id": i, "units": (i * 17 + 3) % 101, "note": "x" * case["note_bytes"]} for i in ids]


def _recount(case, arm):
    """Rebuild model messages from the independent oracle, without opening a socket."""
    app = _app(None, case)
    ids, answer = case["ids"], _expected(case["ids"])
    if arm == "scalar":
        tools = app.catalog()
        wave = [("lookup", {"id": row["id"]}, row) for row in _oracle_rows(ids, case)]
    else:
        session = app.session("lookup")
        tools = session.tools()
        page = {"source": session.tag + ".0", "value": answer, "truncated": False}
        wave = [("plan", _request(session.tag, case), page)]
    return replay(_prompt(ids), tools, [wave], answer)


def _wire(log):
    return Counter((r["status"], r["request_bytes"], r["response_bytes"]) for r in log)


def _metrics(origin, relay):
    return {"provider_attempts": len(origin), "retries": sum(r["status"] != 200 for r in origin),
            "connections": len({r["connection"] for r in origin}),
            **{f"{label}_{key}_bytes": sum(row[f"{key}_bytes"] for row in log)
               for label, log in (("provider", origin), ("relay", relay)) for key in ("request", "response")}}


async def sample(case, arm):
    origin, relay = _Server(case["note_bytes"]), None
    ids, limit = case["ids"], case["concurrency"]
    async with AsyncExitStack() as stack:
        enter = stack.enter_async_context
        url = await enter(origin.listen())
        provider = client = await enter(_local(url, _LOCAL))
        if arm == "relay":
            relay = _Server(upstream=provider)
            client = await enter(_local(await enter(relay.listen()), _RELAY))
        app = _app(client, case)
        session = await enter(app.session("lookup", pages=PageLimits(max_items=256)))
        request = _request(session.tag, case)
        capacity = asyncio.Semaphore(limit)

        async def scalar(key):
            async with capacity:
                return await app.call("lookup", id=key)

        # Prime exactly one connection on every leg. Exclude its counters.
        await client.fetch([1])
        origin.log.clear()
        provider.attempts.clear()
        if relay:
            relay.log.clear()
            client.attempts.clear()
        origin.fault = case["fault"]

        async with asyncio.timeout(30):
            start = perf_counter_ns()
            if arm == "scalar":
                rows = await asyncio.gather(*(scalar(key) for key in ids))
                answer = [r["id"] for r in rows if r["units"] < 30]
            else:
                page = await session.run(request)
                if page["truncated"]:
                    raise AssertionError("Missing result")
                answer = page["value"]
            elapsed = perf_counter_ns() - start

        if (_wire(provider.attempts) != _wire(origin.log)
                or (relay and _wire(client.attempts) != _wire(relay.log))
                or (arm != "scalar" and session.last_report.attempts != len(origin.log))):
            raise AssertionError("Server and client counts differ")
        if arm == "scalar":
            tools = app.catalog()
            wave = [("lookup", {"id": key}, row) for key, row in zip(ids, rows, strict=True)]
        else:
            tools = session.tools()
            wave = [("plan", request, page)]
        tokens = replay(_prompt(ids), tools, [wave], answer)
        other = relay.log if relay else []
        row = {"case": case["case"], "arm": arm, "elapsed_ns": elapsed,
               "answer": answer, "tokens": tokens, "origin_log": origin.log, "relay_log": other,
               **_metrics(origin.log, other)}
        check_sample(case, row)
        return row


def check_sample(case, row):
    """Check observed per-leg payloads against a separately generated scalar oracle."""
    arm, ids = row["arm"], case["ids"]
    if arm == "scalar":
        chunks = [[i] for i in ids]
    else:
        distinct = list(dict.fromkeys(ids))
        chunks = [distinct[start:start + CAP] for start in range(0, len(distinct), CAP)]

    expected = Counter()
    for chunk in chunks:
        body, response = _body(chunk), _body(_oracle_rows(chunk, case))
        expected[_sha(body), len(body), _sha(response), len(response)] += 1
    origin, relay = row["origin_log"], row["relay_log"]
    if (arm not in ARMS or row["case"] != case["case"] or row["answer"] != _expected(ids)
            or row["elapsed_ns"] <= 0 or bool(relay) != (arm == "relay")
            or any(row[k] != v for k, v in _metrics(origin, relay).items())):
        raise AssertionError("Answer, route or accounting mismatch")
    for log in ([origin, relay] if relay else [origin]):
        good = Counter((e["request_sha256"], e["request_bytes"], e["response_sha256"],
                        e["response_bytes"]) for e in log if e["status"] == 200)
        if good != expected or not any(e["connection"] == 1 for e in log):
            raise AssertionError("Request or response body changed, or connection never reused")
        bad = [e for e in log if e["status"] != 200]
        fault = case["fault"]
        if len(bad) != int(bool(fault)):
            raise AssertionError("Unexpected retry count")
        if fault:
            status = 429 if fault == "429" else (0 if log is origin else 502)
            error_body = b"{}" if status == 429 else b""
            if (bad[0]["status"] != status or bad[0]["response_sha256"] != _sha(error_body)
                    or bad[0]["response_bytes"] != len(error_body)
                    or not any(pair[:2] == (bad[0]["request_sha256"], bad[0]["request_bytes"])
                               for pair in expected)):
                raise AssertionError("Unexpected fault or retry payload")
    if relay and ({r["request_sha256"] for r in relay if r["status"] != 200}
                  != {r["request_sha256"] for r in origin if r["status"] != 200}):
        raise AssertionError("Relay exchanged a different request")


def check(data):
    if (data["schedule"] != schedule() or data["revision"] != REVISION
            or data["dataset_sha256"] != _sha(_body(STOCK))
            or data["preflight"] != {"expired_requests": 0, "denied_status": 403,
                                     "oversized_status": 400}):
        raise AssertionError("Changed schedule, snapshot or preflight")
    planned = [(case, arm) for case in data["schedule"] for arm in case["arms"]]
    with patch.dict(os.environ, TIKTOKEN_CACHE_DIR=str(prepare())):
        for (case, arm), row in zip(planned, data["samples"], strict=True):
            if row["arm"] != arm or row["tokens"] != _recount(case, arm):
                raise AssertionError("Changed arm order or replay")
            check_sample(case, row)


async def capture(*, progress=None):
    data = {"revision": REVISION, "dataset_sha256": _sha(_body(STOCK)), "preflight": await preflight(),
            "schedule": schedule(), "samples": [], "batch_cap": CAP, "transport": "loopback HTTP/1.1",
            "accounting": "HTTP body bytes on each leg. HTTP headers and transport framing excluded.",
            "timer": "Submission through selected answer. Excludes connection prime, oracle and replay.",
            "tokens": "Fresh o200k_base. One scalar wave or one compact action and its result, then answer."}
    with patch.dict(os.environ, TIKTOKEN_CACHE_DIR=str(prepare())):
        if progress:
            progress(data)
        for case in data["schedule"]:
            for arm in case["arms"]:
                data["active"] = [case["case"], arm]
                data["samples"].append(await sample(case, arm))
            if progress:
                progress(data)
    del data["active"]
    check(data)
    return data
