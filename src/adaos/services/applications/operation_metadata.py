"""Project both Application journals onto the same cross-node identity."""
from __future__ import annotations

from adaos.services.operation_registry import _DIGEST, _STAGES, _identifier
from .auto_update import automatic_update_blockers
from .transition_observation import operation_task


def application_metadata(operation, node_id, subnet_id):
    if operation.get("subnet_ref") not in {subnet_id, "subnet:" + subnet_id}:
        return None
    if operation.get("schema") == "adaos.core.operation_progress.v1" and operation.get("kind") == "automatic_update_run":
        return {"node_id": node_id, "operation_id": operation["operation_id"], "kind": operation["kind"],
                "status": operation["status"], "revision": operation["revision"], "webspace_id": operation["webspace_id"],
                "started_at": operation["created_at"], "updated_at": operation["updated_at"]}
    plan = operation.get("plan") or {}
    intent = operation.get("intent") or {}
    result = operation.get("result") or {}
    stage = None
    if operation.get("schema") == "adaos.application.development_operation.v1":
        kind = {"publish_prerelease": "publish_beta", "publish_to_registry": "publish_stable"}.get(operation.get("action"))
        if operation.get("action") == "create_trial" and (operation.get("source_checkpoint") or intent.get("source_checkpoint")):
            kind = "workflow"
        if not kind:
            return None
        status = {"planned": "queued", "applying": "running", "succeeded": "completed",
                  "failed": "failed", "cancelled": "cancelled"}.get(operation.get("status"), "unknown")
        stage = operation.get("stage")
        if result.get("status") in {"qualification_required", "input_required"}:
            status = "input_required"
        if kind == "workflow":
            if stage == "awaiting_permission" or status == "input_required":
                status, stage = "input_required", "waiting"
            elif stage == "permission_denied":
                status, stage = "cancelled", "blocked"
            elif status == "completed":
                stage = "completed"
            elif status == "running" and stage in {None, "queued"}:
                stage = "applying"
    else:
        kind = operation.get("kind")
        if plan.get("action") == "promote_stable":
            kind = "accept_stable"
        elif kind not in {"install", "update"}:
            return None
        status = operation_task(operation)["status"]
        if operation.get("actor_ref") == "service:application-auto-update" and kind in {"install", "update"}:
            kind = "automatic_update"
            if operation["status"] == "planned" and not automatic_update_blockers(plan):
                status = "queued"
        elif operation["status"] == "planned" and not (result.get("confirmation") or {}).get("confirmed"):
            return None
        execution = result.get("execution") or {}
        stage = execution.get("stage") or execution.get("status")
        if operation["status"] == "reconciling":
            status = "reconciling"
    row = {"node_id": node_id, "operation_id": operation["operation_id"], "application_id": operation["application_id"],
           "kind": kind, "revision": operation["revision"], "status": status,
           "started_at": operation["created_at"], "updated_at": operation["updated_at"]}
    if stage in _STAGES:
        row["stage"] = stage
    for key, value in (("webspace_id", plan.get("webspace_id") or intent.get("source_webspace_id")),
                       ("version", plan.get("target_version") or intent.get("version") or result.get("version")
                        or (result.get("release") or {}).get("version") or (result.get("candidate") or {}).get("version"))):
        if _identifier(value):
            row[key] = value
    digest = (plan.get("release_digest") or intent.get("release_digest") or result.get("release_digest")
              or (result.get("release") or {}).get("release_digest") or (result.get("candidate") or {}).get("release_digest"))
    if isinstance(digest, str) and _DIGEST.fullmatch(digest):
        row["release_digest"] = digest
    return row
