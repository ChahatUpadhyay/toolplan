# Toolplan

Compile an LLM's JSON plan into a checked sequence of Python or MCP tool calls. Toolplan v3 can combine duplicate reads, split oversized batches, push supported operations into SQL and choose among equivalent routes using observed latency.

**Python SDK preview 4.0.0a4** · Python 3.12 · [Apache-2.0](LICENSE) · [SDK and CLI guide](docs/SDK.md) · [Benchmark evidence](docs/EVIDENCE.md)

**V4 development branch** · [Phase 0 verification](docs/PHASE_0.md) · [Evaluation protocol](docs/EVALUATION.md) · [Release plan](FINAL_RELEASE_PLAN.md) · [Architecture](Architecture.md)

To follow a request through the code, start with the [module map](Architecture.md#code-map), [ER diagrams](Architecture.md#entity-relationships) and [SDK flow](Architecture.md#sdk-call-flow). The [inventory walkthrough](Architecture.md#inventory-with-repeated-reads) shows how eight logical reads become four provider calls. See [when to stop optimizing](FINAL_RELEASE_PLAN.md#when-to-stop-optimizing) for the current release recommendation.

[Phase 6 validation](docs/PHASE_6.md) completed 33,190 offline workflows. **All seven critical lookup patterns missed at least one release criterion.** The candidate saved 52.0% of replay input tokens against per-part MCP across 81 taxi tasks. Dedicated MCP used fewer tokens still. On the 100M full scan the median was 276 ms for the candidate, 1,014 ms for per-part MCP and 302 ms for dedicated MCP. The singleton was slower than both controls. Live savings remain unverified. [Recompute the scorecard locally](docs/PHASE_6_GUIDE.md) without an API key or large datasets.

[Phase 5](docs/PHASE_5.md) tests high-frequency HTTP, CPython source search, DuckDB taxi trips, SQLite power readings and transaction recovery. Across the original 81 taxi tasks per route, the candidate used 54.9% fewer replay tokens than per-part MCP. A dedicated MCP query used 21.7% fewer than the candidate. At 100M rows the median full fare scan took 269 ms for the candidate, 871 ms for per-part MCP and 272 ms for dedicated MCP. [Reproduce the experiments](docs/ENVIRONMENTS.md). These local checks leave live model usage and billing unmeasured.

[Phase 4](docs/PHASE_4.md) adds [task sessions](docs/SDK.md#task-sessions) for scoped direct calls, compact plans and bounded results. A host can optionally supply a persistent model connection. The offline comparison shows where compact plans save tokens and where paging costs more. Use a dedicated query when the answer is a count over many rows.

[Phase 3](docs/PHASE_3.md) made serving deterministic and separated offline route calibration from live requests. Start with [bounded execution](docs/SDK.md#bounded-execution). [Frozen profiles](docs/SDK.md#offline-calibration-and-serving) are optional. The 100M measurements below are the preserved v3 baseline. See the Phase 3 report for the new scan and event regressions.

## Install the preview from this checkout

Use a Python 3.12 virtual environment. The alpha is built from source on the development branch. For a fresh checkout run `git clone --branch codex/toolplan-v4 https://github.com/ChahatUpadhyay/toolplan.git` and then `cd toolplan`. To update an existing checkout of this branch use `git pull --ff-only`. Run the following commands from the directory containing `pyproject.toml`.

```sh
python -m pip install .
toolplan validate examples/single.json --strict
toolplan explain examples/reuse.json --mode v3
toolplan run examples/inventory.json --value-only
```

The last command returns `[5,9,18]`. Install `python -m pip install ".[mcp]"` to use stdio and Streamable HTTP. For development and the full research suite use `python -m pip install ".[test]"`. The public [SDK examples](docs/SDK.md) cover a single literal call, scoped read reuse, compact outputs and host-side traces.

## Quick start

For the original research proof, use Git and Python 3.12. A plain clone follows the published default branch. The examples below use synthetic data, an in-memory database and a local MCP server. No API key, account, external database or inference call is needed.

```sh
git clone https://github.com/ChahatUpadhyay/toolplan.git
cd toolplan
```

**macOS or Linux**

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m scale.proof
```

**Windows PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m scale.proof
```

For later commands, `python` means the virtual environment's interpreter. On Windows use `.\.venv\Scripts\python.exe` if you have not activated the environment. To update an existing clone, run `git pull --ff-only` and reinstall the requirements.

## What the demo proves

[The executable example](scale/proof.py) counts qualifying rows in twelve requested partitions. Three requests repeat a previous partition. Each of five execution strategies must match the database answer and preserve the requested order.

```text
Qualifying counts in request order: [9, 1, 9, 2, 3, 4, 5, 6, 7, 8, 1, 6]
Method         Route           MCP calls   SQL statements   Ranges
mcp            mcp                    12               12       12
v2_tuned       v2_tuned                0                2        9
v3             push                    0                2        9
v2_project     v2_project              0                2        9
mcp_query      mcp_query               1                2        9
All five methods matched the expected counts, including repeats.
```

The provider accepts eight ranges per statement. V3 recognizes nine unique ranges, sends groups of eight and one, and restores the duplicates. The specialized MCP endpoint achieves the same database traffic behind one tool call. This exercise checks behavior and counts. Use the larger benchmarks for timing.

## Run a plan

```sh
python -m toolplan run examples/reuse.json --mode v3
python -m toolplan run examples/inventory.json --mode native
python -m toolplan run examples/inventory.json --mode mcp
python -m toolplan run examples/inventory.json --mode mcp-plan
```

The [reuse plan](examples/reuse.json) returns `[5, 9, 9, 18, 5]` from eight logical reads and four underlying function calls. The three inventory commands return `[5, 9, 18]`. They exercise direct Python, individual MCP tools and a whole plan sent through one MCP tool.

To integrate an existing API, start with [a runnable Python binding](docs/INTEGRATION.md). The host chooses which functions are callable, which reads are interchangeable and which SQL projections are allowed. A model can provide arguments and dependencies without receiving every intermediate row.

## Evidence from 100 million real trips

Median tool execution times in milliseconds for a qualifying-count query over 20 partitions. Each size has nine paired trials using the same DuckDB snapshot and a real MCP Streamable HTTP server on loopback.

| Rows | MCP per partition | Tuned v2 | V3 automatic | V2 with specialized SQL | MCP query tool |
|---|---:|---:|---:|---:|---:|
| 10M | 221.45 | 124.92 | **54.39** | 53.55 | 56.66 |
| 50M | 489.42 | 402.32 | **141.31** | 147.01 | 149.67 |
| 100M | 832.59 | 744.75 | **252.71** | 254.32 | 248.50 |

On 100M rows, v3 was 2.95× faster than tuned v2 and approached the hand-written SQL paths. Tuned v2 already batches and deduplicates. The main gain came from skipping unused aggregates. One v3 routing probe took 810 ms, so a fixed SQL path can be preferable for predictable latency.

**All 405 timed tool runs matched the reference answers.** In separate live workflows, v3, tuned v2 and per-part MCP each answered 3/3 questions correctly. A dedicated MCP query had one CLI failure and passed a separate recheck. The model and CLI dominated end-to-end time. These runs do not establish a consistent model-level speedup.

[Detailed results and live transcripts](scale/results/REPORT.md) · [Source manifest](scale/results/sources.json) · [Reproduction guide](scale/README.md)

## Explore and verify

| Goal | Start here |
|---|---|
| Run tests | Prime the public tokenizer once with `python -m scale.token_cache --download` if missing. Then run `python -m scale.token_cache --pytest -q` offline. |
| Validate the pinned v3 tree and its original tests | `python -m scale.baseline --proof --tests` with the same verified cache. See [offline setup](docs/PHASE_0.md). |
| Check the reported results without downloading the data | [Evidence guide](docs/EVIDENCE.md) |
| Understand JSON plans, dependencies and writes | [Runtime and MCP adapter](MVP.md) |
| Inspect the optimizer and its limits | [V3 guide](V3.md) |
| Compare local stdio, HTTP and live inference | [Stdio](results/REPORT.md) · [HTTP](results/HTTP.md) · [Live inventory](results/LIVE.md) |
| Explore SQLite and cold routing | [MovieLens and power data](results/V3.md) · [Held-out events](results/EVENTS.md) |
| Understand the original design choices | [Architecture blueprint](BLUEPRINT.md) |

### Scope and licensing

Toolplan executes registered host code. It does not sandbox providers. Only opt deterministic reads with matching permissions, freshness and error behavior into reuse. Writes are ordered, but earlier effects cannot be rolled back automatically. Plan validation does not replace application authorization.

The code is available under the [Apache License 2.0](LICENSE). Datasets and third-party packages retain their own terms. No raw research data, credentials, model weights or virtual environments are included. The optional live commands described in the benchmark guides use the signed-in Codex CLI and consume account usage.
