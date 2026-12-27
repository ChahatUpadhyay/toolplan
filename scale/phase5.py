"""Run one Phase 5 local diagnostic into a new evidence file. External endpoints are disabled."""

import argparse
import asyncio
from datetime import datetime, timezone
from importlib import import_module
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import sqlite3
from time import monotonic
from unittest.mock import patch

from .baseline import ROOT
from .provenance import fingerprint, sha, snapshot
from .token_cache import use_verified_cache

FIXTURES = ("api", "repository", "checkout", "power", "taxi")
PROTOCOL = ROOT / "docs" / "PHASE_5_PROTOCOL.md"


def provenance():
    source = snapshot()
    source["files"]["docs/PHASE_5_PROTOCOL.md"] = sha(PROTOCOL.read_bytes())
    return source


def run(name, output, source_file=None, archive=None):
    module = import_module(f"scale.phase5_{name}")
    source = provenance()
    if source["head"] is None:
        raise RuntimeError("Git revision required to bind measurement")
    data = {
        "fixture": name, "candidate_source": source, "candidate_source_id": fingerprint(source),
        "started_utc": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(),
        "cpu": platform.processor(), "logical_cpus": os.cpu_count(), "sqlite": sqlite3.sqlite_version,
        "packages": {k: version(k) for k in ("jsonschema", "pydantic", "httpx2")},
        "tokens": "Offline o200k_base replay. No inference, billing or cache credit.",
        "status": "started", "result": {},
    }
    if name in ("api", "repository", "taxi", "power"):
        data["planned_schedule_id"] = fingerprint(module.schedule())
    with output.open("x+", encoding="utf-8", newline="\n") as dest:
        def checkpoint():
            raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            dest.seek(0)
            dest.write(raw + "\n")
            dest.truncate()
            dest.flush()

        def progress(result):
            data["result"] = result
            checkpoint()

        checkpoint()
        start = monotonic()
        try:
            with use_verified_cache() as cache, patch(
                    "tiktoken.load.read_file", side_effect=RuntimeError("Offline cache miss")):
                if name == "taxi":
                    module.capture(source_file, archive, cache, data["result"], checkpoint)
                else:
                    args = (source_file,) if name in ("repository", "power") else ()
                    data["result"] = asyncio.run(module.capture(*args, progress=progress))
            if provenance() != source:
                raise RuntimeError("Source changed during capture")
            data["status"] = "complete"
        except BaseException as exc:
            data.update(status="failed", error=type(exc).__name__)
            raise
        finally:
            data["elapsed_seconds"] = monotonic() - start
            checkpoint()
    print(f"{name} complete in {data['elapsed_seconds']:.2f} s", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", choices=FIXTURES)
    parser.add_argument("--source", type=Path, help="Pinned ZIP or read-only trips.duckdb")
    parser.add_argument("--archive", type=Path, default=os.environ.get("TOOLPLAN_V3_ARCHIVE"),
                        help="Optional verified Git archive of v3 for taxi controls")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists() or not args.output.parent.is_dir():
        parser.error("Choose an unused filename in an existing directory")
    if args.fixture in ("taxi", "repository", "power"):
        if not args.source or not args.source.is_file():
            parser.error("A local snapshot is required")
    elif args.source:
        parser.error("This fixture cannot accept external input")
    run(args.fixture, args.output, args.source, args.archive)


if __name__ == "__main__":
    main()
