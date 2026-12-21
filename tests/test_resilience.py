"""Exercise retry bounds and ambiguous outcomes in the execution runtime."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from toolplan.bindings import native_bindings, with_bulk
from toolplan.resilience import OutcomeUnknown, TransientReadError, with_retries
from toolplan.runtime import Runtime


def _read(fn):
    return native_bindings([fn], reads={fn.__name__})[fn.__name__]


def test_transient_reads_recover_with_validation_and_one_logical_receipt(monkeypatch):
    dispatch = Mock(side_effect=[TimeoutError(), TransientReadError(), {"units": 4}])
    delays = AsyncMock()
    monkeypatch.setattr("toolplan.resilience.asyncio.sleep", delays)
    retries = []

    async def stock(sku: int):
        return dispatch(sku)

    binding = _read(stock)
    wrapped = with_retries(
        binding, attempts=3, backoff_s=0.25,
        on_retry=lambda name, n: retries.append((name, n)),
    )
    assert wrapped.validator is binding.validator
    assert wrapped.read_only
    runtime = Runtime({"stock": wrapped}, max_calls=1)
    document = {
        "steps": [{"id": "s", "tool": "stock", "args": {"sku": "invalid"}}],
        "output": {"source": "s"},
    }
    with pytest.raises(ValueError, match="invalid literal"):
        runtime.compile(document)
    dispatch.assert_not_called()
    document["steps"][0]["args"]["sku"] = 5
    result = asyncio.run(runtime.compile(document).run())
    assert result.value == {"units": 4}
    assert result.waves == [[("stock", {"sku": 5}, {"units": 4})]]
    assert [call.args for call in dispatch.call_args_list] == [(5,), (5,), (5,)]
    assert [call.args for call in delays.await_args_list] == [(0.25,), (0.25,)]
    assert retries == [("stock", 2), ("stock", 3)]


def test_exhausted_read_propagates_last_error():
    last = TimeoutError("still unavailable")
    dispatch = Mock(side_effect=[TransientReadError(), last])
    retried = Mock()

    def read():
        return dispatch()

    wrapped = with_retries(_read(read), on_retry=retried)
    with pytest.raises(TimeoutError) as caught:
        asyncio.run(wrapped.call({}))
    assert caught.value is last
    assert dispatch.call_count == 2
    retried.assert_called_once_with("read", 2)


def test_bulk_retry_preserves_inputs_and_never_sends_scalar_calls():
    seen = []

    def read(sku: int):
        raise AssertionError("unexpected scalar fallback")

    def fetch_many(args):
        seen.append([a["sku"] for a in args])
        if len(seen) == 1:
            args[0]["sku"] = 999
            raise TransientReadError()
        return args

    wrapped = with_retries(with_bulk(_read(read), fetch_many))
    assert asyncio.run(wrapped.call_bulk([{"sku": 5}, {"sku": 9}])) == [{"sku": 5}, {"sku": 9}]
    assert seen == [[5, 9], [5, 9]]


@pytest.mark.parametrize(("reads", "error"), [
    ({"lookup"}, ValueError("bad request")),
    (set(), TransientReadError("misclassified failure")),
    (set(), PermissionError("denied")),
])
def test_non_retryable_errors_are_preserved(reads, error):
    dispatch = Mock(side_effect=error)
    retried = Mock()

    def lookup():
        return dispatch()

    binding = native_bindings([lookup], reads=reads)["lookup"]
    wrapped = with_retries(binding, attempts=4, on_retry=retried)
    with pytest.raises(type(error)) as caught:
        asyncio.run(wrapped.call({}))
    assert caught.value is error
    dispatch.assert_called_once()
    retried.assert_not_called()


def test_lost_write_acknowledgement_does_not_repeat_or_dispatch_dependent():
    ledger = []
    retried = Mock()
    timeout = TimeoutError("acknowledgement lost")

    def commit(order: int):
        ledger.append(("commit", order))
        raise timeout

    def notify(receipt: str):
        ledger.append(("sent", receipt))

    bindings = native_bindings([commit, notify], reads=set())
    bindings["commit"] = with_retries(bindings["commit"], attempts=5, on_retry=retried)
    program = Runtime(bindings).compile({
        "steps": [
            {"id": "order", "tool": "commit", "args": {"order": 17}},
            {"id": "email", "tool": "notify", "args": {"receipt": "$order.receipt"}},
        ],
        "output": {"source": "email"},
    })
    with pytest.raises(OutcomeUnknown) as caught:
        asyncio.run(program.run())
    assert caught.value.tool_name == "commit"
    assert caught.value.__cause__ is timeout
    assert ledger == [("commit", 17)]
    retried.assert_not_called()


def test_cancel_during_backoff_prevents_replay():
    started = asyncio.Event()
    retried = Mock()
    calls = []

    def read():
        calls.append("attempt")
        started.set()
        raise TimeoutError

    async def exercise():
        wrapped = with_retries(_read(read), backoff_s=60, on_retry=retried)
        task = asyncio.create_task(wrapped.call({}))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())
    assert calls == ["attempt"]
    retried.assert_not_called()


@pytest.mark.parametrize("options", [
    {"attempts": 0}, {"attempts": True}, {"attempts": 1.5},
    {"backoff_s": -1}, {"backoff_s": float("nan")}, {"backoff_s": float("inf")},
])
def test_invalid_policy_rejected(options):
    def read():
        return 1

    with pytest.raises(ValueError):
        with_retries(_read(read), **options)
