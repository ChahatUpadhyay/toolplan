"""The five comparison arms share one DuckDB snapshot and the released runtimes."""

import asyncio
import copy
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import perf_counter_ns
from typing import Literal

import duckdb

from toolplan.bindings import mcp_bindings, native_bindings, with_bulk
from toolplan.bridge import connect_http, loopback
from toolplan.demo import plan_tool
from toolplan.optimizer import Optimizer, ReadPolicy
from toolplan.runtime import Runtime

PARTS, CAP, WIDTH = 20, 8, 8
ARMS = ("mcp", "v2_tuned", "v3", "v2_project", "mcp_query")
Metric = Literal["fare", "distance", "payment"]


@dataclass(frozen=True)
class Task:
    parts: tuple[int, ...]
    metric: Metric
    threshold: int

    def __post_init__(self):
        if not 1 <= len(self.parts) <= 256 or any(type(p) is not int or not 1 <= p <= PARTS
                                                for p in self.parts):
            raise ValueError("Invalid partitions")
        if self.metric not in ("fare", "distance", "payment") or type(self.threshold) is not int:
            raise ValueError("Invalid predicate")

    def params(self):
        return {"metric": self.metric, "threshold": self.threshold}

    def doc(self):
        return {"steps": [{"id": "stats", "tool": "read_stats", "each": list(self.parts),
                           "args": {"part": "$item", **self.params()}}],
                "output": {"source": "stats", "select": "hits"}, "concurrency": WIDTH}

    def calls(self, arm):
        if arm == "mcp":
            return [{"name": "read_stats", "arguments": {"part": p, **self.params()}} for p in self.parts]
        if arm == "mcp_query":
            return [{"name": "query", "arguments": {"parts": list(self.parts), **self.params()}}]
        return [{"name": "execute_plan", "arguments": {"plan": self.doc()}}]


def open_db(path: Path):
    return duckdb.connect(str(path.resolve(strict=True)), read_only=True,
                          config={"threads": 4, "memory_limit": "1300MB"})


class Provider:
    def __init__(self, db, size):
        if type(size) is not int or size <= 0 or size % PARTS:
            raise ValueError("size must divide into 20 equal parts")
        self.db, self.size, self.width = db, size, size // PARTS
        self._lock = Lock()
        self._closed = False
        self.reset()

    def reset(self):
        with self._lock:
            self.statements = 0
            self.ranges = 0

    def close(self):
        # Drain an in-flight query before the caller closes its connection.
        with self._lock:
            self._closed = True

    def oracle(self, task):
        # Separate truth path. Group one continuous prefix by ordinal and use
        # CASE, independent of the provider's bounded UNION ALL scans.
        if task.metric == "payment":
            predicate = "payment = ?"
        else:
            predicate = "fare >= ?" if task.metric == "fare" else "distance >= ?"
        with self._lock:
            if self._closed:
                raise RuntimeError("provider closed")
            rows = self.db.execute(f"""
                SELECT ((id-1) // ?) + 1 AS part, sum(CASE WHEN {predicate} THEN 1 ELSE 0 END)
                FROM trips WHERE id BETWEEN 1 AND ? GROUP BY 1
            """, [self.width, task.threshold, self.size]).fetchall()
        counts = dict(rows)
        if len(counts) != PARTS:
            raise ValueError("incomplete data")
        return [counts[p] for p in task.parts]

    def fetch(self, args, only_hits):
        if not 1 <= len(args) <= CAP:
            raise ValueError("request exceeds provider limit")
        sql, params = [], []
        extras = "" if only_hits else """,
            count(*) AS rides, coalesce(sum(fare),0) AS cents,
            coalesce(sum(distance),0) AS hundredths,
            count(*) FILTER(WHERE payment=1) AS card,
            count(*) FILTER(WHERE pickup=dropoff) AS same_zone"""
        for i, arg in enumerate(args):
            p = arg["part"]
            if type(p) is not int or not 1 <= p <= PARTS:
                raise ValueError("bad part")
            predicate = {"fare": "fare >= ?", "distance": "distance >= ?",
                         "payment": "payment = ?"}[arg["metric"]]
            sql.append(f"""SELECT {i} AS slot, count(*) FILTER(WHERE {predicate}) AS hits
                            {extras} FROM trips WHERE id BETWEEN ? AND ?""")
            params.extend([arg["threshold"], (p-1)*self.width+1, p*self.width])
        # DuckDB's execute returns the shared connection. Hold the lock through
        # fetchall so a different worker cannot replace our pending result.
        with self._lock:
            if self._closed:
                raise RuntimeError("provider closed")
            self.statements += 1
            self.ranges += len(args)
            cursor = self.db.execute(" UNION ALL ".join(sql) + " ORDER BY slot", params)
            keys = [col[0] for col in cursor.description[1:]]
            rows = cursor.fetchall()
        if len(rows) != len(args) or any(row[0] != i for i, row in enumerate(rows)):
            raise ValueError("unexpected partition coverage or order")
        return [dict(zip(keys, row[1:], strict=True)) for row in rows]

    async def read_stats(self, part: int, metric: Metric, threshold: int) -> dict[str, int]:
        """Read a numbered partition. hits counts fare cents >= threshold, distance in hundredths
        of a mile >= threshold, or payment code equal to threshold. Other fields are totals."""
        args = [dict(part=part, metric=metric, threshold=threshold)]
        return (await asyncio.to_thread(self.fetch, args, False))[0]

    def batch(self, args):
        return self.fetch(args, False)

    def push(self, args, output):
        return [(True, row["hits"]) for row in self.fetch(args, True)]

    async def query(self, parts: list[int], metric: Metric, threshold: int) -> dict[str, list[int]]:
        """Return hits in input order. Compare fare in cents or distance in hundredths of a mile
        using >= threshold. For payment use equality. Retain duplicate partitions."""
        task = Task(tuple(parts), metric, threshold)
        ids = list(dict.fromkeys(parts))
        hits = {}
        for start in range(0, len(ids), CAP):
            group = ids[start:start+CAP]
            args = [dict(part=p, **task.params()) for p in group]
            rows = await asyncio.to_thread(self.fetch, args, True)
            for p, row in zip(group, rows, strict=True):
                hits[p] = row["hits"]
        return {"value": [hits[p] for p in parts]}


def bindings(source, projected=False):
    # A second, query-specific v2 control computes only hits, even for singleton tails.
    async def read_stats(part: int, metric: Metric, threshold: int) -> dict[str, int]:
        args = [dict(part=part, metric=metric, threshold=threshold)]
        return (await asyncio.to_thread(source.fetch, args, True))[0]
    native = native_bindings([read_stats if projected else source.read_stats], reads={"read_stats"})
    bulk = (lambda args: source.fetch(args, True)) if projected else source.batch
    native["read_stats"] = with_bulk(native["read_stats"], bulk, limit=CAP)
    return native


async def tuned_v2(runtime, doc):
    # Specialized host knows it is safe to coalesce this single read-only map.
    parts = doc["steps"][0]["each"]
    ids = list(dict.fromkeys(parts))
    hits = {}
    for i in range(0, len(ids), CAP):
        chunk = ids[i:i+CAP]
        part_doc = copy.deepcopy(doc)
        part_doc["steps"][0]["each"] = chunk
        reply = await runtime.compile(part_doc).run()
        hits.update(zip(chunk, reply.value, strict=True))
    return [hits[p] for p in parts]


class Harness:
    def __init__(self, source, client):
        native = bindings(source)
        reads = {"read_stats"}
        mcp = mcp_bindings(client, allowed=reads, reads=reads)["read_stats"]
        policy = ReadPolicy(f"tlc/{source.size}", source.push,
                            lambda out: out.select == "hits" and out.where is None, CAP, (("mcp", mcp),))
        self.v3 = Optimizer(native, policies={"read_stats": policy})
        self.v2 = {"v2_tuned": Runtime(native), "v2_project": Runtime(bindings(source, True))}
        self.source, self.client = source, client

    def catalog(self, arm):
        names = ["read_stats"] if arm == "mcp" else (
            ["query"] if arm == "mcp_query" else ["read_stats", "execute_plan"])
        return [self.client.tools[name] for name in names]

    async def trial(self, arm, task, expected, calls=None):
        if arm not in ARMS:
            raise ValueError(arm)
        calls = task.calls(arm) if calls is None else calls
        client, source = self.client, self.source
        source.reset()
        before = client.counts.copy()
        route, results = arm, []
        start = perf_counter_ns()
        if arm == "mcp":
            for i in range(0, len(calls), WIDTH):
                results.extend(await asyncio.gather(*(
                    client.call(c["name"], c["arguments"]) for c in calls[i:i+WIDTH]
                )))
            answer = [row["hits"] for row in results]
        elif arm == "mcp_query":
            results = [await client.call("query", calls[0]["arguments"])]
            answer = results[0]["value"]
        else:
            doc = calls[0]["arguments"]["plan"]
            if arm == "v3":
                execution = await self.v3.compile(doc).run()
                answer = execution.value
                route = execution.decisions[0].route
            else:
                answer = await tuned_v2(self.v2[arm], doc)
            results = [{"value": answer, "operations": {"read_stats": len(task.parts)}}]
        ns = perf_counter_ns() - start
        n = len(task.parts) if arm == "mcp" else len(set(task.parts))
        trips = n if route == "mcp" else int(arm == "mcp_query")
        statements = n if route in ("scalar", "mcp") else (n + CAP - 1) // CAP
        if (answer != expected or source.ranges != n or source.statements != statements
                or (client.counts - before).total() != trips):
            raise AssertionError(f"answer or physical traffic mismatch on {arm} with {route}")
        return {"ns": ns, "route": route, "mcp": trips, "sql": source.statements,
                "ranges": source.ranges}, results


@asynccontextmanager
async def session(db, size):
    source = Provider(db, size)
    execute = plan_tool(Runtime(bindings(source)))
    try:
        async with loopback([source.read_stats, source.query, execute]) as url, connect_http(url) as client:
            yield Harness(source, client)
    finally:
        await asyncio.to_thread(source.close)
