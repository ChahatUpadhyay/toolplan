# Verify the proof of concept

Start with the [Phase 6 scorecard](PHASE_6.md), [reproduction commands](PHASE_6_GUIDE.md) and [raw evidence](../evidence/phase6). All deterministic workflows completed, but the candidate missed the joint performance gate. Token counts are replay estimates. The separate model rehearsal used scripted answers.

The v4 development branch includes [baseline verification](PHASE_0.md), [SDK measurements](PHASE_1.md), [execution limits and fault tests](PHASE_2.md), [routing measurements](PHASE_3.md), [scoped sessions and token costs](PHASE_4.md) and [Phase 5 provider tests](PHASE_5.md). Each report links to captured evidence and reproduction instructions. The original v3 proof follows.

Run from the [repository root](../README.md#quick-start) using the Python 3.12 environment. The first two checks require neither a source dataset nor model credits.

## Check the execution logic

```sh
python -m scale.proof
```

The [fixture](../scale/proof.py) creates 2,000 synthetic rows. Partition 1 has one qualifying row, partition 2 has two, and so on. All five methods must return the counts `[9, 1, 9, 2, 3, 4, 5, 6, 7, 8, 1, 6]`. The [test](../tests/test_proof.py) checks that per-part MCP uses twelve calls while v3 uses nine distinct ranges and two SQL statements. The dedicated MCP query can perform those same two statements behind a single call.

## Recalculate the published results

```sh
python -m scale.audit --summary-only
```

This checks the local evidence against the [97-file v3 manifest](../evidence/v3/manifest.json), verifies the [token and execution scorecard](../evidence/v3/scorecard.json) and runs the original auditor in a temporary copy of the pinned revision. That auditor checks [runtime hashes](../scale/results/runtime.json), source coverage in the [manifest](../scale/results/sources.json), saved timings, derived statistics, paired bootstrap ratios and the [rendered report](../scale/results/REPORT.md). It uses stored samples without reading the trip rows. [Phase 0](PHASE_0.md) describes offline archives, candidate-only verification and failure modes.

Each entry under `observations.full` in the [100M measurements](../scale/results/bench-100m.json) contains a task, execution order, expected answer and per-method observations. To inspect the median independently, run the following Python snippet from the repository root.

```python
import json
from pathlib import Path
from statistics import median

data = json.loads(Path("scale/results/bench-100m.json").read_text(encoding="utf-8"))
for route in ("mcp", "v2_tuned", "v3", "v2_project", "mcp_query"):
    samples = [trial[route]["ns"] for trial in data["observations"]["full"]]
    print(route, round(median(samples) / 1_000_000, 2), "ms")
```

V3's median was 252.71 ms. One exploratory batch took 810.33 ms. The other eight trials used SQL projection. The comparisons reflect the work done by each tool, query execution and protocol costs together.

## Verify the 100 million source rows

Allow several GB of local disk and internet access for the [NYC TLC data](https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page). These commands do not invoke a model.

```sh
python -m scale.prepare
python -m scale.audit
```

The importer verifies the selected Parquet column ranges. The full audit checks ordered prefixes, fingerprints, independent aggregate answers, traffic and recorded model receipts. The [reproduction guide](../scale/README.md) explains how to time a fresh run separately.

## Evidence index

| File | What it demonstrates |
|---|---|
| [10M fares](../scale/results/live-fare.json) | Twelve partitions representing 6M trips |
| [50M distances](../scale/results/live-distance.json) | Six partitions requested twice, including duplicate winners |
| [100M card payments](../scale/results/live-card.json) | All twenty partitions and the final answer |
| [Interrupted attempt](../scale/results/attempts/distance-interrupted.json) and [recheck](../scale/results/attempts/recheck-distance-mcp_query.json) | Additional diagnostic receipts outside the twelve scored runs |
| [SQLite experiments](../results/V3.md) and [replication](../results/REPLICATION.md) | Calibrated lookups and full-table scans |
| [Pilot](../results/PILOT.md) and [held-out event replay](../results/EVENTS.md) | Cost of exploring slower routes |
| [Stdio](../results/REPORT.md), [HTTP](../results/HTTP.md) and [live inventory](../results/LIVE.md) | Earlier experiments including local API calls, repository reads and stateful checkout |

The live tasks test constrained planning. The model received tool schemas and a strategy. A host validated its proposed reads before execution. A second call interpreted the aggregate results. One scored MCP query failed at the CLI. Its diagnostic passed separately. CLI token counts include client instructions and cache effects. Transcript replay estimates are a separate measure.

The [NYC TLC](https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page) snapshot spans January 2023 through part of June 2025. Earlier research used [MovieLens 1M](https://grouplens.org/datasets/movielens/1m/) under [GroupLens terms](https://files.grouplens.org/datasets/movielens/ml-1m-README.txt) and [UCI household power](https://doi.org/10.24432/C58K54) by Hébrail and Bérard under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). See the [transformations and credits](../results/V3.md#sources-and-transformations). The project license does not relicense these datasets.
