"""Use the owner's existing Trial permission action for a frozen Project source."""
from __future__ import annotations

import logging
from collections.abc import Mapping

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.development_tickets import DevelopmentTicketService


def prepare_ticket(state_dir, operation: Mapping, rejection: dict) -> None:
    error = rejection["error"]
    review = error.get("review")
    intent = operation["intent"]
    if not (operation["action"] == "create_trial" and intent.get("source_checkpoint") and review):
        return
    task = operation["operation_id"]
    kind, component, package = review["component_type"], review["component_id"], review["package_digest"]
    project = {"project_ref": "project:" + review["project_id"], "version": review["version"],
               "component_ref": f"{kind}:{component}", "package_digest": package, "task_id": task}
    scope_digest = canonical_payload_digest({"release": review["release_digest"], "permissions": sorted(error["requirements"])})
    tickets = DevelopmentTicketService(state_dir=state_dir)
    ticket = tickets.report_publication_gate_failure(
        component_type=kind, component_id=component, gate="trial_permission", error=error["message"],
        actor=operation["actor_ref"], candidate_id=review["candidate_id"], task_id=task,
        webspace_id=intent["source_webspace_id"], dedup_namespace=f"source-trial:{task}:{scope_digest}",
        autonomous_repair_eligible=False, design_time_fixable=False, run_policy="await_user_permission_decision",
        metadata={"requires_user_decision": True, "requires_user_action": True, "decision_kind": "trial_permission",
                  "declared_permissions": error["requirements"], "notify_trial_owner": True, "trial_project": project,
                  "package_version": review["package_version"], "package_digest": package,
                  "source_trial_operation_id": task},
    )["ticket"]
    rejection.update(status="blocked", development_ticket_id=ticket["ticket_id"],
                     recovery={"action": "review_trial_permissions", "requires_user_review": True,
                               "ticket_id": ticket["ticket_id"]})


def deliver_request(state_dir, result: Mapping) -> None:
    recovery = result.get("recovery") or {}
    if recovery.get("action") == "review_trial_permissions":
        # The operation and ticket are already durable. The personal PA owner
        # also restores its projection after a Hub restart.
        try:
            DevelopmentTicketService(state_dir=state_dir).reconcile_publication_permission_projection(recovery["ticket_id"])
        except (KeyError, OSError, RuntimeError, ValueError) as exc:
            logging.getLogger(__name__).warning("Trial permission projection pending ticket=%s error_class=%s",
                                                recovery["ticket_id"], type(exc).__name__)
