"""V3 CLI profiles. All data sources are host-configured, never chosen by a plan."""

from dataclasses import asdict
from pathlib import Path

from .bindings import native_bindings, with_bulk
from .demo import READS
from .fixtures import FUNCTIONS
from .optimizer import Optimizer, ReadPolicy


async def _execute(optimizer, document, repeat):
    program = optimizer.compile(document)
    if repeat > 1 and any(not op.binding.read_only for stage in program.base.stages for op in stage):
        raise ValueError("--repeat requires a read-only plan")
    history = []
    for _ in range(repeat):
        result = await program.run()
        history.append([asdict(decision) for decision in result.decisions])
    return {"value": result.value, "operations": result.operations, "runs": history}


async def run_v3(document: dict, database: Path | None = None, repeat: int = 1):
    if not 1 <= repeat <= 100:
        raise ValueError("repeat must be between 1 and 100")
    if database is None:
        table = native_bindings(FUNCTIONS, reads=READS)
        policies = {name: ReadPolicy("demo") for name in READS}
        return await _execute(Optimizer(table, policies=policies), document, repeat)
    from .source import record_service, supports
    async with record_service(database) as service:
        table = native_bindings([service.fetch], reads={"fetch"})
        table["fetch"] = with_bulk(table["fetch"], service.batch, limit=service.batch_limit)
        policy = ReadPolicy("local-snapshot", service.push, supports, service.batch_limit)
        result = await _execute(Optimizer(table, policies={"fetch": policy}), document, repeat)
        result["provider_totals"] = {"requests": service.requests, "ids": service.rows,
                                     "response_bytes": service.response_bytes}
        return result
