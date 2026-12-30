"""Reconcile a Builder Change from Core's exact completed Stable acceptance."""
from __future__ import annotations

from adaos.domain.artifact_release import WorkspaceLock, canonical_payload_digest
from adaos.services.applications.promotion_reconciliation import completed_promotion
from adaos.services.applications.store import ApplicationStore
from adaos.services.artifact_pipeline.candidates import CandidateStore
from adaos.services.artifact_pipeline.publication import workspace_apply_evidence

from .release_evidence import applied_release_record


def reconcile_stable_acceptance(
    workflow, store: ApplicationStore, application_id: str, *, target: tuple[str, str] | None = None,
) -> bool:
    """Advance the matching authoring head without replaying deployment effects."""
    try:
        installation = store.get_installation(application_id)
        digest = installation.installed_release_digest
        if installation.status != "active" or not digest:
            return False
        if (store.get_channels(application_id).get("channels") or {}).get("stable") != digest:
            return False
        selected = store.read_application_runtime_channel(application_id).selected_edition
        if (selected is None or (selected.source, selected.runtime_root_ref, selected.release_digest)
                != ("stable_installation", "workspace", digest)):
            return False
        operations = store.list_operations(
            application_id, statuses={"succeeded"}, actions={"promote_stable"},
            release_digest=digest, latest_only=True,
        )
        if not operations:
            return False
        operation = operations[0]
        app = store.get_application(application_id)
        envelope = store.get_release(application_id, digest)
    except FileNotFoundError:
        return False

    plan = operation.plan
    execution = operation.result.get("execution") or {}
    confirmation = {"confirmed": True, "plan_digest": operation.plan_digest,
                    "actor_ref": operation.actor_ref, "subnet_ref": operation.subnet_ref}
    if (operation.subnet_ref != app.publisher_ref or not operation.actor_ref.startswith("user:")
            or execution.get("status") != "completed" or execution.get("effects_started") is not True
            or (plan.get("action"), operation.application_id, plan.get("release_digest"))
            != ("promote_stable", application_id, digest)
            or canonical_payload_digest(plan) != operation.plan_digest
            or operation.result.get("confirmation") != confirmation):
        return False
    release = envelope.project_release
    lock = release.composition_lock
    primary = next((member.ref for member in lock.members if member.role == "primary"), "") if lock else ""
    kind, _, identity = primary.partition(":")
    if kind not in {"scenario", "skill"} or not identity:
        return False
    if target is not None and target not in {(kind, identity), ("project", app.legacy_project_id)}:
        return False
    kind, identity = target or (kind, identity)
    current = workflow.describe(kind, identity, include_inspection=False)
    delivery = current.get("delivery") or {}
    candidate_id, package_digest = plan.get("candidate_id"), plan.get("package_digest")
    if (current.get("archived") or delivery.get("status") not in {"trial", "accepted", "publication_waiting", "unknown"}
            or (delivery.get("candidate_id"), delivery.get("release_digest"), delivery.get("package_digest"))
            != (candidate_id, digest, package_digest)):
        return False

    if not candidate_id or envelope.accepted_candidate_id != candidate_id:
        return False
    candidates = CandidateStore(store.state_dir / "artifact_pipeline/candidates")
    try:
        candidate = candidates.load(candidate_id)
    except FileNotFoundError:
        return False
    if (candidate.status, candidate.project_id, candidate.release_digest, candidate.package_digest) != (
        "accepted", app.legacy_project_id, digest, package_digest,
    ):
        return False
    promotion = completed_promotion(store.state_dir, candidate)
    if promotion is None:
        return False

    receipt = promotion["receipts"]["workspace_activated"]
    evidence = (operation.result.get("publication") or {}).get("apply_evidence")
    if not evidence:
        # A recovered operation may retain the artifact receipts without the response.
        permission = {"approved": True, "actor": operation.actor_ref, "actor_type": "user",
                      "approval_id": f"candidate:{candidate_id}:publication"}
        evidence = workspace_apply_evidence(candidate, WorkspaceLock.from_mapping(receipt["workspace_lock"]),
                                            receipt["operation_id"], receipt, permission)
    activation = evidence.get("activation") or {}
    if (activation.get("operation_id"), activation.get("workspace_lock_digest")) != (
            receipt.get("operation_id"), receipt.get("lock_digest")):
        return False
    # Validate the complete receipt before recording any authoring transitions.
    applied_release_record(project_id=app.legacy_project_id, candidate_id=candidate_id, version=release.version,
        release_digest=digest, package_digest=package_digest, apply_evidence=evidence, recorded_at=operation.updated_at)
    binding = {"candidate_id": candidate_id, "candidate_digest": package_digest,
               "evidence_refs": [f"application-operation:{operation.operation_id}"], "confirmed": True}

    def advance(action, **metadata):
        nonlocal current
        result = workflow.transition(kind, identity, action, actor=operation.actor_ref,
            reason="Observe the completed Core Stable acceptance",
            expected_generation=current["generation"],
            metadata={**binding, **metadata, "idempotency_key": f"{operation.operation_id}:builder:{action}"})
        current = result["workflow"]

    if delivery["status"] == "trial":
        advance("candidate_accepted")
    elif delivery["status"] == "unknown":
        if (current.get("publication") or {}).get("status") != "unknown":
            return False
        advance("reconcile_publication")
    if current["delivery"]["status"] == "accepted":
        advance("publication_started")
    if current["delivery"]["status"] != "publication_waiting":
        return False
    pointer = promotion["receipts"]["channel_moved"]["pointer"]
    advance("publish", version=release.version, release=pointer.get("release"),
            apply_evidence=evidence, task_id=(current.get("automation") or {}).get("head_task_id"))
    return True
