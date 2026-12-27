"""Independent SQLite diagnostic on the complete minute-level UCI power archive.

The importer keeps missing values. A second parser computes exact source counts
without consulting SQLite. Only aggregate results and replay inputs leave the
disposable directory.
"""

from collections import Counter
from contextlib import closing
import csv
from decimal import Decimal
import hashlib
from io import TextIOWrapper
import json
from pathlib import Path
import random
import sqlite3
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from zipfile import ZipFile

from toolplan import Authorization, Limits, PageLimits, ReadPolicy, Toolplan
from toolplan.datasets import SOURCES
from toolplan.tokens import ENCODING_NAME, replay
from .provenance import fingerprint


SOURCE = SOURCES["power"]
MEMBER = "household_power_consumption.txt"
THRESHOLDS = (0, 300, 1_000, 3_000, 1_000_000)
ARMS = ("compact", "dedicated")
HOURS = list(range(24))
CASES = {f"{shape}-{minimum}": (hours, minimum)
         for minimum in THRESHOLDS
         for shape, hours in (("ordered", HOURS), ("repeated", HOURS + HOURS[::-1]))}
CASES.update(empty=([], 300), absent=([0, 24, 23], 300))
COLUMNS = [b"Date", b"Time", b"Global_active_power"]


def schedule():
    rng = random.Random(40102)
    return [{"trial": trial, "task": name, "arms": rng.sample(ARMS, 2)}
            for trial in range(3) for name in rng.sample(list(CASES), len(CASES))]


def _watts(raw):
    if raw in (b"", b"?"):
        return None
    whole, dot, fraction = raw.partition(b".")
    if (not whole.isdigit() or (dot and not fraction.isdigit())
            or fraction[3:].strip(b"0")):
        raise ValueError("Expected nonnegative whole watts")
    return int(whole) * 1_000 + int((fraction + b"000")[:3])


def _records(archive):
    with archive.open(MEMBER) as stream:
        if next(stream).split(b";")[:3] != COLUMNS:
            raise ValueError("Unexpected power columns")
        for line in stream:
            if line in (b"\n", b"\r\n"):
                continue
            _, clock, raw, _ = line.split(b";", 3)
            yield int(clock.partition(b":")[0]), _watts(raw)


def _reference(archive):
    """Independent delimited-text parser and exact decimal conversion."""
    hist = [Counter() for _ in HOURS]
    with archive.open(MEMBER) as raw, TextIOWrapper(raw, encoding="ascii", newline="") as stream:
        records = csv.reader(stream, delimiter=";")
        fields = next(records)
        clock, active = fields.index("Time"), fields.index("Global_active_power")
        for row in records:
            if not row:
                continue
            hour = int(row[clock].split(":")[0])
            item = row[active]
            watts = None
            if item not in ("", "?"):
                scaled = Decimal(item) * 1000
                if scaled != scaled.to_integral_value() or scaled < 0:
                    raise ValueError("Nonintegral measurement")
                watts = int(scaled)
            hist[hour][watts] += 1
    return hist


def _digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _prepare(archive, target, expected_hash, expected_rows):
    with archive.open("rb") as raw:
        if hashlib.file_digest(raw, "sha256").hexdigest() != expected_hash:
            raise ValueError("Power archive hash mismatch")
        raw.seek(0)
        with ZipFile(raw) as z, closing(sqlite3.connect(target)) as db:
            if z.namelist() != [MEMBER]:
                raise ValueError("Unexpected archive inventory")
            started = perf_counter_ns()
            with db:
                db.execute("CREATE TABLE power(hour INTEGER NOT NULL CHECK(hour BETWEEN 0 AND 23), "
                           "watts INTEGER CHECK(watts >= 0)) STRICT")
                db.executemany("INSERT INTO power VALUES (?,?)", _records(z))
                db.execute("CREATE INDEX power_cover ON power(hour,watts)")
            import_ns = perf_counter_ns() - started
            started = perf_counter_ns()
            hist = _reference(z)
            rows = sum(counts.total() for counts in hist)
            if rows != expected_rows:
                raise ValueError("Wrong minute count")
            # Verify every bucket of the full frequency distribution, including NULL.
            observed = [Counter() for _ in HOURS]
            for hour, watts, n in db.execute("SELECT hour,watts,count(*) FROM power GROUP BY hour,watts"):
                observed[hour][watts] = n
            if observed != hist:
                raise ValueError("SQLite import disagrees with independent source parser")
            verify_ns = perf_counter_ns() - started
    return hist, {"sqlite": sqlite3.sqlite_version, "archive_sha256": expected_hash,
                  "database_sha256": _digest(target), "rows": rows,
                  "rows_by_hour": [h.total() for h in hist],
                  "nulls_by_hour": [h[None] for h in hist], "nulls": sum(h[None] for h in hist),
                  "import_index_ns": import_ns, "oracle_verify_ns": verify_ns}


def tasks(hist):
    totals = {t: {h: sum(n for w, n in dist.items() if w is not None and w >= t)
                  for h, dist in enumerate(hist) if dist} for t in THRESHOLDS}
    return {name: {"hours": hours, "minimum": threshold,
                   "answer": [totals[threshold].get(h) for h in hours],
                   "prompt": (f"Count nonmissing readings of at least {threshold} watts "
                              f"for each requested hour {hours}. Preserve order and duplicates. "
                              "Return null for absent hours and 0 for existing hours without matches.")}
            for name, (hours, threshold) in CASES.items()}


class Reader:
    def __init__(self, db):
        self.db = db
        self.sql = 0
        self.route = None
        self.buckets = []
        db.set_trace_callback(self._trace)

    def _trace(self, statement):
        self.sql += 1

    def _query(self, hours, minimum):
        self.buckets = list(dict.fromkeys(hours))
        if not self.buckets:
            return []
        slots = ",".join("?" for _ in self.buckets)
        # Include every present group. A WHERE filter on watts would erase zero matches.
        counts = dict(self.db.execute(
            "SELECT hour, COUNT(CASE WHEN watts>=? THEN 1 END) FROM power "
            f"WHERE hour IN ({slots}) GROUP BY hour", [minimum, *self.buckets]))
        return [counts.get(hour) for hour in hours]

    async def count_hour(self, hour: int, minimum: int) -> dict[str, int | None]:
        self.route = "scalar"
        return {"hits": self._query([hour], minimum)[0]}

    async def count_by_hour(self, hours: list[int], minimum: int) -> list[int | None]:
        self.route = "dedicated"
        return self._query(hours, minimum)

    async def push(self, rows, output):
        self.route = "push"
        if output.select != "hits" or output.where or len({r["minimum"] for r in rows}) != 1:
            raise ValueError("Expected a single hit-count projection")
        counts = self._query([r["hour"] for r in rows], rows[0]["minimum"])
        return [(True, value) for value in counts]


def session(reader, arm, revision):
    def allowed(_, name, args):
        hours = args["hours"] if name == "count_by_hour" else [args["hour"]]
        return (args["minimum"] in THRESHOLDS and len(hours) <= 48
                and all(0 <= h <= 24 for h in hours))

    tool = "count_hour" if arm == "compact" else "count_by_hour"
    grant = Authorization("fixture", {tool}, "hourly-aggregates", revision, allowed)
    app = Toolplan(authorization=grant, max_calls=48,
                   limits=Limits(max_attempts=1, max_concurrency=1))
    if arm == "compact":
        policy = ReadPolicy(revision, push=reader.push, limit=32,
                            supports=lambda out: out.select == "hits" and out.where is None)
        app.register(reader.count_hour, read_only=True, policy=policy)
    else:
        app.register(reader.count_by_hour, read_only=True)
    return app.session(tool, pages=PageLimits(max_items=48))


def action(task, arm, case):
    if arm == "compact":
        return "plan", {"v": task.tag,
                        "s": [[0, {"hour": "$", "minimum": case["minimum"]}, case["hours"]]],
                        "o": [0, "hits"]}
    return "count_by_hour", {"hours": case["hours"], "minimum": case["minimum"]}


async def sample(task, arm, reader, case, tools):
    name, args = action(task, arm, case)
    reader.sql, reader.route, reader.buckets = 0, None, []
    start = perf_counter_ns()
    if arm == "compact":
        page = await task.run(args)
    else:
        page = await task.call(name, **args)
    elapsed = perf_counter_ns() - start
    report = task.last_report
    hours = case["hours"]
    route = "dedicated" if arm == "dedicated" else ("push" if hours else None)
    if (page["truncated"] or page["value"] != case["answer"] or reader.route != route
            or reader.sql != int(bool(hours)) or reader.buckets != list(dict.fromkeys(hours))
            or report.attempts != int(route is not None) or report.outcomes != ("completed",)):
        raise AssertionError("Unexpected result, route, query count or coverage")
    waves = [[[name, args, page]]]
    return {"ns": elapsed, "sql": reader.sql, "buckets": len(reader.buckets),
            "route": route, "provider_calls": report.attempts, "provider_bytes": report.returned_bytes,
            "page_bytes": len(json.dumps(page, separators=(",", ":")).encode()),
            "waves": waves, "tokens": replay(case["prompt"], tools, waves, case["answer"])}


async def measure(path, hist, revision, progress=None):
    cases, order = tasks(hist), schedule()
    uri = path.resolve().as_uri() + "?mode=ro"
    samples = []
    with closing(sqlite3.connect(uri, uri=True)) as left, closing(sqlite3.connect(uri, uri=True)) as right:
        readers = {"compact": Reader(left), "dedicated": Reader(right)}
        async with (session(readers["compact"], "compact", revision) as compact,
                    session(readers["dedicated"], "dedicated", revision) as dedicated):
            hosts = {"compact": compact, "dedicated": dedicated}
            tools = {"compact": compact.tools(), "dedicated": dedicated.tools("direct")}
            for pair in order:
                if progress:
                    progress({"tasks": cases, "schedule": order, "tools": tools,
                              "samples": samples, "active": pair})
                case = cases[pair["task"]]
                row = {"task": pair["task"], "trial": pair["trial"]}
                for arm in pair["arms"]:
                    row[arm] = await sample(hosts[arm], arm, readers[arm], case, tools[arm])
                samples.append(row)
    return {"tasks": cases, "schedule": order, "tools": tools, "samples": samples}


async def capture(archive: Path, *, progress=None):
    """Caller provides a verified local tokenizer cache. No downloads or persistent database."""
    with TemporaryDirectory(prefix="toolplan-power-") as root:
        path = Path(root) / "power.sqlite"
        hist, metadata = _prepare(archive, path, SOURCE["sha256"], SOURCE["source_rows"])
        if not metadata["nulls"] or not all(metadata["rows_by_hour"]):
            raise AssertionError("Expected all hours and explicit missing readings")
        result = await measure(path, hist, metadata["database_sha256"], progress)
        if _digest(path) != metadata["database_sha256"]:
            raise AssertionError("Read-only snapshot changed")
    return {**result, "data": metadata, "revision": "power-v1",
            "attribution": {key: SOURCE[key] for key in ("source", "citation", "license", "terms")},
            "scope": "Disposable SQLite. Separate read-only connections restricted to counts by "
                     "hour 0..24, five thresholds, 48 positions, one provider call each.",
            "timer": "SDK submission to bounded result. Import, oracle, session setup, replay and "
                     "checks outside. One grouped SQL statement per nonempty task. No warmups.",
            "encoding": ENCODING_NAME, "schedule_sha256": fingerprint(result["schedule"])}
