from __future__ import annotations

from dataclasses import dataclass

from .meetings import Alignment, Meetings
from .models import PROFILE, PROFILES
from .store import Store


@dataclass(frozen=True)
class Discussion:
    job_id: str
    bounds: tuple[int, int]
    clock: Alignment
    metadata: dict

    def project(self, row: dict) -> dict:
        first, last = self.bounds
        start, end = max(row["start_ms"], first), min(row["end_ms"], last)
        if start >= end:
            raise ValueError("Реплика вне секции")
        words = [
            [word, self.clock.meeting(max(a, first)), self.clock.meeting(min(b, last))]
            for word, a, b in row["words"] if first * 2 <= a + b < last * 2
        ]
        cut = start != row["start_ms"] or end != row["end_ms"]
        return {
            **row, "start_ms": self.clock.meeting(start), "end_ms": self.clock.meeting(end), "words": words,
            "text": " ".join(word for word, _, _ in words) if cut and row["words"] else row["text"],
            "cut": cut,
        }


def resolve_discussion(store: Store, event_id: str, section_id: str, location: str = "",
                       profile: str = PROFILE, recording_id: str = "") -> Discussion | None:
    if not event_id or not section_id:
        return None
    if profile not in PROFILES:
        raise ValueError("Профиль моделей не найден")
    result = Meetings(store).discussion(event_id, section_id, location, profile, recording_id)
    if not result["selected"]:
        return None
    _, clock, first, last, job = result["selected"]
    if job is None or job["state"] != "succeeded":
        return None
    section = result["section"]
    return Discussion(
        job["id"], (max(first, job["start_ms"]), min(last, job["end_ms"])), clock,
        {"title": section["title"], "event_title": result["event"]["title"], "location": result["location"],
         "start_ms": section["start_ms"], "end_ms": section["end_ms"], "model": PROFILES[profile][0]},
    )
