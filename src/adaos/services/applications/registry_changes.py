"""Committed Application catalog invalidations in the existing APREG database.

This stream covers the unfiltered local aggregate catalog only. Events are
not payload snapshots, operation progress, grants, or cross-owner ordering.
The owner projection apply and its change sequence commit atomically.
"""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3
import uuid

from adaos.services.application_registry_projection import APPLICATION_STORE_SOURCE_KIND


CHANGE_RETENTION = 10_000


@dataclass(frozen=True, slots=True)
class CatalogChange:
    sequence: int
    application_id: str
    kind: str
    revision: int


@dataclass(frozen=True, slots=True)
class CatalogChangeSlice:
    epoch_id: str
    next_sequence: int
    changes: tuple[CatalogChange, ...] = ()
    has_more: bool = False
    resync_required: bool = False


def ensure_change_schema(con: sqlite3.Connection) -> None:
    columns = {row[1] for row in con.execute("PRAGMA table_info(application_navigation_state)")}
    for name, declaration in (
        ("change_epoch_id", "TEXT"), ("change_sequence", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in columns:
            con.execute(f"ALTER TABLE application_navigation_state ADD COLUMN {name} {declaration}")
    con.execute(
        """CREATE TABLE IF NOT EXISTS application_catalog_change(
               sequence INTEGER PRIMARY KEY,
               application_id TEXT NOT NULL,
               kind TEXT NOT NULL CHECK(kind IN ('upsert','remove')),
               revision INTEGER NOT NULL
           )"""
    )


def reset_change_epoch(con: sqlite3.Connection) -> None:
    # An explicit authority re-read is not a replay of every missed change.
    # Old checkpoints must demand a new snapshot, even inside one runtime.
    con.execute("DELETE FROM application_catalog_change")
    con.execute("UPDATE application_navigation_state SET change_epoch_id=?,change_sequence=0 WHERE singleton=1",
                ("apreg.changes." + uuid.uuid4().hex,))


def catalog_header_witness(con: sqlite3.Connection, application_id: str) -> tuple[str, int] | None:
    row = con.execute(
        """SELECT payload_digest,definition_revision FROM application_index
           WHERE source_kind=? AND application_id=? AND validation_status='valid'""",
        (APPLICATION_STORE_SOURCE_KIND, application_id),
    ).fetchone()
    if row is None:
        return None
    if type(row[1]) is not int or row[1] < 1:
        # An unprepared migration row has no qualified resource revision.
        return None
    return str(row[0]), row[1]


def append_catalog_change(
    con: sqlite3.Connection, application_id: str,
    before: tuple[str, int] | None, after: tuple[str, int] | None,
) -> None:
    if before == after:
        return
    state = con.execute("SELECT ready,change_epoch_id,change_sequence FROM application_navigation_state WHERE singleton=1").fetchone()
    if state is None or state[0] != 1 or not state[1]:
        return  # initial/repair rebuild establishes a fresh checkpoint
    sequence = int(state[2]) + 1
    revision = after[1] if after is not None else before[1]
    con.execute("INSERT INTO application_catalog_change VALUES(?,?,?,?)",
                (sequence, application_id, "upsert" if after is not None else "remove", revision))
    con.execute("UPDATE application_navigation_state SET change_sequence=? WHERE singleton=1", (sequence,))
    con.execute("DELETE FROM application_catalog_change WHERE sequence<=?", (sequence - CHANGE_RETENTION,))


def read_catalog_changes(con: sqlite3.Connection, state: sqlite3.Row, *, after: int, limit: int) -> CatalogChangeSlice:
    epoch = str(state["change_epoch_id"] or "")
    current = int(state["change_sequence"])
    def resync() -> CatalogChangeSlice:
        return CatalogChangeSlice(epoch, after, resync_required=True)
    if not epoch or after < 0 or after > current:
        return resync()
    if after == current:
        return CatalogChangeSlice(epoch, current)
    rows = con.execute(
        """SELECT sequence,application_id,kind,revision FROM application_catalog_change
           WHERE sequence>? ORDER BY sequence LIMIT ?""", (after, limit + 1),
    ).fetchall()
    # Retention expiry and a damaged/missing row have identical safe semantics.
    # Never jump a consumer over a gap, including the first retained event.
    if not rows or any(row[0] != after + index + 1 for index, row in enumerate(rows)):
        return resync()
    if len(rows) <= limit and rows[-1][0] != current:
        return resync()
    changes = tuple(CatalogChange(int(row[0]), row[1], row[2], int(row[3])) for row in rows[:limit])
    return CatalogChangeSlice(epoch, changes[-1].sequence, changes, len(rows) > limit)
