"""Committed local Application and installed-catalog invalidations in APREG."""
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


@dataclass(frozen=True, slots=True)
class CatalogHeaderWitness:
    digest: str
    revision: int
    installed: bool


def _ensure_installed_membership_schema(con: sqlite3.Connection) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS application_catalog_installed_membership(
        epoch_id TEXT NOT NULL, sequence INTEGER NOT NULL,
        before_member INTEGER NOT NULL CHECK(before_member IN (0,1)),
        after_member INTEGER NOT NULL CHECK(after_member IN (0,1)),
        PRIMARY KEY(epoch_id, sequence)
    )""")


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
    _ensure_installed_membership_schema(con)


def reset_change_epoch(con: sqlite3.Connection) -> None:
    # An explicit authority re-read is not a replay of every missed change.
    # Old checkpoints must demand a new snapshot, even inside one runtime.
    con.execute("DELETE FROM application_catalog_change")
    _ensure_installed_membership_schema(con)
    con.execute("DELETE FROM application_catalog_installed_membership")
    con.execute("UPDATE application_navigation_state SET change_epoch_id=?,change_sequence=0 WHERE singleton=1",
                ("apreg.changes." + uuid.uuid4().hex,))


def catalog_header_witness(con: sqlite3.Connection, application_id: str) -> CatalogHeaderWitness | None:
    row = con.execute(
        """SELECT payload_digest,definition_revision,(installed=1 OR local_beta=1) AS installed FROM application_index
           WHERE source_kind=? AND application_id=? AND validation_status='valid'""",
        (APPLICATION_STORE_SOURCE_KIND, application_id),
    ).fetchone()
    if row is None:
        return None
    if type(row[1]) is not int or row[1] < 1:
        # An unprepared migration row has no qualified resource revision.
        return None
    return CatalogHeaderWitness(str(row[0]), row[1], bool(row[2]))


def append_catalog_change(
    con: sqlite3.Connection, application_id: str,
    before: CatalogHeaderWitness | None, after: CatalogHeaderWitness | None,
) -> None:
    if before == after:
        return
    state = con.execute("SELECT ready,change_epoch_id,change_sequence FROM application_navigation_state WHERE singleton=1").fetchone()
    if state is None or state[0] != 1 or not state[1]:
        return  # initial/repair rebuild establishes a fresh checkpoint
    sequence = int(state[2]) + 1
    revision = after.revision if after is not None else before.revision
    con.execute("INSERT INTO application_catalog_change VALUES(?,?,?,?)",
                (sequence, application_id, "upsert" if after is not None else "remove", revision))
    statement = "INSERT INTO application_catalog_installed_membership VALUES(?,?,?,?)"
    membership = (state[1], sequence, bool(before and before.installed), bool(after and after.installed))
    try:
        con.execute(statement, membership)
    except sqlite3.OperationalError as exc:
        if "no such table: application_catalog_installed_membership" not in str(exc):
            raise
        # Older prepared projections can add this companion relation on the next owner write.
        _ensure_installed_membership_schema(con)
        con.execute(statement, membership)
    con.execute("UPDATE application_navigation_state SET change_sequence=? WHERE singleton=1", (sequence,))
    con.execute("DELETE FROM application_catalog_change WHERE sequence<=?", (sequence - CHANGE_RETENTION,))
    con.execute("DELETE FROM application_catalog_installed_membership WHERE (epoch_id,sequence)<=(?,?) OR epoch_id>?",
                (state[1], sequence - CHANGE_RETENTION, state[1]))


def read_catalog_changes(con: sqlite3.Connection, state: sqlite3.Row, *, after: int, limit: int,
                         installed_only: bool = False) -> CatalogChangeSlice:
    epoch = str(state["change_epoch_id"] or "")
    current = int(state["change_sequence"])
    def resync() -> CatalogChangeSlice:
        return CatalogChangeSlice(epoch, after, resync_required=True)
    if not epoch or after < 0 or after > current:
        return resync()
    if after == current:
        return CatalogChangeSlice(epoch, current)
    if installed_only:
        try:
            rows = con.execute(
                """SELECT c.sequence,c.application_id,c.kind,c.revision,m.before_member,m.after_member
                   FROM application_catalog_change c LEFT JOIN application_catalog_installed_membership m
                     ON m.epoch_id=? AND m.sequence=c.sequence
                   WHERE c.sequence>? ORDER BY c.sequence LIMIT ?""", (epoch, after, limit + 1),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table: application_catalog_installed_membership" not in str(exc):
                raise
            return resync()
    else:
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
    observed = rows[:limit]
    if installed_only:
        if any(row[4] is None or row[5] is None for row in observed):
            return resync()
        changes = tuple(CatalogChange(int(row[0]), row[1], "upsert" if row[5] else "remove", int(row[3]))
                        for row in observed if row[4] or row[5])
    else:
        changes = tuple(CatalogChange(int(row[0]), row[1], row[2], int(row[3])) for row in observed)
    return CatalogChangeSlice(epoch, int(observed[-1][0]), changes, len(rows) > limit)
