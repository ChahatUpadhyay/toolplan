"""Run one separate diagnostic per CLI failure, retaining the scored run."""

import argparse
import asyncio
import json
import subprocess
from pathlib import Path

from .harness import open_db, session
from .live import CASES, EFFORT, MODEL, workflow
from .provenance import check_capture


async def recheck(folder, database):
    source_id = check_capture(folder)
    with open_db(database) as db:
        for case, (size, task, _, _) in CASES.items():
            origin = folder / f"live-{case}.json"
            if not origin.exists():
                continue
            for result in json.loads(origin.read_text(encoding="utf-8"))["runs"]:
                if not (result["error"] or "").startswith("CLI "):
                    continue
                arm = result["arm"]
                dest = folder / "attempts" / f"recheck-{case}-{arm}.json"
                if dest.exists():
                    continue
                dest.parent.mkdir(exist_ok=True)
                async with session(db, size) as h:
                    expected = h.source.oracle(task)
                    row = await workflow(h, case, arm, expected)
                    data = {"requested_model": MODEL, "reasoning_effort": EFFORT,
                            "version": subprocess.check_output(["codex", "--version"], text=True).strip(),
                            "protocol": h.client.protocol, "size": size, "case": case, "runs": [row],
                            "source_id": source_id}
                    dest.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                    print(case, arm, row["error"] or "verified", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(".data/trips.duckdb"))
    parser.add_argument("--out", type=Path, default=Path("runs/scale"))
    args = parser.parse_args()
    asyncio.run(recheck(args.out, args.db))
