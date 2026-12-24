"""A small, closed plan language. Compilation never runs user-provided code."""

import asyncio
import json
import operator
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import lru_cache
from graphlib import TopologicalSorter
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .bindings import Binding
from .guards import Authorization, Denied, Limits, Report, Run, copy_args


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Step(_Strict):
    id: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    each: list[Any] | str | None = None


class Predicate(_Strict):
    field: str
    op: Literal["lt", "eq", "contains"]
    value: Any


class Output(_Strict):
    source: str
    where: Predicate | None = None
    select: str | None = None


class Plan(_Strict):
    # Unversioned v3 inputs retain their original wire shape and cache key.
    version: Literal["1"] = "1"
    steps: list[Step] = Field(min_length=1, max_length=64)
    output: Output
    concurrency: int = Field(default=8, ge=1, le=32)

    @model_validator(mode="after")
    def check_names(self):
        ids = {s.id for s in self.steps}
        if len(ids) != len(self.steps) or "item" in ids:
            raise ValueError("step IDs must be unique and cannot be 'item'")
        if self.output.source not in ids:
            raise ValueError("unknown output source")
        return self


def _expression(value, dependencies: set[str], *, mapped: bool) -> Callable:
    """Lower a top-level argument to a constant or a pre-parsed path lookup."""
    if not isinstance(value, str) or not value.startswith("$") or value.startswith("$$"):
        if isinstance(value, str) and value.startswith("$$"):
            value = value[1:]
        return lambda state, item: value
    if not re.fullmatch(r"\$[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", value):
        raise ValueError(f"invalid reference: {value}")
    root, *path = value[1:].split(".")
    if root == "item":
        if not mapped:
            raise ValueError("$item requires each")
    else:
        dependencies.add(root)

    def lookup(state, item):
        result = item if root == "item" else state[root]
        for field in path:
            if not isinstance(result, dict) or field not in result:
                raise ValueError(f"missing field in {value}")
            result = result[field]
        return result

    return lookup


@dataclass(frozen=True)
class _Op:
    id: str
    index: int
    binding: Binding
    args: dict[str, Callable]
    each: Callable | None
    constants: tuple[dict, ...] | None = None

    def expand(self, state, remaining):
        if self.constants is not None:
            if len(self.constants) > remaining:
                raise ValueError(f"{self.id}: call budget exceeded")
            for args in self.constants:
                yield self, copy_args(args)
            return
        items = self.each(state, None) if self.each else [None]
        if not isinstance(items, list):
            raise ValueError(f"{self.id}: each must resolve to an array")
        if len(items) > remaining:
            raise ValueError(f"{self.id}: call budget exceeded")
        for item in items:
            args = {key: get(state, item) for key, get in self.args.items()}
            self.binding.validate(args)
            yield self, args


def _projection(out: Output):
    condition = out.where
    compare = {"lt": operator.lt, "eq": operator.eq, "contains": operator.contains}
    predicate = compare[condition.op] if condition else None

    def finish(state):
        raw = state[out.source]
        if condition is None and out.select is None:
            return raw
        if not isinstance(raw, list):
            raise ValueError("where and select require an array")
        values = []
        for row in raw:
            if condition and not predicate(row[condition.field], condition.value):
                continue
            values.append(row[out.select] if out.select is not None else row)
        return values

    return finish


@dataclass(frozen=True)
class Execution:
    value: Any = field(repr=False)
    waves: list[list[tuple[str, dict, Any]]] = field(repr=False)
    report: Report | None = None


@dataclass(frozen=True)
class Program:
    stages: tuple[tuple[_Op, ...], ...]
    finish: Callable
    concurrency: int
    max_calls: int
    authorization: Authorization | None
    limits: Limits
    count: int
    writes: tuple[int, ...]

    def new_run(self):
        return Run(self.limits, self.authorization, self.count, self.writes)

    async def run(self) -> Execution:
        run = self.new_run()
        async with run.bound():
            return await self._execute(run)

    async def _execute(self, run) -> Execution:
        state, waves = {}, []
        remaining = self.max_calls
        for stage in self.stages:
            pending = []
            for op in stage:
                expanded = run.expand(op, state, remaining)
                remaining -= len(expanded)
                pending.extend(expanded)
                if op.each:
                    state[op.id] = []
            # An eligible map uses one physical call, even if its logical item
            # count exceeds the concurrency limit. Never split it into batches.
            binding = stage[0].binding
            use_bulk = (
                len(stage) == 1 and stage[0].each is not None
                and binding.bulk is not None and 2 <= len(pending) <= binding.bulk_limit
            )
            width = len(pending) if use_bulk else self.concurrency
            for start in range(0, len(pending), width):
                chunk = pending[start:start + width]
                for op, _ in chunk:
                    run.outcomes[op.index] = "failed"
                if use_bulk:
                    values = await binding.call_bulk([args for _, args in chunk], run=run)
                elif len(chunk) == 1:
                    op, args = chunk[0]
                    values = [await op.binding.call(args, run=run)]
                else:
                    # All parallel calls are declared reads. Cancel siblings on failure.
                    async with asyncio.TaskGroup() as tg:
                        tasks = [tg.create_task(op.binding.call(args, run=run)) for op, args in chunk]
                    values = [t.result() for t in tasks]
                wave = []
                for (op, args), value in zip(chunk, values, strict=True):
                    if op.each:
                        state[op.id].append(value)
                    else:
                        state[op.id] = value
                        run.outcomes[op.index] = "completed"
                    wave.append((op.binding.name, args, value))
                waves.append(wave)
            for op in stage:
                run.outcomes[op.index] = "completed"
        answer = self.finish(state)
        return Execution(answer, waves, run.finish(answer))


class Runtime:
    """A bounded compilation cache tied to one binding table and one principal."""

    def __init__(self, bindings: dict[str, Binding], *, max_calls: int = 256,
                 authorization: Authorization | None = None, limits: Limits = Limits()):
        if not isinstance(limits, Limits) or (
                authorization is not None and not isinstance(authorization, Authorization)):
            raise TypeError("Expected host Authorization and Limits")
        if any(key != binding.name for key, binding in bindings.items()):
            raise ValueError("binding aliases are not supported")
        self._auth = authorization
        self._limits = limits
        if max_calls < 1:
            raise ValueError("max_calls must be positive")
        self._bindings = dict(bindings)
        self._max_calls = max_calls
        self._cached = lru_cache(maxsize=32)(self._compile)

    def compile(self, document: dict) -> Program:
        text = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if len(text.encode("utf-8")) > 65536:
            raise ValueError("plan exceeds 64 KiB")
        return self._cached(text)

    def _compile(self, text: str) -> Program:
        plan = Plan.model_validate_json(text)
        ops, graph = {}, {}
        barrier = None
        minimum_calls = 0
        for step in plan.steps:
            if self._auth is not None and step.tool not in self._auth.allowed_tools:
                raise Denied("Access denied")
            tool = self._bindings.get(step.tool)
            if tool is None:
                raise ValueError(f"unavailable tool: {step.tool}")
            deps = set()
            if barrier:
                deps.add(barrier)
            if not tool.read_only:
                if step.each is not None:
                    raise ValueError("each is restricted to read-only tools")
                # Effectful steps preserve source order and cannot overlap any other call.
                deps.update(ops)
                barrier = step.id
            if isinstance(step.each, str) and (
                not step.each.startswith("$") or step.each.startswith("$$")
            ):
                raise ValueError("each requires an array or reference")
            each = None if step.each is None else _expression(step.each, deps, mapped=False)
            args = {key: _expression(v, deps, mapped=each is not None)
                    for key, v in step.args.items()}
            op = _Op(step.id, len(ops), tool, args, each)
            schema = tool.validator.schema
            missing = set(schema.get("required", [])) - args.keys()
            if missing:
                raise ValueError(f"{step.tool}: missing arguments {sorted(missing)}")
            if schema.get("additionalProperties") is False and not schema.get("patternProperties"):
                extra = args.keys() - schema.get("properties", {}).keys()
                if extra:
                    raise ValueError(f"{step.tool}: unknown arguments {sorted(extra)}")
            # Check independently known values before the first effect, even for
            # a later step that also contains references to dynamic results.
            for key, value in step.args.items():
                if isinstance(value, str) and value.startswith("$") and not value.startswith("$$"):
                    continue
                field = schema.get("properties", {}).get(key)
                if field is not None:
                    checked = tool.validator.evolve(schema=field)
                    if not checked.is_valid(args[key]({}, None)):
                        raise ValueError(f"{step.tool}: invalid literal for {key}")
            minimum_calls += (len(step.each) if isinstance(step.each, list)
                              else int(step.each is None))
            if minimum_calls > self._max_calls:
                raise ValueError("call budget exceeded")
            if not deps:
                # Validate and specialize whole constant argument sets once, including
                # literal maps. Cache the call sites, never the tools' return values.
                constants = tuple(args for _, args in op.expand({}, self._max_calls))
                op = replace(op, constants=constants)
            ops[step.id], graph[step.id] = op, deps
        unknown = set().union(*graph.values()) - ops.keys()
        if unknown:
            raise ValueError(f"unknown references: {sorted(unknown)}")
        ordering = TopologicalSorter(graph)
        ordering.prepare()  # Reject cycles before any invocation.
        stages = []
        while ordering.is_active():
            ready = ordering.get_ready()
            stages.append(tuple(ops[key] for key in ready))
            ordering.done(*ready)
        writes = tuple(op.index for op in ops.values() if not op.binding.read_only)
        return Program(tuple(stages), _projection(plan.output),
                       min(plan.concurrency, self._limits.max_concurrency), self._max_calls,
                       self._auth, self._limits, len(ops), writes)
