"""Stable SDK facade for the Builder project workflow state machine."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def _service():
    from adaos.services.builder.workflow import BuilderWorkflowService

    return BuilderWorkflowService.from_context()


def get_state(object_type: str, object_id: str) -> dict[str, Any]:
    return dict(_service().describe(object_type, object_id))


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
    """Read-only edition labels and actions from exact runtime/workflow facts."""
    from adaos.services.builder.release_projection import project_release_lineage as project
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
    return dict(
        _service().invoke_interaction_response(
            object_type,
            object_id,
            response,
            actor=actor,
            metadata=metadata,
        )
    )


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
    "build_context_packet",
    "create_conversation_interaction",
    "create_conversation_input_interaction",
    "get_interaction_frame",
    "get_process_explanation",
    "get_process_stages",
    "get_project_placement_navigation",
    "get_state",
    "plan_implementation_change",
    "invoke_command",
    "invoke_interaction_response",
    "rebase_change",
    "record_project_placement",
    "require_current_prototype_acceptance",
    "transition",
    "update_interaction_context",
]
