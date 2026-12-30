"""Committed invalidations for Application catalog membership in APREG."""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from typing import Literal
import uuid

from adaos.services.application_registry_projection import APPLICATION_STORE_SOURCE_KIND


CHANGE_RETENTION = 10_000
PUBLIC_CATALOG_MEMBERSHIP = "(kind='application' AND visibility='public' AND COALESCE(stable_release_digest,'')!='')"
_INSTALLED_MEMBERSHIP_TABLE = "application_catalog_installed_membership"
_PUBLIC_MEMBERSHIP_TABLE = "application_catalog_public_membership"
_CARD_CHANGE_TABLE = "application_catalog_card_change"
_CARD_CHANGE_TITLE_TABLE = "application_catalog_card_change_title"
_CARD_CHANGE_PROJECT_TABLE = "application_catalog_card_change_project"


@dataclass(frozen=True, slots=True)
class CatalogChange:
    sequence: int
    application_id: str
    kind: str
    revision: int | str | None
    resource_kind: Literal["application", "project"] = "application"


@dataclass(frozen=True, slots=True)
class CatalogChangeSlice:
    epoch_id: str
    next_sequence: int
    changes: tuple[CatalogChange, ...] = ()
    has_more: bool = False
    resync_required: bool = False
    workspace_project_generation: int | None = None
    workspace_project_journal_generation: int | None = None


@dataclass(frozen=True, slots=True)
class CatalogHeaderWitness:
    digest: str
    revision: int
    installed: bool
    in_public_catalog: bool
    title_folded: str | None = None
    legacy_project_id: str | None = None


@dataclass(frozen=True, slots=True)
class CatalogWakeCheckpoint:
    epoch_id: str
    sequence: int
    project_journal_generation: int


def catalog_wake_views(
    con: sqlite3.Connection, after: CatalogWakeCheckpoint | None, current: CatalogWakeCheckpoint,
) -> tuple[str, ...]:
    """Choose scoped wake hints from the committed card journal."""
    if after is None or after.epoch_id != current.epoch_id or after.sequence > current.sequence:
        return ("installed", "marketplace")
    installed = after.project_journal_generation != current.project_journal_generation
    length = current.sequence - after.sequence
    if not length:
        return ("installed",) if installed else ()
    if length > CHANGE_RETENTION:
        return ("installed", "marketplace")
    count, installed_event, public_event = con.execute(
        f"""SELECT COUNT(*),MAX(before_installed=1 OR after_installed=1 OR revision=0),
                   MAX(before_public=1 OR after_public=1)
            FROM {_CARD_CHANGE_TABLE} WHERE sequence>? AND sequence<=?""",
        (after.sequence, current.sequence),
    ).fetchone()
    if count != length:
        return ("installed", "marketplace")
    return tuple(view for view, needed in (("installed", installed or installed_event),
                                           ("marketplace", public_event)) if needed)


def _ensure_membership_schema(con: sqlite3.Connection, table: str) -> None:
    con.execute(f"""CREATE TABLE IF NOT EXISTS {table}(
        epoch_id TEXT NOT NULL, sequence INTEGER NOT NULL,
        before_member INTEGER NOT NULL CHECK(before_member IN (0,1)),
        after_member INTEGER NOT NULL CHECK(after_member IN (0,1)),
        PRIMARY KEY(epoch_id, sequence)
    )""")


def _ensure_card_change_schema(con: sqlite3.Connection) -> None:
    con.execute(f"""CREATE TABLE IF NOT EXISTS {_CARD_CHANGE_TABLE}(
        sequence INTEGER PRIMARY KEY, application_id TEXT NOT NULL, revision INTEGER NOT NULL,
        before_installed INTEGER NOT NULL CHECK(before_installed IN (0,1)),
        after_installed INTEGER NOT NULL CHECK(after_installed IN (0,1)),
        before_public INTEGER NOT NULL CHECK(before_public IN (0,1)),
        after_public INTEGER NOT NULL CHECK(after_public IN (0,1))
    )""")
    con.execute(f"""CREATE TABLE IF NOT EXISTS {_CARD_CHANGE_TITLE_TABLE}(
        sequence INTEGER PRIMARY KEY REFERENCES {_CARD_CHANGE_TABLE}(sequence) ON DELETE CASCADE,
        before_title TEXT, after_title TEXT
    )""")
    con.execute(f"""CREATE TABLE IF NOT EXISTS {_CARD_CHANGE_PROJECT_TABLE}(
        sequence INTEGER PRIMARY KEY REFERENCES {_CARD_CHANGE_TABLE}(sequence) ON DELETE CASCADE,
        manifest_digest TEXT
    )""")


def ensure_change_schema(con: sqlite3.Connection) -> None:
    columns = {row[1] for row in con.execute("PRAGMA table_info(application_navigation_state)")}
    for name, declaration in (
        ("change_epoch_id", "TEXT"), ("change_sequence", "INTEGER NOT NULL DEFAULT 0"),
        ("card_change_sequence", "INTEGER NOT NULL DEFAULT 0"),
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
    for table in (_INSTALLED_MEMBERSHIP_TABLE, _PUBLIC_MEMBERSHIP_TABLE):
        _ensure_membership_schema(con, table)
    _ensure_card_change_schema(con)


def reset_change_epoch(con: sqlite3.Connection) -> None:
    # An explicit authority re-read is not a replay of every missed change.
    # Old checkpoints must demand a new snapshot, even inside one runtime.
    con.execute("DELETE FROM application_catalog_change")
    for table in (_INSTALLED_MEMBERSHIP_TABLE, _PUBLIC_MEMBERSHIP_TABLE):
        _ensure_membership_schema(con, table)
        con.execute(f"DELETE FROM {table}")
    _ensure_card_change_schema(con)
    con.execute(f"DELETE FROM {_CARD_CHANGE_TABLE}")
    con.execute("""UPDATE application_navigation_state SET change_epoch_id=?,change_sequence=0,card_change_sequence=0
                   WHERE singleton=1""",
                ("apreg.changes." + uuid.uuid4().hex,))


def catalog_header_witness(con: sqlite3.Connection, application_id: str) -> CatalogHeaderWitness | None:
    row = con.execute(
        f"""SELECT a.payload_digest,a.definition_revision,(a.installed=1 OR a.local_beta=1),
                   {PUBLIC_CATALOG_MEMBERSHIP},a.title_folded,a.legacy_project_id
            FROM application_index a WHERE a.source_kind=? AND a.application_id=? AND a.validation_status='valid'""",
        (APPLICATION_STORE_SOURCE_KIND, application_id),
    ).fetchone()
    if row is None:
        return None
    if type(row[1]) is not int or row[1] < 1:
        # An unprepared migration row has no qualified resource revision.
        return None
    return CatalogHeaderWitness(str(row[0]), row[1], bool(row[2]), bool(row[3]), row[4], row[5])


def append_catalog_change(
    con: sqlite3.Connection, application_id: str,
    before: CatalogHeaderWitness | None, after: CatalogHeaderWitness | None, *, placement_only: bool = False,
) -> tuple[str, ...]:
    if before == after:
        return ()
    state = con.execute("""SELECT ready,change_epoch_id,change_sequence,card_change_sequence
                           FROM application_navigation_state WHERE singleton=1""").fetchone()
    if state is None or state["ready"] != 1 or not state["change_epoch_id"]:
        return ()  # initial/repair rebuild establishes a fresh checkpoint
    epoch = state["change_epoch_id"]
    sequence = int(state["change_sequence"]) + 1
    revision = after.revision if after is not None else before.revision
    con.execute("INSERT INTO application_catalog_change VALUES(?,?,?,?)",
                (sequence, application_id, "upsert" if after is not None else "remove", revision))
    affected_views = []
    memberships = []
    for view, table, before_member, after_member in (
        ("installed", _INSTALLED_MEMBERSHIP_TABLE, before and before.installed, after and after.installed),
        ("marketplace", _PUBLIC_MEMBERSHIP_TABLE, before and before.in_public_catalog, after and after.in_public_catalog),
    ):
        if before_member or after_member:
            affected_views.append(view)
        memberships.extend((bool(before_member), bool(after_member)))
        statement = f"INSERT INTO {table} VALUES(?,?,?,?)"
        membership = (epoch, sequence, bool(before_member), bool(after_member))
        try:
            con.execute(statement, membership)
        except sqlite3.OperationalError as exc:
            if f"no such table: {table}" not in str(exc):
                raise
            _ensure_membership_schema(con, table)
            con.execute(statement, membership)
        con.execute(f"DELETE FROM {table} WHERE (epoch_id,sequence)<=(?,?) OR epoch_id>?",
                    (epoch, sequence - CHANGE_RETENTION, epoch))
    con.execute("UPDATE application_navigation_state SET change_sequence=? WHERE singleton=1", (sequence,))
    con.execute("DELETE FROM application_catalog_change WHERE sequence<=?", (sequence - CHANGE_RETENTION,))
    if (placement_only and before is not None and after is not None and before.revision == after.revision
            and before.installed == after.installed and before.in_public_catalog == after.in_public_catalog):
        return ()
    # Both cuts commit with the same owner effect. The compact cards retain
    # their own history so routing traffic cannot exhaust their checkpoints.
    card_sequence = int(state["card_change_sequence"]) + 1
    con.execute(f"INSERT INTO {_CARD_CHANGE_TABLE} VALUES(?,?,?,?,?,?,?)",
                (card_sequence, application_id, revision, *memberships))
    if affected_views:
        # A changed Project claim may affect the merged Installed search
        # independently of the Application title.
        comparable_titles = (
            before is None or after is None or before.legacy_project_id == after.legacy_project_id
        )
        con.execute(f"INSERT INTO {_CARD_CHANGE_TITLE_TABLE} VALUES(?,?,?)",
                    (card_sequence, before.title_folded if before and comparable_titles else None,
                     after.title_folded if after and comparable_titles else None))
    con.execute("UPDATE application_navigation_state SET card_change_sequence=? WHERE singleton=1", (card_sequence,))
    con.execute(f"DELETE FROM {_CARD_CHANGE_TABLE} WHERE sequence<=?", (card_sequence - CHANGE_RETENTION,))
    return tuple(affected_views)


def append_project_catalog_changes(con: sqlite3.Connection, changes: tuple[tuple[str, str | None], ...]) -> bool:
    """Commit local compatibility invalidations in the ordered card journal."""
    if not changes:
        return False
    state = con.execute("""SELECT card_change_sequence FROM application_navigation_state
                           WHERE singleton=1 AND ready=1 AND change_epoch_id IS NOT NULL""").fetchone()
    if state is None:
        return False
    current = int(state[0])
    next_sequence = current + len(changes)
    retained = tuple(enumerate(changes[-CHANGE_RETENTION:], max(current, next_sequence - CHANGE_RETENTION) + 1))
    # A revision of zero is a Project marker. Legacy readers see no
    # Application membership and still have their Project generation fence.
    con.executemany(f"INSERT INTO {_CARD_CHANGE_TABLE} VALUES(?,?,0,0,0,0,0)",
                    ((sequence, project_id) for sequence, (project_id, _) in retained))
    con.executemany(f"INSERT INTO {_CARD_CHANGE_PROJECT_TABLE} VALUES(?,?)",
                    ((sequence, manifest_digest) for sequence, (_, manifest_digest) in retained))
    con.execute("UPDATE application_navigation_state SET card_change_sequence=? WHERE singleton=1", (next_sequence,))
    con.execute(f"DELETE FROM {_CARD_CHANGE_TABLE} WHERE sequence<=?", (next_sequence - CHANGE_RETENTION,))
    return True


def _read_member_changes(con: sqlite3.Connection, *, epoch: str, after: int, current: int, limit: int,
                         installed_only: bool, catalog_cards_only: bool,
                         continuation_title: str = "", include_workspace_projects: bool = False) -> CatalogChangeSlice:
    prefix: tuple[str, ...]
    if catalog_cards_only:
        membership = "installed" if installed_only else "public"
        table = _CARD_CHANGE_TABLE
        relation = f"FROM {table} AS c"
        window = "WHERE c.sequence>? AND c.sequence<=?"
        sequence = "c.sequence"
        before_member, after_member = f"c.before_{membership}", f"c.after_{membership}"
        prefix = ()
    else:
        table = _INSTALLED_MEMBERSHIP_TABLE if installed_only else _PUBLIC_MEMBERSHIP_TABLE
        # Traverse the membership's indexed epoch/sequence range and probe
        # each addressed aggregate event from the same transaction.
        relation = f"FROM {table} AS m CROSS JOIN application_catalog_change AS c ON c.sequence=m.sequence"
        window = "WHERE m.epoch_id=? AND m.sequence>? AND m.sequence<=?"
        sequence = "m.sequence"
        before_member, after_member = "m.before_member", "m.after_member"
        prefix = (epoch,)
    history = f"{relation} {window}"
    matching = f"{before_member}=1 OR {after_member}=1"
    filter_values: tuple[str, ...] = ()
    if continuation_title:
        relation += f" LEFT JOIN {_CARD_CHANGE_TITLE_TABLE} AS t ON t.sequence=c.sequence"
        # Older records may lack the title observation. Their membership
        # change conservatively invalidates a continued search.
        matching = (f"({before_member}=1 AND (t.before_title IS NULL OR instr(t.before_title,?)>0))"
                    f" OR ({after_member}=1 AND (t.after_title IS NULL OR instr(t.after_title,?)>0))")
        if installed_only:
            matching += f" OR {before_member}!={after_member}"
        filter_values = (continuation_title, continuation_title)
    project_columns = ""
    if include_workspace_projects:
        relation += f" LEFT JOIN {_CARD_CHANGE_PROJECT_TABLE} AS p ON p.sequence=c.sequence AND c.revision=0"
        matching += " OR c.revision=0"
        project_columns = ",p.sequence,p.manifest_digest"
    try:
        rows = con.execute(
            f"""SELECT {sequence},c.application_id,c.revision,{after_member}{project_columns}
                {relation} {window} AND ({matching})
                ORDER BY {sequence} LIMIT ?""",
            (*prefix, after, current, *filter_values, limit + 1),
        ).fetchall()
        has_more = len(rows) > limit
        covered_through = int(rows[-1][0]) if has_more else current
        # Only skip records with continuous owner history and membership
        # evidence, including lookahead. Both sides of the joined range have
        # unique keys, so a missing row cannot be masked by another sequence.
        if covered_through - after != len(rows):
            covered = con.execute(f"SELECT COUNT(*) {history}", (*prefix, after, covered_through)).fetchone()[0]
            if covered != covered_through - after:
                return CatalogChangeSlice(epoch, after, resync_required=True)
    except sqlite3.OperationalError as exc:
        if continuation_title and f"no such table: {_CARD_CHANGE_TITLE_TABLE}" in str(exc):
            return _read_member_changes(con, epoch=epoch, after=after, current=current, limit=limit,
                                        installed_only=installed_only, catalog_cards_only=True,
                                        include_workspace_projects=include_workspace_projects)
        if include_workspace_projects and f"no such table: {_CARD_CHANGE_PROJECT_TABLE}" in str(exc):
            return CatalogChangeSlice(epoch, after, resync_required=True)
        if catalog_cards_only or f"no such table: {table}" not in str(exc):
            raise
        return CatalogChangeSlice(epoch, after, resync_required=True)
    changes = []
    for number, resource_id, revision, member, *project in rows:
        if include_workspace_projects and revision == 0:
            proof_sequence, manifest_digest = project
            if proof_sequence != number:
                return CatalogChangeSlice(epoch, after, resync_required=True)
            changes.append(CatalogChange(number, resource_id, "upsert" if manifest_digest else "remove",
                                         manifest_digest, "project"))
        else:
            changes.append(CatalogChange(number, resource_id, "upsert" if member else "remove", int(revision)))
    next_sequence = covered_through - 1 if has_more else current
    return CatalogChangeSlice(epoch, next_sequence, tuple(changes[:limit]), has_more)


def read_catalog_changes(con: sqlite3.Connection, state: sqlite3.Row, *, after: int, limit: int,
                         installed_only: bool = False, catalog_only: bool = False,
                         catalog_cards_only: bool = False, continuation_title: str = "",
                         include_workspace_projects: bool = False) -> CatalogChangeSlice:
    if catalog_cards_only and installed_only == catalog_only:
        raise ValueError("a card journal needs one catalog membership filter")
    if continuation_title and not catalog_cards_only:
        raise ValueError("title continuation requires the card journal")
    if include_workspace_projects and not (catalog_cards_only and installed_only):
        raise ValueError("Workspace Projects require the Installed card journal")
    epoch = str(state["change_epoch_id"] or "")
    current = int(state["card_change_sequence"] if catalog_cards_only else state["change_sequence"])

    def resync() -> CatalogChangeSlice:
        return CatalogChangeSlice(epoch, after, resync_required=True)

    if not epoch or after < 0 or after > current:
        return resync()
    if after == current:
        return CatalogChangeSlice(epoch, current)
    if installed_only or catalog_only:
        return _read_member_changes(con, epoch=epoch, after=after, current=current, limit=limit,
                                    installed_only=installed_only, catalog_cards_only=catalog_cards_only,
                                    continuation_title=continuation_title, include_workspace_projects=include_workspace_projects)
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
    changes = tuple(CatalogChange(int(row[0]), row[1], row[2], int(row[3])) for row in observed)
    return CatalogChangeSlice(epoch, int(observed[-1][0]), changes, len(rows) > limit)
