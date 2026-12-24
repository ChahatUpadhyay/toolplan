"""Host-facing registration, static planning and execution. No transport imports."""

from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass
from importlib.resources import files
import json

from .bindings import Binding, mcp_bindings, native_bindings, with_bulk
from .optimizer import OptimizedProgram, Optimizer, ReadPolicy, Result
from .resilience import OutcomeUnknown
from .routing import RouteSelector


VERSION = "1"
SCHEMAS = ("plan", "binding", "result", "trace", "error", "explanation")
ERROR_CODES = ("unsupported_version", "invalid_plan", "invalid_binding", "unknown_tool",
               "invalid_arguments", "execution_failed", "outcome_unknown", "io_error",
               "missing_dependency")


class ToolplanError(ValueError):
    """A stable code for callers, with the original exception retained as the cause."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)

    def to_dict(self) -> dict:
        return {"version": VERSION, "error": {"code": self.code, "message": str(self)}}


def schema(kind: str) -> dict:
    """Load a fresh, self-contained JSON Schema without contacting any provider."""
    if kind not in SCHEMAS:
        raise ValueError(f"Unknown schema: {kind}")
    return json.loads(files("toolplan").joinpath("schemas", f"{kind}.json").read_bytes())


def check_version(document, allow_legacy=True):
    if not isinstance(document, dict):
        raise ToolplanError("invalid_plan", "Expected a JSON object")
    if "version" not in document:
        if allow_legacy:
            return
        raise ToolplanError("unsupported_version", 'Explicit plan version "1" required')
    if document["version"] != VERSION:
        raise ToolplanError("unsupported_version", 'Supported plan version is "1"')


def execution_error(exc: Exception) -> ToolplanError:
    if isinstance(exc, OutcomeUnknown) or (
        isinstance(exc, ExceptionGroup) and exc.subgroup(OutcomeUnknown) is not None
    ):
        return ToolplanError("outcome_unknown", "Write outcome unknown. Reconcile before resuming.")
    return ToolplanError("execution_failed", "Plan execution failed")


@dataclass(frozen=True)
class PreparedPlan:
    """A program bound to the registration snapshot at compile time."""
    _program: OptimizedProgram

    async def run(self) -> Result:
        try:
            return await self._program.run()
        except Exception as exc:
            raise execution_error(exc) from exc


class Toolplan:
    """Use one host-owned registry per principal and resource scope."""

    def __init__(self, *, allow_legacy: bool = True, max_calls: int = 256):
        if type(max_calls) is not int or max_calls < 1 or type(allow_legacy) is not bool:
            raise ValueError("Expected a positive integer max_calls and boolean allow_legacy")
        self._legacy = allow_legacy
        self._max_calls = max_calls
        self._bindings: dict[str, Binding] = {}
        self._policies: dict[str, ReadPolicy] = {}
        self._engine: Optimizer | None = None

    def _install(self, bindings, policies):
        duplicate = self._bindings.keys() & bindings.keys()
        if duplicate:
            raise ToolplanError("invalid_binding", f"Duplicate bindings: {sorted(duplicate)}")
        if policies.keys() - bindings.keys():
            raise ToolplanError("invalid_binding", "Read policy must name a newly registered tool")
        if any(not isinstance(p, ReadPolicy) for p in policies.values()):
            raise ToolplanError("invalid_binding", "Expected a ReadPolicy")
        table = {**self._bindings, **bindings}
        rules = {**self._policies, **policies}
        try:
            # Validate atomically. A failed registration must not change prior plans.
            engine = Optimizer(table, policies=rules, max_calls=self._max_calls,
                               selector=RouteSelector(explore=False))
        except (TypeError, ValueError) as exc:
            raise ToolplanError("invalid_binding", str(exc)) from exc
        self._bindings, self._policies, self._engine = table, rules, engine
        return self

    def bind(self, binding: Binding, *, policy: ReadPolicy | None = None):
        if (not isinstance(binding, Binding) or not isinstance(binding.name, str)
                or not binding.name or not callable(binding.invoke)
                or type(binding.read_only) is not bool):
            raise ToolplanError("invalid_binding", "Expected a named callable Binding")
        rules = {} if policy is None else {binding.name: policy}
        return self._install({binding.name: binding}, rules)

    def register(self, function: Callable, *, read_only: bool = False,
                 policy: ReadPolicy | None = None, bulk: Callable | None = None,
                 bulk_limit: int = 256):
        """Register an annotated Python callable. Reads require explicit opt-in."""
        if type(read_only) is not bool:
            raise ToolplanError("invalid_binding", "read_only must be a boolean")
        if bulk is not None and policy is None:
            raise ToolplanError("invalid_binding", "Bulk dispatch requires a scoped read policy")
        try:
            name = function.__name__
            table = native_bindings([function], reads={name} if read_only else set())
            binding = table[name]
            if bulk is not None:
                binding = with_bulk(binding, bulk, limit=bulk_limit)
        except Exception as exc:
            raise ToolplanError("invalid_binding", str(exc)) from exc
        return self.bind(binding, policy=policy)

    def register_mcp(self, bridge, *, allowed: set[str], reads: set[str],
                     policies: dict[str, ReadPolicy] | None = None):
        """Use a previously opened bridge. Discovery and closure belong to the host."""
        if not reads <= allowed:
            raise ToolplanError("invalid_binding", "Reads must be explicitly allowed")
        try:
            bindings = mcp_bindings(bridge, allowed=allowed, reads=reads)
        except Exception as exc:
            raise ToolplanError("invalid_binding", str(exc)) from exc
        return self._install(bindings, policies or {})

    def _lookup(self, name):
        if not isinstance(name, str) or name not in self._bindings:
            raise ToolplanError("unknown_tool", "Tool is not registered")
        return self._bindings[name]

    def catalog(self, names: Iterable[str] | None = None) -> list[dict]:
        """Return only the requested schemas, detached from the validator state."""
        if isinstance(names, str):
            names = [names]
        result = []
        for name in sorted(self._bindings if names is None else set(names)):
            binding = self._lookup(name)
            entry = {"name": name, "readOnly": binding.read_only,
                     "inputSchema": deepcopy(binding.validator.schema)}
            if binding.bulk is not None:
                entry["bulkLimit"] = binding.bulk_limit
            result.append(entry)
        return result

    def compile(self, document: dict) -> PreparedPlan:
        check_version(document, self._legacy)
        if self._engine is None:
            raise ToolplanError("invalid_plan", "No registered tools")
        try:
            return PreparedPlan(self._engine.compile(document))
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise ToolplanError("invalid_plan", str(exc)) from exc

    def validate(self, document: dict) -> dict:
        """Validate static constraints. References are resolved only during execution."""
        self.compile(document)
        return {"version": VERSION, "valid": True, "legacy": "version" not in document}

    def explain(self, document: dict) -> dict:
        """Inspect dependency stages without executing a tool or optimization callback."""
        program = self.compile(document)._program
        steps = {step["id"]: step for step in document["steps"]}
        stages = []
        for stage in program.base.stages:
            group = []
            for op in stage:
                spec = steps[op.id]
                items = spec.get("each")
                values = [*spec.get("args", {}).values(), items]
                references = sorted({arg for arg in values if isinstance(arg, str)
                                     and arg.startswith("$") and not arg.startswith("$$")})
                count = None if isinstance(items, str) else (1 if items is None else len(items))
                group.append({"id": op.id, "tool": op.binding.name, "readOnly": op.binding.read_only,
                              "logicalCalls": count, "references": references,
                              "reuseAllowed": op.binding.name in program.policies})
            stages.append(group)
        return {"version": VERSION, "legacy": "version" not in document, "stages": stages,
                "maxCalls": self._max_calls, "concurrency": program.base.concurrency,
                "outputSource": program.output.source}

    async def run(self, document: dict) -> Result:
        return await self.compile(document).run()

    async def call(self, name: str, /, **arguments):
        """One literal call. No plan schema, expression evaluation or trace envelope."""
        binding = self._lookup(name)
        try:
            binding.validate(arguments)
        except Exception as exc:
            raise ToolplanError("invalid_arguments", str(exc)) from exc
        try:
            return await binding.call(arguments)
        except Exception as exc:
            raise execution_error(exc) from exc
