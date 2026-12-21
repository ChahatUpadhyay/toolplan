"""Render the benchmark without embedding source rows or model transcripts."""

from pathlib import Path
from random import Random
from statistics import median

LABELS = {"movielens": "MovieLens", "power": "Power"}
CASES = {"single": "1 ID", "fits": "24 unique", "wide": "96 unique",
         "repeated": "96 reads of 12 IDs"}


def paired_interval(base, candidate):
    """Paired bootstrap for ratio of medians, resampling whole input pairs."""
    rng = Random(831)
    pairs = [(a["ns"], b["ns"]) for a, b in zip(base, candidate, strict=True)]
    ratios = []
    for _ in range(2000):
        a, b = zip(*rng.choices(pairs, k=len(pairs)))
        ratios.append(median(a) / median(b))
    ratios.sort()
    return ratios[49], ratios[1949]


def render(data):
    points, scans = data["points"], data["scans"]
    p = next(iter(points.values()))
    s = next(iter(scans.values()))
    total = sum(row["rows"] for row in scans.values())
    lookups = sum(len(arm) for run in points.values() for case in run["samples"].values()
                  for arm in case.values())
    passes = sum(len(arm) for run in scans.values() for arm in run["samples"].values())
    lines = [
        "# Toolplan v3 benchmark", "",
        f"**{total:,} records across two public datasets.** {lookups:,} timed lookup workflows "
        f"and {passes} timed whole-table passes. Every execution matched an independent SQLite "
        "answer, including order and repeated IDs. [Raw observations](v3.json) · [Reproduce](../V3.md)", "",
        "## Point lookups", "",
        "Each cell reports median milliseconds. The final column divides the v2 median by "
        "the v3 median. Ratios above 1 favor v3. Brackets show a paired 95% bootstrap interval.", "",
        "| Source | Reads | MCP tools | v2 | v3 auto | Tuned v2 | MCP query | v2 / v3 [95%] |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, run in points.items():
        for key, rows in run["summary"].items():
            samples = run["samples"][key]
            low, high = paired_interval(samples["v2"], samples["v3"])
            ratio = rows["v2"]["p50_ms"] / rows["v3"]["p50_ms"]
            metrics = " | ".join(f"{rows[mode]['p50_ms']:.2f}"
                                 for mode in ("mcp_tools", "v2", "v3", "v2_chunks", "mcp_query"))
            lines.append(f"| {LABELS[name]} | {CASES[key]} | {metrics} | {ratio:.2f} [{low:.2f}, {high:.2f}] |")
    lines += [
        "", "**MCP tools** makes one official Streamable HTTP call per record with eight in flight. "
        "**v2** is the original native runtime with its existing full-map bulk binding, capped at 32. "
        "**v3 auto** picks a route after calibration. **Tuned v2** adds hand-written client partitioning "
        "into groups of 32. **MCP query** is a dedicated server tool that coalesces duplicate IDs, partitions "
        "them and filters in SQL. It is a stronger comparison for a fixed, recurring query.",
        "", "## Whole-table scans", "",
        "Each timed pass covers 32 disjoint primary-key ranges. The task requests the count below "
        "the dataset threshold in each range. The host also verifies the sum. Times are medians in ms.",
        "", "| Source | Rows | Matches | Standard MCP | v2 bulk | v3 auto | Selected | v2 / v3 |",
        "|---|---:|---:|---:|---:|---:|---|---:|",
    ]
    for name, run in scans.items():
        a, b, c = run["summary"]
        lines.append(f"| {LABELS[name]} | {run['rows']:,} | {run['total']:,} | {a['p50_ms']:.2f} | "
                     f"{b['p50_ms']:.2f} | {c['p50_ms']:.2f} | {', '.join(c['routes'])} | "
                     f"{b['p50_ms']/c['p50_ms']:.2f} |")
    lines += [
        "", "MCP requests 32 summaries. V2 gets the same summaries in one SQL statement. "
        "V3 can prune unrequested minimum, maximum, sum and row-count calculations. "
        "All three use the same database connection. SQL executes synchronously, so sending "
        "eight concurrent MCP requests does not parallelize SQLite. These trials use warm compiled "
        "plans and the same data for calibration and timing.", "",
        "## Routing checks", "",
        "The fixed alternatives below use v3's same deduplication and partitioning. "
        "Compare their held-out medians to automatic selection. A row can win on latency and lose "
        "on bytes. The policy minimizes predicted dispatch time, with no guarantee of an optimal choice.",
        "", "| Source | Case | Chosen | Auto ms | Batch ms | SQL ms | Batch bytes | SQL bytes |",
        "|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for name, run in points.items():
        for case, rows in run["summary"].items():
            a, b, q = rows["v3"], rows.get("v3_batch"), rows["v3_push"]
            batch_time, batch_size = (f"{b['p50_ms']:.2f}", f"{b['bytes']:,.0f}") if b else ("—", "—")
            lines.append(f"| {LABELS[name]} | {CASES[case]} | {', '.join(a['routes'])} | {a['p50_ms']:.2f} | "
                         f"{batch_time} | {q['p50_ms']:.2f} | {batch_size} | {q['bytes']:,.0f} |")
    lines += ["", "## Traffic, tokens and tail latency", "",
              "MCP trips and provider HTTP requests are separate counts. IDs count values sent to "
              "the provider, including duplicates. Bytes are mean provider response bodies only. "
              "Tokens count compact o200k_base replay of the first measured input per case, "
              "including the relevant tool declarations, one grouped action, results and final answer. "
              "V2 and v3 use the same model-facing plan. Their hidden transport savings do not change "
              "the prompt. No paid inference was used in this evaluation."]
    for name, run in points.items():
        lines += ["", f"### {LABELS[name]}", "",
                  "| Case | Path | MCP trips | API calls | IDs | Bytes | Replay tokens | p50 ms | p95 ms |",
                  "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
        for case, rows in run["summary"].items():
            for mode, v in rows.items():
                lines.append(f"| {CASES[case]} | {mode} | {v['mcp']:g} | {v['api']:g} | {v['rows']:g} | "
                             f"{v['bytes']:,.0f} | {v['tokens']:,} | {v['p50_ms']:.2f} | {v['p95_ms']:.2f} |")
    lines += [
        "", "## Calibration and measurement limits", "",
        f"- {data['os']}, Python {data['python']}, SQLite {data['sqlite']}, SDK {p['sdk']}, "
        f"MCP {p['protocol']}. Real loopback HTTP, shared process and event loop, {p['delay_ms']:g} ms "
        "added per provider request. There is no simulated delay on the MCP path.",
        f"- Seed {p['seed']}. Each lookup shape uses {p['runs']} shuffled trials per route. The first "
        "20% of the ID space is for calibration, the remaining 80% for evaluation. Each trial gives "
        "every route the same ordered IDs. Lookups include plan compilation and cache lookup. Each "
        "arm has a separate compiler cache. The selector is frozen after calibration.",
        f"- Each whole-table method has one warm-up and {s['runs']} timed passes. Timers exclude "
        "discovery, validation of final answers and token accounting. Per-call input checks are included. "
        "The p95 uses nearest rank. Intervals resample paired lookup trials 2,000 times. "
        "They describe this run's variability only. Small p95 samples and correlated machine load limit inference.",
        "- Calibration costs extra. The times below sum dispatch trials for lookups and include "
        "checks for scans. The benchmark tests each eligible route deliberately. A normal application "
        "can learn incrementally from its existing traffic.",
    ]
    for name, run in points.items():
        trials = [r for group in run["training"].values() for r in group]
        lines.append(f"- {LABELS[name]} used {len(trials)} lookup calibration trials "
                     f"({sum(r['ns'] for r in trials)/1e9:.2f} s) and nine scan trials "
                     f"({scans[name]['calibration_ms']/1000:.2f} s).")
    lines += ["", "## Sources and transformations", ""]
    for name, meta in data["datasets"].items():
        lines.append(f"- [{LABELS[name]}]({meta['source']}). {meta['description']} "
                     f"Threshold < {meta['threshold']}. {meta['omitted_rows']:,} omitted rows. "
                     f"[Terms]({meta['terms']}).")
    lines += ["", "MovieLens provided by GroupLens. [Harper and Konstan, 2015](https://doi.org/10.1145/2827872). "
              "Power data from [Hébrail and Bérard, 2006](https://doi.org/10.24432/C58K54), CC BY 4.0.", ""]
    return "\n".join(lines)


def save_report(data, directory: Path):
    path = directory / "V3.md"
    path.write_text(render(data), encoding="utf-8")
    return f"Report saved to {path}"
