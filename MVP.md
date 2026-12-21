# Toolplan

See [Toolplan v3](V3.md) for automatic batching, scoped read reuse, SQL pushdown and route selection. The commands below also work with the original runtime.

Toolplan compiles a small JSON description into bound Python calls and a dependency schedule. Use the same plan against in-process functions, tools discovered through the official MCP Python SDK, or a server that exposes the whole runtime as one MCP tool.

[Live model test](results/LIVE.md) · [HTTP benchmark](results/HTTP.md) · [Stdio benchmark](results/REPORT.md) · [Exact replay inputs](results/transcripts.json) · [Design blueprint](BLUEPRINT.md)

## Quick start

Run from the project root in PowerShell. First follow the [installation guide](README.md#quick-start).

```powershell
.\.venv\Scripts\python.exe -m toolplan run examples/inventory.json
.\.venv\Scripts\python.exe -m toolplan run examples/inventory.json --mode mcp
.\.venv\Scripts\python.exe -m toolplan run examples/inventory.json --mode mcp-plan
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m toolplan bench --runs 200 --warmups 10 --out runs/local
.\.venv\Scripts\python.exe -m toolplan http-bench --runs 30 --warmups 3 --delay-ms 80 --relay-ms 5 --out runs/local
```

Each inventory command returns SKUs `[5, 9, 18]` and reports 24 underlying reads. The two MCP commands also report the SDK protocol version and request counts. Each CLI invocation starts a fresh session. The benchmark reuses one connection and reports setup separately.

For a fresh checkout use Python 3.12 and create a virtual environment with `python -m venv .venv`. Activate it, then run `python -m pip install -r requirements.txt`. On Linux or macOS use `.venv/bin/python` in place of the Windows interpreter above. The first benchmark or token test may download the public tokenizer vocabulary. These commands need no API credentials or model inference. Pass a different `--out` directory to preserve the supplied reports.

## What changes when the tools use HTTP?

[The HTTP benchmark](results/HTTP.md) runs 31 independent reads with eight allowed in flight. It uses a real MCP Streamable HTTP endpoint and a separate HTTP inventory endpoint on temporary loopback ports. Both run on one event loop. The inventory endpoint simulates service time per request. The MCP client adds a configurable wait per tool call. Neither wait represents a measured internet connection.

In the first four paths each SKU costs one GET. The two additional paths register a bulk binding and issue a single POST containing all 31 IDs. The server counts each ID, request and peak active request count. Every route verifies full coverage and the same ordered result. [The raw data](results/http.json) include elapsed times, setup traffic, replay counts and two fault checks.

For a different trusted HTTP MCP server use `async with connect_http(url) as session` from `toolplan.bridge` with the same `mcp_bindings` API shown below. This adapter uses no environment proxies or authentication setup. The built-in demo CLI uses local endpoints.

### Opt-in live inference

Run `python -m toolplan live --out runs/new-live` in the activated environment to repeat the [live comparison](results/LIVE.md). This command uses the signed-in [Codex CLI](https://developers.openai.com/codex/noninteractive/) for four real model generations and consumes normal account usage. It sends the synthetic inventory prompt, schemas and synthetic outputs to the model. The ordinary tests and both benchmark commands do not call the model.

The model gets one turn to request 31 explicit calls or one mapped plan. The host checks the requested SKUs, operation and projection before dispatching. The second turn sees the actual tool results and answers the question. Each generation runs in a fresh temporary directory in read-only mode. The experiment compares two instructed strategies on one task. It does not test whether a model independently chooses the right strategy. See [the prompts and CLI-reported usage](results/live.json).

In the recorded trial, model output dropped from 395 to 148 tokens. Total input plus output dropped from 23,641 to 23,020. Both paths included 17,664 cached input tokens. The CLI's fixed overhead makes these totals very different from the compact replay estimates. Treat the two elapsed times as individual observations.

## Choose an execution path

| CLI mode | Execution site | Boundary |
|---|---|---|
| `native` | Host | Python functions in the same process |
| `mcp` | Host compiler, server tools | One SDK call per primitive over a persistent stdio session |
| `mcp-plan` | Server compiler and server tools | One SDK call with the whole plan |

The benchmark adds `mcp_tools`, an independently written host using individual MCP calls without the compiler. Its client-side compiled counterpart is named `mcp_compiled` in the report. The adapter can use ordinary tool servers. The single-call option requires the server to support `execute_plan`. You can launch the included server with `python -m toolplan.server` from an MCP host using the project root as working directory.

## Write a plan

The [repository example](examples/repository.json) first finds matching source files, then maps a read over the paths, filters on their contents and returns paths alone.

```json
{
  "steps": [
    {"id": "hits", "tool": "repo_search", "args": {"term": "legacy_total"}},
    {"id": "files", "tool": "repo_read", "each": "$hits.paths", "args": {"path": "$item"}}
  ],
  "output": {
    "source": "files",
    "where": {"field": "content", "op": "contains", "value": "import legacy_total"},
    "select": "path"
  }
}
```

- Use a unique identifier for each step. A top-level argument like `$hits.paths` refers to an earlier result field. Additional dots traverse objects. Write `$$` for a literal leading dollar. Nested objects and lists are literal JSON.
- `each` accepts an array or a reference to one. Use `$item` or `$item.field` inside that mapped step. Read results preserve input order. Only host-designated read tools may be mapped or run concurrently.
- `output.source` names one step. Optional `where` accepts `lt`, `eq` or `contains`. Optional `select` extracts one field per remaining row. Omit both to return the whole result.
- The host sets a default limit of 256 calls. Plans allow 64 steps, 64 KiB of compact JSON and concurrency from 1 to 32, default 8. The runtime validates resolved inputs before a stage, cancels sibling reads on failure and never automatically retries writes.

The [inventory plan](examples/inventory.json) uses a literal map. The [checkout plan](examples/checkout.json) threads the cart identifier and revision through four ordered operations. Each checkout consumes its in-memory cart. No real order is placed.

## Bind your own tools

This complete example mixes one remote read with a local transformation. Save it in the project root and run it in the same Python environment.

```python
import asyncio
import sys
from toolplan.bindings import mcp_bindings, native_bindings
from toolplan.bridge import connect
from toolplan.runtime import Runtime

def shortage(units: int, target: int) -> int:
    return max(0, target - units)

async def main():
    async with connect(sys.executable, ["-m", "toolplan.server"]) as session:
        tools = mcp_bindings(session, allowed={"inventory_get"}, reads={"inventory_get"})
        tools.update(native_bindings([shortage], reads={"shortage"}))
        runtime = Runtime(tools)
        program = runtime.compile({
            "steps": [
                {"id": "stock", "tool": "inventory_get", "args": {"sku": 5}},
                {"id": "gap", "tool": "shortage", "args": {"units": "$stock.units", "target": 10}}
            ],
            "output": {"source": "gap"}
        })
        print((await program.run()).value)  # 6

asyncio.run(main())
```

To use another trusted stdio server, change the executable and arguments to `connect`, then allowlist the exact tool names you want from `session.tools`. Mark reads explicitly. Avoid duplicate names when merging binding tables. Native functions take named, annotated JSON-compatible arguments. Use async functions for I/O. Synchronous code runs directly on the event loop.

## What the compiler does

[Bindings](toolplan/bindings.py) derive argument schemas from Python annotations or the discovered server catalog. The [compiler](toolplan/runtime.py) resolves names, parses references into accessors, checks literal arguments, rejects cycles, and schedules independent reads in dependency order. It specializes constant argument sets, including literal maps. Every unmarked operation forms an ordering barrier. A bounded cache holds 32 programs per runtime and reuses no previous result. Dynamic inputs are checked at execution time.

The [adapter](toolplan/bridge.py) handles pagination, structured results, text fallback and tool errors. The [benchmark](toolplan/benchmark.py) checks final answers and primitive counts for every invocation. The [integration tests](tests/test_workflows.py) also compare full primitive arguments, ordering and outputs between the hand-written host, native and client-compiled paths, normalizing only unique cart identifiers.

## Bulk calls and failure recovery

`with_bulk(binding, fetch_many, limit=31)` from `toolplan.bindings` registers a host-approved replacement for a single mapped read stage. The callback takes a list of argument dictionaries and returns one ordered result per input. The logical call budget and trace still include every item. Empty maps, single items, maps over the provider limit and mixed stages retain ordinary scheduling. The provider must preserve permissions, ordering and error semantics, including duplicates. Raise on partial failure. See [the inventory implementation](toolplan/network.py).

`with_retries(binding, attempts=2, backoff_s=0.1)` from `toolplan.resilience` wraps an existing binding. Apply it after `with_bulk` to cover both scalar and bulk reads. It retries only read-only operations that raise `TimeoutError` or `TransientReadError`. For an eligible bulk retry the entire read batch is replayed. Attempts count separately from logical calls. The HTTP fixture explicitly maps a 503 to this error. Arbitrary MCP error text never triggers a retry.

A wrapped write that raises `TimeoutError` raises `OutcomeUnknown` to its caller and stops later steps. Verify the effect at the provider before continuing. This behavior was tested with a simulated lost acknowledgement and does not implement durable crash recovery.

## Limits

The general runtime accepts explicit plans. Live planning is restricted to the synthetic inventory test. The repeatable benchmarks use [replay](toolplan/tokens.py) of model-visible JSON constructed from real calls. Server startup, SDK requests, outputs and execution latency are measured directly. The repository fixture is four in-memory source files and the inventory is synthetic.

The runtime is for trusted tools. It has no sandbox, durable journal, per-user authorization, transaction rollback or resource isolation. Tool code and server executables run with local process permissions. Keep runtimes scoped to a session and rebuild them when permissions or schemas change. A later failed step cannot undo earlier effects.
