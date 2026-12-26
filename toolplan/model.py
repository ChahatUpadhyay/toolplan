"""Host-supplied model connections, independent of tool execution and provider pools."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json
from typing import Any, Literal, Protocol


@dataclass(frozen=True, slots=True)
class ModelUsage:
    """Input includes cached tokens. Missing counts stay unknown, including on failure."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int | None = None

    def __post_init__(self):
        for count in (self.input_tokens, self.output_tokens, self.cached_input_tokens):
            if count is not None and (type(count) is not int or count < 0):
                raise ValueError("Expected nonnegative integer token counts or None")
        if self.cached_input_tokens is not None and (
                self.input_tokens is None or self.cached_input_tokens > self.input_tokens):
            raise ValueError("Cached input must be part of reported input")

    @property
    def total_tokens(self):
        if self.input_tokens is not None and self.output_tokens is not None:
            return self.input_tokens + self.output_tokens
        return None

    @property
    def uncached_input_tokens(self):
        if self.input_tokens is not None and self.cached_input_tokens is not None:
            return self.input_tokens - self.cached_input_tokens
        return None

    def to_dict(self):
        return {**asdict(self), "total_tokens": self.total_tokens,
                "uncached_input_tokens": self.uncached_input_tokens}


@dataclass(frozen=True, slots=True)
class ModelReply:
    """Generated JSON for the host to interpret. No tool is invoked by this layer."""

    content: Any = field(repr=False)
    usage: ModelUsage = ModelUsage()

    def __post_init__(self):
        if not isinstance(self.usage, ModelUsage):
            raise TypeError("Expected ModelUsage")


@dataclass(frozen=True, slots=True)
class ModelAttempt:
    mode: Literal["fresh", "start", "delta", "fallback"]
    ok: bool
    usage: ModelUsage
    input_bytes: int


class SessionUnavailable(RuntimeError):
    """Adapter confirms the session is unavailable and a fresh request is safe."""

    def __init__(self, message="Model session unavailable", *, usage=ModelUsage()):
        self.usage = usage
        super().__init__(message)


class ModelConnection(Protocol):
    """A new connection starts empty. It must never dispatch tools autonomously.

    The first request gives the complete messages and catalog. For persistence
    retain that input and the emitted assistant message. A subsequent request
    with tools=None appends only the supplied new messages. Preserve role
    boundaries, especially JSON tool data. close() releases only model state.
    """

    async def send(self, messages: list[dict], *, tools: list[dict] | None) -> ModelReply: ...

    async def close(self) -> None: ...


ModelFactory = Callable[[], Awaitable[ModelConnection]]


def _check_json(value):
    if type(value) is dict:
        for key, child in value.items():
            if type(key) is not str:
                raise ValueError("JSON object keys must be strings")
            _check_json(child)
    elif type(value) is list:
        for child in value:
            _check_json(child)
    elif type(value) not in (str, int, bool, float, type(None)):
        raise ValueError("Expected JSON data")


def _encode(value):
    try:
        _check_json(value)
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError, OverflowError) as exc:
        raise ValueError("Expected finite JSON data") from exc


def _request(messages, tools):
    if type(messages) is not list or not messages:
        raise ValueError("Expected a full, nonempty task transcript")
    if type(tools) is not list or any(type(tool) is not dict for tool in tools):
        raise ValueError("Expected a tool catalog")
    for i, message in enumerate(messages):
        if type(message) is not dict or message.keys() != {"role", "content"}:
            raise ValueError("Expected role and content")
        role = message["role"]
        if type(role) is not str or role not in ("system", "user", "assistant", "tool"):
            raise ValueError("Unknown message role")
        if role == "system" and (i or type(message["content"]) is not str):
            raise ValueError("Only a leading system instruction is allowed")
        if role == "tool" and (not i or messages[i - 1]["role"] not in ("assistant", "tool")):
            raise ValueError("Tool data requires a preceding assistant action")
    return _encode({"messages": messages, "tools": tools})


def _reported(value):
    usage = getattr(value, "usage", None)
    return usage if isinstance(usage, ModelUsage) else ModelUsage()


class ModelClient:
    """One host-owned model session. Supply the full task transcript on every send.

    Fresh requests are the default. Explicit persistence sends only the new
    suffix when the previous input, catalog and assistant reply match exactly.
    A transcript change starts a new connection. Retention is bounded by
    max_history_bytes. Full requests and replies must each fit max_bytes.
    max_turns counts all connection attempts between resets, including retries.
    """

    def __init__(self, factory: ModelFactory, *, persistent: bool = False,
                 max_turns: int = 32, max_bytes: int = 262144, max_history_bytes: int = 65536,
                 fresh_factory: ModelFactory | None = None):
        if not callable(factory) or (fresh_factory is not None and not callable(fresh_factory)):
            raise TypeError("Expected an async model connection factory")
        if type(persistent) is not bool:
            raise TypeError("Expected a boolean persistence setting")
        if any(type(n) is not int or n <= 0 for n in (max_turns, max_bytes, max_history_bytes)):
            raise ValueError("Expected positive integer limits")
        self._factory = factory
        self._fresh = fresh_factory if fresh_factory is not None else factory
        self._persistent = persistent
        self._max_turns = max_turns
        self._max_bytes = max_bytes
        self._retain = min(max_bytes, max_history_bytes)
        self._turns = 0
        self._attempts: list[ModelAttempt] = []
        self._connection: ModelConnection | None = None
        self._prefix = None
        self._closed = False
        self._lock = asyncio.Lock()

    @property
    def attempts(self) -> tuple[ModelAttempt, ...]:
        return tuple(self._attempts)

    def _totals(self, *, partial):
        def total(name):
            counts = [getattr(attempt.usage, name) for attempt in self._attempts]
            if not partial and None in counts:
                return None
            return sum(n for n in counts if n is not None)
        return ModelUsage(total("input_tokens"), total("output_tokens"), total("cached_input_tokens"))

    @property
    def usage(self) -> ModelUsage:
        """Cumulative counts across resets. A missing field makes its total unknown."""
        return self._totals(partial=False)

    @property
    def known_usage(self) -> ModelUsage:
        """Sum reported counts only. Check usage for completeness before comparisons."""
        return self._totals(partial=True)

    async def _discard(self):
        connection, self._connection = self._connection, None
        self._prefix = None
        if connection is not None:
            await connection.close()

    async def reset(self) -> None:
        """Clear provider history and reset the turn limit. Preserve usage and attempts."""
        async with self._lock:
            if self._closed:
                raise RuntimeError("Model client is closed")
            self._turns = 0
            await self._discard()

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            await self._discard()

    async def __aenter__(self):
        if self._closed:
            raise RuntimeError("Model client is closed")
        return self

    async def __aexit__(self, *_):
        await self.close()

    async def send(self, messages: list[dict], *, tools: list[dict],
                   before_send: Callable[[], None] | None = None) -> ModelReply:
        async with self._lock:
            if self._closed:
                raise RuntimeError("Model client is closed")
            if self._turns >= self._max_turns:
                raise ValueError("Model turn limit exceeded")
            raw = _request(messages, tools)
            if len(raw) > self._max_bytes:
                raise ValueError("Full model request exceeds byte limit")
            # Snapshot before the first provider await. The adapter receives
            # separate JSON copies, even if a failed send mutates its inputs.
            keep = self._persistent and len(raw) <= self._retain
            mode = "start" if keep else "fresh"
            sent = raw
            if self._prefix is not None:
                count, digest = self._prefix
                if (keep and len(messages) > count
                        and sha256(_request(messages[:count], tools)).digest() == digest):
                    mode = "delta"
                    sent = _encode({"messages": messages[count:], "tools": None})
                else:
                    await self._discard()

            while True:
                self._turns += 1
                usage = ModelUsage()
                checking = False
                try:
                    if self._connection is None:
                        factory = self._factory if keep else self._fresh
                        self._connection = await factory()
                    request = json.loads(sent)
                    if before_send is not None:
                        # Opening a connection or falling back can span a grant change.
                        checking = True
                        before_send()
                        checking = False
                    reply = await self._connection.send(request["messages"], tools=request["tools"])
                    usage = _reported(reply)
                    if not isinstance(reply, ModelReply):
                        raise TypeError("Expected ModelReply")
                    encoded = _encode(reply.content)
                    if len(encoded) > self._max_bytes:
                        raise ValueError("Model reply exceeds byte limit")
                    answer = ModelReply(json.loads(encoded), usage)
                except BaseException as exc:
                    if isinstance(getattr(exc, "usage", None), ModelUsage):
                        usage = exc.usage
                    if checking:
                        self._turns -= 1
                    else:
                        self._attempts.append(ModelAttempt(mode, False, usage, len(sent)))
                    # Never let teardown hide a cancellation or provider error.
                    with suppress(Exception):
                        await self._discard()
                    if not checking and keep and isinstance(exc, SessionUnavailable) and self._turns < self._max_turns:
                        keep, mode, sent = False, "fallback", raw
                        continue
                    raise
                self._attempts.append(ModelAttempt(mode, True, usage, len(sent)))
                if keep:
                    full = json.loads(raw)
                    full["messages"].append({"role": "assistant", "content": answer.content})
                    history = _encode(full)
                    if len(history) <= self._retain:
                        self._prefix = len(full["messages"]), sha256(history).digest()
                        return answer
                await self._discard()
                return answer
