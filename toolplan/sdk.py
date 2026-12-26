"""Host-facing registration, static planning and execution. No transport imports."""

from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass, replace
from importlib.resources import files
import json

from .bindings import (Binding, InvalidOutput, mcp_bindings, native_bindings, with_bulk,
                       with_output_schema)
from .guards import Authorization, Denied, Limits, LimitExceeded, Report, Run
from .optimizer import OptimizedProgram, Optimizer, ReadPolicy, Result
from .resilience import OutcomeUnknown
from .routing import IneligibleRoute, RouteSelector


VERSION = "1"
SCHEMAS = ("plan", "binding", "result", "trace", "error", "explanation")
ERROR_CODES = ("unsupported_version", "invalid_plan", "invalid_binding", "unknown_tool",
               "invalid_arguments", "execution_failed", "outcome_unknown", "io_error",
               "missing_dependency", "access_denied", "invalid_output", "deadline_exceeded",
               "attempt_limit", "byte_limit", "ineligible_route", "stale_catalog", "page_limit",
               "invalid_handle", "session_closed", "model_protocol", "incomplete_result")


class ToolplanError(ValueError):
    """A stable code for callers, with the original exception retained as the cause."""

    def __init__(self, code: str, message: str, report: Report | None = None):
        self.code = code
        self.report = report
        super().__init__(message)

    def to_dict(self) -> dict:
        # Validator exceptions and local paths can contain raw arguments and identifiers.
        message = {"invalid_arguments": "Invalid tool arguments", "invalid_plan": "Invalid plan",
                   "invalid_binding": "Invalid binding", "io_error": "File operation failed",
                   "execution_failed": "Plan execution failed"}.get(self.code, str(self))
        error = {"code": self.code, "message": message}
        if self.report is not None:
            error["report"] = self.report.to_dict()
        return {"version": VERSION, "error": error}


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
    report = getattr(exc, "report", None)

    def leaves(error):
        if isinstance(error, BaseExceptionGroup):
            for child in error.exceptions:
                yield from leaves(child)
        else:
            yield error

    errors = list(leaves(exc))
    if (report and "unknown" in report.outcomes) or any(isinstance(e, OutcomeUnknown) for e in errors):
        return ToolplanError("outcome_unknown", "Write outcome unknown. Reconcile before resuming.",
                             report)
    for error in errors:
        if isinstance(error, IneligibleRoute):
            return ToolplanError("ineligible_route", "Requested route is ineligible", report)
        if isinstance(error, Denied):
            return ToolplanError("access_denied", "Access denied", report)
        if isinstance(error, LimitExceeded):
            return ToolplanError(error.code, "Execution limit exceeded", report)
        if isinstance(error, InvalidOutput):
            return ToolplanError("invalid_output", "Invalid provider output", report)
    return ToolplanError("execution_failed", "Plan execution failed", report)


@dataclass(frozen=True)
class PreparedPlan:
    """A program bound to the registration snapshot at compile time."""
    _program: OptimizedProgram

    async def run(self, *, route: str | None = None) -> Result:
        return await self._execute(route)

    async def _execute(self, route=None, capture=None, scope_check=None):
        try:
            return await self._program.run(force=route, _capture=capture, _scope_check=scope_check)
        except Exception as exc:
            raise execution_error(exc) from exc


class Toolplan:
    """Use one host-owned registry per principal and resource scope."""

    def __init__(self, *, allow_legacy: bool = True, max_calls: int = 256,
                 authorization: Authorization | None = None, limits: Limits = Limits(),
                 selector: RouteSelector | None = None):
        if selector is not None and (not isinstance(selector, RouteSelector)
                                     or selector.mode == "research"):
            raise TypeError("Expected a fixed, serving or offline calibration selector")
        self._selector = selector or RouteSelector()
        if not isinstance(limits, Limits) or (
                authorization is not None and not isinstance(authorization, Authorization)):
            raise TypeError("Expected host Authorization and Limits")
        self._auth, self._limits = authorization, limits
        if type(max_calls) is not int or max_calls < 1 or type(allow_legacy) is not bool:
            raise ValueError("Expected a positive integer max_calls and boolean allow_legacy")
        self._legacy = allow_legacy
        self._max_calls = max_calls
        self._bindings: dict[str, Binding] = {}
        self._policies: dict[str, ReadPolicy] = {}
        self._engine: Optimizer | None = None

    def session(self, tools: Iterable[str], **options):
        """Pin the host-selected task capabilities and create isolated model and paging state."""
        from .session import ToolSession
        return ToolSession(self, tools, **options)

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
                               authorization=self._auth, limits=self._limits,
                               selector=self._selector)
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
                 bulk_limit: int = 256, output_schema: dict | None = None,
                 correlate: Callable | None = None):
        """Register an annotated Python callable. Reads require explicit opt-in."""
        if type(read_only) is not bool:
            raise ToolplanError("invalid_binding", "read_only must be a boolean")
        if bulk is not None and policy is None:
            raise ToolplanError("invalid_binding", "Bulk dispatch requires a scoped read policy")
        try:
            name = function.__name__
            table = native_bindings([function], reads={name} if read_only else set())
            binding = table[name]
            if output_schema is not None:
                binding = with_output_schema(binding, output_schema)
            if correlate is not None:
                binding = replace(binding, correlate=correlate)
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
        if self._auth is not None and name not in self._auth.allowed_tools:
            raise ToolplanError("access_denied", "Access denied")
        if not isinstance(name, str) or name not in self._bindings:
            raise ToolplanError("unknown_tool", "Tool is not registered")
        return self._bindings[name]

    def catalog(self, names: Iterable[str] | None = None) -> list[dict]:
        """Return only the requested schemas, detached from the validator state."""
        if isinstance(names, str):
            names = [names]
        result = []
        visible = self._bindings.keys()
        if self._auth is not None:
            visible = visible & self._auth.allowed_tools
        for name in sorted(visible if names is None else set(names)):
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
        except Denied as exc:
            raise execution_error(exc) from exc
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
                policy = program.policies.get(op.binding.name)
                routes = {"scalar": "check_at_dispatch" if op.binding.read_only else "ordered_write"}
                if policy:
                    if op.binding.bulk:
                        routes["batch"] = "requires_multiple_distinct_reads"
                    if policy.push:
                        possible = (op.each and op.id == program.output.source
                                    and program.output.select and stage is program.base.stages[-1])
                        routes["push"] = ("check_at_dispatch" if possible
                                          else "requires_terminal_projection")
                    for label, alternate in policy.alternatives:
                        routes[label] = "check_at_dispatch"
                        if alternate.bulk:
                            routes[label + ".batch"] = "requires_multiple_distinct_reads"
                    if policy.allowed_routes is not None:
                        for label in routes.keys() - policy.allowed_routes:
                            routes[label] = "permission"
                group.append({"id": op.id, "tool": op.binding.name, "readOnly": op.binding.read_only,
                              "logicalCalls": count, "references": references,
                              "routes": routes,
                              "reuseAllowed": op.binding.name in program.policies})
            stages.append(group)
        return {"version": VERSION, "legacy": "version" not in document, "stages": stages,
                "maxCalls": self._max_calls, "concurrency": program.base.concurrency,
                "routingMode": self._selector.mode, "outputSource": program.output.source}

    async def run(self, document: dict, *, route: str | None = None) -> Result:
        return await self.compile(document).run(route=route)

    async def call(self, name: str, /, **arguments):
        """One literal call. No plan schema, expression evaluation or trace envelope."""
        return await self._call(name, arguments)

    async def _call(self, name, arguments, *, report=False, scope_check=None):
        binding = self._lookup(name)
        if self._selector.mode == "calibration":
            raise ToolplanError("ineligible_route", "Use a read-only calibration plan")
        policy = self._policies.get(name)
        if policy and policy.allowed_routes is not None and "scalar" not in policy.allowed_routes:
            raise ToolplanError("access_denied", "Access denied")
        try:
            if any(isinstance(v, (dict, list)) for v in arguments.values()):
                arguments = deepcopy(arguments)
            binding.validate(arguments)
        except Exception as exc:
            raise ToolplanError("invalid_arguments", str(exc)) from exc
        try:
            run = Run(self._limits, self._auth, 1, () if binding.read_only else (0,))
            run.scope_check = scope_check
            async with run.bound():
                run.start(0, binding.read_only)
                value = await binding.call(arguments, run=run)
                run.outcomes[0] = "completed"
                return (value, run.report()) if report else value
        except Exception as exc:
            raise execution_error(exc) from exc
