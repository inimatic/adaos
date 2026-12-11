"""Public SDK facade for bounded Builder LLM UI Studio experiments."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode


def _service():
    from adaos.services.builder.ui_studio import BuilderUIStudioService

    return BuilderUIStudioService.from_context()


def _project_ref(object_type: str, object_id: str) -> str:
    kind = str(object_type or "").strip().lower().rstrip("s")
    project_id = str(object_id or "").strip()
    if kind not in {"project", "scenario"} or not project_id:
        raise ValueError("UI Studio requires project/scenario and object_id")
    return f"{kind}:{project_id}"


def profiles() -> dict[str, Any]:
    """List compiler-owned UI profiles and their bounded option spaces."""

    return _service().profiles()


def inventory(object_type: str, object_id: str) -> dict[str, Any]:
    """Read the compact model-facing inventory, never the full WebUI prompt."""

    return _service().inventory(_project_ref(object_type, object_id))


def activity_layout_offer(object_type: str, object_id: str) -> dict[str, Any] | None:
    """Read exact source-bound proportions available for preview-only exploration."""
    return _service().activity_layout_offer(_project_ref(object_type, object_id))


def explore_activity_layout(address: Mapping[str, Any]) -> dict[str, Any]:
    """Explore the admitted focal work and companion without model inference."""
    return _service().create_activity_layout_experiment(address)


def state(object_type: str, object_id: str) -> dict[str, Any]:
    """Read the latest isolated experiment for one selected Builder project."""

    return _service().latest(_project_ref(object_type, object_id))


def inspect(experiment_id: str) -> dict[str, Any]:
    return _service().inspect(experiment_id)


def create(intent: Mapping[str, Any]) -> dict[str, Any]:
    """Compile and evaluate deterministic variants from a validated intent."""

    return _service().create_experiment(intent)


def benchmark(
    object_type: str,
    object_id: str,
    *,
    benchmark_id: str | None = None,
) -> dict[str, Any]:
    """Run a named repeatable vertical benchmark through the same compiler."""

    from adaos.services.builder.ui_studio import retouch_benchmark_intent, small_cities_benchmark_intent

    if benchmark_id is None:
        benchmark_id = "retouch-review.v1" if object_id == "natural_retouch" else "small-cities.v1"
    benchmarks = {
        "small-cities.v1": small_cities_benchmark_intent,
        "retouch-review.v1": retouch_benchmark_intent,
    }
    intent = benchmarks.get(benchmark_id)
    if intent is None:
        raise ValueError(f"unknown UI Studio benchmark: {benchmark_id}")
    return _service().create_experiment(intent(_project_ref(object_type, object_id)))


def propose(
    object_type: str,
    object_id: str,
    *,
    prompt: str,
    model: str,
    reasoning_effort: str = "medium",
    max_tokens: int = 8192,
    timeout_s: float = 300,
) -> dict[str, Any]:
    """Ask an ordinary AdaOS LLM for compact intent; Codex is not involved."""

    return _service().propose(
        project_ref=_project_ref(object_type, object_id),
        prompt=prompt,
        model=model,
        reasoning_effort=reasoning_effort,
        max_tokens=max_tokens,
        timeout_s=timeout_s,
    )


def select(experiment_id: str, option_id: str) -> dict[str, Any]:
    """Select a passed alternative without changing the project revision."""

    return _service().select(experiment_id, option_id)


def stage(experiment_id: str, option_id: str | None = None) -> dict[str, Any]:
    """Stage an EXP revision; the accepted current pointer remains unchanged."""

    return _service().stage(experiment_id, option_id)


def approve_projection(
    experiment_id: str,
    presentation: str,
    *,
    option_id: str | None = None,
    source_revision: str | None = None,
) -> dict[str, Any]:
    """Keep the exact reviewed projection as an independent EXP snapshot."""
    return {
        "ok": True,
        **_service().approve_projection(
            experiment_id, presentation, option_id=option_id, source_revision=source_revision,
        ),
    }


def _materialize_preview(
    scenario_id: str,
    revision: str,
    *,
    source_webspace_id: str,
    via_owner: bool,
) -> dict[str, Any]:
    from . import preview as preview_sdk

    return preview_sdk.select_target(
        "scenario",
        scenario_id,
        stage="prototype",
        revision=revision,
        source_webspace_id=source_webspace_id,
        follow_active=False,
        via_owner=via_owner,
    )


def preview_projection(
    object_type: str,
    object_id: str,
    revision: str,
    *,
    source_webspace_id: str = "desktop",
    via_owner: bool = True,
) -> dict[str, Any]:
    service = _service()
    scenario_id = service.canonical_project_ref(_project_ref(object_type, object_id)).removeprefix("scenario:")
    record = service.read_projection_revision(scenario_id, revision)
    materialized = _materialize_preview(
        scenario_id, revision, source_webspace_id=source_webspace_id, via_owner=via_owner,
    )
    return {
        "ok": bool(materialized.get("ok", True)),
        "staged_revision": revision,
        "webui_digest": record["identity"]["webui_digest"],
        "preview": materialized,
    }


def preview(
    experiment_id: str,
    option_id: str | None = None,
    *,
    source_webspace_id: str = "desktop",
    via_owner: bool = True,
) -> dict[str, Any]:
    """Stage and materialize one exact candidate in the paired Preview Webspace."""

    staged = stage(experiment_id, option_id)
    materialized = _materialize_preview(
        staged["scenario_id"],
        staged["revision"],
        source_webspace_id=source_webspace_id,
        via_owner=via_owner,
    )
    return {
        "ok": bool(materialized.get("ok", True)),
        "experiment": staged["experiment"],
        "staged_revision": staged["revision"],
        "current_pointer_unchanged": staged["current_pointer_unchanged"],
        "preview": materialized,
    }


def _linked_revision(experiment_id: str, revision: str) -> tuple[str, bool]:
    from adaos.services.builder.ui_studio import PROJECTION_REVISION, STAGED_REVISION

    projection = PROJECTION_REVISION.fullmatch(revision)
    match = projection or STAGED_REVISION.fullmatch(revision)
    if not match or experiment_id != f"UIX-{match[1]}":
        raise ValueError("UI Studio revision does not belong to the linked experiment")
    return match[2].lower(), bool(projection)


def preview_link(experiment_id: str, revision: str) -> str:
    """Return a same-app address for a retained candidate or agreed projection."""
    _linked_revision(experiment_id, revision)
    return "?" + urlencode({"ui_studio_experiment": experiment_id, "ui_studio_revision": revision})


def _link_source_webspace_id(value: str) -> str:
    from adaos.services.builder.workbench import BuilderWorkbenchService
    from adaos.services.workspaces import index as workspace_index
    from adaos.services.workspaces.relations import BUILDER_SELF_HOST, relation_purpose_for_scenario

    workbench = BuilderWorkbenchService.from_context()
    workspace = workspace_index.get_workspace(value)
    if workspace is None:
        source = "desktop"
    else:
        source = workbench.resolve_action_source_webspace_id(
            value,
            current_scenario_id=workspace.current_scenario_overlay or workspace.effective_home_scenario,
        )
    host = workbench.resolve_candidate_materialization_host(source)
    paired = workbench.relationships.get_outgoing(host)
    if paired is None:
        return host
    target = workspace_index.get_workspace(paired.target_webspace_id)
    scenario = (target.current_scenario_overlay or target.effective_home_scenario) if target else None
    if relation_purpose_for_scenario(scenario) == BUILDER_SELF_HOST:
        builder_host = workbench.resolve_action_source_webspace_id(
            paired.target_webspace_id, current_scenario_id=scenario,
        )
        return workbench.relationships.require_preview_host(builder_host)
    if paired.purpose == BUILDER_SELF_HOST:
        raise ValueError("The Builder workspace must be ready before opening its Preview")
    return host


def open_preview_link(
    experiment_id: str,
    revision: str,
    *,
    source_webspace_id: str = "desktop",
) -> dict[str, Any]:
    """Resolve the stored revision against the current Builder Preview topology."""
    option_id, is_projection = _linked_revision(experiment_id, revision)
    experiment = inspect(experiment_id)
    source_webspace_id = _link_source_webspace_id(source_webspace_id)
    if not is_projection:
        return preview(experiment_id, option_id, source_webspace_id=source_webspace_id)
    scenario_id = str(experiment["project_ref"]).removeprefix("scenario:")
    return preview_projection("scenario", scenario_id, revision, source_webspace_id=source_webspace_id)


__all__ = [
    "approve_projection",
    "create",
    "benchmark",
    "inspect",
    "inventory",
    "preview",
    "preview_link",
    "open_preview_link",
    "preview_projection",
    "profiles",
    "propose",
    "select",
    "stage",
    "state",
]
