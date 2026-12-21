"""The host owns the allowlist and marks only known pure reads as parallelizable."""

from collections import Counter
from typing import Any

from .bindings import mcp_bindings, native_bindings
from .fixtures import FUNCTIONS
from .runtime import Execution, Runtime

READS = {"inventory_get", "repo_search", "repo_read"}
ALLOWED = {fn.__name__ for fn in FUNCTIONS}


def native() -> Runtime:
    return Runtime(native_bindings(FUNCTIONS, reads=READS))


def remote(bridge) -> Runtime:
    return Runtime(mcp_bindings(bridge, allowed=ALLOWED, reads=READS))


def receipt(execution: Execution) -> dict:
    counts = Counter(name for wave in execution.waves for name, _, _ in wave)
    return {"value": execution.value, "operations": dict(counts)}


def plan_tool(runtime: Runtime):
    async def execute_plan(plan: dict[str, Any]) -> dict[str, Any]:
        """Run {steps:[{id,tool,args?,each?}],output:{source,where?,select?},concurrency?:1..32}.

        Use the listed primitive tool signatures. $id.field references a prior result.
        Map a read over an array or array reference in each with $item in args.
        Output source is a step ID. On arrays, optionally filter with where
        {field,op:lt|eq|contains,value} then select one field. Limit 64 steps and
        256 calls. Returns value and operation counts. Writes run in source order.
        """
        return receipt(await runtime.compile(plan).run())

    return execute_plan
