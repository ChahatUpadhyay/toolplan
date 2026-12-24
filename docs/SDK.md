# Toolplan Python SDK and command line

**Package 4.0.0a1 · Plan format `"1"` · Python 3.12**

[Phase 1 checks](PHASE_1.md) · [Schemas](../toolplan/schemas) · [MCP integration](INTEGRATION.md) · [Architecture](../Architecture.md)

## Install

In a Python 3.12 virtual environment use one of these commands from this branch. No package index publication is implied.

| Command | Use |
|---|---|
| `python -m pip install .` | Native Python tools, static inspection and the CLI |
| `python -m pip install ".[mcp]"` | Also install the MCP SDK, stdio, HTTP and loopback examples |
| `python -m pip install ".[research]"` | Also install the tokenizer and DuckDB for local research |
| `python -m pip install ".[test]"` | Add pytest for checkout tests |

From another directory install the built wheel by path, for example `python -m pip install ./dist/toolplan_runtime-4.0.0a1-py3-none-any.whl`. Use the actual location of the file. Both the wheel and source distribution include schemas and examples. The ScaleLab harness, tests, published results and large datasets stay outside the runtime package.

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

**Keep model inputs small.** Use `app.catalog(["lookup"])` for the relevant input contract. Send only `result.value` when it fully answers the request. Keep `result.to_dict(trace=True)` for host diagnostics. A complete plan schema helps developers and validators but can outweigh the benefit of a short workflow. A model can only omit the schema if it already understands the chosen interface.

## Registration and trust

Use a separate `Toolplan` instance per principal, permission scope and binding table. The host controls registration. A plan cannot import Python modules or choose an MCP endpoint. Registered code runs with host privileges. The runtime does not sandbox it.

- `register(function, read_only=False, policy=None, bulk=None, bulk_limit=256)` derives an input schema from named, annotated parameters. Unmarked operations are ordered writes. A scoped `ReadPolicy` is required for reuse and bulk dispatch. Only opt in if repeated reads have identical permissions, freshness and error behavior.
- `bind(binding, policy=...)` accepts a host-created [Binding](../toolplan/bindings.py). A bulk callback receives argument dictionaries and must return one value per input, in order. Invalid lengths stop execution. The new high-level SDK disables exploratory probes. The existing lower-level optimizer and CLI v3 demo keep their historical routing behavior.
- `register_mcp(bridge, allowed={...}, reads={...}, policies={...})` binds a permitted subset of an already open session. It uses the discovered input schemas. The host opens, authenticates and closes the connection. The demo HTTP connector assumes a trusted endpoint.
- `catalog(names)` returns detached descriptions, one per unique name. Omit names to list the entire registered set. Registration rebuilds the compiler. Previously prepared programs retain their original bindings, so discard them when access changes.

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

A failed command returns exit code 1 and a JSON error on stderr. Invalid command syntax uses argparse's usage output and exit code 2. The host must handle authorization, timeouts, output validation and reconciliation. If a wrapped write reports `outcome_unknown`, check provider state before retrying. Cancellation propagates to the caller. Ordered writes have no automatic rollback.
