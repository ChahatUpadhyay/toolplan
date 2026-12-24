# Connect your own tools to Toolplan v3

For the new versioned interface, start with the [Python SDK and CLI](SDK.md). The lower-level examples here remain supported.

Start in the repository root with a Python 3.12 virtual environment activated. Run `python -m pip install -r requirements.txt`. The examples use an in-memory catalog and a local MCP server. They need no model credentials or downloaded datasets.

## Bind a typed Python read

Save this as `try_toolplan.py` at the repository root and run `python try_toolplan.py`.

```python
import asyncio

from toolplan.bindings import native_bindings, with_bulk
from toolplan.optimizer import Optimizer, ReadPolicy

catalog = {1: 120, 2: 250, 3: 175}
scope = "store-7/catalog-version-42"
plan = {
    "steps": [{
        "id": "prices", "tool": "lookup", "each": [3, 1, 3, 2, 1],
        "args": {"sku": "$item"},
    }],
    "output": {"source": "prices", "select": "cents"},
}


async def lookup(sku: int) -> dict[str, int]:
    return {"sku": sku, "cents": catalog[sku]}


async def lookup_many(args: list[dict]) -> list[dict]:
    ids = [a["sku"] for a in args]
    return [{"sku": sku, "cents": catalog[sku]} for sku in ids]


async def run_native():
    tools = native_bindings([lookup], reads={"lookup"})
    tools["lookup"] = with_bulk(tools["lookup"], lookup_many, limit=2)
    runtime = Optimizer(tools, policies={"lookup": ReadPolicy(scope)})
    result = await runtime.compile(plan).run()
    decision, = result.decisions
    assert (decision.logical, decision.dispatched, decision.calls) == (5, 3, 2)
    assert result.value == [175, 120, 175, 250, 120]
    print(decision.route, result.value)


asyncio.run(run_native())
```

Expected output is `batch [175, 120, 175, 250, 120]`. Five positions require three distinct reads. Toolplan sends SKUs 3 and 1 to the bulk binding and SKU 2 to the scalar binding, then restores the duplicates in order.

Replace `lookup` with a call to your API. Replace `lookup_many` with one batch request per chunk. If the provider returns unordered rows, index them by SKU and rebuild the list in the order of `args`. Raise on a missing row if the scalar tool would raise. Set `limit` to your provider's actual maximum. Without a bulk endpoint, omit `with_bulk` and expect three scalar calls here.

## Run the same plan over MCP

Append this block to the same file and rerun it. The local server exposes only the scalar tool.

```python
from toolplan.bindings import mcp_bindings
from toolplan.bridge import connect_http, loopback


async def run_remote(url: str):
    async with connect_http(url) as client:
        tools = mcp_bindings(client, allowed={"lookup"}, reads={"lookup"})
        runtime = Optimizer(tools, policies={"lookup": ReadPolicy(scope)})
        result = await runtime.compile(plan).run()
        assert result.value == [175, 120, 175, 250, 120]
        assert client.counts["tools/call"] == 3
        print("MCP", result.value)


async def run_local_server():
    async with loopback([lookup]) as url:
        await run_remote(url)


asyncio.run(run_local_server())
```

For an existing Streamable HTTP service with the same tool contract, replace the last line with `asyncio.run(run_remote(service_url))` using a trusted endpoint configured by the host. Adapt the tool name, arguments, and output fields to your catalog. Keep execution inside the connection context. The example client has no authentication setup and ignores environment proxies.

The host chooses `allowed` to limit callable tools and `reads` to identify operations safe to run concurrently. Only grant a `ReadPolicy` when repeated arguments return interchangeable results within a stable snapshot. Use separate runtimes for separate principals. The scope label does not enforce access control. Reuse ends at a write or the end of a run.

## Push work into a data source

To let a data source project or filter rows, supply `ReadPolicy(scope, push=push, supports=supports, limit=32)` with your own callbacks and actual batch cap.

- `supports(output)` is synchronous. Return `True` only when the provider can reproduce the precise filter and projection. For a provider that projects cents only, use `output.select == "cents" and output.where is None`.
- `push(args, output)` can be asynchronous. Return a list with one pair per supplied argument, in order. Use `(True, cents)` for a match and `(False, None)` for a filtered row. Preserve scalar error semantics for missing records.
- Pushdown requires an eligible terminal map. Unsupported expressions stay on ordinary reads. Routing is deterministic unless the host opts into [offline calibration and frozen profiles](SDK.md#offline-calibration-and-serving). Configure [authorization, deadlines, output checks and retry policy](SDK.md#bounded-execution) on the host. Transactions and recovery across process restarts remain provider and host responsibilities.

See the [SQLite provider](../toolplan/source.py) for a working implementation, [plan syntax and the MCP adapter](../MVP.md) for other transports, and [the optimizer guide](../V3.md) for routing and benchmarks.
