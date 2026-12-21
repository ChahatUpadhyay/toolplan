"""Learn whole-operation latency from caller-supplied timings, without dispatching."""

from collections import OrderedDict, deque
from dataclasses import dataclass, field
from math import isfinite
from statistics import median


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


class RouteSelector:
    """Pick exactly one of the executor's eligible, equivalent read routes.

    Key profiles by authorization scope, snapshot, binding and workload shape.
    Call observe once for each successful execution. No row data or callables
    are needed. Histories retain five timings per route, with least-recently
    observed eviction at 32 routes per profile and 256 profiles per selector.
    """

    def __init__(self, explore: bool = True, *, explore_fanout: bool = False):
        self._explore = explore
        self._explore_fanout = explore_fanout
        self._frozen = False
        self._profiles: OrderedDict[tuple, _Profile] = OrderedDict()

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

    def freeze(self) -> None:
        """End calibration. All future decisions are greedy and read-only."""
        self._frozen = True
