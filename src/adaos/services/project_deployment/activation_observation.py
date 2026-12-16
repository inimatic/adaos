"""Addressed ComponentActivation observations over the existing deployment owner.

The shared relation-observation kernel retains the original on-disk layout,
native mutation obligation, source watermark and per-deployment cut.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import sqlite3
from typing import Collection, Mapping, Sequence, TYPE_CHECKING

from adaos.domain.project_deployment import ComponentActivation
from adaos.services.registry.owner_relation_observation import (
    OwnerRelationLayout, OwnerRelationObservationIndex, OwnerRelationObservationUnavailable,
    OwnerRelationReadCut,
)

if TYPE_CHECKING:
    from .store import ProjectDeploymentStore


_LOG = logging.getLogger("adaos.project_deployment.activation_observation")
_VERSION = 3
_REMOVED_STATUSES = frozenset({"removed", "inactive"})


class ActivationObservationUnavailable(OwnerRelationObservationUnavailable):
    pass


@dataclass(frozen=True, slots=True)
class ActivationObservations:
    records: dict[str, tuple[ComponentActivation, ...]]
    partial: frozenset[str] = field(default_factory=frozenset)
    unavailable: frozenset[str] = field(default_factory=frozenset)
    profile: str = "addressed"
    cut: OwnerRelationReadCut | None = None


class ActivationObservationIndex(OwnerRelationObservationIndex[ComponentActivation]):
    def __init__(self, store: ProjectDeploymentStore) -> None:
        from .store import ProjectDeploymentStoreError

        self.store = store
        super().__init__(
            path=store.state_dir / "project_deployments" / "activation-observation.sqlite3",
            layout=OwnerRelationLayout("deployment", "activation", _VERSION),
            lock_path=lambda: store.lock_path,
            inventory_revision=lambda: store.activation_inventory_revision(),
            iter_authoritative=lambda: store.iter_authoritative_activations(),
            get_record=lambda ref: store.get_activation(ref),
            scope_of=lambda record: record.deployment_id,
            identity_of=lambda record: record.activation_id,
            error_type=ActivationObservationUnavailable,
            source_errors=(ProjectDeploymentStoreError,),
            logger=_LOG,
        )

    def read(
        self, deployment_ids: Sequence[str], *, limit_per_deployment: int, after_ref: str | None = None,
    ) -> ActivationObservations | None:
        observed = super().read(deployment_ids, limit_per_scope=limit_per_deployment, after_ref=after_ref)
        if observed is None:
            return None
        return ActivationObservations(observed.records, observed.partial, observed.unavailable, observed.profile, observed.cut)

    def _initialize_reference_schema(self, con: sqlite3.Connection) -> None:
        con.execute("""CREATE TABLE IF NOT EXISTS activation_removal_ref(
            deployment_id TEXT NOT NULL, activation_id TEXT NOT NULL,
            component_ref TEXT NOT NULL, package_digest TEXT NOT NULL,
            PRIMARY KEY(deployment_id, activation_id)
        )""")
        con.execute("""CREATE INDEX IF NOT EXISTS activation_removal_package
            ON activation_removal_ref(component_ref, package_digest, deployment_id, activation_id)""")

    def _supports_reference_version(self, version: int) -> bool:
        # Version 2 has the same primary deployment references and cut.
        return version == 2 or super()._supports_reference_version(version)

    def _reference_row(self, record: ComponentActivation) -> tuple:
        return (*super()._reference_row(record), record.component_ref, record.package_digest,
                record.status not in _REMOVED_STATUSES)

    def _write_reference_rows(self, con: sqlite3.Connection, rows: Sequence[tuple], *, rebuild: bool = False) -> None:
        super()._write_reference_rows(con, rows, rebuild=rebuild)
        if rebuild:
            con.execute("DELETE FROM activation_removal_ref")
        else:
            if self._state(con)["version"] != self.layout.version:
                return
            con.executemany(
                "DELETE FROM activation_removal_ref WHERE deployment_id=? AND activation_id=?",
                (row[:2] for row in rows if not row[4]),
            )
        con.executemany(
            "INSERT OR IGNORE INTO activation_removal_ref VALUES(?,?,?,?)",
            (row[:4] for row in rows if row[4]),
        )

    def _removal_cut(self, con: sqlite3.Connection) -> tuple[str, int] | None:
        state = self._state(con)
        if state["version"] != self.layout.version or state["ready"] == 0:
            return None
        # A pending activation in any deployment can add an exact package match.
        if state["pending_token"] or self._scope_quality(state, ()) != "ready":
            raise self._error("pending")
        return state["epoch_id"], state["generation"]

    def read_removal_candidates(
        self, deployment_id: str, *, retained_components: Collection[str],
        removable_packages: Mapping[str, str], limit: int,
    ) -> tuple[ComponentActivation, ...] | None:
        """Resolve one reviewed deployment and its exact cross-deployment package matches."""
        with self._read() as con:
            if con is None or (cut := self._removal_cut(con)) is None:
                return None
            refs = con.execute(
                """SELECT deployment_id, activation_id, component_ref, package_digest
                   FROM activation_removal_ref WHERE deployment_id=?
                     AND component_ref NOT IN (SELECT value FROM json_each(?)) LIMIT ?""",
                (deployment_id, json.dumps(sorted(retained_components)), limit),
            ).fetchall()
            refs.extend(con.execute(
                """SELECT candidate.deployment_id, candidate.activation_id, candidate.component_ref, candidate.package_digest
                   FROM json_each(?) AS package CROSS JOIN activation_removal_ref AS candidate
                   WHERE candidate.component_ref=package.key AND candidate.package_digest=package.value
                     AND candidate.deployment_id<>? LIMIT ?""",
                (json.dumps(dict(removable_packages)), deployment_id, limit - len(refs)),
            ))
        try:
            records = tuple(self.get_record(ref["activation_id"]) for ref in refs)
            for record, ref in zip(records, refs):
                if self._reference_row(record) != (*ref, True):
                    raise ValueError("activation removal reference changed")
        except self.source_errors as exc:
            raise self._error("changed") from exc
        with self._read() as con:
            if con is None or self._removal_cut(con) != cut:
                raise self._error("changed")
        return records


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
