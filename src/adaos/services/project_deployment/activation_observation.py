"""Owner-local addressed placement observations, not execution authority.

The ComponentActivation files remain authoritative. The small relation index
is prepared by the owner off the interactive path. Canonical mutations fence
its current read cut before replacing a source record, then commit the ref and
the observed inventory watermark. No activation payload or grant is copied.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import logging
import sqlite3
from typing import Iterator, Sequence, TYPE_CHECKING
import uuid

from adaos.domain.project_deployment import ComponentActivation
from adaos.services.artifact_pipeline.storage import mutation_lock

if TYPE_CHECKING:
    from .store import ProjectDeploymentStore


_LOG = logging.getLogger("adaos.project_deployment.activation_observation")
_VERSION = 2


class ActivationObservationUnavailable(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ActivationObservations:
    records: dict[str, tuple[ComponentActivation, ...]]
    partial: frozenset[str] = field(default_factory=frozenset)
    unavailable: frozenset[str] = field(default_factory=frozenset)
    profile: str = "addressed"


class ActivationObservationIndex:
    def __init__(self, store: ProjectDeploymentStore) -> None:
        self.store = store
        self.path = store.state_dir / "project_deployments" / "activation-observation.sqlite3"

    @contextmanager
    def _write(self, *, initialize: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=1.0)) as con:
            con.row_factory = sqlite3.Row
            if initialize:
                con.execute("PRAGMA journal_mode=WAL")
                con.executescript("""
                    CREATE TABLE IF NOT EXISTS observation_state(
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                        version INTEGER NOT NULL, ready INTEGER NOT NULL,
                        generation INTEGER NOT NULL, mtime_ns INTEGER, ctime_ns INTEGER,
                        pending_token TEXT, pending_deployment_id TEXT, epoch_id TEXT
                    );
                    CREATE TABLE IF NOT EXISTS activation_ref(
                        deployment_id TEXT NOT NULL, activation_id TEXT NOT NULL,
                        PRIMARY KEY(deployment_id, activation_id)
                    );
                    CREATE TABLE IF NOT EXISTS deployment_cut(
                        deployment_id TEXT PRIMARY KEY, generation INTEGER NOT NULL
                    );
                """)
                columns = {row[1] for row in con.execute("PRAGMA table_info(observation_state)")}
                for column in ("pending_deployment_id", "epoch_id"):
                    if column not in columns:
                        con.execute(f"ALTER TABLE observation_state ADD COLUMN {column} TEXT")
                con.execute("""INSERT OR IGNORE INTO observation_state(singleton,version,ready,generation)
                    VALUES(1,?,0,0)""", (_VERSION,))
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
            raise ActivationObservationUnavailable("activation_observation_read_failed") from exc

    @staticmethod
    def _state(con: sqlite3.Connection) -> sqlite3.Row:
        row = con.execute("SELECT * FROM observation_state WHERE singleton=1").fetchone()
        if row is None:
            raise ActivationObservationUnavailable("activation_observation_state_missing")
        return row

    def _matches_source(self, state: sqlite3.Row) -> bool:
        return self.store.activation_inventory_revision() == (state["mtime_ns"], state["ctime_ns"])

    def work_state(self) -> str:
        with self._read() as con:
            if con is None:
                return "unprepared"
            state = self._state(con)
            if state["version"] != _VERSION or state["ready"] == 0:
                return "unprepared"
            return "ready" if (state["ready"] == 1 and state["epoch_id"] and not state["pending_token"]
                               and self._matches_source(state)) else "repair"

    def diagnostics(self) -> dict:
        """Bounded private maintenance observation, never prepares the index."""
        try:
            with self._read() as con:
                if con is None:
                    return {"status": "unprepared", "reason_code": "activation_observation_unprepared"}
                state = self._state(con)
                matches = self._matches_source(state)
                if state["version"] != _VERSION or state["ready"] == 0:
                    status, reason = "unprepared", "activation_observation_unprepared"
                elif state["pending_token"]:
                    status, reason = "repair", "activation_observation_pending"
                elif state["ready"] != 1 or not state["epoch_id"]:
                    status, reason = "repair", "activation_observation_rebuilding"
                elif not matches:
                    status, reason = "repair", "activation_inventory_changed"
                else:
                    status, reason = "ready", None
                return {"status": status, "reason_code": reason, "profile_version": state["version"],
                        "generation": state["generation"], "pending": bool(state["pending_token"]),
                        "source_matches": matches}
        except (ActivationObservationUnavailable, OSError):
            return {"status": "unavailable", "reason_code": "activation_observation_read_failed"}

    def begin(self, deployment_id: str) -> str | None:
        """Caller holds the existing ProjectDeploymentStore mutation lock."""
        if not self.path.is_file():
            return None
        try:
            with self._write() as con:
                state = self._state(con)
                if state["version"] != _VERSION or state["ready"] != 1:
                    return None
                if not state["epoch_id"] or state["pending_token"] or not self._matches_source(state):
                    # Do not certify an old writer's unobserved inventory by
                    # applying only this mutation. Explicit repair is needed.
                    con.execute("UPDATE observation_state SET ready=-1,generation=generation+1 WHERE singleton=1")
                    return None
                token = uuid.uuid4().hex
                con.execute("""UPDATE observation_state SET pending_token=?,pending_deployment_id=?,
                    generation=generation+1 WHERE singleton=1""", (token, deployment_id))
                con.execute("""INSERT INTO deployment_cut(deployment_id,generation) VALUES(?,1)
                    ON CONFLICT(deployment_id) DO UPDATE SET generation=generation+1""", (deployment_id,))
                return token
        except sqlite3.DatabaseError as exc:
            raise ActivationObservationUnavailable("activation_observation_obligation_unavailable") from exc

    def finish(self, token: str | None, activation: ComponentActivation) -> None:
        if token is None:
            return
        try:
            with self._write() as con:
                state = self._state(con)
                if (state["pending_token"] != token or state["ready"] != 1
                        or state["pending_deployment_id"] != activation.deployment_id):
                    return
                stamp = self.store.activation_inventory_revision()
                if stamp is None:
                    raise ActivationObservationUnavailable("activation_inventory_unavailable")
                con.execute("INSERT OR IGNORE INTO activation_ref VALUES(?,?)",
                            (activation.deployment_id, activation.activation_id))
                con.execute("""UPDATE observation_state SET mtime_ns=?,ctime_ns=?,pending_token=NULL,pending_deployment_id=NULL,
                    generation=generation+1 WHERE singleton=1""", stamp)
        except Exception:
            # The source activation is committed. Preserve the pending
            # obligation instead of reporting a second failed deployment.
            _LOG.warning("Activation observation remains pending", exc_info=True)

    def rebuild(self, *, cancelled=lambda: False, only_if_needed: bool = False) -> dict:
        """Explicit/background owner repair, never called by a read."""
        with mutation_lock(self.store.lock_path, timeout_s=30.0):
            if cancelled():
                raise ActivationObservationUnavailable("activation_observation_cancelled")
            if only_if_needed:
                try:
                    if self.work_state() == "ready":
                        return {"status": "ready"}
                except ActivationObservationUnavailable:
                    # An interrupted initial schema can be prepared again;
                    # an actually corrupt DB will still fail without deletion.
                    pass
            with self._write(initialize=True) as con:
                con.execute("UPDATE observation_state SET ready=-1,generation=generation+1 WHERE singleton=1")
            stamp = self.store.activation_inventory_revision()
            refs = []
            for activation in self.store.iter_authoritative_activations():
                if cancelled():
                    raise ActivationObservationUnavailable("activation_observation_cancelled")
                refs.append((activation.deployment_id, activation.activation_id))
            if stamp is None or stamp != self.store.activation_inventory_revision():
                raise ActivationObservationUnavailable("activation_inventory_changed_during_rebuild")
            with self._write() as con:
                if cancelled() or stamp != self.store.activation_inventory_revision():
                    raise ActivationObservationUnavailable("activation_inventory_changed_during_rebuild")
                con.execute("DELETE FROM activation_ref")
                con.executemany("INSERT INTO activation_ref VALUES(?,?)", refs)
                con.execute("DELETE FROM deployment_cut")
                con.executemany("INSERT INTO deployment_cut VALUES(?,1)",
                                ((identity,) for identity in sorted({ref[0] for ref in refs})))
                con.execute("""UPDATE observation_state SET version=?,ready=1,mtime_ns=?,ctime_ns=?,
                    pending_token=NULL,pending_deployment_id=NULL,epoch_id=?,generation=generation+1
                    WHERE singleton=1""", (_VERSION, *stamp, uuid.uuid4().hex))
            return {"status": "ready", "activation_refs": len(refs)}

    def read(self, deployment_ids: Sequence[str], *, limit_per_deployment: int) -> ActivationObservations | None:
        """Address only requested deployment refs, then verify exact sources."""
        from .store import ProjectDeploymentStoreError

        requested = tuple(sorted(set(deployment_ids)))
        def requested_cuts(con):
            cuts = {}
            for identity in requested:
                row = con.execute("SELECT generation FROM deployment_cut WHERE deployment_id=?", (identity,)).fetchone()
                cuts[identity] = int(row[0]) if row is not None else 0
            return cuts

        def scope_quality(state):
            if state["version"] != _VERSION or state["ready"] != 1 or not state["epoch_id"]:
                return "unavailable"
            if state["pending_token"]:
                if not state["pending_deployment_id"] or state["pending_deployment_id"] in requested:
                    return "unavailable"
                # An unrelated known obligation can explain a moving global
                # directory watermark. Exact requested source records remain
                # useful observations, but do NOT certify complete membership
                # while that watermark is unaccounted for. Return partial,
                # never readiness or authority based on this window.
                return "ready" if self._matches_source(state) else "partial"
            return "ready" if self._matches_source(state) else "unavailable"

        with self._read() as con:
            if con is None:
                return None
            state = self._state(con)
            if state["version"] != _VERSION or state["ready"] == 0:
                return None
            quality = scope_quality(state)
            if quality == "unavailable":
                raise ActivationObservationUnavailable("activation_observation_pending")
            epoch = state["epoch_id"]
            cuts = requested_cuts(con)
            refs = {identity: tuple(row[0] for row in con.execute(
                "SELECT activation_id FROM activation_ref WHERE deployment_id=? ORDER BY activation_id LIMIT ?",
                (identity, limit_per_deployment + 1),
            )) for identity in requested}
        records = {}
        partial, unavailable = set(), set()
        for identity, values in refs.items():
            if len(values) > limit_per_deployment:
                partial.add(identity)
            try:
                observed = tuple(self.store.get_activation(ref) for ref in values[:limit_per_deployment])
                if any(value.deployment_id != identity for value in observed):
                    raise ProjectDeploymentStoreError("activation observation identity mismatch")
                records[identity] = observed
            except (OSError, ValueError, ProjectDeploymentStoreError):
                unavailable.add(identity)
        with self._read() as con:
            if con is None:
                raise ActivationObservationUnavailable("activation_observation_changed")
            state = self._state(con)
            final_quality = scope_quality(state)
            if final_quality == "unavailable" or state["epoch_id"] != epoch or requested_cuts(con) != cuts:
                raise ActivationObservationUnavailable("activation_observation_changed")
        if quality == "partial" or final_quality == "partial":
            partial.update(requested)
        return ActivationObservations(records, frozenset(partial), frozenset(unavailable))


def reconcile_activation_observation(owner, *, cancelled=lambda: False) -> dict:
    """Run owner preparation/repair on the existing Core reconciliation rail."""
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized
    from .store import ProjectDeploymentStore

    if cancelled() or not runtime_shared_state_write_authorized():
        return {"status": "deferred"}
    index = ActivationObservationIndex(ProjectDeploymentStore(state_dir=owner.paths.state_dir()))
    try:
        work = index.work_state()
    except ActivationObservationUnavailable:
        work = "repair"
    if work != "ready":
        return index.rebuild(cancelled=cancelled, only_if_needed=True)
    return {"status": "ready"}
