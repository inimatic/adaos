from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import uuid

from .audio import CHANNELS, FORMATS, probe
from .engine import PROFILE


SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, file_name TEXT NOT NULL,
    duration_ms INTEGER NOT NULL, channels INTEGER NOT NULL, sample_rate INTEGER NOT NULL,
    bytes INTEGER NOT NULL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, recording_id TEXT NOT NULL REFERENCES recordings(id),
    start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, channel TEXT NOT NULL,
    profile TEXT NOT NULL, state TEXT NOT NULL, stage TEXT NOT NULL,
    processed_ms INTEGER NOT NULL DEFAULT 0, voices TEXT, error TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 1,
    created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS windows (
    job_id TEXT NOT NULL REFERENCES jobs(id), number INTEGER NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (job_id, number)
);
CREATE TABLE IF NOT EXISTS speakers (
    job_id TEXT NOT NULL REFERENCES jobs(id), id INTEGER NOT NULL, name TEXT NOT NULL,
    merged_into INTEGER, PRIMARY KEY (job_id, id)
);
CREATE TABLE IF NOT EXISTS replies (
    job_id TEXT NOT NULL REFERENCES jobs(id), id INTEGER NOT NULL, speaker_id INTEGER,
    start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, text TEXT NOT NULL, original_text TEXT NOT NULL,
    words TEXT NOT NULL, flags TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (job_id, id)
);
CREATE TABLE IF NOT EXISTS exports (
    digest TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id), filename TEXT NOT NULL
);
"""

class Conflict(ValueError):
    pass


class Store:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.database = self.root / "transcription.sqlite3"
        with closing(sqlite3.connect(self.database, timeout=15, isolation_level=None)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def connect(self, *, write: bool = False):
        db = sqlite3.connect(self.database, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def import_recording(self, source: Path) -> dict:
        suffix = source.suffix.lower()
        if suffix not in FORMATS or not source.is_file():
            raise ValueError("Выберите локальный MP3, WAV, FLAC или M4A")
        recordings = self.root / "recordings"
        recordings.mkdir(exist_ok=True)
        partial = recordings / (uuid.uuid4().hex + suffix + ".part")
        digest = hashlib.sha256()
        try:
            with source.open("rb") as original, partial.open("xb") as staged:
                while block := original.read(1024 * 1024):
                    digest.update(block)
                    staged.write(block)
            info = probe(partial)
            recording_id = digest.hexdigest()
            filename = recording_id + suffix
            with self.connect(write=True) as db:
                current = db.execute("SELECT * FROM recordings WHERE id=?", (recording_id,)).fetchone()
                if current is None or not (recordings / current["file_name"]).is_file():
                    filename = current["file_name"] if current else filename
                    content_size = partial.stat().st_size
                    partial.replace(recordings / filename)
                    db.execute(
                        "INSERT OR IGNORE INTO recordings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (recording_id, source.stem, filename, info.duration_ms, info.channels,
                         info.sample_rate, content_size, time.time()),
                    )
                return dict(db.execute("SELECT * FROM recordings WHERE id=?", (recording_id,)).fetchone())
        finally:
            partial.unlink(missing_ok=True)

    def recording(self, recording_id: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT * FROM recordings WHERE id=?", (recording_id,)).fetchone()
        if row is None:
            raise ValueError("Запись не найдена")
        return dict(row)

    def recording_path(self, recording: dict) -> Path:
        root = self.root / "recordings"
        path = (root / recording["file_name"]).resolve()
        if path.parent != root or not path.is_file() or path.stat().st_size != recording["bytes"]:
            raise ValueError("Локальная копия записи недоступна или изменена")
        return path

    def recordings(self) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM recordings ORDER BY created DESC")]

    def enqueue(self, recording_id: str, start_ms: int, end_ms: int | None, channel: str) -> str:
        recording = self.recording(recording_id)
        end_ms = recording["duration_ms"] if end_ms is None else end_ms
        if not 0 <= start_ms <= end_ms - 100 or end_ms > recording["duration_ms"]:
            raise ValueError("Задайте интервал внутри записи длиной хотя бы 0,1 с")
        if channel not in CHANNELS or (channel != "mix" and recording["channels"] != 2):
            raise ValueError("Отдельный канал доступен для стереозаписи")
        key = json.dumps([recording_id, start_ms, end_ms, channel, PROFILE]).encode()
        job_id = hashlib.sha256(key).hexdigest()[:32]
        now = time.time()
        with self.connect(write=True) as db:
            db.execute(
                """INSERT OR IGNORE INTO jobs
                   (id, recording_id, start_ms, end_ms, channel, profile, state, stage, created, updated)
                   VALUES (?, ?, ?, ?, ?, ?, 'queued', 'diarization', ?, ?)""",
                (job_id, recording_id, start_ms, end_ms, channel, PROFILE, now, now),
            )
        return job_id

    def job(self, job_id: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise ValueError("Задание не найдено")
        return dict(row)

    def jobs(self) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                """SELECT jobs.id, recordings.title, start_ms, end_ms, channel, state, stage, processed_ms,
                          error, cancel_requested, revision, updated
                   FROM jobs JOIN recordings ON recordings.id=recording_id ORDER BY jobs.created DESC"""
            )]

    def claim(self, job_id: str | None = None) -> str | None:
        """Only the process holding the worker lock may recover a running row."""
        with self.connect(write=True) as db:
            db.execute(
                """UPDATE jobs SET state='cancelled', revision=revision+1, updated=?
                   WHERE state='running' AND cancel_requested=1""", (time.time(),)
            )
            row = db.execute(
                """SELECT id FROM jobs WHERE state IN ('running','queued') AND (? IS NULL OR id=?)
                   ORDER BY CASE state WHEN 'running' THEN 0 ELSE 1 END, created LIMIT 1""",
                (job_id, job_id),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE jobs SET state='running', revision=revision+1, updated=? WHERE id=?",
                (time.time(), row["id"]),
            )
            return row["id"]

    def request_cancel(self, job_id: str, revision: int) -> None:
        with self.connect(write=True) as db:
            updated = db.execute(
                """UPDATE jobs SET cancel_requested=1,
                       state=CASE state WHEN 'queued' THEN 'cancelled' ELSE state END,
                       revision=revision+1, updated=?
                   WHERE id=? AND revision=? AND state IN ('queued','running')""",
                (time.time(), job_id, revision),
            )
            if updated.rowcount != 1:
                raise Conflict("Задание изменилось. Обновите список и повторите действие.")

    def requeue(self, job_id: str, revision: int) -> None:
        with self.connect(write=True) as db:
            updated = db.execute(
                """UPDATE jobs SET cancel_requested=0, state='queued', error=NULL, revision=revision+1, updated=?
                   WHERE id=? AND revision=? AND state IN ('cancelled','failed')""",
                (time.time(), job_id, revision),
            )
            if updated.rowcount != 1:
                raise Conflict("Задание изменилось. Обновите список и повторите действие.")

    def cancellation_requested(self, job_id: str) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT cancel_requested FROM jobs WHERE id=?", (job_id,)).fetchone()
        return bool(row["cancel_requested"])

    def progress(self, job_id: str, stage: str, done_ms: int) -> None:
        with self.connect(write=True) as db:
            db.execute(
                "UPDATE jobs SET stage=?, processed_ms=?, revision=revision+1, updated=? WHERE id=?",
                (stage, done_ms, time.time(), job_id),
            )

    def save_voices(self, job_id: str, voices: list[dict]) -> None:
        with self.connect(write=True) as db:
            db.execute(
                """UPDATE jobs SET voices=?, stage='recognition', processed_ms=0, revision=revision+1,
                       updated=? WHERE id=?""",
                (json.dumps(voices), time.time(), job_id),
            )

    def completed_windows(self, job_id: str) -> set[int]:
        with self.connect() as db:
            return {row[0] for row in db.execute("SELECT number FROM windows WHERE job_id=?", (job_id,))}

    def save_window(self, job_id: str, number: int, done_ms: int, replies: list[dict]) -> None:
        with self.connect(write=True) as db:
            db.execute(
                "INSERT INTO windows (job_id, number, payload) VALUES (?, ?, ?)",
                (job_id, number, json.dumps(replies, ensure_ascii=False)),
            )
            db.execute(
                "UPDATE jobs SET processed_ms=?, revision=revision+1, updated=? WHERE id=?",
                (done_ms, time.time(), job_id),
            )

    def settle(self, job_id: str, state: str, error: str | None = None) -> None:
        with self.connect(write=True) as db:
            db.execute(
                """UPDATE jobs SET state=CASE cancel_requested WHEN 1 THEN 'cancelled' ELSE ? END,
                       error=?, revision=revision+1, updated=? WHERE id=? AND state='running'""",
                (state, error, time.time(), job_id),
            )

    def finish(self, job_id: str, speakers: set[int], expected_windows: int) -> None:
        with self.connect(write=True) as db:
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job["cancel_requested"]:
                db.execute(
                    "UPDATE jobs SET state='cancelled', revision=revision+1, updated=? WHERE id=?",
                    (time.time(), job_id),
                )
                return
            windows = db.execute(
                "SELECT payload FROM windows WHERE job_id=? ORDER BY number", (job_id,)
            ).fetchall()
            if len(windows) != expected_windows:
                raise RuntimeError("Набор контрольных точек неполный")
            replies = (reply for window in windows for reply in json.loads(window["payload"]))
            db.executemany(
                "INSERT INTO speakers (job_id, id, name) VALUES (?, ?, ?)",
                ((job_id, speaker, f"Спикер {speaker}") for speaker in sorted(speakers)),
            )
            db.executemany(
                """INSERT INTO replies
                   (job_id, id, speaker_id, start_ms, end_ms, text, original_text, words, flags)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    (job_id, ordinal, row["speaker_id"], row["start_ms"], row["end_ms"], row["text"],
                     row["text"], json.dumps(row["words"], ensure_ascii=False), json.dumps(row["flags"]))
                    for ordinal, row in enumerate(replies, 1)
                ),
            )
            db.execute("DELETE FROM windows WHERE job_id=?", (job_id,))
            db.execute(
                """UPDATE jobs SET state='succeeded', stage='review', processed_ms=end_ms-start_ms,
                       revision=revision+1, updated=? WHERE id=?""", (time.time(), job_id)
            )

    def transcript(self, job_id: str, *, only_review: bool = False, offset: int = 0, limit: int = -1) -> dict:
        with self.connect() as db:
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                raise ValueError("Задание не найдено")
            recording = db.execute("SELECT * FROM recordings WHERE id=?", (job["recording_id"],)).fetchone()
            speakers = db.execute(
                "SELECT id, name FROM speakers WHERE job_id=? AND merged_into IS NULL ORDER BY id", (job_id,)
            ).fetchall()
            rows = db.execute(
                """SELECT replies.*, speakers.name AS speaker_name FROM replies
                   LEFT JOIN speakers ON speakers.job_id=replies.job_id AND speakers.id=replies.speaker_id
                   WHERE replies.job_id=? AND (NOT ? OR (verified=0 AND flags!='[]'))
                   ORDER BY replies.start_ms, replies.id LIMIT ? OFFSET ?""",
                (job_id, only_review, limit, offset),
            ).fetchall()
            count = db.execute(
                "SELECT count(*) FROM replies WHERE job_id=? AND (NOT ? OR (verified=0 AND flags!='[]'))",
                (job_id, only_review),
            ).fetchone()[0]
        return {
            "job": dict(job), "recording": dict(recording), "speakers": [dict(row) for row in speakers],
            "replies": [self._reply(row) for row in rows], "total": count,
        }

    def reply(self, job_id: str, reply_id: int) -> dict:
        with self.connect() as db:
            row = db.execute(
                """SELECT replies.*, speakers.name AS speaker_name FROM replies
                   LEFT JOIN speakers ON speakers.job_id=replies.job_id AND speakers.id=replies.speaker_id
                   WHERE replies.job_id=? AND replies.id=?""", (job_id, reply_id)
            ).fetchone()
        if row is None:
            raise ValueError("Реплика не найдена")
        return self._reply(row)

    @staticmethod
    def _reply(row) -> dict:
        return {**dict(row), "flags": json.loads(row["flags"]), "words": json.loads(row["words"])}

    @staticmethod
    def _active_speaker(db, job_id: str, speaker_id: int) -> None:
        if db.execute(
            "SELECT 1 FROM speakers WHERE job_id=? AND id=? AND merged_into IS NULL", (job_id, speaker_id)
        ).fetchone() is None:
            raise ValueError("Метка говорящего не найдена")

    def edit_reply(self, job_id: str, reply_id: int, revision: int, text: str, speaker_id: int | None) -> None:
        if len(text) > 16_000:
            raise ValueError("Текст реплики длиннее 16 000 символов")
        with self.connect(write=True) as db:
            if speaker_id is not None:
                self._active_speaker(db, job_id, speaker_id)
            changed = db.execute(
                """UPDATE replies SET text=?, speaker_id=?, verified=1, revision=revision+1
                   WHERE job_id=? AND id=? AND revision=?""", (text.strip(), speaker_id, job_id, reply_id, revision)
            )
            if changed.rowcount != 1:
                raise Conflict("Реплика была изменена. Откройте свежую версию.")
            db.execute("UPDATE jobs SET revision=revision+1, updated=? WHERE id=?", (time.time(), job_id))

    def change_speaker(
        self, job_id: str, speaker_id: int, revision: int, *, name: str = "", into_id: int | None = None
    ) -> None:
        name = " ".join(name.split())
        if (into_id is None and not 0 < len(name) <= 120) or into_id == speaker_id:
            raise ValueError("Укажите имя говорящего или другую метку для объединения")
        with self.connect(write=True) as db:
            self._active_speaker(db, job_id, speaker_id)
            updated = db.execute(
                "UPDATE jobs SET revision=revision+1, updated=? WHERE id=? AND revision=? AND state='succeeded'",
                (time.time(), job_id, revision),
            )
            if updated.rowcount != 1:
                raise Conflict("Стенограмма изменилась. Обновите список говорящих.")
            if into_id is None:
                db.execute("UPDATE speakers SET name=? WHERE job_id=? AND id=?", (name, job_id, speaker_id))
            else:
                self._active_speaker(db, job_id, into_id)
                db.execute(
                    "UPDATE speakers SET merged_into=? WHERE job_id=? AND (id=? OR merged_into=?)",
                    (into_id, job_id, speaker_id, speaker_id),
                )
                db.execute(
                    "UPDATE replies SET speaker_id=?, revision=revision+1 WHERE job_id=? AND speaker_id=?",
                    (into_id, job_id, speaker_id),
                )

    def retain_export(self, job_id: str, digest: str, filename: str) -> None:
        with self.connect(write=True) as db:
            db.execute("INSERT OR IGNORE INTO exports VALUES (?, ?, ?)", (digest, job_id, filename))

    def can_read_export(self, digest: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM exports WHERE digest=?", (digest,)).fetchone() is not None
