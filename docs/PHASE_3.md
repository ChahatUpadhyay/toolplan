# Phase 3 · Predictable routing

**Toolplan 4.0.0a3 · Windows · Python 3.12.16 · 306 offline tests passed**

[SDK walkthrough](SDK.md#offline-calibration-and-serving) · [Routing diagram](../Architecture.md#phase-3-routing) · [Release plan](../FINAL_RELEASE_PLAN.md) · [Evaluation protocol](EVALUATION.md)

**Decision — keep the deterministic fallback as the default.** Serving made zero exploratory requests in the recorded scenarios. The 100M-row scan selected pushdown every time. In 240 MovieLens windows, the candidate used 295 provider calls and 243,341 replay tokens. The dedicated native query was faster and used fewer bytes. Frozen profiles remain opt-in. Neither the live token target nor the full execution gate has passed.

## Implementation

- [Route selection](../toolplan/routing.py) filters by semantics, route permissions and budgets. A singleton prefers scalar. For equal dispatch counts on larger reads, supported projection precedes batch. Overrides are host-only and limited to eligible reads. Writes keep their ordered Phase 2 policy.
- [Offline calibration](../toolplan/profiles.py) stores median latency, attempts and compact result bytes in versioned, immutable profiles. The host supplies provider, version and permission revisions. The lookup includes principal, allowed tools, resource, snapshot, policy scope, plan shape and effective concurrency. New inputs of the same shape can match. Payloads and IDs stay outside the profile.
- [Serving tests](../tests/test_profiles.py) cover expiry, scope changes, denied overrides, byte and attempt constraints, calibration failures, serialization, parallel accounting and drift. The SDK rejects exploratory selectors. Hosts can use `app.explain` without invoking a provider and inspect actual choices and exclusions in `result.decisions`. A failed or drifting profile is disabled for subsequent requests on that selector. No competing route is dispatched to test performance.
- [Migration](SDK.md#offline-calibration-and-serving) covers direct calls, fixed routing and host-selected overrides. The legacy low-level `RouteSelector(explore=True)` remains available for controlled v3 research. Default execution no longer learns from serving samples.

## Replaying the 810 ms probe

The [replay driver](../scale/phase3_probe.py) used the verified v3 package, the original request order and the [archived 100M samples](../scale/results/bench-100m.json). Archived whole-operation times supplied feedback only to the old selector. The historical replay reproduced all 27 decisions. On the full scan that took **810.3263 ms** with a v3 batch, the current selector chose pushdown. It chose pushdown on all 18 multi-partition plans and scalar on the nine singletons. These are decision checks. They cannot reconstruct the latency of an alternative on the original host.

### Fresh 100-million-row DuckDB run

The [new scan observations](../evidence/phase3/probe.json) used the verified, read-only taxi database. The database hash, prefix fingerprints and independent grouped SQL answers matched. Each arm had a separate connection, four DuckDB threads, 20 partitions and a maximum chunk size of eight. Three separate calibration thresholds gave three training executions each for batch and pushdown. Their six timed calls took 3,141.71 ms in total. No calibration calls were included in the serving times.

| Serving arm | Executions | p50 ms | Maximum ms | Chosen route | SQL statements per run | Total replay tokens |
|---|---:|---:|---:|---|---:|---:|
| Deterministic fallback | 9 | 246.57 | 266.56 | 9 push | 3 | 11,034 |
| Explicit frozen profile | 9 | 246.26 | 302.77 | 9 push | 3 | 11,034 |

Both routes did the same work. The frozen profile conferred no clear advantage. With nine observations, nearest-rank p95 is the maximum. This sample cannot certify tail latency. It repeats the full-scan case only.

## MovieLens event regression

The [driver](../scale/phase3_events.py) replayed the 240 known five-minute windows from [MovieLens 1M](https://grouplens.org/datasets/movielens/1m/) in chronological order. The source ZIP digest was verified. The generator excluded the earlier 240 pilot windows and used seed 1207. A seeded schedule interleaved six arms, each with a separate process, persistent connections, a read-only SQLite snapshot and loopback HTTP. Timing includes compilation, dispatch and assembly. Startup, process communication, oracle checks and token counting are separate. There was no injected delay.

All **1,440 executions** matched direct SQLite answers in order with repeats. There were 4,263 logical reads and 4,227 distinct reads summed within plans. Every window matched its archived replay count. [Raw samples and setup data](../evidence/phase3/events.json) include the schedule, SQL counts, service time, bytes, peak process memory and token breakdown.

| Arm | p50 ms | p95 ms | Max ms | Provider calls | MCP calls | Response body bytes | Replay tokens |
|---|---:|---:|---:|---:|---:|---:|---:|
| Phase 3 fixed | 2.89 | 7.93 | 14.95 | 295 | 0 | 19,127 | 243,341 |
| Pinned v3 | 2.97 | 7.82 | 21.41 | 295 | 2 | 224,093 | 243,341 |
| Manually chunked v2 | 2.67 | 7.13 | 17.38 | 296 | 0 | 376,554 | 243,341 |
| Hand-written native query | 2.23 | 4.93 | 10.09 | 295 | 0 | 15,914 | 136,301 |
| Per-tool MCP | 43.47 | 272.59 | 892.36 | 4,263 | 4,263 | 380,521 | 308,335 |
| Dedicated MCP query | 5.28 | 9.55 | 14.75 | 295 | 240 | 15,914 | 136,301 |

**Traffic and latency.** The candidate used 201 projections and 39 scalar calls at the plan level. It made the same number of provider attempts as the native query on every window. It returned **91.46% fewer provider bytes than v3**, while executing 551 SQL statements versus 442 for v3. Each push performs an additional coverage query. The native query projected even on singletons. All 39 scalar windows exceeded its byte count by more than 10%. Total bytes exceeded native by **20.19%**. The candidate's aggregate p95 also exceeded native by about 3 ms. These observations support retaining the native query when that precise interface is available.

**Token use.** Versus per-tool MCP the candidate used **21.08% fewer total replay tokens** and **18.05% fewer replay input tokens** (210,024 versus 256,274). Peak single-turn input fell from 7,492 to 1,622. Total replay was identical to v2 and v3 under their common plan interface. The dedicated query exposed a narrower contract and required the fewest tokens. These synthetic transcripts use `o200k_base` and cannot establish live uncached token use, cost or autonomous completion rates.

**Gate interpretation.** These are known regression windows in one local session. The default optimization rule requires per-shape p50 and p95 within the greater of 1 ms or 10% of the calibrated reference, no additional attempts and at most 10% extra bytes. The observed byte and tail gaps already caution against promotion. This replay does not replace the prespecified seven-shape, 25-session evaluation. No learned route was enabled by default.

MovieLens data provided by GroupLens. See the [dataset terms](https://files.grouplens.org/datasets/movielens/ml-1m-README.txt) and [Harper and Konstan, 2015](https://doi.org/10.1145/2827872). The archive and individual movie records are excluded from the evidence.

## Phase 2 versus Phase 3 SDK overhead

The [paired diagnostic](../scale/phase3_cost.py) compared the pinned Phase 2 package with default Phase 3 in [session A](../evidence/phase3/cost-40102.json) and [session B](../evidence/phase3/cost-40104.json). Each fresh process randomized matched calls for 30 warm-up blocks and 500 measured blocks per case. Each cell is **pooled p50 / p95 in microseconds** over 1,000 observations. These immediate synthetic providers isolate runtime costs. The explicit grant columns use the same host authorization check on both revisions.

| Workflow | Phase 2 | Phase 3 | Phase 2 with grant | Phase 3 with grant |
|---|---:|---:|---:|---:|
| Async direct | 24.20 / 43.60 | 24.50 / 43.50 | 26.35 / 45.80 | 26.80 / 47.20 |
| Async single plan | 97.30 / 150.80 | 101.70 / 157.10 | 101.40 / 155.20 | 108.30 / 168.30 |
| Sync direct | 213.30 / 277.00 | 215.70 / 278.10 | — | — |
| Sync single plan | 313.25 / 401.30 | 320.80 / 415.20 | — | — |
| Async 8 reads | 248.70 / 423.90 | 261.85 / 434.20 | 264.55 / 455.90 | 280.30 / 466.60 |
| Sync 8 reads | 829.75 / 1,073.20 | 845.05 / 1,079.80 | — | — |
| Sync 8 reads in one batch | 482.80 / 597.80 | 476.55 / 581.40 | — | — |
| Async 24 reads | 539.35 / 984.00 | 549.30 / 989.30 | 593.95 / 1,069.60 | 609.15 / 1,062.60 |
| Sync 24 reads | 3,319.20 / 4,096.00 | 3,309.65 / 4,085.20 | — | — |
| Sync 24 reads in one batch | 623.35 / 774.50 | 599.25 / 745.30 | — | — |

The routing checks added zero replay tokens for identical catalog and response policies. The single direct lookup still cost 227 tokens versus 499 for a value-only plan. The repeated and inventory value-only plans remained at 685 and 645 tokens with the standard catalog. Most async plan medians increased slightly. Both synchronous bulk medians decreased slightly. Separate synchronous calls still pay the cost of worker isolation.

## Verification and reproduction

Candidate `81066b79268281816af4e97d2e3a47ba28d794af` was captured with source and environment fingerprint `0c3b3ee1a9a58faad5465c77acab4881a01c20237cb3e1ec4445c3c0abc173cf`. References are Phase 2 `49e3ed3` and v3 `9007920`. The [evidence tests](../tests/test_phase3_evidence.py) audit the saved observations. Wheel and source installs passed outside the checkout on Windows, including core-only, frozen profile round-trip, CLI, stdio, HTTP and whole-plan checks. Linux and macOS remain unverified.

Use a full checkout, Python 3.12 and the [offline preparation](PHASE_0.md#offline-preparation). Stage the original MovieLens 1M ZIP and the [verified taxi snapshot](../scale/README.md) separately. Set paths to local copies. These commands require fresh output paths. Omit the database argument to check only the historical choices.

```sh
python -m scale.token_cache --pytest -q -p no:cacheprovider
python -m scale.phase3_probe --database /path/to/trips.duckdb --output probe-run.json
python -m scale.phase3_events --dataset /path/to/ml-1m.zip --output events-run.json
python -m scale.phase3_cost --runs 500 --warmups 30 --seed 40102 --output cost-a.json
python -m scale.phase3_cost --runs 500 --warmups 30 --seed 40104 --output cost-b.json
```

No external model calls, live inference spending or publication occurred. The next phase addresses the model interface, where further token reductions can be measured separately from routing.
