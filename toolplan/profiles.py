"""Immutable host-side measurements for explicitly calibrated read routes."""

from collections import defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
import json
import math
from statistics import median
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", allow_inf_nan=False)


class Cost(_Frozen):
    route: str = Field(min_length=1, max_length=256)
    elapsed_ms: float = Field(ge=0)
    returned_bytes: int = Field(ge=0)
    attempts: int = Field(ge=1)
    samples: int = Field(ge=1)

    def rank(self):
        # Charge 50 microseconds per dispatch and 1 ms per 64 KiB moved.
        score = self.elapsed_ms + .05 * self.attempts + self.returned_bytes / 65536
        return score, self.attempts, self.returned_bytes, self.route


class Profile(_Frozen):
    key: str = Field(pattern=r"^[0-9a-f]{64}$")
    costs: tuple[Cost, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def distinct(self):
        if len({c.route for c in self.costs}) != len(self.costs):
            raise ValueError("duplicate route in profile")
        return self


class FrozenProfiles(_Frozen):
    """Trusted host artifact. No arguments, output rows, grants or model instructions."""

    version: Literal["1"] = "1"
    created: float = Field(ge=0)
    expires: float = Field(gt=0)
    profiles: tuple[Profile, ...] = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def validate_inventory(self):
        if self.created >= self.expires:
            raise ValueError("invalid profile lifetime")
        if len({p.key for p in self.profiles}) != len(self.profiles):
            raise ValueError("duplicate profile")
        return self

    def to_dict(self):
        return self.model_dump(mode="json")

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict) or data.get("version") != "1":
            raise ValueError("expected a version 1 profile bundle")
        return cls.model_validate_json(json.dumps(data, allow_nan=False))


@dataclass(frozen=True, slots=True)
class Selection:
    route: str
    reason: str
    rejected: dict[str, str] = field(repr=False)
    estimates_ms: dict[str, float] = field(default_factory=dict, repr=False)
    cost: Cost | None = None
    key: str | None = field(default=None, repr=False)


def profile_key(scope, auth, shape):
    """Tie host revisions to a resolved request shape without retaining row identities."""
    identity = (auth.principal, auth.resource, auth.snapshot, sorted(auth.allowed_tools))
    body = json.dumps((scope, identity, shape), separators=(",", ":"), allow_nan=False)
    return sha256(body.encode()).hexdigest()


class Samples:
    """A bounded offline notebook. It cannot be consulted for serving until sealed."""

    def __init__(self):
        self._rows = defaultdict(dict)

    def add(self, key, route, elapsed, size, attempts):
        if key not in self._rows and len(self._rows) >= 256:
            raise ValueError("calibration exceeds 256 shapes")
        routes = self._rows[key]
        if route not in routes and len(routes) >= 32:
            raise ValueError("calibration exceeds 32 routes")
        rows = routes.setdefault(route, [])
        if len(rows) >= 1024:
            raise ValueError("calibration exceeds 1024 samples per route")
        rows.append((elapsed, size, attempts))

    def freeze(self, now, ttl_s, min_samples):
        if type(ttl_s) not in (int, float) or not math.isfinite(ttl_s) or ttl_s <= 0:
            raise ValueError("expected a finite positive ttl_s")
        if type(min_samples) is not int or min_samples < 1:
            raise ValueError("expected a positive min_samples")
        profiles = []
        for key, observations in sorted(self._rows.items()):
            costs = []
            for route, rows in sorted(observations.items()):
                if len(rows) < min_samples:
                    continue
                elapsed, sizes, attempts = zip(*rows)
                costs.append(Cost(route=route, elapsed_ms=median(elapsed),
                                  returned_bytes=math.ceil(median(sizes)),
                                  attempts=math.ceil(median(attempts)), samples=len(rows)))
            if costs:
                profiles.append(Profile(key=key, costs=tuple(costs)))
        if not profiles:
            raise ValueError("no routes with enough calibration samples")
        return FrozenProfiles(created=now, expires=now + ttl_s, profiles=tuple(profiles))
