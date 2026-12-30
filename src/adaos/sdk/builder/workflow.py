"""Stable SDK facade for the Builder project workflow state machine."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adaos.sdk.core.authoring import _authoring_context


_TRIAL_PREPARATION_ACTIONS = frozenset({
    "candidate_preparation_started",
    "candidate_prepared",
    "candidate_preparation_failed",
    "candidate_preparation_unknown",
})


def _service():
    from adaos.services.builder.workflow import BuilderWorkflowService

    return BuilderWorkflowService.from_context()


def get_state(object_type: str, object_id: str) -> dict[str, Any]:
    return dict(_service().describe(object_type, object_id))


def get_workbench_state(
    object_type: str, object_id: str, *, source_webspace_id: str | None = None
) -> dict[str, Any]:
    """Use one governed workflow read for current work and its Preview data."""
    state = _service().describe(object_type, object_id, include_inspection=False)
    if object_type == "scenario" and source_webspace_id:
        from adaos.services.builder.preview_data_profiles import BuilderPreviewDataProfileService

        try:
            state["data_profile"] = BuilderPreviewDataProfileService.from_context().projection_from_workflow_state(
                object_id, webspace_id=source_webspace_id, workflow_state=state,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            state["data_profile"] = {
                "profile_id": "", "generation": 0, "status": "unavailable", "ready": False,
                "error": f"{type(exc).__name__}: {exc}", "options": [],
            }
    return state


def get_delivery_checkpoint(object_type: str, object_id: str, *, change_id: str) -> dict[str, Any]:
    return dict(_service().delivery_checkpoint(object_type, object_id, change_id=change_id))


def plan_implementation_change(object_type: str, object_id: str, *, project_id: str,
                               change_id: str, request: str, issues: list[dict[str, Any]],
                               actor: str, expected_generation: int,
                               supersedes_change_id: str | None = None) -> dict[str, Any]:
    """Admit an implementation iteration against the actual Application release basis."""
    from adaos.sdk.core._ctx import require_ctx
    from adaos.services.builder.release_basis import capture
    ctx = require_ctx("sdk.builder.workflow.plan_implementation_change")
    owner = getattr(ctx, "authority_context", None) or ctx
    basis = capture(owner.paths.state_dir(), project_id)
    return transition(object_type, object_id, "plan_change_set", actor=actor,
        expected_generation=expected_generation, metadata={"change_set_id": change_id,
            "request": request, "route": "automation_direct", "issues": issues,
            "supersedes_change_set_id": supersedes_change_id,
            "input_refs": [basis["ref"]], "environment_ref": "node:" + owner.config.node_id_value})


def project_release_lineage(nodes: list[dict[str, Any]], *, lifecycle: Mapping[str, Any],
                            workflow: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Compatibility entry point for immutable packages predating get_edition_facts."""
    from ._legacy_edition_tree import project_release_lineage as project
    from adaos.sdk.applications import _publisher_edition_positions

    application_id = lifecycle.get("application_id")
    positions = _publisher_edition_positions(application_id, lifecycle) if application_id else {}
    return project(nodes, lifecycle=lifecycle, workflow=workflow, positions=positions)


def get_lifecycle_state(object_type: str, object_id: str) -> dict[str, Any]:
    """Read lifecycle authority without process inspection or reconciliation."""
    return dict(_service().lifecycle_state(object_type, object_id))


def get_traceability(object_type: str, object_id: str) -> dict[str, Any]:
    """Versioned source/Issue/semantic/verification links and explicit gaps."""
    return dict(_service().traceability(object_type, object_id))


def get_prototype_edit_context(object_type: str, object_id: str) -> dict[str, Any]:
    """Read the canonical gate without loading display-only Process projections."""
    return dict(_service().prototype_edit_context(object_type, object_id))


def get_prototype_intake_context(object_type: str, object_id: str) -> dict[str, Any]:
    """Read actual Change intake fields without Process/inspection projections."""
    return dict(_service().prototype_edit_context(object_type, object_id, include_intake=True))


def get_process_stages(object_type: str, object_id: str, *, revision: str | None = None) -> list[dict[str, Any]]:
    from adaos.services.builder.process_stages import process_stages

    return process_stages(get_state(object_type, object_id), revision=revision)


def project_activity(workflow_state: Mapping[str, Any], *, subject_ref: str, clarification_pending: bool = False) -> dict[str, Any]:
    """Read-only experience projection over the already obtained owner snapshot."""
    from adaos.services.builder.activity_projection import project_builder_activity
    return project_builder_activity(workflow_state, subject_ref=subject_ref, clarification_pending=clarification_pending)


def project_activity_content(workflow_state: Mapping[str, Any], *, subject_ref: str, title: str,
                             composition: Mapping[str, Any] | None = None,
                             clarification_pending: bool = False) -> dict[str, Any]:
    """Project a human decision's content without granting a command or a read port.

    Use the exact already addressed workflow cut. An optional Brief may come
    only from that cut's committed Prototype, not a latest model journal or
    a mutable source file. Its absence never blocks the ordinary workbench.
    """
    from pathlib import Path
    from adaos.services.builder.activity_experience import project_builder_experience
    from adaos.services.builder.prototype_publications import PrototypePublications

    publication = None
    head = workflow_state.get("prototype") or {}
    if head.get("publication_ref"):
        try:
            publication = PrototypePublications(Path(_service().state_dir)).load(head["publication_ref"])
        except (OSError, RuntimeError, ValueError, TypeError, KeyError):
            # Read-only optional evidence: the caller still sees the exact
            # Change and the fact that audience/outcome were not separately available.
            pass
    return project_builder_experience(workflow_state, subject_ref=subject_ref, title=title,
        composition=composition, publication=publication, clarification_pending=clarification_pending)


def save_specification_delta(object_type: str, object_id: str, delta: Mapping[str, Any], *,
                             change_id: str, expected_generation: int, actor: str) -> dict[str, Any]:
    """Save explicit add/modify/remove requirements for review, never accept them."""
    return dict(_service().save_specification_delta(
        object_type, object_id, delta, change_id=change_id,
        expected_generation=expected_generation, actor=actor))


def get_interaction_frame(
    object_type: str,
    object_id: str,
    *,
    locale: str | None = None,
) -> dict[str, Any]:
    return dict(_service().interaction_frame(object_type, object_id, locale=locale))


def get_process_explanation(
    object_type: str,
    object_id: str,
    *,
    locale: str | None = None,
) -> dict[str, Any]:
    return dict(_service().process_explanation(object_type, object_id, locale=locale))


def create_conversation_interaction(
    object_type: str,
    object_id: str,
    *,
    conversation_id: str,
    principal_id: str,
    command_context_id: str,
    prompt: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    locale: str | None = None,
) -> dict[str, Any]:
    return dict(
        _service().conversation_interaction(
            object_type,
            object_id,
            conversation_id=conversation_id,
            principal_id=principal_id,
            command_context_id=command_context_id,
            prompt=prompt,
            metadata=metadata,
            locale=locale,
        )
    )


def create_conversation_input_interaction(
    object_type: str,
    object_id: str,
    *,
    surface_command: str,
    conversation_id: str,
    principal_id: str,
    command_context_id: str,
    metadata: Mapping[str, Any] | None = None,
    locale: str | None = None,
) -> dict[str, Any]:
    return dict(
        _service().conversation_input_interaction(
            object_type,
            object_id,
            surface_command=surface_command,
            conversation_id=conversation_id,
            principal_id=principal_id,
            command_context_id=command_context_id,
            metadata=metadata,
            locale=locale,
        )
    )


def invoke_interaction_response(
    object_type: str,
    object_id: str,
    response: Mapping[str, Any],
    *,
    actor: str,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply the admitted response and return the workflow together with a bounded decision_receipt.

    The receipt is succeeded with a persisted receipt_ref, dispatched with the owner's attempt_id,
    input_required with a reason_code, or outcome_unknown when the owner cannot establish an effect.
    A Builder chat handler can return result["decision_receipt"] from handle_confirmed_action's callback.
    """
    result = dict(_service().invoke_interaction_response(object_type, object_id, response, actor=actor, metadata=metadata))
    result["decision_receipt"] = _decision_receipt(result)
    return result


def _decision_receipt(result: Mapping[str, Any]) -> dict[str, str]:
    invocation = result["invocation"]
    command = invocation["command"]["command_id"]
    state = result.get("workflow") or {}
    invocation_id = invocation["invocation_id"]
    response_id = invocation["response_ref"]["id"]
    if command == "start_trial":
        operation_value = result.get("development_operation")
        operation = operation_value if isinstance(operation_value, Mapping) else {}
        recovery = result.get("recovery") or {}
        if operation.get("status") == "failed" and recovery.get("action") == "review_trial_permissions":
            return {"status": "input_required", "reason_code": "trial_permission_approval_required",
                    "message": "Для запуска Trial подтвердите запрошенные права в «Требуемых действиях». Та же операция продолжится после решения."}
        if operation.get("status") in {"planned", "applying"} and operation.get("operation_id"):
            return {"status": "dispatched", "attempt_id": operation["operation_id"]}
        if operation.get("status") == "failed" or result.get("status") == "blocked":
            error = result.get("error")
            reason_code = error.get("code") if isinstance(error, Mapping) else error
            if isinstance(reason_code, str) and reason_code:
                return {"status": "rejected", "reason_code": reason_code}
    for row in reversed(state.get("history") or ()):
        details = row.get("metadata") or {}
        if details.get("workflow_invocation_id") == invocation_id and details.get("interaction_response_id") == response_id:
            return {"status": "succeeded", "receipt_ref": invocation_id}

    if command in {"start_automation", "retry_automation", "request_prototype_derivation"}:
        session = result.get("session") or {}
        task = session.get("current_task_id")
        status = session.get("status")
        if status in {"awaiting_input", "waiting_for_user"}:
            return {"status": "input_required", "reason_code": "builder_input_required"}
        if (task and result.get("ok") is True and result.get("status") == "automation_recovery_queued"
                and status == "commit_ready" and session.get("finalizing_task_id") == task
                and result.get("model_started") is False):
            return {"status": "dispatched", "attempt_id": task}
        if task and result.get("ok", True) and status in {"queued", "assigned", "running", "processing", "completed"}:
            return {"status": "dispatched", "attempt_id": task}
    if command == "accept_prototype":
        acceptance = result.get("acceptance") or {}
        stored = (state.get("prototype") or {}).get("acceptance") or {}
        if acceptance.get("acceptance_id") and stored.get("digest") == acceptance.get("digest") and stored.get("digest"):
            return {"status": "succeeded", "receipt_ref": acceptance["acceptance_id"]}
    if command in {"accept_trial", "reject_trial"}:
        candidate = result.get("candidate") or {}
        ref = invocation.get("target_ref") or {}
        identity = str(candidate.get("candidate_id") or "") + "@" + str(candidate.get("package_digest") or "")
        expected = "accepted" if command == "accept_trial" else "rejected"
        if ref.get("kind") == "candidate" and ref.get("id") == identity and candidate.get("status") == expected:
            return {"status": "succeeded", "receipt_ref": "candidate:" + identity}
    if command == "start_trial":
        session = result.get("session") or {}
        task = session.get("current_task_id")
        if (task and result.get("ok") is True and result.get("status") == "automation_recovery_queued"
                and result.get("model_started") is False and session.get("status") == "commit_ready"
                and session.get("finalizing_task_id") == task):
            return {"status": "dispatched", "attempt_id": task}
        delivery = state.get("delivery") or {}
        if delivery.get("status") == "trial" and delivery.get("candidate_id") and delivery.get("package_digest"):
            return {"status": "succeeded", "receipt_ref": f"candidate:{delivery['candidate_id']}@{delivery['package_digest']}"}
        if delivery.get("status") == "activating" and delivery.get("activity_attempt_id"):
            return {"status": "dispatched", "attempt_id": delivery["activity_attempt_id"]}
    if command == "begin_publication":
        publication = state.get("publication") or {}
        release = publication.get("release_record") or {}
        target = invocation.get("target_ref") or {}
        if (publication.get("status") == "published" and release.get("release_digest") and target.get("kind") == "candidate"
                and target.get("id") == f"{release.get('candidate_id')}@{release.get('package_digest')}"):
            return {"status": "succeeded", "receipt_ref": "release:" + release["release_digest"]}
        if publication.get("status") == "publishing" and publication.get("activity_attempt_id"):
            return {"status": "dispatched", "attempt_id": publication["activity_attempt_id"]}
    return {"status": "outcome_unknown", "reason_code": "inspect_builder_owner_receipt"}


def invoke_command(
    object_type: str,
    object_id: str,
    command: str,
    *,
    actor: str,
    idempotency_key: str,
    input_value: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return dict(
        _service().invoke_command(
            object_type,
            object_id,
            command,
            actor=actor,
            idempotency_key=idempotency_key,
            input_value=input_value,
            metadata=metadata,
        )
    )


def record_project_placement(
    object_type: str,
    object_id: str,
    placement: Mapping[str, Any],
    *,
    expected_generation: int,
) -> dict[str, Any]:
    placement = dict(placement)
    # The compatibility Trial uses its derived placement id. Explicit ids
    # may replace an existing record and require the primary permission.
    trial = placement.get("kind") == "trial" and not placement.get("placement_id")
    with _authoring_context(
        "builder.workflow.record_project_placement",
        effect="external_write" if trial else "primary",
    ):
        return dict(
            _service().record_project_placement(
                object_type,
                object_id,
                placement,
                expected_generation=expected_generation,
            )
        )


def rebase_change(
    object_type: str,
    object_id: str,
    change_id: str,
    *,
    expected_project_generation: int,
    verified_unchanged_refs: list[str] | tuple[str, ...],
) -> dict[str, Any]:
    """Rebase one reviewed Change after its affected refs were verified."""

    return dict(
        _service().rebase_change(
            object_type,
            object_id,
            change_id,
            expected_project_generation=expected_project_generation,
            verified_unchanged_refs=verified_unchanged_refs,
        )
    )


def get_project_placement_navigation(
    object_type: str,
    object_id: str,
    *,
    kind: str = "stable",
    base_url: str | None = None,
) -> dict[str, Any]:
    return dict(
        _service().project_placement_navigation(
            object_type,
            object_id,
            kind=kind,
            base_url=base_url,
        )
    )


def transition(
    object_type: str,
    object_id: str,
    action: str,
    *,
    actor: str = "builder",
    reason: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    expected_generation: int | None = None,
) -> dict[str, Any]:
    action = str(action or "").strip().lower()
    with _authoring_context(
        "builder.workflow.transition",
        effect="external_write" if action in _TRIAL_PREPARATION_ACTIONS else "primary",
    ):
        return dict(
            _service().transition(
                object_type,
                object_id,
                action,
                actor=actor,
                reason=reason,
                metadata=metadata,
                expected_generation=expected_generation,
            )
        )


def stage_prototype_review_evidence(object_type: str, object_id: str, *, expected_change_id: str,
                                    expected_generation: int, expected_revision: str, expected_webui_digest: str,
                                    behavior_checks: list[Mapping[str, Any]], visual_checks: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Retain this verifier's observations of an exact Prototype for a later author decision."""
    from adaos.sdk import access

    access.require("applications.develop")
    actor = access.caller()
    if not actor:
        raise PermissionError("An authenticated prototype verifier is required")
    reviewer = {"kind": "human" if actor["kind"] == "user" else "agent", "id": actor["kind"] + ":" + actor["id"]}
    return _service().stage_prototype_review_evidence(object_type, object_id, reviewer=reviewer,
        expected_change_id=expected_change_id, expected_generation=expected_generation, expected_revision=expected_revision,
        expected_webui_digest=expected_webui_digest, behavior_checks=behavior_checks, visual_checks=visual_checks)


def get_prototype_review_plan(object_type: str, object_id: str) -> dict[str, Any]:
    from adaos.services.builder.human_review import review_plan

    return review_plan(_service(), object_type, object_id, include_blockers=True)


def confirm_prototype_review(object_type: str, object_id: str, *, plan_digest: str, confirmed: bool,
                             preview_review: Mapping[str, Any]) -> dict[str, Any]:
    """Record the current user's checks of an exact live Preview."""
    from adaos.sdk import access
    from adaos.sdk.builder.preview import canonical_source_webspace_id, inspection_projection
    from adaos.sdk.core.authoring import _require_authoring_access
    from adaos.services.builder.human_review import accept_reviewed_preview, preview_identity, review_plan, review_viewports
    from adaos.services.builder.workflow import BuilderWorkflowError

    _require_authoring_access(effect="mutate")
    actor = access.current_user()
    room = str((access.invocation() or {}).get("webspace_id") or "").strip()
    if not actor or not room:
        raise PermissionError("Prototype confirmation requires an authenticated user and desktop")
    owner_preview = inspection_projection(object_id, source_webspace_id=room)
    if owner_preview.get("status") != "ready":
        raise BuilderWorkflowError("Open this exact Prototype in Preview before confirming it")
    if any(preview_review.get(key) != value for key, value in preview_identity(owner_preview).items()):
        raise BuilderWorkflowError("The confirmed views belong to another Preview")
    service = _service()
    reviewer = "user:" + actor["id"]
    plan = review_plan(service, object_type, object_id)
    recorded = review_viewports(service.state_dir, canonical_source_webspace_id(room), owner_preview, plan, reviewer)
    return accept_reviewed_preview(service, object_type, object_id,
        reviewer={"id": reviewer, "kind": "human"}, plan_digest=plan_digest,
        confirmed=confirmed, recorded_preview=recorded, owner_preview=owner_preview)


def accept_prototype(
    object_type: str,
    object_id: str,
    *,
    reviewer: Mapping[str, Any],
    behavior_checks: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
    visual_checks: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
    acceptance_id: str | None = None,
    actor: str = "builder.prototype.reviewer",
    expected_generation: int | None = None,
    domain_packs: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Accept one exact executable Prototype revision with review evidence."""

    return dict(
        _service().accept_prototype(
            object_type,
            object_id,
            reviewer=reviewer,
            behavior_checks=behavior_checks,
            visual_checks=visual_checks,
            acceptance_id=acceptance_id,
            actor=actor,
            expected_generation=expected_generation,
            domain_packs=domain_packs,
        )
    )


def require_current_prototype_acceptance(
    object_type: str,
    object_id: str,
) -> dict[str, Any] | None:
    """Verify that the strict Prototype acceptance still matches current UI."""

    value = _service().require_current_prototype_acceptance(object_type, object_id)
    return dict(value) if value is not None else None


def build_context_packet(
    object_type: str,
    object_id: str,
    *,
    allowed_paths: list[str] | tuple[str, ...] | None = None,
    instruction_refs: list[str] | tuple[str, ...] | None = None,
    conversation_context: Mapping[str, Any] | None = None,
    pending_action_refs: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] | None = None,
    run_purpose: str = "iteration",
    required_facets: list[str] | tuple[str, ...] | None = None,
    enforce_context_coverage: bool = False,
    persist: bool = False,
) -> dict[str, Any]:
    # The observation entry point also has a legacy persistence option.
    # It needs a separately qualified mutation, never a read admission.
    if persist:
        from adaos.services.policy.invocation import current_envelope
        from adaos.sdk.core.authoring import _require_authoring_access

        if current_envelope() is not None:
            _require_authoring_access(effect="mutate")
    return dict(
        _service().build_context_packet(
            object_type,
            object_id,
            allowed_paths=allowed_paths,
            instruction_refs=instruction_refs,
            conversation_context=conversation_context,
            pending_action_refs=pending_action_refs,
            run_purpose=run_purpose,
            required_facets=required_facets,
            enforce_context_coverage=enforce_context_coverage,
            persist=persist,
        )
    )


def update_interaction_context(
    object_type: str,
    object_id: str,
    updates: Mapping[str, Any],
    *,
    expected_generation: int,
) -> dict[str, Any]:
    return dict(
        _service().update_interaction_context(
            object_type,
            object_id,
            updates,
            expected_generation=expected_generation,
        )
    )


def project_run(value: Mapping[str, Any], *, request: Any = None,
                source_message_ids: Any = ()) -> dict[str, Any]:
    """Project recorded Run evidence for a Builder workbench (read-only)."""
    from adaos.services.builder.run_observability import project_run as project

    return dict(project(value, request=request, source_message_ids=source_message_ids))


__all__ = [
    "get_lifecycle_state",

    "project_run",
    "get_traceability",
    "get_prototype_edit_context",
    "get_prototype_intake_context",
    "save_specification_delta",
    "accept_prototype",
    "stage_prototype_review_evidence",
    "get_prototype_review_plan",
    "confirm_prototype_review",
    "build_context_packet",
    "create_conversation_interaction",
    "create_conversation_input_interaction",
    "get_interaction_frame",
    "get_process_explanation",
    "get_process_stages",
    "project_activity",
    "project_activity_content",
    "get_project_placement_navigation",
    "get_state",
    "get_workbench_state",
    "plan_implementation_change",
    "invoke_command",
    "invoke_interaction_response",
    "rebase_change",
    "record_project_placement",
    "require_current_prototype_acceptance",
    "transition",
    "update_interaction_context",
]
