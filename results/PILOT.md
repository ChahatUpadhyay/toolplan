# Pilot before limiting exploration overhead

Sampled 240 of 55,841 nonempty five-minute windows from [MovieLens 1M](https://grouplens.org/datasets/movielens/1m/) using seed 905. Each rating triggers a metadata lookup. Return the movie IDs released before 1990, in event order with duplicates. The timestamps and movie IDs come from the data. The query, grouping and host configuration are experimental choices. Timing gaps between events are omitted.

241 plans, 4,278 reads and 4,208 distinct reads summed within plans. 38 plans exceed the 32-record provider limit. Windows longer than 256 events are split in order at the plan limit. Tied timestamps keep file order. Every route matched an independent SQLite answer and all traffic checks.

| Route | Total ms | p50 ms | p95 ms | MCP calls | Provider calls | Body bytes | Replay tokens |
|---|---:|---:|---:|---:|---:|---:|---:|
| mcp_tools | 17,389.0 | 35.16 | 265.70 | 4,278 | 4,278 | 383,478 | 311,431 |
| v2 | 3,554.0 | 2.04 | 85.46 | 0 | 2,649 | 381,849 | 246,524 |
| v3 | 1,676.5 | 2.54 | 19.67 | 176 | 643 | 212,543 | 246,524 |
| v3_priors | 769.9 | 2.58 | 7.22 | 0 | 316 | 33,148 | 246,524 |
| v2_chunks | 656.6 | 2.08 | 6.08 | 0 | 302 | 379,502 | 246,524 |
| mcp_query | 1,257.6 | 4.83 | 7.59 | 241 | 301 | 18,709 | 139,038 |

## What the selector tried

- v3 used 120 push, 96 batch, 14 scalar, 11 mcp.
- v3_priors used 146 push, 26 batch, 69 scalar.

V3 starts with empty timing history and learns on the measured requests, including the cost of exploring individual MCP and scalar calls. The v3_priors control fixes the selector at its initial cost estimates. Neither receives calibration. Each arm has its own compiler cache. Requests run in chronological order, with method order shuffled per request. This is one sample on shared loopback HTTP. Discovery and token counting are outside timers. Tokens use an o200k_base transcript replay for every plan. Bytes count provider response bodies only. Totals sum service time, excluding idle time.

[Methods](../V3.md) · [Observations](pilot.json) · [MovieLens terms](https://files.grouplens.org/datasets/movielens/ml-1m-README.txt). MovieLens provided by GroupLens. [Harper and Konstan, 2015](https://doi.org/10.1145/2827872).
