"""Page size, result integrity and authorization boundaries. No model required."""

from concurrent.futures import ThreadPoolExecutor
import json
import math

import pytest

from toolplan.pages import PageError, PageLimits, PageStore


def store(*, limits=None, principal="p-private", session="s-private", snapshot="db-private",
          clock=lambda: 100.0):
    return PageStore(limits or PageLimits(max_items=2), principal=principal, session=session,
                     snapshot=snapshot, clock=clock)


def fails(code, operation, *args, **kwargs):
    with pytest.raises(PageError) as err:
        operation(*args, **kwargs)
    assert err.value.code == code and str(err.value) == code


def bounded(result, max_bytes):
    assert len(json.dumps(result).encode("utf-8")) <= max_bytes
    assert len(json.dumps(result, ensure_ascii=False, separators=(",", ":"),
                          sort_keys=True, allow_nan=False).encode("utf-8")) <= max_bytes
    assert "private" not in json.dumps(result)
    assert result["source"] == "t1@v2"
    assert result["truncated"] is ("next" in result)


@pytest.mark.parametrize("value", [None, False, 0, 1.2, "", "🛠️ tool data", [], [2, 2], {"rows": []}])
def test_complete_envelope_is_compact_and_detached(value):
    pages = store()
    result = pages.publish(value, source="t1@v2")
    assert result == {"source": "t1@v2", "value": value, "truncated": False}
    bounded(result, 4096)
    if isinstance(value, (list, dict)):
        assert result["value"] is not value


def test_list_pages_preserve_order_repeats_and_detach_provider_and_model_mutations():
    pages = store()
    rows = [{"id": i} for i in (9, 9, 1, 3, 9)]
    part = pages.publish(rows, source="t1@v2")
    bounded(part, 4096)
    assert part["value"] == rows[:2] and part["start"] == 0 and part["total"] == 5
    rows[2]["id"] = 999
    part["value"].clear()
    token = part["next"]
    part = pages.page(token)
    assert part["start"] == 2 and part["value"] == [{"id": 1}, {"id": 3}]
    assert part["next"] != token
    fails("invalid_handle", pages.page, token)
    part = pages.page(part["next"])
    bounded(part, 4096)
    assert part == {"value": [{"id": 9}], "total": 5, "start": 4,
                    "truncated": False, "source": "t1@v2"}


@pytest.mark.parametrize(("value", "kind"), [
    ([{"key": "💼\n\"\\", "id": i} for i in range(40)], "items"),
    ("A\r\n€\t🚀\\\"" * 120, "text"),
    ({"a": [1, 2], "detail": "🧭\\\"" * 80}, "json"),
    ([{"a": 1}, {"code": "\n\"" * 600}, None], "json"),
    ([1, 1, "note" * 300, "🏞️"], "json"),
])
def test_lossless_page_progress_and_wire_limits(value, kind):
    pages = store(limits=PageLimits(max_bytes=192, max_items=3))
    part = pages.publish(value, source="t1@v2")
    combined = [] if kind == "items" else ""
    total = part["total"]
    assert part["truncated"]
    while True:
        bounded(part, 192)
        assert part["total"] == total and part["start"] == len(combined)
        assert bool(part["value"])
        if kind == "items":
            assert isinstance(part["value"], list) and len(part["value"]) <= 3
        assert part.get("format") == ("json" if kind == "json" else None)
        combined += part["value"]
        assert len(combined) <= total
        if not part["truncated"]:
            break
        part = pages.page(part["next"])
    assert len(combined) == total
    assert (json.loads(combined) if kind == "json" else combined) == value


def test_handle_scope_does_not_cross_sessions_principals_snapshots_or_stores():
    pages = store()
    token = pages.publish([1, 2, 3], source="t1@v2")["next"]
    for stranger in (store(), store(principal="another"), store(session="other"),
                     store(snapshot="new")):
        fails("invalid_handle", stranger.page, token)
    for invalid in [b"token", [], {}, None, 3, True, "", token + "0", token[:-1]]:
        fails("invalid_handle", pages.page, invalid)
    assert pages.page(token)["value"] == [3]


@pytest.mark.parametrize("value", ["x" * 180, list(range(47))])
def test_last_page_reuses_available_handle_bytes_to_avoid_extra_turn(value):
    pages = store(limits=PageLimits(max_bytes=192, max_items=100))
    first = pages.publish(value, source="t1@v2")
    last = pages.page(first["next"])
    bounded(first, 192)
    bounded(last, 192)
    assert not last["truncated"] and first["value"] + last["value"] == value
    assert len(last["value"]) > len(first["value"])


def test_absolute_expiry_is_not_extended_and_reclaims_storage():
    now = [10.0]
    pages = store(clock=lambda: now[0], limits=PageLimits(max_items=1, ttl_s=3, max_open=1))
    first = pages.publish([1, 2, 3], source="t1@v2")
    now[0] = 12.99
    second = pages.page(first["next"])
    now[0] = 13.0
    fails("invalid_handle", pages.page, second["next"])
    assert pages.publish([1, 2, 3], source="t1@v2")["truncated"]


def test_denial_revokes_every_outstanding_handle_even_after_access_is_restored():
    current = ["db-private"]
    pages = store()
    sensitive = pages.publish([1, 2, 3], source="t1@v2",
                              check=lambda: current[0] == "db-private")["next"]
    sibling = pages.publish([1, 2, 3], source="t1@v2")["next"]
    current[0] = "changed"
    fails("access_denied", pages.page, sensitive)
    current[0] = "db-private"
    fails("invalid_handle", pages.page, sensitive)
    fails("invalid_handle", pages.page, sibling)


def test_expiry_rechecked_after_authorization_callback():
    clock = [1]
    calls = []

    def allowed():
        calls.append(1)
        if len(calls) == 2:
            clock[0] += 600
        return True

    pages = store(clock=lambda: clock[0])
    token = pages.publish([1, 2, 3], source="t1@v2", check=allowed)["next"]
    fails("invalid_handle", pages.page, token)
    assert len(calls) == 2


def test_authorization_requires_explicit_true_and_never_exposes_provider_error():
    async def async_check():
        return True

    def broken():
        raise ValueError("private grant details")

    pages = store()
    for check in (async_check, broken, lambda: False, lambda: 1, lambda: None):
        fails("access_denied", pages.publish, "private", source="t1@v2", check=check)


def test_clear_and_close_prevent_handle_reuse():
    pages = store()
    token = pages.publish([1, 2, 3], source="t1@v2")["next"]
    pages.clear()
    fails("invalid_handle", pages.page, token)
    next_token = pages.publish([1, 2, 3], source="t1@v2")["next"]
    pages.close()
    pages.clear()
    pages.close()
    fails("session_closed", pages.page, next_token)
    fails("session_closed", pages.publish, True, source="t1@v2")


def test_storage_bounds_reject_new_results_without_evicting_valid_ones():
    pages = store(limits=PageLimits(max_items=2, max_stored_bytes=9))
    result = pages.publish([1, 2, 3], source="t1@v2")
    fails("page_limit", pages.publish, [9, 9, 9], source="t1@v2")
    assert pages.publish([9], source="t1@v2")["value"] == [9]
    assert pages.page(result["next"])["value"] == [3]
    assert pages.publish([9, 9, 9], source="t1@v2")["truncated"]
    sessions = store(limits=PageLimits(max_items=1, max_open=1))
    first = sessions.publish([1, 2], source="t1@v2")
    fails("page_limit", sessions.publish, [3, 4], source="t1@v2")
    assert sessions.page(first["next"])["value"] == [2]
    assert sessions.publish([3, 4], source="t1@v2")["truncated"]


def test_concurrent_claims_do_not_duplicate_handles():
    pages = store()
    token = pages.publish([1, 2, 3, 4, 5], source="t1@v2")["next"]

    def claim(_):
        try:
            return pages.page(token)
        except PageError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(claim, range(10)))
    assert replies.count("invalid_handle") == 9
    winner, = [reply for reply in replies if isinstance(reply, dict)]
    assert winner["value"] == [3, 4]
    assert pages.page(winner["next"])["value"] == [5]


def test_result_and_access_witness_share_storage_until_final_page_or_expiry():
    now = [1]
    pages = store(limits=PageLimits(max_items=1, max_stored_bytes=24, ttl_s=10),
                  clock=lambda: now[0])

    def publish(size):
        # The result uses nine serialized bytes, in addition to its witness.
        return pages.publish([1, 2, 3], source="t1@v2", check=lambda: True, witness_bytes=size)

    fails("page_limit", publish, 16)
    first = publish(3)
    second = publish(3)
    fails("page_limit", publish, 0)
    middle = pages.page(first["next"])
    fails("page_limit", publish, 0)
    assert not pages.page(middle["next"])["truncated"]
    fails("page_limit", publish, 4)
    assert publish(3)["truncated"]
    # Complete values never retain a callback or its arguments.
    assert pages.publish(42, source="t1@v2", witness_bytes=24)["value"] == 42
    now[0] += 10
    assert publish(15)["truncated"]
    fails("invalid_handle", pages.page, second["next"])
    pages.clear()
    assert publish(15)["truncated"]


@pytest.mark.parametrize("size", [-1, True, 1.0, "5"])
def test_invalid_witness_cannot_reduce_storage_accounting(size):
    with pytest.raises(ValueError, match="witness_bytes"):
        store().publish([1, 2, 3], source="t1@v2", witness_bytes=size)


@pytest.mark.parametrize("invalid", [0, -1, True, "5", math.inf, math.nan])
def test_positive_limits_are_strict(invalid):
    for field in ("max_bytes", "max_items", "max_stored_bytes", "max_open", "ttl_s"):
        with pytest.raises(ValueError):
            PageLimits(**{field: invalid})


def test_invalid_inputs_and_oversized_metadata_cannot_leak_payloads():
    pages = store(limits=PageLimits(max_bytes=128))
    for value in ([math.nan], {"bad": math.inf}, object(), "\ud800"):
        fails("invalid_output", pages.publish, value, source="t1@v2")
    fails("page_limit", pages.publish, [1, 2], source="x" * 130)
    with pytest.raises(ValueError):
        PageLimits(max_bytes=127)
    with pytest.raises(ValueError):
        pages.publish([], source="")
