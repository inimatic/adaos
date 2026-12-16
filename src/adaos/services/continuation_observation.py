"""Committed, replayable metadata for continuations with a verified desktop scope."""
from __future__ import annotations

from contextlib import closing
import json
import math
import sqlite3

from adaos.domain.execution import ExecutionAttempt
from adaos.services.operation_registry import _identifier


_STATES = {
    "armed": ("queued", "planned"),
    "waiting": ("queued", "waiting"),
    "running": ("running", "applying"),
    "blocked": ("input_required", "blocked"),
    "expired": ("failed", "blocked"),
    "completed": ("completed", "completed"),
    "cancelled": ("cancelled", None),
}


def install_journal(db):
    if db.execute("PRAGMA user_version").fetchone()[0] >= 2:
        return
    db.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS observation_identity (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), epoch TEXT NOT NULL);
        INSERT OR IGNORE INTO observation_identity VALUES(1, lower(hex(randomblob(16))));
        CREATE TABLE IF NOT EXISTS observation_scopes (
            id TEXT PRIMARY KEY, node TEXT NOT NULL, subnet TEXT NOT NULL, webspace TEXT NOT NULL,
            started TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
        CREATE TABLE IF NOT EXISTS observation_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL, status TEXT NOT NULL,
            updated TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
        CREATE TABLE IF NOT EXISTS observation_execution (
            id TEXT NOT NULL, seq INTEGER NOT NULL, detail TEXT NOT NULL, PRIMARY KEY(id,seq));
        CREATE TRIGGER IF NOT EXISTS observe_continuation_creation AFTER INSERT ON observation_scopes
        BEGIN
            INSERT INTO observation_events(id,status,updated)
                SELECT id,status,NEW.started FROM continuations WHERE id=NEW.id;
        END;
        CREATE TRIGGER IF NOT EXISTS observe_continuation_transition
        AFTER UPDATE OF status,attempts ON continuations
        WHEN (OLD.status<>NEW.status OR OLD.attempts<>NEW.attempts)
             AND EXISTS (SELECT 1 FROM observation_scopes WHERE id=NEW.id)
        BEGIN
            INSERT INTO observation_events(id,status) VALUES(NEW.id,NEW.status);
        END;
        PRAGMA user_version=2;
        COMMIT;
    """)


def bind_observation(db, continuation_id, ctx, invocation):
    config = getattr(ctx, "config", None)
    node = getattr(config, "node_id", None)
    subnet = getattr(config, "subnet_id", None)
    webspace = invocation.get("webspace_id")
    if all(_identifier(value) for value in (node, subnet, webspace)):
        db.execute("INSERT INTO observation_scopes(id,node,subnet,webspace) VALUES(?,?,?,?)",
                   (continuation_id, node, subnet, webspace))


def record_execution(db: sqlite3.Connection, continuation_id: str, attempt: ExecutionAttempt) -> None:
    if not all(_identifier(value) for value in (attempt.attempt_id, attempt.provider_id, attempt.owner_ref)):
        return
    detail = {"attempt_id": attempt.attempt_id, "provider_id": attempt.provider_id,
              "skill_ref": attempt.owner_ref, "status": attempt.status}
    if attempt.resource_observations:
        sample = attempt.resource_observations[-1]
        rss, cpu = sample.get("rss_bytes"), sample.get("cpu_seconds")
        if type(rss) is int and 0 <= rss < 2**63:
            detail["rss_bytes"] = rss
        if type(cpu) in {int, float} and 0 <= cpu < 2**63 and math.isfinite(cpu):
            detail["cpu_seconds"] = cpu
    encoded = json.dumps(detail, sort_keys=True, separators=(",", ":"))
    previous = db.execute("SELECT detail FROM observation_execution WHERE id=? ORDER BY seq DESC LIMIT 1",
                          (continuation_id,)).fetchone()
    if previous is not None and previous[0] == encoded:
        return
    event = db.execute("""INSERT INTO observation_events(id,status)
        SELECT c.id,c.status FROM continuations c JOIN observation_scopes s ON c.id=s.id WHERE c.id=?""", (continuation_id,))
    if event.rowcount:
        db.execute("INSERT INTO observation_execution VALUES (?,?,?)", (continuation_id, event.lastrowid, encoded))


def project_events(registry, path, limit):
    if not path.is_file():
        return 0
    with registry.read_connection() as reader:
        cursor = registry.cursor(reader, "continuations")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        source.execute("BEGIN")
        version = source.execute("PRAGMA user_version").fetchone()[0]
        if version < 1:
            return 0
        epoch = source.execute("SELECT epoch FROM observation_identity WHERE singleton=1").fetchone()[0]
        start = cursor["seq"] if cursor["epoch"] == epoch else 0
        attempt = ("(SELECT a.detail FROM observation_execution a WHERE a.id=e.id AND a.seq<=e.seq "
                   "ORDER BY a.seq DESC LIMIT 1)" if version >= 2 else "NULL")
        rows = source.execute(f"""
            SELECT e.seq,e.id,e.status,e.updated,s.started,s.webspace,s.node,s.subnet,{attempt} FROM observation_events e
            JOIN observation_scopes s ON s.id=e.id
            WHERE e.seq>? ORDER BY e.seq LIMIT ?
        """, (start, limit)).fetchall()
    if not rows:
        return 0
    pending = []
    for seq, operation_id, state, updated, started, webspace, node, subnet, execution in rows:
        if (node, subnet) != (registry.node_id, registry.subnet_id):
            continue
        status, stage = _STATES.get(state, ("unknown", None))
        row = {"node_id": node, "operation_id": operation_id,
               "kind": "continuation", "webspace_id": webspace, "status": status,
               "revision": seq, "updated_at": updated, "started_at": started}
        if stage:
            row["stage"] = stage
        if execution:
            row["execution"] = json.loads(execution)
            if state == "waiting" and row["execution"]["status"] == "running":
                row.update(status="running", stage="applying")
        pending.append(row)
    with registry.connect() as index, index:
        registry.begin_write(index)
        if registry.cursor(index, "continuations") != cursor:
            return 0
        registry.store_many(index, pending)
        registry.advance(index, "continuations", epoch, rows[-1][0])
    return len(rows)
