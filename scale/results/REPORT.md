# Toolplan at 10M, 50M and 100M real trips

405 timed tool workflows matched independent DuckDB answers. 11 of 12 live workflows produced a correct final answer. All sizes are nested prefixes of one 100,000,000-row snapshot from 30 monthly [NYC TLC yellow taxi files](https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page). This measures performance on one machine and one data source. [Methods and reproduction](../README.md) · [Source manifest](sources.json)

## Execution only

Each cell is median milliseconds. Ratios divide the comparator median by the automatic v3 median. Higher than 1 favors v3. Brackets give a paired 95% bootstrap interval for tuned v2 / v3.

| Rows | Workload | MCP per part | Tuned v2 | V3 auto | V2 + SQL | MCP query | MCP / v3 | Tuned v2 / v3 [95%] |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| 10M | 1 part | 11.58 | 7.65 | 4.25 | 4.34 | 7.43 | 2.73 | 1.80 [0.71, 1.95] |
| 10M | 20 unique | 221.45 | 124.92 | 54.39 | 53.55 | 56.66 | 4.07 | 2.30 [1.99, 2.42] |
| 10M | 40 reads of 20 | 408.63 | 118.80 | 50.29 | 48.72 | 52.00 | 8.13 | 2.36 [2.10, 2.65] |
| 50M | 1 part | 25.25 | 22.06 | 8.26 | 8.06 | 12.11 | 3.06 | 2.67 [1.27, 3.02] |
| 50M | 20 unique | 489.42 | 402.32 | 141.31 | 147.01 | 149.67 | 3.46 | 2.85 [2.59, 3.01] |
| 50M | 40 reads of 20 | 999.25 | 417.09 | 135.54 | 133.15 | 134.32 | 7.37 | 3.08 [2.75, 3.25] |
| 100M | 1 part | 39.63 | 39.34 | 15.27 | 14.72 | 17.61 | 2.60 | 2.58 [0.93, 2.76] |
| 100M | 20 unique | 832.59 | 744.75 | 252.71 | 254.32 | 248.50 | 3.29 | 2.95 [2.79, 3.12] |
| 100M | 40 reads of 20 | 1677.83 | 758.96 | 230.32 | 226.87 | 228.31 | 7.28 | 3.30 [2.75, 3.47] |

Tuned v2 explicitly deduplicates and partitions the same map. V2 + SQL adds a hand-written count-only projection. MCP query exposes this same optimization as a single domain tool. Per-part MCP reads full summaries. The three high-level approaches can converge on the same database work. Different tool granularity and extra aggregation affect these comparisons alongside protocol overhead.

## Live inference

Requested **gpt-6.2-sol**, low reasoning effort, codex-cli 0.179.0-alpha.5.1. Each question has one scored run per method. Each successful run has a planning call and a final answer call. The CLI does not attest the exact backend revision. The host checks the proposed arguments and sends only aggregate results back. The model never receives the reference answer. Open a case below to inspect its evidence.

| Question | Route | Correct | Input | Cached input | Output | MCP | SQL | Tools ms | CLI s | Total s |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| [10M Fare](live-fare.json) | V3 auto | Yes | 26,657 | 21,504 | 103 | 0 | 2 | 22.04 | 52.85 | 52.87 |
| [10M Fare](live-fare.json) | MCP per part | Yes | 26,775 | 21,504 | 274 | 12 | 12 | 133.42 | 36.60 | 36.74 |
| [10M Fare](live-fare.json) | Tuned v2 | Yes | 27,071 | 21,504 | 103 | 0 | 2 | 66.19 | 53.75 | 53.82 |
| [10M Fare](live-fare.json) | MCP query | Yes | 26,184 | 21,504 | 64 | 1 | 2 | 28.43 | 108.94 | 108.97 |
| [50M Distance](live-distance.json) | V3 auto | Yes | 27,072 | 10,752 | 104 | 0 | 1 | 35.02 | 19.04 | 19.07 |
| [50M Distance](live-distance.json) | MCP per part | Yes | 27,221 | 21,504 | 264 | 12 | 12 | 372.44 | 12.69 | 13.06 |
| [50M Distance](live-distance.json) | Tuned v2 | Yes | 27,070 | 10,752 | 104 | 0 | 1 | 116.27 | 18.76 | 18.88 |
| [50M Distance](live-distance.json) | MCP query | No | 26,185 | 15,872 | 65 | 1 | 1 | 56.21 | 139.84 | 139.90 |
| [100M Card](live-card.json) | V3 auto | Yes | 27,172 | 21,504 | 119 | 0 | 3 | 199.58 | 14.00 | 14.20 |
| [100M Card](live-card.json) | MCP per part | Yes | 27,767 | 10,752 | 423 | 20 | 20 | 611.56 | 16.17 | 16.78 |
| [100M Card](live-card.json) | Tuned v2 | Yes | 27,174 | 10,752 | 119 | 0 | 3 | 824.84 | 49.00 | 49.83 |
| [100M Card](live-card.json) | MCP query | Yes | 26,699 | 10,752 | 80 | 1 | 3 | 214.68 | 9.56 | 9.78 |

Input includes cached tokens. Reasoning tokens, when present, are part of output. CLI times include launching the client, authentication, transmission, inference and any service waits. Total time adds measured tool dispatch. Discovery, oracle computation and local answer checks are outside the timers. Some live calls overlapped the acquisition of later months, so differences in elapsed model time cannot be attributed to the runtime.

### Live totals

| Route | Correct | CLI input + output | Uncached input | Tool ms | Sum of elapsed s |
|---|---:|---:|---:|---:|---:|
| V3 auto | 3/3 | 81,227 | 27,141 | 256.63 | 86.14 |
| MCP per part | 3/3 | 82,724 | 28,003 | 1117.42 | 66.59 |
| Tuned v2 | 3/3 | 81,641 | 38,307 | 1007.31 | 122.53 |
| MCP query | 2/3 | 79,277 | 30,940 | 299.32 | 258.64 |

### Additional attempts and failure accounting

The scored rows above retain failures. The separate diagnostics below are excluded from those totals. A CLI error can invalidate a turn even if usage was reported. We did not infer a model answer from the token count.

- The scored distance run through MCP query recorded the error “CLI turn failed”.
- [distance-interrupted](attempts/distance-interrupted.json) recorded “CLI exited with status 1” (no usage returned, 24.39 s elapsed).
- [recheck-distance-mcp_query](attempts/recheck-distance-mcp_query.json) passed verification (26,662 tokens, 9.72 s elapsed).

## Traffic and variability

Python 3.12.16, Windows, DuckDB 2.0.1, MCP SDK 2.3.0, protocol 2026-07-28. Real Streamable HTTP over loopback, shared synchronous DuckDB connection, four database threads, no delay injection. Each workload has 9 paired repetitions with shuffled method order. The selector learns during the measured requests, including early probes. Each size starts with empty timing history. The single-part case covers one twentieth of the prefix. The other two cover every source row. These are warm-data trials and the prefixes overlap.

MCP and SQL columns are mean physical requests and statements. Ranges are requested partition scans, including duplicates. They do not measure disk I/O. Replay tokens are mean compact o200k_base transcript counts, separate from the live CLI measurements. Nearest-rank p95 is the maximum for nine repetitions. Resampling 2,000 paired draws describes within-run variation and does not account for correlated load or shared caches.

### [10 million rows](bench-10m.json)

| Shape | Route | p50 ms | p95 ms | MCP | SQL | Ranges | Replay tokens | V3 choices |
|---|---|---:|---:|---:|---:|---:|---:|---|
| 1 part | MCP per part | 11.58 | 12.82 | 1.00 | 1.00 | 1.00 | 444 | — |
| 1 part | Tuned v2 | 7.65 | 8.54 | 0.00 | 1.00 | 1.00 | 884 | — |
| 1 part | V3 auto | 4.25 | 11.09 | 0.11 | 1.00 | 1.00 | 884 | scalar × 1, mcp × 1, push × 7 |
| 1 part | V2 + SQL | 4.34 | 4.84 | 0.00 | 1.00 | 1.00 | 884 | — |
| 1 part | MCP query | 7.43 | 8.87 | 1.00 | 1.00 | 1.00 | 429 | — |
| 20 unique | MCP per part | 221.45 | 245.95 | 20.00 | 20.00 | 20.00 | 2,059 | — |
| 20 unique | Tuned v2 | 124.92 | 148.55 | 0.00 | 3.00 | 20.00 | 1,188 | — |
| 20 unique | V3 auto | 54.39 | 113.54 | 0.00 | 3.00 | 20.00 | 1,188 | push × 8, batch × 1 |
| 20 unique | V2 + SQL | 53.55 | 72.39 | 0.00 | 3.00 | 20.00 | 1,188 | — |
| 20 unique | MCP query | 56.66 | 73.30 | 1.00 | 3.00 | 20.00 | 733 | — |
| 40 reads of 20 | MCP per part | 408.63 | 444.04 | 40.00 | 40.00 | 40.00 | 3,677 | — |
| 40 reads of 20 | Tuned v2 | 118.80 | 141.75 | 0.00 | 3.00 | 20.00 | 1,504 | — |
| 40 reads of 20 | V3 auto | 50.29 | 118.24 | 0.00 | 3.00 | 20.00 | 1,504 | batch × 1, push × 8 |
| 40 reads of 20 | V2 + SQL | 48.72 | 54.55 | 0.00 | 3.00 | 20.00 | 1,504 | — |
| 40 reads of 20 | MCP query | 52.00 | 56.30 | 1.00 | 3.00 | 20.00 | 1,049 | — |

### [50 million rows](bench-50m.json)

| Shape | Route | p50 ms | p95 ms | MCP | SQL | Ranges | Replay tokens | V3 choices |
|---|---|---:|---:|---:|---:|---:|---:|---|
| 1 part | MCP per part | 25.25 | 31.48 | 1.00 | 1.00 | 1.00 | 448 | — |
| 1 part | Tuned v2 | 22.06 | 25.00 | 0.00 | 1.00 | 1.00 | 884 | — |
| 1 part | V3 auto | 8.26 | 28.35 | 0.11 | 1.00 | 1.00 | 884 | scalar × 1, mcp × 1, push × 7 |
| 1 part | V2 + SQL | 8.06 | 9.63 | 0.00 | 1.00 | 1.00 | 884 | — |
| 1 part | MCP query | 12.11 | 13.63 | 1.00 | 1.00 | 1.00 | 429 | — |
| 20 unique | MCP per part | 489.42 | 603.05 | 20.00 | 20.00 | 20.00 | 2,129 | — |
| 20 unique | Tuned v2 | 402.32 | 447.26 | 0.00 | 3.00 | 20.00 | 1,188 | — |
| 20 unique | V3 auto | 141.31 | 444.74 | 0.00 | 3.00 | 20.00 | 1,188 | batch × 1, push × 8 |
| 20 unique | V2 + SQL | 147.01 | 167.06 | 0.00 | 3.00 | 20.00 | 1,188 | — |
| 20 unique | MCP query | 149.67 | 165.93 | 1.00 | 3.00 | 20.00 | 733 | — |
| 40 reads of 20 | MCP per part | 999.25 | 1159.05 | 40.00 | 40.00 | 40.00 | 3,817 | — |
| 40 reads of 20 | Tuned v2 | 417.09 | 459.53 | 0.00 | 3.00 | 20.00 | 1,504 | — |
| 40 reads of 20 | V3 auto | 135.54 | 410.36 | 0.00 | 3.00 | 20.00 | 1,504 | push × 8, batch × 1 |
| 40 reads of 20 | V2 + SQL | 133.15 | 141.03 | 0.00 | 3.00 | 20.00 | 1,504 | — |
| 40 reads of 20 | MCP query | 134.32 | 149.87 | 1.00 | 3.00 | 20.00 | 1,049 | — |

### [100 million rows](bench-100m.json)

| Shape | Route | p50 ms | p95 ms | MCP | SQL | Ranges | Replay tokens | V3 choices |
|---|---|---:|---:|---:|---:|---:|---:|---|
| 1 part | MCP per part | 39.63 | 44.92 | 1.00 | 1.00 | 1.00 | 450 | — |
| 1 part | Tuned v2 | 39.34 | 41.14 | 0.00 | 1.00 | 1.00 | 886 | — |
| 1 part | V3 auto | 15.27 | 45.13 | 0.11 | 1.00 | 1.00 | 886 | scalar × 1, mcp × 1, push × 7 |
| 1 part | V2 + SQL | 14.72 | 16.33 | 0.00 | 1.00 | 1.00 | 886 | — |
| 1 part | MCP query | 17.61 | 19.67 | 1.00 | 1.00 | 1.00 | 431 | — |
| 20 unique | MCP per part | 832.59 | 908.32 | 20.00 | 20.00 | 20.00 | 2,177 | — |
| 20 unique | Tuned v2 | 744.75 | 795.17 | 0.00 | 3.00 | 20.00 | 1,226 | — |
| 20 unique | V3 auto | 252.71 | 810.33 | 0.00 | 3.00 | 20.00 | 1,226 | batch × 1, push × 8 |
| 20 unique | V2 + SQL | 254.32 | 274.78 | 0.00 | 3.00 | 20.00 | 1,226 | — |
| 20 unique | MCP query | 248.50 | 275.03 | 1.00 | 3.00 | 20.00 | 771 | — |
| 40 reads of 20 | MCP per part | 1677.83 | 1795.54 | 40.00 | 40.00 | 40.00 | 3,904 | — |
| 40 reads of 20 | Tuned v2 | 758.96 | 805.55 | 0.00 | 3.00 | 20.00 | 1,571 | — |
| 40 reads of 20 | V3 auto | 230.32 | 721.44 | 0.00 | 3.00 | 20.00 | 1,571 | push × 8, batch × 1 |
| 40 reads of 20 | V2 + SQL | 226.87 | 261.06 | 0.00 | 3.00 | 20.00 | 1,571 | — |
| 40 reads of 20 | MCP query | 228.31 | 261.35 | 1.00 | 3.00 | 20.00 | 1,116 | — |
