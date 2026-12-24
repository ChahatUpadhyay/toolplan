"""Opt-in read retries and host-attested provider idempotency for writes."""

import asyncio
import math
from copy import deepcopy
from dataclasses import replace

from .bindings import Binding
from .guards import invoke


class TransientReadError(RuntimeError):
    """The binding identified a temporary read failure."""


class OutcomeUnknown(RuntimeError):
    """A write timed out and may have committed. Reconcile before resuming."""

    def __init__(self, tool_name: str):
        self.tool_name = tool_name
        super().__init__(f"{tool_name}: write outcome unknown after timeout")


def with_retries(
    binding: Binding, *, attempts: int = 2, backoff_s: float = 0.0, on_retry=None,
    idempotency_key: str | None = None,
) -> Binding:
    """Preserve the binding contract while bounding attempts per logical call.

    The first call is attempt 1. After a fixed delay, on_retry(name, number)
    runs before each additional attempt, starting with 2. Every provider attempt
    re-enters the run guard. Supplying idempotency_key attests that this provider
    deduplicates the named required string field atomically across lost replies.
    The host must authorize its value for this operation before dispatch.
    """
    if type(attempts) is not int or attempts < 1:
        raise ValueError("attempts must be a positive integer")
    if type(backoff_s) not in (int, float) or not math.isfinite(backoff_s) or backoff_s < 0:
        raise ValueError("backoff_s must be a finite nonnegative delay")
    if on_retry is not None and not callable(on_retry):
        raise TypeError("on_retry must be callable")

    if idempotency_key is not None:
        schema = binding.validator.schema
        if (binding.read_only or not isinstance(idempotency_key, str) or not idempotency_key
                or idempotency_key not in schema.get("required", ())
                or schema.get("properties", {}).get(idempotency_key, {}).get("type") != "string"):
            raise ValueError("idempotency_key must name a required string on a write")

    async def retry(current, args, bulk, run):
        original = replace(current, retry=None)
        dispatch = original.call_bulk if bulk else original.call
        if idempotency_key is not None:
            key = args.get(idempotency_key)
            if not isinstance(key, str) or not key.strip():
                raise ValueError("A nonempty idempotency key is required")
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                # Even a zero backoff yields to cancellation before retrying.
                await asyncio.sleep(backoff_s)
                if on_retry is not None:
                    await invoke(on_retry, current.name, attempt)
            try:
                return await dispatch(deepcopy(args), run=run)
            except (TimeoutError, TransientReadError) as exc:
                if not current.read_only:
                    if not isinstance(exc, TimeoutError):
                        raise
                    if idempotency_key is None or attempt == attempts:
                        raise OutcomeUnknown(current.name) from exc
                if attempt == attempts:
                    raise

    return replace(binding, retry=retry)
