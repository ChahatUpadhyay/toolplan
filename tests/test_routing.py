"""Deterministic timings exercise the policy independently of transport jitter."""

import pytest

from toolplan.routing import RouteSelector


KEY = ("inventory", "tenant-A", "snapshot-1", "read", 8, 32)


def test_cold_order_then_fastest_measurement_with_one_sample_each():
    selector = RouteSelector(explore=True)
    priors = {"scalar": 4, "batch": 1, "local": 2}
    measured = {"scalar": 3, "batch": 12, "local": 0.5}
    assert selector.predict(KEY, priors) == priors
    for expected in ("batch", "local", "scalar"):
        # Inspecting a plan twice cannot masquerade as two executions.
        assert selector.choose(KEY, priors) == selector.choose(KEY, priors) == expected
        selector.observe(KEY, expected, measured[expected])
    assert selector.predict(KEY, priors) == measured
    assert selector.choose(KEY, priors) == "local"
    assert priors == {"scalar": 4, "batch": 1, "local": 2}


def test_eligible_set_and_scope_changes_do_not_restore_unavailable_routes():
    selector = RouteSelector(explore=True)
    priors = {"local": 1, "remote": 10}
    selector.observe(KEY, "local", 12)
    selector.observe(KEY, "remote", 0.5)
    assert selector.choose(KEY, priors) == "remote"
    assert selector.predict(KEY, {"local": 1, "batch": 4}) == {"local": 12, "batch": 4}
    assert selector.choose(KEY, {"local": 1}) == "local"
    assert selector.choose(KEY, {**priors, "new": 20}) == "new"
    assert selector.choose(KEY, priors) == "remote"
    for index, value in enumerate(("other", "tenant-B", "snapshot-2", "sum", 4, 1)):
        other_key = KEY[:index] + (value,) + KEY[index + 1:]
        assert selector.predict(other_key, priors) == priors
        assert selector.choose(other_key, priors) == "local"


def test_median_rejects_spike_and_tracks_sustained_incumbent_slowdown():
    selector = RouteSelector(explore=False)
    priors = {"local": 10, "batch": 20}
    for duration in (1, 2, 2, 1, 1000):
        selector.observe(KEY, "local", duration)
    assert selector.predict(KEY, priors)["local"] == 2
    assert selector.choose(KEY, priors) == "local"
    for duration in (35, 33, 34):
        selector.observe(KEY, "local", duration)
    assert selector.predict(KEY, priors)["local"] == 34
    assert selector.choose(KEY, priors) == "batch"


def test_periodic_probes_bound_regret_and_discover_a_faster_alternative():
    selector = RouteSelector(explore=True)
    priors = {"bulk": 1, "serial": 10}

    def run(count, costs):
        decisions = []
        for _ in range(count):
            name = selector.choose(KEY, priors)
            decisions.append(name)
            selector.observe(KEY, name, costs[name])
        return decisions

    actual = {"bulk": 10, "serial": 5}
    stable = run(160, actual)
    # Even with reversed priors, excess time over an oracle is under 7%.
    optimum = len(stable) * min(actual.values())
    regret = sum(actual[name] for name in stable) - optimum
    assert 0 < regret < 0.07 * optimum

    # The incumbent keeps its speed. Only exploration can reveal the change.
    shifted = run(80, {"bulk": 1, "serial": 5})
    assert shifted[-32:].count("bulk") >= 30
    assert selector.predict(KEY, priors)["bulk"] == 1


def test_freeze_blocks_learning_and_probes_including_on_unseen_keys():
    selector = RouteSelector(explore=True)
    for _ in range(8):
        selector.observe(KEY, "a", 0.1)
        selector.observe(KEY, "b", 10)
    priors = {"a": 2, "b": 3}
    assert selector.choose(KEY, priors) == "b"  # A probe is due.
    selector.freeze()
    for _ in range(40):
        assert selector.choose(KEY, {**priors, "c": 4}) == "a"
        selector.observe(KEY, "a", 100)
        selector.observe(("new",), "a", 100)
    assert selector.predict(KEY, priors) == {"a": 0.1, "b": 10}
    assert selector.predict(("new",), priors) == priors
    assert selector.choose(KEY, {"b": 3, "c": 4}) == "c"


def test_eviction_returns_to_priors_without_cross_profile_leakage():
    selector = RouteSelector()
    for i in range(40):
        selector.observe(KEY, str(i), i)
    assert selector.predict(KEY, {"0": 30, "39": 80}) == {"0": 30, "39": 39}
    for i in range(300):
        selector.observe((i,), "39", 1)
    assert selector.predict(KEY, {"39": 80}) == {"39": 80}


def test_large_candidate_set_does_not_trigger_endless_cold_trials():
    selector = RouteSelector(explore=True)
    priors = {str(i): i + 1 for i in range(40)}
    decisions = []
    for _ in range(80):
        name = selector.choose(KEY, priors)
        decisions.append(name)
        selector.observe(KEY, name, priors[name])
    assert decisions[-32:].count("0") >= 30


@pytest.mark.parametrize("invalid", [-0.1, float("nan"), float("inf"), True, "0", None])
def test_bad_measurement_never_poisons_a_profile(invalid):
    selector = RouteSelector()
    selector.observe(KEY, "local", 0)
    with pytest.raises(ValueError):
        selector.observe(KEY, "local", invalid)
    with pytest.raises(ValueError):
        selector.choose(KEY, {"local": invalid})
    assert selector.predict(KEY, {"local": 1}) == {"local": 0}


def test_no_eligible_routes():
    with pytest.raises(ValueError, match="eligible"):
        RouteSelector().choose(KEY, {})


def test_failed_route_cools_down_for_eight_successes_in_its_own_profile():
    selector = RouteSelector()
    priors = {"bulk": 1, "scalar": 2}
    selector.reject(KEY, "bulk")
    assert selector.choose(("another",), priors) == "bulk"
    for _ in range(8):
        assert selector.choose(KEY, priors) == "scalar"
        selector.observe(KEY, "scalar", 2)
    assert selector.choose(KEY, priors) == "bulk"
    selector.freeze()
    selector.reject(KEY, "bulk")
    assert selector.choose(KEY, priors) == "bulk"


def test_limit_cold_fanout_but_accept_faster_measured_route_or_fallback():
    selector = RouteSelector()
    costs = {"batch": 2, "scalar": 1}
    calls = {"batch": 2, "scalar": 40}
    for _ in range(20):
        assert selector.choose(KEY, costs, calls=calls) == "batch"
        selector.observe(KEY, "batch", 2)
    selector.observe(KEY, "scalar", 0.5)
    assert selector.choose(KEY, costs, calls=calls) == "scalar"
    selector.reject(("fallback",), "batch")
    assert selector.choose(("fallback",), costs, calls=calls) == "scalar"
    assert RouteSelector(explore_fanout=True).choose(KEY, costs, calls=calls) == "scalar"
