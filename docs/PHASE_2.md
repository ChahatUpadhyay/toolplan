# Phase 2 · Bounded execution and write outcomes

**Toolplan 4.0.0a2 · Local Windows verification · Python 3.12.16**

[SDK example](SDK.md#bounded-execution) · [Execution flow](../Architecture.md#phase-2-execution-checks) · [Plan](../FINAL_RELEASE_PLAN.md) · [Phase 1](PHASE_1.md) · [Release evaluation](EVALUATION.md)

The checks added **zero replay tokens** to successful calls with the same catalog and response policy. They increased warm execution time, especially for tiny synchronous providers. On 24 inventory reads, one batch took **573.30 µs** versus **3,156.05 µs** for 24 separate synchronous calls in Phase 2. The corresponding Phase 1 batch took **329.30 µs**. The execution and live token release targets remain open.

## What changed

- [Authorization and budgets](../toolplan/guards.py) live on the host. An explicit grant binds a principal, tool set, resource, snapshot and live predicate. A dedicated local registry is the compatibility default. Recheck after argument resolution, before memo reuse, and at dispatch including retries. A fresh run owns all counters and outcomes.
- [Binding contracts](../toolplan/bindings.py) validate typed native replies, explicit JSON Schemas and declared MCP output schemas. Alternate routes must satisfy the primary contract too. A bulk callback returns one row per input. Use correlation predicates or provider ordinals for identity. A schema alone cannot distinguish same-shaped rows in the wrong order.
- [Scheduling](../toolplan/optimizer.py) preserves write barriers. Worker threads isolate synchronous tool calls. SQLite queries share a serialized worker and DuckDB locks the connection through fetch. Cancellation stops future dispatch. Already-started work can still finish.
- [Write handling](../toolplan/resilience.py) defaults to one attempt. A timed-out write can be retried only with a host assertion of provider-backed idempotency. The host must authorize the key and own reconciliation. On uncertainty, the runtime stops. It keeps previous outcomes visible without undoing effects.
- [Reports](SDK.md#write-recovery) identify steps by source position and store counts. Serialized traces suppress tool and custom route names. Selected answers, operation names in receipts, exception causes and low-level research traces are still private application data. Persist a host operation record before dispatch if a workflow must survive process failure.

## Fault injection

All **280 offline tests passed** on Windows. The checks below cover controlled provider faults and a live loopback MCP server. They do not establish guarantees for an arbitrary provider that misstates its idempotency, permissions or row identity.

| Fault | Observed boundary |
|---|---|
| [Denied dynamic row, queued read, memo hit, retry or push](../tests/test_guards.py) | Zero unauthorized provider calls. A denied row stopped the group before the first dispatch. |
| [Live HTTP MCP grant revocation](../tests/test_guards.py) | Server received the initial read. The dependent write and subsequent direct write produced zero additional tool RPCs. |
| [Missing, duplicate or reordered rows](../tests/test_outputs.py) | Length and configured row correlation rejected the response with no scalar replay or dependent write. [SQLite record checks](../tests/test_source.py) also reject invalid response ordinals. |
| [Wrong scalar, projected, alternate or MCP output](../tests/test_outputs.py) | Invalid values stayed out of dependent state. Push requires a complete match vector including explicit misses. A hidden filter predicate still depends on provider correctness. |
| [Deadline, cancellation, attempt exhaustion and output bytes](../tests/test_guards.py) | Outstanding synchronous work could finish independently. No later write ran. Retries consumed attempts. Multi-byte UTF-8 and repeated result expansion were bounded. |
| [Lost acknowledgement](../tests/test_resilience.py) | Without idempotency, one provider commit, no automatic retry and no notification. A separate provider with atomic deduplication received two attempts with the same key, produced one effect and released one notification after confirmation. |
| [Partial workflow and cancellation](../tests/test_guards.py) | The first write remained completed. An unacknowledged second write was unknown and the third was skipped. Explicit provider rejection recorded failure. Cancellation propagated. |

Both [distributions](../scripts/check_dist.py) passed independent clean installs outside the checkout. The tests covered a core-only environment, CLI, SDK, optional MCP, stdio and Streamable HTTP. The inventory task returned `[5, 9, 18]` through 24 primitive MCP calls and through one whole-plan call on each transport. Linux and macOS execution remains pending.

## Model-visible tokens

The [harness](../scale/phase2_cost.py) replayed deterministic synthetic transcripts with `o200k_base`. Each entry is **total tokens / largest input**. Counts include instructions, the scoped catalog, tool exchanges and the final answer. The standard catalog gives the following identical results for Phase 1, Phase 2 and Phase 2 with an explicit live authorization predicate.

| Workflow | Scoped primitive calls returning full rows | Plan receipt | Plan value only |
|---|---:|---:|---:|
| Single SKU | 227 / 138 | 512 / 287 | 499 / 274 |
| 8 reads, 4 distinct | 1,186 / 519 | 698 / 362 | 685 / 349 |
| 24 SKUs | 1,587 / 1,229 | 658 / 342 | 645 / 329 |

A single direct lookup remains cheaper than sending a plan. Returning selected values retained the earlier **42.24%** and **59.36%** replay savings over full-row primitives for the two larger tasks. These are differences between response strategies. The safeguards themselves supplied no additional reduction. With the bulk limit advertised, value-only plans used 695 and 655 tokens respectively on both revisions. No live inference, new billing data or uncached-token claim is included.

## Execution costs

Each cell is **p50 / p95 in microseconds** pooled across two fresh processes. Counts and result checks applied to both revisions. Provider bytes are compact UTF-8 JSON measured at the binding boundary. Batches include list delimiters. A dash indicates that the explicit-grant variant was measured only with the async provider.

| Workflow and provider | Calls | Bytes | Phase 1 | Phase 2 | Phase 2 with explicit grant |
|---|---:|---:|---:|---:|---:|
| Single, async direct | 1 | 129 | 21.20 / 40.50 | 23.75 / 45.70 | 25.65 / 48.00 |
| Single, async plan | 1 | 129 | 53.40 / 86.70 | 79.95 / 129.10 | 83.70 / 128.00 |
| Single, sync direct | 1 | 129 | 38.05 / 52.50 | 230.50 / 289.10 | — |
| Single, sync plan | 1 | 129 | 76.50 / 104.60 | 309.20 / 423.50 | — |
| 8 reads, async plan | 4 | 519 | 246.35 / 378.20 | 256.15 / 403.80 | 278.00 / 432.50 |
| 8 reads, sync plan | 4 | 519 | 290.20 / 389.60 | 766.65 / 980.00 | — |
| 8 reads, sync batch | 1 | 524 | 249.70 / 331.30 | 470.95 / 576.60 | — |
| 24 SKUs, async plan | 24 | 3,127 | 449.70 / 691.00 | 595.20 / 917.10 | 653.05 / 1,031.50 |
| 24 SKUs, sync plan | 24 | 3,127 | 506.80 / 722.60 | 3,156.05 / 3,834.10 | — |
| 24 SKUs, sync batch | 1 | 3,152 | 329.30 / 459.50 | 573.30 / 720.70 | — |

The largest regression was a **6.23×** median for separate synchronous inventory calls. Phase 1 ran each directly on the event loop. Phase 2 sends them to workers so a blocking provider cannot stall unrelated async work. A real bulk callback reduced the Phase 2 median by **81.83%** versus its synchronous scalar route. It still cost more than the same Phase 1 bulk route. Prefer a direct call for a singleton and genuine provider batching where supported. Use cooperative async providers for I/O. Keep isolation enabled for blocking work.

## Reproduction and limits

- The measured implementation is `4492db4d8a838aea617c6cce80b25c428ae199be`. Its [source and environment fingerprint](../scale/provenance.py) is `5a65c5c2480425ff45509c6a41d25fbbcb244d93acd315447a9615580c84545a`.
- The reference package came from `d72af4f9d0149f522440f1b0f126f34935c210f5`. The driver checks both the Git archive revision and a pinned digest of package paths and contents before loading it.
- [First session](../evidence/phase2/cost-40102.json) and [second session](../evidence/phase2/cost-40104.json) include raw nanosecond samples, per-session summaries, package versions, tool counts, bytes and replay breakdowns. The [audit test](../tests/test_phase2_evidence.py) recomputes summaries, pooled medians and nearest-rank p95 values.
- Each process used separate SDK instances in randomized order for 30 warm-ups and 500 measured blocks per case. Timings cover warm SDK calls and cached compilation for plans. They exclude registration, tokenization, verification and receipt formatting. Immediate synthetic providers emphasize runtime overhead.
- This is a local diagnostic. The [release protocol](EVALUATION.md) requires its own task families, session design, tuned alternatives, model usage and confidence bounds. No large-data retiming or remote CI ran here.

Use a full checkout with the Phase 1 commit and the offline dependencies and tokenizer from [Phase 0](PHASE_0.md#offline-preparation). Run each command from the checkout root. Choose fresh output names to preserve prior evidence.

```sh
python -m scale.token_cache --pytest -q -p no:cacheprovider
python -m scale.phase2_cost --runs 500 --warmups 30 --seed 40102 --raw --output session-a.json
python -m scale.phase2_cost --runs 500 --warmups 30 --seed 40104 --raw --output session-b.json
```

If the reference commit is unavailable locally, supply a verified local Git ZIP with `--archive PATH`. Rebuilding the same package on another host can change timing. Report new runs separately.
