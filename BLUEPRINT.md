# Native tool use

**Toolplan v3** · [Optimizer and quick start](V3.md) · [V3 vs v2 and MCP](results/V3.md) · [Cold routing on MovieLens events](results/EVENTS.md) · [Replication](results/REPLICATION.md)

**Working MVP** · [Run Toolplan](MVP.md) · [Live model test](results/LIVE.md) · [HTTP benchmark](results/HTTP.md) · [Stdio benchmark](results/REPORT.md)

The Python implementation runs the same plans against native functions and actual MCP servers. In the [31-read HTTP experiment](results/HTTP.md), executing a whole plan over MCP brought median time from 526 ms to 403 ms. Direct native execution with the same 31 API requests took 404 ms. A provider that accepted all 31 reads in one POST brought native execution down to 92 ms. Section 7 preserves the earlier HTTP-only experiment for comparison.

**An engineering blueprint for moving work out of the model loop**
18 December 2026 · Protocol baseline [MCP 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28)

Suppose an engineer asks, “Which deployments introduced a new error, and who owns the affected code?” A model could list deployments, fetch each log, read each diff, look up each owner and carry every result into the next prompt. Or it could specify what counts as a new error, ask for a comparison against the preceding release, and see only the exceptions with links to the evidence.

**Build the second system.** Use the model to resolve ambiguity, choose a computation and interpret exceptions. Let a runtime execute everything whose next step is already determined. Keep MCP available for integrations. Give frequently used operations a direct binding when a trace shows that the adapter is expensive.

The practical definition of *instantaneous* is a warm path with **zero irrelevant schemas, zero intermediate rows copied into the prompt, zero extra model decisions for deterministic steps, and zero avoidable network crossings**. Inference, data access, authorization, consistency checks and genuine human decisions still take time.

[Evidence](#1-where-time-and-context-go) · [Cost model](#2-which-change-wins) · [Design choices](#3-seven-design-choices) · [Runtime](#4-how-the-runtime-works) · [Stress tests](#5-six-workload-tests) · [Rollout](#6-what-to-build-first) · [Experiment](#7-reproducible-local-experiment)

## 1. Where time and context go

### Context grows in three places

1. **Discovery.** A host may render every tool description, argument schema, enum and example into a model request. Anthropic gives a [five-server example](https://www.anthropic.com/research/advanced-tool-use) with 58 tools costing about 55,000 tokens before the task starts. Fetching a catalog and inserting it into a prompt are separate decisions.
2. **Intermediate data.** An agent might read a transcript just to copy it to another service. The model pays to read it and may pay again to reproduce it. [MCP tools](https://modelcontextprotocol.io/specification/2026-07-28/server/tools) can return resource links. They can also return structured data alongside a text copy for backward compatibility. A host that renders both can double the representation. Keep one canonical result, pass references between tools, and show only the needed fields.
3. **Replay.** If each of 20 calls adds 1,000 result tokens, the final prompt holds 20,000 result tokens. Across 20 successive post-call prompts that retain the full history, those results occupy 210,000 input-token positions in total. Add a static 55,000-token catalog and those prompts account for another 1.1 million positions. This counts logical input, **not a bill or a measure of GPU work**. Prefix caching may save prefill time and charges while the retained material still occupies the window.

There is a price to hiding tools. Retrieval can omit a rare prerequisite, and a separate model-driven search consumes a turn. Keep a few common operations visible, retrieve authorized candidates and their prerequisites together, and widen search on ambiguity. Measure complete-task success, including rare tools.

### A proxy can cost microseconds or dominate the tail

A direct host can launch a local subprocess over standard I/O or contact a remote MCP server. A deployment may add a gateway, a policy service, a session store and a connector that in turn calls the provider. Each boundary can introduce queueing, encoding, copies, connection setup and retries. A gateway may also **save** time by pooling connections, sharing a discovery cache or running beside the provider. Measure both directions.

[Li et al., *Scaling LLM Agent Tool Access*, §§6–7](https://changgang-zheng.github.io/papers/liatc26scaling.pdf) separate several costs in an Alibaba Cloud deployment and controlled experiments.

| Measurement boundary | Reported result | Engineering implication |
|---|---|---|
| Qwen3-Plus tool selection in workload replay, Tables 3–4 | Mean time fell from 55.66 s to 6.24 s and mean tokens from 505.86k to 21.22k with 15 retrieved candidates. The expose-all baseline fit only 372 tools. The retrieval pool was about 1,000. | The timer ended when the gateway received the call, before the tool executed. Candidate selection can be a major expense at this scale. |
| MCP-to-API conversion, Fig. 13 | Median below 35 µs for requests with fewer than 20 fields | Replacing JSON alone has a small possible payoff on that measured path. |
| Stateful gateway under concurrent new sessions, Fig. 14 | At about 100 queries/s on one instance, session management accounted for 3.45 ms of 4.59 ms mean response time. Four instances reached 55.61 ms p99. The stateless comparison stayed below 3.3 ms p99. | Look for coordination and cache misses. The study stressed a session-based design. |
| Gateway-to-backend connection reuse, Fig. 17 | Tail latency exceeded 100 ms on four instances when each call reopened and initialized the backend connection. Reuse cut p99 by up to 56.5%. | One apparent request may hide several backend exchanges. |

These measurements cover different paths and experiments. Adding them together would produce a fictitious request.

### The critical path crosses the model as well as the network

Every model pause can require scheduling, prompt processing, generation of arguments and a return trip to the host. A request to a tool may then cross several services. Count **sequential dependencies**. Twenty independent reads can overlap. Twenty cursor-dependent pages still require twenty downstream exchanges unless the provider offers a different API. A program can follow the cursors itself and eliminate nineteen model decisions.

Streaming improves time to first useful evidence when that evidence is independently valid. A complete count still waits for the last required partition. A reverse proxy may even buffer progress events, as the [Streamable HTTP guidance](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http) notes. Trace the first usable record and verified completion separately.

### Give modern MCP a fair baseline

- The [July 2026 revision](https://modelcontextprotocol.io/specification/2026-07-28/changelog) removed protocol sessions and the required startup handshake. A client can [invoke a known operation immediately](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning). Discovery and list results have freshness and cache-scope metadata. Verify the deployed wire version. The [TypeScript SDK migration guide](https://ts.sdk.modelcontextprotocol.io/v2/migration/support-2026-07-28) describes clients that still default to older behavior.
- [MCP transport bindings](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports) carry UTF-8 JSON-RPC. Streamable HTTP uses one POST per client message. Connections can be reused and independent requests can overlap. [JSON-RPC batching was removed](https://modelcontextprotocol.io/specification/2025-06-18/changelog), but a single tool can take an array or run a whole query. Neither a gateway nor a model turn per API call is compulsory.
- Some operations genuinely need more input. [Multi Round-Trip Requests](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/mrtr) let a server request input and the client retry with it. Treat consent, clarification and changed preconditions as explicit pauses in the plan.

## 2. Which change wins?

Consider 24 independent reads. Each model decision costs 300 ms. A direct read takes 80 ms including the network and service. An extra relay adds 5 ms. At most eight requests run together. Generating and checking a reusable plan costs an extra 100 ms. These are **illustrative assumptions**, independent of the research and the local experiment below.

| Execution strategy | Decisions | Sequential waves | Elapsed through last read |
|---|---:|---:|---:|
| One decision per read, through relay | 24 | 24 | 9,240 ms |
| One decision per wave, through relay | 3 | 3 | 1,155 ms |
| One checked plan, through relay | 1 | 3 | 655 ms |
| Same plan, direct | 1 | 3 | 640 ms |

For `N` reads, concurrency `K`, `W = ceil(N/K)` waves, decision time `M`, direct read time `B`, relay increment `H` and extra plan time `P`, the rows are `N(M+B+H)`, `W(M+B+H)`, `M+P+W(B+H)` and `M+P+WB`. Each wave is assumed to have identical call durations, with no contention. Final prose, common startup and human waits are excluded. The program still sends 24 downstream reads.

**Break-even.** Planning beats one decision per wave on the same path when `P < (W−1)M`. Removing the relay saves only `WH` on the critical path. If all 24 reads fit in one wave, a single ordinary parallel call set takes 385 ms through the relay and the direct plan takes 480 ms. The simpler approach wins. If issuing all arguments takes longer, substitute measured decision times for each strategy.

For real traces, compute the longest path through the dependency graph using actual queue, policy, inference, transfer and execution spans. Include retries, discovery misses and time to generate the final response. Avoid adding overlapping spans or summing per-hop p99s. Under independent continuous latencies, a fan-out of 100 has a `1 − 0.99¹⁰⁰ ≈ 63.4%` chance of at least one read exceeding its individual p99. Shared outages invalidate independence.

## 3. Seven design choices

These choices solve different problems and can be combined. The first five can be built with existing models. The last two change how the agent interacts with its environment.

### A. Load a skill on demand

Keep a searchable local index of names, one-line purposes, examples of when to use them and required permissions. Load one short `SKILL.md` and the relevant signatures only after routing. For common tasks, the host can do the lookup before the first inference. The [MCP Skills extension](https://modelcontextprotocol.io/extensions/skills/overview) already supports delivering these files. A local package works offline.

A skill teaches procedure. It grants no authority and provides no execution engine. Pin its source and version. Evaluate ambiguous names, malicious documentation and missing tools. For five small, frequently used functions, simply show their definitions.

### B. Let the model write one bounded program

For unfamiliar read-heavy tasks, let the model write a short program against a small set of typed host functions. Execute it close to the data. The program can paginate, retry reads within a budget, join data and rank exceptions. A failed run returns a compact error plus references to completed work.

[Cloudflare's Code Mode](https://blog.cloudflare.com/code-mode-mcp/) exposes over 2,500 endpoints through two MCP tools using about 1,000 definition tokens. Query results, generated code and execution still cost tokens and time. [Anthropic reports](https://www.anthropic.com/research/advanced-tool-use) an average reduction from 43,588 to 27,297 tokens in its complex research tests with programmatic calling. These examples show why a replacement at the **model interface** can coexist with the old connector.

Account for code generation, startup and debugging. Isolate untrusted code, deny ambient credentials and network access, expose only scoped imports, cap CPU, memory, output and elapsed time, and enforce data destinations outside the program. See the [code execution trade-offs](https://www.anthropic.com/research/code-execution-with-mcp).

### C. Compile frequent operations to direct bindings

At build time, ingest reviewed API descriptions, library types or local service interfaces. Generate a short model-facing signature, a validator and a callable function for each operation. Add reviewed annotations for side effects, consistency, quotas and retry behavior. A schema cannot establish whether replaying a write is safe.

For a repeated workflow, compile reads and transformations into a dependency graph. Fuse compatible lookups into a bulk request when the provider guarantees equivalent permissions, ordering, error handling and snapshot semantics. Cache the plan by schema, implementation and policy version. Recheck authority when it runs. [LLMCompiler](https://arxiv.org/abs/2312.04511) is a research precedent for dependency-aware parallel dispatch.

**Further experiment.** Learn a parameterized plan from successful traces in shadow mode. Replay on withheld inputs, including empty pages, changed schemas and partial failures. Promote only reviewed plans that preserve the answer and effects. If an assumption fails at runtime, resume at the first uncertain step with the verified prefix intact.

### D. Ask for a result with an evidence requirement

Give the runtime an outcome, freshness limit, coverage requirement and output budget. For example, “Find regressions introduced after this commit. Require all production regions. Supply the failing test and one matching line per regression.” The runtime can choose a materialized view, local index or direct query. A model can inspect a cited record when the evidence is thin.

This changes what the model specifies. Two interchangeable implementations must agree on the meaning of *regression*, time range and completeness. If one region is missing, the result must distinguish “no regressions found in four regions” from “all five regions clean.”

### E. Separate small instructions from bulk bytes

Keep the control request small. For a local trusted consumer, use a read-only memory mapping or a typed function call. Across processes, pass a bounded reference or use a framed binary stream. For remote tables, [Arrow Flight](https://arrow.apache.org/docs/format/Flight.html) offers streams of columnar batches. Use bounded buffers, cancellation, sequence numbers and backpressure. A handle still needs a fetch when the model actually needs the content.

A binary protocol replacing the MCP envelope is a separate binding. An MCP operation that returns a reference to an authorized data stream can remain compatible. Benchmark payload size, copies and CPU first. Binary encoding helps little when the model or a distant backend accounts for most elapsed time.

### F. Subscribe to changes instead of repeatedly asking

The model installs an expiring rule such as “wake me if failure rate exceeds 2% for three consecutive minutes with at least 500 samples per minute.” A local worker maintains the window and reports the transition, affected version and three examples. The model can sleep between exceptions. Preserve a replay cursor, distinguish missing samples from zero failures, and require renewal of the rule and its permissions.

### G. Give the model a typed action output

**Research proposal.** Alongside the text decoder, train a selector over a small, runtime-supplied table of authorized operations and live data references. It emits an operation pointer, typed argument slots, references to earlier results, and a choice to wait, continue or request clarification. A host binds the pointer to a stable ID and table version, validates the arguments and authorizes the effect. An unknown operation can fall back to documentation or conventional tool calling.

[ToolkenGPT](https://proceedings.neurips.cc/paper_files/paper/2023/hash/8fd1a81c882cd45f64958da6284f4a3f-Abstract-Conference.html) demonstrates learned tool embeddings. The proposed dynamic table would also need to work for unseen tools. Compare it with constrained JSON generation under shuffled entries, nearly identical names, revoked grants and version changes. Charge for table encoding, training, selection errors and recovery. Reducing generated syntax does nothing to shorten an external database query.

## 4. How the runtime works

```text
User goal → model chooses a bounded computation or asks for clarification
                         │
              validate types, scope, cost and effects
                         │
              schedule work at the data source
                 ┌───────┼─────────────┐
            local index  provider API  MCP connector
                 └───────┼─────────────┘
                store results by reference ──→ audit and recovery log
                         │
              return evidence, gaps or a decision
```

The diagram shows responsibilities. The validator and scheduler can be functions in the host process. Making each box a network service would recreate the latency problem.

### One worked plan

For the deployment question, first agree that *new* means an error signature present in the first 30 minutes of a release and absent in the matching window for the previous release of the same service and region. This identifies candidates for investigation. It cannot establish causality on its own.

```text
scope    = approved production services, read only
snapshot = pin(deployment history, log cutoff, source revisions)
pairs    = releases.with_predecessors(scope, last_24h, snapshot)
errors   = map_limit(pairs, 8, compare_error_signatures(window=30m))
changes  = code.diff_revisions(pairs_with_new_errors(errors))
owners   = code.owners_at_revision(unique(changes.revision_and_path))
report   = join_by_release(errors, changes, owners).rank_by(affected_requests)
return   = first_10(report), counts, missing_windows, evidence_handles
pause_if = ambiguous_owner, incomplete_history, budget_exceeded, write_requested
```

This is pseudocode. The provider can implement the comparison as one query. A sandbox can use the same interface to follow cursors. A reviewed local function can run it over a snapshot. If the provider exposes only a remote MCP tool, the adapter must still call that server.

- **Keep evidence recoverable.** Return the source revision, query and time range, coverage, truncation, error counts and references to original records. Bind each reference to the tenant, caller, permitted operations and expiry. Reauthorize every dereference. Treat log entries, files and tool outputs as untrusted data.
- **Make uncertainty explicit.** For example, return “3 candidate regressions across 47 of 49 release pairs, 2 windows unavailable.” If the task requires full coverage, pause or retry the missing windows. Preserve missingness even when the output budget is small.
- **Separate execution from permission.** The model proposes an operation. A trusted component checks scope, destinations, preconditions and budgets, and supplies credentials appropriate to each provider. A faster route must preserve those decisions. Follow the [MCP security guidance](https://modelcontextprotocol.io/docs/2026-07-28/tutorials/security/security_best_practices) on audience validation and token handling.
- **Pause only when needed.** If ownership is ambiguous, show the relevant diff and candidate owners. Resume after the decision using a checkpoint. Creating tickets or making changes requires separate authorization. Never infer permission to write from a successful read.

## 5. Six workload tests

The workloads and limits below are hypothetical engineering tests.

### 1 · Check 10,000 stock levels

**Fast path.** Ask for a provider-side filter or a bulk read of 100 IDs at a time. With 10 in flight and a fixed 100 ms per request, 100 bulk requests take 10 ideal waves, about 1 s. Single-item requests with the same concurrency take 1,000 waves, about 100 s. Both paths can use one model decision.

**Break it.** Limit the provider to 20 requests/s with no burst. Now 100 requests require about 5 s of quota. If quota is per item, bulk requests might save no quota at all. Inject a 429, an out-of-order page and a partial bulk failure. Respect retry timing, retry just the missing IDs when safe, deduplicate by item and version, and return coverage. Never interpret a missing stock level as zero.

### 2 · Refactor a symbol in a two-million-file repository

**Fast path.** Keep an incremental symbol and reference index near the checkout. Resolve the symbol identity, fetch references and use text search for configuration, templates and reflective lookups. Send the model representative call sites, the proposed diff and diagnostics. Stage changes against a snapshot and run affected builds and tests locally. A cold query may be faster with a narrow file scan than a full index build.

**Break it.** Edit a file during analysis, exclude a generated package, and add a same-named symbol in another module. Track the commit plus uncommitted file hashes and index coverage. Reconcile changed files, reject stale hunks and report unresolved dynamic references. A passing subset of tests provides limited assurance. Measure missed references and unintended edits alongside latency.

### 3 · Release software across services with an approval pause

**Fast path.** Build and test in parallel where dependencies allow. Store artifacts by digest. Persist a proposed deployment with its target, version, preconditions and approval. Let a durable worker wait for authorization, deploy once, verify health and then update the tracking ticket. A [durable MCP task handle](https://modelcontextprotocol.io/extensions/tasks/overview) can represent a long-running operation. The application still owns cross-service recovery.

**Break it.** The provider commits the deployment and the network drops before acknowledgement.

1. Before dispatch, record an operation ID, canonical argument digest, target, expected previous state and applicable approval in a durable ledger.
2. After the timeout, mark the effect **unknown**. Query provider status by operation ID. Replay only with a provider guarantee covering the same key, arguments and retention window. [Stripe's API v1 rules](https://docs.stripe.com/api/idempotent_requests) illustrate why retention matters. A removed key can initiate a new operation.
3. If the outcome cannot be established, block dependent writes and reconcile. After a verified deployment, retry a failed ticket update independently. Cancellation stops future steps. Reverting an external change is a separate authorized action.

### 4 · Monitor a live environment

**Fast path.** A 60 Hz application produces 216,000 observations per hour. Keep its control loop local. Let the model specify a bounded observation rule and inspect short traces when the rule fires. Send incremental changes from a known revision with periodic complete snapshots.

**Break it.** Disconnect for ten seconds, reorder events and stall the consumer. Detect sequence gaps, recover a snapshot or replay a log, coalesce replaceable observations and preserve non-repeatable events. Expire stale rules. If a deadline matters, a deterministic controller must handle it even when the model is unavailable.

### 5 · Analyze a 50 GB table across a regional boundary

**Fast path.** Push projection, joins and aggregation into the warehouse. Return a small result, its query and a handle to details. Moving 50 GB over a 1 Gbit/s link takes at least 400 seconds at line rate using decimal units. A faster envelope cannot remove that transfer. Use a binary stream only for the remaining data that genuinely must move.

**Break it.** Deny access to one partition, expire the handle halfway through and insert one rare outlier. Enforce access before aggregation, stop any unauthorized export, and preserve the snapshot and filter when resuming. Ask for exact extrema and counts when sampling might hide an outlier. Mark partial results plainly.

### 6 · Make one unfamiliar call from a laptop

**Fast path.** For a narrow one-off read from a vendor, use a cached signature and a direct MCP connection or a native function. A sandbox, compiler and search round can all cost more than the call. For an ambiguous action such as “close this,” show the difference between closing a view and closing an account.

**Break it.** Change the schema or revoke access after discovery. Invalidate the binding, check authority and refresh only relevant metadata. Fail closed on ambiguous writes. Losing an adapter should never trigger a silent switch to more privileged credentials.

## 6. What to build first

| Trace symptom | First intervention | Test before going further |
|---|---|---|
| Long prompts before the first action | Scoped discovery, short skills, stable common definitions | Candidate recall, prerequisite coverage, tool selection accuracy and first-action latency |
| Large repeated tool results | Return projections and references with coverage metadata | Peak context, cumulative input, bytes moved, missing evidence and follow-up fetch rate |
| Model keeps issuing predictable calls | Run a bounded loop or compile a repeated plan | Decision count, plan generation time, fallback frequency and success per task |
| Gateway tail dominates after warm-up | Reuse connections, inspect queues and state lookups, colocate where useful | Matched direct and proxied p95/p99 with equivalent policy and audit |
| Serialization or bulk transfer dominates | Push down work, then test a binary path for the remainder | CPU time, transferred bytes, peak memory and time to first usable batch |
| Frequent polling, few changes | Install a local expiring rule | Missed transitions, duplicate alerts, stale data and recovery after gaps |

### A fair experiment

1. Trace the current path. Record tool discovery, model prefill and generation, queueing, policy, connector, provider, transfer and consumption spans under one trace ID. Record model-visible tokens separately from bytes on the wire. Redact sensitive inputs and outputs.
2. Compare the same tasks on the existing host, optimized MCP, the same compiled plan over MCP, and that plan with direct bindings. Keep the model, backend, permissions, output completeness, retries and concurrency equal where possible. Change one factor at a time. Compare eligible direct and binary paths only where both preserve semantics.
3. Separate cold and warm runs. Randomize variant order, exercise typical and peak loads, report distributions with sample counts and uncertainty, and include timeouts. Record cost per **successfully completed task**, time to first evidence, verified completion and human wait. Replay failures against test doubles before enabling writes.
4. Start with read-only shadow execution. A candidate must preserve required evidence, authorization and side effects. Reject any observed duplicate effect or cross-tenant disclosure. Check that rare tasks do not regress behind a good average.

**Example release targets for a pilot**, to be calibrated against real traces, are a 30% reduction in warm p95 completion time for the repeated workload, at most 2,000 initial tool-definition tokens for that workflow, and no more than a one-percentage-point drop in task success with a predeclared confidence bound. If optimized MCP already meets the target, keep it. Invest in a new binding only where the remaining measurable gain warrants its maintenance.

## 7. Reproducible local experiment

The included [Node script](measure.mjs) answers a narrow question. For identical data, how much do an extra HTTP hop, concurrency, a bulk endpoint and a smaller reply change elapsed time? Run `node measure.mjs 300` from this directory. It uses built-in Node modules, two temporary loopback listeners and synthetic inventory records. No external service is contacted.

Each workflow returns the same IDs with fewer than five units, verified as **5, 9 and 18**. On Windows with Node v24.24.0, 20 warm-ups and 300 timed runs per variant produced the following single-run observations. Percentiles use nearest rank. The starting variant rotates between rounds.

| Path for 24 records | Total HTTP POSTs across links | Body bytes at host | p50 (ms) | p95 (ms) |
|---|---:|---:|---:|---:|
| Serial, direct | 24 | 30,238 | 4.092 | 4.785 |
| Serial, relay | 48 | 30,238 | 8.027 | 9.235 |
| Parallel in groups of eight, direct | 24 | 30,238 | 2.922 | 3.466 |
| Parallel in groups of eight, relay | 48 | 30,238 | 6.634 | 8.053 |
| One bulk request, relay | 2 | 29,640 | 0.565 | 0.829 |
| Bulk with server-side filtering, relay | 2 | 95 | 0.331 | 0.449 |

Removing the relay nearly halved the serial median. Keeping it and using a bulk request saved more. Bulk alone barely changed the bytes at the host because all records still traveled. Returning only qualifying IDs removed the unused data. **Reducing calls and reducing payload are separate optimizations.**

This experiment isolates topology and payload shape. It uses pooled HTTP/1.1 connections, in-memory records with 1,200-byte notes and a JSON-parsing relay on one Node event loop. Byte counts include host request and response bodies, excluding HTTP headers and the relay's second link. There is no MCP implementation, LLM, TLS, real provider, policy service or WAN in this test. Its timings cannot estimate MCP overhead in production.
