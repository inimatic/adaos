"""Public Builder capability facades.

Skills import these modules instead of constructing ``adaos.services.builder``
objects. Service imports stay lazy so validation can inspect skill handlers
without bootstrapping the full runtime.
"""

from __future__ import annotations

from . import (
    artifacts,
    applications,
    automation,
    conversation,
    development_sessions,
    intent,
    issues,
    lifecycle,
    model_settings,
    observability,
    preview,
    project_catalog,
    prototype,
    releases,
    review,
    semantic_ui,
    source_recovery,
    sources,
    ui_studio,
    workflow,
)

from adaos.sdk.core.authoring import bind_authoring_operations as _bind_authoring

# Effect classification belongs to the Core SDK operation, not to the
# caller's arguments, permission list, or a get_/set_ name heuristic.
for _module in (issues, lifecycle, review, source_recovery, sources):
    _bind_authoring(_module)
_bind_authoring(artifacts, observe=("project_source_status", "get_draft"))
# The publisher lookup may migrate a legacy subnet alias.
_bind_authoring(applications, exclude=("verify_candidate_access",), observe=(
    "list_planning_applications", "get_work_plan",
    "compare_editions", "read_edition_source", "project_access_contract",
    "production_webspace_id", "get_development_operation",
    "list_development_operations",
), external_write=("place_local_trial", "publisher_context"))
_bind_authoring(automation, observe=(
    "standard_prompt_version", "control_reply", "get_clarification", "get_state",
    "get_diagnostics", "retained_recovery_offer", "trial_verification_evidence",
))
_bind_authoring(development_sessions, observe=(
    "validate", "validate_feedback", "get", "list_sessions", "binding_for",
    "binding_for_selection", "get_instruction", "review_changes", "list_feedback",
))
_bind_authoring(model_settings, observe=("codex_options", "require_local_profile"),
                mutate=("set_codex_profile",))
_bind_authoring(preview, observe=(
    "dev_webspace_id", "canonical_source_webspace_id", "action_source_webspace_id",
    "get_binding", "get_workspace_binding", "get_data_profile", "context_inspector",
    "list_builder_hosts", "resolve_builder_context", "open_workspace",
    "open_dev_webspace", "public_app_base", "inspection_projection", "navigation_link",
    "dialog_widget_config", "list_development_skills", "match_retained_preview_materialization",
), navigate=(
    "ensure_selected_target", "select_project", "select_target",
    "set_selected_project", "set_active_draft", "materialize_revision_via_owner",
))
_bind_authoring(project_catalog, observe=("list_projects",))
_bind_authoring(releases, observe=("rollback_plan",))
_bind_authoring(workflow, exclude=("transition", "record_project_placement"), observe=(
    "get_state", "get_workbench_state", "get_delivery_checkpoint", "project_release_lineage",
    "get_lifecycle_state", "get_traceability", "get_prototype_edit_context",
    "get_prototype_intake_context", "get_prototype_review_plan", "get_process_stages", "get_interaction_frame",
    "get_process_explanation", "get_project_placement_navigation",
    "project_activity", "project_activity_content",
    "require_current_prototype_acceptance", "build_context_packet", "project_run",
), navigate=("update_interaction_context",), mutate=("confirm_prototype_review",))
_bind_authoring(semantic_ui, (
    "apply", "prepare_label_request", "inspect", "record_turn_timing", "admit",
    "prepare_proposal", "propose", "prepare_request", "proposal_observation"),
    observe=("inspect", "proposal_observation"))
_bind_authoring(prototype, (
    "prepare_generation_journal", "generation_journal_dir",
    "history", "retain_revision", "read_revision", "recover_evidenced_revision",
    "prepare_generation_publication", "commit_generation_publication",
    "finish_generation_failure", "generation_publication_projection",
    "resolve_generation_candidate",
    "configure_generation_profile",
    "add_reference", "reference_context", "retain_application_basis", "reconcile_semantic_revision"),
    observe=("history", "read_revision", "generation_publication_projection", "reference_context"))
_bind_authoring(observability, (
    "retain_llm_evidence", "read_llm_evidence", "configure_usd_budget", "usd_budget"),
    observe=("read_llm_evidence", "usd_budget"))
_bind_authoring(ui_studio, (
    "state", "activity_layout_offer",
    "create", "benchmark", "propose", "select", "stage", "preview"),
    observe=("state", "activity_layout_offer"))
# submit_request/candidate_status, conversations and application data runtimes
# deliberately keep the invoking Trial context and its exact execution package.

__all__ = [
    "artifacts",
    "applications",
    "automation",
    "conversation",
    "development_sessions",
    "intent",
    "issues",
    "lifecycle",
    "model_settings",
    "observability",
    "preview",
    "project_catalog",
    "prototype",
    "releases",
    "review",
    "semantic_ui",
    "source_recovery",
    "sources",
    "ui_studio",
    "workflow",
]
