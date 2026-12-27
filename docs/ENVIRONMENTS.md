# Run the Phase 5 fixtures

The [protocol](PHASE_5_PROTOCOL.md) defines the matrix. The [results](PHASE_5.md) cover one host. These drivers live in the source checkout under [scale](../scale). The runtime wheel excludes the research suite, downloaded datasets and evidence.

## Local setup

Use Python 3.12 and a full Git checkout with commit `9007920` in history. Start at the repository root. A source archive alone lacks Git revision information.

```sh
git clone --branch codex/toolplan-v4 https://github.com/ChahatUpadhyay/toolplan.git
cd toolplan
python -m venv .venv
```

Activate the environment using `source .venv/bin/activate` on macOS or Linux, or `.\.venv\Scripts\Activate.ps1` in PowerShell. Install the pinned project dependencies and prepare the verified tokenizer before going offline.

```sh
python -m pip install -r requirements.txt
python -m scale.token_cache --download
python -m scale.token_cache --pytest -q -p no:cacheprovider -k phase5
python -c "from pathlib import Path; Path('runs/local').mkdir(parents=True)"
```

The tests use tiny synthetic inputs and the committed evidence. They need no large dataset. For the full matrix stage the inputs below before measuring. The only network activity during measurement should be loopback traffic from the local HTTP and MCP fixtures. Use a fresh filename per run. A failure preserves its status and available observations. The driver refuses to overwrite an existing file. The first capture attempt is preserved separately. Run the current revision to reproduce the second schedule.

## HTTP and transaction recovery

```sh
python -B -m scale.phase5 api --output runs/local/api.json
python -B -m scale.phase5 checkout --output runs/local/checkout.json
```

The [stock fixture](../scale/phase5_api.py) generates a deterministic inventory and serves it on an ephemeral loopback address. It uses synthetic credentials. The relay adds a separate pooled HTTP leg. Logs contain body digests, status, byte counts and connection ordinals. Never store credentials in prompts, result evidence or tool arguments.

For an authorized service integration, the research adapter `StockClient` accepts one exact HTTPS URL ending in `/v1/stock`, a host allowlist `approved` and a synchronous `credential` callback returning a `Credential` with a token and Unix expiry. The host owns both inputs. Each request checks expiry. Redirects and environment proxies are disabled. Use one async context manager per pool. The protocol accepts a JSON array of 1–32 positive stock IDs up to 4,096. Responses must contain ordered records with `id`, `units` and `note` and fit 65,536 bytes. Retry policy is external to this client. The loopback binding permits two attempts on transient reads. A genuine remote trial needs a separate approved endpoint, request budget and record of connection reuse. The benchmark CLI accepts no remote target.

The [checkout fixture](../scale/phase5_checkout.py) uses a fresh local database per scenario. A lost response after commit stops the plan. The fixture closes the original connection and runtime, inspects the order journal on restart, and performs only the missing suffix. Do not automatically repeat a real write after a timeout. A production service must supply its own transaction, reconciliation and idempotency semantics.

## Pinned source search

Download the [CPython v3.12.8 source snapshot](https://github.com/python/cpython/tree/2dc476bcb9142cd25d7e1d52392b73a3dcdf1756) by exact Git revision. In Windows PowerShell use `curl.exe` for the two downloads in this guide.

```sh
curl -fL https://codeload.github.com/python/cpython/zip/2dc476bcb9142cd25d7e1d52392b73a3dcdf1756 -o .scratch/cpython3128.zip
python -B -m scale.phase5 repository --source .scratch/cpython3128.zip --output runs/local/repository.json
```

The [scanner](../scale/phase5_repository.py) verifies digest and inventory. A regenerated ZIP with different bytes fails the pin even if Git reports the same revision. Keep the original archive for reproducibility. The scanner reads permitted regular files in memory. It neither imports nor extracts the corpus. The index implements literal identifier search, including comments and strings. A citation refers to the pinned file and LF line. A repository change requires a new snapshot and index.

## SQLite power data

```sh
curl -fL https://archive.ics.uci.edu/static/public/235/individual+household+electric+power+consumption.zip -o .scratch/power.zip
python -B -m scale.phase5 power --source .scratch/power.zip --output runs/local/power.json
```

The [power driver](../scale/phase5_power.py) verifies the source ZIP and builds a temporary SQLite database and covering index. Keep all minute rows including missing values. The existing power benchmark database excludes missing readings and cannot replace this input. A second parser checks every frequency bucket. The two read-only connections see the same database.

Data from Georges Hebrail and Alice Berard, [Individual Household Electric Power Consumption](https://doi.org/10.24432/C58K54), UCI Machine Learning Repository, 2006, [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The fixture groups measurements by hour and converts kilowatts to integer watts.

## DuckDB taxi matrix

Use [ScaleLab preparation](../scale/README.md) to obtain the pinned 100-million-row `trips.duckdb` snapshot from the [NYC TLC source manifest](../scale/results/sources.json). Keep it outside Git. All sizes select prefixes from that single file. The runner verifies the physical database digest and logical fingerprints. A different physical build needs its own documented pin.

```sh
python -B -m scale.phase5 taxi --source .data/trips.duckdb --output runs/local/taxi.json
```

Use `--archive /path/to/toolplan-9007920.zip` if the original v3 Git archive was staged separately. The [taxi driver](../scale/phase5_taxi.py) starts six Python workers per size. Each opens its own read-only connection and uses up to four database threads. Only one arm executes at a time. Leave room for engine caches, the Python workers and the independent oracle. The first visible progress message follows database verification, all oracle queries, worker setup and nine paired tasks.

The output stores the randomized schedule, reference answers, per-arm counters, times, response digests and token breakdowns. Comparing these results with new measurements requires matching the tool contract as well as the data. Token counts omit provider-specific framing and all model inference.
