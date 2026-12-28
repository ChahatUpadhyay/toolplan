# Toolplan Python SDK and command line

**Package 4.0.0a4 · Plan format `"1"` · Python 3.12**

[Phase 1 checks](PHASE_1.md) · [Environment fixtures](ENVIRONMENTS.md) · [Schemas](../toolplan/schemas) · [MCP integration](INTEGRATION.md) · [Architecture](../Architecture.md)

## Install

In a Python 3.12 virtual environment use one of these commands from this branch. No package index publication is implied.

| Command | Use |
|---|---|
| `python -m pip install .` | Native Python tools, static inspection and the CLI |
| `python -m pip install ".[mcp]"` | Also install the MCP SDK, stdio, HTTP and loopback examples |
| `python -m pip install ".[research]"` | Also install the tokenizer and DuckDB for local research |
| `python -m pip install ".[test]"` | Add pytest for checkout tests |

From another directory install the built wheel by path, for example `python -m pip install ./dist/toolplan_runtime-4.0.0a4-py3-none-any.whl`. Use the actual location of the file. Both the wheel and source distribution include schemas and examples. The ScaleLab harness, tests, published results and large datasets stay outside the runtime package.

## One lookup or a workflow

This example runs using only the native package.

```python
import asyncio
from toolplan import ReadPolicy, Toolplan

prices = {1: 120, 2: 250, 3: 175}

def lookup(sku: int) -> dict[str, int]:
    return {"sku": sku, "cents": prices[sku]}

app = Toolplan(allow_legacy=False)
app.register(lookup, read_only=True, policy=ReadPolicy("catalog-42"))

plan = {
    "version": "1",
    "steps": [{
        "id": "items", "tool": "lookup",
        "each": [3, 1, 3, 2, 1], "args": {"sku": "$item"}
    }],
    "output": {"source": "items", "select": "cents"}
}

async def main():
    print(await app.call("lookup", sku=1))
    print(app.validate(plan))
    print(app.explain(plan))
    program = app.compile(plan)
    result = await program.run()
    assert result.value == [175, 120, 175, 250, 120]
    assert result.operations == {"lookup": 5}
    assert sum(d.calls for d in result.decisions) == 3
    print(result.value)

asyncio.run(main())
```

For a single operation, `await app.call(name, **arguments)` validates literal arguments and returns just the provider value. A string beginning with `$` stays literal. This path bypasses plan compilation and plan-level optimizations. For a workflow, `await app.run(plan)` compiles and executes in one call. Reuse a prepared program for repeated execution of the same plan with the same bindings. Every execution gets fresh read state.

In this checkout, `ReadPolicy("catalog-42", reuse=False)` disables both duplicate elimination and memoization within a run. Bulk dispatch and authorized projections remain available. The default is `reuse=True` for scoped policies. Check `reuseAllowed` in the explanation. Repeated inputs can still change the number of provider requests or the applicable route profile. See the [Phase 6 comparisons](PHASE_6.md#what-batching-reuse-and-mcp-changed).

**Keep model inputs small.** Use `app.catalog(["lookup"])` for the relevant input contract. Send only `result.value` when it fully answers the request. Keep `result.to_dict(trace=True)` for host diagnostics. A complete plan schema helps developers and validators but can outweigh the benefit of a short workflow. A model can only omit the schema if it already understands the chosen interface.

## Task sessions

Use the Python SDK to keep a short-lived capability list and a private page store together. Create one session per task and principal. The host chooses relevant names from its authorized registry. Pass a live `Authorization` in a shared service. The example uses a local fixture with no external model.

```python
import asyncio
from toolplan import PageLimits, ReadPolicy, Toolplan
from toolplan.fixtures import inventory_get

async def example():
    app = Toolplan().register(inventory_get, read_only=True, policy=ReadPolicy("stock-v1"))
    async with app.session({"inventory_get"}, pages=PageLimits(max_items=2)) as task:
        assert (await task.call("inventory_get", sku=5))["value"]["units"] == 4
        request = {"v": task.tag, "s": [[0, {"sku": "$"}, [5, 9, 9, 18, 21]]],
                   "o": [0, "sku", ["units", "lt", 5]]}
        assert task.expand(request)["steps"][0]["tool"] == "inventory_get"
        page = await task.run(request)
        result = list(page["value"])
        while page["truncated"]:
            page = task.page(page["next"])
            result.extend(page["value"])
        assert result == [5, 9, 9, 18] and task.last_report.attempts == 4

asyncio.run(example())
```

Send `task.tools("direct")` for a literal lookup or a dedicated query. For a workflow, send `task.tools()` to expose one plan tool with the scoped signatures. Add `paging=True` to advertise a continuation. The direct name `page` is reserved when paging is advertised. A plan uses the following fields.

| Field | Meaning |
|---|---|
| `v` | Task vocabulary tag from the descriptor. It detects changed mappings and carries no authority. |
| `s` | One to 64 steps. Each is `[tool_index, arguments?, each?]`. Indices start at zero in sorted tool order. A leading `!` in a signature marks a write. Supply an empty arguments object before an explicit map input. |
| References | Top-level argument strings use `$` for the current item, `$.id` for an item field and `$0.id` for step zero. Use `$$` to escape a dollar. A map input may be an array or an earlier result reference. |
| `o` | Optional `[source_step, selected_field?, [field, operator, value]?]`. Operators are `lt`, `eq` and `contains`. Use null for no projection with a filter. Defaults to the last step. |
| `c` | Optional concurrency cap subject to host limits. |

`task.compact(document)` helps migrate a validated plan. `task.expand(request)` returns a checked version 1 document with canonical IDs such as `s0`. Both run without dispatch. Model authors should use the short form from the first turn to save generation tokens. Keep trace data, scope details and credentials in the host.

### Coverage and revocation

Each response has `source` (catalog tag and tool index), `value` and `truncated`. Paged responses include `start` and `total`. Only a partial page has `next`. A list normally uses row offsets. Text uses character offsets. For an oversized object or individual row, `format="json"` means concatenate all string chunks in order and parse the joined JSON once. Coverage describes the selected result. The provider is responsible for upstream completeness and snapshot consistency.

`PageLimits` defaults to 4,096 envelope bytes, 32 top-level items, eight outstanding continuations, 8 MiB of retained serialized results and authorization arguments, and a 300-second absolute lifetime. The byte check uses conservative ASCII JSON. Very small envelopes can fail with `page_limit`. The provider result is materialized first. Use host execution limits and provider-side filtering or aggregation to bound that work.

Handles are opaque and single-use. Every page rechecks the original resolved arguments. Supply a fast thread-safe synchronous `revision=lambda: current_grant_version()` returning a nonempty string that changes whenever access or the data revision changes. A revision change, denied page, or registry replacement invalidates the session. Open a new one with current permissions. A reset rotates the vocabulary and drops handles. Closing releases pages and the optional model connection. Keep MCP and database pools under host control.

### Optional model adapter

Supply an async factory returning a fresh connection with `async send(messages, *, tools)` and `async close()`. Return a `ModelReply(content, ModelUsage(...))` containing a JSON object. The adapter preserves message roles, keeps tool output as data and performs no tool dispatch itself. Here is a complete offline adapter that exercises the real orchestration path.

```python
import asyncio
from toolplan import ModelClient, ModelReply, Toolplan
from toolplan.fixtures import inventory_get

class Scripted:
    async def send(self, messages, *, tools):
        if tools is not None:
            return ModelReply({"name": "inventory_get", "arguments": {"sku": 5}})
        assert messages[-1]["role"] == "tool"
        return ModelReply({"answer": messages[-1]["content"]["value"]["units"]})

    async def close(self):
        pass

async def connect():
    return Scripted()

async def example():
    app = Toolplan().register(inventory_get, read_only=True)
    model = ModelClient(connect, persistent=True)
    async with app.session({"inventory_get"}, model=model) as task:
        answer = await task.ask("How many units of SKU 5?", mode="direct")
        assert answer.value == 4 and answer.complete
        assert [a.mode for a in model.attempts] == ["start", "delta"]
        assert model.usage.total_tokens is None

asyncio.run(example())
```

Each `ask` starts a separate conversation. Default mode is `plan`. The first reply must be `{"name":"plan","arguments":compact_request}` or the equivalent single named action in direct mode. After execution only the current `page` handle or a final `{"answer":value}` is accepted. A second execution request fails with `model_protocol`. The default `max_pages=1` and `require_complete=True` reject incomplete coverage. Raise the page budget for exhaustive tasks. Allow `require_complete=False` for prefix questions and check `answer.complete`. An answer can be wrong even after all pages were seen. Unused model handles are discarded when the task ends.

Fresh connections are the default. Opt in to persistence only if the adapter retains each input catalog, message and assistant reply. With an exact prefix match it receives the new suffix and `tools=None`. A mismatch or retained history over 65,536 bytes requires a fresh full request. By default each full request and reply must fit 262,144 bytes and each conversation permits 32 model attempts. A confirmed `SessionUnavailable` permits one fresh replay of that model request, including the existing tool result. Ambiguous errors and cancellation propagate. Inspect `task.last_report` before any manual retry of a write.

`await task.reset()` clears history while preserving cumulative attempts and usage. `model.usage` sums reported counts, including failed attempts. Missing fields remain unknown. `model.known_usage` sums only reported values. Provider input includes cached input. Adapter request size cannot establish provider charges. See the [offline measurements](PHASE_4.md).

## Registration and trust

Use a separate `Toolplan` instance per principal, permission scope and binding table. The host controls registration. A plan cannot import Python modules or choose an MCP endpoint. Registered code runs with host privileges. The runtime does not sandbox it.

- `register(function, read_only=False, policy=None, bulk=None, bulk_limit=256, output_schema=None, correlate=None)` derives an input schema from named, annotated parameters and checks annotated returns strictly. An explicit JSON output schema replaces the inferred return contract. Unmarked operations are ordered writes. Only opt into a scoped `ReadPolicy` for reuse and bulk dispatch if repeated reads have identical permissions, freshness and error behavior.
- `bind(binding, policy=...)` accepts a host-created [Binding](../toolplan/bindings.py). A bulk callback receives argument dictionaries and must return one value per input, in order. Invalid lengths stop execution. The SDK, lower-level optimizer and v3 CLI demo use deterministic routing by default. Only legacy research harnesses opt into exploration.
- `register_mcp(bridge, allowed={...}, reads={...}, policies={...})` binds a permitted subset of an already open session. It pins discovered input and declared output schemas. The host opens, authenticates and closes the connection. The demo HTTP connector assumes a trusted endpoint.
- `catalog(names)` returns detached input descriptions for permitted tools. Omit names to list the permitted registered set. Registration rebuilds the compiler. Previously prepared programs retain their original bindings and grant. Revoke old grants in the live predicate and discard prepared programs when scope changes.

For a local MCP example, keep the `lookup` definition above and replace the application and main function with the following. Use a typed mapping return such as `dict[str, int]` so the SDK exposes structured fields to later steps. In the tested MCP version an unparameterized `dict` could arrive as text.

```python
from toolplan.bridge import connect_http, loopback

async def via_http():
    async with loopback([lookup]) as url, connect_http(url) as bridge:
        remote = Toolplan().register_mcp(
            bridge, allowed={"lookup"}, reads={"lookup"},
            policies={"lookup": ReadPolicy("catalog-42")}
        )
        before = bridge.counts.copy()
        remote.explain(plan)
        assert bridge.counts == before
        assert (await remote.run(plan)).value == [175, 120, 175, 250, 120]
        assert bridge.counts["tools/call"] == 3

asyncio.run(via_http())
```

## Bounded execution

The host supplies access and limits. Keep both outside model prompts. This standalone example checks the current inventory revision and rejects a batch if any SKU is outside the grant.

```python
import asyncio
from toolplan import Authorization, Limits, ReadPolicy, Toolplan, ToolplanError

current = {"shop-7": "stock-42"}
prices = {1: 120, 2: 250}

def permitted(grant, name, args):
    return (grant.principal == "buyer-1" and name == "price"
            and current.get(grant.resource) == grant.snapshot
            and args["sku"] in prices)

access = Authorization("buyer-1", {"price"}, "shop-7", "stock-42", permitted)
limits = Limits(timeout_s=2, max_attempts=4, max_return_bytes=2048, max_concurrency=2)
app = Toolplan(authorization=access, limits=limits, max_calls=12)

def price(sku: int) -> dict[str, int]:
    return {"sku": sku, "cents": prices[sku]}

def fetch_many(rows):
    return [price(**row) for row in rows]

app.register(price, read_only=True, policy=ReadPolicy(access.snapshot), bulk=fetch_many,
             correlate=lambda args, row: args["sku"] == row["sku"])

async def run():
    document = {"version": "1", "steps": [
        {"id": "items", "tool": "price", "each": [2, 1, 2], "args": {"sku": "$item"}}
    ], "output": {"source": "items", "select": "cents"}}
    prepared = app.compile(document)
    result = await prepared.run()
    assert result.value == [250, 120, 250] and result.report.attempts == 1
    current["shop-7"] = "stock-43"
    try:
        await prepared.run()
    except ToolplanError as error:
        assert error.code == "access_denied" and error.report.attempts == 0
    else:
        raise AssertionError("Stale grant accepted")

asyncio.run(run())
```

**Trust boundary.** By default a dedicated local registry grants its registered tools. Set `authorization=` for principal, resource and snapshot checks. Supply a fast, thread-safe, synchronous predicate. Only literal `True` admits a call. It receives a copy of the resolved arguments, including references. It may run several times, including on a worker just before synchronous work starts. Use current host state and check missing optional arguments against provider defaults. A predicate must be side-effect free. Keep provider credentials and connection scoping on the host. A remote whole-plan service must enforce its own grants, limits and recovery rules inside the server.

**Output integrity.** A return annotation checks type and constraints. Use a typed record or JSON Schema with required fields for mandatory keys. Untyped results still face finite JSON and size checks. To verify row identity, supply `correlate(args, row)` for scalar and batch results. An order-sensitive projection needs a separate `ReadPolicy(..., correlate_push=...)` predicate accepting `(args, (matched, value), output)`. Without this second check, a binding with full-row correlation cannot push. A provider that hides predicate inputs must independently guarantee filter completeness. A schema alone cannot detect swapped rows of the same shape. The public catalog stays compact and contains input contracts only.

| Host setting | Default | What it bounds |
|---|---:|---|
| `Toolplan(max_calls=...)` | 256 | Logical positions before deduplication |
| `Limits(timeout_s=...)` | 30 | Execution after compilation, including queue time, backoff and response checks |
| `max_attempts` | 512 | Dispatch reservations including retries, one per scalar, batch or push callback |
| `max_return_bytes` | 8 MiB | Cumulative compact UTF-8 JSON returned by providers, with separate checks on repeated row expansion and the final value |
| `max_concurrency` | 32 | Simultaneous provider work per execution, further restricted by the plan |

Limits reset for every run. They cover work visible to the runtime. Set response caps in network clients too, since a provider can allocate its response before returning. Enforce service-wide quotas and limits on hidden requests inside providers separately. Prefer async I/O or one genuine bulk call. Sync callbacks run on workers and thread-affine resources need explicit ownership. Keep async code cooperative. A timeout or cancellation stops future dispatch. Work already started on another thread or server may finish, and loop shutdown may wait for workers.

### Write recovery

Ordered writes invalidate memoized reads. Inspect `result.report`, `ToolplanError.report` or the propagated cancellation's `.report` for execution outcomes. Static errors have no run report. Positions are zero-based in original plan order. `writes` lists effectful positions. A group of reads only completes when all its rows pass. A write with a lost or invalid acknowledgement is `unknown`. An explicit `WriteRejected` means the provider confirms no effect across all attempts. Later steps remain `skipped` after a failure. Never replay the whole workflow blindly. Earlier completed writes remain committed.

The optional `with_retries(binding, attempts=2)` retries eligible reads. Writes get a single attempt by default. Only use `with_retries(binding, attempts=2, idempotency_key="request_id")` when the provider atomically deduplicates that required string field and returns the original acknowledgement. Bind the value to the intended operation and principal in the host predicate. Both attempts use identical arguments. Without this guarantee, reconcile against provider state before authorizing a new attempt. The runtime report is in memory. Keep a durable operation record in the host before dispatch when crash recovery is required.

Keep normal responses small using `result.value`. The optional serialized trace and execution report omit identifiers, arguments, payloads and custom route names. The surrounding receipt includes the actual value and named operation counts. Treat receipts, original exception causes, low-level `Execution.waves` and raw decisions as private host data.

## Offline calibration and serving

**Use the default first.** `Toolplan()` makes no exploratory calls. With equal physical request counts it favors scalar for a singleton, then pushdown for projected maps, then batching. If the task is already one literal lookup, use `app.call`. A host can select `await app.run(plan, route="batch")` or `await prepared.run(route="push")` for reads. An override must be eligible in every dispatched group. It cannot override an allowlist, a budget or an output contract. Plans cannot set routes or profiles.

The following standalone example collects actual read timings on disposable inputs, freezes the profile, round-trips it through JSON and uses a separate application for serving. The comparison is illustrative. Run the [release evaluation](EVALUATION.md) before relying on a measured speed advantage.

```python
import asyncio
import json
from toolplan import Authorization, FrozenProfiles, ReadPolicy, RouteSelector, Toolplan

identity = dict(provider="stock", version="provider-7", permissions="reader-v2")
grant = Authorization("reader", {"lookup"}, "store", "catalog-42",
                      lambda _, name, args: 1 <= args["sku"] <= 100)

async def lookup(sku: int) -> dict[str, int]:
    return {"sku": sku, "units": sku * 2}

async def batch(rows):
    return [{"sku": row["sku"], "units": row["sku"] * 2} for row in rows]

def host(selector):
    return Toolplan(authorization=grant, selector=selector).register(
        lookup, read_only=True, bulk=batch, policy=ReadPolicy(grant.snapshot),
        correlate=lambda args, result: args["sku"] == result["sku"])

def workflow(first):
    return {"version": "1", "steps": [
        {"id": "items", "tool": "lookup", "each": [first, first + 1, first + 2],
         "args": {"sku": "$item"}}], "output": {"source": "items", "select": "units"}}

async def main():
    collector = RouteSelector.calibration(**identity)
    offline = host(collector)
    for first in (1, 4, 7):
        for route in ("batch", "scalar"):
            result = await offline.run(workflow(first), route=route)
            assert result.value == [2 * i for i in range(first, first + 3)]
    payload = json.dumps(collector.freeze(ttl_s=3600, min_samples=3).to_dict())
    bundle = FrozenProfiles.from_dict(json.loads(payload))
    app = host(RouteSelector.serving(**identity, profiles=bundle))
    result = await app.run(workflow(50))
    decision = result.decisions[0]
    assert decision.reason == "profile" and result.value == [100, 102, 104]
    print(decision.route, decision.attempts, decision.returned_bytes)

asyncio.run(main())
```

**Calibration is explicit.** Use an isolated read-only fixture, a real host grant and an independent oracle. Each forced execution samples one route per dispatched group. Only successful plans contribute. Discard the collector if a returned answer disagrees with the oracle. Freezing seals the collector. The default minimum is three samples per route and the default lifetime is one hour. Keep JSON in trusted host storage. Treat provider names, custom route labels and timings as private. Never accept a model-supplied bundle.

**Scope and ranking.** Change the host version when the implementation or binding contract changes. Change the permissions revision when grants change. The lookup also binds principal, tool allowlist, resource, snapshot, read policy scope, resolved counts, plan structure, eligible routes, chunk sizes, projection and effective concurrency. Shape matching excludes literal IDs and predicate values. Recheck permissions on every dispatch. Measurements cannot confer access. Among eligible calibrated routes the [selector](../toolplan/routing.py) scores median milliseconds plus 0.05 ms per median attempt and 1 ms per 65,536 median returned bytes. These are provisional weights. Counts and bytes use median values rounded up.

**Inspection and drift.** `app.explain(plan)` reports routing mode and static eligibility without invoking callbacks. Inspect `result.decisions` for the chosen route, `reason`, `rejected`, `estimates_ms`, `estimated_bytes`, `estimated_attempts` and actual measurements. Bytes count compact binding results. `calls` counts chunks and `attempts` includes retries. Unknown estimates remain absent or null. `ReadPolicy(..., allowed_routes={"batch", "push"})` excludes scalar calls, including a one-row scalar batch tail. An empty eligible set fails before dispatch. A missing, expired, unscoped or mismatched profile falls back deterministically. If a profiled route fails, takes extra attempts, exceeds its byte estimate by over 10%, or exceeds both twice its estimated latency and that estimate plus 1 ms, that shape falls back on subsequent requests. Recalibrate offline or remove the selector to return to fixed routing. No automatic second route runs after a failure.

**Token use.** Send `result.value` when it answers the task. Profiles, authorization, decisions and host overrides stay off the model interface. See the [Phase 3 measurements](PHASE_3.md).

## CLI

`toolplan` and `python -m toolplan` use the same parser. These examples use the sample files at the checkout root. Replace the paths with your own documents after installation.

```sh
toolplan --version
toolplan schema plan
toolplan catalog inventory_get
toolplan call inventory_get --args '{"sku":5}'
toolplan validate examples/single.json --strict
toolplan explain examples/reuse.json --mode v3
toolplan run examples/single.json --trace
toolplan run examples/inventory.json --value-only
toolplan run examples/reuse.json --mode v3
toolplan run examples/inventory.json --mode mcp
toolplan run examples/inventory.json --mode mcp-plan
toolplan run examples/inventory.json --mode http
toolplan run examples/inventory.json --mode http-plan
```

The default native mode uses the demo bindings with no reuse policy. The v3 mode enables scoped reuse. Use `--database PATH` with `run --mode v3` for the existing SQLite example. Static inspection of that profile reads no database. MCP modes launch demo servers locally. Per-tool modes dispatch the primitives, while the two plan modes send one `execute_plan` call. Optional research subcommands now default to `runs/research` to avoid replacing the published v3 evidence.

To supply your own CLI registry, register importable functions from a trusted installed Python module. Here the package fixture stands in for your module.

```sh
toolplan register --read toolplan.fixtures:inventory_get --out inventory-tools.json
toolplan catalog --registry inventory-tools.json
toolplan validate examples/single.json --registry inventory-tools.json
toolplan run examples/single.json --registry inventory-tools.json --value-only
```

Repeat `--read` or `--write` to add functions. Register into a new file. Catalog, validate and explain use saved input schemas without importing registered modules. Execution imports the specified functions and checks their current schemas against the registry. Use only a trusted, host-selected registry. Importing a module can execute code. CLI registries apply to native mode and do not implicitly grant caching or bulk permissions.

## Version and error contract

Schema version and package version advance independently. New producers should emit the string `"version":"1"`. The default compatibility path accepts an omitted version. Use `Toolplan(allow_legacy=False)` or `--strict` to require it. Unknown versions and numeric `1` fail before dispatch. Existing v3 examples keep their unversioned CLI receipts. SDK receipts and explicitly versioned CLI receipts carry the version field.

| [Schema](../toolplan/schemas) | Contract |
|---|---|
| [plan](../toolplan/schemas/plan.json) | Canonical shape. The compiler additionally checks names, references, cycles, literal arguments and logical limits. Dynamic argument checks wait for the referenced values. |
| [binding](../toolplan/schemas/binding.json) | One catalog entry with tool name, read-only flag, input schema and optional bulk limit. |
| [explanation](../toolplan/schemas/explanation.json) | Dependency stages, read flags, reusable groups, references, logical counts and limits. A count of `null` means it depends on earlier output. |
| [result](../toolplan/schemas/result.json) | Selected value and logical operation counts. The CLI can add MCP or v3 metadata. `--value-only` intentionally emits only the value. |
| [trace](../toolplan/schemas/trace.json) | An array of decisions with the chosen route, logical positions, distinct dispatch inputs, chunks, estimates and elapsed milliseconds. A chunk may trigger multiple provider requests. |
| [error](../toolplan/schemas/error.json) | Stable `error.code` and diagnostic `error.message`. Catch `ToolplanError` in Python and inspect `.code` or `.to_dict()`. Preserve the cause locally for debugging. |

Use `schema("plan")` in Python or `toolplan schema plan` at the command line. `validate` returns version, validity and whether the input was legacy. `explain` reports the static schedule. Neither operation calls providers, evaluates pushdown callbacks or probes route speed. They cannot guarantee that dynamic results will match later arguments.

A failed command returns exit code 1 and a JSON error on stderr. Invalid command syntax uses argparse's usage output and exit code 2. CLI commands use the local registry and default limits. Use the Python host API for live principal checks and custom limits. Execution errors include `access_denied`, `invalid_output`, `deadline_exceeded`, `byte_limit`, `attempt_limit` and `outcome_unknown`. Uncertainty about a write takes precedence over the underlying error. Cancellation propagates to the caller. Ordered writes have no automatic rollback.
