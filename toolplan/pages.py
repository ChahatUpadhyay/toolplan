"""Bounded, detached JSON pages for a single host-owned model session."""

from collections.abc import Callable
from dataclasses import dataclass
from inspect import iscoroutine
import json
from math import isfinite
from secrets import token_urlsafe
from threading import RLock
from time import monotonic


class PageError(ValueError):
    """No handle, data or private scope information in the public error."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class PageLimits:
    """Byte limits include response metadata. max_items applies to top-level lists."""

    max_bytes: int = 4096
    max_items: int = 32
    ttl_s: float = 300
    max_open: int = 8
    max_stored_bytes: int = 8 * 1024 * 1024

    def __post_init__(self):
        if any(type(n) is not int or n < 1 for n in (
                self.max_bytes, self.max_items, self.max_open, self.max_stored_bytes)):
            raise ValueError("Expected positive integer page limits")
        if self.max_bytes < 128:
            raise ValueError("Page envelopes require at least 128 bytes")
        if type(self.ttl_s) not in (int, float) or not isfinite(self.ttl_s) or self.ttl_s <= 0:
            raise ValueError("Expected a positive finite page lifetime")


# Default ASCII JSON is an upper bound on compact UTF-8 JSON, including escaped
# control characters. Keeping one serialized copy avoids a mutable provider alias.
_encode = json.JSONEncoder(allow_nan=False).encode
_decode = json.JSONDecoder().raw_decode
_HANDLE_BYTES = 16


@dataclass(slots=True, repr=False)
class _Cursor:
    scope: tuple[str, str, str]
    source: str
    check: Callable[[], bool] | None
    expires: float
    data: str
    charge: int
    kind: str
    total: int
    start: int = 0
    offset: int = 0

    def envelope(self, start, handle):
        result = {"source": self.source, "value": [] if self.kind == "items" else "",
                  "start": start, "total": self.total, "truncated": True, "next": handle}
        if self.kind == "json":
            result["format"] = "json"
        return result

    def prepare(self, limit, handle):
        # Reserve the largest offset and a full handle on every continuation.
        # If any row is too big, fragment the entire JSON from the first page.
        budget = limit - len(_encode(self.envelope(self.total - 1, handle)))
        if self.kind == "items":
            if len(self.data) - 2 <= budget:
                self.offset = 1  # Only the row-count cap forced pagination.
                return
            offset = 1
            for _ in range(self.total):
                _, end = _decode(self.data, offset)
                if end - offset > budget:
                    self.kind = "json"
                    self.total = len(self.data)
                    budget = limit - len(_encode(self.envelope(self.total - 1, handle)))
                    break
                offset = end + 2  # Default JSON separates rows with comma + space.
            else:
                self.offset = 1
                return
        # A non-BMP character can require twelve ASCII bytes. Reject tiny envelopes
        # up front if a subsequent character would leave no room to make progress.
        if budget < 1 or (budget < 12 and any(len(_encode(c)) - 2 > budget for c in self.data)):
            raise PageError("page_limit")

    def render(self, limits, handle):
        result = self.envelope(self.start, handle)
        if self.start:
            # The final segment has no handle. Use those bytes to avoid an
            # extra model turn when the entire remainder now fits.
            last = {**result, "truncated": False}
            del last["next"]
            available = limits.max_bytes - len(_encode(last))
            if self.kind == "items":
                if (self.total - self.start <= limits.max_items
                        and len(self.data) - self.offset - 1 <= available):
                    last["value"] = json.loads("[" + self.data[self.offset:])
                    return last
            elif self.total - self.start <= available:
                last["value"] = self.data[self.start:]
                if len(_encode(last)) <= limits.max_bytes:
                    return last
        budget = limits.max_bytes - len(_encode(result))
        if self.kind == "items":
            first = self.offset
            rows = result["value"]
            while self.start < self.total and len(rows) < limits.max_items:
                row, end = _decode(self.data, self.offset)
                if end - first > budget:
                    break
                rows.append(row)
                self.offset = end + 2
                self.start += 1
        else:
            # Search within a bounded prefix, never serialize the full remainder.
            low, high = self.start, min(self.total, self.start + budget)
            while low < high:
                middle = (low + high + 1) // 2
                if len(_encode(self.data[self.start:middle])) - 2 <= budget:
                    low = middle
                else:
                    high = middle - 1
            result["value"] = self.data[self.start:low]
            self.start = low
        if self.start == result["start"]:
            raise PageError("page_limit")
        if self.start == self.total:
            result["truncated"] = False
            del result["next"]
        if len(_encode(result)) > limits.max_bytes:
            raise PageError("page_limit")
        return result


class PageStore:
    """One session owns all handles. Every continuation is single-use and expires
    at the original deadline. The host supplies a public source/revision alias and
    an optional live, synchronous authorization predicate for the stored result.
    """

    def __init__(self, limits: PageLimits, *, principal: str, session: str, snapshot: str,
                 clock=monotonic):
        if not isinstance(limits, PageLimits) or not callable(clock):
            raise TypeError("Expected PageLimits and a clock")
        self._scope = (principal, session, snapshot)
        if any(not isinstance(s, str) or not s.strip() for s in self._scope):
            raise ValueError("Expected a principal, session and snapshot")
        self._limits = limits
        self._clock = clock
        self._closed = False
        self._lock = RLock()
        self._cursors: dict[str, _Cursor] = {}
        self._stored_bytes = 0

    def clear(self):
        with self._lock:
            self._cursors.clear()
            self._stored_bytes = 0

    def close(self):
        with self._lock:
            self._closed = True
            self.clear()

    def discard(self, handle):
        """Release a continuation the host will never offer again."""
        with self._lock:
            cursor = self._cursors.pop(handle, None)
            if cursor is not None:
                self._stored_bytes -= cursor.charge

    def _check(self, check):
        if self._closed:
            raise PageError("session_closed")
        if check is not None:
            try:
                allowed = check()
                if iscoroutine(allowed):
                    allowed.close()
            except Exception:
                allowed = False
            if allowed is not True:
                self.clear()
                raise PageError("access_denied")
        if self._closed:
            raise PageError("session_closed")

    def _purge(self):
        now = self._clock()
        if type(now) not in (int, float) or not isfinite(now):
            self.clear()
            raise PageError("invalid_handle")
        for key, row in tuple(self._cursors.items()):
            if now >= row.expires:
                self._stored_bytes -= self._cursors.pop(key).charge
        return now

    def _issue(self, cursor, *, first):
        handle = token_urlsafe(_HANDLE_BYTES)
        if first:
            cursor.prepare(self._limits.max_bytes, handle)
        result = cursor.render(self._limits, handle)
        if result["truncated"]:
            self._cursors[handle] = cursor
            self._stored_bytes += cursor.charge
        return result

    def publish(self, value, *, source: str, check: Callable[[], bool] | None = None,
                witness_bytes: int = 0) -> dict:
        """Return a small JSON value, a row page or a lossless text fragment.

        For format=json concatenate the value strings, then parse JSON once.
        Positions count rows on list pages and Unicode characters on text pages.
        Include serialized arguments retained by check in witness_bytes. They
        consume the same storage allowance as their result until its last page.
        """
        with self._lock:
            self._check(check)
            now = self._purge()
            if type(witness_bytes) is not int or witness_bytes < 0:
                raise ValueError("Expected a nonnegative integer witness_bytes")
            if not isinstance(source, str) or not source.strip():
                raise ValueError("Expected a short public source alias")
            try:
                source.encode("utf-8")
                raw = _encode(value)
                if "\\u" in raw:
                    # Reject unpaired surrogates before producing a UTF-8 response.
                    json.dumps(value, allow_nan=False, ensure_ascii=False).encode("utf-8")
            except (ValueError, TypeError, OverflowError, RecursionError):
                raise PageError("invalid_output") from None
            limits = self._limits
            array = isinstance(value, (list, tuple))
            result = {"source": source, "value": None, "truncated": False}
            if ((not array or len(value) <= limits.max_items)
                    and len(raw) + len(_encode(result)) - 4 <= limits.max_bytes):
                result["value"] = json.loads(raw)
                return result

            charge = len(raw) + witness_bytes
            if (len(self._cursors) >= limits.max_open
                    or self._stored_bytes + charge > limits.max_stored_bytes):
                raise PageError("page_limit")
            kind, data, total = "json", raw, len(raw)
            if array:
                kind, total = "items", len(value)
            elif isinstance(value, str):
                kind, data, total = "text", value, len(value)
            cursor = _Cursor(self._scope, source, check, now + limits.ttl_s, data, charge,
                             kind, total)
            return self._issue(cursor, first=True)

    def page(self, handle: str) -> dict:
        """Consume one continuation. Recheck access before disclosing any more data."""
        with self._lock:
            self._check(None)
            self._purge()
            cursor = self._cursors.get(handle) if type(handle) is str else None
            if cursor is None or cursor.scope != self._scope:
                raise PageError("invalid_handle")
            self._check(cursor.check)
            self._purge()  # The check itself may have consumed the remaining lifetime.
            if self._cursors.pop(handle, None) is not cursor:
                raise PageError("invalid_handle")
            self._stored_bytes -= cursor.charge
            return self._issue(cursor, first=False)
