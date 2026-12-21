# V3 with a cold routing history

After excluding the 240 [pilot](PILOT.md) windows, sampled 240 of the remaining 55,601 nonempty five-minute windows from [MovieLens 1M](https://grouplens.org/datasets/movielens/1m/) using seed 1207. Each rating triggers a metadata lookup. Return the movie IDs released before 1990, in event order with duplicates. The timestamps and movie IDs come from the data. The query, grouping and host configuration are experimental choices. Timing gaps between events are omitted.

240 plans, 4,263 reads and 4,227 distinct reads summed within plans. 37 plans exceed the 32-record provider limit. Windows longer than 256 events are split in order at the plan limit. Tied timestamps keep file order. Every route matched an independent SQLite answer and all traffic checks.

| Route | Total ms | p50 ms | p95 ms | MCP calls | Provider calls | Body bytes | Replay tokens |
|---|---:|---:|---:|---:|---:|---:|---:|
| mcp_tools | 16,181.2 | 34.65 | 225.84 | 4,263 | 4,263 | 380,521 | 308,335 |
| v2 | 3,078.6 | 1.79 | 70.65 | 0 | 2,451 | 378,709 | 243,341 |
| v3 | 649.6 | 2.12 | 6.22 | 2 | 295 | 258,884 | 243,341 |
| v3_unbounded | 1,676.7 | 2.20 | 13.74 | 216 | 678 | 261,819 | 243,341 |
| v3_priors | 659.9 | 2.17 | 6.27 | 0 | 295 | 29,856 | 243,341 |
| v2_chunks | 582.1 | 1.93 | 5.66 | 0 | 296 | 376,554 | 243,341 |
| mcp_query | 1,052.3 | 4.13 | 6.30 | 240 | 295 | 15,914 | 136,301 |

## What the selector tried

- v3 used 95 push, 120 batch, 23 scalar, 2 mcp.
- v3_unbounded used 74 push, 122 batch, 33 scalar, 11 mcp.
- v3_priors used 157 push, 44 batch, 39 scalar.

V3 starts with empty timing history and learns on the measured requests. Cold routes are limited to those requiring the fewest provider calls. The v3_unbounded control also explores routes requiring extra calls, as in the pilot. The v3_priors control uses the same limit as v3 and fixes costs at their initial estimates. No arm receives calibration. Each arm has its own compiler cache. Requests run in chronological order, with method order shuffled per request. This is one sample on shared loopback HTTP. Discovery and token counting are outside timers. Tokens use an o200k_base transcript replay for every plan. Bytes count provider response bodies only. Totals sum service time, excluding idle time.

[Methods](../V3.md) · [Observations](events.json) · [MovieLens terms](https://files.grouplens.org/datasets/movielens/ml-1m-README.txt). MovieLens provided by GroupLens. [Harper and Konstan, 2015](https://doi.org/10.1145/2827872).
