# Phase 6 validation results

**Decision — keep profiles opt-in. All seven critical lookup patterns failed at least one release check.** The candidate returned correct ordered answers and often beat the general-purpose controls. A hand-written projection was faster on every critical median. The live token goal remains unmeasured.

[Protocol](PHASE_6_PROTOCOL.md) · [Reproduction guide](PHASE_6_GUIDE.md) · [Scorecard](../evidence/phase6/scorecard.json) · [Run manifest](../evidence/phase6/study/manifest.json) · [Raw lookups](../evidence/phase6/study/trials.jsonl.gz) · [Raw taxi measurements](../evidence/phase6/study/taxi.json) · [Schedule](../evidence/phase6/study/schedule.json.gz)

## What ran

On 27 December 2026 UTC we executed **33,190 workflows in 1,335 seconds** on one Windows 11 host with 16 logical CPUs. The measured source was `6259412346b611fd72aa05fa3f990b7bf7b54e80`. V2 and v3 came from `9007920c0c7320638e9542e2dfecb8a904a1aea9`. Python 3.12.16, MCP 2.3.0, SQLite 3.55.0, DuckDB 2.0.1 and tiktoken 0.14.0 were used. No remote workload or model inference ran.

| Stage | Workflows | Use |
|---|---:|---|
| Calibration | 560 | Choose the faster reference per pattern, then freeze the candidate profile |
| Warmup | 700 | One input per pattern, arm and session, excluded from scoring |
| Critical lookups | 28,000 | 25 independent sessions × 40 observations per pattern and arm |
| Diagnostics | 1,680 | Eight arms × 30 matched inputs per pattern |
| Known MovieLens windows | 1,440 | 240 chronological tasks × six arms |
| Taxi regressions | 810 | 486 original and 324 controlled trials |

No recorded execution failed, retried or was replaced. The Windows event loop emitted nine connection-reset warnings in connection-close callbacks. The service counters, ordered checks, complete schedules and stored outcomes show no failed workflow associated with those warnings. They remain a limitation of this capture.

The [scorer](../scripts/phase6_score.py) reconstructed the 1,000,209-rating schedule and both SQLite answer sets from the pinned MovieLens ZIP. It checked the captured answers for the taxi matrix against the archived independent grouped-query results. The public-only recomputation produced the same numbers. Without the ZIP it relies on the recorded MovieLens answer digests.

## Critical lookup gate

All seven calibration decisions picked the hand-written native projection over chunked v2. Candidate serving used the scoped compact SDK. V3 used its original selector. The native route coalesced duplicates and requested only matches. V2 chunked the full sequence. Times below are milliseconds, including compilation or cache lookup, execution and checked output. Each cell summarizes 1,000 observations. The last pattern requests 96 positions drawn from 12 distinct IDs.

| IDs | Candidate p50 | Native p50 | V3 p50 | V2 p50 | Candidate p95 | Native p95 | Candidate max | Compile p50 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 2.86 | 2.40 | 2.88 | 2.55 | 5.08 | 4.26 | 13.63 | 0.187 |
| 31 | 3.81 | 2.76 | 4.48 | 3.89 | 6.83 | 4.84 | 9.54 | 0.227 |
| 32 | 3.65 | 2.64 | 4.36 | 3.68 | 8.19 | 5.61 | 12.62 | 0.225 |
| 33 | 5.24 | 4.04 | 5.91 | 5.21 | 14.60 | 12.60 | 60.10 | 0.229 |
| 96 | 8.87 | 6.31 | 11.60 | 9.60 | 20.78 | 13.90 | 90.78 | 0.316 |
| 256 | 20.88 | 15.51 | 27.36 | 24.06 | 51.85 | 49.45 | 257.01 | 0.524 |
| 96 of 12 | 4.46 | 2.41 | 5.88 | 9.26 | 18.08 | 10.01 | 29.48 | 0.342 |

The [frozen gate](EVALUATION.md) subtracts the native time and the greater of 1 ms or 10% of that native percentile from the candidate time. A positive lower bound fails. An interval crossing zero is inconclusive. The estimates below resample complete paired sessions 10,000 times with seed 40103. Each pattern needs both upper bounds at or below zero, no extra attempts and response bytes within 110% of native for every successful pair.

| IDs | p50 excess, 95% interval in ms | p95 excess, 95% interval in ms | Failed checks | Inconclusive checks |
|---|---:|---:|---|---|
| 1 | [−0.59, −0.35] | [−0.53, 1.06] | Bytes | p95 |
| 31 | [−0.02, 0.32] | [0.56, 1.07] | p95 | p50 |
| 32 | [−0.09, 0.27] | [0.71, 2.23] | p95 | p50 |
| 33 | [0.08, 0.51] | [0.73, 4.14] | p50, p95 | None |
| 96 | [1.40, 2.34] | [3.92, 8.06] | p50, p95 | None |
| 256 | [3.40, 4.71] | [−7.44, 6.39] | p50 | p95 |
| 96 of 12 | [0.81, 1.49] | [3.06, 8.54] | p50, p95 | None |

**Where the gap comes from.** The two routes made identical provider-attempt counts on all 7,000 pairs. All 1,000 singleton requests used scalar reads, returning 91,977 response-body bytes in total versus 3,420 for projection. Every singleton exceeded the byte allowance. All other candidate requests used pushdown and matched the native response bytes, statement counts and attempts. At 256 IDs the median compile cost was 0.52 ms while the median elapsed time excluding compilation was still 20.35 ms. Compilation alone cannot explain the gap. Further profiling should separate argument validation, policy checks, result assembly and scheduling.

**Profile behavior.** The drift guard tripped on 12 warmups and 50 scored requests. Subsequent requests fell back to deterministic serving in that session. The numbers of scored requests reporting `drift_disabled` in table order were 911, 40, 0, 72, 236, 99 and 136. The candidate spent 2.26 seconds inside its 140 calibration executions. Median candidate worker startup was 1,785 ms, including 14.81 ms for discovery, versus 1,568 ms and 12.29 ms for native. All workers initialized the common loopback fixture. Peak candidate worker memory across critical sessions was 84.7 MiB. Setup is outside steady timing.

## What batching, reuse and MCP changed

These are diagnostic medians in ms, from one session of 30 pairs per shape. Disabling reuse retains batching and pushdown. Disabling batching limits projection to one ID. Disabling pushdown leaves bulk reads available. Fixed serving disables profile selection. These changes can also affect which calibration keys apply. The final column gives the median paired time added by routing the same compact plan through MCP.

| IDs | Candidate | No reuse | No batching | No pushdown | Fixed | Per-tool MCP | Plan MCP | Query MCP | Plan MCP delta |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 2.63 | 2.70 | 2.68 | 2.69 | 2.59 | 5.34 | 5.75 | 5.30 | +3.04 |
| 31 | 2.94 | 3.05 | 49.32 | 3.40 | 3.09 | 122.78 | 5.69 | 4.80 | +2.79 |
| 32 | 3.22 | 3.39 | 53.91 | 3.47 | 3.10 | 141.08 | 6.24 | 4.92 | +3.04 |
| 33 | 11.08 | 10.06 | 131.66 | 10.67 | 10.03 | 319.69 | 17.62 | 14.80 | +5.75 |
| 96 | 8.25 | 8.45 | 172.13 | 8.83 | 7.94 | 435.24 | 11.82 | 9.77 | +3.49 |
| 256 | 19.11 | 20.08 | 437.42 | 22.94 | 20.51 | 1,115.55 | 24.14 | 17.68 | +4.14 |
| 96 of 12 | 4.26 | 7.43 | 20.75 | 4.39 | 3.98 | 382.87 | 6.97 | 5.36 | +2.86 |

- **Batching** reduced provider requests from 256 to eight per 256-ID task. With repeated IDs, reuse reduced the work from 96 positions in three requests to 12 positions in one. Both returned the same 96-position ordering before filtering.
- **Transport** was comparable on all 210 candidate versus whole-plan MCP pairs. They matched route, response, physical work and replay counts. Both used 343,127 replay tokens. The extra 2.79–5.75 ms across pattern medians measures the loopback MCP path including dispatch. Per-tool MCP used 1,031,556 replay tokens and a different contract. The dedicated query used 306,167.
- **Known event regression** matched 240 of 240 pairs between hand-written native and dedicated MCP, with a median paired addition of 3.07 ms. Both used 136,301 replay tokens. The candidate took 2.89 ms at the median and used 243,341 tokens with the legacy descriptor, identical in token count to v2 and v3. Per-tool MCP took 52.28 ms and used 308,335 tokens. Only the native versus dedicated pair isolates transport here.

## Real taxi records

Median checked execution in milliseconds. Each arm has nine observations per cell. Sizes are nested prefixes from one 100M-row snapshot. The full case scans 20 fare partitions. The repeated and single-partition tasks use different predicates. The last two rows per size hold the fare threshold constant within each pair and append the reverse sequence to isolate duplication.

| Rows | Task | Candidate | V3 | V2 tuned | V2 projected | Per-part MCP | Query MCP |
|---|---|---:|---:|---:|---:|---:|---:|
| 10M | Full | 101.93 | 98.88 | 219.69 | 97.47 | 313.64 | 99.35 |
| 10M | Repeated | 98.20 | 122.36 | 214.66 | 89.23 | 593.04 | 95.61 |
| 10M | Single | 15.15 | 8.39 | 14.90 | 6.85 | 19.73 | 13.51 |
| 10M | Fare × 1 | 48.84 | 48.03 | 113.28 | 48.07 | 161.04 | 53.21 |
| 10M | Fare × 2 | 53.27 | 52.16 | 114.68 | 49.68 | 338.73 | 56.35 |
| 50M | Full | 153.70 | 227.52 | 433.67 | 148.37 | 485.81 | 159.60 |
| 50M | Repeated | 148.24 | 153.18 | 441.35 | 138.50 | 951.28 | 155.82 |
| 50M | Single | 26.16 | 12.99 | 25.10 | 8.87 | 28.33 | 13.31 |
| 50M | Fare × 1 | 140.32 | 140.63 | 406.90 | 145.70 | 430.78 | 143.17 |
| 50M | Fare × 2 | 151.50 | 190.72 | 419.91 | 131.78 | 865.46 | 142.71 |
| 100M | Full | 276.22 | 356.42 | 999.52 | 281.44 | 1,013.77 | 301.99 |
| 100M | Repeated | 289.04 | 369.05 | 916.83 | 240.19 | 1,770.55 | 240.10 |
| 100M | Single | 54.66 | 22.36 | 45.09 | 14.92 | 48.03 | 18.74 |
| 100M | Fare × 1 | 318.82 | 368.43 | 929.86 | 249.66 | 1,059.54 | 318.30 |
| 100M | Fare × 2 | 328.21 | 375.13 | 1,043.32 | 351.98 | 2,451.11 | 371.44 |

On the 100M full query the candidate used three SQL statements and zero MCP calls per task. The dedicated query used three SQL statements and one MCP call. Per-part MCP used 20 of each. On a single partition the candidate read additional fields and lost to every control. The candidate's 100M worker took 3.03 seconds to start, including 6.86 ms of discovery, and peaked at 610.1 MiB. The engine's 448 MB limit covers only part of worker memory. These are descriptive observations. The timing spread between the two full-fare series alone cautions against small speed claims.

### Token and call accounting

Totals for the 81 original taxi tasks per arm, excluding controlled duplicates. All arms used two scripted turns per task. The replay tokenizer counts the model-facing transcript. Provider caches and reasoning were unobserved. Waves count dispatch groups under the configured concurrency, distinct from measured MCP tool calls and SQL statements.

| Arm | Replay input | Replay output | Total | SQL | MCP calls | Waves |
|---|---:|---:|---:|---:|---:|---:|
| Candidate | 64,391 | 13,118 | 77,509 | 189 | 0 | 81 |
| V3 | 83,642 | 13,874 | 97,516 | 189 | 3 | 81 |
| V2 tuned | 83,642 | 13,874 | 97,516 | 189 | 0 | 189 |
| V2 projected | 83,642 | 13,874 | 97,516 | 189 | 0 | 189 |
| Per-part MCP | 134,174 | 37,769 | 171,943 | 1,647 | 1,647 | 243 |
| Query MCP | 50,108 | 10,553 | 60,661 | 189 | 81 | 189 |

The candidate cut replay input by **52.0%** and total tokens by **54.9%** versus per-part MCP, and total tokens by **20.5%** versus v3. The dedicated query used **21.7% fewer total tokens than the candidate**. These transcript counts repeat the Phase 5 contracts. On the 100M single-partition task the candidate used 5,760 total tokens across nine trials, per-part MCP 4,050 and the dedicated query 3,879.

## Pilot rehearsal and open decisions

[Scripted attempts](../evidence/phase6/rehearsal.json) · [Breakdown by question](../evidence/phase6/rehearsal-report.json) · [Live safeguards](PHASE_6_GUIDE.md#live-pilot)

All 48 scripted attempts returned the expected counts and ordered ties on **synthetic** prefixes of 100, 500 and 1,000 rows. Across six tasks per arm, compact persistent replay used 6,502 full-context input tokens versus 8,866 for scoped per-part MCP, 12,880 for full persistent plans and 5,088 for a dedicated query. Persistent compact replay transmitted 3,208 logical input tokens, while fresh compact replay transmitted 6,502. Both reconstructed the same full context. The rehearsal omits provider framing, count requests and cache accounting. It includes local result fields the proposed live transport strips before sending counts.

**No paid model calls ran.** There is no observed success rate, uncached-token reduction, model latency or cost per correct model task. The pilot needs separate approval and metering. It can size a disjoint evaluation only. Autonomous tasks and a second host remain untested.

**Before another release decision**, retain fixed routing, use dedicated projections for stable queries where available, and profile the singleton and multi-ID gaps. Evaluate any revised strategy with a new frozen holdout. Reusing the inspected schedule to certify a fix would bias the result.
