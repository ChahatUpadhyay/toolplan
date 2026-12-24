"""Compare whole-table range aggregates on one read-only SQLite snapshot."""

import asyncio
import random
from collections import Counter
from pathlib import Path
from time import perf_counter_ns

from .benchmark import _summary
from .bindings import native_bindings, with_bulk
from .bridge import connect_http, loopback
from .optimizer import Optimizer, ReadPolicy
from .runtime import Runtime
from .routing import RouteSelector
from .source import _snapshot


_BLOCKS = 32
_WIDTH = 8
_ROUTES = ("mcp_tools", "v2", "v3")


def _truth(db, threshold):
    rows, first, last, total = db.execute(
        "SELECT count(*), min(id), max(id), sum(value < ?) FROM records", (threshold,)
    ).fetchone()
    if rows < _BLOCKS or first != 1 or last != rows:
        raise ValueError("scan requires at least 32 dense IDs starting at 1")
    # An independent GROUP BY assigns each match to a zero-based block. Keep
    # explicit zeros so missing, duplicated or reordered blocks fail validation.
    counts = [0] * _BLOCKS
    for block, matches in db.execute(
        "SELECT ((id - 1) * ?) / ?, count(*) FROM records WHERE value < ? GROUP BY 1",
        (_BLOCKS, rows, threshold),
    ):
        counts[block] = matches
    return rows, counts, total


class _Scan:
    def __init__(self, read, rows, threshold):
        self._read = read
        bounds = [(i * rows + _BLOCKS - 1) // _BLOCKS for i in range(_BLOCKS + 1)]
        self.args = [{"lo": a + 1, "hi": b, "threshold": threshold}
                     for a, b in zip(bounds, bounds[1:])]
        self.expected = Counter((r["lo"], r["hi"], threshold) for r in self.args)
        self.visited = Counter()
        self.statements = 0

    def _query(self, db, args, projected):
        # Each SELECT walks one disjoint PRIMARY KEY range. UNION ALL combines
        # the aggregates, never the underlying rows. Bind all input parameters.
        metrics = "count(*) FILTER (WHERE value < ?) AS matches"
        if not projected:
            metrics += ", count(*) AS n, min(value) AS minimum, max(value) AS maximum, sum(value) AS total"
        parts, parameters = [], []
        for i, arg in enumerate(args):
            key = (arg["lo"], arg["hi"], arg["threshold"])
            if key not in self.expected:
                raise ValueError("unexpected scan window")
            self.visited[key] += 1
            parts.append(f"SELECT {i} AS ordinal, {metrics} FROM records WHERE id BETWEEN ? AND ?")
            parameters.extend((arg["threshold"], arg["lo"], arg["hi"]))
        self.statements += 1
        rows = db.execute(" UNION ALL ".join(parts) + " ORDER BY ordinal", parameters).fetchall()
        if len(rows) != len(args) or any(row["ordinal"] != i for i, row in enumerate(rows)):
            raise ValueError("unexpected scan coverage or order")
        return rows

    async def read_stats(self, lo: int, hi: int, threshold: int) -> dict[str, int]:
        """Summarize a closed ID range and count values strictly below threshold."""
        return (await self.batch([{"lo": lo, "hi": hi, "threshold": threshold}]))[0]

    async def batch(self, args):
        rows = await self._read(self._query, args, False)
        return [{key: row[key] for key in row.keys() if key != "ordinal"} for row in rows]

    async def push(self, args, output):
        rows = await self._read(self._query, args, True)
        return [(True, row["matches"]) for row in rows]


async def measure_scans(path: Path, threshold: int, runs: int = 5, seed: int = 42) -> dict:
    """Measure warm, interleaved runs after three passes per eligible v3 route.

    MCP groups up to eight HTTP calls at a time. Every route uses the same
    SQLite connection and a single SQL worker. Calibration,
    truth queries, discovery, compilation and correctness checks are untimed.
    """
    if type(runs) is not int or runs < 1 or type(threshold) is not int:
        raise ValueError("expected positive runs and an integer threshold")
    rng = random.Random(seed)
    async with _snapshot(path) as (_, read):
        rows, counts, total = await read(_truth, threshold)
        scan = _Scan(read, rows, threshold)
        doc = {
            "steps": [{"id": "stats", "tool": "read_stats", "each": scan.args,
                       "args": {key: f"$item.{key}" for key in scan.args[0]}}],
            "output": {"source": "stats", "select": "matches"}, "concurrency": _WIDTH,
        }
        tools = native_bindings([scan.read_stats], reads={"read_stats"})
        tools["read_stats"] = with_bulk(tools["read_stats"], scan.batch, limit=_BLOCKS)
        policy = ReadPolicy(scope=f"snapshot:{path.name}", push=scan.push, limit=_BLOCKS,
                            supports=lambda out: out.select == "matches" and out.where is None)
        v2 = Runtime(tools).compile(doc)
        v3 = Optimizer(tools, policies={"read_stats": policy},
                       selector=RouteSelector(explore=True)).compile(doc)

        async with loopback([scan.read_stats]) as url, connect_http(url) as bridge:
            setup = dict(bridge.counts)

            async def once(route, force=None):
                scan.statements = 0
                scan.visited.clear()
                before = bridge.counts.copy()
                start = perf_counter_ns()
                if route == "mcp_tools":
                    chosen, answer = "scalar", []
                    for i in range(0, _BLOCKS, _WIDTH):
                        results = await asyncio.gather(*(
                            bridge.call("read_stats", arg) for arg in scan.args[i:i + _WIDTH]
                        ))
                        answer.extend(r["matches"] for r in results)
                elif route == "v2":
                    chosen, answer = "batch", (await v2.run()).value
                else:
                    result = await v3.run(force=force)
                    chosen, answer = result.decisions[0].route, result.value
                matched = sum(answer)
                elapsed = perf_counter_ns() - start
                requests = bridge.counts - before
                if (answer != counts or matched != total or scan.visited != scan.expected
                        or scan.statements != (_BLOCKS if chosen == "scalar" else 1)
                        or requests != Counter({"tools/call": _BLOCKS if route == "mcp_tools" else 0})):
                    raise AssertionError(f"{route} scan coverage, result or request mismatch")
                return {"ns": elapsed, "mcp": requests.total(), "sql": scan.statements,
                        "chosen": chosen}

            calibration = {name: [] for name in ("scalar", "batch", "push")}
            start = perf_counter_ns()
            for _ in range(3):
                for choice in rng.sample(list(calibration), len(calibration)):
                    trial = await once("v3", force=choice)
                    calibration[choice].append(trial["ns"])
            v3.selector.freeze()
            calibration_ms = (perf_counter_ns() - start) / 1e6
            samples = {name: [] for name in _ROUTES}
            for iteration in range(-1, runs):
                for route in rng.sample(_ROUTES, len(_ROUTES)):
                    trial = await once(route)
                    if iteration >= 0:
                        samples[route].append(trial)

    summary = [{"route": name, "mcp": trials[0]["mcp"], "sql": trials[0]["sql"],
                "routes": dict(Counter(trial["chosen"] for trial in trials)),
                **_summary([trial["ns"] for trial in trials])} for name, trials in samples.items()]
    return {"rows": rows, "blocks": _BLOCKS, "threshold": threshold, "counts": counts,
            "total": total, "runs": runs, "warmups": 1, "seed": seed, "setup": setup,
            "protocol": bridge.protocol, "calibration_ms": calibration_ms,
            "calibration": calibration, "summary": summary, "samples": samples}
