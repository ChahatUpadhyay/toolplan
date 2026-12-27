# Phase 5 · Results across four environments

**468 offline tests passed on Windows · 810 verified taxi executions · No live model calls**

[Run the fixtures](ENVIRONMENTS.md) · [Frozen workloads and budgets](PHASE_5_PROTOCOL.md) · [Evidence checks](../tests/test_phase5_evidence.py) · [Release decision](../FINAL_RELEASE_PLAN.md)

**What to use.** Batch independent remote reads when the provider can accept a list. Use a compact plan when later operations need earlier outputs. Choose a dedicated aggregate when the data source already offers it. For large searches, indexing can cut server time but cannot shrink the answer the model must inspect.

The measurements use the 4.0.0a4 SDK at `b585e12`, Python 3.12.16 and Windows 11. **All token counts are offline replay.** They include full fresh inputs, outputs and repeated history using `o200k_base`. They omit model-specific framing, hidden work, caching and billing. The captures include source hashes and package versions. Each family has its own provider and comparison. Do not pool their timing samples.

## High-frequency API

[Loopback observations and server logs](../evidence/phase5/api.json) · [HTTP adapter](../scale/phase5_api.py)

A synthetic inventory service accepted up to 32 IDs. All 33 timed workflows passed their independent order, digest and byte checks. The comparison used one primed HTTP/1.1 pool per leg, no added latency and one observation per cell. A scalar wave returns all rows to the model. A compact plan returns matching IDs. Both take two replay turns. The relay and direct batched routes have identical model inputs and outputs.

| Workload | Provider attempts, scalar → batched | Scalar ms | Batched ms | Batched via relay ms | Total tokens, scalar → batched |
|---|---:|---:|---:|---:|---:|
| 1 ID | 1 → 1 | 1.19 | 1.46 | 3.79 | 243 → 494 |
| 31 IDs | 31 → 1 | 31.90 | 1.81 | 2.64 | 1,573 → 885 |
| 32 IDs | 32 → 1 | 34.05 | 2.27 | 3.46 | 1,592 → 877 |
| 33 IDs | 33 → 2 | 35.77 | 4.89 | 5.38 | 1,633 → 889 |
| 96 IDs | 96 → 3 | 104.21 | 7.52 | 10.96 | 4,397 → 1,713 |
| 256 IDs | 256 → 8 | 298.62 | 19.93 | 31.55 | 11,310 → 3,661 |
| 96 reads of 12 IDs | 96 → 1 | 102.00 | 2.96 | 4.65 | 4,239 → 1,553 |
| 96 IDs, 1,024-byte notes | 96 → 3 | 113.17 | 7.24 | 13.29 | 16,301 → 1,713 |
| 96 IDs, concurrency one | 96 → 3 | 94.76 | 6.15 | 9.20 | 4,397 → 1,713 |

**Two fault cases** used 33 IDs each. The first attempt received a 429 with zero retry delay or lost its reply. Every arm made exactly one retry per case. Each ended with 34 scalar or three batched attempts and the expected ordered answer. The 429 case took 38.20, 5.47 and 8.42 ms for scalar, batched and relay. The lost reply took 32.47, 5.85 and 9.84 ms. Expired credentials sent zero requests, denied access returned 403 and the oversized preflight returned 400.

Across all 11 scenarios, direct batching reduced origin attempts from **805 to 29**. Replay input fell from 39,662 to 11,883 tokens and combined tokens fell from 48,951 to 15,276. The large-note case accounts for a substantial share. Provider response bodies fell only from 147,911 to 141,724 bytes. The host still fetched full rows and selected the IDs locally. Relaying added another 3,731 request and 141,724 response body bytes on the second leg. Headers and TCP overhead were excluded. A single lookup cost more through the plan.

**External and simulated traffic.** No genuine remote trial or artificial delay was timed. All HTTP observations above were loopback. The host-controlled HTTPS adapter was contract-tested locally. No real service credential was used.

## Search over a pinned public repository

[Source inventory, path and line citations](../evidence/phase5/repository.json) · [CPython snapshot](https://github.com/python/cpython/tree/2dc476bcb9142cd25d7e1d52392b73a3dcdf1756) · [Indexer and independent oracle](../scale/phase5_repository.py)

The scanner admitted 2,871 source files totaling 60,514,731 bytes. It excluded 18 ignored entries, 1,814 other files and 373 directories. Loading took 426 ms. Building the 170,721-identifier index took 5.18 s. Packed postings used 40,577,000 bytes before dictionary and other Python overhead. The comparison measures an in-memory scan and a prebuilt index over identical allowed bytes, with one warm pair then five measured pairs per symbol.

| ASCII identifier | Cited lines | Scan median ms | Index median ms | Pages | Total replay tokens per arm |
|---|---:|---:|---:|---:|---:|
| `PyLong_FromLong` | 675 | 210.980 | 2.038 | 22 | 120,690 |
| `PyObject_CallNoArgs` | 36 | 95.125 | 0.235 | 2 | 1,752 |
| `PyUnstable_Long_IsCompact` | 6 | 18.648 | 0.118 | 1 | 436 |
| `toolplan_missing_40101` | 0 | 15.605 | 0.097 | 1 | 302 |

The first row saved about 209 ms per warm lookup. At that observed difference the build would need about 25 similar lookups to pay for itself. Both arms returned exactly the same citations. Replaying 22 pages required 23 model turns, 112,969 input tokens in total and a peak input of 9,117 tokens. A bound on each page does not bound cumulative context. Ask for a count or narrower scope when the task permits it.

An untimed synthetic archive checked generated code, ignored directories, symlinks and rename behavior. The changed revision rejected the original index and continuation. The new index returned only current paths.

## Independent analytics on SQLite

[Power measurements](../evidence/phase5/power.json) · [Driver and second parser](../scale/phase5_power.py)

The [UCI household power dataset](https://doi.org/10.24432/C58K54) supplied 2,075,259 minutes, including 25,979 missing active-power readings. SQLite retained these as NULL. An independent CSV parser using decimal conversion verified the full frequency table. Each connection was read-only. Both arms ran the same grouped SQL for nonempty requests. The candidate expanded a compact map with projection. The dedicated control exposed the grouped query directly.

| Task group | Pairs | Compact median ms | Dedicated median ms | Combined tokens, compact → dedicated |
|---|---:|---:|---:|---:|
| 24 ordered hours | 15 | 250.699 | 256.191 | 13,014 → 9,789 |
| Ordered hours and reverse | 15 | 257.000 | 255.351 | 18,600 → 15,375 |
| Empty input | 3 | 0.135 | 0.167 | 1,491 → 846 |
| Missing hour among valid hours | 3 | 20.297 | 20.856 | 1,608 → 963 |

Each arm issued 33 statements across 36 requests. The 300 W query for hours 0, 24 and 23 returned `[58620, null, 67624]`. Hour 24 was absent. Real hours with no qualifying reading returned zero, including ties at the highest threshold. Every repeated position was restored. Compact plans required **34,713** combined tokens versus **26,973** for the dedicated control. The compact route returned 8,757 internal provider bytes versus 5,445 for the dedicated route. Matching SQL work does not guarantee equal interface overhead.

Data from Georges Hebrail and Alice Berard, Individual Household Electric Power Consumption, 2006, UCI Machine Learning Repository, [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Changes include integer watt conversion and hourly aggregation.

## DuckDB taxi runs with actual MCP

[Raw taxi observations and schedule](../evidence/phase5/taxi.json) · [Driver](../scale/phase5_taxi.py) · [NYC TLC snapshot](../scale/results/sources.json)

The 100-million-row read-only file matched its SHA-256 and all three logical fingerprints. A grouped SQL query supplied independent ordered counts. Each of 135 tasks ran on six routes, with **810 verified executions** in total. The tables separate the original matrix from the controlled duplication experiment.

Per-part MCP and the dedicated MCP query used the official SDK over persistent loopback Streamable HTTP. Frozen v3 used its original online selector. Tuned v2 manually coalesced and split each mapped request. Projected v2 also computed only the requested count. The candidate used compact plans, fixed routing and a grant restricted to the relevant partition and predicate types. Each arm and size had a dedicated worker with one read-only connection, four DuckDB threads and a 448 MB engine limit.

The largest observed peak resident set for a single worker was 619.4 MiB. This includes Python and other allocations beyond the DuckDB engine limit. Windows logged two `ConnectionResetError` callbacks while closing sockets after the final 45-of-45 checkpoint. The worker shutdown and source check completed. All observations and call counts were retained. The transport teardown warrants a separate check before release.

### Original matrix

The table shows median milliseconds over nine paired trials per task and arm. Timing starts with SDK submission and includes execution and result handling. Process setup, warm-up, parent IPC, the oracle and token replay were outside timing. A single lookup covers one of 20 partitions. Full fare spans 20 partitions. Repeated distance requests 40 positions from those 20 partitions.

| Rows | Task | Candidate | Frozen v3 | Tuned v2 | Projected v2 | Per-part MCP | MCP query |
|---|---|---:|---:|---:|---:|---:|---:|
| 10M | Single fare | 8.29 | 4.20 | 7.45 | 4.31 | 10.12 | 7.35 |
| 10M | Full fare | 54.26 | 53.50 | 117.89 | 52.49 | 164.24 | 55.22 |
| 10M | Repeated distance | 52.34 | 50.19 | 120.12 | 52.32 | 336.52 | 54.82 |
| 50M | Single fare | 24.53 | 8.78 | 20.75 | 8.96 | 25.21 | 12.25 |
| 50M | Full fare | 140.99 | 145.55 | 402.77 | 140.81 | 445.96 | 139.78 |
| 50M | Repeated distance | 132.08 | 128.55 | 405.25 | 133.33 | 894.73 | 132.37 |
| 100M | Single fare | 44.95 | 16.65 | 42.38 | 14.68 | 45.62 | 17.48 |
| 100M | Full fare | 269.20 | 286.96 | 835.46 | 267.77 | 870.64 | 271.80 |
| 100M | Repeated distance | 235.75 | 247.14 | 830.20 | 237.16 | 1740.70 | 232.38 |

Totals below cover the 81 original tasks per arm. The eight-position chunk limit applies to the source. A query tool can issue several SQL statements behind a single MCP call. The MCP column counts tool invocations after discovery.

| Interface | Input tokens | Generated tokens | Combined | SQL statements | MCP calls |
|---|---:|---:|---:|---:|---:|
| Compact candidate | 64,391 | 13,118 | 77,509 | 189 | 0 |
| Frozen v3 | 83,642 | 13,874 | 97,516 | 189 | 3 |
| Tuned v2 | 83,642 | 13,874 | 97,516 | 189 | 0 |
| Projected v2 | 83,642 | 13,874 | 97,516 | 189 | 0 |
| Per-part MCP | 134,174 | 37,769 | 171,943 | 1,647 | 1,647 |
| MCP query | 50,108 | 10,553 | 60,661 | 189 | 81 |

Combined candidate tokens were **54.9% below per-part MCP** and **20.5% below frozen v3**. The dedicated MCP query used **21.7% fewer** than the compact candidate. On the 100M full fare case, across nine trials the candidate used 8,820 tokens, per-part MCP used 19,593 and dedicated MCP used 6,939. All three took two replay turns per task. The per-part control returns additional aggregate fields. These are different tool contracts and different amounts of provider work. The result cannot isolate transport overhead.

**Single-partition regression.** At 100M rows, the candidate took 44.95 ms and 5,760 tokens across nine replay transcripts, compared with 17.48 ms and 3,879 tokens for the dedicated query. Times here are per-task medians. The fixed singleton route read the full aggregate row while the projected controls computed only hits. The next comparison should exercise a projected singleton without changing the declared result contract.

### Duplication at fixed selectivity

Each pair uses the same fare threshold and 20 partitions. The second request appends the reverse order. Thresholds change only across trials. Each cell gives the 20-position → 40-position median in milliseconds.

| Rows | Candidate | Frozen v3 | Tuned v2 | Projected v2 | Per-part MCP | MCP query |
|---|---:|---:|---:|---:|---:|---:|
| 10M | 52.21 → 53.97 | 51.77 → 53.62 | 118.25 → 113.91 | 52.50 → 51.47 | 168.69 → 331.86 | 54.32 → 54.00 |
| 50M | 141.87 → 141.97 | 141.67 → 143.15 | 403.78 → 404.07 | 138.95 → 145.70 | 445.60 → 895.80 | 146.61 → 141.21 |
| 100M | 261.85 → 271.67 | 289.44 → 291.58 | 851.65 → 858.65 | 255.33 → 255.99 | 865.85 → 1722.99 | 256.73 → 259.43 |

The candidate issued three SQL statements for both inputs, with projected groups of 8, 8 and 4. Per-part MCP went from 20 to 40 tool calls. The candidate restored every repeated position. Its prompt and answer still grew with the number of positions. A single partition used a scalar path where the extra plan description can outweigh savings. Nine observations are descriptive and cannot validate a tail-latency guarantee.


## Stateful checkout

[Transaction evidence](../evidence/phase5/checkout.json) · [Ledger, reconciliation and provider](../scale/phase5_checkout.py)

Each scenario used a separate disposable SQLite file. Two products started with 10 and 20 units. The workflow read both, reserved 2 and 3 units, confirmed the order and checked the balances again. A separate connection verified each ledger entry and balance.

| Scenario | Initial dispatches | Verified outcome |
|---|---:|---|
| Compact success | 4 | Two batch reads and two writes. Available stock ended at 8 and 17, with zero held units. |
| Sequential control | 6 | Same final balances and four per-SKU journal entries. |
| Concurrent sale | 2 | A separate connection sold one unit before reserve. Stale revisions blocked the order. Only that sale remained. |
| Short read batch | 1 | Invalid output stopped execution before the first write. |
| Failure during reserve | 2 | Both stock and ledger changes rolled back together. |
| Reserve committed, reply lost | 2 | Unknown outcome stopped the workflow. The reopened journal showed a valid hold. Only confirm and reread ran after recovery. |
| Confirm committed, reply lost | 3 | Unknown outcome stopped the workflow. The journal showed a confirmed order. Only the final read ran after recovery. |

Both restart cases replaced the SDK and database connection in the same process. They ended with the same four row effects as a single successful order. This behavior depends on the provider's durable journal. The runtime cannot infer the state of an arbitrary external service.

The successful literal control used **five replay turns and 2,066 tokens**. The compact plan used **two turns and 787 tokens**, a 61.91% reduction. Input alone fell from 1,903 to 671. Neither recovery scenario was included in these success-only token totals. Faults have no timing claim.

## Evidence integrity and remaining work

The [first attempt](../evidence/phase5/attempt-1) at `e34dcaa` failed the final provenance check on all five captures. Restoring the entire Windows process environment erased an empty Git configuration value. A new process verified the original source digests against that commit. Those records retain their failed status and are excluded from the tables. The [revised protocol](PHASE_5_PROTOCOL.md) changed the tokenizer setup to restore only its own variable, verified Git before timing, and used fresh schedule seeds. The fixed regression tasks remain known workloads.

The [evidence tests](../tests/test_phase5_evidence.py) check schedules, source identity, raw timing summaries, transcript costs, HTTP accounting, citations, transaction effects and the independent historical taxi answers. Reproduction requires the [local fixture guide](ENVIRONMENTS.md). The [release gates](EVALUATION.md) still require a separate held-out comparison, live metered usage after approval and independent hosts. No package release, production deployment or live model run occurred in this phase.
