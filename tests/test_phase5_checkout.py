"""Contract probes for a disposable local checkout, independent of the scored capture."""

import asyncio
from contextlib import closing
import sqlite3

import pytest

from scale import phase5_checkout as checkout
from toolplan import ToolplanError, WriteRejected


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "basket.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(checkout.SCHEMA)
        yield checkout.Checkout(db, path, "unit")


def test_host_scope_denies_foreign_ticket_wrong_order_and_unknown_sku(ledger):
    async def check():
        async with ledger.session({"stock", "reserve", "confirm"}) as task:
            for name, args in (("stock", {"sku": 3}), ("confirm", {"ticket": 2}),
                               ("reserve", {"rows": [{"sku": 2}, {"sku": 1}]})):
                with pytest.raises(ToolplanError) as exc:
                    await task.call(name, **args)
                assert exc.value.code == "access_denied"
                assert task.last_report.attempts == 0

    asyncio.run(check())
    assert ledger.calls == []
    checkout.audit(ledger.path, checkout.INITIAL, [])


def test_short_read_is_not_retried_or_fed_to_reserve(ledger):
    ledger.case = "short_batch"

    async def check():
        async with ledger.session({"stock", "reserve"}) as task:
            request = task.compact({"version": "1", "steps": checkout.STEPS[:2],
                                    "output": {"source": "hold"}})
            with pytest.raises(ToolplanError) as exc:
                await task.run(request)
            assert exc.value.code == "invalid_output"
            assert task.last_report.outcomes == ("failed", "skipped")

    asyncio.run(check())
    assert ledger.calls == ["stock_batch"]
    checkout.audit(ledger.path, checkout.INITIAL, [])


@pytest.mark.parametrize("scenario", ["concurrent_sale", "rollback"])
def test_confirmed_rejections_leave_no_reservation(ledger, scenario):
    ledger.case = scenario

    async def check():
        rows = await ledger.batch([{"sku": 1}, {"sku": 2}])
        assert rows[0]["available"] == 10
        with pytest.raises(WriteRejected):
            await ledger.reserve(rows)

    asyncio.run(check())
    assert not ledger.db.in_transaction
    if scenario == "concurrent_sale":
        checkout.audit(ledger.path, checkout.RACED, [["sale", 1, 1]])
    else:
        checkout.audit(ledger.path, checkout.INITIAL, [])


def test_recovery_refuses_unrecognized_or_incomplete_journal(ledger):
    with pytest.raises(RuntimeError):
        ledger.resume_steps()
    with ledger.db:
        ledger.db.execute("INSERT INTO ledger(action,sku,units) VALUES ('reserve',1,2)")
    with pytest.raises(RuntimeError):
        ledger.resume_steps()
    with pytest.raises(AssertionError, match="effect"):
        checkout.audit(ledger.path, checkout.INITIAL, [])


@pytest.mark.parametrize("fault,resume", [
    ("reserve_timeout", ["confirm", "stock_batch"]),
    ("confirm_timeout", ["stock_batch"]),
])
def test_unknown_effect_recovers_only_outstanding_steps(tmp_path, fault, resume):
    result = asyncio.run(checkout.run_case(tmp_path / "order.sqlite", fault))
    assert result["code"] == "outcome_unknown"
    assert "unknown" in result["report"]["outcomes"]
    recovered = result["recovery"]
    assert recovered["calls"] == resume
    assert result["calls"] + recovered["calls"] == checkout.CALLS
    assert recovered["state"]["balances"] == checkout.FINAL
    assert recovered["state"]["row_effects"] == 4
    assert recovered["state"]["order_effects"] == 2


def test_compact_and_literal_success_keep_order_with_identical_effects(tmp_path):
    compact = asyncio.run(checkout.run_case(tmp_path / "compact.sqlite", "success"))
    direct = asyncio.run(checkout.run_case(tmp_path / "literal.sqlite", "direct"))
    assert compact["state"] == direct["state"]
    assert compact["state"]["ledger"] == checkout.EFFECTS
    assert compact["report"]["attempts"] == 4 and len(direct["calls"]) == 6
    assert compact["report"]["writes"] == [1, 2]
    assert compact["replay"]["tokens"]["model_turns"] == 2
    assert direct["replay"]["tokens"]["model_turns"] == 5


def test_already_confirmed_order_cannot_be_reconfirmed(ledger):
    async def check():
        rows = await ledger.batch([{"sku": 1}, {"sku": 2}])
        ticket = await ledger.reserve(rows)
        await ledger.confirm(**ticket)
        with pytest.raises(WriteRejected):
            await ledger.confirm(**ticket)
        with pytest.raises(WriteRejected):
            await ledger.reserve([await ledger.stock(sku) for sku in (1, 2)])

    asyncio.run(check())
    checkout.audit(ledger.path, checkout.FINAL, checkout.EFFECTS)
