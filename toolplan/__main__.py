"""Command-line entry point for local plans and matched benchmarks."""

import argparse
import asyncio
import json
import sys
from pathlib import Path


def _errors(exc):
    if isinstance(exc, ExceptionGroup):
        for child in exc.exceptions:
            yield from _errors(child)
    else:
        yield str(exc)


async def run(args):
    from .demo import native, plan_tool, remote

    document = json.loads(args.file.read_text(encoding="utf-8-sig"))
    if args.mode == "v3":
        from .v3 import run_v3
        return await run_v3(document, args.database, args.repeat)
    if args.database or args.repeat != 1:
        raise ValueError("--database and --repeat are v3 options")
    if args.mode == "native":
        return await plan_tool(native())(document)
    from .bridge import connect

    async with connect(sys.executable, ["-m", "toolplan.server"]) as bridge:
        if args.mode == "mcp-plan":
            result = await bridge.call("execute_plan", {"plan": document})
        else:
            result = await plan_tool(remote(bridge))(document)
        return {**result, "protocol": bridge.protocol, "requests": dict(bridge.counts)}


def main():
    parser = argparse.ArgumentParser(prog="python -m toolplan")
    commands = parser.add_subparsers(dest="command", required=True)
    execute = commands.add_parser("run", help="run a JSON plan against the demo tools")
    execute.add_argument("file", type=Path)
    execute.add_argument("--mode", choices=["native", "mcp", "mcp-plan", "v3"], default="native")
    execute.add_argument("--database", type=Path, help="read-only SQLite records source for v3")
    execute.add_argument("--repeat", type=int, default=1, help="learn routes across repeated v3 reads")
    bench = commands.add_parser("bench", help="benchmark all four routes on the same workflows")
    bench.add_argument("--runs", type=int, default=100)
    bench.add_argument("--warmups", type=int, default=5)
    bench.add_argument("--seed", type=int, default=42)
    bench.add_argument("--out", type=Path, default=Path("results"))
    network = commands.add_parser("http-bench", help="compare loopback HTTP routes and inject faults")
    network.add_argument("--runs", type=int, default=20)
    network.add_argument("--warmups", type=int, default=2)
    network.add_argument("--delay-ms", type=float, default=80)
    network.add_argument("--relay-ms", type=float, default=5)
    network.add_argument("--out", type=Path, default=Path("results"))
    live = commands.add_parser("live", help="use four live Codex CLI generations on synthetic inventory")
    live.add_argument("--out", type=Path, default=Path("results"))
    v3 = commands.add_parser("v3-bench", help="test v3, v2 and MCP on the public research datasets")
    v3.add_argument("--root", type=Path, default=Path(".benchdata"))
    v3.add_argument("--out", type=Path, default=Path("results"))
    v3.add_argument("--runs", type=int, default=25)
    v3.add_argument("--scan-runs", type=int, default=8)
    v3.add_argument("--calibration", type=int, default=3)
    v3.add_argument("--seed", type=int, default=42)
    v3.add_argument("--delay-ms", type=float, default=0)
    args = parser.parse_args()
    try:
        if args.command == "run":
            print(json.dumps(asyncio.run(run(args)), indent=2))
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
    except (ValueError, OSError, RuntimeError, KeyError, TypeError, ExceptionGroup) as exc:
        parser.exit(1, "toolplan: " + " | ".join(_errors(exc)) + "\n")


if __name__ == "__main__":
    main()
