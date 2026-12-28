# Reproduce the Phase 6 evaluation

[Results](PHASE_6.md) · [Capture design](PHASE_6_PROTOCOL.md) · [Release rules](EVALUATION.md)

Use the source checkout containing this guide with Python 3.12. The research suite and evidence live outside the runtime wheel. Start in the repository root with a virtual environment activated. No command in this guide launches paid inference.

## Verify the published evidence

Use the project requirements with the recorded dependency constraints. For offline use stage dependencies and the tokenizer vocabulary before disconnecting. The tokenizer download is needed for tests and fresh captures only.

```sh
python -m pip install -r requirements.txt -c requirements.lock
python -c "from pathlib import Path; Path('runs/check6').mkdir(parents=True, exist_ok=True)"
python -B -m scripts.phase6_score evidence/phase6/study --output runs/check6/public.json
python -B -m scripts.phase6_pilot_report evidence/phase6/rehearsal.json --output runs/check6/rehearsal.json
```

The expected execution decision is **fail**. Successful verification returns exit code zero even when the candidate missed the target. The report contains the individual criteria in `gates`. A partial capture cannot earn a pass. The pilot report prints a separate table per case. Existing results are never overwritten. Choose new output names on a second run.

The scorer checks source file hashes, the manifest, schedule, trial order, outcomes, work counters, archived answers, medians, p95s and paired 95% intervals. Run it on the checkout containing the measured source files. The commit adding these reporting scripts leaves those measured files unchanged. No records are fetched. The public check validates the MovieLens oracle digests, while the full check below reconstructs the actual answers. The following snippet compares all other fields.

```python
import json
from pathlib import Path

public = json.loads(Path("runs/check6/public.json").read_bytes())
saved = json.loads(Path("evidence/phase6/scorecard.json").read_bytes())
assert public.pop("oracle") == "captured_oracle_digests"
assert saved.pop("oracle") == "rebuilt_from_zip"
assert public == saved
```

## Rehearse and test offline

Use a full Git history with `9007920c0c7320638e9542e2dfecb8a904a1aea9` available. An alternative is to stage the Git archive separately, set `TOOLPLAN_V3_ARCHIVE` to its absolute filename and pass it through to the children. The drivers check the archived code before using it.

```sh
python -m scale.token_cache --download
python -B -m scale.token_cache --pytest -q -p no:cacheprovider -k phase6
python -B -m scale.phase6_live --dry-run --output runs/check6/dry.json
python -B -m scripts.phase6_pilot_report runs/check6/dry.json
```

The CLI requires `--dry-run`. It builds a tiny synthetic DuckDB, runs 48 complete scripted workflows and counts logical input, transmitted context deltas and output separately. No remote model, API key or taxi file is involved. The [mock transport tests](../tests/test_phase6_responses.py) exercise the HTTP adapter separately. Run the full suite by dropping `-k phase6`.

## Rebuild the private answers or collect a new study

1. Obtain [MovieLens 1M](https://grouplens.org/datasets/movielens/1m/) subject to its [dataset terms](https://files.grouplens.org/datasets/movielens/ml-1m-README.txt). Store the original `ml-1m.zip` as `.scratch/movielens.zip`. The captured SHA-256 is `a6898adb50b9ca05aa231689da44c217cb524e7ebd39d264c56e2832f2c54e20`. Retain it locally. The published schedule contains digests in place of the MovieLens rows.
2. Rebuild the scalar SQL answers and compare the full scorecard without executing the timed workload.

```sh
python -B -m scripts.phase6_score evidence/phase6/study --dataset .scratch/movielens.zip --output runs/check6/verified.json
```

3. For a **new timed run** only, stage the 100M-row `.data/trips.duckdb` using the [taxi snapshot instructions](ENVIRONMENTS.md#duckdb-taxi-matrix). Its physical hash and logical prefix fingerprints must match the [pinned source manifest](../scale/results/sources.json). Use a quiet machine with room for six DuckDB workers at the largest size. Let the setup finish before interpreting progress. The controller runs paired arms sequentially and uses local loopback HTTP.
4. Choose an unused directory for each run. Keep all scored records, including failures. The dispatch budget stops new tasks at 33,190 workflows or four hours. In-flight work may finish after the deadline.

```sh
python -B -m scale.phase6 --dataset .scratch/movielens.zip --taxi .data/trips.duckdb --output runs/check6/study
python -B -m scripts.phase6_score runs/check6/study --dataset .scratch/movielens.zip --output runs/check6/new-scorecard.json
```

A fresh run records its own Git revision and file digests. Randomization seeds reproduce the work order, while timings depend on hardware and load. The observed schedule can reproduce the study, but a future superiority claim needs a disjoint holdout. Do not pool independent runs with the original critical sessions.

### Reading a capture

- `manifest.json` records the environment, file hashes, calibrated profiles, reference selection, setup, arm limits, elapsed time, failure inventory and hashes for the other artifacts.
- `schedule.json.gz` holds input and oracle digests plus the planned arm order. `trials.jsonl.gz` records lookup measurements in dispatch order. Decompress with Python's `gzip.open`. Join via `id` and `arm`. `ns` includes compilation, so avoid adding `compile_ns` to it. Independent oracle comparisons run outside the timer.
- `bytes` refers to provider response bodies. `reply_bytes` counts the compact serialization presented to the host. Neither field estimates packet overhead. `waves` is calculated from dispatch grouping. `mcp` records tool calls separately from discovery. Per-turn billing requires a provider meter.
- `taxi.json` holds setup, logical order, aggregate answers, task and arm timings. Within each size the `original` and `controlled` summaries in the scorecard keep the two experiments separate.

## Live pilot

**Disabled pending explicit spending approval and metering.** The proposed [GPT-6.2 Sol model](https://developers.openai.com/api/docs/models/gpt-6.2-sol) uses low reasoning effort. The fare, distance and card questions run twice on eight arms. Each attempt has one planning turn and at most one answer turn. The primary pair is compact persistent versus scoped persistent per-part MCP. Autonomous evaluation requires a separate design and approval.

| Quantity | Proposed value |
|---|---:|
| Attempts / maximum generations | 48 / 96 |
| Maximum input / output per generation | 16,384 / 1,024 |
| Maximum input / output across all turns | 1,572,864 / 98,304 |
| Estimate at 27,000 ordinary input per task and 512 output per turn | USD 3.08352 |
| Reservation per turn at the highest standard cache-write rate | USD 0.09216 |
| Maximum model-token reservation | USD 8.84736 |

[Standard prices](https://developers.openai.com/api/docs/pricing) used for the proposal are USD 2 per million ordinary input tokens, 0.10 for cache reads, 2.50 and 5 for 30-minute and 12-hour writes, and 10 for output. Confirm pricing, model access, storage permissions and any account-specific charges before dispatch. [Cache reads and writes](https://developers.openai.com/api/docs/guides/prompt-caching) are disjoint parts of total input. In the efficiency measure only cache reads are subtracted. All output, including reasoning, counts against the ceiling.

The authorized host supplies a `scale.phase6_live.Approval` bound to the exact `fingerprint(schedule())`, model and approved ceiling, plus a credential callback and explicit confirmation of standard pricing. The host entry point is `await scripts.phase6_responses.run_pilot(database, output, approval=approval, credential=callback, standard_pricing_confirmed=True, archive=archive)`. Keep the output under an access-controlled run directory. No CLI flag enables spending. The host must enforce one approved cohort across restarts.

- [The coordinator](../scale/phase6_live.py) verifies the source database, computes independent answers locally, authorizes only the exact read sequence and checks all aggregate fields. Raw rows, oracle answers, local paths and credentials stay outside prompts. The adapter sends the taxi question, instructions, allowed schemas, checked action and qualifying counts. It discards auxiliary sums, provenance and operation metadata.
- [The transport](../scripts/phase6_responses.py) uses text JSON over the fixed OpenAI Responses endpoint with no provider tools, redirects, environment proxies or retries. Each turn has one [input-count request](https://developers.openai.com/api/reference/resources/responses/subresources/input_tokens/methods/count) and at most one generation. The count covers the same input and persistent history. These extra requests are included in elapsed time. The first response of a persistent task is stored by the provider for continuation via `previous_response_id`. Fresh turns resend history with storage disabled. Provider retention and cache hits are distinct from the host connection lifetime.
- The host reserves a turn before opening the connection. Missing or inconsistent usage, oversize context, unexpected model, reasoning effort or tier, unsafe traffic and unresolved errors halt the pilot. A failed preflight may leave a reservation without a generation. Keep both the capture and the `.http.jsonl` sidecar. It records request attempts, content hashes and numeric usage before settlement. Reconcile any unresolved reservation before considering further work. Never repeat a failed cell to improve the score.
- Use `python -B -m scripts.phase6_pilot_report PATH` on a completed pilot. It checks the schedule and recalculates costs using host-recorded outcomes. It cannot independently judge model correctness from redacted text. Failed attempts contribute to usage and time per correct task. A zero-success cell has no defined per-correct value. The [statistics module](../scale/phase6_stats.py) reports planning estimates for a subsequent study. A pilot, however successful, cannot certify the 20% saving, accuracy or latency bounds.

The measured source, mock transport and aggregate projection are distinct from a live provider demonstration. No model access or real billing has been verified for this cohort.
