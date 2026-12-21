"""Resolve native callables or discovered MCP tools to the same checked ABI."""

from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial
from inspect import Parameter, isawaitable, signature
from typing import get_type_hints

from jsonschema import Draft202012Validator
from pydantic import ConfigDict, create_model
from referencing import Registry


@dataclass(frozen=True)
class Binding:
    name: str
    invoke: Callable[[dict], object]
    validator: Draft202012Validator
    read_only: bool
    bulk: Callable[[list[dict]], object] | None = None
    bulk_limit: int = 256

    def validate(self, args: dict) -> None:
        error = next(self.validator.iter_errors(args), None)
        if error is not None:
            raise ValueError(f"{self.name} {error.json_path}: {error.message}")

    async def call(self, args: dict):
        value = self.invoke(args)
        return await value if isawaitable(value) else value

    async def call_bulk(self, args: list[dict]) -> list:
        """Invoke one full map of validated arguments, preserving trace inputs."""
        if not self.read_only or self.bulk is None:
            raise ValueError(f"{self.name}: no read-only bulk binding")
        values = self.bulk([deepcopy(arg) for arg in args])
        if isawaitable(values):
            values = await values
        if not isinstance(values, list) or len(values) != len(args):
            raise ValueError(f"{self.name}: expected a list of {len(args)} bulk results")
        return values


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
    Draft202012Validator.check_schema(schema)
    # Never fetch remote schema references on behalf of a tool definition.
    return Binding(name, invoke, Draft202012Validator(schema, registry=Registry()), name in reads)


def _invoke_native(fn, args):
    # A mutating callable must not change a cached plan, earlier result or trace.
    if any(isinstance(value, (dict, list)) for value in args.values()):
        args = deepcopy(args)
    return fn(**args)


def native_bindings(functions: Iterable[Callable], *, reads: set[str]) -> dict[str, Binding]:
    """Only the supplied functions are callable. Unmarked functions are effectful."""
    table = {}
    for fn in functions:
        name = fn.__name__
        if name in table:
            raise ValueError(f"duplicate native binding: {name}")
        fields = {}
        hints = get_type_hints(fn)
        for key, arg in signature(fn).parameters.items():
            if arg.kind not in (Parameter.KEYWORD_ONLY, Parameter.POSITIONAL_OR_KEYWORD):
                raise TypeError(f"{name}: expected named parameters")
            if key not in hints:
                raise TypeError(f"{name}: missing annotation for {key}")
            fields[key] = (hints[key], ... if arg.default is Parameter.empty else arg.default)
        model = create_model(name, __config__=ConfigDict(extra="forbid"), **fields)
        table[name] = _bind(name, partial(_invoke_native, fn), model.model_json_schema(), reads)
    return table


def mcp_bindings(bridge, *, allowed: set[str], reads: set[str]) -> dict[str, Binding]:
    """Bind a host-selected subset of a live MCP catalog to its SDK session."""
    missing = allowed - bridge.tools.keys()
    if missing:
        raise ValueError(f"server is missing tools: {sorted(missing)}")
    return {
        name: _bind(name, partial(bridge.call, name), bridge.tools[name]["inputSchema"], reads)
        for name in sorted(allowed)
    }
