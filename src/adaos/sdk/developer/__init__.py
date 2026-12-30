"""Public developer-workspace SDK."""

from __future__ import annotations

from . import (
    artifact_context,
    compositions,
    conversational,
    projects,
    prompt_context,
    prototypes,
    ui,
    validation,
)

# Mutable source operations are platform capabilities, not access to an
# immutable Trial's filesystem. Pure schema/compiler helpers remain portable.
from adaos.sdk.core.authoring import bind_authoring_operations as _bind_authoring

_bind_authoring(projects, observe=(
    "resolve_root", "list_projects", "describe", "find_scenario_root",
    "list_files", "read_file", "list_templates", "get_candidate",
    "inspect_subscription_update",
), mutate=("create", "write_file", "update_metadata"),
                external_write=("prepare_candidate", "prepare_rebased_candidate"))
_bind_authoring(prompt_context, observe=("get",),
                mutate=("save_base", "append_addendum", "set_preferences"))
_bind_authoring(artifact_context, exclude=("media_type_for_name",),
                observe=("groups", "get_group", "resolve", "read_text"))
_bind_authoring(compositions, exclude=("validate", "normalized_definition"),
                observe=("resolve_root", "get", "review_composition", "list_projects",
                         "release_versions", "project_for_component", "resolve_presentation"),
                mutate=("create", "create_with_primary_component"),
                external_write=("prepare_candidate",))
_bind_authoring(prototypes, ("materialize_resources", "carry_forward_resources"))

__all__ = [
    "artifact_context",
    "compositions",
    "conversational",
    "projects",
    "prompt_context",
    "prototypes",
    "ui",
    "validation",
]
