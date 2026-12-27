"""Schedule checked routes. Serving never dispatches a request to learn its cost."""

import asyncio
import json
import math
from collections import Counter, defaultdict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from inspect import iscoroutinefunction
from time import monotonic, perf_counter_ns

from .bindings import Binding, can_project, validate_projection
from .guards import Authorization, GroupMeter, Limits, Report, invoke
from .profiles import Selection
from .routing import RouteSelector
from .runtime import Output, Program, Runtime

_encode_key = json.JSONEncoder(sort_keys=True, allow_nan=False, separators=(",", ":")).encode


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
    correlate_push: Callable | None = None
    allowed_routes: frozenset[str] | None = None
    reuse: bool = True

    def __post_init__(self):
        if type(self.reuse) is not bool:
            raise ValueError("reuse must be boolean")
        if not isinstance(self.scope, str) or not self.scope.strip():
            raise ValueError("a scoped snapshot identity is required")
        if self.allowed_routes is not None:
            if not isinstance(self.allowed_routes, (set, frozenset)) or any(
                    not isinstance(label, str) or not label for label in self.allowed_routes):
                raise ValueError("allowed_routes must be a set of route names")
            object.__setattr__(self, "allowed_routes", frozenset(self.allowed_routes))
        if type(self.limit) is not int or self.limit < 1:
            raise ValueError("invalid pushdown limit")
        if (self.push is None) != (self.supports is None):
            raise ValueError("provide both push and supports")
        if self.correlate_push is not None and (
                self.push is None or not callable(self.correlate_push)
                or iscoroutinefunction(self.correlate_push)):
            raise ValueError("provide a synchronous push correlation predicate")
        if self.push is not None and (not callable(self.push) or not callable(self.supports)
                                      or iscoroutinefunction(self.supports)):
            raise ValueError("provide a callable push and synchronous supports predicate")


@dataclass(frozen=True)
class Decision:
    tool: str = field(repr=False)
    route: str = field(repr=False)
    logical: int
    dispatched: int
    calls: int
    estimates_ms: dict[str, float] = field(repr=False)
    elapsed_ms: float
    reason: str = "reuse"
    rejected: dict[str, str] = field(default_factory=dict, repr=False)
    estimated_attempts: int = 0
    estimated_bytes: int | None = None
    attempts: int = 0
    returned_bytes: int = 0
    drift: bool = False

    def redacted(self):
        names = {"scalar", "batch", "push", "reuse"}
        rejected = {k: v for k, v in self.rejected.items() if k in names}
        for i, value in enumerate(v for k, v in self.rejected.items() if k not in names):
            rejected[f"alternate_{i}"] = value
        return {"tool": "redacted", "route": self.route if self.route in names else "alternate",
                "logical": self.logical, "dispatched": self.dispatched, "calls": self.calls,
                "estimates_ms": {k: v for k, v in self.estimates_ms.items() if k in names},
                "elapsed_ms": self.elapsed_ms, "reason": self.reason, "rejected": rejected,
                "estimated_attempts": self.estimated_attempts, "estimated_bytes": self.estimated_bytes,
                "attempts": self.attempts, "returned_bytes": self.returned_bytes, "drift": self.drift}


@dataclass(frozen=True)
class Result:
    value: object = field(repr=False)
    operations: dict[str, int] = field(repr=False)
    decisions: list[Decision]
    report: Report | None = None

    def to_dict(self, *, trace: bool = False) -> dict:
        """Return the versioned host receipt. Only serialize decisions on request."""
        receipt = {"version": "1", "value": self.value, "operations": dict(self.operations)}
        if trace:
            receipt["trace"] = [d.redacted() for d in self.decisions]
            if self.report:
                receipt["report"] = self.report.to_dict()
        return receipt


@dataclass(frozen=True)
class _Route:
    binding: Binding
    size: int
    kind: str


def _candidates(binding, policy, projection, args):
    count = len(args)
    routes = {"scalar": _Route(binding, 1, "scalar")}
    rejected = {}
    if not policy:
        return routes, rejected

    def permitted(name):
        if policy.allowed_routes is None or name in policy.allowed_routes:
            return True
        rejected[name] = "permission"
        return False

    def batch(name, tool, scalar):
        if tool.bulk and permitted(name):
            if count == 1:
                rejected[name] = "singleton"
            elif count % tool.bulk_limit == 1 and scalar not in routes:
                rejected[name] = "scalar_tail_denied"
            else:
                routes[name] = _Route(tool, tool.bulk_limit, "batch")

    if not permitted("scalar"):
        del routes["scalar"]
    batch("batch", binding, "scalar")
    if policy.push and permitted("push"):
        if not projection:
            rejected["push"] = "requires_terminal_projection"
        elif not can_project(binding, projection.select) or (
                projection.where and not can_project(binding, projection.where.field)):
            rejected["push"] = "output_contract"
        elif binding.correlate is not None and policy.correlate_push is None:
            rejected["push"] = "missing_correlation"
        elif policy.supports(projection.model_copy(deep=True)) is not True:
            rejected["push"] = "unsupported_projection"
        else:
            routes["push"] = _Route(binding, policy.limit, "push")
    for name, alt in policy.alternatives:
        if any(not alt.validator.is_valid(arg) for arg in args):
            rejected[name] = "input_contract"
            if alt.bulk:
                rejected[name + ".batch"] = "input_contract"
            continue
        if permitted(name):
            routes[name] = _Route(alt, 1, "scalar")
        batch(name + ".batch", alt, name)
    return routes, rejected


def _prior(route, n, concurrency):
    # Cold estimates are relative costs, updated with actual group wall times.
    waves = math.ceil(math.ceil(n / route.size) / concurrency)
    moved = min(n, route.size)
    if route.kind == "scalar":
        return waves * 1.0 + n * 0.06
    if route.kind == "push":
        return waves * (1.2 + moved * 0.002)
    return waves * (1.1 + moved * 0.025)


async def _invoke(route, chunk, policy, projection, run, primary):
    if route.kind == "scalar" or (route.kind == "batch" and len(chunk) == 1):
        rows = [await route.binding.call(chunk[0], run=run)]
    elif route.kind == "batch":
        rows = await route.binding.call_bulk(chunk, run=run)
    else:
        rows = await invoke(policy.push, deepcopy(chunk), projection.model_copy(deep=True),
                            run=run, name=primary.name, rows=chunk)
        validate_projection(primary, chunk, rows, projection, policy)
    if route.binding is not primary:
        primary.validate_batch(chunk, rows)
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

    async def run(self, *, force: str | None = None, _capture=None, _scope_check=None) -> Result:
        """A host override is read-only and cannot bypass normal route eligibility."""
        self.selector.preflight(self.base, force)
        run = self.base.new_run()
        run.capture = _capture
        run.scope_check = _scope_check
        async with run.bound():
            result = await self._execute(force, run)
        if run.calibration:
            self.selector.record(run.calibration)
        return result

    async def _execute(self, force, run):
        state, memo, decisions = {}, {}, []
        remaining = self.base.max_calls
        capacity = asyncio.Semaphore(self.base.concurrency)
        projected = False
        for i, stage in enumerate(self.base.stages):
            groups = defaultdict(list)
            for op in stage:
                calls = run.expand(op, state, remaining)
                remaining -= len(calls)
                if op.each:
                    state[op.id] = []
                if calls:
                    groups[op.binding.name].extend(calls)
            # V2 compiles each effect into its own barrier. Never reuse prior reads across it.
            if not stage[0].binding.read_only:
                memo.clear()
            terminal = i == len(self.base.stages) - 1
            work = [self._group(calls, memo, capacity, terminal, force,
                                run if len(groups) == 1 else GroupMeter(run))
                    for calls in groups.values()]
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
        return Result(answer, dict(counts), decisions, run.finish(answer))

    async def _group(self, pending, memo, capacity, terminal, force, run):
        # A group is accepted atomically, including all its mapped positions.
        indices = {op.index for op, _ in pending}
        for index in indices:
            run.outcomes[index] = "failed"
        result = await self._dispatch_group(pending, memo, capacity, terminal, force, run)
        for index in indices:
            run.outcomes[index] = "completed"
        return result

    async def _dispatch_group(self, pending, memo, capacity, terminal, force, run):
        op = pending[0][0]
        binding = op.binding
        policy = self.policies.get(binding.name)
        reuse = policy is not None and policy.reuse
        # Deduplicate only fully validated arguments for deterministic, scoped reads.
        # Values live for one run and are never stored in the timing selector.
        positions, missing = [], {}
        for index, (_, args) in enumerate(pending):
            key = ((binding.name, policy.scope, _encode_key(args)) if reuse else (binding.name, index))
            positions.append(key)
            if not reuse or key not in memo:
                missing.setdefault(key, args)
        n = len(missing)
        if not n:
            return pending, run.copies([memo[k] for k in positions]), Decision(
                binding.name, "reuse", len(pending), 0, 0, {}, 0)
        projection = None
        if (terminal and op.each and op.id == self.output.source and self.output.select is not None
                and all(other.id == op.id for other, _ in pending)
                and all(k in missing for k in positions)):
            projection = self.output
        args = list(missing.values())
        routes, rejected = _candidates(binding, policy, projection, args)
        calls = {name: math.ceil(n / route.size) for name, route in routes.items()}
        shape = None
        if self.selector.mode in {"calibration", "serving", "research"}:
            # Shape excludes values and step identifiers. Match exact cardinalities,
            # dependencies, projection, available providers and effective concurrency.
            where = self.output.where
            shape = (binding.name, policy.scope if policy else None,
                     len(pending), n, self.base.concurrency, terminal,
                     tuple((name, route.size) for name, route in routes.items()),
                     tuple(tuple((step.binding.name, bool(step.each), sorted(step.args))
                                 for step in stage) for stage in self.base.stages),
                     self.output.select, bool(projection),
                     (where.field, where.op, type(where.value).__name__) if where else None,
                     tuple((k, type(v).__name__) for k, v in sorted(args[0].items())))
        selected = self.selector.select(run.run if isinstance(run, GroupMeter) else run,
                                        shape, calls, rejected, force, singleton=n == 1)
        research = self.selector.mode == "research" and len(routes) > 1
        if research:
            auth = run.auth
            identity = (auth.principal, auth.resource, auth.snapshot) if auth else None
            profile = (identity, _encode_key(shape))
            priors = {name: _prior(r, n, self.base.concurrency)
                      for name, r in routes.items() if name not in rejected}
            choice = force or self.selector.choose(profile, priors, calls=calls)
            selected = Selection(choice, "research", rejected, self.selector.predict(profile, priors))
        choice = selected.route
        route = routes[choice]

        async def dispatch(start):
            async with capacity:
                return await _invoke(route, args[start:start + route.size], policy, projection,
                                     run, binding)

        start_bytes, start_attempts = run.returned_bytes, run.attempts
        before = perf_counter_ns()
        try:
            if n <= route.size and not isinstance(run, GroupMeter):
                # No sibling group or second chunk can compete for capacity.
                chunks = [await _invoke(route, args, policy, projection, run, binding)]
            else:
                chunks = await _gather([dispatch(start) for start in range(0, n, route.size)])
        except asyncio.CancelledError:
            if monotonic() >= run.deadline:
                self.selector.failed(selected)
            raise
        except Exception:
            if research:
                self.selector.reject(profile, choice)
            self.selector.failed(selected)
            raise
        elapsed = (perf_counter_ns() - before) / 1e6
        size = run.returned_bytes - start_bytes
        attempts = run.attempts - start_attempts
        if research:
            self.selector.observe(profile, choice, elapsed)
        if selected.reason == "calibration":
            run.calibration.append((selected.key, choice, elapsed, size, attempts))
        drift = self.selector.feedback(selected, elapsed, size, attempts)
        returned = dict(zip(missing, (v for chunk in chunks for v in chunk), strict=True))
        if reuse and route.kind != "push":
            memo.update(returned)
        values = [returned[k] if k in returned else memo[k] for k in positions]
        if reuse and n < len(positions):
            values = run.copies(values)
        cost = selected.cost
        decision = Decision(binding.name, choice, len(pending), n, len(chunks),
                            selected.estimates_ms, elapsed,
                            selected.reason if binding.read_only else "write", rejected,
                            cost.attempts if cost else calls[choice],
                            cost.returned_bytes if cost else None, attempts, size, drift)
        return pending, values, decision


class Optimizer:
    """Compile using the unchanged v2 compiler, then schedule approved read rewrites."""

    def __init__(self, bindings: dict[str, Binding], *, policies: dict[str, ReadPolicy],
                 selector: RouteSelector | None = None, max_calls: int = 256,
                 authorization: Authorization | None = None, limits: Limits = Limits()):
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
        self._compiler = Runtime(bindings, max_calls=max_calls,
                                 authorization=authorization, limits=limits)
        self._policies = dict(policies)
        self.selector = selector or RouteSelector()

    def compile(self, document: dict) -> OptimizedProgram:
        return OptimizedProgram(self._compiler.compile(document), Output.model_validate(document["output"]),
                                self._policies, self.selector)
