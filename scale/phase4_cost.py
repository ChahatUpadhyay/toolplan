"""Offline Phase 3 vs Phase 4 model interface diagnostic. No inference or network.

The replay charges full fresh inputs, including every page and repeated catalog.
Execution includes warm plan expansion and validation, dispatch, output shaping and
all requested continuations. Each arm uses a separate in-memory provider and SDK.
"""

import argparse
import asyncio
from base64 import urlsafe_b64encode
from collections import Counter
from contextlib import contextmanager
from importlib import util
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import random
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter_ns
from typing import Any
from unittest.mock import patch
import zipfile

import tiktoken

import toolplan
from toolplan import fixtures
from toolplan.runtime import Plan
from toolplan.tokens import ENCODING_NAME, transcript
from .baseline import ROOT
from .contract_cost import BRIEF, PROMPTS, TOOL
from .provenance import fingerprint, sha, snapshot
from .token_cache import prepare


PHASE3 = "5c8bb855bca142e645df22e50fa4098b324cf684"
TREE = "3d23a343b4a9998149a3bc9212fde65c590713104060de7fd2c044d921f36f8b"
ARMS = ("phase3", "phase4")
PAGE_ITEMS, PAGE_BYTES = 16, 2048
DIRECT = {"single": (TOOL, {"sku": 5}), "prefix": ("events", {"count": 64}),
          "exhaustive": ("events", {"count": 64})}
QUESTIONS = {
    **PROMPTS,
    "repository": "Find files containing legacy_total. Return paths containing the literal "
                  "'import legacy_total', in order.",
    "checkout": "Open a cart. Add 3 of SKU 5 then 2 of SKU 9, using the latest revision for "
                "checkout. Return total cents and number of items.",
    "prefix": "Request 64 events. Return just the first three IDs. Stop once the prefix is known.",
    "exhaustive": "Request 64 events. Count all events whose status is open. Inspect every row.",
}
ANSWERS = {"single": 4, "reuse": [5, 9, 9, 18, 5], "inventory": [5, 9, 18],
           "repository": ["src/checkout.py", "tests/test_checkout.py"],
           "checkout": {"total": 1825, "items": 5}, "prefix": [1, 2, 3], "exhaustive": 16}
ATTEMPTS = {"single": 1, "inventory": 24, "reuse": 4, "repository": 4, "checkout": 4,
            "prefix": 1, "exhaustive": 1}


@contextmanager
def pinned(archive=None):
    """Load only the verified package into a separate namespace."""
    with tempfile.TemporaryDirectory(prefix="toolplan-phase3-") as tmp:
        root = Path(tmp)
        if archive is None:
            archive = root / "reference.zip"
            subprocess.run(["git", "--no-replace-objects", "archive", "--format=zip",
                            f"--output={archive}", PHASE3, "toolplan"], cwd=ROOT, check=True,
                           env=dict(os.environ, GIT_NO_LAZY_FETCH="1"))
        with zipfile.ZipFile(archive) as z:
            files = [i for i in z.infolist() if i.filename.startswith("toolplan/") and not i.is_dir()]
            if (z.comment != PHASE3.encode() or len(files) != 34
                    or sum(i.file_size for i in files) != 226520):
                raise ValueError("Wrong Phase 3 revision or package inventory")
            body = {i.filename: z.read(i) for i in files}
            if len(body) != len(files) or fingerprint({k: sha(v) for k, v in body.items()}) != TREE:
                raise ValueError("Wrong Phase 3 package bytes")
        for name, payload in body.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        name = "_toolplan_pinned_phase3"
        spec = util.spec_from_file_location(name, root / "toolplan/__init__.py")
        package = sys.modules[name] = util.module_from_spec(spec)
        try:
            spec.loader.exec_module(package)
            yield package
        finally:
            for key in tuple(sys.modules):
                if key == name or key.startswith(name + "."):
                    del sys.modules[key]


def compact_json(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, ensure_ascii=False, separators=(",", ":"))


def nbytes(value):
    return len(compact_json(value).encode("utf-8"))


class Fixture:
    """Own all state. Each successful checkout closes its isolated cart."""

    def __init__(self):
        self.calls = []
        self.cart = None

    def record(self, name, inputs, value):
        self.calls.append((name, inputs, value))
        return value

    async def inventory_get(self, sku: int) -> dict[str, Any]:
        return self.record(TOOL, sku, fixtures.inventory_get(sku))

    async def repo_search(self, term: str) -> dict[str, Any]:
        return self.record("repo_search", term, fixtures.repo_search(term))

    async def repo_read(self, path: str) -> dict[str, Any]:
        return self.record("repo_read", path, fixtures.repo_read(path))

    async def cart_open(self) -> dict[str, Any]:
        if self.cart is not None:
            raise AssertionError("Unclosed cart")
        self.cart = {"revision": 0, "total": 0, "items": 0}
        return self.record("cart_open", (), {"cart_id": "fixture-1"})

    async def cart_add(self, cart_id: str, sku: int, quantity: int) -> dict[str, Any]:
        if cart_id != "fixture-1" or self.cart is None:
            raise AssertionError("Wrong cart")
        self.cart["revision"] += 1
        self.cart["total"] += (200 + 25 * sku) * quantity
        self.cart["items"] += quantity
        return self.record("cart_add", (cart_id, sku, quantity), {
            "cart_id": cart_id, "revision": self.cart["revision"], "subtotal": self.cart["total"]})

    async def cart_checkout(self, cart_id: str, revision: int) -> dict[str, Any]:
        if cart_id != "fixture-1" or self.cart is None or self.cart["revision"] != revision:
            raise AssertionError("Wrong cart revision")
        value = {"total": self.cart["total"], "items": self.cart["items"]}
        self.cart = None
        return self.record("cart_checkout", (cart_id, revision), value)

    @staticmethod
    def event_rows(count):
        return [
            {"id": i, "status": "open" if i % 4 == 0 else "closed",
             "note": f"Record {i} in the deterministic event log."} for i in range(1, count + 1)
        ]

    async def events(self, count: int) -> list[dict]:
        return self.record("events", count, self.event_rows(count))

    async def count_events(self, count: int, status: str) -> int:
        matches = sum(row["status"] == status for row in self.event_rows(count))
        return self.record("count_events", (count, status), matches)


def application(module, names):
    provider = Fixture()
    grant = module.Authorization("fixture", set(names), "local", "v1", lambda *_: True)
    app = module.Toolplan(authorization=grant)
    for name in sorted(names):
        read = not name.startswith("cart_")
        app.register(getattr(provider, name), read_only=read,
                     policy=module.ReadPolicy("v1") if read else None)
    return app, provider


def normalize(document):
    """Independently rename identifiers, preserving step order and reference targets."""
    doc = Plan.model_validate(document).model_dump()
    ids = {step["id"]: f"s{i}" for i, step in enumerate(doc["steps"])}

    def ref(value):
        if isinstance(value, str) and value.startswith("$") and not value.startswith("$$"):
            name, dot, path = value[1:].partition(".")
            if name != "item":
                return "$" + ids[name] + dot + path
        return value

    for step in doc["steps"]:
        step["id"] = ids[step["id"]]
        step["each"] = ref(step["each"])
        step["args"] = {k: ref(v) for k, v in step["args"].items()}
    doc["output"]["source"] = ids[doc["output"]["source"]]
    return doc


def answer(case, value):
    if case == "single":
        return value["units"]
    if case == "prefix":
        return [row["id"] for row in value[:3]]
    if case == "exhaustive":
        return sum(r["status"] == "open" for r in value)
    return value


def replay(case, catalog, waves, paging=None):
    """Use the repository transcript format with the correct per-turn tool list."""
    prompt = QUESTIONS[case]
    turns = transcript(prompt, catalog, waves, ANSWERS[case])
    if paging is not None:
        # The page action is advertised only after truncation becomes visible.
        turns[1:] = transcript(prompt, paging, waves, ANSWERS[case])[1:]
    encoding = tiktoken.get_encoding(ENCODING_NAME)

    def tokens(text):
        return len(encoding.encode_ordinary(text))

    counts = [{"input_tokens": tokens(t["input"]), "output_tokens": tokens(t["output"])}
              for t in turns]
    inputs = sum(t["input_tokens"] for t in counts)
    outputs = sum(t["output_tokens"] for t in counts)
    return {"input_tokens": inputs, "output_tokens": outputs, "total_tokens": inputs + outputs,
            "peak_input_tokens": max(t["input_tokens"] for t in counts),
            "catalog_tokens": tokens(compact_json(catalog)), "model_turns": len(turns),
            "turns": counts}


def page_waves(name, arguments, pages):
    """Stable, equal-length replay substitutes. Never disclose a live page handle."""
    rng = random.Random(40101)
    waves = []
    for page in pages:
        safe = dict(page)
        if page.get("next"):
            n = len(page["next"])
            safe["next"] = urlsafe_b64encode(rng.randbytes(n * 3 // 4)).decode("ascii").rstrip("=")
            if len(safe["next"]) != n:
                raise AssertionError("Unexpected page handle format")
        waves.append([(name, arguments, safe)])
        name, arguments = "page", {"handle": safe.get("next")}
    return waves


def replay_cases(case, old_app, session, plan, compact, previous, pages):
    """Compare with a scoped value-only baseline, plus receipt and short-ID controls."""
    before = old_app.catalog()
    counts = {}
    if case in DIRECT:
        name, args = DIRECT[case]
        counts["phase3"] = replay(case, before, [[(name, args, previous)]])
        current = session.tools("direct")
    else:
        name, args = "plan", compact
        brief = BRIEF
        if case == "repository":
            brief = brief.replace("array", "array|str").replace('"lt"', '"contains"').replace(
                '"value":number', '"value":str')
        macro = {"name": "execute_plan", "description": brief, "inputSchema": {
            "type": "object", "required": ["plan"], "properties": {"plan": {"type": "object"}}}}
        before.append(macro)

        def original(doc, reply):
            return replay(case, before, [[("execute_plan", {"plan": doc}, reply)]])

        counts.update(phase3=original(plan, previous.value),
                      phase3_receipt=original(plan, previous.to_dict()),
                      phase3_short_ids=original(session.expand(compact), previous.value))
        current = session.tools()
    paged = session.tools("direct", paging=True) if pages[0]["truncated"] else None
    waves = page_waves(name, args, pages)
    counts["phase4"] = replay(case, current, waves, paged)
    # Save synthetic host messages for reproducibility, independent of wall timings.
    return {"replay": counts, "tools": {"phase3": before, "phase4": current, "paging": paged},
            "phase4_waves": waves, "phase3_value": previous if case in DIRECT else previous.value,
            "phase3_receipt": None if case in DIRECT else previous.to_dict()}


def summary(samples, reference):
    ns = sorted(samples)
    return {"p50_us": median(ns) / 1000, "p95_us": ns[(95 * len(ns) - 1) // 100] / 1000,
            "max_us": ns[-1] / 1000,
            "paired_delta_vs_phase3_p50_us": median(x - y for x, y in zip(
                samples, reference, strict=True)) / 1000}


def check_pair(case, previous, pages, providers, report):
    reference = previous if case in DIRECT else previous.value
    if answer(case, reference) != ANSWERS[case]:
        raise AssertionError(f"{case} reference disagrees with oracle")
    if not pages[0]["source"] or any(p["source"] != pages[0]["source"] or
                                    nbytes(p) > PAGE_BYTES for p in pages):
        raise AssertionError("Missing provenance or oversized response")
    if case in {"exhaustive", "prefix"}:
        offset, value = 0, []
        for page in pages:
            part = page["value"]
            if (page["total"] != len(reference) or page["start"] != offset
                    or not 0 < len(part) <= PAGE_ITEMS):
                raise AssertionError("Invalid coverage")
            offset += len(part)
            if page["truncated"] != (offset < len(reference)) or bool(page.get("next")) != page["truncated"]:
                raise AssertionError("Unmarked partial result")
            value.extend(part)
        if (value != reference[:offset] or pages[-1]["truncated"] != (case == "prefix")
                or len(pages) != (1 if case == "prefix" else 4)):
            raise AssertionError("Missing, duplicated or reordered events")
    else:
        value = pages[0]["value"]
        if pages[0]["truncated"] or len(pages) != 1 or compact_json(value) != compact_json(reference):
            raise AssertionError(f"{case} result mismatch")
    if answer(case, value) != ANSWERS[case]:
        raise AssertionError(f"{case} scoped answer disagrees with oracle")
    left, right = providers
    if left.cart is not None or right.cart is not None or len(left.calls) != ATTEMPTS[case]:
        raise AssertionError(f"{case} incorrect effects or reads")
    if case == "checkout":
        if left.calls != right.calls or [c[0] for c in left.calls] != [
                "cart_open", "cart_add", "cart_add", "cart_checkout"]:
            raise AssertionError("Changed or repeated write")
    elif Counter(map(compact_json, left.calls)) != Counter(map(compact_json, right.calls)):
        raise AssertionError(f"{case} provider traffic differs")
    size = sum(nbytes(row) for _, _, row in left.calls)
    for checked in ((report,) if case in DIRECT else (previous.report, report)):
        if (checked.attempts != ATTEMPTS[case] or checked.returned_bytes != size or
                set(checked.outcomes) != {"completed"}):
            raise AssertionError("Provider and host report mismatch")
    logical = {DIRECT[case][0]: 1} if case in DIRECT else previous.operations
    return {"logical_operations": logical, "provider_attempts": len(left.calls), "provider_bytes": size,
            "phase3_result_bytes": nbytes(reference), "phase4_page_bytes": list(map(nbytes, pages)),
            "phase4_partial": pages[-1]["truncated"], "page_calls": len(pages) - 1}


def schedule(runs, warmups, seed):
    rng = random.Random(seed)
    return {name: [rng.sample(ARMS, len(ARMS)) for _ in range(runs + warmups)] for name in QUESTIONS}


async def measure_case(old, case, orders, warmups, stats):
    plan = None if case in DIRECT else {"version": "1", **json.loads(
        (ROOT / "examples" / f"{case}.json").read_bytes())}
    allowed = {DIRECT[case][0]} if plan is None else {s["tool"] for s in plan["steps"]}
    baseline, left = application(old, allowed)
    candidate, right = application(toolplan, allowed)
    limits = toolplan.PageLimits(max_items=PAGE_ITEMS, max_bytes=PAGE_BYTES)
    session = candidate.session(tools=allowed, pages=limits)
    try:
        compact = session.compact(plan) if plan else None
        if plan:
            expanded = session.expand(compact)
            if normalize(plan) != normalize(expanded) or left.calls or right.calls:
                raise AssertionError("Expansion changed semantics or dispatched a provider")
            stats.update(plan=plan, expanded=expanded, compact=compact)
        stats.update(prompt=QUESTIONS[case], answer=ANSWERS[case], paired_ns={arm: [] for arm in ARMS})
        for block, order in enumerate(orders):
            # A prefix consumer deliberately stops before the last page. Close
            # its context between blocks to revoke the outstanding continuation.
            if case == "prefix" and block:
                await session.close()
                session = candidate.session(tools=allowed, pages=limits)
            left.calls.clear()
            right.calls.clear()
            times = {}
            for arm in order:
                if arm == "phase3":
                    start = perf_counter_ns()
                    if plan:
                        previous = await baseline.run(plan)
                    else:
                        name, args = DIRECT[case]
                        previous = await baseline.call(name, **args)
                else:
                    start = perf_counter_ns()
                    if plan:
                        pages = [await session.run(compact)]
                    else:
                        name, args = DIRECT[case]
                        pages = [await session.call(name, **args)]
                    if case == "exhaustive":
                        while "next" in pages[-1]:
                            if len(pages) >= 64:
                                raise AssertionError("Nonterminating result")
                            pages.append(session.page(pages[-1]["next"]))
                times[arm] = perf_counter_ns() - start
            work = check_pair(case, previous, pages, (left, right), session.last_report)
            if block >= warmups:
                for arm, elapsed in times.items():
                    stats["paired_ns"][arm].append(elapsed)
            if stats.setdefault("work", work) != work:
                raise AssertionError("Unstable coverage, dispatch or payload size")
        samples = stats["paired_ns"]
        stats["warm_native"] = {name: summary(series, samples["phase3"])
                                for name, series in samples.items()}
        stats.update(replay_cases(case, baseline, session, plan, compact, previous, pages))
    finally:
        await session.close()


def extra_tool(index):
    async def spare(sku: int) -> int:
        raise AssertionError("Unused tool dispatched")
    spare.__name__ = f"spare_{index:03d}"
    return spare


async def catalog_growth(old, sizes=(1, 16, 64, 256)):
    """Separate the effect of a smaller catalog from compact action encoding."""
    apps = []
    names = [TOOL] + [f"spare_{i:03d}" for i in range(1, max(sizes))]
    for module in (old, toolplan):
        auth = module.Authorization("fixture", set(names), "local", "v1", lambda *_: True)
        app = module.Toolplan(authorization=auth)
        app.register(Fixture().inventory_get, read_only=True, policy=module.ReadPolicy("v1"))
        apps.append(app)
    baseline, candidate = apps
    rows = []
    _, args = DIRECT["single"]
    for n in range(1, max(sizes) + 1):
        if n > 1:
            for app in apps:
                app.register(extra_tool(n - 1), read_only=True)
        if n not in sizes:
            continue
        session = candidate.session(tools={TOOL})
        try:
            current = session.tools("direct")
            if len(current) != 1 or current[0]["name"] != TOOL:
                raise AssertionError("Unexpected advertised capability")
            value = await baseline.call(TOOL, **args)
            bounded = await session.call(TOOL, **args)
            if bounded["value"] != value or bounded["truncated"]:
                raise AssertionError("Catalog growth changed result")
            waves = [[(TOOL, args, value)]]
            rows.append({"registered": n,
                         "phase3_full": replay("single", baseline.catalog(), waves),
                         "phase3_scoped": replay("single", baseline.catalog([TOOL]), waves),
                         "phase4_scoped": replay("single", current, [[(TOOL, args, bounded)]])})
        finally:
            await session.close()
    return rows


async def dedicated_query(old):
    """Different contract. Inspect every event at the provider and return just a count."""
    name, args = "count_events", {"count": 64, "status": "open"}
    baseline, left = application(old, {name})
    candidate, right = application(toolplan, {name})
    limits = toolplan.PageLimits(max_items=PAGE_ITEMS, max_bytes=PAGE_BYTES)
    async with candidate.session(tools={name}, pages=limits) as session:
        value = await baseline.call(name, **args)
        page = await session.call(name, **args)
        if (value != ANSWERS["exhaustive"] or page["value"] != value or page["truncated"]
                or len(left.calls) != 1 or left.calls != right.calls):
            raise AssertionError("Dedicated aggregate mismatch")
        tools = {"phase3": baseline.catalog(), "phase4": session.tools("direct")}
        waves = {"phase3": [[(name, args, value)]], "phase4": [[(name, args, page)]]}
        return {"task": "exhaustive", "contract": "Untimed control. Provider inspects 64 events. "
                "The model receives only a count and cannot inspect individual rows.",
                "provider_attempts": 1, "provider_bytes": nbytes(value), "tools": tools, "waves": waves,
                "replay": {key: replay("exhaustive", tools[key], waves[key]) for key in ARMS}}


async def measure(old, data):
    cases = data["cases"] = {}
    for case, orders in data["schedule"].items():
        cases[case] = {}
        await measure_case(old, case, orders, data["warmups"], cases[case])
    data["catalog_growth"] = await catalog_growth(old)
    data["dedicated_query"] = await dedicated_query(old)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Local Git ZIP for " + PHASE3)
    parser.add_argument("--runs", type=int, default=500)
    parser.add_argument("--warmups", type=int, default=30)
    parser.add_argument("--seed", type=int, default=40102)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if min(args.runs, args.warmups) < 1:
        parser.error("runs and warmups must be positive")
    if args.output.exists() or not args.output.parent.is_dir():
        parser.error("Choose a new output file in an existing folder")
    if Path(toolplan.__file__).resolve().parent != ROOT / "toolplan":
        raise RuntimeError("Wrong candidate installation")
    source = snapshot()
    data = {
        "baseline": PHASE3, "baseline_package_id": TREE, "candidate_head": source["head"],
        "candidate_source_id": fingerprint(source), "candidate_source": source,
        "platform": platform.platform(),
        "cpu": platform.processor(), "logical_cpus": os.cpu_count(), "python": source["python"],
        "protocol_sha256": source["files"]["docs/EVALUATION.md"],
        "lock_sha256": source["files"]["requirements.lock"],
        "packages": {**source["packages"], **{p: version(p) for p in ("jsonschema", "pydantic")}},
        "seed": args.seed, "runs": args.runs, "warmups": args.warmups,
        "page_items": PAGE_ITEMS, "page_bytes": PAGE_BYTES, "prompts": QUESTIONS, "answers": ANSWERS,
        "expected_attempts": ATTEMPTS, "policy": "Explicit task scope, fixed serving, local "
                  "in-memory providers, one event loop, no injected delay, no model cache.",
        "timing": "Paired warm async SDK calls in one process. Independent providers, applications, "
                  "compilers and selectors. Includes plan submission, expansion, validation, execution, "
                  "bounded result creation and every requested page. Excludes registration, initial "
                  "session construction, fixture cleanup, oracle checks and replay. Prefix retrieves "
                  "one page only. Exhaustive retrieves all pages. Catalog growth and dedicated query "
                  "are untimed probes. No external service or model.",
        "tokens": f"{ENCODING_NAME} full fresh transcripts using actual scoped catalogs, instructions, "
                  "calls and answers. Reference returns the selected value. Phase 4 includes provenance "
                  "and paging. Live opaque handles are replaced after execution by seeded equal-length "
                  "URL-safe strings for deterministic counting. Token replay only, no billed estimate.",
        "schedule": schedule(args.runs, args.warmups, args.seed), "status": "started",
    }
    original = os.environ.get("TIKTOKEN_CACHE_DIR")
    os.environ["TIKTOKEN_CACHE_DIR"] = str(prepare())
    try:
        with pinned(args.archive) as old, patch("tiktoken.load.read_file",
                                                side_effect=RuntimeError("offline cache miss")), \
                args.output.open("x+", encoding="utf-8", newline="\n") as out:
            json.dump(data, out)
            out.flush()
            try:
                asyncio.run(measure(old, data))
                if source != snapshot():
                    raise RuntimeError("Source changed during measurement")
                data["status"] = "complete"
            except BaseException as exc:
                data.update(status="failed", failure=type(exc).__name__)
                raise
            finally:
                out.seek(0)
                json.dump(data, out, separators=(",", ":"), allow_nan=False)
                out.write("\n")
                out.truncate()
    finally:
        if original is None:
            os.environ.pop("TIKTOKEN_CACHE_DIR", None)
        else:
            os.environ["TIKTOKEN_CACHE_DIR"] = original


if __name__ == "__main__":
    main()
