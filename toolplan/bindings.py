"""Resolve native callables or discovered MCP tools to the same checked ABI."""

from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import partial
from inspect import Parameter, iscoroutine, iscoroutinefunction, signature
import operator
from typing import get_type_hints

from jsonschema import Draft202012Validator
from pydantic import ConfigDict, TypeAdapter, create_model
from referencing import Registry

from .guards import invoke


class InvalidOutput(ValueError):
    """A provider result did not satisfy the host's output contract."""


def _simple_parameter(schema):
    """Specialize only an exact one-field primitive signature. All else uses JSON Schema."""
    if not isinstance(schema, dict) or schema.keys() - {
            "title", "type", "required", "properties", "additionalProperties"}:
        return None
    properties = schema.get("properties", {})
    if (schema.get("type") != "object" or schema.get("additionalProperties") is not False
            or len(properties) != 1 or schema.get("required") != list(properties)):
        return None
    name, spec = next(iter(properties.items()))
    if not isinstance(spec, dict) or spec.keys() - {"title", "type"}:
        return None
    kind = spec.get("type")
    if isinstance(kind, str) and kind in ("integer", "boolean", "string"):
        return name, {"integer": int, "boolean": bool, "string": str}[kind]
    return None


def _check_position(check, *fields):
    # Even a buggy host assertion must not corrupt a cached result or plan.
    try:
        ok = check(*deepcopy(fields))
    except Exception as exc:
        raise InvalidOutput("row correlation failed") from exc
    if ok is not True:
        if iscoroutine(ok):
            ok.close()
        raise InvalidOutput("result does not match input position")


@dataclass(frozen=True)
class Binding:
    name: str
    invoke: Callable[[dict], object]
    validator: Draft202012Validator
    read_only: bool
    bulk: Callable[[list[dict]], object] | None = None
    bulk_limit: int = 256
    output_validator: Draft202012Validator | None = None
    correlate: Callable[[dict, object], bool] | None = None
    _native_output: TypeAdapter | None = None
    retry: Callable | None = None
    _simple: tuple | None = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "_simple", _simple_parameter(self.validator.schema))
        if self.correlate is not None and (
                not callable(self.correlate) or iscoroutinefunction(self.correlate)):
            raise ValueError("correlate must be a synchronous predicate")

    def validate(self, args: dict) -> None:
        if self._simple and type(args) is dict and len(args) == 1:
            name, kind = self._simple
            if type(args.get(name)) is kind:
                return
        error = next(self.validator.iter_errors(args), None)
        if error is not None:
            raise ValueError(f"{self.name} {error.json_path}: {error.message}")

    def validate_output(self, value, args: dict | None = None) -> None:
        """Check the original value. Never substitute a coerced result."""
        try:
            if self._native_output is not None:
                self._native_output.validate_python(value, strict=True)
            elif self.output_validator is not None:
                self.output_validator.validate(value)
        except Exception as exc:
            raise InvalidOutput("provider result violates its output schema") from exc
        if self.correlate is not None and args is not None:
            _check_position(self.correlate, args, value)

    def validate_batch(self, args: list[dict], values) -> None:
        if not isinstance(values, list) or len(values) != len(args):
            raise InvalidOutput(f"expected a list of {len(args)} bulk results")
        for arg, value in zip(args, values, strict=True):
            self.validate_output(value, arg)

    async def call(self, args: dict, *, run=None):
        if self.retry is not None:
            return await self.retry(self, args, False, run)
        value = await invoke(self.invoke, args, run=run, name=self.name, rows=(args,))
        self.validate_output(value, args)
        return value

    async def call_bulk(self, args: list[dict], *, run=None) -> list:
        """Invoke one full map of validated arguments, preserving trace inputs."""
        if not self.read_only or self.bulk is None:
            raise ValueError(f"{self.name}: no read-only bulk binding")
        if self.retry is not None:
            return await self.retry(self, args, True, run)
        values = await invoke(self.bulk, [deepcopy(arg) for arg in args],
                              run=run, name=self.name, rows=args)
        self.validate_batch(args, values)
        return values


def with_output_schema(binding: Binding, schema: dict) -> Binding:
    """Use an explicit JSON Schema as the wire contract in place of a return hint."""
    if not isinstance(schema, dict):
        raise ValueError("expected an output schema object")
    schema = deepcopy(schema)
    Draft202012Validator.check_schema(schema)
    return replace(binding, output_validator=Draft202012Validator(schema, registry=Registry()),
                   _native_output=None)


def _field_schema(binding, field):
    """Only project direct object fields with independently checkable schemas."""
    if binding.output_validator is None:
        return True
    schema = binding.output_validator.schema
    if (not isinstance(schema, dict) or schema.get("type", "object") != "object"
            or any(k in schema for k in ("$ref", "$dynamicRef", "allOf", "anyOf", "oneOf",
                                         "not", "if", "dependentSchemas", "patternProperties",
                                         "unevaluatedProperties", "enum", "const"))):
        return False
    return schema.get("properties", {}).get(field, schema.get("additionalProperties", True))


def can_project(binding: Binding, field: str) -> bool:
    return _field_schema(binding, field) is not False


def validate_projection(binding: Binding, args, rows, projection, policy) -> None:
    """Validate a complete ordered vector including explicit filter misses."""
    if not isinstance(rows, list) or len(rows) != len(args):
        raise InvalidOutput("pushdown must account for every input position")
    field = _field_schema(binding, projection.select)
    check = policy.correlate_push
    if field is False or (binding.correlate is not None and check is None):
        raise InvalidOutput("projection cannot satisfy the binding contract")
    validator = binding.output_validator.evolve(schema=field) if field is not True else None
    where = projection.where
    compare = None
    if where is not None and where.field == projection.select:
        compare = {"lt": operator.lt, "eq": operator.eq, "contains": operator.contains}[where.op]
    for arg, row in zip(args, rows, strict=True):
        if (not isinstance(row, (list, tuple)) or len(row) != 2 or type(row[0]) is not bool
                or (not row[0] and (row[1] is not None or projection.where is None))):
            raise InvalidOutput("pushdown must account for every input position")
        if row[0]:
            try:
                if validator is not None:
                    validator.validate(row[1])
                if compare is not None and not compare(row[1], where.value):
                    raise ValueError("unexpected filter match")
            except Exception as exc:
                raise InvalidOutput("projected field violates its output contract") from exc
        if check is not None:
            _check_position(check, arg, row, projection)


def with_bulk(binding: Binding, bulk: Callable, *, limit: int = 256) -> Binding:
    """Opt a read into one provider call for an isolated map of 2..limit items.

    The sync or async callable receives a list of validated argument dictionaries.
    Return a list of JSON results in input order, one per item including duplicates.
    Raise on any failed item. An error or length mismatch aborts the stage without
    replaying scalar calls. Other stages retain the original scalar binding.
    """
    if not binding.read_only:
        raise ValueError("bulk requires a read-only binding")
    if not callable(bulk):
        raise TypeError("bulk must be callable")
    if type(limit) is not int or limit < 2:
        raise ValueError("bulk limit must be an integer of at least 2")
    return replace(binding, bulk=bulk, bulk_limit=limit)


def _bind(name: str, invoke: Callable, schema: dict, reads: set[str]) -> Binding:
    schema = deepcopy(schema)
    Draft202012Validator.check_schema(schema)
    # Never fetch remote schema references on behalf of a tool definition.
    return Binding(name, invoke, Draft202012Validator(schema, registry=Registry()), name in reads)


def _invoke_native(fn, args):
    # A mutating callable must not change a cached plan, earlier result or trace.
    if any(isinstance(value, (dict, list)) for value in args.values()):
        args = deepcopy(args)
    return fn(**args)


async def _invoke_async_native(fn, args):
    return await _invoke_native(fn, args)


def native_bindings(functions: Iterable[Callable], *, reads: set[str]) -> dict[str, Binding]:
    """Only the supplied functions are callable. Unmarked functions are effectful."""
    table = {}
    for fn in functions:
        name = fn.__name__
        if name in table:
            raise ValueError(f"duplicate native binding: {name}")
        fields = {}
        hints = get_type_hints(fn, include_extras=True)
        for key, arg in signature(fn).parameters.items():
            if arg.kind not in (Parameter.KEYWORD_ONLY, Parameter.POSITIONAL_OR_KEYWORD):
                raise TypeError(f"{name}: expected named parameters")
            if key not in hints:
                raise TypeError(f"{name}: missing annotation for {key}")
            fields[key] = (hints[key], ... if arg.default is Parameter.empty else arg.default)
        model = create_model(name, __config__=ConfigDict(extra="forbid"), **fields)
        invoke = _invoke_async_native if iscoroutinefunction(fn) else _invoke_native
        binding = _bind(name, partial(invoke, fn), model.model_json_schema(), reads)
        if "return" in hints:
            adapter = TypeAdapter(hints["return"])
            validator = Draft202012Validator(adapter.json_schema(), registry=Registry())
            binding = replace(binding, _native_output=adapter, output_validator=validator)
        table[name] = binding
    return table


def mcp_bindings(bridge, *, allowed: set[str], reads: set[str]) -> dict[str, Binding]:
    """Bind a host-selected subset of a live MCP catalog to its SDK session."""
    missing = allowed - bridge.tools.keys()
    if missing:
        raise ValueError(f"server is missing tools: {sorted(missing)}")
    table = {}
    for name in sorted(allowed):
        tool = bridge.tools[name]
        binding = _bind(name, partial(bridge.call, name), tool["inputSchema"], reads)
        if tool.get("outputSchema") is not None:
            binding = with_output_schema(binding, tool["outputSchema"])
        table[name] = binding
    return table
