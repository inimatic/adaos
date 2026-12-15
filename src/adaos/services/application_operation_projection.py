"""Pure Application journal projection, shared by Core and the storage owner.

Do not import Application services, runtime bootstrap, transports or execution
components here. The owner must be able to project a retained page in isolation.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adaos.services.operation_registry import _DIGEST, _STAGES, _identifier


APPLICATION_DASHBOARD_CHANGED_TOPIC = "core.application.dashboard.changed"
DASHBOARD_OPERATION_KINDS = frozenset({"install", "update", "remove"})


def automatic_update_blockers(plan: Mapping[str, Any]) -> list[str]:
    """Return reasons that require a human-reviewed update instead."""
    blockers: list[str] = []
    conflicts = plan.get("conflicts")
    if isinstance(conflicts, list) and conflicts:
        blockers.append("component_conflicts")
    permission_review = plan.get("permission_review")
    if not isinstance(permission_review, Mapping):
        blockers.append("permission_review_unavailable")
    elif bool(permission_review.get("approval_required")):
        blockers.append("permission_approval_required")
    compatibility = plan.get("compatibility")
    if not isinstance(compatibility, Mapping):
        blockers.append("compatibility_unavailable")
    else:
        migration = compatibility.get("migration")
        if not isinstance(migration, Mapping):
            blockers.append("migration_assessment_unavailable")
        elif bool(migration.get("required")):
            blockers.append("migration_required")
    return list(dict.fromkeys(blockers))


_TASK_STATUS = {
    "planned": "input_required", "applying": "running", "reconciling": "running",
    "succeeded": "completed", "failed": "failed", "cancelled": "cancelled",
}


def operation_task_status(operation: Mapping[str, Any]) -> str:
    """The task state, independent of UI explanations and service availability."""
    receipt = (operation.get("result") or {}).get("execution") or {}
    status = operation.get("status")
    execution = operation.get("execution_status") or receipt.get("status")
    if execution == "blocked":
        task = "failed"
    elif execution in {"queued", "retrying"}:
        task = "queued"
    else:
        task = _TASK_STATUS.get(status, "unknown")
    if task == "input_required" or (status == "cancelled" and execution == "cancelled"):
        return task
    failure = operation.get("execution_failure") or receipt.get("failure") or {}
    code = failure.get("code")
    if code in {"WorkspaceSlotPackageConflict", "SharedSkillConflict"} or (
            code == "StableDataDiverged" and failure.get("stage") != "preflight"):
        return "failed"
    return task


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
        status = operation_task_status(operation)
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
