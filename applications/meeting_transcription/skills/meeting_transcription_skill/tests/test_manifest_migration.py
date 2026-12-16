from contextlib import closing
from pathlib import Path
import sqlite3

import yaml


def test_cpu_upgrade_preserves_recordings_and_attempts_on_replay():
    manifest = yaml.safe_load((Path(__file__).resolve().parents[1] / "skill.yaml").read_bytes())
    lifecycle = manifest["data_lifecycle"]
    assert {"dispatch.lock", "worker.lock", "alignment-worker.lock"} <= set(lifecycle["coordination_files"])
    database = next(db for db in lifecycle["databases"] if db["path"] == "transcription.sqlite3")
    initial, upgrade = database["migrations"][:2]
    assert (initial["version"], upgrade["version"]) == (1, 2)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA foreign_keys = ON")
        for statement in initial["statements"]:
            db.execute(statement)
        db.execute("INSERT INTO recordings VALUES ('r', 'test', 'test.wav', 1000, 1, 16000, 1, 0)")
        db.execute("""INSERT INTO jobs (id, recording_id, start_ms, end_ms, channel, profile,
                    state, stage, created, updated)
                    VALUES ('j', 'r', 0, 1000, 'mix', 'cpu', 'queued', 'queued', 0, 0)""")
        for statement in upgrade["statements"]:
            db.execute(statement)
        db.execute("INSERT INTO cpu_attempts (job_id, generation, attempt_id) VALUES ('j', 'g', 'p')")
        for statement in upgrade["statements"]:
            db.execute(statement)
        assert db.execute("""SELECT r.file_name, a.attempt_id FROM recordings r
                           JOIN jobs j ON j.recording_id = r.id
                           JOIN cpu_attempts a ON a.job_id = j.id""").fetchall() == [("test.wav", "p")]
