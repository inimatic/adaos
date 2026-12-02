"""Committed, replayable metadata for continuations with a verified desktop scope."""
from __future__ import annotations

from contextlib import closing
import sqlite3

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
    if db.execute("PRAGMA user_version").fetchone()[0] >= 1:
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
        PRAGMA user_version=1;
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


def project_events(registry, path, limit):
    if not path.is_file():
        return 0
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        if source.execute("PRAGMA user_version").fetchone()[0] < 1:
            return 0
        epoch = source.execute("SELECT epoch FROM observation_identity WHERE singleton=1").fetchone()[0]
        with registry.connect() as index:
            cursor = registry.cursor(index, "continuations")
            start = cursor["seq"] if cursor["epoch"] == epoch else 0
            rows = source.execute("""
                SELECT e.seq,e.id,e.status,e.updated,s.started,s.webspace,s.node,s.subnet FROM observation_events e
                JOIN observation_scopes s ON s.id=e.id
                WHERE e.seq>? ORDER BY e.seq LIMIT ?
            """, (start, limit)).fetchall()
            if not rows:
                return 0
            with index:
                index.execute("BEGIN IMMEDIATE")
                if registry.cursor(index, "continuations") != cursor:
                    return 0
                for seq, operation_id, state, updated, started, webspace, node, subnet in rows:
                    if (node, subnet) != (registry.node_id, registry.subnet_id):
                        continue
                    status, stage = _STATES.get(state, ("unknown", None))
                    row = {"node_id": node, "operation_id": operation_id,
                           "kind": "continuation", "webspace_id": webspace, "status": status,
                           "revision": seq, "updated_at": updated, "started_at": started}
                    if stage:
                        row["stage"] = stage
                    registry.store(index, row)
                registry.advance(index, "continuations", epoch, rows[-1][0])
            return len(rows)
