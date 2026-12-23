# Phase 0 verification and handoff

**Completed locally on 2026-12-23** · [Release plan](../FINAL_RELEASE_PLAN.md) · [Frozen evaluation protocol](EVALUATION.md) · [Architecture](../Architecture.md)

The implementation lives on `codex/toolplan-v4` in a separate Git worktree. It changes evidence capture, tests and documentation. The Python runtime under `toolplan/` and both published result directories are unchanged. Every performance number below describes v3. Phase 0 measured no new model workflows.

## Joint baseline

| Primary measure | Per-part MCP | Tuned v2 | V3 | Dedicated MCP query |
|---|---:|---:|---:|---:|
| Correct answers, three live tasks | 3 | 3 | 3 | 2 |
| Uncached input tokens per correct answer | 9,334.33 | 12,769 | 9,047 | 15,470 |
| Total input and output tokens across attempts | 82,724 | 81,641 | 81,227 | 79,277 |
| Peak single-turn input tokens | 14,500 | 13,655 | 13,653 | 13,430 |
| Tool p50 in ms, 100M rows and 20 partitions | 832.59 | 744.75 | 252.71 | 248.50 |
| Tool p95 in ms, same workload | 908.32 | 795.17 | 810.33 | 275.03 |

[Machine-readable scorecard](../evidence/v3/scorecard.json) · [Measurement boundaries](../scale/results/REPORT.md) · [Example of a token regression](../Architecture.md#4-token-evidence)

The token rows include all 12 scored attempts, including the failed query. Two additional diagnostics stay separate. V3 saved 3.08% of uncached input per correct answer and 1.81% of total tokens versus per-part MCP. Each question ran once per arm. Cache differences materially affected individual results. The 20% target remains unproven.

Each latency cell has nine observations. Its nearest-rank p95 is the maximum, including a slow v3 routing probe. A hand-written SQL control took 254.32 ms at p50. The specialized MCP and native SQL controls did less work than the full-summary methods. No universal transport advantage follows from these timings.

## What passed

- Verified the [baseline revision](https://github.com/ChahatUpadhyay/toolplan/tree/9007920c0c7320638e9542e2dfecb8a904a1aea9) against the [97-file manifest](../evidence/v3/manifest.json), including 23 runtime files, dependency pins, source metadata, raw observations, model receipts, reports and original tests.
- Ran all 166 original tests in the pinned tree and all 193 tests in the development tree. The five-route proof returned the same twelve counts in order. Per-part MCP used twelve calls and twelve SQL statements. V3 used two SQL statements. The dedicated MCP endpoint used one call and two SQL statements.
- Ran the original full audit against an existing read-only database. It checked 100,000,000 rows, prefix fingerprints, 405 timed observations, 11 correct answers in 12 scored live attempts, two additional receipts and the rendered report. No new data acquisition or inference was required.
- The [isolation tests](../tests/test_evidence.py) run the original auditor even with a deliberately broken candidate import. They reject modified archives, added modules, mixed captures, transplanted v3 samples and changed answers. [Token accounting tests](../tests/test_baseline_metrics.py) reject missing usage and count failed attempts in the numerator.
- The [tokenizer preflight](../scale/token_cache.py) verifies the 3,613,922-byte vocabulary by SHA-256. The [cache tests](../tests/test_token_cache.py) cover missing and corrupt caches, explicit downloads and blocked network fallback. A second environment installed entirely from local wheels with `--no-index` passed all 193 tests using the portable ZIP and verified cache.

**Verification host** — Windows 11 build 26300, AMD64, Ryzen 7 5800H, 8 cores and 16 logical processors. Python 3.12.16, DuckDB 2.0.1, MCP SDK 2.3.0, tiktoken 0.14.0 and pytest 9.2.0. All 42 installed dependency versions matched the [Windows lock](../requirements.lock). DuckDB used four threads for the full audit. The original timing environment is recorded separately in the saved samples. Other platforms remain unverified.

## Reproduce without a model

Use Python 3.12 in a virtual environment at the repository root. Use the Windows lock on Windows and [requirements.txt](../requirements.txt) on other systems. A full local Git history containing the pinned revision or an explicit portable ZIP is needed.

```sh
python -m pip install -r requirements.lock
python -m pip check
python -m scale.audit --summary-only
python -m scale.baseline --proof
```

The summary checks the published evidence on disk as well as the independently reconstructed baseline. To verify the archived source even if the local sample copies have changed, use `python -m scale.baseline`. To additionally verify the source data, supply the database path, for example `python -m scale.baseline --db .data/trips.duckdb`. The full database is optional and excluded from Git.

### Offline preparation

Run once on a connected machine with matching Python and platform. The cache command first tries verified local bytes and downloads the public vocabulary only if necessary. Skip this step if those materials already exist.

```sh
python -m pip download --only-binary=:all: -r requirements.lock --dest .scratch/wheels
python -m scale.token_cache --download
git archive --format=zip --output=.scratch/toolplan-9007920.zip 9007920c0c7320638e9542e2dfecb8a904a1aea9
```

Keep the private cache and wheels outside source control. For an offline environment use a checkout with its history or carry the ZIP, wheels and `.scratch/tokenizer` together. Preserve the archive comment and original file bytes. A generic source download may contain a different directory prefix.

```powershell
python -m pip install --no-index --find-links=.scratch/wheels -r requirements.lock
$env:TOOLPLAN_V3_ARCHIVE = (Resolve-Path .scratch/toolplan-9007920.zip).Path
python -m scale.token_cache
python -m scale.baseline --proof --tests
python -m scale.token_cache --pytest -q -p no:cacheprovider
```

The environment variable is optional when Git can supply the revision. The historical launcher uses a separate process and temporary source tree. The current test wrapper blocks tiktoken's implicit fetch path. Local loopback HTTP and child processes are still required for MCP integration tests.

## Evidence boundaries

[Historical verification](../scale/baseline.py) pins the manifest digest in code, checks the exact archive inventory and file contents, reproduces the scorecard and launches the original auditor. To inspect just the arithmetic without an integrity claim, use `python -m scale.baseline_metrics --out scale/results`.

[Candidate capture](../scale/provenance.py) records the Git revision when available, local Python source hashes, dependency declarations, evaluation protocol and key installed versions. The benchmark embeds that identity in each capture. Its data manifest is pinned to the existing TLC snapshot. Start from an empty folder and continue from the same checkout. A provenance mismatch requires a fresh capture. Never relabel old measurements. These checks detect accidental substitutions and source drift. They cannot attest the truth of deliberately fabricated measurements.

For the legacy workload, [ScaleLab](../scale/README.md) documents `python -m scale.audit --tools-only --out rerun` after all three execution sizes have been captured. It checks answers against the database without requiring any live calls. The complete candidate audit also requires the scored model receipts and rendered report. The future Phase 6 experiment has a different design.

## Budget and decision

- Phase 0 used zero new live calls and incurred no model charges. Existing evidence establishes a reference point. There is no v4 performance claim.
- The [execution protocol](EVALUATION.md#execution-budget-per-host) limits future validation to 33,190 workflows or four hours per host. The primary latency limits apply to each critical pattern at both p50 and p95. No extra provider attempts or more than 10% additional response bytes are permitted on matched error-free traces.
- The [proposed live pilot](EVALUATION.md#live-pilot-proposal-for-phase-6) requires separate approval. It allows up to 48 attempts, 96 turns and US$25 subject to enforceable limits. No paid pilot has been authorized. The later confirmatory study must demonstrate at least 20% fewer uncached input tokens per correct task against scoped MCP with the prescribed confidence, quality and elapsed-time bounds.
- A joint improvement requires both primary criteria. Results that miss either criterion remain unproven. Retain the fixed route or full tool schema when it wins.

## Phase 1 checklist

1. Capture compatibility fixtures for existing JSON examples and the native, stdio, HTTP and whole-plan interfaces. Record output values, errors, logical calls, physical calls, visible schemas, replay tokens and peak input.
2. Specify versioned plans, binding contracts, structured results and errors. Accept legacy plans through an explicit compatibility path. Reject unknown versions before dispatch.
3. Define the public SDK and CLI. Verify that validation and explanation never invoke providers. Include a minimal single-tool example alongside a multi-step plan.
4. Separate package and research dependencies. Build the wheel and source distribution, install outside the checkout and run the offline suite on Windows, Linux and macOS.
5. Review compatibility and any context or latency regressions before moving to Phase 2. The original v3 worktree and pinned archive remain the rollback reference.
