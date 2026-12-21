"""Verify the frozen runtime, source prefix, tool measurements and model receipts offline."""

import argparse
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from .bench import SIZES, WORKLOADS, workload
from .harness import ARMS, CAP, Provider, open_db
from .live import CASES, LIVE_ARMS, MODEL, EFFORT, expected_final, same
from .prepare import digest, fingerprints, validate
from .report import render, read


def check_traffic(row, arm, task):
    count = len(task.parts) if arm == "mcp" else len(set(task.parts))
    assert row["ranges"] == count
    assert row["sql"] == (count if row["route"] in ("scalar", "mcp") else (count + CAP - 1) // CAP)
    assert row["mcp"] == (count if row["route"] == "mcp" else int(arm == "mcp_query"))
    assert row["ns"] > 0


def audit(args):
    if not __debug__:
        raise RuntimeError("Run without -O to enable audit assertions")
    folder = args.out
    runtime = read(folder, "runtime.json")
    for name, sha in runtime["modules"].items():
        assert digest(Path(name)) == sha, name
    meta = read(folder, "sources.json")
    offset = 0
    for file in meta["files"]:
        assert file["first_id"] == offset + 1
        assert 0 < file["selected_rows"] <= file["source_rows"]
        offset += file["selected_rows"]
        assert file["last_id"] == offset
    assert offset == meta["rows"] == max(SIZES)
    if args.summary_only:
        # Recompute the table and bootstrap ratios from the packaged samples.
        # This mode does not independently re-evaluate SQL or CLI answers.
        assert (folder / "REPORT.md").read_text(encoding="utf8") == render(folder)
        print(f"Verified {len(runtime['modules'])} runtime files, manifest coverage and "
              "the report against saved samples. Source rows were not queried.")
        return
    counts = Counter()
    with open_db(args.db) as db:
        assert validate(db, offset) == meta["summary"]
        assert fingerprints(db, offset) == meta["prefix_fingerprints"]
        for size in SIZES:
            source = Provider(db, size)
            record = read(folder, f"bench-{size//1_000_000}m.json")
            assert record["size"] == size
            for shape in WORKLOADS:
                for i, row in enumerate(record["observations"][shape]):
                    task = workload(shape, i)
                    assert same(row["task"], asdict(task))
                    assert source.oracle(task) == row["answer"]
                    assert sorted(row["order"]) == sorted(ARMS)
                    for arm in ARMS:
                        check_traffic(row[arm], arm, task)
                        assert row[arm]["tokens"] > 0
                        counts["timed"] += 1
                    assert row["v2_tuned"]["tokens"] == row["v3"]["tokens"]
        blocks = [(read(folder, f"live-{case}.json"), True) for case in CASES]
        blocks.extend((read(folder, path.relative_to(folder)), False)
                      for path in (folder / "attempts").glob("*.json"))
        for block, scored in blocks:
            case = block["case"]
            size, task, _, extreme = CASES[case]
            source = Provider(db, size)
            expected = source.oracle(task)
            assert size == block["size"]
            assert block["requested_model"] == MODEL and block["reasoning_effort"] == EFFORT
            if scored:
                assert sorted(r["arm"] for r in block["runs"]) == sorted(LIVE_ARMS)
                assert block["order"] == [r["arm"] for r in block["runs"]]
            for r in block["runs"]:
                counts["live" if scored else "extra"] += 1
                arm = r["arm"]
                assert arm in LIVE_ARMS and r["case"] == case
                assert same(r["expected"], expected_final(task, expected, extreme))
                for field, value in r["usage"].items():
                    assert value == sum(t["usage"].get(field, 0) for t in r["turns"])
                if r["traffic"]:
                    first, last = r["turns"]
                    assert same(first["response"], {"calls": task.calls(arm)})
                    replies = last["prompt"]["results"]
                    assert ([v["hits"] for v in replies] if arm == "mcp" else replies[0]["value"]) == expected
                    check_traffic(r["traffic"], arm, task)
                    assert abs(r["total_ms"] - first["elapsed_ms"] - last["elapsed_ms"]
                               - r["traffic"]["ns"]/1e6) < 1e-5
                if not r["correct"]:
                    assert r["error"]
                    counts["failed"] += 1
                    continue
                assert r["usage_complete"] and len(r["turns"]) == 2 and r["error"] is None
                assert r["traffic"] and same(r["turns"][1]["response"], r["expected"])
                counts["correct" if scored else "extra_correct"] += 1
    assert (folder / "REPORT.md").read_text(encoding="utf8") == render(folder)
    print(f"Verified {offset:,} rows, {counts['timed']} timed trials, "
          f"{counts['correct']}/{counts['live']} correct scored live runs, "
          f"{counts['extra']} additional receipts and the rendered report.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(".data/trips.duckdb"))
    parser.add_argument("--out", type=Path, default=Path("scale/results"))
    parser.add_argument("--summary-only", action="store_true",
                        help="check saved measurements and runtime hashes without the database")
    audit(parser.parse_args())
