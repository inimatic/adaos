from __future__ import annotations

from contextlib import closing, contextmanager
from threading import local
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import uuid
from typing import BinaryIO, Callable

from .audio import CHANNELS, FORMATS, probe
from .meetings import EVENT_SCHEMA
from .models import PROFILE, PROFILES
from .segments import Voice, build_gap_replies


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
CREATE TABLE IF NOT EXISTS text_versions (
    job_id TEXT NOT NULL REFERENCES jobs(id), revision INTEGER NOT NULL,
    title TEXT NOT NULL, created REAL NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (job_id, revision)
);
"""

class Conflict(ValueError):
    pass


class Store:
    def __init__(self, root: Path, *, initialized=False):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.database = self.root / "transcription.sqlite3"
        self.on_commit: Callable[[], None] | None = None
        self._transaction = local()
        if initialized:
            return
        with closing(sqlite3.connect(self.database, timeout=15, isolation_level=None)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA + EVENT_SCHEMA)

    @contextmanager
    def admission(self):
        # Nested layout reads and job inserts share one immediate transaction.
        with self.connect(write=True) as db:
            self._transaction.db = db
            try:
                yield db
            finally:
                del self._transaction.db

    @contextmanager
    def connect(self, *, write: bool = False):
        if hasattr(self._transaction, "db"):
            yield self._transaction.db
            return
        db = sqlite3.connect(self.database, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            changed = db.total_changes > 0
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
        if changed and self.on_commit is not None:
            self.on_commit()

    def import_recording(self, source: Path) -> dict:
        if not source.is_file():
            raise ValueError("Файл записи не найден")
        with source.open("rb") as stream:
            return self.import_media(source.name, stream)

    def import_media(self, filename: str, original: BinaryIO) -> dict:
        source = Path(filename)
        suffix = source.suffix.lower()
        if suffix not in FORMATS:
            raise ValueError("Выберите аудиофайл или видео со звуковой дорожкой")
        staging = self.root / "recording_stage"
        staging.mkdir(exist_ok=True)
        partial = staging / (uuid.uuid4().hex + suffix + ".part")
        digest = hashlib.sha256()
        try:
            with partial.open("xb") as staged:
                while block := original.read(1024 * 1024):
                    digest.update(block)
                    staged.write(block)
            info = probe(partial)
            recording_id = digest.hexdigest()
            filename = recording_id + suffix
            with self.connect(write=True) as db:
                current = db.execute("SELECT * FROM recordings WHERE id=?", (recording_id,)).fetchone()
                filename = current["file_name"] if current else filename
                content_size = partial.stat().st_size
                target = self._content_path(filename)
                target.parent.mkdir(parents=True, exist_ok=True)
                retained = False
                if target.is_file() and target.stat().st_size == content_size:
                    with target.open("rb") as stream:
                        retained = hashlib.file_digest(stream, "sha256").hexdigest() == recording_id
                if not retained:
                    partial.replace(target)
                return self._register_media(db, recording_id, source.stem, filename, info, content_size)
        finally:
            partial.unlink(missing_ok=True)

    def register_uploaded(self, filename: str, path: Path, recording_id: str, size_bytes: int) -> dict:
        source = Path(filename)
        stored_name = recording_id + source.suffix.lower()
        if path != self._content_path(stored_name) or path.stat().st_size != size_bytes:
            raise ValueError("Локальная копия загрузки не соответствует записи")
        info = probe(path)
        with self.connect(write=True) as db:
            return self._register_media(db, recording_id, source.stem, stored_name, info, size_bytes)

    @staticmethod
    def _register_media(db, recording_id, title, filename, info, size_bytes) -> dict:
        db.execute(
            "INSERT OR IGNORE INTO recordings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (recording_id, title, filename, info.duration_ms, info.channels, info.sample_rate, size_bytes, time.time()),
        )
        return dict(db.execute("SELECT * FROM recordings WHERE id=?", (recording_id,)).fetchone())

    def recording(self, recording_id: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT * FROM recordings WHERE id=?", (recording_id,)).fetchone()
        if row is None:
            raise ValueError("Запись не найдена")
        return dict(row)

    def _content_path(self, name: str) -> Path:
        # The local owner import writes into the same checksum-addressed binding as WebUI uploads.
        identity = Path(name)
        if (identity.name != name or identity.suffix not in FORMATS or len(identity.stem) != 64
                or any(char not in "0123456789abcdef" for char in identity.stem)):
            raise ValueError("Недопустимый идентификатор файла записи")
        root = self.root / "files" / "recordings" / "objects" / identity.stem[:2]
        path = root / name
        if path.resolve() != path:
            raise ValueError("Путь к записи изменён")
        return path

    def recording_path(self, recording: dict) -> Path:
        path = self._content_path(recording["file_name"])
        if not path.is_file():
            # Existing standalone CPU runs used a flat, private recordings directory.
            legacy = self.root / "recordings" / path.name
            if legacy.is_file() and legacy.resolve() == legacy and legacy.stat().st_size == recording["bytes"]:
                return legacy
        if not path.is_file() or path.stat().st_size != recording["bytes"]:
            raise ValueError("Локальная копия записи недоступна или изменена")
        return path

    def recordings(self) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM recordings ORDER BY created DESC")]

    def enqueue(self, recording_id: str, start_ms: int, end_ms: int | None, channel: str,
                profile: str = PROFILE) -> str:
        recording = self.recording(recording_id)
        end_ms = recording["duration_ms"] if end_ms is None else end_ms
        if not 0 <= start_ms <= end_ms - 100 or end_ms > recording["duration_ms"]:
            raise ValueError("Задайте интервал внутри записи длиной хотя бы 0,1 с")
        if channel not in CHANNELS or (channel != "mix" and recording["channels"] != 2):
            raise ValueError("Отдельный канал доступен для стереозаписи")
        if profile not in PROFILES:
            raise ValueError("Профиль моделей не найден")
        key = json.dumps([recording_id, start_ms, end_ms, channel, profile]).encode()
        job_id = hashlib.sha256(key).hexdigest()[:32]
        now = time.time()
        with self.connect(write=True) as db:
            db.execute(
                """INSERT OR IGNORE INTO jobs
                   (id, recording_id, start_ms, end_ms, channel, profile, state, stage, created, updated)
                   VALUES (?, ?, ?, ?, ?, ?, 'queued', 'diarization', ?, ?)""",
                (job_id, recording_id, start_ms, end_ms, channel, profile, now, now),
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
                """SELECT jobs.id, recording_id, recordings.title, start_ms, end_ms, channel, profile, state, stage, processed_ms,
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

    def finish(self, job_id: str, expected_windows: int) -> None:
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
            voices = [Voice(**turn) for turn in json.loads(job["voices"])]
            # Rebuild gap markers from the complete timeline, including legacy checkpoints.
            replies = [
                reply
                for window in windows
                for reply in json.loads(window["payload"])
                if "asr_gap" not in reply["flags"]
            ]
            replies.extend(build_gap_replies(replies, voices, job["start_ms"], job["end_ms"]))
            replies.sort(key=lambda reply: (reply["start_ms"], reply["end_ms"]))
            db.executemany(
                "INSERT INTO speakers (job_id, id, name) VALUES (?, ?, ?)",
                ((job_id, speaker, f"Спикер {speaker}") for speaker in sorted({voice.speaker_id for voice in voices})),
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

    def transcript(self, job_id: str, *, only_review: bool = False, offset: int = 0, limit: int = -1,
                   bounds: tuple[int, int] | None = None) -> dict:
        with self.connect() as db:
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                raise ValueError("Задание не найдено")
            recording = db.execute("SELECT * FROM recordings WHERE id=?", (job["recording_id"],)).fetchone()
            speakers = db.execute(
                "SELECT id, name FROM speakers WHERE job_id=? AND merged_into IS NULL ORDER BY id", (job_id,)
            ).fetchall()
            first, last = bounds or (job["start_ms"], job["end_ms"])
            scope = (job_id, only_review, first, last)
            rows = db.execute(
                """SELECT replies.*, speakers.name AS speaker_name FROM replies
                   LEFT JOIN speakers ON speakers.job_id=replies.job_id AND speakers.id=replies.speaker_id
                   WHERE replies.job_id=? AND (NOT ? OR (verified=0 AND flags!='[]'))
                         AND replies.end_ms>? AND replies.start_ms<?
                   ORDER BY replies.start_ms, replies.id LIMIT ? OFFSET ?""",
                (*scope, limit, offset),
            ).fetchall()
            count = db.execute(
                """SELECT count(*) FROM replies WHERE job_id=? AND (NOT ? OR (verified=0 AND flags!='[]'))
                   AND end_ms>? AND start_ms<?""", scope,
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

    def text_versions(self, job_id: str) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                """SELECT revision, title, created FROM text_versions
                   WHERE job_id=? ORDER BY revision DESC""", (job_id,),
            )]

    @staticmethod
    def _version_payload(db, job_id: str) -> dict:
        return {
            "replies": [list(row) for row in db.execute(
                "SELECT id, text, speaker_id, verified FROM replies WHERE job_id=? ORDER BY id", (job_id,),
            )],
            "speakers": [list(row) for row in db.execute(
                "SELECT id, name, merged_into FROM speakers WHERE job_id=? ORDER BY id", (job_id,),
            )],
        }

    def save_text_version(self, job_id: str, revision: int, title: str = "") -> None:
        with self.connect(write=True) as db:
            self._require_text_revision(db, job_id, revision)
            self._retain_text_version(db, job_id, revision, title)

    def restore_text_version(self, job_id: str, revision: int, version: int) -> None:
        with self.connect(write=True) as db:
            self._require_text_revision(db, job_id, revision)
            row = db.execute(
                "SELECT payload FROM text_versions WHERE job_id=? AND revision=?", (job_id, version),
            ).fetchone()
            if row is None:
                raise ValueError("Версия не найдена")
            self._retain_text_version(db, job_id, revision, "Черновик перед восстановлением")
            payload = json.loads(row["payload"])
            db.executemany(
                "UPDATE speakers SET name=?, merged_into=? WHERE job_id=? AND id=?",
                [(name, merged, job_id, speaker_id) for speaker_id, name, merged in payload["speakers"]],
            )
            db.executemany(
                """UPDATE replies SET text=?, speaker_id=?, verified=?, revision=revision+1
                   WHERE job_id=? AND id=?""",
                [(text, speaker_id, verified, job_id, reply_id)
                 for reply_id, text, speaker_id, verified in payload["replies"]],
            )
            db.execute("UPDATE jobs SET revision=revision+1, updated=? WHERE id=?", (time.time(), job_id))
            self._retain_text_version(db, job_id, revision + 1, f"Восстановление версии {version}")

    @staticmethod
    def _require_text_revision(db, job_id: str, revision: int) -> None:
        row = db.execute("SELECT state, revision FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None or row["state"] != "succeeded" or row["revision"] != revision:
            raise Conflict("Стенограмма изменилась. Откройте свежую редакцию.")

    def _retain_text_version(self, db, job_id: str, revision: int, title: str) -> None:
        db.execute(
            "INSERT OR IGNORE INTO text_versions VALUES (?, ?, ?, ?, ?)",
            (job_id, revision, title.strip()[:120] or f"Версия {revision}", time.time(),
             json.dumps(self._version_payload(db, job_id), ensure_ascii=False)),
        )
