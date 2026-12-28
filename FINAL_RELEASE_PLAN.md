# Toolplan final release plan

**Phase 6 offline study complete · [SDK preview](docs/SDK.md) · [Validation results](docs/PHASE_6.md) · [Reproduction guide](docs/PHASE_6_GUIDE.md)**

Baseline [Toolplan v3 at 9007920](https://github.com/ChahatUpadhyay/toolplan/tree/9007920c0c7320638e9542e2dfecb8a904a1aea9) · [Apache-2.0](LICENSE) · [Current quick start](README.md) · [Original design](BLUEPRINT.md) · [Architecture and flow diagrams](Architecture.md)

## Release decision

**Keep the compiler and the MCP adapter. Make the optimizer predictable, and reduce what crosses the model boundary.** The strongest result so far is that a general plan can approach a hand-written query without the caller choosing SQL. The largest unresolved question is whether an agent can finish real tasks with fewer tokens and less waiting while preserving correctness.

The proposed first stable release is a Python library and CLI that a developer can install, connect to existing tools, inspect before execution and measure against a direct implementation. A simple lookup should stay simple. A large workflow should move filtering and aggregation close to the data. A workflow that changes state should stop safely when the outcome is uncertain.

**Joint primary goals** — reduce uncached input tokens per correct task and keep tool execution competitive with an equivalent tuned route. Both must pass the [frozen evaluation protocol](docs/EVALUATION.md). A win on either measure cannot compensate for a loss on the other.

**Recommendation after Phase 6** — Stop the general optimization work here. Keep fixed routing as the default and profiles opt-in. The [current evidence](docs/PHASE_6.md) supports a developer preview with measured tradeoffs. It does not establish the joint performance claim. No Phase 6.5 is required.

### When to stop optimizing

| Goal | How much work is justified? | Stop condition |
|---|---|---|
| Share the preview for developers to evaluate | Publish the source, known limits and reproducible comparisons on the development branch. | Stop after verification. Keep the preview label and existing defaults. |
| Decide whether to recommend the optimizer by default | Reopen only for a concrete user workload or a decision that depends on meeting the [frozen scorecard](docs/EVALUATION.md). Start with a measured problem, such as singleton response size. | Test a bounded change on a fresh holdout. If it misses the gate, retain the fixed path. Do not automatically schedule another round. |
| Claim fewer uncached input tokens per correct task | Run the separately approved metered pilot, then size an independent comparison that includes failed attempts. | Report the result even when inconclusive. A pilot or tokenizer replay alone cannot establish the claim. |
| Ship a supported release | Use Phase 7 for installation, upgrades, rollback, support boundaries and owner review. | Publish only after the release checks and explicit approval. Leave unsupported performance claims out of scope. |

At 100M records the candidate's full scan took 276 ms versus 1,014 ms for per-part MCP. On a single partition the dedicated MCP query took 19 ms versus 55 ms for the candidate. These results favor choosing an interface for the workload. The critical lookup gate also failed on all seven patterns. Further optimization is worthwhile when a measured gap affects a user decision, such as a latency budget, the default route or the cost of a common task.

The original Phase 6 criteria stay in force for the joint claim. Pausing work leaves the live evaluation and cross-host validation open. Correctness, access control and uncertain write outcomes remain release blockers regardless of performance.

| Release checkpoint | Phases | Decision |
|---|---|---|
| Reproducible foundation | 0–1 | Can another developer install the package and verify v3 independently? |
| Reliable execution | 2–3 | Can we explain and bound each call, including a failed write? |
| Real applications | 4–5 | Which tasks benefit from a smaller model interface or a new provider? |
| Release candidate | 6–7 | Which features and performance claims have enough evidence to ship? |

## 1. What we have achieved

| Milestone | Working today | What the evidence establishes |
|---|---|---|
| [Compiler and native bindings](MVP.md) | Closed JSON plan language, dependency checks, bounded parallel reads, references, ordered writes and registered Python functions | On the [stdio checkout fixture](results/REPORT.md), grouping the workflow reduced replayed model turns from 5 to 2. Sending the entire plan through MCP reduced tool exchanges from 4 to 1. |
| [MCP compatibility](docs/INTEGRATION.md) | Official SDK over stdio and Streamable HTTP, individual tools and whole-plan dispatch | In the [31-item HTTP experiment](results/HTTP.md), one MCP plan still made 31 provider requests. A bulk binding made one. Native median execution fell from 404 to 92 ms with batching under injected delays. |
| [V3 optimization](V3.md) | Reuse eligible reads within a run, split batches to provider limits, restore order and duplicates, push supported terminal expressions into SQL, choose among eligible routes | [SQLite trials](results/V3.md) and a [held-out MovieLens trace](results/EVENTS.md) show why oversized requests and cold routing matter. A manually tuned implementation can still win. |
| [Large-data validation](scale/results/REPORT.md) | 10M, 50M and 100M real NYC taxi records, five methods, three workload shapes and nine paired repetitions | All 405 timed executions matched independent answers. The three sizes are nested samples from one snapshot, on one Windows machine with warm DuckDB data and loopback HTTP. |
| [Live model pilot](scale/results/REPORT.md#live-inference) | Three constrained questions across four routes, two CLI turns, host-validated requests and aggregate answers | 11/12 scored attempts were correct. V3, tuned v2 and per-part MCP each scored 3/3. The specialized MCP route scored 2/3 after a CLI failure. A successful diagnostic remains separate. |
| [Public proof of concept](docs/EVIDENCE.md) | Source, license, examples, source manifests, benchmark samples, reports and a small database proof | This review verified all 23 runtime files and the saved report with `python -m scale.audit --summary-only`. All 166 existing tests passed with the tokenizer vocabulary available. The review did not rerun the 100M queries or live model calls. |

### Where the advantage comes from

Median tool time in milliseconds for 20 unique partitions. [Source and raw samples](scale/results/REPORT.md#execution-only)

| Rows | Per-part MCP | Tuned v2 | V3 automatic | V2 with count-only SQL | Dedicated MCP query |
|---|---:|---:|---:|---:|---:|
| 10M | 221.45 | 124.92 | **54.39** | 53.55 | 56.66 |
| 50M | 489.42 | 402.32 | **141.31** | 147.01 | 149.67 |
| 100M | 832.59 | 744.75 | **252.71** | 254.32 | 248.50 |

At 100M, v3 was **2.95× as fast as tuned v2** and **3.29× as fast as per-part MCP**. Tuned v2 already batched and deduplicated but computed unused aggregates. V3, hand-written count-only SQL and the dedicated MCP tool all issued three SQL statements. The dedicated tool did that behind one MCP request. The per-part route used 20 MCP requests and 20 statements. This comparison combines query design, tool granularity and transport. It cannot isolate a fixed MCP penalty.

### Four findings that change the roadmap

1. **A slow routing probe can erase a win.** One of nine v3 trials above took 810.33 ms at 100M. The other eight selected pushdown. With nine samples the reported nearest-rank p95 equals the maximum. Separate calibration from serving.
2. **Fewer calls can still cost more.** Across [240 held-out windows](results/EVENTS.md), v3 used 295 provider calls and 649.6 ms. Manually chunked v2 used 296 and 582.1 ms. Fixed initial route costs used the same 295 calls as v3 but transferred 29,856 response bytes versus 258,884. Track bytes and tail latency alongside calls.
3. **A plan can increase context.** At 100M, the 20-part replay used 1,226 tokens for both tuned v2 and v3, 2,177 for per-part MCP and 771 for the dedicated query. A singleton used 886 for v3 versus 450 for MCP. Give small tasks a direct path and compare with scoped tool catalogs.
4. **The model dominates the live sample.** The [three v3 runs](scale/results/REPORT.md#live-totals) totaled 81,227 CLI input plus output tokens including cached input, versus 82,724 for per-part MCP. V3 tools consumed 256.63 ms out of 86.14 seconds, about **0.30%**. Per-part MCP finished in 66.59 seconds in aggregate. One attempt per cell, variable cache use and CLI startup prevent a reliable speed ranking. Test session reuse and compact requests independently.

**Token baseline for Phase 4.** Across the three correct answers per route, v3 used 1.81% fewer total tokens and 3.08% fewer uncached input tokens than per-part MCP. In the checkout replay, the plan reduced total tokens while increasing peak input. Track both measures independently. [Token evidence and measurement boundaries](Architecture.md#4-token-evidence)

## 2. What the final release should feel like

**Current gaps** — v3 runs from a source checkout. It lacks a packaged public API and a cross-platform CI matrix. The [integration guide](docs/INTEGRATION.md) leaves authorization, deadlines and transaction boundaries to the host. The current selector can explore slower routes during execution. The live pilot tested constrained planning, leaving autonomous multi-step performance open.

A developer registers a Python function or an allowed MCP endpoint once. The host declares access, result shape, freshness and batch limits. The agent can call a single tool directly or describe a workflow. The developer can inspect the chosen route, run it under a budget and trace each physical request back to the logical plan.

```text
User goal → scoped tool list → direct call or compact plan
                                 ↓
                   validate, authorize, estimate
                                 ↓
            choose eligible route under host limits
              ↙                 ↓                ↘
         native code       batch / SQL         MCP adapter
              ↘                 ↓                ↙
             validate result → summary + evidence handles
                                 ↓
                  answer or fetch a bounded page
```

**Stable scope** — versioned plans, Python SDK and CLI, native and MCP bindings, deterministic defaults, execution limits, explicit write outcomes, inspection, reproducible tests and a migration guide.

**Evidence-dependent features** — persisted route profiles, compact model sessions, indexed repository access and authenticated remote providers graduate individually. A failed performance experiment keeps its feature opt-in or out of the release. A correctness or access-control failure blocks the affected execution path. If live testing is deferred, the core can ship with offline evidence and no claim of model savings.

**Later research** — binary transport, model-native opcodes, arbitrary code sandboxes, distributed scheduling and automatic cross-service rollback. Revisit these only when measurements identify a bottleneck they could remove. Registered host code remains trusted.

## 3. Implementation phases

Proposed effort for one engineer is **12–18 engineering weeks**, excluding time waiting for infrastructure, access or review. Re-estimate after Phase 0. Each phase ends with a reviewable change, test evidence, remaining risks and a rollback path. Record the commit and evidence beside each completed item.

### Phase 0 · Preserve the baseline and define success · 1 week

- [x] **0.1** Created an isolated working copy on `codex/toolplan-v4`. Pinned v3 source, dependencies, raw samples, manifests and report in the [file inventory](evidence/v3/manifest.json). Large datasets stay outside Git.
- [x] **0.2** [Historical verification](scale/baseline.py) runs the original auditor against its archived source. [Candidate verification](scale/provenance.py) checks source identities at capture and audit. No historical hashes were regenerated.
- [x] **0.3** Froze the [evaluation protocol](docs/EVALUATION.md), captured the [verification environment](docs/PHASE_0.md) and provided an [offline tokenizer preflight](scale/token_cache.py).

**Exit** — reproduce the five-route proof, the 166-test baseline and the saved audit. Verify from a changed checkout that the pinned baseline still passes, a modified archive fails and a changed candidate cannot claim the old results.

### Phase 1 · Stabilize the developer contract · 1–2 weeks

- [x] **1.1** Added [versioned schemas](toolplan/schemas), [v3 compatibility fixtures](evidence/phase1/compatibility.json) and pre-dispatch checks for unsupported versions.
- [x] **1.2** Added [public Python and CLI contracts](docs/SDK.md) for registration, validation, explanation and execution. Inspection tests verify zero provider calls and preserve unresolved dynamic counts.
- [x] **1.3** Added package metadata, optional dependencies, wheel and source builds and a [three-platform Python 3.12 workflow](.github/workflows/python.yml).

**Exit status** — both distributions installed outside the checkout on Windows. Native, stdio and HTTP checks passed. All 223 development tests and 166 archived v3 tests passed offline. [Local diagnostics](docs/PHASE_1.md) report both token and execution costs.

- [ ] **Matrix verification** — collect Linux and macOS offline suite and install results. No remote CI job was started during the local implementation.

### Phase 2 · Bound execution and protect state · 2–3 weeks

- [x] **2.1** Added [host grants](toolplan/guards.py) for principal, permitted tools, resource and snapshot. Recheck resolved arguments at dispatch and [validate declared outputs](toolplan/bindings.py) across scalar, batch, pushdown, alternate and MCP paths.
- [x] **2.2** Added deadlines, physical attempts including retries, provider and final output bytes and per-run concurrency limits. Isolated synchronous providers and documented [cancellation boundaries](docs/SDK.md#bounded-execution).
- [x] **2.3** Preserved write barriers and added ordinal reports for completed, failed, skipped and unknown outcomes. Serialized traces redact payloads and identifiers. [Write retry and recovery](docs/SDK.md#write-recovery) require provider-backed idempotency or host reconciliation.

**Exit status** — [fault tests](docs/PHASE_2.md#fault-injection) passed for missing or reordered rows, invalid outputs, stalled providers, cancellation, permission changes and lost acknowledgements. No unauthorized calls, duplicate effects or dependent writes after invalid or uncertain results occurred in those tests. Earlier effects remain visible.

**Joint goals** — [paired local diagnostics](docs/PHASE_2.md#execution-costs) found unchanged successful replay counts against Phase 1 and increased execution cost. The 24-row synchronous scalar median was 6.23× Phase 1. A provider batch cut Phase 2 latency by 81.83% compared with its synchronous scalar path. The live token and performance release gates remain open.

### Phase 3 · Make route selection predictable · 2 weeks

- [x] **3.1** Separated [offline calibration and frozen profiles](toolplan/profiles.py) from serving. Scope includes provider and permission revisions, principal, resource, snapshot, tool permissions, plan shape and concurrency. Expired and mismatched profiles fall back.
- [x] **3.2** [The selector](toolplan/routing.py) filters eligibility and checks budgets before ranking measured time, attempts and response bytes. Default serving uses deterministic priorities. Direct calls and eligible read-only overrides remain available.
- [x] **3.3** [Host diagnostics](docs/SDK.md#offline-calibration-and-serving) expose exclusions, estimated and actual costs, fallback reasons and drift. Drift disables the affected key on subsequent requests. The selector never probes or reissues writes.

**Exit status** — [serving tests](tests/test_profiles.py) verified zero exploration, expiry, fallback, scope isolation and override restrictions. The [810 ms replay and fresh scans](docs/PHASE_3.md#replaying-the-810-ms-probe) verified all 27 historical choices and nine paired 100M-row trials. All 1,440 [MovieLens regression executions](docs/PHASE_3.md#movielens-event-regression) matched the oracle.

**Joint goals** — the event replay retained 21.08% fewer total tokens than per-tool MCP with no reduction versus v3. The dedicated native query used fewer tokens and bytes. Candidate p95 was 7.93 ms compared with 4.93 ms for native. All 39 singleton windows exceeded the native response-byte tolerance.

- [ ] **Profile promotion** — keep learned selection opt-in. The observed native comparison missed the byte and tail thresholds. The complete prespecified seven-shape critical study and live token gate remain outstanding.

### Phase 4 · Reduce model context and turns · 2–3 weeks

- [x] **4.1** Expose only approved capabilities relevant to the task. Expand compact tool IDs and references into the same validated plan. Keep direct calls available for simple tasks.
- [x] **4.2** Return bounded summaries with provenance, explicit truncation and opaque handles for paging. Bind handles to principal, session, snapshot and expiry. Revoke them on close or permission change.
- [x] **4.3** Add an optional persistent model session with explicit reset, token accounting and a fresh-session fallback. Keep model connections separate from pooled MCP and database connections. Treat tool content as data.

**Exit** — compare expanded plans and answers on offline fixtures. Require bounded outputs, visible partial coverage and rejection of stale or cross-session handles. A model-facing efficiency claim depends on Phase 6.

**Offline result** — [Phase 4 report](docs/PHASE_4.md) covers canonical plan equality, handle rejection, bounded coverage, and a reconnect after a confirmed write. The four plan workflows used 19.34% fewer replay input tokens and took more host time. Exhaustive paging raised the seven-task total. The live token and execution gates remain open.

### Phase 5 · Test other environments · 2–3 weeks

Phases 3 and 4 can proceed independently after Phase 2. Provider fixtures can start against the Phase 1 contract. Use disposable environments and read-only snapshots for data work.

- [x] **5.1** Implement the four fixtures below. Run each locally first and record the data revision, access boundaries and independent checks.
- [x] **5.2** For approved remote trials, add host-managed credentials, endpoint restrictions, connection reuse and redacted request accounting. Test expired credentials and denied access before collecting timings.

| Scenario | Stress test | Independent check |
|---|---|---|
| High-frequency API | 1, 31, 32, 33, 96 and 256 reads at a cap of 32. Vary duplicate rate, payload, concurrency, throttling and disconnects. Compare local relay, direct and approved remote HTTP. | Server request log, output order, actual bytes, retries and rate limits |
| Large codebase | Pin a public repository revision. Compare indexed search with direct scanning. Include generated files, renames, stale indexes, ignored paths and symlinks. | Exhaustive search under identical path rules, with cited file and line matches |
| Analytical data | Repeat the taxi matrix. Add a second engine such as PostgreSQL and an independent dataset. Change duplication and filter selectivity separately. | Direct queries at a fixed snapshot, including empty sets, nulls, ties and missing rows |
| Stateful checkout | Read, reserve, confirm and reread. Inject concurrent updates, timeouts after commit, partial batches and restart. | Disposable transaction ledger, final balances and actual effect count |

**Exit** — each supported adapter has contract tests, a reproducible fixture and an independent reference. Document the tested limits. Keep simulated delays, loopback and genuine remote traffic in separate result tables.

**Local result** — [Phase 5 report](docs/PHASE_5.md) and [frozen protocol](docs/PHASE_5_PROTOCOL.md). The four local fixtures and restricted client controls are implemented. The HTTPS client has local contract tests. No genuine remote trial was approved or run. The synthetic HTTP observations measure loopback only. Repository indexing reduced lookup time while leaving identical model transcripts. The dedicated power query beat the general plan on replay tokens.

### Phase 6 · Validate the release candidate · 1–3 weeks

- [x] **6.1** Compare frozen v3 and the candidate with tuned v2, hand-optimized native execution, per-tool MCP and a dedicated MCP endpoint. Include whole-plan MCP where supported. For transport comparisons hold query, payload, permissions and connection reuse constant. For workflow comparisons report every difference in work.
- [x] **6.2** Separate cold startup, discovery, compilation, steady execution and model time. Randomize paired runs within independent sessions. Hold out later traces from calibration. Disable reuse, batching, pushdown and profile selection one at a time. Record raw timings, failure counts, physical calls, sequential waits, bytes and peak memory.
- [ ] **6.3** After budget approval, run a live pilot. Prefer the previously requested `gpt-6.2-sol` at low effort if available. Record the actual model identifier when exposed, CLI version and cache behavior. Treat a model change as a separate cohort. Cross fresh versus persistent sessions with full versus compact schemas, then compare against the same scoped MCP and native controls. Score constrained planning and autonomous task completion separately.
- [ ] **6.4** Keep every scored failure and account for retries. Use the pilot to size a held-out evaluation before claiming superiority. Report paired 95% intervals by workload, resampling independent sessions. Record uncached input, cached input, output, total tokens, peak single-turn input, turns, end-to-end time and cost per correct task including failed attempts. Include follow-up pages and repairs. Keep tokenizer replay separate from live usage.

**Exit** — deliver the scorecard below with raw samples, environment, exact revisions, failure log, independent answers and reproducible summaries. Mark underpowered results inconclusive.

**Offline result** — [Phase 6 evidence](docs/PHASE_6.md) and [machine-readable scorecard](evidence/phase6/scorecard.json). All 33,190 executions finished with matching answers. Each critical pattern missed a timing or size requirement. The candidate used 52.0% fewer replay input tokens than per-part MCP on the original taxi tasks. Dedicated MCP used fewer than the candidate. The separate rehearsal passed 48 scripted attempts. Model time and live usage are unknown. The [pilot proposal](docs/PHASE_6_GUIDE.md#live-pilot) covers GPT-6.2 Sol at low effort, estimated USD 3.08 with an upper reservation of USD 8.85. Items 6.3 and 6.4 remain open.

### Phase 7 · Release and rollback rehearsal · 1 week

- [ ] **7.1** Build a release candidate from a clean revision. Test wheel and source installs, upgrade from a v3 checkout, examples, offline verification and rollback on each supported platform. Review dependency licenses, secrets, artifact contents and checksums.
- [ ] **7.2** Provide a five-minute quick start, Python and MCP integrations, permission and failure guide, migration notes, benchmark reproduction, supported versions, limitations, reporting channel and changelog.
- [ ] **7.3** Rehearse disabling profiles and sessions, switching to a fixed route and restoring the previous verified environment. Preserve the write ledger during recovery. Package rollback cannot reverse external effects.

**Exit** — present a release candidate, evidence bundle and known issues for owner review. Only after explicit release approval, tag the approved commit, publish the agreed artifacts, verify a clean external install and monitor reported regressions. Withdraw a defective artifact and publish a corrected version if needed.

## 4. Proposed release scorecard

These thresholds are frozen for the first evaluation. The [protocol](docs/EVALUATION.md) specifies paired uncertainty bounds and exclusions. Report every workload separately.

| Decision | Acceptance target | If unmet |
|---|---|---|
| Core correctness | Every deterministic case matches reference values, order, error semantics and effects. No scope leaks, duplicate writes or unbounded dispatch. | Block release of the affected path. Core failures block the release. |
| Default optimization | For each critical shape, compare with an equivalent tuned route chosen on calibration data. Candidate p50 and p95 may exceed the reference by at most the greater of 1 ms or 10% of that percentile. No extra provider attempts or more than 10% additional provider response bytes on the same error-free trace. | Use the verified fixed route for that shape. Keep the profile experimental. |
| Tail evidence | Target 1,000 observations per low-cost critical shape across independent sessions. Report maximums and uncertainty. For expensive cells disclose sample size and avoid tail claims if precision is insufficient. | Report descriptive timings only. |
| Model efficiency | On prespecified multi-step tasks, target at least 20% fewer uncached input tokens per correct task versus scoped MCP. Require the lower 95% bound on success-rate difference to exceed −2 percentage points and the upper bound on median elapsed-time ratio to stay below 1.10. | Retain direct and full-schema paths. Label session savings unproven. |
| Generalization | Repeat any cross-environment claim on at least two hosts and two independent workload families. Report singleton and specialized-tool losses alongside wins. | Limit conclusions to the measured configuration. |
| Distribution | Clean installations, documented examples, migration, evidence checks and recovery pass on every advertised platform. | Fix the failure or narrow the published support matrix before approval. |

## 5. Approval and handoff

- [x] **Phase 0 approval** — implementation started with equal priority for token savings and execution performance. The [baseline, test budget and implementation checklist](docs/PHASE_0.md) are ready for review.
- [ ] **Experiment approval** — before paid calls or external infrastructure, present the model, tasks, estimated usage, hard cost ceiling, data sent and stop conditions. Continue offline work if live experiments are deferred.
- [ ] **Release approval** — review the candidate revision, scorecard, artifact names, distribution channels and rollback instructions before publishing.

**Current status** — Phase 6 offline validation complete on Windows. The execution gate failed and the live token gate remains inconclusive. No paid pilot or release was authorized. The [stopping rule](#when-to-stop-optimizing) separates sharing the preview from promoting the optimizer or shipping a stable package.
