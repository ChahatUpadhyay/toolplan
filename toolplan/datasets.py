"""Build local research databases from two pinned, public source archives.

Run python -m toolplan.datasets --root .benchdata. Keep the entire cache local.
GroupLens requires permission before redistribution or commercial use. The
manifest records source terms, citations, transformations and archive checksums.
"""

import argparse
import hashlib
import json
import shutil
import sqlite3
import ssl
import sysconfig
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile


SOURCES = {
    "movielens": {
        "description": (
            "GroupLens MovieLens 1M ratings. Category is movie ID, value is stars "
            "(1–5), note contains title and genres. No user or timestamp fields."
        ),
        "source": "https://grouplens.org/datasets/movielens/1m/",
        "download": "https://files.grouplens.org/datasets/movielens/ml-1m.zip",
        "sha256": "a6898adb50b9ca05aa231689da44c217cb524e7ebd39d264c56e2832f2c54e20",
        "citation": "F. Maxwell Harper and Joseph A. Konstan (2015). The MovieLens Datasets: "
                    "History and Context. https://doi.org/10.1145/2827872",
        "license": "Research only. Cite the authors. No redistribution or commercial use "
                   "without prior permission. No endorsement implied.",
        "terms": "https://files.grouplens.org/datasets/movielens/ml-1m-README.txt",
        "source_rows": 1_000_209,
        "threshold": 3,
    },
    "power": {
        "description": (
            "UCI Individual Household Electric Power Consumption. Category is hour "
            "of day (0–23), value is minute-average active power converted from kW "
            "to watts, note records voltage. Missing active power rows omitted."
        ),
        "source": "https://archive.ics.uci.edu/dataset/235/individual+household+electric+power+consumption",
        "download": "https://archive.ics.uci.edu/static/public/235/individual+household+electric+power+consumption.zip",
        "sha256": "9f84b46ade8a2d8e1286ec4b2b6c2987a45a755c59f263be3b3b3d10dfbda3ff",
        "citation": "Georges Hebrail and Alice Berard (2006). Individual Household Electric "
                    "Power Consumption. UCI Machine Learning Repository. https://doi.org/10.24432/C58K54",
        "license": "CC BY 4.0",
        "terms": "https://creativecommons.org/licenses/by/4.0/",
        "source_rows": 2_075_259,
        "threshold": 300,
    },
}


def _movielens(archive: ZipFile):
    titles = {}
    with archive.open("ml-1m/movies.dat") as movies:
        for line in movies:
            movie, title, genres = line.rstrip().decode("latin-1").split("::")
            titles[int(movie)] = f"{title} | {genres}"
    with archive.open("ml-1m/ratings.dat") as ratings:
        for line in ratings:
            _, movie, rating, _ = line.split(b"::")
            key = int(movie)
            yield key, int(rating), titles[key]


def _power(archive: ZipFile):
    with archive.open("household_power_consumption.txt") as readings:
        header = next(readings).strip().split(b";")
        if header[1:5] != [b"Time", b"Global_active_power", b"Global_reactive_power", b"Voltage"]:
            raise ValueError("Unexpected UCI power columns")
        for line in readings:
            if not line.strip():
                continue
            _, time, power, _, voltage, _ = line.split(b";", 5)
            if power in (b"", b"?"):
                continue
            watts = int(Decimal(power.decode("ascii")) * 1000)
            note = "Voltage unavailable" if voltage in (b"", b"?") else f"{voltage.decode('ascii')} V"
            yield int(time[:2]), watts, note


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _archive(path: Path, source: dict, temp: Path):
    if path.exists() and _sha256(path) == source["sha256"]:
        return
    context = ssl.create_default_context()
    # Some Windows trust stores lack the root for files.grouplens.org. Use the
    # environment's existing CA bundle if present. TLS verification stays on.
    bundle = Path(sysconfig.get_path("purelib")) / "certifi" / "cacert.pem"
    if bundle.is_file():
        context.load_verify_locations(cafile=str(bundle))
    candidate = temp / path.name
    with urlopen(source["download"], timeout=90, context=context) as remote:
        if not remote.geturl().startswith("https://"):
            raise ValueError("Expected an HTTPS archive")
        with candidate.open("wb") as output:
            shutil.copyfileobj(remote, output)
    if _sha256(candidate) != source["sha256"]:
        raise ValueError(f"Unexpected SHA-256 for {path.name}")
    candidate.replace(path)


def _build(path: Path, records, threshold: int):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, category INTEGER NOT NULL, "
                   "value INTEGER NOT NULL, note TEXT NOT NULL)")
        # SQLite assigns contiguous row IDs in encounter order for this new table.
        db.executemany("INSERT INTO records(category, value, note) VALUES (?, ?, ?)", records)
        return db.execute("SELECT count(*), sum(value < ?) FROM records", (threshold,)).fetchone()


def prepare(root: Path) -> dict:
    """Return the manifest, reusing intact databases and archives offline."""
    root.mkdir(parents=True, exist_ok=True)
    manifest = root / "datasets.json"
    previous = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
    datasets = {}
    with TemporaryDirectory(dir=root) as folder:
        temp = Path(folder)
        for name, parse in (("movielens", _movielens), ("power", _power)):
            source = SOURCES[name]
            path = root / f"{name}.sqlite"
            metadata = {**source, "file": path.name}
            old = previous.get(name, {})
            if (old.items() >= metadata.items() and path.is_file()
                    and old.get("db_sha256") == _sha256(path)):
                datasets[name] = old
                continue
            archive = root / f"{name}.zip"
            _archive(archive, source, temp)
            candidate = temp / path.name
            with ZipFile(archive) as compressed:
                rows, matches = _build(candidate, parse(compressed), source["threshold"])
            if not 0 < rows <= source["source_rows"] or not 0.10 <= matches / rows <= 0.40:
                raise ValueError(f"Unexpected row count or selectivity for {name}")
            candidate.replace(path)
            datasets[name] = {
                **metadata, "db_sha256": _sha256(path), "rows": rows,
                "omitted_rows": source["source_rows"] - rows, "matching_rows": matches,
            }
        pending = temp / manifest.name
        pending.write_text(json.dumps(datasets, indent=2) + "\n", encoding="utf-8")
        pending.replace(manifest)
    return datasets


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(".benchdata"))
    args = parser.parse_args()
    for name, dataset in prepare(args.root).items():
        print(f"{name} | {dataset['rows']:,} rows | {dataset['matching_rows']:,} matching"
              f" | {dataset['license']}")


if __name__ == "__main__":
    main()
