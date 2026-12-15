"""Addressed ComponentActivation observations over the existing deployment owner.

The shared relation-observation kernel retains the original on-disk layout,
native mutation obligation, source watermark and per-deployment cut.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
from typing import Sequence, TYPE_CHECKING

from adaos.domain.project_deployment import ComponentActivation
from adaos.services.registry.owner_relation_observation import (
    OwnerRelationLayout, OwnerRelationObservationIndex, OwnerRelationObservationUnavailable,
    OwnerRelationReadCut,
)

if TYPE_CHECKING:
    from .store import ProjectDeploymentStore


_LOG = logging.getLogger("adaos.project_deployment.activation_observation")
_VERSION = 2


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
