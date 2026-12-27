"""One isolated Phase 6 lookup arm. The controller owns process and order randomization."""

import asyncio
from collections import Counter
from contextlib import AsyncExitStack, asynccontextmanager
from importlib import import_module
import json
from math import ceil
from pathlib import Path
from time import perf_counter_ns
from typing import Any

from toolplan import Authorization, FrozenProfiles, PageLimits, ReadPolicy, RouteSelector, Toolplan
from toolplan.bindings import native_bindings
from toolplan.bridge import connect_http, loopback
from toolplan.datasets import _sha256
from toolplan.demo import plan_tool
from toolplan.evaluate import LIMIT, WIDTH, _reference, _usage, document
from toolplan.runtime import Output, Runtime
from toolplan.source import record_service, supports
from toolplan.tokens import replay
from toolplan.trace import THRESHOLD as EVENT_THRESHOLD
from .phase3_events import _compiler
from .provenance import fingerprint

PLANS = ("candidate", "no_reuse", "no_batch", "no_push", "no_profile", "mcp_plan")
MODES = (*PLANS, "v3", "v2_chunks", "native", "mcp_tools", "mcp_query")


class _WithoutPush(RouteSelector):
    """Constrain selection without invalidating the calibrated costs of other routes."""

    def select(self, run, shape, calls, rejected, force, *, singleton):
        if "push" in calls:
            rejected["push"] = "diagnostic"
        return super().select(run, shape, calls, rejected, force, singleton=singleton)


class _TimedHost(Toolplan):
    """Keep the ordinary session entry point, including its authorization and result checks."""

    force = None
    decision = None
    compile_ns = 0

    def compile(self, document):
        start = perf_counter_ns()
        prepared = super().compile(document)
        self.compile_ns += perf_counter_ns() - start
        return _Measured(prepared, self)


class _Measured:
    def __init__(self, prepared, host):
        self.prepared, self.host = prepared, host

    async def _execute(self, **kwargs):
        result = await self.prepared._execute(route=self.host.force, **kwargs)
        self.host.decision, = result.decisions
        return result


def _host(mode, source, maximum, snapshot, profiles, calibrate):
    fields = dict(provider="sqlite-http", version="1", permissions="fetch-by-id")
    if calibrate:
        selector = RouteSelector.calibration(**fields)
    else:
        cls = _WithoutPush if mode == "no_push" else RouteSelector
        bundle = (FrozenProfiles.from_dict(profiles)
                  if profiles is not None and mode in PLANS and mode != "no_profile" else None)
        selector = cls.serving(**fields, profiles=bundle)

    def allowed(_, name, args):
        return type(args["id"]) is int and 1 <= args["id"] <= maximum

    grant = Authorization("lookup", {"fetch"}, "movielens", snapshot, allowed)
    app = _TimedHost(authorization=grant, selector=selector)
    # The no-batch arm must also prevent grouped projection. Its per-ID projection
    # cannot safely reuse timing estimates for a 32-row push.
    policy = ReadPolicy("lookup-v1", source.push, supports,
                        1 if mode == "no_batch" else LIMIT, reuse=mode != "no_reuse")
    app.register(source.fetch, read_only=True, policy=policy,
                 bulk=None if mode == "no_batch" else source.batch, bulk_limit=LIMIT)
    return app, selector


def _v2(old, source):
    api = import_module(old.__package__ + ".bindings")
    table = api.native_bindings([source.fetch], reads={"fetch"})
    table["fetch"] = api.with_bulk(table["fetch"], source.batch, limit=LIMIT)
    return old.Runtime(table)


def _compact(tag, ids, threshold):
    return {"v": tag, "s": [[0, {"id": "$"}, ids]],
            "o": [0, "id", ["value", "lt", threshold]], "c": WIDTH}


def _replay(mode, threshold, tools, descriptor, doc, action, answer, rows, page):
    # Keep original v3 messages on the archived chronological regression.
    if mode in PLANS and threshold != EVENT_THRESHOLD:
        ids = doc["steps"][0]["each"]
        prompt = f"Return IDs in input order, preserving duplicates, where value < {threshold}. IDs: {ids}"
        return replay(prompt, descriptor, [[("plan", action, page)]], answer)
    return _usage(tools, "mcp_query" if mode == "native" else mode, doc, answer, rows)


@asynccontextmanager
async def session(mode, path, old, profiles=None, calibration=False, *, threshold=3,
                  replay_tokens=False):
    """Yield trial(ids, expected), setup metrics and a one-shot profile exporter.

    ids and expected are ordered lists from the controller's independent oracle.
    The old object is the separately verified v3 optimizer module for v2/v3 arms.
    No retries, model calls or calibration outside the supplied tasks.
    """
    if mode not in MODES or threshold not in (3, EVENT_THRESHOLD):
        raise ValueError("Unknown Phase 6 mode or threshold")
    if mode in ("v3", "v2_chunks") and old is None:
        raise ValueError("Pinned v3 package required")
    calibrate = mode == "candidate" and calibration
    sql = 0
    counts = Counter()

    def selects(statement):
        nonlocal sql
        if statement.startswith("SELECT"):
            sql += 1

    start = perf_counter_ns()
    async with AsyncExitStack() as stack:
        enter = stack.enter_async_context
        source = await enter(record_service(path, delay_ms=0, batch_limit=LIMIT))
        meta = {"provider_start_ns": perf_counter_ns() - start}
        start = perf_counter_ns()
        maximum, _ = source._db.execute("SELECT max(id), sum(value) FROM records").fetchone()
        meta["warm_db_ns"] = perf_counter_ns() - start
        start = perf_counter_ns()
        digest = _sha256(Path(path))
        snapshot = fingerprint([threshold, digest])
        meta.update(database_sha256=digest, hash_db_ns=perf_counter_ns() - start)
        source._db.set_trace_callback(selects)

        start = perf_counter_ns()
        host, selector = _host(mode, source, maximum, snapshot, profiles, calibrate)
        scoped = await enter(host.session("fetch", pages=PageLimits(max_items=256)))
        descriptor = scoped.tools()

        async def query(ids: list[int], threshold: int) -> dict[str, Any]:
            """Return matching ids for value < threshold in order, retaining duplicates."""
            if (not 1 <= len(ids) <= 256 or threshold != authorized_threshold
                    or any(type(i) is not int or not 1 <= i <= maximum for i in ids)):
                raise PermissionError("Outside this task")
            out = Output.model_validate(document(ids, threshold)["output"])
            keys = list(dict.fromkeys(ids))
            groups = await asyncio.gather(*(
                source.push([{"id": i} for i in keys[s:s + LIMIT]], out)
                for s in range(0, len(keys), LIMIT)))
            hits = {value for group in groups for keep, value in group if keep}
            return {"ids": [i for i in ids if i in hits]}

        async def plan(v: str, s: list, o: list, c: int) -> dict[str, Any]:
            return await scoped.run({"v": v, "s": s, "o": o, "c": c})

        authorized_threshold = threshold
        plan.__doc__ = descriptor[0]["description"]
        # Preserve the original v3 execution descriptor for legacy transcript replay.
        legacy = plan_tool(Runtime(native_bindings([source.fetch], reads={"fetch"})))
        meta["registry_ns"] = perf_counter_ns() - start
        start = perf_counter_ns()
        url = await enter(loopback([source.fetch, legacy, query, plan]))
        meta["server_start_ns"] = perf_counter_ns() - start
        start = perf_counter_ns()
        client = await enter(connect_http(url))
        meta.update(discovery_ns=perf_counter_ns() - start, discovery=dict(client.counts),
                    protocol=client.protocol, catalog_id=fingerprint(client.tools),
                    snapshot_id=snapshot, scope="fetch by ID", threshold=threshold,
                    replay_tokens=replay_tokens)
        start = perf_counter_ns()
        if mode == "v3":
            engine, _ = _compiler(old, source, client)
        elif mode == "v2_chunks":
            engine = _v2(old, source)
        meta["registry_ns"] += perf_counter_ns() - start

        def freeze():
            if calibrate:
                return selector.freeze(ttl_s=4 * 3600).to_dict()
            return None

        async def trial(ids, expected):
            nonlocal sql
            if (type(ids) is not list or not 1 <= len(ids) <= 256
                    or any(type(i) is not int or not 1 <= i <= maximum for i in ids)):
                raise ValueError("Invalid task input")
            doc = document(ids, threshold)
            action = _compact(scoped.tag, ids, threshold)
            distinct = len(set(ids))
            source.reset()
            before = client.counts.copy()
            sql = host.compile_ns = 0
            host.decision = None
            if calibrate:
                key = len(ids), distinct
                other = "scalar" if distinct == 1 else "batch"
                host.force = "push" if counts[key] % 2 == 0 else other
                counts[key] += 1
            route, reason, drift = mode, "control", False
            rows = page = decision = None
            compile_ns = 0
            start = perf_counter_ns()
            try:
                if mode in PLANS:
                    page = (await client.call("plan", action) if mode == "mcp_plan"
                            else await scoped.run(action))
                    compile_ns = host.compile_ns
                    decision = host.decision
                    route, reason, drift = decision.route, decision.reason, decision.drift
                    answer = page["value"]
                elif mode == "mcp_tools":
                    answer, rows = await _reference(client, ids, threshold)
                elif mode == "mcp_query":
                    answer = (await client.call("query", {"ids": ids, "threshold": threshold}))["ids"]
                elif mode == "native":
                    answer = (await query(ids, threshold))["ids"]
                elif mode == "v2_chunks":
                    programs = [engine.compile(document(ids[i:i + LIMIT], threshold))
                                for i in range(0, len(ids), LIMIT)]
                    compile_ns = perf_counter_ns() - start
                    parts = await asyncio.gather(*(program.run() for program in programs))
                    answer = [value for part in parts for value in part.value]
                else:
                    program = engine.compile(doc)
                    compile_ns = perf_counter_ns() - start
                    result = await program.run()
                    answer = result.value
                    decision, = result.decisions
                    route, reason = decision.route, "original_selector"
                elapsed = perf_counter_ns() - start
                if (answer != expected or any(type(i) is not int for i in answer)
                        or (page and page["truncated"])):
                    raise AssertionError("Ordered answer disagrees with independent SQL")
                logical = len(ids)
                n = logical if mode in ("v2_chunks", "mcp_tools", "no_reuse") else distinct
                projected = route in ("push", "native", "mcp_query")
                grouped = route in ("batch", "push", "v2_chunks", "native", "mcp_query")
                attempts = ceil(n / LIMIT) if grouped and mode != "no_batch" else n
                rpc = n if route in ("mcp", "mcp_tools") else int(mode in ("mcp_query", "mcp_plan"))
                if (source.rows != n or source.requests != attempts
                        or sql != attempts * (2 if projected else 1)
                        or client.counts - before != Counter({"tools/call": rpc})):
                    raise AssertionError("Provider or MCP traffic disagrees with selected route")
                if decision and (decision.logical, decision.dispatched, decision.calls) != (
                        logical, n, attempts):
                    raise AssertionError("Decision disagrees with physical calls")
                if mode in PLANS and (scoped.last_report.attempts != attempts
                                      or scoped.last_report.outcomes != ("completed",)
                                      or decision.attempts != attempts
                                      or reason in ("research", "override")
                                      or (mode == "no_push" and route == "push")):
                    raise AssertionError("Unexpected serving route or budget report")
                sample = {"ns": elapsed, "compile_ns": compile_ns, "route": route,
                          "reason": reason, "drift": drift, "logical": logical, "distinct": distinct,
                          "api": source.requests, "mcp": rpc, "rows": source.rows, "sql": sql,
                          "bytes": source.response_bytes, "waves": ceil(attempts / WIDTH), "retries": 0}
                if replay_tokens:
                    usage = _replay(mode, threshold, client.tools, descriptor, doc, action, answer, rows, page)
                    sample.update({k: usage[k] for k in ("input_tokens", "output_tokens", "total_tokens",
                                                         "peak_input_tokens", "model_turns")})
                    reply = (page if page is not None else rows if rows is not None
                             else {"ids": answer} if mode in ("native", "mcp_query")
                             else {"value": answer, "operations": {"fetch": logical}})
                    sample.update(reply_id=fingerprint(reply),
                                  reply_bytes=len(json.dumps(reply, ensure_ascii=False,
                                                             separators=(",", ":")).encode()))
                return sample
            except Exception as exc:
                exc.sample = {"ns": perf_counter_ns() - start, "compile_ns": compile_ns,
                              "route": route, "api": source.requests, "rows": source.rows, "sql": sql,
                              "bytes": source.response_bytes, "mcp": (client.counts - before).total(),
                              "logical": len(ids), "distinct": distinct, "retries": 0}
                raise

        yield trial, meta, freeze
