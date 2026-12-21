"""Opt-in retries for explicitly read-only bindings."""

import asyncio
import math
from dataclasses import replace
from inspect import isawaitable

from .bindings import Binding


class TransientReadError(RuntimeError):
    """The binding identified a temporary read failure."""


class OutcomeUnknown(RuntimeError):
    """A write timed out and may have committed. Reconcile before resuming."""

    def __init__(self, tool_name: str):
        self.tool_name = tool_name
        super().__init__(f"{tool_name}: write outcome unknown after timeout")


def with_retries(
    binding: Binding, *, attempts: int = 2, backoff_s: float = 0.0, on_retry=None
) -> Binding:
    """Preserve the binding contract while bounding attempts per logical call.

    The first call is attempt 1. After a fixed delay, on_retry(name, number)
    runs just before each additional attempt, starting with 2. The runtime's
    plan budget counts logical calls. Use the callback to count extra dispatches.
    """
    if type(attempts) is not int or attempts < 1:
        raise ValueError("attempts must be a positive integer")
    if type(backoff_s) not in (int, float) or not math.isfinite(backoff_s) or backoff_s < 0:
        raise ValueError("backoff_s must be a finite nonnegative delay")
    if on_retry is not None and not callable(on_retry):
        raise TypeError("on_retry must be callable")

    async def retry(dispatch, args):
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                # Even a zero backoff yields to cancellation before retrying.
                await asyncio.sleep(backoff_s)
                if on_retry is not None:
                    result = on_retry(binding.name, attempt)
                    if isawaitable(result):
                        await result
            try:
                return await dispatch(args)
            except (TimeoutError, TransientReadError) as exc:
                if not binding.read_only:
                    if isinstance(exc, TimeoutError):
                        raise OutcomeUnknown(binding.name) from exc
                    raise
                if attempt == attempts:
                    raise

    async def invoke(args):
        return await retry(binding.call, args)

    async def bulk(args):
        return await retry(binding.call_bulk, args)

    return replace(binding, invoke=invoke, bulk=bulk if binding.bulk is not None else None)
