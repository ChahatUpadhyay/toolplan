"""V3 execution of v2's checked dependency graph. Only trusted bindings choose routes."""

import asyncio
import json
import math
from collections import Counter, defaultdict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass
from inspect import isawaitable, iscoroutinefunction
from time import perf_counter_ns

from .bindings import Binding
from .routing import RouteSelector
from .runtime import Output, Program, Runtime


@dataclass(frozen=True)
class ReadPolicy:
    """Host assertion that reads are interchangeable within this snapshot and scope.

    A push callback takes ordered argument dictionaries and an Output. It returns
    one (matched, projected_value) pair per input, including rejected positions.
    Never register alternatives with different permissions, freshness or error semantics.
    """

    scope: str
    push: Callable | None = None
    supports: Callable[[Output], bool] | None = None
    limit: int = 32
    alternatives: tuple[tuple[str, Binding], ...] = ()

    def __post_init__(self):
        if not isinstance(self.scope, str) or not self.scope.strip():
            raise ValueError("a scoped snapshot identity is required")
        if type(self.limit) is not int or self.limit < 1:
            raise ValueError("invalid pushdown limit")
        if (self.push is None) != (self.supports is None):
            raise ValueError("provide both push and supports")
        if self.push is not None and (not callable(self.push) or not callable(self.supports)
                                      or iscoroutinefunction(self.supports)):
            raise ValueError("provide a callable push and synchronous supports predicate")


@dataclass(frozen=True)
class Decision:
    tool: str
    route: str
    logical: int
    dispatched: int
    calls: int
    estimates_ms: dict[str, float]
    elapsed_ms: float


@dataclass(frozen=True)
class Result:
    value: object
    operations: dict[str, int]
    decisions: list[Decision]

    def to_dict(self, *, trace: bool = False) -> dict:
        """Return the versioned host receipt. Only serialize decisions on request."""
        receipt = {"version": "1", "value": self.value, "operations": dict(self.operations)}
        if trace:
            receipt["trace"] = [asdict(d) for d in self.decisions]
        return receipt


@dataclass(frozen=True)
class _Route:
    binding: Binding
    size: int
    kind: str


def _candidates(binding, policy, projection, args):
    count = len(args)
    routes = {"scalar": _Route(binding, 1, "scalar")}
    if policy:
        if binding.bulk and count >= 2:
            routes["batch"] = _Route(binding, binding.bulk_limit, "batch")
        if projection and policy.push and policy.supports(projection.model_copy(deep=True)) is True:
            routes["push"] = _Route(binding, policy.limit, "push")
        for name, alt in policy.alternatives:
            if any(not alt.validator.is_valid(arg) for arg in args):
                continue
            routes[name] = _Route(alt, 1, "scalar")
            if alt.bulk and count >= 2:
                routes[name + ".batch"] = _Route(alt, alt.bulk_limit, "batch")
    return routes


def _prior(route, n, concurrency):
    # Cold estimates are relative costs, updated with actual group wall times.
    waves = math.ceil(math.ceil(n / route.size) / concurrency)
    moved = min(n, route.size)
    if route.kind == "scalar":
        return waves * 1.0 + n * 0.06
    if route.kind == "push":
        return waves * (1.2 + moved * 0.002)
    return waves * (1.1 + moved * 0.025)


async def _invoke(route, chunk, policy, projection):
    if route.kind == "scalar" or (route.kind == "batch" and len(chunk) == 1):
        return [await route.binding.call(chunk[0])]
    if route.kind == "batch":
        return await route.binding.call_bulk(chunk)
    rows = policy.push(deepcopy(chunk), projection.model_copy(deep=True))
    if isawaitable(rows):
        rows = await rows
    if (not isinstance(rows, list) or len(rows) != len(chunk)
            or any(not isinstance(row, (list, tuple)) or len(row) != 2
                   or type(row[0]) is not bool or (not row[0] and row[1] is not None)
                   for row in rows)):
        raise ValueError("pushdown must account for every input position")
    return rows


async def _gather(calls):
    if len(calls) == 1:
        return [await calls[0]]
    async with asyncio.TaskGroup() as tg:
        tasks = [tg.create_task(call) for call in calls]
    return [t.result() for t in tasks]


@dataclass(frozen=True)
class OptimizedProgram:
    base: Program
    output: Output
    policies: dict[str, ReadPolicy]
    selector: RouteSelector

    async def run(self, *, force: str | None = None) -> Result:
        """Run once. The optional route override is for supervised read calibration."""
        if force is not None and any(not op.binding.read_only for stage in self.base.stages for op in stage):
            raise ValueError("route calibration cannot run writes")
        state, memo, decisions = {}, {}, []
        remaining = self.base.max_calls
        capacity = asyncio.Semaphore(self.base.concurrency)
        projected = False
        for i, stage in enumerate(self.base.stages):
            groups = defaultdict(list)
            for op in stage:
                calls = list(op.expand(state, remaining))
                remaining -= len(calls)
                if op.each:
                    state[op.id] = []
                if calls:
                    groups[op.binding.name].extend(calls)
            # V2 compiles each effect into its own barrier. Never reuse prior reads across it.
            if not stage[0].binding.read_only:
                memo.clear()
            terminal = i == len(self.base.stages) - 1
            work = [self._group(calls, memo, capacity, terminal, force) for calls in groups.values()]
            for pending, values, decision in await _gather(work):
                decisions.append(decision)
                pushed = decision.route == "push"
                projected |= pushed
                for (op, _), value in zip(pending, values, strict=True):
                    if pushed:
                        matched, field = value
                        if matched:
                            state[op.id].append(field)
                    elif op.each:
                        state[op.id].append(value)
                    else:
                        state[op.id] = value
        counts = Counter()
        for decision in decisions:
            counts[decision.tool] += decision.logical
        answer = state[self.output.source] if projected else self.base.finish(state)
        return Result(answer, dict(counts), decisions)

    async def _group(self, pending, memo, capacity, terminal, force):
        op = pending[0][0]
        binding = op.binding
        policy = self.policies.get(binding.name)
        # Deduplicate only fully validated arguments for deterministic, scoped reads.
        # Values live for one run and are never stored in the timing selector.
        positions, missing = [], {}
        for index, (_, args) in enumerate(pending):
            key = ((binding.name, policy.scope, json.dumps(args, sort_keys=True,
                    separators=(",", ":"), allow_nan=False)) if policy else (binding.name, index))
            positions.append(key)
            if not policy or key not in memo:
                missing.setdefault(key, args)
        n = len(missing)
        if not n:
            return pending, [deepcopy(memo[k]) for k in positions], Decision(
                binding.name, "reuse", len(pending), 0, 0, {}, 0)
        projection = None
        if (terminal and op.each and op.id == self.output.source and self.output.select is not None
                and all(other.id == op.id for other, _ in pending)
                and all(k in missing for k in positions)):
            projection = self.output
        args = list(missing.values())
        routes = _candidates(binding, policy, projection, args)
        estimates = {name: _prior(r, n, self.base.concurrency) for name, r in routes.items()}
        profile = (binding.name, policy.scope if policy else "", n.bit_length(), self.base.concurrency,
                   tuple((name, r.size) for name, r in routes.items()),
                   (projection.select, projection.where.field, projection.where.op,
                    type(projection.where.value).__name__) if projection and projection.where
                   else (projection.select if projection else None))
        if len(routes) > 1:
            estimates_ms = self.selector.predict(profile, estimates)
            choice = force or self.selector.choose(
                profile, estimates, calls={name: math.ceil(n / r.size) for name, r in routes.items()}
            )
        else:
            estimates_ms = {}
            choice = force if policy and force else "scalar"
        if choice not in routes:
            raise ValueError(f"route {choice!r} is ineligible for {binding.name}")
        route = routes[choice]

        async def dispatch(start):
            async with capacity:
                return await _invoke(route, args[start:start + route.size], policy, projection)

        before = perf_counter_ns()
        try:
            chunks = await _gather([dispatch(start) for start in range(0, n, route.size)])
        except Exception:
            if len(routes) > 1:
                self.selector.reject(profile, choice)
            raise
        elapsed = (perf_counter_ns() - before) / 1e6
        if len(routes) > 1:
            self.selector.observe(profile, choice, elapsed)
        returned = dict(zip(missing, (v for chunk in chunks for v in chunk), strict=True))
        if policy and route.kind != "push":
            memo.update(returned)
        values = [returned[k] if k in returned else memo[k] for k in positions]
        if policy and n < len(positions):
            values = [deepcopy(v) for v in values]
        decision = Decision(binding.name, choice, len(pending), n, len(chunks), estimates_ms, elapsed)
        return pending, values, decision


class Optimizer:
    """Compile using the unchanged v2 compiler, then schedule approved read rewrites."""

    def __init__(self, bindings: dict[str, Binding], *, policies: dict[str, ReadPolicy],
                 selector: RouteSelector | None = None, max_calls: int = 256):
        for name, policy in policies.items():
            if name not in bindings or not bindings[name].read_only or bindings[name].name != name:
                raise ValueError(f"{name}: optimization requires a registered read-only binding")
            labels = set()
            for label, alt in policy.alternatives:
                if (not label.isidentifier() or label in {"scalar", "batch", "push", "reuse"}
                        or label in labels or not alt.read_only or alt.name != name):
                    raise ValueError(f"{name}: invalid alternate read route")
                labels.add(label)
        if any(key != binding.name for key, binding in bindings.items()):
            raise ValueError("binding aliases are not supported")
        self._compiler = Runtime(bindings, max_calls=max_calls)
        self._policies = dict(policies)
        self.selector = selector or RouteSelector()

    def compile(self, document: dict) -> OptimizedProgram:
        return OptimizedProgram(self._compiler.compile(document), Output.model_validate(document["output"]),
                                self._policies, self.selector)
