"""Phase 5 disposable two-line checkout. All balances are units, never real payments.

A single host-selected order owns one SQLite file. Its event journal and stock
changes commit in the same transaction. Unknown acknowledgements stop execution.
Only a fresh runtime with a checked journal can submit a missing suffix.
"""

import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from toolplan import Authorization, Limits, ReadPolicy, Toolplan, ToolplanError, WriteRejected
from toolplan.tokens import ENCODING_NAME, replay
from .provenance import fingerprint


PROMPT = ("Read stock for SKUs 1 and 2 in order, reserve the fixed basket of 2 and 3 units "
          "using those rows, confirm the returned ticket and reread both SKUs. "
          "Return the two final stock records in order.")
BASKET = {1: 2, 2: 3}
SCHEMA = """
CREATE TABLE stock(sku INTEGER PRIMARY KEY, available INTEGER NOT NULL CHECK(available >= 0),
                   held INTEGER NOT NULL CHECK(held >= 0), sold INTEGER NOT NULL CHECK(sold >= 0),
                   revision INTEGER NOT NULL);
INSERT INTO stock VALUES (1, 10, 0, 0, 0), (2, 20, 0, 0, 0);
CREATE TABLE ledger(seq INTEGER PRIMARY KEY, action TEXT NOT NULL, sku INTEGER NOT NULL,
                    units INTEGER NOT NULL CHECK(units > 0), UNIQUE(action, sku));
"""

# Independent hand-calculated oracle. Rows are sku, available, held, sold, revision.
INITIAL = [[1, 10, 0, 0, 0], [2, 20, 0, 0, 0]]
RACED = [[1, 9, 0, 1, 1], [2, 20, 0, 0, 0]]
HELD = [[1, 8, 2, 0, 1], [2, 17, 3, 0, 1]]
FINAL = [[1, 8, 0, 2, 2], [2, 17, 0, 3, 2]]
RESERVES = [["reserve", 1, 2], ["reserve", 2, 3]]
EFFECTS = RESERVES + [["confirm", 1, 2], ["confirm", 2, 3]]
FIELDS = ("sku", "available", "held", "sold", "revision")
ANSWER = [dict(zip(FIELDS, row, strict=True)) for row in FINAL]
C, F, U, S = "completed", "failed", "unknown", "skipped"
# Expected public code, ordered step outcomes, durable stock and journal before recovery.
CASES = {
    "success": (None, [C, C, C, C], FINAL, EFFECTS),
    "concurrent_sale": ("execution_failed", [C, F, S, S], RACED, [["sale", 1, 1]]),
    "short_batch": ("invalid_output", [F, S, S, S], INITIAL, []),
    "rollback": ("execution_failed", [C, F, S, S], INITIAL, []),
    "reserve_timeout": ("outcome_unknown", [C, U, S, S], HELD, RESERVES),
    "confirm_timeout": ("outcome_unknown", [C, C, U, S], FINAL, EFFECTS),
}
READ = {"tool": "stock", "args": {"sku": "$item"}, "each": [1, 2]}
STEPS = [dict(READ, id="before"),
         {"id": "hold", "tool": "reserve", "args": {"rows": "$before"}},
         {"id": "sale", "tool": "confirm", "args": {"ticket": "$hold.ticket"}},
         dict(READ, id="after")]
CALLS = ["stock_batch", "reserve", "confirm", "stock_batch"]


def require(condition, reason):
    if not condition:
        raise AssertionError(reason)


def audit(path, stock, ledger):
    """Verify actual balances and every ordered effect through a separate read-only connection."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        balances = [list(r) for r in db.execute(
            "SELECT sku, available, held, sold, revision FROM stock ORDER BY sku")]
        events = [list(r) for r in db.execute("SELECT action, sku, units FROM ledger ORDER BY seq")]
        require(db.execute("PRAGMA integrity_check").fetchone() == ("ok",), "SQLite integrity")
    require(balances == stock, "Unexpected balances or revisions")
    require(events == ledger, "Missing, duplicated or out-of-order effect")
    return {"balances": balances, "ledger": events, "row_effects": len(events),
            "order_effects": len({row[0] for row in events if row[0] != "sale"})}


def competing_sale(path):
    """An independent checkout commits after the read snapshot and before reserve."""
    with closing(sqlite3.connect(path, timeout=1)) as other, other:
        other.execute("UPDATE stock SET available=available-1, sold=sold+1, revision=revision+1 "
                      "WHERE sku=1")
        other.execute("INSERT INTO ledger(action,sku,units) VALUES ('sale',1,1)")


class Checkout:
    def __init__(self, db, path, case):
        self.db, self.path, self.case = db, path, case
        self.calls = []

    def _stock(self, sku):
        row = self.db.execute("SELECT * FROM stock WHERE sku=?", (sku,)).fetchone()
        return dict(zip(FIELDS, row, strict=True))

    async def stock(self, sku: int) -> dict[str, int]:
        self.calls.append("stock")
        return self._stock(sku)

    async def batch(self, rows):
        self.calls.append("stock_batch")
        snapshot = [self._stock(row["sku"]) for row in rows]
        if self.case == "concurrent_sale":
            await asyncio.to_thread(competing_sale, self.path)
        if self.case == "short_batch":
            return snapshot[:1]
        return snapshot

    async def reserve(self, rows: list[dict[str, int]]) -> dict[str, int]:
        self.calls.append("reserve")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if (rows != [self._stock(sku) for sku in BASKET]
                    or self.db.execute("SELECT 1 FROM ledger WHERE action='reserve'").fetchone()):
                raise WriteRejected("Conflict or existing reservation")
            for sku, units in BASKET.items():
                changed = self.db.execute(
                    "UPDATE stock SET available=available-?, held=held+?, revision=revision+1 "
                    "WHERE sku=? AND available>=?", (units, units, sku, units))
                if not changed.rowcount:
                    raise WriteRejected("Insufficient stock")
                self.db.execute("INSERT INTO ledger(action,sku,units) VALUES ('reserve',?,?)",
                                (sku, units))
                if self.case == "rollback" and sku == 1:
                    raise WriteRejected("Reject after the first line, rolling back both tables")
        if self.case == "reserve_timeout":
            raise TimeoutError("Reservation acknowledgement lost after commit")
        return {"ticket": 1}

    async def confirm(self, ticket: int) -> dict[str, int]:
        self.calls.append("confirm")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if ticket != 1 or self.order_state() != "held":
                raise WriteRejected("No pending reservation for this ticket")
            for sku, units in BASKET.items():
                changed = self.db.execute(
                    "UPDATE stock SET held=held-?, sold=sold+?, revision=revision+1 "
                    "WHERE sku=? AND held=?", (units, units, sku, units))
                if not changed.rowcount:
                    raise WriteRejected("Inconsistent hold")
                self.db.execute("INSERT INTO ledger(action,sku,units) VALUES ('confirm',?,?)",
                                (sku, units))
        if self.case == "confirm_timeout":
            raise TimeoutError("Confirmation acknowledgement lost after commit")
        return {"ticket": ticket}

    def order_state(self):
        events = list(self.db.execute("SELECT action, sku, units FROM ledger ORDER BY seq"))
        holds = [("reserve", sku, qty) for sku, qty in BASKET.items()]
        sales = [("confirm", sku, qty) for sku, qty in BASKET.items()]
        if events == holds:
            return "held"
        if events == holds + sales:
            return "confirmed"
        return "unrecognized"

    def resume_steps(self):
        # Only the durable order journal, never the injected fault name, directs recovery.
        state = self.order_state()
        if state == "held":
            return [dict(STEPS[2], args={"ticket": 1}), STEPS[-1]]
        if state == "confirmed":
            return [STEPS[-1]]
        raise RuntimeError("Incomplete or contradictory journal. Require manual reconciliation.")

    def session(self, names):
        def allowed(_, name, args):
            if name == "stock":
                return args["sku"] in BASKET
            if name == "reserve":
                return [row.get("sku") for row in args["rows"]] == list(BASKET)
            return name == "confirm" and args["ticket"] == 1

        grant = Authorization("fixture", set(names), "one-order", "basket-v1", allowed)
        app = Toolplan(authorization=grant, max_calls=6,
                       limits=Limits(timeout_s=5, max_attempts=4, max_concurrency=1))
        app.register(self.stock, read_only=True, policy=ReadPolicy("between-writes"),
                     bulk=self.batch, bulk_limit=2, correlate=lambda a, v: a["sku"] == v["sku"])
        app.register(self.reserve).register(self.confirm)
        return app.session(names)


def exchange(tools, waves):
    return {"tools": tools, "waves": waves, "tokens": replay(PROMPT, tools, waves, ANSWER)}


async def compact(provider, steps, expected):
    code, outcomes, balances, ledger = expected
    async with provider.session({step["tool"] for step in steps}) as task:
        request = task.compact({"version": "1", "steps": steps, "output": {"source": "after"},
                                "concurrency": 1})
        observed, page = None, None
        try:
            page = await task.run(request)
        except ToolplanError as exc:
            observed = exc.code
        require(observed == code, "Unexpected compact result status")
        report = task.last_report.to_dict()
        require(report["outcomes"] == outcomes, "Wrong step order or unsafe continuation")
        require(report["writes"] == [i for i, s in enumerate(steps) if s["tool"] != "stock"],
                "Incorrect write boundaries")
        calls = CALLS[-len(steps):][:len(outcomes) - outcomes.count(S)]
        require(provider.calls == calls and len(calls) == report["attempts"], "Dispatch mismatch")
        result = {"code": observed, "report": report, "calls": calls,
                  "state": audit(provider.path, balances, ledger)}
        if code is None:
            require(page["value"] == ANSWER and not page["truncated"], "Wrong post-checkout read")
            if steps == STEPS:
                result["replay"] = exchange(task.tools(), [[["plan", request, page]]])
        return result


async def direct(provider):
    """Six sequential literal SDK calls. Each independent read pair shares one model turn."""
    reports, waves = [], []
    async with provider.session({"stock", "reserve", "confirm"}) as task:
        async def wave(name, args):
            calls = []
            for arg in args:
                page = await task.call(name, **arg)
                report = task.last_report.to_dict()
                require(report["outcomes"] == [C] and report["attempts"] == 1
                        and not page["truncated"], "Invalid literal dispatch")
                reports.append(report)
                calls.append([name, arg, page])
            waves.append(calls)
            return [call[2]["value"] for call in calls]

        skus = [{"sku": 1}, {"sku": 2}]
        before = await wave("stock", skus)
        hold, = await wave("reserve", [{"rows": before}])
        await wave("confirm", [{"ticket": hold["ticket"]}])
        require(await wave("stock", skus) == ANSWER, "Direct answer mismatch")
        require(provider.calls == ["stock", "stock", "reserve", "confirm", "stock", "stock"],
                "Unexpected literal provider work")
        return {"calls": provider.calls, "reports": reports, "state": audit(provider.path, FINAL, EFFECTS),
                "replay": exchange(task.tools("direct"), waves)}


async def run_case(path, case):
    """One fresh file per scenario. A restart discards the connection and all SDK objects."""
    with closing(sqlite3.connect(path, timeout=1)) as db:
        db.executescript(SCHEMA)
        provider = Checkout(db, path, case)
        if case == "direct":
            return await direct(provider)
        result = await compact(provider, STEPS, CASES[case])
    if result["code"] == "outcome_unknown":
        with closing(sqlite3.connect(path, timeout=1)) as reopened:
            restarted = Checkout(reopened, path, "recovered")
            steps = restarted.resume_steps()
            result["recovery"] = await compact(restarted, steps, (None, [C] * len(steps), FINAL, EFFECTS))
    return result


async def capture(*, progress=None):
    """One diagnostic per fixed scenario. No live model, sleeps or speed ranking."""
    cases = {}
    with TemporaryDirectory(prefix="toolplan-checkout-") as tmp:
        for name in (*CASES, "direct"):
            if progress:
                progress({"cases": cases, "active": name})
            async with asyncio.timeout(5):
                cases[name] = await run_case(Path(tmp) / f"{name}.sqlite", name)
    return {
        "revision": "basket-v1", "sqlite": sqlite3.sqlite_version,
        "seed_sha256": fingerprint([SCHEMA, BASKET]), "prompt": PROMPT, "answer": ANSWER,
        "scope": "One disposable order, ticket 1, SKUs 1 and 2. Two write tools and one stock read.",
        "initial": INITIAL, "basket_units": [2, 3], "balance_columns": list(FIELDS),
        "ledger_columns": ["action", "sku", "units"], "cases": cases,
        "encoding": ENCODING_NAME, "coverage": "Fresh success replays only. No inference or billing.",
        "method": "Six compact workflows plus one literal control and two journal-directed suffixes. "
                  "Separate read-only balance and ledger checks. Restart replaces connection and SDK "
                  "in the same process. Lost replies are exceptions raised after durable commit.",
    }
