"""Owner-thread cyclic GC scheduling for the CPython/Yjs runtime.

Automatic cyclic GC is disabled while thread-affine Yjs wrappers are live.
A fixed 30-second collection interval lets young objects accumulate during a
busy desktop session. Instead approximate normal CPython young-generation
admission on the owner loop, without making old-generation scans equally
frequent. Old scans prefer a quiet control lane but have a finite age bound.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class OwnerGcSchedule:
    base_interval: float
    last_young: float
    last_middle: float
    last_full: float
    quiet_since: float | None = None

    @classmethod
    def start(cls, *, now: float, base_interval: float) -> OwnerGcSchedule:
        return cls(base_interval, now, now, now)

    def choose(self, *, now: float, young_count: int, young_threshold: int,
               control_busy: bool, middle_count: int = 0, middle_threshold: int = 10) -> tuple[int, str] | None:
        if control_busy:
            self.quiet_since = None
        elif self.quiet_since is None:
            self.quiet_since = now
        quiet = self.quiet_since is not None and now - self.quiet_since >= 1.0
        interval = self.base_interval
        full_age = now - self.last_full
        middle_age = now - self.last_middle
        # Frequent young scans promote surviving objects into generation 1.
        # Bound that accumulated work as well, without deriving the expensive
        # full-heap cadence from the new, much faster young schedule.
        promotion_due = middle_count >= middle_threshold and middle_age >= min(5.0, interval)
        promotion_bound = middle_count >= 4 * middle_threshold and middle_age >= min(5.0, interval)

        if full_age >= 20 * interval:
            if full_age >= 22 * interval:
                return 2, "age_bound"
            if quiet:
                return 2, "quiet_aged"
            # A due full scan supersedes a middle-generation scan; do not
            # produce two long pauses during the same pressure episode.
        elif middle_age >= 4 * interval or promotion_due:
            if middle_age >= 5 * interval:
                return 1, "age_bound"
            if promotion_bound:
                return 1, "promotion_bound"
            if quiet:
                return 1, "quiet_promoted" if promotion_due else "quiet_aged"

        if young_count >= young_threshold:
            return 0, "allocation_pressure"
        if now - self.last_young >= interval:
            return 0, "idle_age"
        return None

    def collected(self, generation: int, *, now: float) -> None:
        self.last_young = now
        if generation >= 1:
            self.last_middle = now
        if generation >= 2:
            self.last_full = now

