# Toolplan v3 replication with 8 ms of added provider delay

**3,049,489 records across two public datasets.** 540 timed lookup workflows and 18 timed whole-table passes. Every execution matched an independent SQLite answer, including order and repeated IDs. [Raw observations](replication.json) · [Reproduce](../V3.md)

## Point lookups

Each cell reports median milliseconds. The final column divides the v2 median by the v3 median. Ratios above 1 favor v3. Brackets show a paired 95% bootstrap interval.

| Source | Reads | MCP tools | v2 | v3 auto | Tuned v2 | MCP query | v2 / v3 [95%] |
|---|---|---:|---:|---:|---:|---:|---:|
| MovieLens | 1 ID | 16.84 | 15.09 | 14.91 | 15.23 | 16.86 | 1.01 [0.95, 1.10] |
| MovieLens | 24 unique | 94.30 | 15.58 | 15.45 | 15.36 | 16.57 | 1.01 [0.67, 1.17] |
| MovieLens | 96 unique | 374.33 | 371.96 | 30.43 | 19.07 | 30.63 | 12.22 [11.52, 15.23] |
| MovieLens | 96 reads of 12 IDs | 412.99 | 376.59 | 15.53 | 23.62 | 15.82 | 24.24 [13.99, 26.48] |
| Power | 1 ID | 16.98 | 15.24 | 15.30 | 15.22 | 16.12 | 1.00 [0.93, 1.06] |
| Power | 24 unique | 86.16 | 15.70 | 15.41 | 17.76 | 16.79 | 1.02 [0.93, 1.37] |
| Power | 96 unique | 361.33 | 365.65 | 30.76 | 23.88 | 16.87 | 11.89 [10.35, 12.35] |
| Power | 96 reads of 12 IDs | 351.50 | 375.48 | 15.54 | 27.30 | 16.03 | 24.16 [13.41, 25.48] |

**MCP tools** makes one official Streamable HTTP call per record with eight in flight. **v2** is the original native runtime with its existing full-map bulk binding, capped at 32. **v3 auto** picks a route after calibration. **Tuned v2** adds hand-written client partitioning into groups of 32. **MCP query** is a dedicated server tool that coalesces duplicate IDs, partitions them and filters in SQL. It is a stronger comparison for a fixed, recurring query.

## Whole-table scans

Each timed pass covers 32 disjoint primary-key ranges. The task requests the count below the dataset threshold in each range. The host also verifies the sum. Times are medians in ms.

| Source | Rows | Matches | Standard MCP | v2 bulk | v3 auto | Selected | v2 / v3 |
|---|---:|---:|---:|---:|---:|---|---:|
| MovieLens | 1,000,209 | 163,731 | 311.62 | 196.79 | 129.45 | push | 1.52 |
| Power | 2,049,280 | 474,181 | 417.63 | 315.15 | 158.78 | push | 1.98 |

MCP requests 32 summaries. V2 gets the same summaries in one SQL statement. V3 can prune unrequested minimum, maximum, sum and row-count calculations. All three use the same database connection. SQL executes synchronously, so sending eight concurrent MCP requests does not parallelize SQLite. These trials use warm compiled plans and the same data for calibration and timing.

## Routing checks

The fixed alternatives below use v3's same deduplication and partitioning. Compare their held-out medians to automatic selection. A row can win on latency and lose on bytes. The policy minimizes predicted dispatch time, with no guarantee of an optimal choice.

| Source | Case | Chosen | Auto ms | Batch ms | SQL ms | Batch bytes | SQL bytes |
|---|---|---|---:|---:|---:|---:|---:|
| MovieLens | 1 ID | scalar | 14.91 | — | 14.91 | — | 2 |
| MovieLens | 24 unique | push | 15.45 | 15.70 | 15.40 | 2,197 | 59 |
| MovieLens | 96 unique | batch | 30.43 | 30.32 | 29.27 | 8,720 | 168 |
| MovieLens | 96 reads of 12 IDs | batch | 15.53 | 15.54 | 15.15 | 1,078 | 29 |
| Power | 1 ID | scalar | 15.30 | — | 15.00 | — | 4 |
| Power | 24 unique | push | 15.41 | 15.71 | 15.33 | 1,429 | 64 |
| Power | 96 unique | batch | 30.76 | 29.82 | 30.34 | 5,730 | 248 |
| Power | 96 reads of 12 IDs | push | 15.54 | 14.96 | 15.31 | 717 | 27 |

## Traffic, tokens and tail latency

MCP trips and provider HTTP requests are separate counts. IDs count values sent to the provider, including duplicates. Bytes are mean provider response bodies only. Tokens count compact o200k_base replay of the first measured input per case, including the relevant tool declarations, one grouped action, results and final answer. V2 and v3 use the same model-facing plan. Their hidden transport savings do not change the prompt. No paid inference was used in this evaluation.

### MovieLens

| Case | Path | MCP trips | API calls | IDs | Bytes | Replay tokens | p50 ms | p95 ms |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| 1 ID | mcp_tools | 1 | 1 | 1 | 88 | 278 | 16.84 | 31.03 |
| 1 ID | v2 | 0 | 1 | 1 | 88 | 754 | 15.09 | 17.13 |
| 1 ID | v3 | 0 | 1 | 1 | 88 | 754 | 14.91 | 16.43 |
| 1 ID | mcp_query | 1 | 1 | 1 | 2 | 308 | 16.86 | 31.51 |
| 1 ID | v2_chunks | 0 | 1 | 1 | 88 | 754 | 15.23 | 15.73 |
| 1 ID | v3_push | 0 | 1 | 1 | 2 | 754 | 14.91 | 16.30 |
| 24 unique | mcp_tools | 24 | 24 | 24 | 2,220 | 1,645 | 94.30 | 158.47 |
| 24 unique | v2 | 0 | 1 | 24 | 2,197 | 1,105 | 15.58 | 24.70 |
| 24 unique | v3 | 0 | 1 | 24 | 59 | 1,105 | 15.45 | 27.29 |
| 24 unique | mcp_query | 1 | 1 | 24 | 59 | 659 | 16.57 | 23.83 |
| 24 unique | v2_chunks | 0 | 1 | 24 | 2,197 | 1,105 | 15.36 | 16.70 |
| 24 unique | v3_batch | 0 | 1 | 24 | 2,197 | 1,105 | 15.70 | 16.87 |
| 24 unique | v3_push | 0 | 1 | 24 | 59 | 1,105 | 15.40 | 27.08 |
| 96 unique | mcp_tools | 96 | 96 | 96 | 8,813 | 5,977 | 374.33 | 450.18 |
| 96 unique | v2 | 0 | 96 | 96 | 8,813 | 2,161 | 371.96 | 377.09 |
| 96 unique | v3 | 0 | 3 | 96 | 8,720 | 2,161 | 30.43 | 31.83 |
| 96 unique | mcp_query | 1 | 3 | 96 | 168 | 1,715 | 30.63 | 32.02 |
| 96 unique | v2_chunks | 0 | 3 | 96 | 8,720 | 2,161 | 19.07 | 31.54 |
| 96 unique | v3_batch | 0 | 3 | 96 | 8,720 | 2,161 | 30.32 | 31.82 |
| 96 unique | v3_push | 0 | 3 | 96 | 168 | 2,161 | 29.27 | 32.10 |
| 96 reads of 12 IDs | mcp_tools | 96 | 96 | 96 | 8,714 | 5,917 | 412.99 | 658.68 |
| 96 reads of 12 IDs | v2 | 0 | 96 | 96 | 8,714 | 2,179 | 376.59 | 422.91 |
| 96 reads of 12 IDs | v3 | 0 | 1 | 12 | 1,078 | 2,179 | 15.53 | 29.19 |
| 96 reads of 12 IDs | mcp_query | 1 | 1 | 12 | 29 | 1,733 | 15.82 | 29.44 |
| 96 reads of 12 IDs | v2_chunks | 0 | 3 | 96 | 8,621 | 2,179 | 23.62 | 31.86 |
| 96 reads of 12 IDs | v3_batch | 0 | 1 | 12 | 1,078 | 2,179 | 15.54 | 29.14 |
| 96 reads of 12 IDs | v3_push | 0 | 1 | 12 | 29 | 2,179 | 15.15 | 28.14 |

### Power

| Case | Path | MCP trips | API calls | IDs | Bytes | Replay tokens | p50 ms | p95 ms |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| 1 ID | mcp_tools | 1 | 1 | 1 | 61 | 277 | 16.98 | 18.11 |
| 1 ID | v2 | 0 | 1 | 1 | 61 | 758 | 15.24 | 15.70 |
| 1 ID | v3 | 0 | 1 | 1 | 61 | 758 | 15.30 | 16.14 |
| 1 ID | mcp_query | 1 | 1 | 1 | 4 | 312 | 16.12 | 17.16 |
| 1 ID | v2_chunks | 0 | 1 | 1 | 61 | 758 | 15.22 | 16.16 |
| 1 ID | v3_push | 0 | 1 | 1 | 4 | 758 | 15.00 | 15.54 |
| 24 unique | mcp_tools | 24 | 24 | 24 | 1,452 | 1,524 | 86.16 | 103.13 |
| 24 unique | v2 | 0 | 1 | 24 | 1,429 | 1,195 | 15.70 | 24.00 |
| 24 unique | v3 | 0 | 1 | 24 | 64 | 1,195 | 15.41 | 23.22 |
| 24 unique | mcp_query | 1 | 1 | 24 | 64 | 749 | 16.79 | 28.70 |
| 24 unique | v2_chunks | 0 | 1 | 24 | 1,429 | 1,195 | 17.76 | 26.67 |
| 24 unique | v3_batch | 0 | 1 | 24 | 1,429 | 1,195 | 15.71 | 22.06 |
| 24 unique | v3_push | 0 | 1 | 24 | 64 | 1,195 | 15.33 | 26.45 |
| 96 unique | mcp_tools | 96 | 96 | 96 | 5,822 | 5,442 | 361.33 | 450.00 |
| 96 unique | v2 | 0 | 96 | 96 | 5,822 | 2,469 | 365.65 | 378.28 |
| 96 unique | v3 | 0 | 3 | 96 | 5,730 | 2,469 | 30.76 | 69.64 |
| 96 unique | mcp_query | 1 | 3 | 96 | 248 | 2,023 | 16.87 | 30.09 |
| 96 unique | v2_chunks | 0 | 3 | 96 | 5,730 | 2,469 | 23.88 | 31.29 |
| 96 unique | v3_batch | 0 | 3 | 96 | 5,730 | 2,469 | 29.82 | 32.50 |
| 96 unique | v3_push | 0 | 3 | 96 | 248 | 2,469 | 30.34 | 35.46 |
| 96 reads of 12 IDs | mcp_tools | 96 | 96 | 96 | 5,824 | 5,373 | 351.50 | 405.12 |
| 96 reads of 12 IDs | v2 | 0 | 96 | 96 | 5,824 | 2,355 | 375.48 | 377.75 |
| 96 reads of 12 IDs | v3 | 0 | 1 | 12 | 27 | 2,355 | 15.54 | 29.05 |
| 96 reads of 12 IDs | mcp_query | 1 | 1 | 12 | 27 | 1,909 | 16.03 | 28.01 |
| 96 reads of 12 IDs | v2_chunks | 0 | 3 | 96 | 5,731 | 2,355 | 27.30 | 30.34 |
| 96 reads of 12 IDs | v3_batch | 0 | 1 | 12 | 717 | 2,355 | 14.96 | 28.38 |
| 96 reads of 12 IDs | v3_push | 0 | 1 | 12 | 27 | 2,355 | 15.31 | 28.50 |

## Calibration and measurement limits

- Windows, Python 3.12.16, SQLite 3.55.0, SDK 2.3.0, MCP 2026-07-28. Real loopback HTTP, shared process and event loop, 8 ms added per provider request. There is no simulated delay on the MCP path.
- Seed 716. Each lookup shape uses 10 shuffled trials per route. The first 20% of the ID space is for calibration, the remaining 80% for evaluation. Each trial gives every route the same ordered IDs. Lookups include plan compilation and cache lookup. Each arm has a separate compiler cache. The selector is frozen after calibration.
- Each whole-table method has one warm-up and 3 timed passes. Timers exclude discovery, validation of final answers and token accounting. Per-call input checks are included. The p95 uses nearest rank. Intervals resample paired lookup trials 2,000 times. They describe this run's variability only. Small p95 samples and correlated machine load limit inference.
- Calibration costs extra. The times below sum dispatch trials for lookups and include checks for scans. The benchmark tests each eligible route deliberately. A normal application can learn incrementally from its existing traffic.
- MovieLens used 30 lookup calibration trials (2.34 s) and nine scan trials (1.58 s).
- Power used 30 lookup calibration trials (2.20 s) and nine scan trials (2.35 s).

## Sources and transformations

- [MovieLens](https://grouplens.org/datasets/movielens/1m/). GroupLens MovieLens 1M ratings. Category is movie ID, value is stars (1–5), note contains title and genres. No user or timestamp fields. Threshold < 3. 0 omitted rows. [Terms](https://files.grouplens.org/datasets/movielens/ml-1m-README.txt).
- [Power](https://archive.ics.uci.edu/dataset/235/individual+household+electric+power+consumption). UCI Individual Household Electric Power Consumption. Category is hour of day (0–23), value is minute-average active power converted from kW to watts, note records voltage. Missing active power rows omitted. Threshold < 300. 25,979 omitted rows. [Terms](https://creativecommons.org/licenses/by/4.0/).

MovieLens provided by GroupLens. [Harper and Konstan, 2015](https://doi.org/10.1145/2827872). Power data from [Hébrail and Bérard, 2006](https://doi.org/10.24432/C58K54), CC BY 4.0.
