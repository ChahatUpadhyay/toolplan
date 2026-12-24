"""Deterministic serving, explicit read calibration and the legacy v3 research selector."""

from collections import OrderedDict, deque
from dataclasses import dataclass, field
from math import isfinite
from statistics import median
from time import monotonic, time

from .guards import Denied, LimitExceeded
from .profiles import FrozenProfiles, Samples, Selection, profile_key


_WINDOW = 5
_PROBE_INTERVAL = 16
_MAX_PROFILES = 256
_MAX_ROUTES = 32


@dataclass
class _Profile:
    samples: OrderedDict[str, deque[float]] = field(default_factory=OrderedDict)
    observations: int = 0
    blocked: dict[str, int] = field(default_factory=dict)


def _check(name: str, milliseconds: float) -> None:
    if not isinstance(name, str) or not name:
        raise ValueError("Route name must be a nonempty string")
    if type(milliseconds) not in (int, float) or milliseconds < 0 or not isfinite(milliseconds):
        raise ValueError("Route cost must be finite, nonnegative milliseconds")


class IneligibleRoute(ValueError):
    def __init__(self, rejected):
        self.rejected = rejected
        super().__init__("Requested route is ineligible")


class RouteSelector:
    """Pick exactly one of the executor's eligible, equivalent read routes.

    Default serving never learns from traffic. Use calibration() and freeze()
    to measure read routes offline. The separate explore=True API preserves the
    experimental v3 rolling selector for research and regression tests only.
    """

    def __init__(self, explore: bool = False, *, explore_fanout: bool = False):
        self.mode = "research" if explore or explore_fanout else "fixed"
        self._explore = explore
        self._explore_fanout = explore_fanout
        self._frozen = False
        self._profiles: OrderedDict[tuple, _Profile] = OrderedDict()
        self._disabled = set()
        self._clock = time
        self._bundle = None
        self._index = {}

    @classmethod
    def _scoped(cls, provider, version, permissions, clock):
        if any(not isinstance(v, str) or not v.strip() for v in (provider, version, permissions)):
            raise ValueError("provider, version and permissions must identify host revisions")
        if not callable(clock):
            raise TypeError("expected a clock")
        selector = cls()
        selector._scope = (provider, version, permissions)
        selector._clock = clock
        return selector

    @classmethod
    def calibration(cls, *, provider: str, version: str, permissions: str, clock=time):
        """Create a read-only offline collector. Every run requires a forced route."""
        selector = cls._scoped(provider, version, permissions, clock)
        selector.mode = "calibration"
        selector._samples = Samples()
        return selector

    @classmethod
    def serving(cls, *, provider: str, version: str, permissions: str,
                profiles: FrozenProfiles | None = None, clock=time):
        selector = cls._scoped(provider, version, permissions, clock)
        selector.mode = "serving"
        if profiles is not None:
            if not isinstance(profiles, FrozenProfiles):
                raise TypeError("expected FrozenProfiles")
            selector._bundle = profiles
            selector._index = {row.key: row.costs for row in profiles.profiles}
        return selector

    def preflight(self, program, force):
        if force is not None and (not isinstance(force, str) or not force):
            raise ValueError("expected a route name")
        if program.writes and (force is not None or self.mode == "calibration"):
            raise ValueError("route calibration and overrides cannot run writes")
        if self.mode == "calibration":
            if self._frozen or force is None:
                raise ValueError("offline calibration needs an open collector and a forced route")
            if program.authorization is None:
                raise ValueError("offline calibration requires explicit authorization")

    def _lookup(self, run, shape):
        if not self._bundle:
            return None, (), "no_profile"
        now = self._clock()
        if not self._bundle.created <= now < self._bundle.expires:
            return None, (), "expired"
        if run.auth is None:
            return None, (), "unscoped"
        key = profile_key(self._scope, run.auth, shape)
        if key in self._disabled:
            return None, (), "drift_disabled"
        rows = self._index.get(key)
        if not rows:
            return None, (), "no_matching_profile"
        return key, rows, "unmeasured"

    def select(self, run, shape, calls, rejected, force, *, singleton):
        """Exclude invalid candidates before comparing any measured costs."""
        remaining = run.limits.max_attempts - run.attempts
        if run.write is not None:
            return Selection("scalar", "write", {})
        if self.mode == "fixed" and force is None and len(calls) == 1:
            name = next(iter(calls))
            if calls[name] > remaining:
                raise LimitExceeded("attempt_limit")
            return Selection(name, "no_profile", rejected)
        key, rows, reason = self._lookup(run, shape)
        for name, count in calls.items():
            if count > remaining:
                rejected[name] = "attempt_limit"
        for cost in rows:
            if cost.route not in calls or cost.route in rejected:
                continue
            if cost.attempts > remaining:
                rejected[cost.route] = "attempt_limit"
            elif cost.returned_bytes > run.limits.max_return_bytes - run.returned_bytes:
                rejected[cost.route] = "byte_limit"
            elif cost.elapsed_ms > 1000 * (run.deadline - monotonic()):
                rejected[cost.route] = "deadline_exceeded"
        eligible = calls.keys() - rejected.keys()
        if not eligible or (force is not None and force not in eligible):
            reasons = [rejected.get(force)] if force is not None else list(rejected.values())
            for code in ("attempt_limit", "byte_limit", "deadline_exceeded"):
                if code in reasons:
                    raise LimitExceeded(code)
            if "permission" in reasons:
                raise Denied("Access denied")
            raise IneligibleRoute(rejected)
        measured = {c.route: c for c in rows if c.route in eligible}
        estimates = {k: v.elapsed_ms for k, v in measured.items()}
        if self.mode == "calibration":
            return Selection(force, "calibration", rejected,
                             key=profile_key(self._scope, run.auth, shape))
        if force is not None:
            return Selection(force, "override", rejected, estimates, measured.get(force))
        if measured:
            best = min(measured.values(), key=lambda c: c.rank())
            return Selection(best.route, "profile", rejected, estimates, best, key)
        # Deterministic fallback. A singleton uses its native scalar path. At
        # equal request counts prefer projecting only the requested fields.
        priority = {"scalar": 0 if singleton else 2, "push": 1 if singleton else 0, "batch": 1}
        winner = min(eligible, key=lambda name: (calls[name], priority.get(name, 3), name))
        return Selection(winner, reason, rejected)

    def feedback(self, selection, elapsed_ms, size, attempts):
        """Disable a drifting key on future calls only. Never update frozen costs."""
        expected = selection.cost
        if selection.reason != "profile":
            return False
        if (attempts > expected.attempts or size > expected.returned_bytes * 1.1
                or elapsed_ms > max(2 * expected.elapsed_ms, expected.elapsed_ms + 1)):
            self._disabled.add(selection.key)
            return True
        return False

    def failed(self, selection):
        if selection.reason == "profile":
            self._disabled.add(selection.key)

    def record(self, readings):
        if self.mode != "calibration" or self._frozen:
            raise ValueError("calibration collector is closed")
        for sample in readings:
            self._samples.add(*sample)

    def predict(self, key: tuple, estimates: dict[str, float]) -> dict[str, float]:
        """Return rolling medians for measured routes and priors for the rest."""
        profile = self._profiles.get(key)
        costs = {}
        for name, prior in estimates.items():
            _check(name, prior)
            window = profile.samples.get(name) if profile else None
            costs[name] = median(window) if window else prior
        return costs

    def choose(self, key: tuple, estimates: dict[str, float], *,
               calls: dict[str, int] | None = None) -> str:
        """Learn among low-fanout routes unless an expensive route was calibrated."""
        if not estimates:
            raise ValueError("No eligible routes")
        costs = self.predict(key, estimates)
        profile = self._profiles.get(key)
        if profile:
            costs = {n: v for n, v in costs.items()
                     if profile.blocked.get(n, 0) <= profile.observations} or costs
        # Do not spend dozens of extra RPCs just to time a cold route. Explicit
        # read calibration can still establish that many small calls are faster.
        if calls and not self._explore_fanout:
            fewest = min(calls[name] for name in costs)
            costs = {n: v for n, v in costs.items()
                     if calls[n] == fewest or (profile and n in profile.samples)}
        best = min(costs, key=costs.__getitem__)
        if self._frozen or not self._explore or not profile or len(costs) == 1:
            return best

        unseen = [name for name in costs if name not in profile.samples]
        # For unusually large candidate sets, stop forcing cold trials when
        # the active set fills the profile. Otherwise each trial evicts another.
        if unseen and len(costs) - len(unseen) < _MAX_ROUTES:
            return min(unseen, key=costs.__getitem__)
        # Spend an existing read on the stalest alternative. Choosing or
        # inspecting a route never advances the schedule without a measurement.
        if profile.observations % _PROBE_INTERVAL == 0:
            return next((name for name in profile.samples if name in costs and name != best), best)
        return best

    def _profile(self, key):
        profile = self._profiles.get(key)
        if profile is None:
            if len(self._profiles) >= _MAX_PROFILES:
                self._profiles.popitem(last=False)
            profile = self._profiles[key] = _Profile()
        else:
            self._profiles.move_to_end(key)
        return profile

    def reject(self, key: tuple, name: str) -> None:
        """Skip a failed alternative for eight successful requests. Never retry in place."""
        if self._frozen:
            return
        _check(name, 0)
        profile = self._profile(key)
        if len(profile.blocked) >= _MAX_ROUTES:
            profile.blocked.pop(next(iter(profile.blocked)))
        profile.blocked[name] = profile.observations + 8

    def observe(self, key: tuple, name: str, elapsed_ms: float) -> None:
        """Record one successful route's elapsed time, including all its waves."""
        if self._frozen:
            return
        _check(name, elapsed_ms)
        profile = self._profile(key)
        profile.blocked.pop(name, None)
        windows = profile.samples
        if name not in windows:
            if len(windows) >= _MAX_ROUTES:
                windows.popitem(last=False)
            windows[name] = deque(maxlen=_WINDOW)
        windows[name].append(elapsed_ms)
        windows.move_to_end(name)
        profile.observations += 1

    def freeze(self, *, ttl_s=3600, min_samples=3) -> FrozenProfiles | None:
        """Seal offline measurements, or stop learning in the v3 research selector."""
        if self.mode == "calibration":
            if self._frozen:
                raise ValueError("calibration collector is closed")
            bundle = self._samples.freeze(self._clock(), ttl_s, min_samples)
            self._frozen = True
            return bundle
        self._frozen = True
        return None
