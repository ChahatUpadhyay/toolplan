# Toolplan v4 evaluation protocol

**Phase 0 · Revision 1 · Frozen 2026-12-23 UTC**

[Release plan](../FINAL_RELEASE_PLAN.md) · [Token accounting](../Architecture.md#4-token-evidence) · [V3 reference revision](https://github.com/ChahatUpadhyay/toolplan/tree/9007920c0c7320638e9542e2dfecb8a904a1aea9)

**The release claim requires both lower model consumption and competitive execution.** A faster database query cannot offset a missed token target. Fewer tokens cannot offset slower execution or incorrect answers. Report the two decisions separately and require both to pass for a joint claim.

Phase 0 verifies existing evidence, tests and the five-route synthetic proof. **Authorized live budget is zero model calls and US$0.** The following matrices specify future validation. No new timing or inference results are claimed here.

## Freeze and pairing

Before each experiment, record the protocol revision, candidate and reference commits, dependency lock, data hashes, host and CPU, OS, Python, SDK, tokenizer, thread counts, policy, session configuration, prompts, seeds and expected answers. Save each run separately. A change after inspecting outcomes gets a new protocol revision and a new holdout. Keep earlier failures visible.

Use a fresh process and distinct client, compiler and selector state per arm and session. Pair identical task inputs, projections, permissions, connection reuse, resource limits, provider state and oracle within each block. Run arms sequentially in shuffled order. Use Python 3.12 `random.Random(40101)` for input generation and a separate `Random(40102)` for order. Generate and save the complete schedule before timing. Warm local data, disable injected latency and avoid concurrent downloads. Report cold startup, discovery, profile calibration and warm execution separately.

## Execution budget per host

Use one local host first. Each count below is a workflow execution across the specified arms. Calls inside a workflow, test assertions and independent oracle checks are counted separately. Stop at **33,190 executions or four hours**, whichever comes first. Preserve incomplete cells. Restarting a failed run needs a new run ID.

| Stage | Fixed allocation | Executions |
|---|---|---:|
| Calibration | 7 patterns × 4 arms × 20 inputs | 560 |
| Session warm-up | 7 × 4 × 25 sessions × 1 input | 700 |
| Critical lookup gate | 7 × 4 × 25 sessions × 40 paired inputs | 28,000 |
| Diagnostic comparisons | 7 × 8 arms × 30 inputs | 1,680 |
| Historical event regression | 240 windows × 6 arms | 1,440 |
| Taxi regression | 3 sizes × 3 shapes × 9 pairs × 6 arms | 486 |
| Controlled taxi repeats | 3 sizes × 2 shapes × 9 pairs × 6 arms | 324 |

### Critical lookups

Use [MovieLens ratings](../toolplan/datasets.py) and the [SQLite HTTP provider](../toolplan/source.py) on loopback. Return IDs with rating below three, preserving order and repeats. Check against direct scalar SQLite reads. Set concurrency to eight and the provider cap to 32. In order, request **1, 31, 32, 33, 96 and 256** unique IDs, then **96 reads of 12 IDs**. Use [the v3 sampling rule](../toolplan/evaluate.py) with the first fifth of IDs for calibration and warm-up only. Sample distinct IDs without replacement within each input. For the repeated case shuffle eight copies of each sampled ID. Generate a separate scored schedule after the calibration and warm-up schedules.

Run the candidate in serving mode, frozen v3 source with its original selector, manually partitioned v2 and a hand-written native route that coalesces IDs and projects matches at the provider. Choose the faster of the last two by calibration median per pattern, breaking ties in favor of native. Lock this reference and all candidate profiles before scored sessions. Keep all four results.

Diagnostic arms are the candidate, four variants disabling one optimization each (reuse, batching, pushdown, learned selection), scoped per-tool MCP, whole-plan MCP and dedicated MCP query. Use the same official Streamable HTTP stack for every MCP arm. Record unsupported combinations explicitly. Isolate transport effects only where payload and downstream work match.

### Regression workloads

- Replay [the 240 known windows](../results/EVENTS.md) chronologically with the four critical arms, per-record MCP and dedicated MCP. These known cases measure regressions. Keep any new chronological holdout separate.
- Repeat [the taxi matrix](../scale/bench.py) on the verified 10M, 50M and 100M nested prefixes. Use trial indices 0 through 8, concurrency and chunk size eight, four DuckDB threads and a single read-only connection per arm. Add the candidate to the [five existing routes](../scale/harness.py). Verify against the independent grouped query.
- For the controlled pair, use each full fare predicate twice, once with the 20 IDs in order and once with the reversed list appended. This isolates duplication at fixed selectivity. Vary threshold only across trials. Nine repetitions support descriptive timings only.
- Keep fault injection, public repository search, a second database engine and remote API trials in separate Phase 5 protocols. Freeze their snapshots, oracle and budgets before looking at results. Never pool them with local timing. Generalization requires replication on at least two hosts and two independent workload families.

## Live pilot proposal for Phase 6

**Separate approval required.** Request `gpt-6.2-sol` with low reasoning effort. Record CLI version, actual model identifier when exposed and cache counts. A model change begins a separate cohort. Use disposable read-only workspaces, disjoint history per arm and task, host-validated actions and aggregate results. Send only the question, allowed schemas, instructions, proposed action and aggregate reply. Exclude raw rows, credentials, local files and oracle answers.

- Use [the three existing tasks](../scale/live.py) for fare, distance and card payments. Require the exact extreme count and ordered tied partitions, including repeated positions.
- Cross full and compact candidate schemas with a fresh session per turn or one persistent session per task. Add four persistent controls with the same session lifetime — scoped per-part MCP exposing only `read_stats`, dedicated MCP query, tuned native v2 and frozen v3. The designated comparison is **compact persistent candidate versus scoped persistent MCP**.
- Two independently randomized blocks × three questions × eight arms = **48 attempts**, each with one planning and one answer turn. No replacement runs. At most **96 turns**, 16,384 input and 1,024 output tokens per turn, or **1,572,864 input and 98,304 output** in total. Proposed hard ceiling **US$25**. At the historical 27,000 input tokens per workflow the pilot would consume roughly 1.30 million input tokens. The caps allow for variation. Before approval supply current pricing, metering and a worst-case reservation per turn. Stop before any limit can be breached. Do not launch if limits cannot be enforced. Stop on missing usage, model mismatch or unauthorized data access.
- This pilot sizes the next study. It cannot certify the token goal. Before confirmation, freeze a disjoint multi-step task manifest, independent answer checks, equal paired session counts by family and sample size from pilot variability. Use one independent paired session per task. Evaluate constrained plans and autonomous tasks separately. No interim stopping for favorable results.

## Decisions and exclusions

**Correctness first.** Require exact deterministic values, order, failure behavior and effect counts. A scope leak, duplicate effect, dispatch beyond budget or write after an unknown outcome blocks that path. No serving probes. Keep all scored errors, timeouts, cache misses and slow trials. Exclude only preregistered warm-up, calibration and instrumentation outside the specified timer. Log interruptions and diagnostic attempts independently. Never replace a failed measurement with its recheck.

**Execution gate.** Time plan submission through checked output, including compilation or cache lookup, dispatch and assembly. For every critical pattern and each of p50 and p95, compute `candidate − reference − max(1 ms, 0.10 × reference)` using the median and nearest-rank p95. Require the upper 95% bound on this excess to be at most zero. Require no extra provider attempts and at most 110% of reference response-body bytes per matched error-free trace. Report maxima, peak memory, logical reads, retries, MCP trips, sequential waits, SQL statements and bytes. A smaller sample than 1,000 observations per critical arm and pattern leaves the tail gate inconclusive.

**Token gate.** Sum input minus cached input across all turns and attempts, including failed work, repairs and paging. Divide by the number of correct tasks. Require the lower 95% bound on `1 − candidate / scoped MCP` for this measure to be at least **20%**. Also require a success-rate difference lower bound above **−2 percentage points** and an end-to-end median time ratio upper bound below **1.10**. Time from initial submission through final answer or failure, including client setup and waits. Report cached input, total input plus output, generated tokens, peak single-turn input, turns and cost per correct answer. Never add cached tokens twice. Separate token replay from observed usage and charges.

**Uncertainty.** Use 10,000 paired session bootstrap draws with seed 40103, preserving task pairing and recomputing each statistic. Report the 2.5th and 97.5th percentiles by workload. For paired binary success, use a conservative lower bound from the one-sided 97.5% exact binomial lower bound on candidate-only wins minus the corresponding upper bound on MCP-only wins. This accounts for uncertainty even with no observed losses. Missing usage, a zero reference denominator, incomplete pairs or intervals spanning a required boundary preclude a pass. Zero correct candidate answers fail. Report every family separately. Keep unproven improvements opt-in and retain the verified fixed route when an optimization misses its gate.
