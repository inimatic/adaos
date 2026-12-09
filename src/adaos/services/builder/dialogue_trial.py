"""Observe the Application operation that owns this exact conversational Trial."""

from adaos.services.applications.development import ApplicationDevelopmentCoordinator
from adaos.services.applications.read_cache import stat_bound_projection
from adaos.services.applications.source_trial_review import completed_checkpoint, workflow_checkpoint


def _operation_facts(operation):
    basis = workflow_checkpoint(operation.get("intent") or {})
    if not basis:
        return {}
    result = operation.get("result") or {}
    error = result.get("error") or {}
    error = error if isinstance(error, dict) else {}
    review = error.get("review") or {}
    completed = completed_checkpoint(operation)
    facts = {"operation_id": operation["operation_id"], "actor_ref": operation.get("actor_ref"),
             "application_id": operation["application_id"], "subnet_ref": operation["subnet_ref"],
             "change_ref": "change:" + basis["change_set_id"], "component_ref": f"{basis['source_kind']}:{basis['source_name']}",
             "checkpoint": basis["source_revision"],
             "task_id": (operation["intent"].get("verification_evidence") or {}).get("task_id"),
             "status": "unverified_result" if operation["status"] == "succeeded" and not completed else operation["status"],
             "stage": "completed" if completed else operation.get("stage"),
             "version": completed.get("version") or review.get("version"),
             "candidate_id": (completed.get("candidate_ref") or {}).get("candidate_id") or review.get("candidate_id"),
             "release_digest": ((completed.get("candidate_ref") or {}).get("release_digest") or review.get("release_digest")
                                or (operation.get("source_trial_review") or {}).get("reviewed_release_digest")),
             "package_digest": review.get("package_digest"), "ticket_id": result.get("development_ticket_id"),
             "error_code": error.get("code"),
             "permission_review": (result.get("recovery") or {}).get("action") == "review_trial_permissions",
             "permission_decision": (operation.get("source_trial_permission") or {}).get("approved"),
             "permissions": list(error.get("requirements") or ())[:32]}
    if completed:
        facts["webspace_id"] = completed["activation_target"]["webspace_id"]
    return facts


def observe(plans, app, project_ref, change_ref, run):
    """Do not let an older conversation receipt replace the current domain record."""
    from adaos.sdk import access
    from adaos.services.agent_context import get_ctx
    from adaos.services.trial_permission_actions import active_request, owner_ref

    if not getattr(plans, "state_dir", None) or not change_ref or not (run.get("run_id") or run.get("checkpoint")):
        return None
    caller = access.caller() or {}
    publisher = getattr(app, "publisher_ref", "")
    if caller.get("kind") != "user" or not caller.get("id") or not publisher.startswith("subnet:"):
        return None
    actor = "user:" + caller["id"]
    ctx = get_ctx()
    if actor != owner_ref(getattr(ctx, "authority_context", None) or ctx):
        return None
    coordinator = ApplicationDevelopmentCoordinator(plans.state_dir)
    # Reuse stat-bound summaries; unrelated application and release journals
    # do not enter the selected project's model context.
    candidates = sorted((item for item in coordinator.summaries()
                         if item["action"] == "create_trial" and item["application_id"] == app.application_id
                         and item["subnet_ref"] == publisher),
                        key=lambda item: (item["created_at"], item["operation_id"]), reverse=True)
    for item in candidates:
        path = coordinator._path(item["operation_id"])
        facts = stat_bound_projection(path, coordinator.root_path / "dialogue-trial-cache-v2" / path.name,
                                      lambda: _operation_facts(coordinator.get(item["operation_id"])))
        if (not facts or facts["actor_ref"] != actor or facts["component_ref"] != project_ref
                or facts["change_ref"] != change_ref
                or run.get("checkpoint") and facts["checkpoint"] != run["checkpoint"]
                or run.get("run_id") and facts["task_id"] != run["run_id"]):
            continue
        result = {key: facts[key] for key in ("operation_id", "status", "stage", "version", "candidate_id",
                  "release_digest", "ticket_id", "error_code", "permission_decision", "webspace_id")
                  if facts.get(key) is not None}
        if facts["permission_review"]:
            # The stored failure proves which gate was reached. The current
            # ticket proves whether a decision is actually still requested.
            result["status"] = "awaiting_permission_projection"
            ticket = plans.tickets.get_ticket(facts["ticket_id"]) if facts.get("ticket_id") else None
            request = active_request(ticket) if ticket else None
            if (request and request["task_id"] == facts["operation_id"]
                    and request["package_digest"] == facts["package_digest"]
                    and sorted(request["permissions"]) == sorted(facts["permissions"])):
                result.update(status="awaiting_permission", pending_action_id=request["action_id"],
                              webspace_id=request["webspace_id"], permissions=facts["permissions"])
        return result
    return None
