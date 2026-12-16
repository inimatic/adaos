"""Addressed desired deployment catalog over the current native records."""
from __future__ import annotations

from typing import TYPE_CHECKING

from adaos.domain.project_deployment import ProjectDeployment
from adaos.services.registry.owner_relation_observation import (
    OwnerRelationLayout,
    OwnerRelationObservationIndex,
    OwnerRelationObservationUnavailable,
)

if TYPE_CHECKING:
    from .store import ProjectDeploymentStore


DEPLOYMENT_CATALOG = "current"


class DeploymentCatalogObservationIndex(OwnerRelationObservationIndex[ProjectDeployment]):
    def __init__(self, store: ProjectDeploymentStore) -> None:
        from .store import ProjectDeploymentStoreError

        super().__init__(
            path=store.state_dir / "project_deployments" / "catalog-observation.sqlite3",
            layout=OwnerRelationLayout("catalog", "deployment", 1),
            lock_path=lambda: store.lock_path,
            inventory_revision=store.deployment_catalog_inventory_revision,
            iter_authoritative=store._iter_current_deployments,
            get_record=store.get_deployment,
            scope_of=lambda _record: DEPLOYMENT_CATALOG,
            identity_of=lambda record: record.deployment_id,
            source_errors=(ProjectDeploymentStoreError,),
        )


def reconcile_deployment_catalog_observation(owner, *, cancelled=lambda: False) -> dict:
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized
    from .store import ProjectDeploymentStore

    if cancelled() or not runtime_shared_state_write_authorized():
        return {"status": "deferred"}
    index = DeploymentCatalogObservationIndex(ProjectDeploymentStore(state_dir=owner.paths.state_dir()))
    try:
        if index.work_state() == "ready":
            return {"status": "ready"}
    except OwnerRelationObservationUnavailable:
        pass
    return index.rebuild(cancelled=cancelled, only_if_needed=True)
