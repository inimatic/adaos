"""Project permission and result reviews from an exact, frozen Project Trial."""
from __future__ import annotations

import logging
from collections.abc import Mapping

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.development_tickets import DevelopmentTicketService


def workflow_checkpoint(intent: Mapping) -> dict:
    """The admitted Automation Change, not the later mutable authoring head."""
    basis = intent.get("workflow_basis") or {}
    if not isinstance(basis, Mapping):
        return {}
    change, delivery = basis.get("change") or {}, basis.get("delivery") or {}
    if not isinstance(change, Mapping) or not isinstance(delivery, Mapping):
        return {}
    change_id = change.get("change_id") or change.get("change_set_id")
    source_ref = delivery.get("checkpoint_ref") or ""
    if not isinstance(source_ref, str):
        return {}
    kind, _, name = source_ref.partition(":")
    revision, checkpoint_id = delivery.get("source_revision"), delivery.get("checkpoint_change_id")
    if (not all(isinstance(value, str) and value for value in (change_id, revision, checkpoint_id))
            or change.get("change_set_id") not in {None, change_id}
            or kind not in {"scenario", "skill"} or not name
            or delivery.get("status") not in {"checkpoint", "activating"}):
        return {}
    change_ids = list(dict.fromkeys(str(item).strip() for item in
                                   [*(change.get("member_change_ids") or []), checkpoint_id] if str(item).strip()))
    return {"change_set_id": change_id, "source_kind": kind, "source_name": name,
            "source_revision": revision, "change_ids": change_ids}


def completed_checkpoint(operation: Mapping) -> dict:
    """Keep only the review identity from the admitted operation and its verified receipts."""
    intent, result = operation.get("intent") or {}, operation.get("result") or {}
    checkpoint = intent.get("source_checkpoint")
    if (operation.get("action") != "create_trial" or operation.get("status") != "succeeded"
            or result.get("ok") is not True):
        return {}
    custody, candidate = result.get("source_checkpoint") or {}, result.get("candidate") or {}
    workflow_origin = {}
    if isinstance(checkpoint, Mapping):
        if checkpoint != result.get("source_checkpoint_identity"):
            return {}
        placement = result.get("placement") or {}
        change = checkpoint.get("change_id")
        if (checkpoint.get("operation_id") != custody.get("operation_id") or change != custody.get("change_id")
                or custody.get("snapshot_digest") != checkpoint.get("source_snapshot_digest")):
            return {}
        canonical_change = change
    else:
        # The conversational Application operation also captures and validates
        # one whole Project. Its Forge change is derived from the frozen
        # Automation basis, not the human-facing Change identifier.
        workflow_origin = workflow_checkpoint(intent)
        if not workflow_origin:
            return {}
        canonical_change = workflow_origin["change_set_id"]
        expected_basis = {"project_id": custody.get("project_id"), **{
            key: workflow_origin[key] for key in ("source_kind", "source_name", "source_revision", "change_ids")}}
        change = "trial-" + canonical_payload_digest({"project_id": expected_basis["project_id"],
            "change_ids": expected_basis["change_ids"]}).split(":")[1][:48]
        workflow = result.get("workflow") or {}
        delivered = workflow.get("delivery") or {}
        observed_change = workflow.get("change") or workflow.get("change_set") or {}
        evidence = candidate.get("validation_evidence") or []
        # The finalized Candidate must retain that immutable source custody.
        # The environment may be revalidated later, so compare source identity
        # rather than requiring reuse of its first validation receipt.
        custody_proven = any(isinstance(item, Mapping) and all(
            (item.get("source_custody") or {}).get(key) == custody.get(key) and custody.get(key)
            for key in ("operation_id", "snapshot_digest", "commit")) for item in evidence)
        if (result.get("automation_source_basis") != expected_basis or custody.get("change_id") != change
                or not custody_proven or delivered.get("status") != "trial"
                or (observed_change.get("change_id") or observed_change.get("change_set_id")) != canonical_change
                or any(not candidate.get(key) or delivered.get(key) != candidate[key]
                       for key in ("candidate_id", "release_digest", "package_digest"))):
            return {}
        placement = result
    selection, activation = placement.get("runtime_selection") or {}, placement.get("trial_activation") or {}
    ref, target = activation.get("candidate_ref") or {}, activation.get("target") or {}
    digest, snapshot = candidate.get("release_digest"), custody.get("snapshot_digest")
    commit, subnet = custody.get("commit"), custody.get("subnet_id")
    release = result.get("release") or {}
    if (not change or not snapshot or not commit or not subnet or not custody.get("project_id")
            or custody.get("state") != "remote_confirmed"
            or operation.get("subnet_ref") != "subnet:" + subnet
            or commit != (candidate.get("source_ref") or {}).get("revision")):
        return {}
    if (not digest or not candidate.get("version") or candidate.get("project_id") != custody.get("project_id")
            or release.get("release_digest") != digest or release.get("project_id") != custody.get("project_id")
            or release.get("version") != candidate["version"]
            or candidate.get("change_ids") != [change] or not (result.get("source_validation") or {}).get("receipt_digest")):
        return {}
    if (placement.get("ok") is not True or selection.get("source") != "local_trial"
            or selection.get("application_id") != operation["application_id"] or selection.get("release_digest") != digest
            or activation.get("audience") != "owner" or activation.get("status") != "active"
            or not target.get("webspace_id") or selection.get("webspace_id") != target["webspace_id"]
            or not target.get("scenario_id") or target.get("space_kind") != "workspace"
            or target.get("subnet_id") not in {None, "", subnet}
            or any(not ref.get(k) or ref[k] != candidate.get(k) for k in ("candidate_id", "release_digest", "package_digest"))):
        return {}
    # A queued iteration can target an owned component of the whole Project, including its primary scenario.
    members = (release.get("composition_lock") or {}).get("members") or []
    targets = [row["ref"] for row in members if isinstance(row, Mapping) and row.get("ref") and row.get("lifecycle") == "bound"]
    facts = {"source_operation_id": operation["operation_id"], "application_id": operation["application_id"],
            "rework_targets": ["project:" + candidate["project_id"], *targets], "subnet_id": subnet, "candidate_ref": ref,
            "activation_target": target, "change_set_id": canonical_change, "commit_hash": commit,
            "version": candidate["version"], "started_at": operation["created_at"]}
    if workflow_origin:
        facts["workflow_component"] = [workflow_origin["source_kind"], workflow_origin["source_name"]]
        # Show the completed Change's own issue titles when there is no separate
        # authored release note. Never include raw prompts or session history.
        issues = (intent["workflow_basis"].get("change") or {}).get("issues") or []
        facts["changes"] = list(dict.fromkeys(str(item["title"])[:450] for item in issues
            if isinstance(item, Mapping) and item.get("status") == "resolved" and item.get("title")))[:12]
        facts["ticket_ids"] = list(dict.fromkeys(str(item["issue_id"]) for item in issues
            if isinstance(item, Mapping) and str(item.get("issue_id", "")).startswith("dticket.")))[:50]
    return facts


def prepare_ticket(state_dir, operation: Mapping, rejection: dict) -> None:
    from .development import is_checkpoint_trial

    error = rejection["error"]
    review = error.get("review")
    intent = operation["intent"]
    if not (is_checkpoint_trial(operation["action"], intent) and review):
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
