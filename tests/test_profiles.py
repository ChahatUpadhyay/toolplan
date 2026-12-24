"""Offline calibration and serving stay separate even for cached programs."""

import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from toolplan import (Authorization, FrozenProfiles, Limits, ReadPolicy, RouteSelector, Toolplan,
                      ToolplanError, schema, with_retries)
from toolplan.bindings import native_bindings
from toolplan.resilience import TransientReadError

SCOPE = {"provider": "warehouse", "version": "api-1", "permissions": "grant-1"}
GRANT = Authorization("secret-principal", {"fetch"}, "secret-resource", "snap-1", lambda *_: True)


def document(ids=(1, 2, 3), width=8):
    return {"version": "1", "steps": [{"id": "items", "tool": "fetch", "each": list(ids),
            "args": {"key": "$item"}}], "output": {"source": "items", "select": "key"},
            "concurrency": width}


@pytest.fixture
def rig(monkeypatch):
    state = SimpleNamespace(now=100., tick=0, costs={"scalar": 5, "batch": 1, "push": 3},
                            events=[], broken=False, extra=0)
    monkeypatch.setattr("toolplan.optimizer.perf_counter_ns", lambda: state.tick)

    def record(name):
        state.events.append(name)
        state.tick += state.costs[name] * 1_000_000

    async def fetch(key: int) -> dict[str, int]:
        record("scalar")
        return {"key": key}

    async def batch(args):
        record("batch")
        if state.broken:
            raise ValueError("broken provider")
        return [{"key": row["key"], **{str(i): i for i in range(state.extra)}} for row in args]

    async def push(args, projection):
        record("push")
        return [(True, row["key"]) for row in args]

    def app(selector=None, *, auth=GRANT, limits=Limits(), allowed=None, scope="records", **kw):
        policy = ReadPolicy(scope, push=push, supports=lambda _: True, allowed_routes=allowed, **kw)
        return Toolplan(authorization=auth, selector=selector, limits=limits).register(
            fetch, read_only=True, policy=policy, bulk=batch, bulk_limit=3)

    state.app = app
    state.clock = lambda: state.now
    state.cal = lambda: RouteSelector.calibration(**SCOPE, clock=state.clock)
    state.serve = lambda profiles, **kw: RouteSelector.serving(
        profiles=profiles, clock=state.clock, **{**SCOPE, **kw})
    return state


def calibrate(rig, names=("batch", "push", "scalar")):
    collector = rig.cal()
    program = rig.app(collector).compile(document())
    for name in names:
        for _ in range(3):
            decision = asyncio.run(program.run(route=name)).decisions[0]
            assert decision.route == name and decision.reason == "calibration"
    return collector.freeze(ttl_s=10)


def test_default_and_serving_never_explore_even_at_old_probe_interval(rig):
    for selector in (None, rig.serve(None)):
        rig.events.clear()
        app = rig.app(selector)
        doc = document()
        for _ in range(40):
            result = asyncio.run(app.run(doc))
            assert result.decisions[0].reason == "no_profile"
            assert result.report.attempts == 1 and result.value == [1, 2, 3]
        assert rig.events == ["push"] * 40
        one = asyncio.run(app.run(document((1,))))
        assert one.decisions[0].route == "scalar"
        assert one.decisions[0].rejected["batch"] == "singleton"
        assert asyncio.run(app.call("fetch", key=1)) == {"key": 1}
    with pytest.raises(TypeError):
        rig.app(RouteSelector(explore=True))


def test_frozen_roundtrip_redaction_measurements_expiry_and_no_learning(rig):
    bundle = calibrate(rig)
    body = bundle.to_dict()
    assert "secret" not in json.dumps(body) and "records" not in json.dumps(body)
    loaded = FrozenProfiles.from_dict(body)
    assert loaded == bundle
    with pytest.raises(ValueError):
        loaded.expires = 42
    app = rig.app(rig.serve(loaded))
    doc = document((7, 8, 9))
    program = app.compile(doc)
    rig.events.clear()
    for _ in range(35):
        result = asyncio.run(program.run())
        d = result.decisions[0]
        assert d.reason == "profile" and d.route == "batch" and not d.drift
        assert d.estimates_ms == {"batch": 1, "push": 3, "scalar": 15}
        assert d.estimated_attempts == d.attempts == result.report.attempts == 1
        assert d.estimated_bytes == d.returned_bytes == result.report.returned_bytes
        assert result.value == [7, 8, 9]
    assert rig.events == ["batch"] * 35 and loaded.to_dict() == body
    receipt = result.to_dict(trace=True)
    Draft202012Validator(schema("result")).validate(receipt)
    assert "secret" not in json.dumps(receipt["trace"])
    assert result.to_dict().keys() == {"version", "operations", "value"}
    rig.now = 110
    d = asyncio.run(program.run()).decisions[0]
    assert d.reason == "expired" and d.route == "push" and not d.estimates_ms


def test_profile_isolation_by_host_permission_revision_scope_and_shape(rig):
    profiles = calibrate(rig)
    for field in SCOPE:
        selector = rig.serve(profiles, **{field: "new"})
        assert asyncio.run(rig.app(selector).run(document())).decisions[0].reason == "no_matching_profile"
    selector = rig.serve(profiles)
    for values in (dict(principal="other"), dict(resource="other"), dict(snapshot="later"),
                   dict(allowed_tools={"fetch", "other"})):
        app = rig.app(selector, auth=replace(GRANT, **values))
        assert asyncio.run(app.run(document())).decisions[0].reason == "no_matching_profile"
    for doc in (document((1, 2)), document((1, 2, 3, 3)), document(width=4)):
        assert asyncio.run(rig.app(selector).run(doc)).decisions[0].reason == "no_matching_profile"
    different = rig.app(selector, scope="new")
    assert asyncio.run(different.run(document())).decisions[0].reason == "no_matching_profile"
    anonymous = rig.app(selector, auth=None)
    assert asyncio.run(anonymous.run(document())).decisions[0].reason == "unscoped"
    denied = rig.app(selector, auth=replace(GRANT, check=lambda *_: False))
    rig.events.clear()
    with pytest.raises(ToolplanError, match="denied"):
        asyncio.run(denied.run(document()))
    assert not rig.events


@pytest.mark.parametrize("drift", ["latency", "bytes", "failure"])
def test_drift_is_local_and_never_replays_the_request(rig, drift):
    bundle = calibrate(rig)
    app = rig.app(rig.serve(bundle))
    rig.events.clear()
    if drift == "failure":
        rig.broken = True
        with pytest.raises(ToolplanError):
            asyncio.run(app.run(document()))
    else:
        if drift == "latency":
            rig.costs["batch"] = 20
        else:
            rig.extra = 5
        d = asyncio.run(app.run(document())).decisions[0]
        assert d.drift
    assert rig.events == ["batch"]
    decision = asyncio.run(app.run(document())).decisions[0]
    assert decision.reason == "drift_disabled" and rig.events == ["batch", "push"]
    assert asyncio.run(app.run(document((1, 2)))).decisions[0].reason == "no_matching_profile"


def test_guard_rejection_precedes_profile_and_manual_override(rig):
    profile = calibrate(rig)
    selector = rig.serve(profile)
    rig.events.clear()
    app = rig.app(selector, limits=Limits(max_attempts=1, max_return_bytes=30))
    result = asyncio.run(app.run(document()))
    decision = result.decisions[0]
    assert decision.route == "push" and decision.reason == "profile"
    assert decision.rejected == {"batch": "byte_limit", "scalar": "attempt_limit"}
    assert rig.events == ["push"]
    for name, reason in decision.rejected.items():
        with pytest.raises(ToolplanError) as exc:
            asyncio.run(app.run(document(), route=name))
        assert exc.value.code == reason
    assert rig.events == ["push"]
    assert asyncio.run(app.run(document(), route="push")).decisions[0].reason == "override"
    blocked = rig.app(selector, allowed={"batch"})
    info = blocked.explain(document())
    assert info["routingMode"] == "serving"
    assert info["stages"][0][0]["routes"]["push"] == "permission"
    for call in (blocked.run(document(), route="push"), blocked.call("fetch", key=1),
                 blocked.run(document((1, 2, 3, 4)))):
        with pytest.raises(ToolplanError) as exc:
            asyncio.run(call)
        assert exc.value.code == "access_denied"
    assert rig.events == ["push", "push"]


def test_calibration_is_explicit_sealed_and_read_only(rig):
    collector = rig.cal()
    doc = document()
    app = rig.app(collector)
    for call in (app.run(doc), app.call("fetch", key=1),
                 rig.app(collector, auth=None).run(doc, route="push")):
        with pytest.raises(ToolplanError):
            asyncio.run(call)
    assert rig.events == []
    asyncio.run(app.run(doc, route="batch"))
    with pytest.raises(ValueError, match="enough"):
        collector.freeze()
    collector.freeze(min_samples=1)
    with pytest.raises(ToolplanError):
        asyncio.run(app.run(doc, route="batch"))
    assert rig.events == ["batch"]

    async def write():
        rig.events.append("write")

    write_plan = {"steps": [{"id": "w", "tool": "write"}], "output": {"source": "w"}}
    for selector in (rig.cal(), None, rig.serve(None)):
        engine = Toolplan(selector=selector).register(write)
        with pytest.raises(ToolplanError):
            asyncio.run(engine.run(write_plan, route="scalar"))
    assert rig.events == ["batch"]
    result = asyncio.run(engine.run(write_plan))
    assert rig.events == ["batch", "write"] and result.decisions[0].reason == "write"


def test_score_uses_attempts_and_bytes_and_honors_deadline(rig):
    original = calibrate(rig).to_dict()
    costs = {entry["route"]: entry for entry in original["profiles"][0]["costs"]}
    for cost in costs.values():
        cost["elapsed_ms"] = 2.0
    costs["batch"]["returned_bytes"] = 100000
    costs["scalar"]["returned_bytes"] = 1
    app = rig.app(rig.serve(FrozenProfiles.from_dict(original)))
    assert asyncio.run(app.run(document())).decisions[0].route == "push"
    costs["scalar"]["elapsed_ms"] = .1
    app = rig.app(rig.serve(FrozenProfiles.from_dict(original)))
    assert asyncio.run(app.run(document())).decisions[0].route == "scalar"
    rig.events.clear()
    for cost in costs.values():
        cost["elapsed_ms"] = 10_000
    app = rig.app(rig.serve(FrozenProfiles.from_dict(original)), limits=Limits(timeout_s=5))
    with pytest.raises(ToolplanError) as exc:
        asyncio.run(app.run(document()))
    assert exc.value.code == "deadline_exceeded" and not rig.events


def test_concurrent_cost_attribution_includes_real_retry_attempts():
    events = []

    async def fetch():
        events.append(1)
        if len(events) == 1:
            raise TransientReadError()
        return 23

    async def other():
        await asyncio.sleep(0)
        return "data"

    binding = with_retries(native_bindings([fetch], reads={"fetch"})["fetch"])
    app = Toolplan().bind(binding).register(other, read_only=True)
    doc = {"steps": [{"id": k, "tool": k} for k in ("fetch", "other")], "output": {"source": "other"}}
    result = asyncio.run(app.run(doc))
    assert [(d.calls, d.attempts, d.returned_bytes) for d in result.decisions] == [(1, 2, 2), (1, 1, 6)]
    assert result.report.attempts == 3 and result.report.returned_bytes == 8


def test_artifacts_reject_invalid_numbers_schema_or_duplicate_routes(rig):
    original = calibrate(rig).to_dict()
    with pytest.raises(ValueError):
        FrozenProfiles.from_dict({})
    for patch in ({"version": "2"}, {"created": 500}, {"expires": float("nan")}, {"extra": 1}):
        with pytest.raises(ValueError):
            FrozenProfiles.from_dict({**original, **patch})
    rows = original["profiles"][0]["costs"]
    rows.append(rows[0])
    with pytest.raises(ValueError):
        FrozenProfiles.from_dict(original)


def test_failed_calibration_cannot_be_frozen_or_influence_default_serving(rig):
    collector = rig.cal()
    rig.broken = True
    with pytest.raises(ToolplanError):
        asyncio.run(rig.app(collector).run(document(), route="batch"))
    with pytest.raises(ValueError, match="enough"):
        collector.freeze(min_samples=1)
    assert asyncio.run(rig.app().run(document())).decisions[0].route == "push"
    assert rig.events == ["batch", "push"]


def test_plan_cannot_inject_routing_instructions(rig):
    for bad in (dict(route="push"), dict(profiles={}), dict(force="scalar")):
        with pytest.raises(ToolplanError) as exc:
            asyncio.run(rig.app().run({**document(), **bad}))
        assert exc.value.code == "invalid_plan"
    assert not rig.events
