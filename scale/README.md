# Toolplan ScaleLab

[Benchmark report](results/REPORT.md) · [Pinned source manifest](results/sources.json) · [Runtime hashes](results/runtime.json)

This experiment compares the released Toolplan v3 optimizer with tuned v2, the official MCP SDK, and specialized SQL controls. The original lab used its own Git checkout, environment and cache on one Windows host. The [historical audit](../docs/PHASE_0.md) uses that pinned source independently of the candidate. Run all commands from the repository root. [Project guide](../README.md)

## What carried over to a larger database

**V3 automatically approached the median latency of a hand-written query.** Across full scans of 10M, 50M and 100M rows, v3 was 2.30–2.95× faster than a v2 host with manual deduplication and batching. It was 3.29–4.07× faster than MCP per partition. When v2 and MCP also computed only the requested count, all three medians were within 6% of v3. The paired intervals for both specialized controls included parity at every full-scan size. This supports pushing work into the source. It gives little reason to replace an existing efficient domain tool solely for its transport.

**The median hides the cost of testing alternatives.** V3 used SQL projection eight times and ordinary batching once in the nine 100M full scans. That batch took 810 ms. The median was 253 ms. The two specialized controls never exceeded 276 ms. For a fixed high-volume query with a strict latency limit, use the known SQL path or calibrate equivalent routes offline before freezing the selector.

**Live inference dominated total time.** Over the three scored tasks, v3 spent 257 ms in tools, compared with 1,007 ms for tuned v2 and 1,117 ms for MCP per partition. The corresponding end-to-end totals were 86.14 s, 122.53 s and 66.59 s. V3 used 81,227 reported input and output tokens, including cached input. The two native runtimes have the same replay token counts. Differences between their live totals include CLI overhead and prompt variation. The extra MCP query control failed one CLI turn on the distance task and passed a separate recheck.

## What is being measured

**Data.** The 10M and 50M tables are nested prefixes of the first 100,000,000 records in monthly [NYC TLC yellow taxi files](https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page), starting January 2023. Follow file order within each month, irrespective of pickup timestamp. Keep original duplicate observations, outliers and nulls. No records are synthesized to reach a scale target. The source is supplied by taxi technology providers and may contain errors. The benchmark does not evaluate the accuracy of fares.

[Preparation](prepare.py) assigns a one-based ordinal, extracts pickup and dropoff zone, payment code, fare and distance, and rounds fare and distance to cents and hundredths of a mile. The source hashes cover the consumed Parquet ranges. The importer can use complete files or download just the columns required. A .columns cache file is private to this loader and cannot be used as a complete Parquet file. The generated DuckDB table has no user-defined indexes. Each of 20 partitions covers the same number of consecutive IDs. All SQL uses bounded partitions and host-selected predicates. A separate GROUP BY with CASE checks answers against the complete prefix, including ordering and repeated parts.

**Execution.** The [comparison harness](harness.py) gives each route the same task. A general partition summary includes qualifying count, total rides, total cents, total distance, card count and same-zone count. The requested final output needs only the qualifying count. One bulk provider statement combines up to eight bounded ranges through UNION ALL.

| Route | Dispatch behavior |
|---|---|
| MCP per part | The official Python SDK sends a tools/call per requested partition through a loopback Streamable HTTP server, up to eight in flight. The host extracts hits from full summaries. |
| Tuned v2 | The host explicitly deduplicates IDs, partitions the plan into groups of eight, uses the released v2 bulk binding, then restores order and duplicates. Each read computes the full summary. |
| V3 auto | The unchanged optimizer can choose native scalar, bulk, SQL projection or MCP scalar. It deduplicates, partitions and restores results, with a scoped read policy. The SQL adapter supports only the hits projection. |
| V2 + SQL | An additional tuned v2 control hand-specializes both the scalar and bulk bindings to compute only hits. |
| MCP query | A specialized list-valued MCP endpoint coalesces duplicates and runs the same count-only SQL. One MCP request may issue several SQL statements. |

The four-thread DuckDB engine uses one read-only connection per harness. Database calls are synchronous, so client concurrency does not parallelize the connection. Each SQL range can use the database engine's own parallelism. The model-facing plan tool runs on the host for the native routes. MCP calls go through a real SDK server. Tool discovery and answer verification are excluded. No artificial delays are injected. This setup does not measure a cloud database or a remote MCP gateway.

**Tool-only trials.** At each scale the [runner](bench.py) uses nine repetitions of three shapes, randomizing both task order and arm order. Single-part and full scans count fares at or above varying thresholds. The repeated scan uses every partition twice and varies the minimum distance. Query thresholds change between repetitions. The repeated task requests 40 logical ranges and reads the same 20 unique ranges as the full scan. The 100M label denotes the stored prefix. A single-part request touches only 5M rows at that size. No independent observations are claimed across overlapping prefixes.

The selector starts cold at each scale and learns on measured traffic. There is no held-out calibration phase. The full and repeated tasks share a routing profile after deduplication. Because both the predicate and repetition change, differences between these tasks cannot isolate the latency benefit of deduplication. Compiler caches are separate. The timers include compilation and dispatch. Oracle queries before each trial and persistent connections make this a warm-data comparison. Confidence intervals resample whole pairs with replacement. The report includes timing distributions and routing counts. The o200k_base replay diagnostic uses one grouped action and one final answer. This does not estimate billing.

**Live workflows.** The [live runner](live.py) requests GPT-6.2 Sol with low effort on every [read-only CLI invocation](inference.py). A different model, GPT-5.4, was rejected at preflight and contributes no benchmark samples. The CLI reports usage but the measured JSON events did not attest a backend model revision. Only aggregate results, the task and relevant tool descriptions go into the model requests. The underlying trip data and reference answers stay local. Each approved plan has exactly the requested arguments. An unexpected call, wrong mapping or invalid response counts as a failure. No failed generation is silently replaced. Raw JSON includes prompts, responses and usage, with no CLI logs or session IDs.

| Snapshot | Question | Unique rows represented |
|---|---|---:|
| 10M | Highest count of fares at least $25 across 12 selected parts | 6M |
| 50M | Lowest count of distances at least five miles across six parts requested twice | 15M |
| 100M | Highest count of card payments across all 20 parts | 100M |

Each case has one scored run per model-facing interface, with identical planning instructions for v2 and v3. V2 + SQL is a tool-only control because the planner sees the same plan interface. A fresh model call proposes structured arguments. The host checks and executes those exact calls. A second call sees results and has to report the extremum and all tying IDs, preserving duplicates. The experiment tests constrained planning and interpretation through the host. Model startup, prompt caching and networking can dominate a short database operation. These twelve scored runs are an integration check, too few to rank model latency.

The fare runs overlapped downloading later months. The original [distance query attempt](results/attempts/distance-interrupted.json) stopped at the CLI before receiving a response or token counts. The complete distance and card series ran on a later date. An error event invalidates the affected CLI turn even if token counts arrive. The report keeps these failures in the scored table and lists separate diagnostic attempts. The CLI version and requested model were unchanged.

## Reproduce in PowerShell

Use Python 3.12 from the repository root. The commands below assume Windows.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
.\.venv\Scripts\python.exe -m scale.token_cache --download
.\.venv\Scripts\python.exe -m scale.token_cache --pytest -q
```

The lock file records the measured Windows environment. For a different OS, install requirements.txt. Preparation needs internet access to TLC and a few GB of free space. Omit `--download` if a verified tokenizer cache is already available. The release excludes databases, raw downloads, credentials and the Python environment. The benchmark does not require a running database server.

The next commands create a **new candidate capture** using the legacy workload definitions. The benchmark records its own source, environment and data manifest. Use a fresh directory each time. Copying v3's runtime manifest over the new one invalidates the capture. The tools-only audit reads the full database without calling a model.

```powershell
.\.venv\Scripts\python.exe -m scale.prepare
.\.venv\Scripts\python.exe -m scale.bench --runs 9 --seed 842 --out rerun
.\.venv\Scripts\python.exe -m scale.audit --tools-only --out rerun
```

The optional legacy live commands below use the signed-in Codex CLI and consume account usage. They are outside Phase 0 and are separate from [the proposed Phase 6 pilot](../docs/EVALUATION.md). Continue in the same run directory and checkout. They refuse to overwrite prior attempts. The original fare and distance jobs used separate 10M and 50M prefix files. The audit rechecks their answers against the final 100M table.

```powershell
.\.venv\Scripts\python.exe -m scale.live fare --out rerun
.\.venv\Scripts\python.exe -m scale.live distance --out rerun
.\.venv\Scripts\python.exe -m scale.live card --out rerun
.\.venv\Scripts\python.exe -m scale.report --out rerun
.\.venv\Scripts\python.exe -m scale.audit --out rerun
```

The optional command `.\.venv\Scripts\python.exe -m scale.recheck --out rerun` makes fresh model calls only for CLI failures and saves separate receipts. Regenerate the report after any rechecks. To verify the included measurements without making new model calls, prepare the database and run `.\.venv\Scripts\python.exe -m scale.audit`. The [auditor](audit.py) checks release module hashes, source coverage, ordered prefix fingerprints, independent aggregate answers, traffic, model receipts and the generated report. It checks replay-token consistency between v2 and v3. The [CLI usage reference](https://developers.openai.com/codex/noninteractive/) describes the noninteractive interface.
