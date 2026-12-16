from __future__ import annotations

from collections import Counter
from typing import Any

from .store import ProjectDeploymentStore


def build_project_deployment_projection(
    store: ProjectDeploymentStore,
    *,
    cursor: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Build a bounded desired/observed operator projection, never raw package data."""

    deployments, next_cursor = store.list_deployments(cursor=cursor, limit=limit)
    deployment_ids = tuple(desired.deployment_id for desired in deployments)
    activation_pages = store.observe_activation_pages(deployment_ids, limit_per_deployment=100)
    operation_pages = store.observe_operation_pages(deployment_ids, limit_per_deployment=100)
    items: list[dict[str, Any]] = []
    for desired in deployments:
        activations = activation_pages.records[desired.deployment_id]
        operations, operation_cursor = operation_pages[desired.deployment_id]
        activation_states = Counter(item.status for item in activations)
        operation_states = Counter(item.state for item in operations)
        latest_operation = max(
            operations,
            key=lambda item: (item.updated_at, item.operation_id),
            default=None,
        )
        items.append(
            {
                "deployment_id": desired.deployment_id,
                "project_ref": desired.project_ref,
                "subnet_id": desired.subnet_id,
                "desired": {
                    "revision": desired.revision,
                    "release_digest": desired.release_digest,
                    "status": desired.status,
                    "components": len(desired.placements),
                },
                "observed": {
                    "activation_total": len(activations),
                    "activation_states": dict(sorted(activation_states.items())),
                    "activation_partial": desired.deployment_id in activation_pages.partial,
                    "operation_total": len(operations),
                    "operation_states": dict(sorted(operation_states.items())),
                    "operation_partial": operation_cursor is not None,
                    "latest_operation": (
                        {
                            "operation_id": latest_operation.operation_id,
                            "kind": latest_operation.kind,
                            "state": latest_operation.state,
                            "uncertain": latest_operation.uncertain,
                            "updated_at": latest_operation.updated_at,
                        }
                        if latest_operation is not None
                        else None
                    ),
                },
            }
        )
    return {
        "schema": "adaos.project.deployment_projection.v1",
        "items": items,
        "next_cursor": next_cursor,
        "partial": next_cursor is not None,
    }


__all__ = ["build_project_deployment_projection"]
