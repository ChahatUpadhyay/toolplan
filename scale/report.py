"""Regenerate the public summary from raw sample and CLI records."""
import argparse
import json
from pathlib import Path

from .bench import SIZES, WORKLOADS, totals, ratio_ci
from .harness import ARMS
from .live import CASES, LIVE_ARMS, has_usage

LABEL = {"mcp": "MCP per part", "v2_tuned": "Tuned v2", "v3": "V3 auto",
         "v2_project": "V2 + SQL", "mcp_query": "MCP query"}
SHAPE = {"one": "1 part", "full": "20 unique", "repeat": "40 reads of 20"}
CASE = {"fare": "Fare", "distance": "Distance", "card": "Card"}


def read(folder, filename):
    return json.loads((folder / filename).read_text(encoding="utf-8"))


def render(folder):
    data = {n: read(folder, f"bench-{n//1_000_000}m.json") for n in SIZES}
    live = {case: read(folder, f"live-{case}.json") for case in CASES}
    sources = read(folder, "sources.json")
    meta = data[SIZES[0]]["environment"]
    probe = live["fare"]
    planned = sum(len(s) * len(ARMS) for r in data.values() for s in r["observations"].values())
    completed = [run for case in live.values() for run in case["runs"]]
    for row in completed:
        turns = row["turns"]
        if (not turns or not row["usage_complete"] or not all(map(has_usage, turns))
                or any(row["usage"][key] != sum(t["usage"][key] for t in turns)
                       for key in ("input_tokens", "cached_input_tokens", "output_tokens"))):
            raise ValueError("Incomplete or inconsistent scored token accounting")
    ok = sum(r["correct"] for r in completed)
    lines = [
        "# Toolplan at 10M, 50M and 100M real trips", "",
        f"{planned:,} timed tool workflows matched independent DuckDB answers. "
        f"{ok} of {len(completed)} live workflows produced a correct final answer. "
        f"All sizes are nested prefixes of one {sources['rows']:,}-row snapshot from "
        f"{len(sources['files'])} monthly [NYC TLC yellow taxi files]({sources['source']}). "
        "This measures performance on one machine and one data source. "
        "[Methods and reproduction](../README.md) · [Source manifest](sources.json)", "",
        "## Execution only", "",
        "Each cell is median milliseconds. Ratios divide the comparator median by the automatic "
        "v3 median. Higher than 1 favors v3. Brackets give a paired 95% bootstrap interval for tuned v2 / v3.",
        "", "| Rows | Workload | MCP per part | Tuned v2 | V3 auto | V2 + SQL | MCP query | MCP / v3 | Tuned v2 / v3 [95%] |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for size, dataset in data.items():
        for shape in WORKLOADS:
            sample = dataset["observations"][shape]
            summary = dataset["summary"][shape]
            assert len(sample) == dataset["runs"] and totals(sample) == summary
            ratios = dataset["ratios"][shape]
            for arm in ARMS:
                if arm != "v3":
                    assert ratios[arm] == ratio_ci(sample, arm)
            low, ratio, high = ratios["v2_tuned"]
            ms = " | ".join(f"{summary[arm]['p50_ms']:.2f}" for arm in ARMS)
            lines.append(f"| {size//1_000_000}M | {SHAPE[shape]} | {ms} | "
                         f"{ratios['mcp'][1]:.2f} | {ratio:.2f} [{low:.2f}, {high:.2f}] |")
    lines += ["", "Tuned v2 explicitly deduplicates and partitions the same map. V2 + SQL adds a "
              "hand-written count-only projection. MCP query exposes this same optimization as a single "
              "domain tool. Per-part MCP reads full summaries. The three high-level approaches can converge "
              "on the same database work. Different tool granularity and extra aggregation affect these "
              "comparisons alongside protocol overhead.", "",
              "## Live inference", "",
              f"Requested **{probe['requested_model']}**, {probe['reasoning_effort']} reasoning effort, "
              f"{probe['version']}. Each question has one scored run per method. Each successful run "
              "has a planning call and a final answer call. The CLI does not attest the exact backend "
              "revision. The host checks the proposed arguments and sends only aggregate results back. "
              "The model never receives the reference answer. Open a case below to inspect its evidence.",
              "", "| Question | Route | Correct | Input | Cached input | Output | MCP | SQL | Tools ms | CLI s | Total s |",
              "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for case, block in live.items():
        assert block["requested_model"] == probe["requested_model"] and block["reasoning_effort"] == probe["reasoning_effort"]
        runs = {r["arm"]: r for r in block["runs"]}
        for arm in LIVE_ARMS:
            if arm not in runs:
                raise ValueError(f"missing {case} {arm}")
            rec = runs[arm]
            u, t = rec["usage"], rec["traffic"]
            calls = f"{t['mcp']} | {t['sql']}" if t else "— | —"
            tok = (f"{u['input_tokens']:,} | {u['cached_input_tokens']:,} | {u['output_tokens']:,}"
                   if rec["usage_complete"] else "— | — | —")
            q = f"[{block['size']//1_000_000}M {CASE[case]}](live-{case}.json)"
            lines.append(f"| {q} | {LABEL[arm]} | {'Yes' if rec['correct'] else 'No'} | {tok} | {calls} | "
                         f"{rec['tool_ms']:.2f} | {rec['cli_ms']/1000:.2f} | {rec['total_ms']/1000:.2f} |")
    lines += ["", "Input includes cached tokens. Reasoning tokens, when present, are part of output. "
              "CLI times include launching the client, authentication, transmission, inference and any "
              "service waits. Total time adds measured tool dispatch. Discovery, oracle computation and "
              "local answer checks are outside the timers. This pilot cannot isolate model latency.",
              "", "### Live totals", "",
              "| Route | Correct | CLI input + output | Uncached input | Tool ms | Sum of elapsed s |",
              "|---|---:|---:|---:|---:|---:|"]
    for arm in LIVE_ARMS:
        rows = [r for r in completed if r["arm"] == arm]
        total = sum(r["usage"]["input_tokens"] + r["usage"]["output_tokens"] for r in rows)
        uncached = sum(r["usage"]["input_tokens"] - r["usage"]["cached_input_tokens"] for r in rows)
        tokens = f"{total:,} | {uncached:,}" if all(r["usage_complete"] for r in rows) else "— | —"
        lines.append(f"| {LABEL[arm]} | {sum(r['correct'] for r in rows)}/{len(rows)} | {tokens} | "
                     f"{sum(r['tool_ms'] for r in rows):.2f} | {sum(r['total_ms'] for r in rows)/1000:.2f} |")
    attempts = sorted((folder / "attempts").glob("*.json"))
    if attempts:
        lines += ["", "### Additional attempts and failure accounting", "",
                  "The scored rows above retain failures. The separate diagnostics below are excluded "
                  "from those totals. A CLI error can invalidate a turn even if usage was reported. "
                  "We did not infer a model answer from the token count.", ""]
        for r in completed:
            if r["error"]:
                lines.append(f"- The scored {r['case']} run through {LABEL[r['arm']]} recorded "
                             f"the error “{r['error']}”.")
        for path in attempts:
            item = read(folder, path.relative_to(folder))
            for r in item["runs"]:
                u = r["usage"]
                tok = (f"{u['input_tokens']+u['output_tokens']:,} tokens" if r["usage_complete"]
                       else "no usage returned")
                status = "passed verification" if r["correct"] else f"recorded “{r['error']}”"
                lines.append(f"- [{path.stem}](attempts/{path.name}) {status} "
                             f"({tok}, {r['total_ms']/1000:.2f} s elapsed).")
    lines += ["", "## Traffic and variability", "",
              f"Python {meta['python']}, {meta['os']}, DuckDB {meta['duckdb']}, MCP SDK {meta['mcp']}, "
              f"protocol {data[SIZES[0]]['protocol']}. Real Streamable HTTP over loopback, shared "
              "synchronous DuckDB connection, four database threads, no delay injection. "
              f"Each workload has {data[SIZES[0]]['runs']} paired repetitions with shuffled method order. "
              "The selector learns during the measured requests, including early probes. Each size starts "
              "with empty timing history. The single-part case covers one twentieth of the prefix. The "
              "other two cover every source row. These are warm-data trials and the prefixes overlap.",
              "", "MCP and SQL columns are mean physical requests and statements. Ranges are requested "
              "partition scans, including duplicates. They do not measure disk I/O. Replay tokens are mean "
              "compact o200k_base transcript counts, separate from the live CLI measurements. Nearest-rank "
              "p95 is the maximum for nine repetitions. Resampling 2,000 paired draws describes within-run "
              "variation and does not account for correlated load or shared caches."]
    for size, dataset in data.items():
        n = size // 1_000_000
        lines += ["", f"### [{n} million rows](bench-{n}m.json)", "",
                  "| Shape | Route | p50 ms | p95 ms | MCP | SQL | Ranges | Replay tokens | V3 choices |",
                  "|---|---|---:|---:|---:|---:|---:|---:|---|"]
        for shape, summary in dataset["summary"].items():
            for arm, s in summary.items():
                routes = ", ".join(f"{k} × {v}" for k, v in s["route"].items()) if arm == "v3" else "—"
                lines.append(f"| {SHAPE[shape]} | {LABEL[arm]} | {s['p50_ms']:.2f} | {s['p95_ms']:.2f} | "
                             f"{s['mcp']:.2f} | {s['sql']:.2f} | {s['ranges']:.2f} | {s['tokens']:,.0f} | {routes} |")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    from .provenance import check_capture

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("runs/scale"))
    args = parser.parse_args()
    check_capture(args.out)
    (args.out / "REPORT.md").write_text(render(args.out), encoding="utf-8")
