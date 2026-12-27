# Phase 4 · Model context and turns

**Toolplan 4.0.0a4 · Windows 11 · Python 3.12.16 · 420 offline tests passed**

[Task sessions](SDK.md#task-sessions) · [Flow diagrams](../Architecture.md#5-model-interface) · [Release plan](../FINAL_RELEASE_PLAN.md) · [Evaluation protocol](EVALUATION.md)

**Use compact plans for workflows, direct calls for single lookups and dedicated queries for aggregates.** Four plan fixtures required **19.34% fewer input tokens** and **20.05% fewer total tokens** in fresh transcript replay. Their provider work stayed identical. Every measured workflow took more local host time. With the exhaustive paging task included, total tokens across all seven tasks rose **27.71%**. These are offline diagnostics. Both release gates remain open.

## What changed

- The host selects an approved subset. [Compact indices and references](../toolplan/compact.py) expand to the same checked version 1 plans. The host chooses whether to advertise direct actions or a plan. All intermediate values and reports stay in the host.
- A [bounded response](../toolplan/pages.py) includes a source alias and explicit truncation. Continuations are bound to the session, principal, snapshot and deadline. Permission changes can block further dispatch or disclosure. Tests include cross-session misuse, oversized rows, dynamic references, replayed handles and partial answers.
- [Model sessions](../toolplan/model.py) are optional. Each [ask](../toolplan/session.py) allows one structured operation followed by that result's continuations. The adapter preserves tool data as a separate role and records incomplete usage as unknown. A confirmed lost session permits one fresh replay of the model request. A repeated write request is rejected.

## Fresh transcript costs

[First capture](../evidence/phase4/cost-40102.json) · [Second capture](../evidence/phase4/cost-40104.json) · [Paired driver](../scale/phase4_cost.py)

Each arrow compares the scoped Phase 3 interface with the scoped Phase 4 interface. The reference receives a selected value without the execution receipt. The candidate includes provenance and pagination. All counts use `o200k_base` over the repository's deterministic transcripts. The initial prompt, relevant signatures, actions, results, repeated history and answer are counted. The replay adds the page descriptor after a truncated response. The high-level `ask` API advertises it up front when multiple pages are allowed. Live handles were replaced with seeded, equal-length URL-safe strings for counting.

| Workflow | Input tokens | Output tokens | Total tokens | Peak input | Turns | Provider calls per arm |
|---|---:|---:|---:|---:|---:|---:|
| Single lookup | 210 → 211 | 17 → 17 | 227 → 228 | 138 → 148 | 2 → 2 | 1 |
| Repeated reads | 561 → 506 | 124 → 90 | 685 → 596 | 349 → 314 | 2 → 2 | 4 |
| Inventory | 518 → 477 | 127 → 107 | 645 → 584 | 329 → 308 | 2 → 2 | 24 |
| Repository | 584 → 447 | 101 → 73 | 685 → 520 | 349 → 276 | 2 → 2 | 4 |
| Checkout | 793 → 551 | 130 → 98 | 923 → 649 | 468 → 341 | 2 → 2 | 4 |
| First three event IDs | 1,403 → 562 | 22 → 22 | 1,425 → 584 | 1,325 → 492 | 2 → 2 | 1 |
| Inspect all 64 events | 1,399 → 4,399 | 16 → 109 | 1,415 → 4,508 | 1,323 → 1,664 | 2 → 5 | 1 |
| All seven | 5,468 → 7,153 | 537 → 516 | 6,005 → 7,669 | | 14 → 17 | 39 |

The four plan tasks totaled 2,456 → 1,981 input and 2,938 → 2,349 combined tokens. Merely renaming the baseline steps to short IDs yielded 2,978 combined tokens. The compact vocabulary and action shape matter. At 256 registered tools the unscoped single-lookup control used 25,727 tokens. Restricting the catalog to one relevant tool brought Phase 3 to 227 and Phase 4 to 228. Scoping was already available in Phase 3.

**When paging hurts.** The host fetched all 5,007 provider bytes in both event cases. With limits of 16 items and 2,048 bytes the first page covered 16 of 64 rows, sufficient for the first three IDs. A count based on every row required three more continuations. Each fresh turn paid for the previous history. A separate untimed provider-side count examined the same 64 events and returned 16 in two provider bytes. That contract used **239 → 236** tokens and two turns. It answers the aggregate question without exposing individual records. It cannot replace a requirement for the model to inspect each row.

## Local execution cost

Each cell gives Phase 3 → Phase 4 microseconds. Two separate processes ran randomized pairs in a single event loop with separate applications and providers per arm. Each seed used 30 warmups and 500 measured pairs per task. Timers included plan submission, expansion, validation, dispatch, result shaping and requested continuations. They excluded registration, session setup, correctness checks and token replay. No model, network or delay was present.

| Workflow | Seed 40102 p50 | Seed 40102 p95 | Seed 40104 p50 | Seed 40104 p95 |
|---|---:|---:|---:|---:|
| Single | 43.3 → 78.0 | 60.7 → 97.0 | 29.0 → 51.8 | 32.6 → 60.2 |
| Repeated reads | 214.9 → 288.4 | 247.1 → 338.1 | 214.7 → 288.4 | 250.3 → 327.7 |
| Inventory | 521.0 → 655.2 | 594.7 → 739.7 | 547.6 → 694.0 | 1,071.4 → 1,470.3 |
| Repository | 194.3 → 254.4 | 234.8 → 294.8 | 195.6 → 255.2 | 224.0 → 295.1 |
| Checkout | 247.2 → 315.2 | 276.3 → 350.6 | 259.3 → 334.2 | 297.8 → 392.2 |
| Prefix | 104.5 → 245.0 | 183.8 → 415.6 | 98.1 → 231.9 | 129.5 → 272.2 |
| Exhaustive | 97.3 → 335.1 | 119.2 → 387.8 | 95.7 → 332.3 | 113.7 → 385.1 |

The extra work includes scope checks, retaining resolved inputs for reauthorization and serializing bounded pages. Median increases ranged from 22.8 to 237.8 microseconds. This comparison does not isolate each component. The fixtures check exact provider operations, results and write order, including the four checkout effects. Both arms used the same provider calls and bytes. A fresh comparison with scoped MCP and live models belongs to Phase 6.

## Connection recovery

[Session capture](../evidence/phase4/sessions.json) · [Scripted adapter](../scale/phase4_sessions.py)

The real SDK ran a local reservation against a scripted adapter. The transport count includes every serialized request, including a lost delta. Accepted context reconstructs the complete messages and tool catalog seen on successful turns.

| Connection mode | Attempts | Request bytes | Request tokens | Accepted context tokens | Generated tokens | Writes |
|---|---:|---:|---:|---:|---:|---:|
| Fresh | 2 | 1,172 | 287 | 287 | 26 | 1 |
| Persistent | 2 | 625 | 159 | 287 | 26 | 1 |
| Lost delta and fresh replay | 3 | 1,308 | 330 | 287 | 26 | 1 |

Persistence reduced transmitted request tokens by **44.60%**. The accepted peak stayed at 171 tokens. No external provider reported usage. Billing, cache discounts, inference quality and live latency are unknown.

## Reproduce

Use the [test installation](SDK.md#install), the verified tokenizer cache and a checkout containing the pinned Phase 3 Git object `5c8bb85`. The paired driver verifies package bytes before importing the reference. Choose unused output filenames. The recorded candidate is `72432bf`. A subsequent error-report fix removes an unrelated earlier operation's report from standalone invalid-handle errors. It leaves these successful measurement paths unchanged.

```sh
python -m scale.token_cache --download
python -m scale.token_cache --pytest -q -p no:cacheprovider
python -c "from pathlib import Path; Path('runs/phase4-replay').mkdir(parents=True)"
python -B -m scale.phase4_cost --runs 500 --warmups 30 --seed 40102 --output runs/phase4-replay/cost-40102.json
python -B -m scale.phase4_cost --runs 500 --warmups 30 --seed 40104 --output runs/phase4-replay/cost-40104.json
python -B -m scale.phase4_sessions --output runs/phase4-replay/sessions.json
```

[Evidence checks](../tests/test_phase4_evidence.py) recompute token counts, medians and nearest-rank p95 from the committed captures. The wheel and source distribution each passed isolated core, CLI, SDK, stdio and HTTP checks on Windows. The alpha has no package index release.
