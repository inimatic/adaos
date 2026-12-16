"""A reusable addressed relation observation over one existing file owner.

The native records remain authoritative. The derived SQLite relation stores
only owner references and a current/partial/unavailable cut, not payloads,
permissions or execution authority. Preparation/recovery is an explicit
owner operation; ordinary reads never rebuild or scan the inventory.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import re
import sqlite3
from typing import Callable, Generic, Iterable, Iterator, Sequence, TypeVar
import uuid

from adaos.services.artifact_pipeline.storage import mutation_lock


RecordT = TypeVar("RecordT")


class OwnerRelationObservationUnavailable(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class OwnerRelationLayout:
    """Trusted adapter-owned SQL identifiers, also retaining existing layouts."""

    scope: str
    record: str
    version: int

    def __post_init__(self) -> None:
        if (not re.fullmatch(r"[a-z][a-z_]*", self.scope)
                or not re.fullmatch(r"[a-z][a-z_]*", self.record)
                or type(self.version) is not int or self.version < 1):
            raise ValueError("invalid owner relation layout")

    @property
    def scope_id(self) -> str:
        return self.scope + "_id"

    @property
    def record_id(self) -> str:
        return self.record + "_id"

    @property
    def pending_scope(self) -> str:
        return "pending_" + self.scope_id

    @property
    def ref_table(self) -> str:
        return self.record + "_ref"

    @property
    def cut_table(self) -> str:
        return self.scope + "_cut"


@dataclass(frozen=True, slots=True)
class OwnerRelationReadCut:
    epoch_id: str
    scope_generations: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class OwnerRelationObservations(Generic[RecordT]):
    records: dict[str, tuple[RecordT, ...]]
    partial: frozenset[str] = field(default_factory=frozenset)
    unavailable: frozenset[str] = field(default_factory=frozenset)
    profile: str = "addressed"
    cut: OwnerRelationReadCut | None = None


class OwnerRelationObservationIndex(Generic[RecordT]):
    def __init__(
        self, *, path: Path, layout: OwnerRelationLayout, lock_path: Callable[[], Path],
        inventory_revision: Callable[[], tuple[int, int] | None],
        iter_authoritative: Callable[[], Iterable[RecordT]],
        get_record: Callable[[str], RecordT],
        scope_of: Callable[[RecordT], str], identity_of: Callable[[RecordT], str],
        error_type: type[OwnerRelationObservationUnavailable] = OwnerRelationObservationUnavailable,
        source_errors: tuple[type[Exception], ...] = (),
        logger: logging.Logger | None = None,
    ):
        self.path = path
        self.layout = layout
        self.lock_path = lock_path
        self.inventory_revision = inventory_revision
        self.iter_authoritative = iter_authoritative
        self.get_record = get_record
        self.scope_of = scope_of
        self.identity_of = identity_of
        self.error_type = error_type
        self.source_errors = (OSError, ValueError, *source_errors)
        self.log = logger or logging.getLogger(__name__)

    def _error(self, suffix: str):
        return self.error_type(self.layout.record + "_observation_" + suffix)

    def _inventory_error(self, suffix: str):
        return self.error_type(self.layout.record + "_inventory_" + suffix)

    def _supports_reference_version(self, version: int) -> bool:
        return version == self.layout.version

    def _initialize_reference_schema(self, con: sqlite3.Connection) -> None:
        """Prepare additional owner references, when the adapter defines them."""

    def _reference_row(self, record: RecordT) -> tuple:
        return self.scope_of(record), self.identity_of(record)

    def _write_reference_rows(self, con: sqlite3.Connection, rows: Sequence[tuple], *, rebuild: bool = False) -> None:
        table = self.layout.ref_table
        if rebuild:
            con.execute(f"DELETE FROM {table}")
        insert = "INSERT" if rebuild else "INSERT OR IGNORE"
        con.executemany(f"{insert} INTO {table} VALUES(?,?)", ((row[0], row[1]) for row in rows))

    @contextmanager
    def _write(self, *, initialize: bool = False) -> Iterator[sqlite3.Connection]:
        names = self.layout
        with closing(sqlite3.connect(self.path, timeout=1.0)) as con:
            con.row_factory = sqlite3.Row
            if initialize:
                con.execute("PRAGMA journal_mode=WAL")
                con.executescript(f"""
                    CREATE TABLE IF NOT EXISTS observation_state(
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                        version INTEGER NOT NULL, ready INTEGER NOT NULL,
                        generation INTEGER NOT NULL, mtime_ns INTEGER, ctime_ns INTEGER,
                        pending_token TEXT, {names.pending_scope} TEXT, epoch_id TEXT
                    );
                    CREATE TABLE IF NOT EXISTS {names.ref_table}(
                        {names.scope_id} TEXT NOT NULL, {names.record_id} TEXT NOT NULL,
                        PRIMARY KEY({names.scope_id}, {names.record_id})
                    );
                    CREATE TABLE IF NOT EXISTS {names.cut_table}(
                        {names.scope_id} TEXT PRIMARY KEY, generation INTEGER NOT NULL
                    );
                """)
                columns = {row[1] for row in con.execute("PRAGMA table_info(observation_state)")}
                for column in (names.pending_scope, "epoch_id"):
                    if column not in columns:
                        con.execute(f"ALTER TABLE observation_state ADD COLUMN {column} TEXT")
                self._initialize_reference_schema(con)
                con.execute("""INSERT OR IGNORE INTO observation_state(singleton,version,ready,generation)
                    VALUES(1,?,0,0)""", (names.version,))
                con.commit()
            con.execute("PRAGMA synchronous=FULL")
            con.execute("BEGIN IMMEDIATE")
            try:
                yield con
                con.commit()
            except BaseException:
                con.rollback()
                raise

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection | None]:
        if not self.path.is_file():
            yield None
            return
        try:
            with closing(sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as con:
                con.row_factory = sqlite3.Row
                con.execute("BEGIN")
                yield con
        except sqlite3.DatabaseError as exc:
            raise self._error("read_failed") from exc

    def _state(self, con: sqlite3.Connection) -> sqlite3.Row:
        row = con.execute("SELECT * FROM observation_state WHERE singleton=1").fetchone()
        if row is None:
            raise self._error("state_missing")
        return row

    def _matches_source(self, state: sqlite3.Row) -> bool:
        return self.inventory_revision() == (state["mtime_ns"], state["ctime_ns"])

    def work_state(self) -> str:
        with self._read() as con:
            if con is None:
                return "unprepared"
            state = self._state(con)
            if state["version"] != self.layout.version or state["ready"] == 0:
                return "unprepared"
            return "ready" if (state["ready"] == 1 and state["epoch_id"] and not state["pending_token"]
                               and self._matches_source(state)) else "repair"

    def diagnostics(self) -> dict:
        """Bounded owner maintenance observation, never preparation."""
        try:
            with self._read() as con:
                if con is None:
                    return {"status": "unprepared", "reason_code": str(self._error("unprepared"))}
                state = self._state(con)
                matches = self._matches_source(state)
                if state["version"] != self.layout.version or state["ready"] == 0:
                    status, reason = "unprepared", self._error("unprepared")
                elif state["pending_token"]:
                    status, reason = "repair", self._error("pending")
                elif state["ready"] != 1 or not state["epoch_id"]:
                    status, reason = "repair", self._error("rebuilding")
                elif not matches:
                    status, reason = "repair", self._inventory_error("changed")
                else:
                    status, reason = "ready", None
                return {"status": status, "reason_code": str(reason) if reason is not None else None,
                        "profile_version": state["version"], "generation": state["generation"],
                        "pending": bool(state["pending_token"]), "source_matches": matches}
        except (OwnerRelationObservationUnavailable, OSError):
            return {"status": "unavailable", "reason_code": str(self._error("read_failed"))}

    @staticmethod
    def _move_marker(previous_scope: str, next_scope: str) -> str:
        return json.dumps([previous_scope, next_scope], ensure_ascii=False, separators=(",", ":"))

    def begin(self, scope_id: str, *, previous_scope: str | None = None) -> str | None:
        """Caller owns the existing native store mutation lock."""
        if not self.path.is_file():
            return None
        names = self.layout
        try:
            with self._write() as con:
                state = self._state(con)
                if not self._supports_reference_version(state["version"]) or state["ready"] != 1:
                    return None
                if not state["epoch_id"] or state["pending_token"] or not self._matches_source(state):
                    # A legacy/external writer's unexplained source change
                    # cannot be certified by applying only this mutation.
                    con.execute("UPDATE observation_state SET ready=-1,generation=generation+1 WHERE singleton=1")
                    return None
                moving = previous_scope is not None and previous_scope != scope_id
                token = uuid.uuid4().hex + (":scope_move" if moving else "")
                marker = self._move_marker(previous_scope, scope_id) if moving else scope_id
                con.execute(f"""UPDATE observation_state SET pending_token=?,{names.pending_scope}=?,
                    generation=generation+1 WHERE singleton=1""", (token, marker))
                affected = (previous_scope, scope_id) if moving else (scope_id,)
                con.executemany(f"""INSERT INTO {names.cut_table}({names.scope_id},generation) VALUES(?,1)
                    ON CONFLICT({names.scope_id}) DO UPDATE SET generation=generation+1""",
                    ((scope,) for scope in affected))
                return token
        except sqlite3.DatabaseError as exc:
            raise self._error("obligation_unavailable") from exc

    def finish(self, token: str | None, record: RecordT, *, previous_scope: str | None = None) -> None:
        if token is None:
            return
        names = self.layout
        try:
            with self._write() as con:
                state = self._state(con)
                ref = self._reference_row(record)
                scope, identity = ref[:2]
                moving = previous_scope is not None and previous_scope != scope
                marker = self._move_marker(previous_scope, scope) if moving else scope
                if (state["pending_token"] != token or state["ready"] != 1
                        or moving != token.endswith(":scope_move")
                        or state[names.pending_scope] != marker):
                    return
                stamp = self.inventory_revision()
                if stamp is None:
                    raise self._inventory_error("unavailable")
                if moving:
                    # Both native scopes were fenced before the single source
                    # effect. A missing old relation is unexplained damage,
                    # not authority to certify one half of the move.
                    removed = con.execute(f"DELETE FROM {names.ref_table} WHERE {names.scope_id}=? AND {names.record_id}=?",
                                          (previous_scope, identity))
                    if removed.rowcount != 1:
                        raise self._error("previous_scope_reference_missing")
                self._write_reference_rows(con, (ref,))
                con.execute(f"""UPDATE observation_state SET mtime_ns=?,ctime_ns=?,pending_token=NULL,{names.pending_scope}=NULL,
                    generation=generation+1 WHERE singleton=1""", stamp)
        except Exception:
            # Source effect is already committed. Retain its pending repair
            # obligation; never report another failed native effect.
            self.log.warning("%s observation remains pending", names.record, exc_info=True)

    def rebuild(self, *, cancelled=lambda: False, only_if_needed: bool = False) -> dict:
        """Explicit/background owner repair, never reached by an ordinary read."""
        names = self.layout
        with mutation_lock(self.lock_path(), timeout_s=30.0):
            if cancelled():
                raise self._error("cancelled")
            if only_if_needed:
                try:
                    if self.work_state() == "ready":
                        return {"status": "ready"}
                except OwnerRelationObservationUnavailable:
                    pass  # resumable incomplete initial schema, never deletion
            with self._write(initialize=True) as con:
                state = self._state(con)
                # An adapter may still serve compatible primary references while preparing a new index.
                if (state["version"] == names.version or state["pending_token"]
                        or self._scope_quality(state, ()) != "ready"):
                    con.execute("UPDATE observation_state SET ready=-1,generation=generation+1 WHERE singleton=1")
            stamp = self.inventory_revision()
            refs = []
            for record in self.iter_authoritative():
                if cancelled():
                    raise self._error("cancelled")
                refs.append(self._reference_row(record))
            if stamp is None or stamp != self.inventory_revision():
                raise self._inventory_error("changed_during_rebuild")
            with self._write() as con:
                if cancelled() or stamp != self.inventory_revision():
                    raise self._inventory_error("changed_during_rebuild")
                self._write_reference_rows(con, refs, rebuild=True)
                con.execute(f"DELETE FROM {names.cut_table}")
                con.executemany(f"INSERT INTO {names.cut_table} VALUES(?,1)",
                                ((identity,) for identity in sorted({ref[0] for ref in refs})))
                con.execute(f"""UPDATE observation_state SET version=?,ready=1,mtime_ns=?,ctime_ns=?,
                    pending_token=NULL,{names.pending_scope}=NULL,epoch_id=?,generation=generation+1
                    WHERE singleton=1""", (names.version, *stamp, uuid.uuid4().hex))
            return {"status": "ready", names.record + "_refs": len(refs)}

    def _requested_cuts(self, con: sqlite3.Connection, requested: Sequence[str]) -> dict[str, int]:
        names = self.layout
        cuts = {}
        for identity in requested:
            row = con.execute(f"SELECT generation FROM {names.cut_table} WHERE {names.scope_id}=?", (identity,)).fetchone()
            cuts[identity] = int(row[0]) if row is not None else 0
        return cuts

    def _scope_quality(self, state: sqlite3.Row, requested: Sequence[str]) -> str:
        names = self.layout
        if not self._supports_reference_version(state["version"]) or state["ready"] != 1 or not state["epoch_id"]:
            return "unavailable"
        if state["pending_token"]:
            marker = state[names.pending_scope]
            if not marker:
                return "unavailable"
            if not isinstance(state["pending_token"], str):
                return "unavailable"
            if state["pending_token"].endswith(":scope_move"):
                try:
                    affected = json.loads(marker)
                    if (not isinstance(affected, list) or len(affected) != 2
                            or any(not isinstance(scope, str) or not scope for scope in affected)
                            or affected[0] == affected[1]):
                        return "unavailable"
                except (ValueError, TypeError):
                    return "unavailable"
            else:
                affected = [marker]
            if any(scope in requested for scope in affected):
                return "unavailable"
            # A known unrelated obligation can explain a moving watermark.
            # Exact source records remain useful observations, not a complete
            # membership/eligibility assertion while that write is pending.
            return "ready" if self._matches_source(state) else "partial"
        return "ready" if self._matches_source(state) else "unavailable"

    def read(
        self, scope_ids: Sequence[str], *, limit_per_scope: int, after_ref: str | None = None,
    ) -> OwnerRelationObservations[RecordT] | None:
        """Hydrate only requested owner refs; do not turn partial into absence."""
        names = self.layout
        requested = tuple(sorted(set(scope_ids)))
        limit = min(1000, max(1, int(limit_per_scope)))
        with self._read() as con:
            if con is None:
                return None
            state = self._state(con)
            if not self._supports_reference_version(state["version"]) or state["ready"] == 0:
                return None
            quality = self._scope_quality(state, requested)
            if quality == "unavailable":
                raise self._error("pending")
            epoch = state["epoch_id"]
            cuts = self._requested_cuts(con, requested)
            refs = {identity: tuple(row[0] for row in con.execute(
                f"SELECT {names.record_id} FROM {names.ref_table} "
                f"WHERE {names.scope_id}=? AND {names.record_id}>? ORDER BY {names.record_id} LIMIT ?",
                (identity, after_ref or "", limit + 1),
            )) for identity in requested}
        records = {}
        partial, unavailable = set(), set()
        for identity, values in refs.items():
            if len(values) > limit:
                partial.add(identity)
            try:
                observed = tuple(self.get_record(ref) for ref in values[:limit])
                if any(self.scope_of(value) != identity or self.identity_of(value) != ref
                       for ref, value in zip(values[:limit], observed)):
                    raise ValueError("owner relation record identity mismatch")
                records[identity] = observed
            except self.source_errors:
                unavailable.add(identity)
        with self._read() as con:
            if con is None:
                raise self._error("changed")
            state = self._state(con)
            final_quality = self._scope_quality(state, requested)
            if (final_quality == "unavailable" or state["epoch_id"] != epoch
                    or self._requested_cuts(con, requested) != cuts):
                raise self._error("changed")
        if quality == "partial" or final_quality == "partial":
            partial.update(requested)
        cut = OwnerRelationReadCut(epoch, tuple(sorted(cuts.items()))) if not partial and not unavailable else None
        return OwnerRelationObservations(records, frozenset(partial), frozenset(unavailable), cut=cut)

    def cut_current(self, cut: OwnerRelationReadCut) -> bool:
        """Only a complete scope cut can qualify later owner observations."""
        requested = tuple(scope for scope, _ in cut.scope_generations)
        with self._read() as con:
            if con is None:
                return False
            state = self._state(con)
            return (state["epoch_id"] == cut.epoch_id and self._scope_quality(state, requested) == "ready"
                    and tuple(sorted(self._requested_cuts(con, requested).items())) == cut.scope_generations)
