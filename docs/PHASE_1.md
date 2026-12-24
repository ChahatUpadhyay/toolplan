# Phase 1 · Python SDK and CLI preview

**Implemented on the local `codex/toolplan-v4` branch · Windows verified · Linux and macOS verification pending**

[SDK and CLI guide](SDK.md) · [Release plan](../FINAL_RELEASE_PLAN.md) · [Architecture](../Architecture.md) · [Phase 0 baseline](PHASE_0.md) · [Evaluation criteria](EVALUATION.md)

## What to use

- **One lookup** — register a typed function and use `await app.call("lookup", sku=5)`. This validates the literal input directly. It avoids plan instructions, compilation and the receipt envelope.
- **Repeated or dependent reads** — use `await app.run(plan)`. Supply a scoped read policy only for interchangeable reads. Return `result.value` to the model when it contains sufficient evidence. Keep dispatch counts and optional traces on the host.
- **Inspection** — use `app.validate(plan)` or `app.explain(plan)`. Both reject unsupported versions before dispatch and leave dynamic counts unknown until their inputs exist. The CLI can inspect a saved registry even when its provider module is unavailable.
- **Existing callers** — keep unversioned v3 inputs or migrate to `"version":"1"`. Opt into strict validation once producers have migrated. The original low-level entry points remain available.

## Compatibility and installation

The [compatibility fixture](../evidence/phase1/compatibility.json) came from the verified v3 archive at `9007920`. The [capture driver](../scale/compatibility.py) runs the selected source in a separate process. Tests compare catalog and plan digests, values, failure types and messages, operation counts, physical dispatch, full replay tokens and peak input.

| Check | Observed result on Windows, Python 3.12.16 |
|---|---|
| Inventory, repository, checkout and read reuse | Matching native, v3, stdio and Streamable HTTP results, including whole-plan MCP |
| Records example | 40 logical requests, 36 distinct ranges and two HTTP provider requests on a deterministic SQLite fixture |
| Invalid literal and invalid SKU | 12 negative cases across six routes. The low-level client rejects malformed literals before primitive calls. Whole-plan MCP can send the document to the server for validation. |
| Developer preview | Versioned and legacy SDK inputs agree with the v3 fixture. Validation and explanation invoke no providers or pushdown hooks. |
| Core package | Native, direct, registry, schema and trace checks run without MCP, DuckDB, tiktoken or pytest installed. |
| Optional MCP package | Both package formats passed fresh installs outside the checkout. For inventory, per-tool stdio and HTTP used 24 calls. Whole-plan stdio and HTTP used one. All returned `[5, 9, 18]`. |

The [CI workflow](../.github/workflows/python.yml) targets Python 3.12 on Windows, Ubuntu and macOS. It stages wheels and the verified vocabulary, runs the suite offline, builds a wheel and source distribution, and installs both outside the checkout. Only the Windows checks have run locally. A cross-platform support claim remains pending the other two runners.

The Windows offline environment passed 223 tests, including the compatibility and diagnostic checks. The isolated v3 archive passed all 166 original tests and the five-route proof. The 100M-row source audit was completed in Phase 0. Phase 1 rechecked the summary and archive without re-timing the taxi dataset.

## Token consumption

[Recorded diagnostic](../evidence/phase1/contract-cost.json) · [Reproduction code](../scale/contract_cost.py)

These are exact `o200k_base` counts for deterministic transcripts of synthetic tasks. They include visible instructions, tool schemas, arguments, selected results and final answers. Each number is **total tokens / largest single input**. The primitive path exposes one tool and returns full rows. The plan paths use the same primitive catalog plus plan instructions. The full-schema column includes the canonical JSON Schema as well.

| Task | Scoped primitives | Unversioned receipt | Versioned receipt | Versioned value only | Full schema and receipt |
|---|---:|---:|---:|---:|---:|
| Single SKU | 227 / 138 | 494 / 276 | 512 / 287 | 499 / 274 | 1,298 / 680 |
| 8 reads, 4 distinct | 1,186 / 519 | 680 / 351 | 698 / 362 | 685 / 349 | 1,484 / 755 |
| 24 SKUs | 1,587 / 1,229 | 640 / 331 | 658 / 342 | 645 / 329 | 1,444 / 735 |

**Versioning has a cost.** Adding the version to the plan instructions, request and receipt added 18 replay tokens over the equivalent unversioned receipt in each task. Forwarding just the value recovered 13 of them. This comparison isolates the envelope under one host policy. The preserved v3 compatibility fixtures separately use the original larger catalog.

Returning selected values used 42.24% fewer tokens on the repeated-read case and 59.36% fewer on the 24-SKU case than scoped primitives returning full rows. The full-schema variant lost to scoped primitives on two tasks. Favor a direct tool for one lookup and avoid sending developer schemas in routine prompts when the model already knows the contract. The host currently chooses this interface explicitly.

These counts do not measure provider-reported uncached usage, billing, autonomous planning success or the 20% release criterion. No new live calls were made.

## Execution performance

The [timing harness](../scale/contract_cost.py) compared code commit `220b1e6a41e7947c3a3389e82cf572c8546f88cc` with the verified v3 archive. It used the same in-memory Python provider, 30 warm-up blocks and 500 paired blocks per task in one process, with arm order randomized using seed 40101. Every block checked values and actual provider calls. The timer includes warm compilation and execution. It excludes registration, process startup, output serialization, tokenization and answer checks. Direct calls omit compilation.

| Task | Pinned v3 p50 / p95 µs | Versioned SDK p50 / p95 µs | Median paired SDK overhead | Provider calls |
|---|---:|---:|---:|---:|
| Single SKU | 63.70 / 99.80 | 66.40 / 101.70 | +2.00 µs | 1 |
| Repeated reads | 223.30 / 367.50 | 218.35 / 367.40 | +1.15 µs | 4 |
| 24 SKUs | 468.50 / 733.30 | 471.60 / 729.50 | +1.90 µs | 24 |

The single-call path had **34.25 µs p50 and 51.90 µs p95**. The median of paired differences can differ from subtracting two medians. One host and one session cannot certify tail performance. The formal gate requires at least 1,000 observations per critical shape across independent sessions, alongside equivalent tuned routes. The table measures Python overhead only.

## Reproduce

From the development checkout, install the test extra and prepare the verified tokenizer as described in [Phase 0](PHASE_0.md#offline-preparation). The following commands use saved data, loopback services and synthetic inputs.

```sh
python -m scale.audit --summary-only
python -m scale.baseline --proof --tests
python -m scale.compatibility
python -m scale.token_cache --pytest -q -p no:cacheprovider
python -m scale.contract_cost --runs 500 --warmups 30 --seed 40101 --raw
```

The diagnostic writes JSON to standard output. Store new runs separately. The [saved timing and replay tests](../tests/test_contract_cost.py) recompute the recorded summaries and replay counts without enforcing machine-specific timing.

To build locally, stage the optional build dependencies first. Use a separate build environment if desired.

```sh
python -m pip install build "setuptools>=77.0.3" wheel
python -m pip download --only-binary=:all: --dest .scratch/wheels -r requirements.txt "setuptools>=77.0.3" build wheel
python -m build --no-isolation
python scripts/check_dist.py --wheelhouse .scratch/wheels
```

The wheelhouse must contain the core and MCP dependencies plus the build backend. Omit the `--wheelhouse` option to allow normal package resolution. The [installer check](../scripts/check_dist.py) creates separate temporary environments and verifies that imports resolve inside the installations.

**Remaining work** — collect Linux and macOS CI results, and retain singleton and full-schema regressions in later evaluation. Phase 2 covers explicit authorization, deadlines, physical-attempt limits, output validation and recovery. The alpha remains a local preview.
