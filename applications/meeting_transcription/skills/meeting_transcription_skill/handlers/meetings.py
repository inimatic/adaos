from __future__ import annotations

from dataclasses import dataclass
import json
import math
import re
import time
from typing import TYPE_CHECKING
import uuid

if TYPE_CHECKING:
    from .store import Store


EVENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS meeting_events (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meeting_tracks (
    event_id TEXT NOT NULL REFERENCES meeting_events(id), recording_id TEXT NOT NULL REFERENCES recordings(id),
    location TEXT NOT NULL, role TEXT NOT NULL, offset_ms INTEGER, scale REAL NOT NULL DEFAULT 1,
    sync_note TEXT NOT NULL DEFAULT '', PRIMARY KEY (event_id, recording_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS meeting_reference ON meeting_tracks(event_id) WHERE role='reference';
CREATE TABLE IF NOT EXISTS meeting_sections (
    id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES meeting_events(id),
    title TEXT NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, locations TEXT NOT NULL,
    UNIQUE (event_id, title, start_ms, end_ms, locations)
);
CREATE TABLE IF NOT EXISTS meeting_alignment_jobs (
    event_id TEXT PRIMARY KEY REFERENCES meeting_events(id), event_revision INTEGER NOT NULL,
    state TEXT NOT NULL, note TEXT NOT NULL, done INTEGER NOT NULL, total INTEGER NOT NULL,
    updated REAL NOT NULL
);
"""

ROLES = {"reference": "Опорная", "main": "Основная", "backup": "Дополнительная"}
MAX_EVENT_MS = 31 * 86400 * 1000


class MeetingNotFound(ValueError):
    pass


def parse_clock(text: str) -> int:
    value = text.strip().replace(",", ".").replace("−", "-")
    if not re.fullmatch(r"-?\d{1,8}(?::\d{1,2}){0,2}(?:\.\d{1,3})?", value):
        raise ValueError("Укажите время в формате ЧЧ:ММ:СС.мс или в секундах")
    whole, _, fraction = value.lstrip("-").partition(".")
    fields = whole.split(":")
    if any(int(field) >= 60 for field in fields[1:]):
        raise ValueError("Минуты и секунды должны быть меньше 60")
    result = sum(int(field) * 60**power for power, field in enumerate(reversed(fields))) * 1000
    result += int(fraction.ljust(3, "0"))
    if result > MAX_EVENT_MS:
        raise ValueError("Время выходит за поддерживаемый диапазон мероприятия")
    return -result if value.startswith("-") else result


def _label(value: str, what: str) -> str:
    label = " ".join(value.split())
    if not 0 < len(label) <= 120:
        raise ValueError(f"Укажите {what} длиной до 120 символов")
    return label


def _places(value: str) -> list[str]:
    places = list(dict.fromkeys(_label(place, "локацию") for place in re.split(r"[,\n]+", value) if place.strip()))
    if not 1 <= len(places) <= 20:
        raise ValueError("Укажите от одной до двадцати локаций")
    return places


@dataclass(frozen=True)
class Alignment:
    offset_ms: int
    scale: float = 1.0

    def meeting(self, file_ms: int) -> int:
        return round(self.offset_ms + file_ms * self.scale)

    def file_range(self, start: int, end: int, duration: int) -> tuple[int, int]:
        return max(0, math.ceil((start - self.offset_ms) / self.scale)), min(
            duration, math.ceil((end - self.offset_ms) / self.scale)
        )


def track_alignment(track: dict) -> Alignment | None:
    return Alignment(track["offset_ms"], track["scale"]) if track["offset_ms"] is not None else None


class Meetings:
    def __init__(self, store: Store):
        self.store = store

    @staticmethod
    def _event(db, event_id: str) -> dict:
        row = db.execute("SELECT * FROM meeting_events WHERE id=?", (event_id,)).fetchone()
        if row is None:
            raise MeetingNotFound("Мероприятие не найдено")
        return dict(row)

    @staticmethod
    def _change(db, event_id: str, revision: int) -> None:
        changed = db.execute(
            "UPDATE meeting_events SET revision=revision+1 WHERE id=? AND revision=?", (event_id, revision),
        )
        if changed.rowcount != 1:
            from .store import Conflict

            raise Conflict("Шкала изменилась. Обновите мероприятие и повторите правку.")

    def list(self) -> list[dict]:
        with self.store.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM meeting_events ORDER BY created DESC")]

    def create(self, title: str) -> dict:
        title = _label(title, "название мероприятия")
        with self.store.connect(write=True) as db:
            event_id = uuid.uuid4().hex
            db.execute("INSERT INTO meeting_events (id, title, created) VALUES (?, ?, ?)", (event_id, title, time.time()))
            return self._event(db, event_id)

    def rename(self, event_id: str, revision: int, title: str) -> dict:
        title = _label(title, "название мероприятия")
        with self.store.connect(write=True) as db:
            self._change(db, event_id, revision)
            db.execute("UPDATE meeting_events SET title=? WHERE id=?", (title, event_id))
            db.execute(
                "UPDATE meeting_alignment_jobs SET event_revision=? WHERE event_id=? AND event_revision=?",
                (revision + 1, event_id, revision),
            )
            return self._event(db, event_id)

    def delete(self, event_id: str, revision: int) -> None:
        with self.store.connect(write=True) as db:
            self._change(db, event_id, revision)
            db.execute("DELETE FROM meeting_alignment_jobs WHERE event_id=?", (event_id,))
            db.execute("DELETE FROM meeting_sections WHERE event_id=?", (event_id,))
            db.execute("DELETE FROM meeting_tracks WHERE event_id=?", (event_id,))
            db.execute("DELETE FROM meeting_events WHERE id=?", (event_id,))

    def layout(self, event_id: str) -> dict:
        with self.store.connect() as db:
            event = self._event(db, event_id)
            tracks = [dict(row) for row in db.execute(
                """SELECT meeting_tracks.*, recordings.title, recordings.duration_ms, recordings.channels
                   FROM meeting_tracks JOIN recordings ON recordings.id=recording_id
                   WHERE event_id=? ORDER BY CASE role WHEN 'reference' THEN 0 WHEN 'main' THEN 1 ELSE 2 END,
                   recordings.title, recording_id""", (event_id,),
            )]
            sections = [{**dict(row), "locations": json.loads(row["locations"])} for row in db.execute(
                "SELECT * FROM meeting_sections WHERE event_id=? ORDER BY start_ms, end_ms, id", (event_id,),
            )]
            alignment = db.execute("SELECT * FROM meeting_alignment_jobs WHERE event_id=?", (event_id,)).fetchone()
        return {"event": event, "tracks": tracks, "sections": sections, "alignment": dict(alignment) if alignment else None}

    def bind(self, event_id: str, revision: int, recording_id: str, location: str, role: str) -> None:
        location = ", ".join(_places(location))
        if role not in {"main", "backup"}:
            raise ValueError("Выберите роль записи")
        self.store.recording(recording_id)
        with self.store.connect(write=True) as db:
            self._change(db, event_id, revision)
            reference = db.execute(
                "SELECT recording_id FROM meeting_tracks WHERE event_id=? AND role='reference'", (event_id,),
            ).fetchone()
            if reference is None:
                db.execute(
                    """INSERT INTO meeting_tracks (event_id, recording_id, location, role, offset_ms, sync_note)
                       VALUES (?, ?, ?, 'reference', 0, 'Начало мероприятия')""",
                    (event_id, recording_id, location),
                )
                return
            own_role = "reference" if reference["recording_id"] == recording_id else role
            db.execute(
                """INSERT INTO meeting_tracks (event_id, recording_id, location, role) VALUES (?, ?, ?, ?)
                   ON CONFLICT(event_id, recording_id) DO UPDATE SET location=excluded.location, role=excluded.role""",
                (event_id, recording_id, location, own_role),
            )

    def align(self, event_id: str, revision: int, mappings: dict[str, tuple[Alignment, str]]) -> None:
        if not mappings:
            return
        with self.store.connect(write=True) as db:
            self._apply_alignment(db, event_id, revision, mappings)

    def _apply_alignment(self, db, event_id, revision, mappings):
        self._change(db, event_id, revision)
        for recording_id, (mapping, note) in mappings.items():
            if abs(mapping.offset_ms) > MAX_EVENT_MS or not 0.99 <= mapping.scale <= 1.01:
                raise ValueError("Проверьте сдвиг и поправку дрейфа")
            changed = db.execute(
                """UPDATE meeting_tracks SET offset_ms=?, scale=?, sync_note=?
                   WHERE event_id=? AND recording_id=? AND role!='reference'""",
                (mapping.offset_ms, mapping.scale, note, event_id, recording_id),
            )
            if changed.rowcount != 1:
                raise ValueError("Изменить можно привязку дополнительной записи мероприятия")

    def queue_alignment(self, event_id: str, revision: int) -> str:
        with self.store.connect(write=True) as db:
            event = self._event(db, event_id)
            job = db.execute("SELECT * FROM meeting_alignment_jobs WHERE event_id=?", (event_id,)).fetchone()
            if job and job["state"] in {"queued", "running"}:
                return job["note"]
            if revision != event["revision"]:
                from .store import Conflict

                raise Conflict("Шкала изменилась. Обновите мероприятие.")
            if not db.execute("SELECT 1 FROM meeting_tracks WHERE event_id=? AND role='reference'", (event_id,)).fetchone():
                raise ValueError("Сначала добавьте опорную запись")
            count = db.execute(
                "SELECT count(*) FROM meeting_tracks WHERE event_id=? AND offset_ms IS NULL", (event_id,),
            ).fetchone()[0]
            if not count:
                return "Привязки всех записей уже заданы"
            note = "Совмещение в очереди"
            db.execute(
                """INSERT OR REPLACE INTO meeting_alignment_jobs
                   VALUES (?, ?, 'queued', ?, 0, ?, ?)""", (event_id, revision, note, count, time.time()),
            )
            return note

    def claim_alignment(self) -> dict | None:
        with self.store.connect(write=True) as db:
            job = db.execute(
                """SELECT * FROM meeting_alignment_jobs WHERE state IN ('queued','running')
                   ORDER BY CASE state WHEN 'running' THEN 0 ELSE 1 END, updated LIMIT 1"""
            ).fetchone()
            if not job:
                return None
            db.execute(
                """UPDATE meeting_alignment_jobs SET state='running', note=?, done=0, updated=?
                   WHERE event_id=?""", ("Сопоставление звука", time.time(), job["event_id"]),
            )
            return dict(job)

    def alignment_progress(self, event_id: str, done: int, note: str) -> bool:
        with self.store.connect(write=True) as db:
            updated = db.execute(
                """UPDATE meeting_alignment_jobs SET done=?, note=?, updated=?
                   WHERE event_id=? AND state='running'""", (done, note, time.time(), event_id),
            )
            return updated.rowcount == 1

    def settle_alignment(self, job: dict, state: str, note: str,
                         mappings: dict[str, tuple[Alignment, str]] | None = None) -> None:
        event_id = job["event_id"]
        with self.store.connect(write=True) as db:
            running = db.execute(
                "SELECT event_revision FROM meeting_alignment_jobs WHERE event_id=? AND state='running'", (event_id,),
            ).fetchone()
            if running is None:
                return
            if mappings:
                self._apply_alignment(db, event_id, running["event_revision"], mappings)
            db.execute(
                """UPDATE meeting_alignment_jobs SET state=?, note=?,
                   done=CASE WHEN ?='succeeded' THEN total ELSE done END, updated=?
                   WHERE event_id=? AND state='running'""",
                (state, note, state, time.time(), event_id),
            )

    def save_section(self, event_id: str, revision: int, section_id: str, title: str,
                     first: str, last: str, locations: str) -> str:
        start, end = parse_clock(first), parse_clock(last)
        if end - start < 100:
            raise ValueError("Укажите интервал секции длиной хотя бы 0,1 с")
        title = _label(title, "название секции")
        places = _places(locations)
        payload = json.dumps(places, ensure_ascii=False)
        with self.store.connect(write=True) as db:
            self._change(db, event_id, revision)
            if section_id:
                changed = db.execute(
                    """UPDATE meeting_sections SET title=?, start_ms=?, end_ms=?, locations=?
                       WHERE id=? AND event_id=?""", (title, start, end, payload, section_id, event_id),
                )
                if changed.rowcount != 1:
                    raise ValueError("Секция не найдена в мероприятии")
                return section_id
            db.execute(
                "INSERT OR IGNORE INTO meeting_sections VALUES (?, ?, ?, ?, ?, ?)",
                (uuid.uuid4().hex, event_id, title, start, end, payload),
            )
            return db.execute(
                """SELECT id FROM meeting_sections
                   WHERE event_id=? AND title=? AND start_ms=? AND end_ms=? AND locations=?""",
                (event_id, title, start, end, payload),
            ).fetchone()["id"]

    def discussion(self, event_id: str, section_id: str, location: str, profile: str,
                   recording_id: str = "") -> dict:
        layout = self.layout(event_id)
        section = next((row for row in layout["sections"] if row["id"] == section_id), None)
        if section is None:
            raise ValueError("Выберите секцию шкалы")
        location = location or section["locations"][0]
        if location not in section["locations"]:
            raise ValueError("Выберите локацию этой секции")
        candidates = [track for track in layout["tracks"] if location in _places(track["location"])]
        if recording_id and not any(track["recording_id"] == recording_id for track in candidates):
            raise ValueError("Запись не относится к этой локации")
        runs = self.store.jobs()
        available = []
        for track in candidates:
            mapping = track_alignment(track)
            if mapping is None:
                continue
            first, last = mapping.file_range(section["start_ms"], section["end_ms"], track["duration_ms"])
            if last - first < 100:
                continue
            matching = [
                job for job in runs if job["recording_id"] == track["recording_id"] and job["profile"] == profile
                and job["channel"] == "mix" and job["end_ms"] > first and job["start_ms"] < last
            ]
            job = max(matching, key=lambda row: (
                row["state"] == "succeeded", min(last, row["end_ms"]) - max(first, row["start_ms"]),
            ), default=None)
            available.append((track, mapping, first, last, job))
        selected = next((entry for entry in available if entry[0]["recording_id"] == recording_id), None) if recording_id else (
            next((entry for entry in available if entry[4] and entry[4]["state"] == "succeeded"), None)
            or next(iter(available), None)
        )
        return {**layout, "section": section, "location": location, "available": available, "selected": selected}
