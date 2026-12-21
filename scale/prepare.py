"""Build a real 100-million-row prefix from NYC TLC yellow taxi Parquet files.

Run python -m scale.prepare. Keep the cache local. The shipped manifest pins
all consumed source bytes so a changed upstream file fails verification.
"""
import argparse
import hashlib
import json
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import IncompleteRead
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

import certifi
import duckdb


ROOT = Path(".data")
TARGET = 100_000_000
DESTINATIONS = {10_000_000: 'early.duckdb', 50_000_000: 'half.duckdb', TARGET: 'trips.duckdb'}
MANIFEST = Path("scale/results/sources.json")
BASE = "https://d37ci6vzurychx.cloudfront.net/trip-data/"
COLUMNS = ("PULocationID", "DOLocationID", "payment_type", "fare_amount", "trip_distance")
BUDGET = {"threads": 3, "memory_limit": "1GB", "preserve_insertion_order": True}
TLS = ssl.create_default_context(cafile=certifi.where())
SCHEMA = """CREATE TABLE trips (
    id INTEGER NOT NULL, pickup INTEGER, dropoff INTEGER,
    payment INTEGER, fare BIGINT, distance BIGINT
)"""
LOAD = """INSERT INTO trips
SELECT file_row_number + ? + 1, PULocationID, DOLocationID, payment_type,
       round(fare_amount * 100), round(trip_distance * 100)
FROM read_parquet(?, file_row_number=true)
WHERE file_row_number < ?
ORDER BY file_row_number"""


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def validate(db, count):
    names = ("id", "pickup", "dropoff", "payment", "fare", "distance")
    summary = {}
    actual, wrong = db.execute(
        "SELECT count(*), count(*) FILTER (WHERE id != rowid + 1) FROM trips"
    ).fetchone()
    if actual != count or wrong:
        raise ValueError(f"Expected {count} records in ordinal order, got {actual} with {wrong} out of order")
    metrics = ", ".join(f"min({c}), max({c}), count(*) - count({c})" for c in names)
    row = db.execute(f"SELECT {metrics} FROM trips").fetchone()
    for i, name in enumerate(names):
        summary[name] = dict(zip(("min", "max", "nulls"), row[3*i:3*i+3]))
    return summary


def add(db, path, count, goal):
    total = db.execute("SELECT count(*) FROM read_parquet(?)", [str(path)]).fetchone()[0]
    take = min(goal-count, total)
    db.execute(LOAD, [count, str(path), take])
    print(f"{path.stem} | {take:,} of {total:,} | cumulative {count + take:,}", flush=True)
    return total, take


def fetch(url, interval, etag=None):
    """Return an exact inclusive range over HTTPS or fail without changing the cache."""
    for attempt in range(6):
        try:
            with urlopen(Request(url, headers={"Range": "bytes=" + interval}),
                         context=TLS, timeout=90) as response:
                if response.status != 206:
                    raise ValueError("Expected partial content")
                span, total = response.headers["Content-Range"].removeprefix("bytes ").split("/")
                lo, hi = map(int, span.split("-"))
                size = int(total)
                if interval.startswith("-"):
                    if hi != size - 1 or lo != max(0, size + int(interval)):
                        raise ValueError("Unexpected footer range")
                elif span != interval:
                    raise ValueError("Unexpected data range")
                if not response.headers["ETag"] or (etag and etag != response.headers["ETag"]):
                    raise ValueError("Source changed during transfer")
                data = response.read()
                if len(data) != hi - lo + 1:
                    raise OSError("Short read")
                return lo, data, size, response.headers["ETag"]
        except (OSError, EOFError, IncompleteRead) as exc:
            if attempt == 5:
                raise
            print(f"Retrying {url} {interval}: {exc}", flush=True)
            time.sleep(2 ** attempt)


def spans(db, path):
    """Locate dictionary/data pages for the requested columns, across every row group."""
    rows = db.execute("""
       SELECT path_in_schema, least(dictionary_page_offset, data_page_offset),
              total_compressed_size
       FROM parquet_metadata(?) ORDER BY 2""", [str(path)]).fetchall()
    wanted = {name.lower() for name in COLUMNS}
    found = set()
    merged = []
    for name, offset, length in rows:
        if name.lower() not in wanted:
            continue
        found.add(name.lower())
        end = offset + length
        if merged and offset - merged[-1][1] < 300_000:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([offset, end])
    if found != wanted:
        raise ValueError("Missing required columns")
    return merged


def snapshot(path, intervals):
    records = []
    with path.open("rb") as stream:
        for start, end in intervals:
            stream.seek(start)
            block = stream.read(end-start)
            if len(block) != end-start:
                raise OSError("Missing range")
            records.append(dict(start=start, end_exclusive=end, sha256=hashlib.sha256(block).hexdigest()))
    return records


def month(db, pool, name, pinned):
    """Retain the exact prefix, Parquet footer and column pages consumed by DuckDB."""
    url = BASE + name + ".parquet"
    full = ROOT / (name + ".parquet")
    path = ROOT / (name + ".columns")
    footer = 65536
    if full.exists():
        path = full
    if not path.exists():
        partial = ROOT / (name + ".partial")
        lo, tail, size, tag = fetch(url, f"-{footer}")
        if tail[-4:] != b"PAR1" or int.from_bytes(tail[-8:-4], "little") + 8 > len(tail):
            raise ValueError("Unsupported Parquet footer")
        _, magic, _, _ = fetch(url, "0-3", tag)
        if magic != b"PAR1":
            raise ValueError("Invalid Parquet header")
        with partial.open("wb") as f:
            f.write(magic)
            f.seek(lo)
            f.write(tail)
        # Only this private file is sparse. No unrequested columns may be read.
        needed = spans(db, partial)
        chunk = 1024 * 1024
        pending = [pool.submit(fetch, url, f"{a}-{min(a+chunk,end)-1}", tag)
                   for start, end in needed for a in range(start, end, chunk)]
        with partial.open("r+b") as f:
            for job in pending:
                offset, data, length, _ = job.result()
                if length != size:
                    raise ValueError("Inconsistent source length")
                f.seek(offset)
                f.write(data)
        partial.replace(path)
    size = path.stat().st_size
    intervals = [(0, 4), *spans(db, path), (size - footer, size)]
    ranges = snapshot(path, intervals)
    info = {"month": name[-7:], "url": url, "source_bytes": size, "ranges": ranges,
            "sha256": hashlib.sha256(json.dumps(ranges, sort_keys=True).encode()).hexdigest()}
    if pinned and any(info[k] != pinned[k] for k in info):
        raise ValueError(f"Source bytes drifted for {name}. Inspect the cache or upstream release.")
    if path == full:
        info["full_file_sha256"] = digest(path)
        if pinned and pinned.get("full_file_sha256", info["full_file_sha256"]) != info["full_file_sha256"]:
            raise ValueError(f"Whole file checksum differs for {name}")
    elif pinned and "full_file_sha256" in pinned:
        info["full_file_sha256"] = pinned["full_file_sha256"]
    return path, info


def fingerprints(db, goal):
    """Order-sensitive through the ordinal ID. Diagnostic for this DuckDB version."""
    return {
        str(n): db.execute("""
            SELECT bit_xor(hash(id, pickup, dropoff, payment, fare, distance))
            FROM trips WHERE id <= ?""", [n]).fetchone()[0]
        for n in DESTINATIONS if n <= goal
    }


def build(goal=TARGET):
    ROOT.mkdir(exist_ok=True)
    MANIFEST.parent.mkdir(exist_ok=True)
    local = ROOT / "sources.json"
    prior = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
    cached = json.loads(local.read_text(encoding="utf-8")) if local.exists() else prior
    pins = {f["month"]: f for f in prior.get("files", [])}
    final = ROOT / DESTINATIONS[goal]
    if goal == TARGET and final.exists() and cached.get("database_sha256") == digest(final):
        with duckdb.connect(str(final), read_only=True, config=BUDGET) as db:
            if validate(db, TARGET) != prior["summary"]:
                raise ValueError("Inconsistent database manifest")
        print("Validated existing database")
        return

    files, count = [], 0
    with TemporaryDirectory(dir=ROOT) as td, ThreadPoolExecutor(max_workers=6) as pool:
        temp = Path(td) / final.name
        with duckdb.connect(str(temp), config=BUDGET) as db:
            db.execute(SCHEMA)
            for i in range(36):
                key = f"{2023+i//12}-{i%12+1:02}"
                path, info = month(db, pool, "yellow_tripdata_" + key, pins.get(key))
                total, take = add(db, path, count, goal)
                files.append({**info, "source_rows": total, "selected_rows": take,
                              "first_id": count+1, "last_id": count+take})
                count += take
                if count == goal:
                    break
            summary = validate(db, goal)
            checks = fingerprints(db, goal)
            if prior.get("duckdb") == duckdb.__version__ and prior.get("prefix_fingerprints"):
                if any(prior["prefix_fingerprints"][n] != value for n, value in checks.items()):
                    raise ValueError("A row prefix differs from the pinned snapshot")
        if goal < TARGET:
            temp.replace(final)
            print("Verified and saved", final, checks, flush=True)
            return
        report = {
            "source": "https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page",
            "dataset": "NYC Taxi and Limousine Commission yellow taxi trip records",
            "rows": TARGET, "duckdb": duckdb.__version__, "schema": SCHEMA, "insert": LOAD,
            "description": "First 100 million source records in month then Parquet row order. "
                "No sampling, deduplication, outlier removal or imputation. Preserve SQL NULLs. "
                "Fare is cents, distance hundredths of a mile. IDs are 1-based source ordinals.",
            "verification": "For each monthly source file, ranges store SHA-256 for the header, "
                "all consumed Parquet column pages and footer. The file-level sha256 field hashes "
                "the JSON list of these ranges with sort_keys=True, not omitted Parquet columns. "
                "The local .columns cache contains only those ranges and cannot serve other fields.",
            "fingerprint_sql": "bit_xor(hash(id,pickup,dropoff,payment,fare,distance))",
            "prefix_fingerprints": checks, "summary": summary,
            "database_sha256": digest(temp), "files": files,
        }
        draft = Path(td) / MANIFEST.name
        draft.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        temp.replace(final)
        draft.replace(local)
        print("Verified and saved", final, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, choices=tuple(DESTINATIONS), default=TARGET)
    build(parser.parse_args().rows)
