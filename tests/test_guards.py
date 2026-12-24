"""Exercise bounded dispatch and conservative write outcomes without external services."""

import asyncio
from dataclasses import replace
import json
from threading import Event, get_ident

import pytest
from jsonschema import Draft202012Validator

from toolplan import (Authorization, Limits, ReadPolicy, Toolplan, ToolplanError, WriteRejected,
                      schema, with_retries)
from toolplan.bindings import native_bindings
from toolplan.guards import Denied, LimitExceeded
from toolplan.runtime import Runtime


def grant(names, check):
    return Authorization("host-private", set(names), "private-scope", "revision-12", check)


def step(name, **args):
    return {"id": name, "tool": name, "args": args}


def plan(*steps, output=None, width=8):
    return {"version": "1", "steps": list(steps), "output": output or {"source": steps[-1]["id"]},
            "concurrency": width}


def failure(call, code):
    with pytest.raises(ToolplanError) as error:
        asyncio.run(call)
    assert error.value.code == code
    Draft202012Validator(schema("error")).validate(error.value.to_dict())
    return error.value


@pytest.mark.parametrize("bad", [0, -1, True, "20", float("nan"), float("inf")])
def test_limits_and_grants_are_strict(bad):
    for field in ("max_attempts", "max_concurrency", "max_return_bytes", "timeout_s"):
        with pytest.raises(ValueError):
            Limits(**{field: bad})
    with pytest.raises((TypeError, ValueError)):
        Authorization("", {"read"}, "scope", "snapshot", lambda *_: True)
    with pytest.raises(TypeError):
        Authorization("who", "read", "scope", "snapshot", lambda *_: True)


def test_host_allowlist_frozen_scope_and_dynamic_resource_preflight():
    seen, checked = [], []

    def read(user: str) -> int:
        seen.append(user)
        return 1

    async def ids() -> list[str]:
        return ["mine", "theirs"]

    def forbidden():
        seen.append("forbidden")

    def check(auth, name, args):
        checked.append((auth.principal, auth.resource, auth.snapshot))
        allowed = name == "ids" or args["user"] == "mine"
        args.clear()
        return allowed

    names = {"ids", "read"}
    authorization = Authorization("user", names, "accounts", "v2", check)
    names.add("forbidden")
    app = Toolplan(authorization=authorization).register(ids, read_only=True)
    app.register(read, read_only=True).register(forbidden)
    assert [entry["name"] for entry in app.catalog()] == ["ids", "read"]
    with pytest.raises(ToolplanError, match="denied"):
        app.compile(plan(step("ids"), step("forbidden")))
    failure(app.call("forbidden"), "access_denied")
    doc = plan(step("ids"), dict(step("read", user="$item"), each="$ids"))
    app.explain(doc)
    assert checked == []
    err = failure(app.run(doc), "access_denied")
    assert err.report.outcomes == ("completed", "failed")
    assert err.report.attempts == 1 and not seen
    assert set(checked) == {("user", "accounts", "v2")}
    assert asyncio.run(app.call("read", user="mine")) == 1
    assert seen == ["mine"]


def test_revocation_blocks_cached_program_queued_calls_and_memo_hits():
    allowed, seen = {1, 2}, []

    async def read(key: int) -> int:
        seen.append(key)
        allowed.clear()
        return key

    auth = grant({"read"}, lambda _, name, a: a["key"] in allowed)
    app = Toolplan(authorization=auth, limits=Limits(max_concurrency=1))
    app.register(read, read_only=True, policy=ReadPolicy("snapshot"))
    queued = app.compile(plan(dict(step("read", key="$item"), each=[1, 2])))
    err = failure(queued.run(), "access_denied")
    assert err.report.attempts == 1 and seen == [1]
    assert failure(queued.run(), "access_denied").report.attempts == 0
    allowed.add(1)
    doc = plan(step("read", key=1), dict(step("read", key="$read"), id="again"))
    assert failure(app.run(doc), "access_denied").report.attempts == 1
    assert seen == [1, 1]


@pytest.mark.parametrize("check", [lambda *_: 1, lambda *_: None, lambda *_: 1 / 0])
def test_invalid_predicate_fails_closed_without_dispatch(check):
    def read():
        pytest.fail("unauthorized dispatch")

    app = Toolplan(authorization=grant(["read"], check)).register(read, read_only=True)
    assert failure(app.call("read"), "access_denied").report.attempts == 0


def test_retry_budget_and_revocation_after_attempt_are_independent_of_logical_limit():
    seen, enabled = [], [True]

    async def read():
        seen.append("attempt")
        raise TimeoutError()

    binding = with_retries(native_bindings([read], reads={"read"})["read"], attempts=3)
    app = Toolplan(max_calls=1, limits=Limits(max_attempts=2)).bind(binding)
    assert failure(app.run(plan(step("read"))), "attempt_limit").report.attempts == 2
    assert len(seen) == 2

    def revoke(*_):
        enabled[0] = False

    auth = grant(["read"], lambda *_: enabled[0])
    raw = native_bindings([read], reads={"read"})["read"]
    app = Toolplan(authorization=auth).bind(with_retries(raw, attempts=3, on_retry=revoke))
    assert failure(app.call("read"), "access_denied").report.attempts == 1
    assert len(seen) == 3


def test_bulk_retries_count_each_attempt_and_bytes_once():
    rows = []

    def read(i: int) -> int:
        pytest.fail("unexpected fallback")

    def bulk(args):
        rows.append(args)
        if len(rows) == 1:
            raise TimeoutError()
        return [r["i"] for r in args]

    raw = native_bindings([read], reads={"read"})["read"]
    app = Toolplan(limits=Limits(max_attempts=2, max_return_bytes=5))
    app.bind(with_retries(replace(raw, bulk=bulk)), policy=ReadPolicy("frozen"))
    result = asyncio.run(app.run(plan(dict(step("read", i="$item"), each=[1, 2]))))
    assert result.value == [1, 2]
    assert result.report.attempts == len(rows) == 2
    assert result.report.returned_bytes == 5


def test_utf8_provider_bytes_accumulate_and_final_expanded_value_is_bounded():
    async def read(i: int) -> str:
        return "é"

    app = Toolplan(limits=Limits(max_return_bytes=7)).register(
        read, read_only=True, policy=ReadPolicy("fixed"))
    assert asyncio.run(app.call("read", i=1)) == "é"
    assert failure(app.run(plan(dict(step("read", i="$item"), each=[1, 2]))),
                   "byte_limit").report.returned_bytes == 8
    assert failure(app.run(plan(dict(step("read", i="$item"), each=[1, 1]))),
                   "byte_limit").report.returned_bytes == 4
    small = Toolplan(limits=Limits(max_return_bytes=3)).register(read, read_only=True)
    failure(small.call("read", i=1), "byte_limit")


def test_bound_across_groups_and_program_concurrency():
    peak = active = 0

    async def read(i: int):
        nonlocal peak, active
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0)
        active -= 1
        return i

    first = native_bindings([read], reads={"read"})["read"]
    bindings = {"read": first, "other": replace(first, name="other")}
    app = Toolplan(limits=Limits(max_concurrency=2)).bind(first).bind(bindings["other"])
    doc = plan(*[dict(step(name, i="$item"), each=[1, 2, 3]) for name in bindings])
    assert app.explain(doc)["concurrency"] == 2
    assert asyncio.run(app.run(doc)).report.attempts == 6
    assert peak == 2
    peak = 0
    program = Runtime(bindings, limits=Limits(max_concurrency=1)).compile(doc)
    assert asyncio.run(program.run()).report.attempts == 6
    assert peak == 1


def test_bound_program_also_enforces_host_limits_and_access():
    async def read(i: int):
        return i

    tools = native_bindings([read], reads={"read"})
    auth = grant(["read"], lambda a, n, args: args["i"] > 0)
    runtime = Runtime(tools, limits=Limits(max_attempts=1), authorization=auth)
    with pytest.raises(Denied):
        asyncio.run(runtime.compile(plan(step("read", i=0))).run())
    doc = plan(dict(step("read", i="$item"), each=[1, 2]), width=1)
    with pytest.raises(LimitExceeded) as err:
        asyncio.run(runtime.compile(doc).run())
    assert err.value.report.attempts == 1


def test_blocking_sync_provider_is_off_loop_deadline_stops_future_dispatch():
    started, release, finished = Event(), Event(), Event()
    threads, effects = [], []

    def stalled():
        threads.append(get_ident())
        started.set()
        release.wait(3)
        finished.set()

    def after():
        effects.append("unsafe")

    async def exercise():
        app = Toolplan(limits=Limits(timeout_s=.15)).register(stalled, read_only=True)
        app.register(after)
        try:
            with pytest.raises(ToolplanError) as err:
                await app.run(plan(step("stalled"), step("after")))
            assert err.value.code == "deadline_exceeded"
            assert err.value.report.outcomes == ("failed", "skipped")
            assert started.is_set() and not finished.is_set()
            assert threads[0] != get_ident() and not effects
        finally:
            release.set()

    asyncio.run(exercise())
    assert finished.is_set() and not effects


def test_cancellation_stays_cancellation_and_preserves_known_effects():
    entered = asyncio.Event()
    effects = []

    async def first():
        effects.append("first")

    async def second():
        effects.append("second")
        entered.set()
        await asyncio.Event().wait()

    async def exercise():
        app = Toolplan().register(first).register(second)
        task = asyncio.create_task(app.run(plan(step("first"), step("second"),
                                                dict(step("first"), id="third"))))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as err:
            await task
        assert err.value.report.outcomes == ("completed", "unknown", "skipped")
        assert err.value.report.writes == (0, 1, 2)
        assert err.value.report.attempts == 2

    asyncio.run(exercise())
    assert effects == ["first", "second"]


def test_unwrapped_lost_reply_malformed_ack_and_invalid_read_block_dependents():
    effects = []

    def first():
        effects.append("first")

    def second() -> int:
        effects.append("second")
        if len(effects) == 2:
            raise TimeoutError("private-token")
        return "bad acknowledgement"

    def malformed() -> int:
        return "invalid"

    def after():
        effects.append("after")

    app = Toolplan().register(first).register(second).register(after).register(malformed, read_only=True)
    for _ in range(2):
        err = failure(app.run(plan(step("first"), step("second"), step("after"))), "outcome_unknown")
        assert err.report.outcomes == ("completed", "unknown", "skipped")
        assert err.report.writes == (0, 1, 2)
        assert "private" not in json.dumps(err.to_dict())
    err = failure(app.run(plan(step("first"), step("malformed"), step("after"))), "invalid_output")
    assert err.report.outcomes == ("completed", "failed", "skipped")
    assert err.report.writes == (0, 2)
    assert effects == ["first", "second", "first", "second", "first"]


def test_explicit_provider_idempotency_protects_lost_ack_and_retries_keep_identity():
    ledger, attempts, notifications = {}, [], []

    def commit(request_id: str) -> int:
        attempts.append(request_id)
        if request_id not in ledger:
            ledger[request_id] = 7
            raise TimeoutError("ack lost")
        return ledger[request_id]

    def notify(receipt: int):
        notifications.append(receipt)

    raw = native_bindings([commit], reads=set())["commit"]
    with pytest.raises(ValueError, match="required string"):
        with_retries(raw, idempotency_key="missing")
    app = Toolplan().bind(with_retries(raw, idempotency_key="request_id")).register(notify)
    result = asyncio.run(app.run(plan(step("commit", request_id="host-42"),
                                      step("notify", receipt="$commit"))))
    assert attempts == ["host-42"] * 2 and ledger == {"host-42": 7}
    assert notifications == [7] and result.report.attempts == 3
    assert result.report.outcomes == ("completed", "completed")
    err = failure(app.call("commit", request_id=""), "execution_failed")
    assert err.report.attempts == 0


def test_exhausted_retry_budget_never_downgrades_uncertain_write():
    ledger = []

    async def commit(request_id: str):
        ledger.append(request_id)
        raise TimeoutError()

    raw = native_bindings([commit], reads=set())["commit"]
    app = Toolplan(limits=Limits(max_attempts=1)).bind(with_retries(raw, idempotency_key="request_id"))
    err = failure(app.call("commit", request_id="key"), "outcome_unknown")
    assert ledger == ["key"] and err.report.outcomes == ("unknown",)


def test_reports_and_serialized_traces_omit_identifiers_and_payloads():
    async def read(secret: str) -> str:
        return secret

    auth = grant(["private_tool"], lambda *_: True)
    read.__name__ = "private_tool"
    app = Toolplan(authorization=auth).register(read, read_only=True)
    doc = plan(dict(step("private_tool", secret="private-payload"), id="private_step"))
    result = asyncio.run(app.run(doc))
    assert result.to_dict().keys() == {"version", "value", "operations"}
    receipt = result.to_dict(trace=True)
    Draft202012Validator(schema("result")).validate(receipt)
    public = json.dumps([receipt["report"], receipt["trace"], repr(auth), repr(result)])
    assert "private" not in public and "revision-12" not in public
    err = failure(app.call("private_tool", secret={"private_token": "secret"}), "invalid_arguments")
    assert "private" not in json.dumps(err.to_dict())


def test_mcp_http_authorization_change_blocks_a_dependent_write_before_rpc():
    from toolplan.bridge import connect_http, loopback

    effects = []
    enabled = [True]

    async def read() -> dict[str, int]:
        enabled[0] = False
        return {"id": 2}

    async def save(key: int) -> dict[str, int]:
        effects.append(key)
        return {"id": key}

    async def exercise():
        async with loopback([read, save]) as url, connect_http(url) as bridge:
            permitted = {"read", "save"}
            auth = grant(permitted, lambda a, name, args: enabled[0])
            app = Toolplan(authorization=auth).register_mcp(bridge, allowed=permitted, reads={"read"})
            prepared = app.compile(plan(step("read"), step("save", key="$read.id")))
            with pytest.raises(ToolplanError) as err:
                await prepared.run()
            assert err.value.code == "access_denied"
            assert err.value.report.outcomes == ("completed", "failed")
            assert err.value.report.attempts == bridge.counts["tools/call"] == 1
            with pytest.raises(ToolplanError):
                await app.call("save", key=3)
            assert bridge.counts["tools/call"] == 1 and not effects

    asyncio.run(exercise())


def test_denial_after_push_selection_prevents_provider_calls():
    current = ["v1"]

    def supports(output):
        current[0] = "v2"
        return True

    def unexpected(*args, **kwargs):
        pytest.fail("unexpected provider dispatch")

    def read(i: int) -> dict[str, int]:
        unexpected()

    policy = ReadPolicy("v1", push=unexpected, supports=supports)
    auth = Authorization("u", {"read"}, "r", "v1", lambda auth, *_: current[0] == auth.snapshot)
    app = Toolplan(authorization=auth).register(read, read_only=True, policy=policy)
    doc = plan(dict(step("read", i="$item"), each=[1, 2, 3]), output={"source": "read", "select": "i"})
    assert failure(app.run(doc), "access_denied").report.attempts == 0


def test_timeout_while_waiting_for_write_ack_preserves_earlier_commit():
    effects = []

    async def commit():
        effects.append("commit")

    async def stalled():
        effects.append("sent")
        await asyncio.Event().wait()

    app = Toolplan(limits=Limits(timeout_s=.1)).register(commit).register(stalled)
    err = failure(app.run(plan(step("commit"), step("stalled"), dict(step("commit"), id="last"))),
                  "outcome_unknown")
    assert effects == ["commit", "sent"]
    assert err.report.outcomes == ("completed", "unknown", "skipped")
    assert err.report.attempts == 2


def test_malformed_resolved_argument_marks_failed_before_next_dispatch():
    effects = []

    async def first():
        effects.append("created")
        return {"id": "string"}

    async def save(id: int):
        effects.append("invalid")

    app = Toolplan().register(first).register(save)
    err = failure(app.run(plan(step("first"), step("save", id="$first.id"),
                               dict(step("first"), id="last"))), "execution_failed")
    assert err.report.outcomes == ("completed", "failed", "skipped")
    assert effects == ["created"] and err.report.attempts == 1


def test_fast_input_validation_never_skips_constraints_or_extra_keys():
    from typing import Annotated
    from pydantic import Field

    def read(i: Annotated[int, Field(ge=5)]):
        pytest.fail("schema check bypassed")

    def plain(i: int):
        pytest.fail("schema check bypassed")

    app = Toolplan().register(read, read_only=True).register(plain, read_only=True)
    failure(app.call("read", i=3), "invalid_arguments")
    for args in ({"i": True}, {"i": 7, "unknown": 9}, {"other": 1}, {"i": "7"}):
        failure(app.call("plain", **args), "invalid_arguments")


def test_provider_can_confirm_no_effect_and_later_steps_stay_skipped():
    def reject():
        raise WriteRejected("private reason")

    app = Toolplan().register(reject)
    err = failure(app.run(plan(step("reject"), dict(step("reject"), id="next"))), "execution_failed")
    assert err.report.outcomes == ("failed", "skipped")
    assert err.report.attempts == 1 and "private" not in json.dumps(err.to_dict())


def test_stage_preflight_and_parallel_group_outcomes():
    done = asyncio.Event()

    async def first():
        done.set()
        return 1

    async def second():
        await done.wait()
        raise ValueError()

    def app(auth):
        return Toolplan(authorization=auth).register(first, read_only=True).register(second, read_only=True)

    doc = plan(step("first"), step("second"))
    scope = grant(["first", "second"], lambda _, name, args: name == "first")
    err = failure(app(scope).run(doc), "access_denied")
    assert err.report.outcomes == ("skipped", "failed") and not done.is_set()
    err = failure(app(None).run(doc), "execution_failed")
    assert err.report.outcomes == ("completed", "failed") and done.is_set()
