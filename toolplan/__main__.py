"""Command-line entry point for local plans and matched benchmarks."""

import argparse
import asyncio
import json
from pathlib import Path

from . import __version__
from .cli import commands, dispatch
from .sdk import ToolplanError


def main():
    parser = argparse.ArgumentParser(prog="toolplan")
    parser.add_argument("--version", action="version", version=f"toolplan {__version__}")
    subcommands = parser.add_subparsers(dest="command", required=True)
    commands(subcommands)
    bench = subcommands.add_parser("bench", help="benchmark all four routes on the same workflows")
    bench.add_argument("--runs", type=int, default=100)
    bench.add_argument("--warmups", type=int, default=5)
    bench.add_argument("--seed", type=int, default=42)
    bench.add_argument("--out", type=Path, default=Path("runs/research"))
    network = subcommands.add_parser("http-bench", help="compare loopback HTTP routes and inject faults")
    network.add_argument("--runs", type=int, default=20)
    network.add_argument("--warmups", type=int, default=2)
    network.add_argument("--delay-ms", type=float, default=80)
    network.add_argument("--relay-ms", type=float, default=5)
    network.add_argument("--out", type=Path, default=Path("runs/research"))
    live = subcommands.add_parser("live", help="use four live Codex CLI generations on synthetic inventory")
    live.add_argument("--out", type=Path, default=Path("runs/research"))
    v3 = subcommands.add_parser("v3-bench", help="test v3, v2 and MCP on the public research datasets")
    v3.add_argument("--root", type=Path, default=Path(".benchdata"))
    v3.add_argument("--out", type=Path, default=Path("runs/research"))
    v3.add_argument("--runs", type=int, default=25)
    v3.add_argument("--scan-runs", type=int, default=8)
    v3.add_argument("--calibration", type=int, default=3)
    v3.add_argument("--seed", type=int, default=42)
    v3.add_argument("--delay-ms", type=float, default=0)
    args = parser.parse_args()
    try:
        if args.command in ("run", "validate", "explain", "register", "catalog", "call", "schema"):
            print(json.dumps(asyncio.run(dispatch(args)), allow_nan=False, separators=(",", ":")))
        elif args.command == "v3-bench":
            from .evaluate import evaluate
            from .report_v3 import save_report

            data = asyncio.run(evaluate(args.root, args.out, runs=args.runs, scan_runs=args.scan_runs,
                                        calibration=args.calibration, seed=args.seed, delay_ms=args.delay_ms))
            print(save_report(data, args.out))
        elif args.command == "http-bench":
            from .network import measure_http, save_http

            data = asyncio.run(measure_http(args.runs, args.warmups, args.delay_ms, args.relay_ms))
            print(save_http(args.out, data))
        elif args.command == "live":
            from .live import live, save_live

            records = asyncio.run(live())
            print(save_live(args.out, records))
            if not all(r["correct"] for r in records.values()):
                parser.exit(1, "one or more live answers differed from the expected result\n")
        else:
            from .benchmark import measure, report, save

            data, audit = asyncio.run(measure(args.runs, args.warmups, args.seed))
            save(args.out, data, audit)
            print(report(data))
    except Exception as exc:
        if isinstance(exc, ToolplanError):
            failure = exc
        elif isinstance(exc, ModuleNotFoundError):
            failure = ToolplanError("missing_dependency", f"Missing {exc.name}. Install the mcp or research extra.")
        elif isinstance(exc, OSError):
            failure = ToolplanError("io_error", str(exc))
        else:
            failure = ToolplanError("execution_failed", str(exc))
        parser.exit(1, json.dumps(failure.to_dict()) + "\n")


if __name__ == "__main__":
    main()
