"""Host-owned execution policy. Never populated from a plan or a model response."""

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from inspect import isawaitable, iscoroutinefunction
import json
import math
from time import monotonic


class Denied(PermissionError):
    """The tool or its resolved arguments are outside the current grant."""


class WriteRejected(RuntimeError):
    """The provider confirms no effect for this operation, including prior attempts."""


class LimitExceeded(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class Authorization:
    """Immutable host grant with a live, local, fail-closed argument predicate."""

    principal: str = field(repr=False)
    allowed_tools: frozenset[str] = field(repr=False)
    resource: str = field(repr=False)
    snapshot: str = field(repr=False)
    check: Callable = field(repr=False)

    def __post_init__(self):
        if not isinstance(self.allowed_tools, (set, frozenset)):
            raise TypeError("allowed_tools must be a set")
        object.__setattr__(self, "allowed_tools", frozenset(self.allowed_tools))
        for label in (self.principal, self.resource, self.snapshot, *self.allowed_tools):
            if not isinstance(label, str) or not label.strip():
                raise ValueError("Expected non-empty authorization fields")
        if not callable(self.check) or iscoroutinefunction(self.check):
            raise TypeError("Expected a synchronous authorization predicate")

    def require(self, name, args):
        if name in self.allowed_tools:
            try:
                allowed = self.check(self, name, copy_args(args))
                if allowed is True:
                    return
                if asyncio.iscoroutine(allowed):
                    allowed.close()
            except Exception as exc:
                raise Denied("Access denied") from exc
        raise Denied("Access denied")


@dataclass(frozen=True, slots=True)
class Limits:
    """Per-execution ceilings. Plan concurrency may only reduce the host cap."""

    timeout_s: float = 30.0
    max_attempts: int = 512
    max_return_bytes: int = 8 * 1024 * 1024
    max_concurrency: int = 32

    def __post_init__(self):
        if (type(self.timeout_s) not in (int, float) or not math.isfinite(self.timeout_s)
                or self.timeout_s <= 0):
            raise ValueError("Expected a finite positive timeout_s")
        if any(type(n) is not int or n < 1 for n in (
                self.max_attempts, self.max_return_bytes, self.max_concurrency)):
            raise ValueError("Expected positive integer execution limits")


@dataclass(frozen=True, slots=True)
class Report:
    """Ordinal outcomes follow source order. No identifiers, arguments or values."""

    outcomes: tuple[str, ...]
    writes: tuple[int, ...]
    attempts: int
    returned_bytes: int

    def to_dict(self):
        return {"outcomes": list(self.outcomes), "writes": list(self.writes),
                "attempts": self.attempts, "returned_bytes": self.returned_bytes}


def copy_args(args):
    if any(type(v) not in (str, int, float, bool, type(None)) for v in args.values()):
        return deepcopy(args)
    return args.copy()


_encode = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode


def _size(value):
    try:
        return len(_encode(value).encode("utf-8"))
    except (TypeError, ValueError, RecursionError, OverflowError) as exc:
        from .bindings import InvalidOutput
        raise InvalidOutput("Provider must return finite JSON") from exc


class Run:
    """Mutable state belongs to a single invocation, never the cached program."""

    def __init__(self, limits, authorization, count, writes):
        self.limits = limits
        self.auth = authorization
        self.outcomes = ["skipped"] * count
        self.writes = writes
        self.write = None
        self.attempts = self.returned_bytes = 0
        self.calibration = []
        self.capture = None
        self.scope_check = None
        self.deadline = monotonic() + limits.timeout_s
        self.closed = False

    def report(self):
        return Report(tuple(self.outcomes), self.writes, self.attempts, self.returned_bytes)

    def alive(self):
        if self.closed or monotonic() >= self.deadline:
            raise LimitExceeded("deadline_exceeded")
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError()

    def start(self, index, read_only):
        self.alive()
        self.outcomes[index] = "failed"
        self.write = None if read_only else index

    def expand(self, op, state, remaining):
        self.start(op.index, op.binding.read_only)
        calls = list(op.expand(state, remaining))
        if self.auth is not None:
            for _, args in calls:
                self.auth.require(op.binding.name, args)
                if self.capture is not None:
                    self.capture(op.binding.name, args)
        # Until preflight has passed for the entire stage, no calls can start.
        self.outcomes[op.index] = "skipped" if calls else "completed"
        return calls

    def reserve(self, name, rows):
        self.alive()
        if self.scope_check is not None:
            self.scope_check()
        if self.attempts >= self.limits.max_attempts:
            raise LimitExceeded("attempt_limit")
        if self.auth is not None:
            for row in rows:
                self.auth.require(name, row)
            self.alive()
        self.attempts += 1
        if self.write is not None:
            # May already have committed if the provider fails to acknowledge.
            self.outcomes[self.write] = "unknown"

    def received(self, value):
        self.alive()
        size = _size(value)
        self.returned_bytes += size
        if self.returned_bytes > self.limits.max_return_bytes:
            raise LimitExceeded("byte_limit")
        return size

    def copies(self, values):
        # A single oversized row referenced many times must not be deep-copied
        # before checking its size. Small groups need no second serialization.
        if len(values) * self.returned_bytes > self.limits.max_return_bytes:
            sizes, total = {}, 0
            for value in values:
                key = id(value)
                if key not in sizes:
                    sizes[key] = _size(value)
                total += sizes[key]
                if total > self.limits.max_return_bytes:
                    raise LimitExceeded("byte_limit")
        return [deepcopy(v) for v in values]

    def finish(self, value):
        # Duplicates and memo hits can expand a small provider response many times.
        if _size(value) > self.limits.max_return_bytes:
            raise LimitExceeded("byte_limit")
        self.alive()
        return self.report()

    @asynccontextmanager
    async def bound(self):
        try:
            try:
                async with asyncio.timeout(self.limits.timeout_s) as timer:
                    yield
                    self.alive()
            except TimeoutError as exc:
                if timer.expired():
                    raise LimitExceeded("deadline_exceeded") from exc
                raise
        except BaseException as exc:
            if isinstance(exc, WriteRejected) and self.write is not None:
                self.outcomes[self.write] = "failed"
            exc.report = self.report()
            raise
        finally:
            self.closed = True


class GroupMeter:
    """Attribute parallel groups independently while enforcing the same run limits."""

    def __init__(self, run):
        self.run = run
        self.attempts = self.returned_bytes = 0

    def __getattr__(self, name):
        return getattr(self.run, name)

    def reserve(self, name, rows):
        self.run.reserve(name, rows)
        self.attempts += 1

    def received(self, value):
        self.returned_bytes += self.run.received(value)


async def invoke(fn, *args, run=None, name=None, rows=()):
    """Offload sync work. Check queued jobs again once they obtain a worker."""
    if run is not None:
        run.reserve(name, rows)
    if iscoroutinefunction(fn):
        value = await fn(*args)
    else:
        def worker():
            if run is not None:
                if run.closed or monotonic() >= run.deadline:
                    raise LimitExceeded("deadline_exceeded")
                if run.scope_check is not None:
                    run.scope_check()
                if run.auth is not None:
                    for row in rows:
                        run.auth.require(name, row)
                    if run.closed or monotonic() >= run.deadline:
                        raise LimitExceeded("deadline_exceeded")
            # asyncio wraps TimeoutError when it crosses a Future boundary.
            # Keep the original cause so callers can reconcile provider failures.
            try:
                return True, fn(*args)
            except TimeoutError as exc:
                return False, exc

        ok, value = await asyncio.to_thread(worker)
        if not ok:
            raise value
        if isawaitable(value):
            if run is not None:
                try:
                    run.alive()
                except BaseException:
                    if asyncio.iscoroutine(value):
                        value.close()
                    raise
            value = await value
    if run is not None:
        run.received(value)
    return value
