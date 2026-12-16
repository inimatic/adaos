"""Addressed operation membership over the native deployment journal."""
from __future__ import annotations

from typing import TYPE_CHECKING

from adaos.domain.project_deployment import DeploymentOperation
from adaos.services.registry.owner_relation_observation import (
    OwnerRelationLayout,
    OwnerRelationObservationIndex,
    OwnerRelationObservationUnavailable,
)

if TYPE_CHECKING:
    from .store import ProjectDeploymentStore


class OperationObservationIndex(OwnerRelationObservationIndex[DeploymentOperation]):
    def __init__(self, store: ProjectDeploymentStore) -> None:
        from .store import ProjectDeploymentStoreError

        super().__init__(
            path=store.state_dir / "project_deployments" / "operation-observation.sqlite3",
            layout=OwnerRelationLayout("deployment", "operation", 1),
            lock_path=lambda: store.lock_path,
            inventory_revision=store.operation_inventory_revision,
            iter_authoritative=store._iter_current_operations,
            get_record=store.get_operation,
            scope_of=lambda record: record.deployment_id,
            identity_of=lambda record: record.operation_id,
            source_errors=(ProjectDeploymentStoreError,),
        )


def reconcile_operation_observation(owner, *, cancelled=lambda: False) -> dict:
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized
    from .store import ProjectDeploymentStore

    if cancelled() or not runtime_shared_state_write_authorized():
        return {"status": "deferred"}
    index = OperationObservationIndex(ProjectDeploymentStore(state_dir=owner.paths.state_dir()))
    try:
        if index.work_state() == "ready":
            return {"status": "ready"}
    except OwnerRelationObservationUnavailable:
        pass
    return index.rebuild(cancelled=cancelled, only_if_needed=True)
