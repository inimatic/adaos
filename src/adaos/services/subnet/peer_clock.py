"""Bound the issuing Hub's time using an authenticated link observation."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import math
import time


PEER_CLOCK_METHOD = "subnet.time.observe"
PEER_CLOCK_TIMEOUT = 2.0


@dataclass(frozen=True, slots=True)
class PeerClock:
    remote_time: float
    sent_at: float
    received_at: float

    def __post_init__(self) -> None:
        if (type(self.remote_time) not in (int, float) or not math.isfinite(self.remote_time)
                or not 0 < self.remote_time < 10**12
                or not 0 <= self.received_at - self.sent_at <= PEER_CLOCK_TIMEOUT):
            raise ValueError("peer_clock_observation_invalid")

    def bounds(self, monotonic_now: float) -> tuple[float, float]:
        elapsed = max(0.0, monotonic_now - self.received_at)
        lower = self.remote_time + elapsed
        return lower, lower + (self.received_at - self.sent_at)


_peer_clock: ContextVar[PeerClock | None] = ContextVar("adaos_peer_clock", default=None)


@contextmanager
def use_peer_clock(sample: PeerClock | None):
    token = _peer_clock.set(sample)
    try:
        yield
    finally:
        _peer_clock.reset(token)


def peer_time_bounds() -> tuple[float, float]:
    sample = _peer_clock.get()
    if sample is not None:
        return sample.bounds(time.monotonic())
    now = time.time()
    return now, now


def authority_time() -> float:
    return peer_time_bounds()[1]
