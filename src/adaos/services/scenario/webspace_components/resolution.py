from __future__ import annotations

import time
import uuid
import json
import logging
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Any, Dict, List

from adaos.services.yjs.scenario_projection import (
    commit_projection,
    effective_branch,
    is_shared_projection_scope,
    open_projection,
    projection_can_be_retained,
    projection_scope,
    retained_projection_matches,
    write_prepared_projection_branch,
    write_projection_branch,
)
from adaos.services.scenario.invocation_surfaces import (
    MaterializedLauncher, local_immutable_ui_source, resolved_launch_surfaces,
)
from adaos.services.yjs.projection_convergence import (
    detach_projection_contract, navigation_commit, navigation_target, publish,
    runtime_refresh_status_write, stage_navigation_generation,
)


_SHARED_UI_CACHE_LOCK = RLock()
_SHARED_UI_CACHE: OrderedDict[tuple, str] = OrderedDict()
_SHARED_UI_KEY_LOCKS: dict[tuple, RLock] = {}
_SHARED_UI_CACHE_BYTES = 0


def _application_scenario_launchers(items, launchers, local_node_id):
    """Only Application discovery may contribute local scenario launchers."""
    from adaos.services.applications.presentation import scenario_launcher_target

    approved = {item["id"]: item for item in launchers}
    result = []
    for item in items:
        target = scenario_launcher_target(item)
        if not target:
            result.append(item)
            continue
        identity = str(item.get("id") or "")
        node = str(item.get("node_id") or "")
        if not node and identity.startswith("node:"):
            node = identity.split(":", 2)[1]
        if node and node != local_node_id:
            # Member snapshots carry the publishing Application identity. Old
            # scenario-only snapshots cannot republish standalone scenarios.
            if item.get("application_id"):
                result.append(item)
            continue
        launcher = approved.get(identity)
        if launcher is not None and scenario_launcher_target(launcher) == target:
            result.append(launcher)
    return result


def read_scenario_component_updates(webspace_id, scenario_id, desktop_scenarios):
    """Read one mutable, room-specific input cut for the scenario resolver."""
    try:
        from adaos.services.component_updates import ComponentUpdateService

        service = ComponentUpdateService()
    except Exception:
        return {}
    notices = service.current_component_metadata_batch(
        [("scenario", scenario_id), *(
            ("scenario", str(item[0])) for item in desktop_scenarios
        )],
        placement_webspace_id=webspace_id,
    )
    return {identifier: notice for (_, identifier), notice in notices.items()}


def _verified_shared_ui(runtime, provider, skill):
    """Cache verified immutable UI bytes, never selection validity or notices."""
    global _SHARED_UI_CACHE_BYTES
    package = provider.component("skill", skill)
    digest = getattr(package, "digest", None)
    release = getattr(provider, "release_digest", None)
    key = None
    if digest and release:
        key = (str(provider.root), release, skill, digest)

    def load():
        source = provider.verified_source(package)
        value = runtime._load_webui(skill, "trial", root_override=source.parent,
                                   source_authority_override="selected_shared_application")
        if isinstance(value, dict):
            value = dict(value)
            value.pop("component_update", None)
        return value

    if key is None:
        return load()
    with _SHARED_UI_CACHE_LOCK:
        value = _SHARED_UI_CACHE.get(key)
        if value is not None:
            _SHARED_UI_CACHE.move_to_end(key)
        else:
            lock = _SHARED_UI_KEY_LOCKS.setdefault(key, RLock())
    if value is not None:
        return json.loads(value)
    with lock:
        with _SHARED_UI_CACHE_LOCK:
            value = _SHARED_UI_CACHE.get(key)
        if value is not None:
            return json.loads(value)
        try:
            selected = load()
        except BaseException:
            with _SHARED_UI_CACHE_LOCK:
                _SHARED_UI_KEY_LOCKS.pop(key, None)
            raise
        # Keeping the old verified UI for an immutable package cannot admit a
        # manually edited source as that package. Dispatch/publication still
        # verify current bytes and the caller's current authorization.
        serialized = json.dumps(selected, ensure_ascii=True, separators=(",", ":"))
        if len(serialized) <= 2 * 1024 * 1024:
            with _SHARED_UI_CACHE_LOCK:
                _SHARED_UI_CACHE[key] = serialized
                _SHARED_UI_CACHE_BYTES += len(serialized)
                while len(_SHARED_UI_CACHE) > 64 or _SHARED_UI_CACHE_BYTES > 8 * 1024 * 1024:
                    _, removed = _SHARED_UI_CACHE.popitem(last=False)
                    _SHARED_UI_CACHE_BYTES -= len(removed)
        with _SHARED_UI_CACHE_LOCK:
            _SHARED_UI_KEY_LOCKS.pop(key, None)
        return selected


@dataclass(frozen=True, slots=True)
class WebspaceResolutionOperations:
    apply_node_context_to_ui: Any
    apply_node_display_to_entry: Any
    build_materialization_snapshot: Any
    clone_json_like: Any
    clone_skill_ui_interface: Any
    merge_skill_ui_interfaces: Any
    coerce_dict: Any
    coerce_live_branch_subset: Any
    decl_is_node_owned: Any
    dedupe_str_list: Any
    default_materialization_required_branches: Any
    deferred_off_focus_load: Any
    describe_webspace_rebuild_state: Any
    detached_member_node_ids: Any
    effective_branch_paths: Any
    elapsed_ms: Any
    fingerprint_json_like: Any
    extract_scenario_sections_from_content: Any
    load_config: Any
    local_node_id: Any
    log_webui_contract_issues: Any
    logger: Any
    mapping_get: Any
    mark_entry: Any
    mark_modal_def: Any
    materialize_scenario_resource_descriptor: Any
    materialize_skill_resource_descriptor: Any
    materialized_system_resource_descriptors: Any
    merge_by_id: Any
    merge_installed_with_auto: Any
    merge_registry_lists: Any
    merge_webio_receivers: Any
    node_display_from_config: Any
    node_scoped_catalog_id: Any
    node_scoped_modal_ids: Any
    normalize_materialization_required_branches: Any
    normalize_overlay_widget_entries: Any
    preserve_live_remote_catalog_entries: Any
    preserve_live_remote_modals: Any
    preserve_live_remote_registry_tokens: Any
    preserve_live_state_on_rebuild_enabled: Any
    raise_if_rebuild_request_superseded: Any
    read_effective_branch_fingerprints: Any
    read_node_scoped_scenario_entry: Any
    record_timing: Any
    refresh_pinned_widgets_from_catalog_entries: Any
    resolved_output_branch_fingerprints: Any
    resolve_scenario_sections_in_doc: Any
    resolver_inputs_type: Any
    resolver_outputs_type: Any
    runtime_environment_payload: Any
    scenario_loader_space: Any
    scenario_materialization_contract: Any
    scenario_supports_catalog_controls: Any
    scenarios_loader: Any
    set_map_value_if_changed: Any
    set_webspace_rebuild_status_if_current: Any
    validate_application_ui_contract: Any
    write_effective_branch_fingerprints: Any
    workspace_index: Any


@dataclass(frozen=True, slots=True)
class MaterializationPublication:
    """Private, detached observation of one applied resolver result.

    A caller staging a payload on a private/native document can carry this
    value to the commit owner without carrying YDoc/YMap objects or publishing
    readiness before the owner confirms the write.
    """

    request_id: str | None
    status_request_id: str | None
    contract: dict[str, Any]
    launch_surfaces: list[dict[str, str]] | None
    materialization: dict[str, Any]


@contextmanager
def _projection_request_commit(operations, webspace_id: str, request_id: str | None):
    if str(request_id or "").startswith("refresh:"):
        operations.raise_if_rebuild_request_superseded(webspace_id, request_id)
        state = operations.describe_webspace_rebuild_state(webspace_id)
        with runtime_refresh_status_write(webspace_id, state["refresh_navigation_fence"]):
            operations.raise_if_rebuild_request_superseded(webspace_id, request_id)
            yield
    else:
        navigation_id = request_id if str(request_id or "").startswith("nav:") else None
        with navigation_commit(webspace_id, navigation_id):
            yield


def publish_materialization_observation(
    operations: WebspaceResolutionOperations, webspace_id: str,
    publication: MaterializationPublication,
) -> None:
    request_id = publication.request_id
    with _projection_request_commit(operations, webspace_id, request_id):
        operations.raise_if_rebuild_request_superseded(webspace_id, request_id)
        publish(webspace_id, publication.contract, launch_surfaces=publication.launch_surfaces)
        # Never use a newer request's ID for the result of an older apply.
        current_status_id = (
            str(operations.describe_webspace_rebuild_state(webspace_id).get("request_id") or "").strip() or None
        )
        if current_status_id == publication.status_request_id:
            operations.set_webspace_rebuild_status_if_current(
                webspace_id, publication.status_request_id, materialization=publication.materialization,
            )


def _strip_authored_review_candidate(value):
    """Reserve both metadata locations merged by the browser for Core's receipt."""
    if not isinstance(value, Mapping):
        return value
    result = value
    for level in (None, "schema"):
        owner = value.get(level) if level else value
        meta = owner.get("_adaos") if isinstance(owner, Mapping) else None
        if isinstance(meta, Mapping) and "reviewCandidate" in meta:
            clean = {**owner, "_adaos": {k: v for k, v in meta.items() if k != "reviewCandidate"}}
            result = {**result, level: clean} if level else clean
    return result


def _apply_component_metadata(
    value: Mapping[str, Any],
    *,
    component_type: str,
    component_id: str,
    version: str = "",
    source_authority: str = "",
    component_update: Mapping[str, Any] | None = None,
    application: Mapping[str, Any] | None = None,
    review_candidate: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    data = dict(_strip_authored_review_candidate(value))
    metadata = dict(data.get("_adaos") or {}) if isinstance(data.get("_adaos"), Mapping) else {}
    component = {
        "type": str(component_type or "").strip(),
        "id": str(component_id or "").strip(),
    }
    # Builder's selected materialization and a published channel notice are
    # independent axes. Recompute from the pinned stage so a previously
    # contaminated BETA projection also heals on the next rebuild.
    materialization = metadata.get("materialization")
    materialized_stage = None
    if (metadata.get("releaseStageSource") == "builder_materialization"
            and metadata.get("component") in (None, component)
            and isinstance(materialization, Mapping)):
        materialized_stage = {"prototype": "ALPHA", "automation": "ALPHA",
            "trial": "BETA", "publication": "STABLE"}.get(materialization.get("stage"))
    if materialized_stage:
        metadata["releaseStage"] = materialized_stage
    metadata["component"] = component
    metadata.pop("reviewCandidate", None)
    if review_candidate:
        metadata["reviewCandidate"] = dict(review_candidate)
    metadata.pop("application", None)
    if application:
        metadata["application"] = dict(application)
    if version:
        metadata["version"] = str(version)
        data["version"] = str(version)
    if source_authority:
        metadata["sourceAuthority"] = str(source_authority)
        data["source_authority"] = str(source_authority)
    if isinstance(component_update, Mapping) and component_update:
        update = dict(component_update)
        metadata["componentUpdate"] = update
        if not materialized_stage:
            metadata["releaseStage"] = str(update.get("stage") or "").strip() or None
        data["component_update"] = update
        data["release_stage"] = metadata["releaseStage"]
    else:
        metadata.pop("componentUpdate", None)
        if str(metadata.get("releaseStageSource") or "").strip() != "builder_materialization":
            metadata.pop("releaseStage", None)
            metadata.pop("releaseStageSource", None)
        data.pop("component_update", None)
        data.pop("release_stage", None)
    data["_adaos"] = metadata
    return data


def _merge_trial_and_ambient_skill_decls(
    trial_declarations: Any,
    ambient_declarations: Any,
) -> list[dict[str, Any]]:
    """Keep the candidate exact while preserving extensions owned by other apps."""

    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for source in (trial_declarations, ambient_declarations):
        if not isinstance(source, (list, tuple)):
            continue
        for raw in source:
            if not isinstance(raw, Mapping):
                continue
            item = dict(raw)
            skill = str(item.get("skill") or "").strip()
            node_id = str(item.get("node_id") or "").strip()
            key = (node_id, skill)
            if skill and key in seen:
                continue
            if skill:
                seen.add(key)
            merged.append(item)
    return merged


def _requires_addressed_ui_selection(ctx, identity: Mapping[str, Any] | None) -> bool:
    return bool(
        getattr(ctx, "application_registry_profile_required", False) and identity
        and identity.get("application_id") and identity.get("application_release_digest")
    )


def _selected_ui_authority(
    ctx, webspace_id, kind, component_id, *, workspace_is_dev=None, require_addressed=False,
):
    """UI follows this host's exact channel, never another host's legacy Trial."""
    from adaos.services.applications.runtime_selection import selected_application, selected_trial_exact
    authority = selected_application(ctx, webspace_id, kind, component_id,
        installed_compatibility=False, workspace_is_dev=workspace_is_dev, require_addressed=require_addressed)
    if authority is None or authority.runtime_root_ref == "workspace":
        return None, None
    provider = selected_trial_exact(ctx, webspace_id, authority.application_id,
        authority.release_digest, kind, component_id, workspace_classified=workspace_is_dev is not None)
    return authority, provider


def _selected_shared_skill_decls(runtime, operations, webspace_id, source_mode, declarations,
                                 *, required_skills: set[str] | None = None,
                                 workspace_is_dev: bool | None = None, require_addressed: bool = False):
    """Read shared UI from the host-selected immutable provider, without starting it."""
    # Only a local, selected immutable provider may mint this render receipt.
    # Mutable and member declarations can contain arbitrary application UI.
    if any("review_candidate" in decl for decl in declarations):
        declarations = [{k: v for k, v in decl.items() if k != "review_candidate"} for decl in declarations]
    if str(source_mode).strip().lower() == "dev":
        return declarations
    local_node = str(operations.local_node_id() or "")
    result = []
    selected_outputs = []
    for declaration in declarations:
        skill = str(declaration.get("skill") or "")
        node = str(declaration.get("node_id") or "")
        if declaration.get("ui_owner") != "shared" or (node and node != local_node):
            result.append(declaration)
            continue
        from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable
        from adaos.services.applications.runtime_channel import RuntimeChannelConflict

        try:
            authority, provider = _selected_ui_authority(runtime.ctx, webspace_id, "skill", skill,
                workspace_is_dev=workspace_is_dev, require_addressed=require_addressed)
            if provider is None:
                result.append(declaration)
                continue
            selected = _verified_shared_ui(runtime, provider, skill)
        except (TrialRuntimeUnavailable, RuntimeChannelConflict) as exc:
            if required_skills is None or skill in required_skills:
                raise
            # An ambient contribution is optional to this Application. Its
            # expired/fenced selected channel must neither break the host page
            # nor resurrect a same-named mutable Workspace declaration.
            logging.getLogger(__name__).info(
                "omitting unavailable ambient shared UI webspace=%s skill=%s reason=%s",
                webspace_id, skill, exc,
            )
            continue
        if not selected:
            # A selected release that removed this surface must not resurrect
            # the old Workspace declaration. Exact-source failures propagate.
            continue
        identity = provider.identity(skill)
        output = {**selected, "application_runtime": identity}
        source = getattr(authority, "source", None)
        if (local_node and source in {"local_trial", "stable_installation"} and identity.get("candidate_id")
                and identity.get("package_digest") and identity.get("release_digest") == authority.release_digest):
            output["review_candidate"] = {key: identity[key] for key in ("candidate_id", "release_digest", "package_digest")}
            output["review_candidate"].update(application_id=authority.application_id, source=source,
                                              webspace_id=webspace_id, node_id=local_node)
        result.append(output)
        selected_outputs.append((skill, output))
    if selected_outputs:
        from adaos.services.component_updates import ComponentUpdateService

        # One mutable notice cut for the actual local immutable providers.
        # Never annotate a member contribution or a different host's release.
        notices = ComponentUpdateService().current_component_metadata_batch(
            (("skill", skill) for skill, _ in selected_outputs),
            placement_webspace_id=webspace_id,
        )
        for skill, output in selected_outputs:
            notice = notices.get(("skill", skill))
            if notice:
                output["component_update"] = dict(notice)
    return result


class WebspaceResolutionService:
    def prepare_external_inputs(
        self,
        runtime: Any,
        operations: WebspaceResolutionOperations,
        webspace_id: str,
        scenario_id: str,
        *,
        source_mode: str,
        skill_decls: Any,
        skill_decls_fingerprint: str,
        materialization_identity: Mapping[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
        """Collect filesystem-backed Application inputs outside the owner loop."""

        from adaos.services.applications.runtime_selection import (
            application_workspace_is_dev,
            trial_launcher_entries,
            trial_launcher_icon_resources,
        )

        source_timings: dict[str, float] = {}
        stage_started = time.perf_counter()
        effective_decls = [
            dict(item) for item in skill_decls or () if isinstance(item, Mapping)
        ]
        effective_fingerprint = str(skill_decls_fingerprint or "").strip()
        effective_identity = dict(materialization_identity or {})
        require_addressed = _requires_addressed_ui_selection(runtime.ctx, effective_identity)
        scenario_content: dict[str, Any] | None = None
        verified_scenario_root = None
        # The workspace read normalizes the UI overlay. Share this classification
        # across the scenario and its providers within this materialization.
        workspace_is_dev = application_workspace_is_dev(runtime.ctx, webspace_id)
        trial_authority, trial = _selected_ui_authority(runtime.ctx, webspace_id, "scenario", scenario_id,
            workspace_is_dev=workspace_is_dev, require_addressed=require_addressed)
        if trial is not None:
            verified_scenario_root = trial.verified_source(trial.component("scenario", scenario_id))
            scenario_content = json.loads(
                (verified_scenario_root / "webui.json").read_text(encoding="utf-8")
            )
            effective_decls = _merge_trial_and_ambient_skill_decls(
                runtime._collect_skill_decls_from_root(trial.root / "skills"),
                _merge_trial_and_ambient_skill_decls(
                    effective_decls,
                    runtime._collect_skill_decls(mode=source_mode),
                ),
            )
            effective_identity |= {
                "webspace_id": webspace_id,
                "scenario_id": scenario_id,
                "revision": trial.candidate_id,
                "source_fingerprint": f"trial:{trial.release_digest}",
                "application_id": trial_authority.application_id,
                "application_release_digest": trial.release_digest,
            }
        source_timings["selected_ui"] = round((time.perf_counter() - stage_started) * 1000, 3)
        stage_started = time.perf_counter()
        required_skills = None
        if trial is not None:
            required_skills = {item.artifact_id for item in getattr(trial, "packages", ()) if item.kind == "skill"}
        elif str(source_mode).strip().lower() != "dev":
            from adaos.services.applications.runtime_selection import selected_application
            from adaos.services.applications.store import ApplicationStore

            # An installed release supplies the dependency scope even when
            # the desktop has no explicit runtime selection for this scenario.
            authority = selected_application(
                runtime.ctx, webspace_id, "scenario", scenario_id,
                installed_compatibility=True, workspace_is_dev=workspace_is_dev, require_addressed=require_addressed,
            )
            if authority is not None:
                store = ApplicationStore(Path(runtime.ctx.paths.state_dir()))
                required_skills = {
                    artifact_id for kind, artifact_id in store.release_component_keys(
                        authority.application_id, authority.release_digest,
                    ) if kind == "skill"
                }
        effective_decls = _selected_shared_skill_decls(
            runtime, operations, webspace_id, source_mode, effective_decls,
            required_skills=required_skills, workspace_is_dev=workspace_is_dev, require_addressed=require_addressed,
        )
        effective_fingerprint = operations.fingerprint_json_like(effective_decls)
        source_timings["shared_ui"] = round((time.perf_counter() - stage_started) * 1000, 3)
        stage_started = time.perf_counter()
        launchers = trial_launcher_entries(runtime.ctx, webspace_id)
        source_timings["launcher_metadata"] = round((time.perf_counter() - stage_started) * 1000, 3)
        stage_started = time.perf_counter()
        icons = trial_launcher_icon_resources(runtime.ctx, launchers)
        from adaos.services.applications.runtime_selection import presentation_metadata

        preview = effective_identity.get("preview")
        application = (
            preview.get("application") if isinstance(preview, Mapping)
            else presentation_metadata(runtime.ctx, webspace_id, "scenario", scenario_id, source_mode=source_mode)
        )
        source_timings["launcher_icons"] = round((time.perf_counter() - stage_started) * 1000, 3)
        return effective_decls, effective_fingerprint, {
            "prepared": True,
            "trial_active": trial is not None,
            "scenario_content": scenario_content,
            "verified_scenario_root": verified_scenario_root,
            "materialization_identity": effective_identity,
            "trial_apps": launchers,
            "trial_icon_resources": icons,
            "application": application,
            "source_stage_timings_ms": source_timings,
            "materialization": operations.scenario_materialization_contract(
                scenario_id,
                source_mode=source_mode,
                identity=effective_identity or None,
            ),
        }

    def collect_inputs(
        self,
        runtime: Any,
        operations: WebspaceResolutionOperations,
        ydoc: Any,
        webspace_id: str,
        *,
        materialization_identity: Mapping[str, Any] | None = None,
        scenario_id_override: str | None = None,
        skill_decls_override: Any = None,
        skill_decls_fingerprint_override: str | None = None,
        desktop_scenarios_override: Any = None,
        scenario_content_override: Mapping[str, Any] | None = None,
        external_inputs_override: Mapping[str, Any] | None = None,
    ) -> Any:
        collect_timings: Dict[str, float] = {}
        runtime._last_collect_inputs_timings_ms = None
        stage_started = time.perf_counter()
        ui_map = ydoc.get_map("ui")
        data_map = ydoc.get_map("data")
        registry_map = ydoc.get_map("registry")

        scenario_id = (
            str(scenario_id_override or "").strip()
            or str(ui_map.get("current_scenario") or "web_desktop").strip()
            or "web_desktop"
        )
        external_inputs = (
            dict(external_inputs_override)
            if isinstance(external_inputs_override, Mapping)
            and bool(external_inputs_override.get("prepared"))
            else None
        )
        trial_ambient_prepared = external_inputs is not None
        trial_active = bool(external_inputs and external_inputs.get("trial_active"))
        verified_scenario_root = external_inputs.get("verified_scenario_root") if external_inputs else None
        if external_inputs is not None:
            prepared_scenario_content = external_inputs.get("scenario_content")
            if isinstance(prepared_scenario_content, Mapping):
                scenario_content_override = prepared_scenario_content
            prepared_identity = external_inputs.get("materialization_identity")
            if isinstance(prepared_identity, Mapping):
                materialization_identity = dict(prepared_identity)
        else:
            trial_authority, trial = _selected_ui_authority(
                runtime.ctx, webspace_id, "scenario", scenario_id,
                require_addressed=_requires_addressed_ui_selection(runtime.ctx, materialization_identity),
            )
            trial_active = trial is not None
        if external_inputs is None and trial_active:
            ambient_skill_decls = skill_decls_override
            verified_scenario_root = trial.verified_source(trial.component("scenario", scenario_id))
            scenario_content_override = json.loads((verified_scenario_root / "webui.json").read_text(encoding="utf-8"))
            trial_skill_decls = runtime._collect_skill_decls_from_root(trial.root / "skills")
            if ambient_skill_decls is None:
                skill_decls_override = trial_skill_decls
            else:
                skill_decls_override = _merge_trial_and_ambient_skill_decls(
                    trial_skill_decls,
                    ambient_skill_decls,
                )
                trial_ambient_prepared = True
            skill_decls_fingerprint_override = operations.fingerprint_json_like(
                skill_decls_override
            )
            materialization_identity = dict(materialization_identity or {}) | {
                "webspace_id": webspace_id, "scenario_id": scenario_id,
                "revision": trial.candidate_id, "source_fingerprint": f"trial:{trial.release_digest}",
                "application_id": trial_authority.application_id,
                "application_release_digest": trial.release_digest,
            }
        scenarios_ui = operations.mapping_get(ui_map, "scenarios") or {}
        scenario_ui_entry = operations.read_node_scoped_scenario_entry(scenarios_ui, scenario_id)
        scenario_ui_application = operations.coerce_dict(scenario_ui_entry.get("application") or {})
        scenario_registry_map = operations.mapping_get(registry_map, "scenarios") or {}
        scenario_registry_entry = operations.read_node_scoped_scenario_entry(scenario_registry_map, scenario_id)
        scenario_data_map = operations.mapping_get(data_map, "scenarios") or {}
        scenario_data_entry = operations.read_node_scoped_scenario_entry(scenario_data_map, scenario_id)
        scenario_catalog = operations.coerce_dict(scenario_data_entry.get("catalog") or {})
        operations.record_timing(collect_timings, "collect_inputs_read_doc", stage_started)

        mode = "mixed"
        metadata: Dict[str, Any] = {}
        overlay_snapshot: Dict[str, Any] = {}
        stage_started = time.perf_counter()
        try:
            row = operations.workspace_index.get_workspace(webspace_id)
            if row:
                mode = row.effective_source_mode
                metadata = {
                    "title": row.title,
                    "kind": row.effective_kind,
                    "source_mode": row.effective_source_mode,
                    "home_scenario": row.effective_home_scenario,
                    "is_dev": row.is_dev,
                }
                if getattr(row, "has_ui_overlay", False):
                    overlay_snapshot = {
                        "installed": operations.coerce_dict(getattr(row, "installed_overlay", {}) or {}),
                        "pinnedWidgets": operations.normalize_overlay_widget_entries(
                            getattr(row, "pinned_widgets_overlay", []) or []
                        ),
                        "topbar": list(getattr(row, "topbar_overlay", []) or []),
                        "pageSchema": operations.coerce_dict(getattr(row, "page_schema_overlay", {}) or {}),
                        "iconOrder": list(getattr(row, "icon_order_overlay", []) or []),
                        "iconMediaOverrides": operations.coerce_dict(getattr(row, "desktop_overlay", {}).get("iconMediaOverrides") or {}),
                        "widgetOrder": list(getattr(row, "widget_order_overlay", []) or []),
                        "hiddenSections": list(getattr(row, "hidden_sections_overlay", []) or []),
                        "source": "workspace_manifest_overlay",
                    }
                    if getattr(row, "has_pinned_applications_overlay", False):
                        overlay_snapshot["pinnedApplications"] = list(
                            getattr(row, "pinned_applications_overlay", []) or []
                        )
        except Exception:
            mode = "mixed"
            metadata = {}
        operations.record_timing(collect_timings, "collect_inputs_manifest", stage_started)

        stage_started = time.perf_counter()
        if isinstance(scenario_content_override, Mapping) and scenario_content_override:
            scenario_app_ui, base_catalog, registry_entry, scenario_defaults = operations.extract_scenario_sections_from_content(
                scenario_content_override
            )
            scenario_source = "application_trial" if trial_active else "builder_preview_override"
            legacy_fallback = False
        else:
            scenario_app_ui, base_catalog, registry_entry, scenario_defaults, scenario_source, legacy_fallback = operations.resolve_scenario_sections_in_doc(
                ydoc,
                webspace_id=webspace_id,
                scenario_id=scenario_id,
                source_mode=mode,
            )
        operations.record_timing(collect_timings, "collect_inputs_scenario_sections", stage_started)
        if metadata:
            metadata = dict(metadata)
        metadata["scenario_source"] = scenario_source
        if external_inputs is not None:
            metadata["trial_apps"] = operations.clone_json_like(
                external_inputs.get("trial_apps") or []
            )
            metadata["trial_icon_resources"] = operations.clone_json_like(external_inputs.get("trial_icon_resources") or {})
        else:
            from adaos.services.applications.runtime_selection import trial_launcher_entries, trial_launcher_icon_resources

            metadata["trial_apps"] = trial_launcher_entries(runtime.ctx, webspace_id)
            metadata["trial_icon_resources"] = trial_launcher_icon_resources(runtime.ctx, metadata["trial_apps"])
        metadata["legacy_scenario_fallback"] = legacy_fallback
        preview = (materialization_identity or {}).get("preview")
        if isinstance(preview, Mapping):
            metadata["application"] = preview.get("application")
        elif external_inputs is not None:
            metadata["application"] = external_inputs.get("application")
        else:
            from adaos.services.applications.runtime_selection import presentation_metadata

            metadata["application"] = presentation_metadata(runtime.ctx, webspace_id, "scenario", scenario_id,
                                                             source_mode=mode)
        prepared_materialization = (
            external_inputs.get("materialization")
            if external_inputs is not None
            else None
        )
        metadata["materialization"] = (
            operations.clone_json_like(prepared_materialization)
            if isinstance(prepared_materialization, Mapping)
            else operations.scenario_materialization_contract(
                scenario_id,
                source_mode=mode,
                identity=materialization_identity,
            )
        )

        preserve_live_state = operations.preserve_live_state_on_rebuild_enabled()
        stage_started = time.perf_counter()
        if preserve_live_state:
            live_application = operations.coerce_live_branch_subset(
                effective_branch(ydoc, "ui", "application") or {},
                ("modals", "interfaces"),
            )
            live_catalog = operations.coerce_live_branch_subset(
                effective_branch(ydoc, "data", "catalog") or {},
                ("apps", "widgets"),
            )
            live_registry = operations.coerce_live_branch_subset(
                effective_branch(ydoc, "registry", "merged") or {},
                ("modals", "widgets"),
            )
            live_desktop = operations.coerce_live_branch_subset(
                effective_branch(ydoc, "data", "desktop") or {},
                ("installed", "topbar", "pageSchema", "pinnedWidgets", "pinnedApplications", "iconOrder", "widgetOrder", "hiddenSections"),
            )
            live_routing = operations.coerce_live_branch_subset(
                effective_branch(ydoc, "data", "routing") or {},
                ("routes",),
            )
        else:
            live_application = {}
            live_catalog = {}
            live_registry = {}
            live_desktop = {}
            live_routing = {}
        operations.record_timing(collect_timings, "collect_inputs_live_state", stage_started)

        stage_started = time.perf_counter()
        if skill_decls_override is None:
            try:
                runtime._last_skill_decls_fingerprint = ""
            except Exception:
                pass
            skill_decls = runtime._collect_skill_decls(mode=mode)
            skill_decls_fingerprint = str(getattr(runtime, "_last_skill_decls_fingerprint", "") or "").strip()
        else:
            skill_decls = [dict(item) for item in skill_decls_override if isinstance(item, Mapping)]
            if trial_active and not trial_ambient_prepared:
                try:
                    ambient_skill_decls = runtime._collect_skill_decls(mode=mode)
                except Exception:
                    operations.logger.warning(
                        "failed to collect ambient skill declarations for Trial materialization",
                        exc_info=True,
                    )
                    ambient_skill_decls = []
                skill_decls = _merge_trial_and_ambient_skill_decls(
                    skill_decls,
                    ambient_skill_decls,
                )
                skill_decls_fingerprint_override = None
            skill_decls_fingerprint = str(skill_decls_fingerprint_override or "").strip()
            if not skill_decls_fingerprint:
                skill_decls_fingerprint = operations.fingerprint_json_like(skill_decls)
            runtime._last_skill_decls_fingerprint = skill_decls_fingerprint
        operations.record_timing(collect_timings, "collect_inputs_skill_decls", stage_started)

        stage_started = time.perf_counter()
        desktop_scenarios = (
            [tuple(item) for item in desktop_scenarios_override]
            if desktop_scenarios_override is not None
            else runtime._list_desktop_scenarios(
                space=mode,
                webspace_id=webspace_id,
            )
        )
        operations.record_timing(collect_timings, "collect_inputs_desktop_scenarios", stage_started)
        runtime._last_collect_inputs_timings_ms = collect_timings

        # Resolver work continues in the materialization CPU executor.  Never
        # let thread-affine y_py values escape the owner loop through this
        # boundary: shallow ``dict(...)`` conversion can retain nested YMap or
        # YArray objects and make their parent YDoc finalize on the worker.
        detached_live_state = operations.coerce_dict(
            operations.clone_json_like(
                {
                    "application": live_application,
                    "catalog": live_catalog,
                    "registry": live_registry,
                    "desktop": live_desktop,
                    "routing": live_routing,
                }
            )
        )
        detached_skill_decls = operations.clone_json_like(skill_decls)

        return operations.resolver_inputs_type(
            webspace_id=webspace_id,
            scenario_id=str(scenario_id),
            source_mode=mode,
            metadata=operations.coerce_dict(operations.clone_json_like(metadata)),
            scenario_application=operations.coerce_dict(operations.clone_json_like(scenario_app_ui)),
            scenario_catalog=operations.coerce_dict(operations.clone_json_like(base_catalog)),
            scenario_registry=operations.coerce_dict(operations.clone_json_like(registry_entry)),
            overlay_snapshot=operations.coerce_dict(operations.clone_json_like(overlay_snapshot)),
            live_state=detached_live_state,
            compatibility_cache_presence={
                "scenario_ui_application": bool(scenario_ui_application),
                "scenario_registry_entry": bool(scenario_registry_entry),
                "scenario_catalog": bool(scenario_catalog),
            },
            skill_decls=[dict(item) for item in detached_skill_decls if isinstance(item, Mapping)]
            if isinstance(detached_skill_decls, list)
            else [],
            skill_decls_fingerprint=skill_decls_fingerprint,
            desktop_scenarios=desktop_scenarios,
            scenario_source=scenario_source,
            legacy_scenario_fallback=legacy_fallback,
            verified_scenario_root=verified_scenario_root,
            scenario_ydoc_defaults=operations.coerce_dict(operations.clone_json_like(scenario_defaults)),
        )


    def resolve(self, runtime: Any, operations: WebspaceResolutionOperations, inputs: Any) -> Any:
        scenario_id = str(inputs.scenario_id or "").strip() or "web_desktop"
        source_mode = str(inputs.source_mode or "").strip() or "mixed"
        scenario_application = operations.coerce_dict(inputs.scenario_application or {})
        scenario_desktop = operations.coerce_dict(scenario_application.get("desktop") or {})
        scenario_catalog = operations.coerce_dict(inputs.scenario_catalog or {})
        scenario_registry = operations.coerce_dict(inputs.scenario_registry or {})
        scenario_apps = [it for it in (scenario_catalog.get("apps") or []) if isinstance(it, Mapping)]
        scenario_widgets = [it for it in (scenario_catalog.get("widgets") or []) if isinstance(it, Mapping)]
        raw_scenario_resources = operations.coerce_dict(
            scenario_application.get("resources") or scenario_catalog.get("resources") or {}
        )
        scenario_resources: Dict[str, Any] = {}
        scenario_space = operations.scenario_loader_space(source_mode)
        try:
            scenario_dir = operations.scenarios_loader.scenario_root_for_space(scenario_id, scenario_space)
        except Exception:
            scenario_dir = None
        if inputs.scenario_source == "application_trial":
            from adaos.services.applications.runtime_selection import selected_trial, selected_trial_exact

            identity = (inputs.metadata.get("materialization", {}).get("identity", {})
                        if inputs.verified_scenario_root is not None else {})
            application_id = identity.get("application_id")
            release_digest = identity.get("application_release_digest")
            if inputs.verified_scenario_root is not None and application_id and release_digest:
                selected = selected_trial_exact(
                    runtime.ctx, inputs.webspace_id, application_id, release_digest, "scenario", scenario_id, fresh=True,
                )
            else:
                selected = selected_trial(runtime.ctx, inputs.webspace_id, "scenario", scenario_id)
            if selected is None:
                raise ValueError("Selected Trial disappeared before resource materialization")
            if inputs.verified_scenario_root is not None:
                if (
                    release_digest != selected.release_digest
                    or identity.get("revision") != selected.candidate_id
                ):
                    raise ValueError("Selected Trial changed during materialization")
                scenario_dir = inputs.verified_scenario_root
            elif raw_scenario_resources:
                scenario_dir = selected.verified_source(selected.component("scenario", scenario_id))
        # Semantic compiler sidecars are part of the selected source/package.
        # Project their exact display text refs without changing authored
        # WebUI or fetching mutable locale files for a historical Preview.
        source_page = operations.coerce_dict(scenario_desktop.get("pageSchema") or {})
        semantic_meta = operations.coerce_dict(operations.coerce_dict(source_page.get("meta") or {}).get("builder") or {})
        if (scenario_dir is not None and (inputs.scenario_source.startswith("loader:") or inputs.scenario_source == "application_trial")
                and str(semantic_meta.get("semantic_source") or "").startswith("adaos.webui.semantic.")
                and semantic_meta.get("semantic_digest")):
            from adaos.services.builder.semantic_locale_projection import read_semantic_locale_dictionaries, apply_display_localizations
            dictionaries = read_semantic_locale_dictionaries(Path(scenario_dir))
            if dictionaries:
                scenario_application = operations.coerce_dict(operations.clone_json_like(scenario_application))
                apply_display_localizations(scenario_application, dictionaries)
                scenario_desktop = operations.coerce_dict(scenario_application.get("desktop") or {})
        for key, value in raw_scenario_resources.items():
            token = str(key or "").strip()
            if token:
                scenario_resources[token] = operations.materialize_scenario_resource_descriptor(
                    token,
                    value,
                    scenario_id=scenario_id,
                    scenario_dir=scenario_dir,
                )
        base_registry_modals = [str(x) for x in (scenario_registry.get("modals") or [])]
        base_registry_widgets = [str(x) for x in (scenario_registry.get("widgets") or [])]

        skill_decls = list(inputs.skill_decls or [])
        scenario_updates = getattr(inputs, "scenario_component_updates", None)
        if scenario_updates is None:
            scenario_updates = read_scenario_component_updates(
                inputs.webspace_id, scenario_id, inputs.desktop_scenarios,
            )
        scenario_update = scenario_updates.get(scenario_id)
        try:
            scenario_manifest = operations.coerce_dict(
                operations.scenarios_loader.read_manifest(scenario_id, space=scenario_space)
            )
        except Exception:
            scenario_manifest = {}
        scenario_version = str(
            scenario_application.get("version")
            or inputs.metadata.get("scenario_version")
            or scenario_manifest.get("version")
            or ""
        ).strip()
        skill_apps: List[Dict[str, Any]] = []
        skill_widgets: List[Dict[str, Any]] = []
        skill_resources: Dict[str, Any] = {}
        skill_interfaces: Dict[str, Any] = {}
        skill_registry_modals: List[List[str]] = []
        skill_registry_widgets: List[List[str]] = []
        auto_widget_ids: set[str] = set()
        auto_app_ids: set[str] = set()
        active_remote_node_ids: set[str] = set()
        detached_remote_node_ids = operations.detached_member_node_ids()
        local_display = operations.node_display_from_config(operations.load_config())

        launchers: list[tuple[dict[str, Any], MaterializedLauncher]] = []
        local_launch_node = str(operations.local_node_id() or "")
        for decl in skill_decls:
            skill_name = decl.get("skill") or ""
            space = decl.get("space") or "default"
            node_id = str(decl.get("node_id") or "").strip()
            node_owned = operations.decl_is_node_owned(decl)
            if node_id and str(skill_name or "").strip().startswith("subnet.member."):
                active_remote_node_ids.add(node_id)
            decl_display = {
                "node_label": str(decl.get("node_label") or "").strip(),
                "node_compact_label": str(decl.get("node_compact_label") or "").strip(),
                "node_color": str(decl.get("node_color") or "").strip(),
                "node_index": decl.get("node_index"),
            }
            if not any(decl_display.values()):
                decl_display = local_display
            source = f"skill:{skill_name}"
            dev_flag = space == "dev"
            skill_version = str(decl.get("runtime_version") or decl.get("version") or "").strip()
            skill_source_authority = str(decl.get("source_authority") or "").strip()
            skill_update = (
                dict(decl.get("component_update"))
                if isinstance(decl.get("component_update"), Mapping)
                else None
            )
            reg = decl.get("registry") or {}
            modal_id_map = operations.node_scoped_modal_ids(reg, node_id=node_id) if node_owned else {}
            launch_source = local_immutable_ui_source(decl, local_launch_node)
            for app in decl.get("apps") or []:
                if isinstance(app, dict):
                    entry = operations.mark_entry(app, source=source, dev=dev_flag)
                    entry = _apply_component_metadata(
                        entry,
                        component_type="skill",
                        component_id=str(skill_name),
                        version=skill_version,
                        source_authority=skill_source_authority,
                        component_update=skill_update,
                    )
                    if node_owned and node_id:
                        entry = operations.apply_node_context_to_ui(entry, decl_display, node_id=node_id, modal_id_map=modal_id_map)
                    rendered = operations.apply_node_display_to_entry(entry, decl_display, node_id=node_id)
                    skill_apps.append(rendered)
                    if launch_source and app.get("launchModal") and rendered.get("launchModal"):
                        try:
                            launchers.append((rendered, MaterializedLauncher(
                                presentation_ref=str(app.get("id") or ""),
                                launcher_id=str(rendered.get("id") or ""),
                                modal_id=str(rendered.get("launchModal") or ""),
                                declared_modal_id=str(app["launchModal"]),
                                component_ref=launch_source[0],
                                ui_source_digest=launch_source[1],
                            )))
                        except ValueError:
                            # A malformed/nonstandard launcher can remain a
                            # compatibility view, but cannot issue this receipt.
                            pass
            for widget in decl.get("widgets") or []:
                if isinstance(widget, dict):
                    entry = operations.mark_entry(widget, source=source, dev=dev_flag)
                    entry = _apply_component_metadata(
                        entry,
                        component_type="skill",
                        component_id=str(skill_name),
                        version=skill_version,
                        source_authority=skill_source_authority,
                        component_update=skill_update,
                    )
                    if node_owned and node_id:
                        entry = operations.apply_node_context_to_ui(entry, decl_display, node_id=node_id, modal_id_map=modal_id_map)
                    skill_widgets.append(operations.apply_node_display_to_entry(entry, decl_display, node_id=node_id))
            raw_resources = decl.get("resources") if isinstance(decl.get("resources"), Mapping) else {}
            skill_source_path = str(decl.get("source_path") or "").strip() or None
            for key, value in raw_resources.items():
                token = str(key or "").strip()
                if token and token not in skill_resources:
                    skill_resources[token] = operations.materialize_skill_resource_descriptor(
                        token,
                        value,
                        skill_name=skill_name,
                        skill_dir=skill_source_path,
                    )
            raw_interface = decl.get("interface") if isinstance(decl.get("interface"), Mapping) else {}
            if raw_interface and skill_name:
                interface_copy = operations.clone_skill_ui_interface(raw_interface, skill=str(skill_name), source=source)
                if interface_copy:
                    skill_key = str(skill_name)
                    skill_interfaces[skill_key] = operations.merge_skill_ui_interfaces(
                        skill_interfaces.get(skill_key),
                        interface_copy,
                    )
            raw_interfaces = decl.get("interfaces") if isinstance(decl.get("interfaces"), Mapping) else {}
            for interface_skill, raw_skill_interface in raw_interfaces.items():
                interface_skill_name = str(interface_skill or "").strip()
                if not interface_skill_name or not isinstance(raw_skill_interface, Mapping):
                    continue
                interface_copy = operations.clone_skill_ui_interface(
                    raw_skill_interface,
                    skill=interface_skill_name,
                    source=f"skill:{interface_skill_name}",
                )
                if interface_copy:
                    skill_interfaces[interface_skill_name] = operations.merge_skill_ui_interfaces(
                        skill_interfaces.get(interface_skill_name),
                        interface_copy,
                    )
            mod_spec = reg.get("modals") or {}
            if isinstance(mod_spec, dict):
                skill_registry_modals.append([modal_id_map.get(str(k), str(k)) for k in mod_spec.keys()])
            else:
                skill_registry_modals.append([str(x) for x in mod_spec])
            wid_spec = reg.get("widgets") or {}
            if isinstance(wid_spec, dict):
                skill_registry_widgets.append([
                    operations.node_scoped_catalog_id(node_id, str(k)) if node_owned and node_id else str(k)
                    for k in wid_spec.keys()
                ])
            else:
                skill_registry_widgets.append([str(x) for x in wid_spec])
            for contrib in decl.get("contributions") or []:
                if not isinstance(contrib, dict):
                    continue
                ep = str(contrib.get("extensionPoint") or "")
                ctype = str(contrib.get("type") or "")
                cid = str(contrib.get("id") or "")
                auto = bool(contrib.get("autoInstall"))
                if not cid or not auto:
                    continue
                if ep == "desktop.widgets" and ctype == "widget":
                    auto_widget_ids.add(cid)
                if ep == "desktop.apps" and ctype == "app":
                    auto_app_ids.add(cid)

        merged_apps = [
            operations.apply_node_display_to_entry(
                _apply_component_metadata(
                    operations.mark_entry(it, source=f"scenario:{scenario_id}", dev=False),
                    component_type="scenario",
                    component_id=scenario_id,
                    version=scenario_version,
                    component_update=scenario_update,
                ),
                local_display,
                node_id=operations.local_node_id(),
            )
            for it in scenario_apps
        ]
        merged_widgets = [
            operations.apply_node_display_to_entry(
                _apply_component_metadata(
                    operations.mark_entry(it, source=f"scenario:{scenario_id}", dev=False),
                    component_type="scenario",
                    component_id=scenario_id,
                    version=scenario_version,
                    component_update=scenario_update,
                ),
                local_display,
                node_id=operations.local_node_id(),
            )
            for it in scenario_widgets
        ]

        extra_apps: List[Dict[str, Any]] = []
        trial_editions: dict[tuple[str, str, str], Mapping[str, Any]] = {}
        for trial_app in inputs.metadata.get("trial_apps", []):
            extra_apps.append(operations.apply_node_display_to_entry(
                operations.mark_entry(trial_app, source=f"scenario:{trial_app['scenario_id']}", dev=False),
                local_display, node_id=operations.local_node_id()))
            auto_app_ids.add(trial_app["id"])
            selection = trial_app.get("runtime_selection") or {}
            if trial_app.get("application_id") and selection.get("release_digest"):
                trial_editions[trial_app["scenario_id"], trial_app["application_id"], selection["release_digest"]] = trial_app
        for desktop_scenario in inputs.desktop_scenarios:
            sid, title = desktop_scenario[:2]
            icon = (
                str(desktop_scenario[2]).strip()
                if len(desktop_scenario) > 2 and str(desktop_scenario[2]).strip()
                else "apps-outline"
            )
            if sid == scenario_id:
                continue
            app_id = f"scenario:{sid}"
            application_id = desktop_scenario[4] if len(desktop_scenario) > 4 else None
            release_digest = desktop_scenario[5] if len(desktop_scenario) > 5 and source_mode != "dev" else None
            # The final launcher comes from the prepared Application catalog.
            # Carry the Beta presentation only when both owner reads attest the
            # same Application, entrypoint and release.
            trial = trial_editions.get((sid, application_id, release_digest)) or {}
            extra_apps.append(
                operations.apply_node_display_to_entry(
                    _apply_component_metadata(
                        operations.mark_entry(
                            {
                                "id": app_id,
                                "title": title,
                                "icon": icon,
                                **({"iconText": desktop_scenario[3]} if len(desktop_scenario) > 3 and desktop_scenario[3] else {}),
                                **({"application_id": application_id} if len(desktop_scenario) > 4 else {}),
                                **({"application_release_digest": release_digest} if release_digest else {}),
                                "scenario_id": sid,
                            },
                            source=f"scenario:{sid}",
                            dev=False,
                        ),
                        component_type="scenario",
                        component_id=sid,
                        version=str(trial.get("version") or ""),
                        component_update=trial.get("component_update") if trial else scenario_updates.get(str(sid)),
                    ),
                    local_display,
                    node_id=operations.local_node_id(),
                )
            )
            auto_app_ids.add(app_id)

        merged_apps = operations.merge_by_id(merged_apps + extra_apps + skill_apps)
        merged_widgets = operations.merge_by_id(merged_widgets + skill_widgets)
        merged_resources = {
            **operations.materialized_system_resource_descriptors(),
            **scenario_resources,
            **skill_resources,
            **inputs.metadata.get("trial_icon_resources", {}),
        }
        live_catalog = operations.coerce_dict((inputs.live_state or {}).get("catalog") or {})
        merged_apps = operations.preserve_live_remote_catalog_entries(
            merged_apps,
            current_items=live_catalog.get("apps"),
            active_remote_node_ids=active_remote_node_ids,
            detached_remote_node_ids=detached_remote_node_ids,
        )
        merged_apps = _application_scenario_launchers(
            merged_apps, extra_apps, operations.local_node_id(),
        )
        merged_widgets = operations.preserve_live_remote_catalog_entries(
            merged_widgets,
            current_items=live_catalog.get("widgets"),
            active_remote_node_ids=active_remote_node_ids,
            detached_remote_node_ids=detached_remote_node_ids,
        )
        supports_catalog_controls = operations.scenario_supports_catalog_controls(
            scenario_id,
            scenario_application,
        )
        default_modal_ids = ["scenario_switcher"]
        if supports_catalog_controls:
            default_modal_ids = ["apps_catalog", "widgets_catalog", *default_modal_ids]
        merged_registry = {
            "modals": operations.merge_registry_lists(
                base_registry_modals,
                skill_registry_modals + [default_modal_ids],
            ),
            "widgets": operations.merge_registry_lists(base_registry_widgets, skill_registry_widgets),
        }

        installed_current = operations.coerce_dict((inputs.overlay_snapshot or {}).get("installed") or {})
        overlay_has_pinned_widgets = "pinnedWidgets" in (inputs.overlay_snapshot or {})
        overlay_pinned_widgets = operations.normalize_overlay_widget_entries((inputs.overlay_snapshot or {}).get("pinnedWidgets"))
        overlay_has_pinned_applications = "pinnedApplications" in (inputs.overlay_snapshot or {})
        overlay_pinned_applications = operations.dedupe_str_list(
            (inputs.overlay_snapshot or {}).get("pinnedApplications")
        )
        overlay_icon_order = operations.dedupe_str_list((inputs.overlay_snapshot or {}).get("iconOrder"))
        overlay_widget_order = operations.dedupe_str_list((inputs.overlay_snapshot or {}).get("widgetOrder"))
        overlay_hidden_sections = operations.dedupe_str_list((inputs.overlay_snapshot or {}).get("hiddenSections"))
        scenario_pinned_widgets = operations.normalize_overlay_widget_entries(scenario_desktop.get("pinnedWidgets"))
        scenario_topbar = list(scenario_desktop.get("topbar") or []) if isinstance(scenario_desktop.get("topbar"), list) else []
        scenario_page_schema = operations.coerce_dict(scenario_desktop.get("pageSchema") or {})
        installed_with_auto = operations.merge_installed_with_auto(
            installed_current,
            auto_apps=auto_app_ids,
            auto_widgets=auto_widget_ids,
        )

        merged_modals_map: Dict[str, Any] = {}
        modal_sources: dict[str, tuple[str, str, str]] = {}
        base_modals_map = operations.coerce_dict(scenario_application.get("modals") or {})
        for key, value in base_modals_map.items():
            merged_modals_map[str(key)] = _strip_authored_review_candidate(value)
        for decl in skill_decls:
            reg = decl.get("registry") or {}
            mod_spec = reg.get("modals") or {}
            if not isinstance(mod_spec, dict):
                continue
            skill_name = str(decl.get("skill") or "").strip()
            node_id = str(decl.get("node_id") or "").strip()
            node_owned = operations.decl_is_node_owned(decl)
            decl_display = {
                "node_label": str(decl.get("node_label") or "").strip(),
                "node_compact_label": str(decl.get("node_compact_label") or "").strip(),
                "node_color": str(decl.get("node_color") or "").strip(),
                "node_index": decl.get("node_index"),
            }
            if not any(decl_display.values()):
                decl_display = local_display
            modal_id_map = operations.node_scoped_modal_ids(reg, node_id=node_id) if node_owned else {}
            launch_source = local_immutable_ui_source(decl, local_launch_node)
            for key, value in mod_spec.items():
                raw_token = str(key)
                token = modal_id_map.get(raw_token, raw_token)
                if token and token not in merged_modals_map:
                    if launch_source:
                        modal_sources[token] = (*launch_source, raw_token)
                    modal_def = (
                        operations.apply_node_context_to_ui(value, decl_display, node_id=node_id, modal_id_map=modal_id_map)
                        if node_owned and node_id
                        else value
                    )
                    merged_modals_map[token] = operations.mark_modal_def(
                        modal_def,
                        source=f"skill:{skill_name}" if skill_name else "skill:unknown",
                        skill=skill_name,
                        dev=str(decl.get("space") or "default").strip().lower() == "dev",
                    )
                    merged_modals_map[token] = _apply_component_metadata(
                        merged_modals_map[token],
                        component_type="skill",
                        component_id=skill_name,
                        version=str(decl.get("runtime_version") or decl.get("version") or "").strip(),
                        source_authority=str(decl.get("source_authority") or "").strip(),
                        review_candidate=decl.get("review_candidate"),
                        component_update=(
                            dict(decl.get("component_update"))
                            if isinstance(decl.get("component_update"), Mapping)
                            else None
                        ),
                    )

        if supports_catalog_controls and "apps_catalog" not in merged_modals_map:
            merged_modals_map["apps_catalog"] = {
                "title": "Available Apps",
                "load": dict(operations.deferred_off_focus_load),
                "schema": {
                    "id": "apps_catalog",
                    "load": dict(operations.deferred_off_focus_load),
                    "layout": {
                        "type": "single",
                        "areas": [{"id": "main", "role": "main"}],
                    },
                    "widgets": [
                        {
                            "id": "apps-list",
                            "type": "collection.grid",
                            "area": "main",
                            "title": "Apps",
                            "load": dict(operations.deferred_off_focus_load),
                            "dataSource": {
                                "kind": "y",
                                "path": "data/catalog/apps",
                            },
                            "actions": [
                                {
                                    "on": "select",
                                    "type": "callHost",
                                    "target": "desktop.toggleInstall",
                                    "params": {
                                        "type": "app",
                                        "id": "$event.id",
                                    },
                                }
                            ],
                        }
                    ],
                },
            }
        if supports_catalog_controls and "widgets_catalog" not in merged_modals_map:
            merged_modals_map["widgets_catalog"] = {
                "title": "Available Widgets",
                "load": dict(operations.deferred_off_focus_load),
                "schema": {
                    "id": "widgets_catalog",
                    "load": dict(operations.deferred_off_focus_load),
                    "layout": {
                        "type": "single",
                        "areas": [{"id": "main", "role": "main"}],
                    },
                    "widgets": [
                        {
                            "id": "widgets-list",
                            "type": "collection.grid",
                            "area": "main",
                            "title": "Widgets",
                            "load": dict(operations.deferred_off_focus_load),
                            "dataSource": {
                                "kind": "y",
                                "path": "data/catalog/widgets",
                            },
                            "actions": [
                                {
                                    "on": "select",
                                    "type": "callHost",
                                    "target": "desktop.toggleInstall",
                                    "params": {
                                        "type": "widget",
                                        "id": "$event.id",
                                    },
                                }
                            ],
                        }
                    ],
                },
            }

        live_application = operations.coerce_dict((inputs.live_state or {}).get("application") or {})
        merged_modals_map = operations.preserve_live_remote_modals(
            merged_modals_map,
            current_modals=live_application.get("modals"),
            active_remote_node_ids=active_remote_node_ids,
            detached_remote_node_ids=detached_remote_node_ids,
        )

        live_registry = operations.coerce_dict((inputs.live_state or {}).get("registry") or {})
        merged_registry["modals"] = operations.preserve_live_remote_registry_tokens(
            list(merged_registry.get("modals") or []),
            current_tokens=live_registry.get("modals"),
            active_remote_node_ids=active_remote_node_ids,
            detached_remote_node_ids=detached_remote_node_ids,
        )
        merged_registry["widgets"] = operations.preserve_live_remote_registry_tokens(
            list(merged_registry.get("widgets") or []),
            current_tokens=live_registry.get("widgets"),
            active_remote_node_ids=active_remote_node_ids,
            detached_remote_node_ids=detached_remote_node_ids,
        )

        app_with_modals: Dict[str, Any] = _apply_component_metadata(
            scenario_application,
            component_type="scenario",
            component_id=scenario_id,
            version=scenario_version,
            component_update=scenario_update,
            application=inputs.metadata.get("application"),
        )
        if merged_modals_map:
            app_with_modals["modals"] = merged_modals_map
        if merged_resources:
            app_with_modals["resources"] = merged_resources
        if skill_interfaces:
            merged_interfaces = operations.coerce_dict(app_with_modals.get("interfaces") or {})
            for key, value in skill_interfaces.items():
                interface_key = str(key)
                merged_interfaces[interface_key] = operations.merge_skill_ui_interfaces(
                    merged_interfaces.get(interface_key),
                    value,
                )
            app_with_modals["interfaces"] = merged_interfaces
        desktop_config = operations.coerce_dict(app_with_modals.get("desktop") or {})
        desktop_config["topbar"] = scenario_topbar
        desktop_config["pageSchema"] = _apply_component_metadata(
            scenario_page_schema,
            component_type="scenario",
            component_id=scenario_id,
            version=scenario_version,
            component_update=scenario_update,
            application=inputs.metadata.get("application"),
        )
        pinned_widgets_source = overlay_pinned_widgets if overlay_has_pinned_widgets else scenario_pinned_widgets
        desktop_config["pinnedWidgets"] = operations.refresh_pinned_widgets_from_catalog_entries(
            pinned_widgets_source,
            merged_widgets,
        )
        desktop_config["pinnedApplications"] = (
            list(overlay_pinned_applications)
            if overlay_has_pinned_applications
            else list(installed_with_auto.get("apps") or [])
        )
        desktop_config.pop("iconOrderPositions", None)
        desktop_config["iconOrder"] = list(overlay_icon_order)
        desktop_config["iconMediaOverrides"] = operations.coerce_dict((inputs.overlay_snapshot or {}).get("iconMediaOverrides") or {})
        desktop_config["widgetOrder"] = list(overlay_widget_order)
        desktop_config["hiddenSections"] = list(overlay_hidden_sections)
        app_with_modals["desktop"] = desktop_config
        webui_contract_issues = operations.validate_application_ui_contract(
            app_with_modals,
            source=f"webspace:{inputs.webspace_id}:ui.application",
        )
        if webui_contract_issues:
            diagnostics = operations.coerce_dict(app_with_modals.get("diagnostics") or {})
            diagnostics["webui_contract"] = {
                "schema": "adaos.ui.webui_contract.diagnostics.v1",
                "status": "invalid"
                if any(issue.level == "error" for issue in webui_contract_issues)
                else "warning",
                "issue_count": len(webui_contract_issues),
                "error_count": sum(1 for issue in webui_contract_issues if issue.level == "error"),
                "warning_count": sum(1 for issue in webui_contract_issues if issue.level == "warning"),
                "issues": [issue.to_dict() for issue in webui_contract_issues[:40]],
            }
            app_with_modals["diagnostics"] = diagnostics
            operations.log_webui_contract_issues(
                webui_contract_issues,
                webspace_id=inputs.webspace_id,
                source="webspace.materialization",
            )

        desktop_next = operations.coerce_dict((inputs.live_state or {}).get("desktop") or {})
        desktop_installed = operations.coerce_dict(desktop_next.get("installed") or {})
        desktop_installed["apps"] = list(installed_with_auto.get("apps") or [])
        desktop_installed["widgets"] = list(installed_with_auto.get("widgets") or [])
        desktop_next["installed"] = desktop_installed
        desktop_next["topbar"] = list(desktop_config.get("topbar") or [])
        desktop_next["pageSchema"] = operations.coerce_dict(desktop_config.get("pageSchema") or {})
        desktop_next["pinnedWidgets"] = list(desktop_config.get("pinnedWidgets") or [])
        desktop_next["pinnedApplications"] = list(
            desktop_config.get("pinnedApplications") or []
        )
        desktop_next.pop("iconOrderPositions", None)
        desktop_next["iconOrder"] = list(desktop_config.get("iconOrder") or [])
        desktop_next["iconMediaOverrides"] = operations.coerce_dict(desktop_config.get("iconMediaOverrides") or {})
        desktop_next["widgetOrder"] = list(desktop_config.get("widgetOrder") or [])
        desktop_next["hiddenSections"] = list(desktop_config.get("hiddenSections") or [])

        webio_dict = operations.merge_webio_receivers(skill_decls)

        routing_dict = operations.coerce_dict((inputs.live_state or {}).get("routing") or {})
        routes = routing_dict.get("routes")
        routing_dict = {**routing_dict, "routes": operations.coerce_dict(routes)}

        shared_catalog: dict[str, Any] = {
            "apps": [dict(it) for it in merged_apps],
            "widgets": [dict(it) for it in merged_widgets],
            "resources": operations.clone_json_like(merged_resources),
        }
        installed = {
            "apps": list(installed_with_auto.get("apps") or []),
            "widgets": list(installed_with_auto.get("widgets") or []),
        }
        if source_mode == "workspace":
            from adaos.services.applications.presentation import (
                shared_workspace_application_layout,
                shared_workspace_desktop_layout,
                shared_workspace_installed_layout,
                shared_workspace_launcher_catalog,
                shared_workspace_launcher_ids,
            )

            shared_catalog = shared_workspace_launcher_catalog(shared_catalog)
            shared_launchers = shared_workspace_launcher_ids(shared_catalog)
            app_with_modals = shared_workspace_application_layout(app_with_modals, shared_launchers)
            desktop_next = shared_workspace_desktop_layout(desktop_next, shared_launchers)
            installed = shared_workspace_installed_layout(installed, shared_launchers)

        resolved = operations.resolver_outputs_type(
            webspace_id=inputs.webspace_id,
            scenario_id=scenario_id,
            source_mode=source_mode,
            application=app_with_modals,
            catalog=shared_catalog,
            registry={
                "modals": list(merged_registry.get("modals") or []),
                "widgets": list(merged_registry.get("widgets") or []),
            },
            installed=installed,
            desktop=desktop_next,
            webio=webio_dict,
            routing=routing_dict,
            skill_decls=skill_decls,
            launch_surfaces=resolved_launch_surfaces(launchers, merged_apps, modal_sources),
            scenario_ydoc_defaults=operations.clone_json_like(inputs.scenario_ydoc_defaults),
        )
        return resolved


    def apply(
        self,
        runtime: Any,
        operations: WebspaceResolutionOperations,
        ydoc: Any,
        webspace_id: str,
        resolved: Any,
        *,
        inputs: Any | None = None,
        resolved_branch_fingerprints_override: Mapping[str, Any] | None = None,
        expected_request_id: str | None = None,
        force_selector_write: bool = False,
        defer_publication: bool = False,
        prepared_projection_branches: Mapping[str, Any] | None = None,
        invocation_profile_prepared: bool = False,
        prepared_invocation_profile: Mapping[str, Any] | None = None,
    ) -> None:
        runtime._last_projection_publication = None
        operations.raise_if_rebuild_request_superseded(webspace_id, expected_request_id)
        refresh_request = str(expected_request_id or "").startswith("refresh:")
        rebuild_status = (
            operations.describe_webspace_rebuild_state(webspace_id)
            if refresh_request or not expected_request_id else {}
        )
        if refresh_request and rebuild_status.get("scenario_id") != resolved.scenario_id:
            raise RuntimeError("runtime_refresh_target_changed")
        status_request_id = expected_request_id or (
            str(rebuild_status.get("request_id") or "").strip() or None
        )
        effective_inputs = inputs or operations.resolver_inputs_type(
            webspace_id=webspace_id,
            scenario_id=str(resolved.scenario_id or ""),
            source_mode=str(resolved.source_mode or ""),
        )
        ui_map = ydoc.get_map("ui")
        registry_map = ydoc.get_map("registry")
        runtime_map = ydoc.get_map("runtime")
        materialization_contract = operations.coerce_dict(effective_inputs.metadata.get("materialization") or {})
        if not materialization_contract:
            materialization_contract = operations.scenario_materialization_contract(
                resolved.scenario_id,
                source_mode=resolved.source_mode,
            )
        runtime_environment = dict(operations.runtime_environment_payload())
        runtime_environment["materialization"] = materialization_contract
        target_paths = operations.effective_branch_paths
        changed_paths: List[str] = []
        defaults_failed = False
        selector_changed = False
        selector_apply_mode = "not_attempted"
        phase_summaries: Dict[str, Dict[str, Any]] = {}
        phase_timings_ms: Dict[str, float] = {}
        branch_timings_ms: Dict[str, Dict[str, float]] = {}
        branch_apply_modes: Dict[str, str] = {}
        compatibility_presence = dict(effective_inputs.compatibility_cache_presence or {})
        resolved_branch_fingerprints = {
            str(key): str(value)
            for key, value in (resolved_branch_fingerprints_override or {}).items()
            if str(key).strip() and str(value or "").strip()
        }
        payload_fingerprint_paths = (
            path
            for path in operations.effective_branch_paths
            if path not in {"runtime.environment", "runtime.materialization"}
        )
        if not all(path in resolved_branch_fingerprints for path in payload_fingerprint_paths):
            fallback_fingerprints = operations.resolved_output_branch_fingerprints(resolved)
            for path, fingerprint in fallback_fingerprints.items():
                resolved_branch_fingerprints.setdefault(path, fingerprint)
        # A generation covers the server projection, not unrelated presence or
        # collaborative edits. Reuse it on idempotent same-payload rebuilds.
        identity = operations.coerce_dict(materialization_contract.get("identity") or {})
        projection_scenario = str(resolved.scenario_id or ui_map.get("current_scenario") or "").strip()
        shared_cut = None
        shared_context = getattr(effective_inputs, "shared_projection_context", None)
        application_metadata = effective_inputs.metadata.get("application")
        bound = navigation_target(webspace_id, expected_request_id) if expected_request_id and shared_context else None
        if (
            isinstance(shared_context, Mapping)
            and bound is not None and bound.release_expectation is not None
            and bound.scenario_id == projection_scenario
            and bound.release_expectation.matches(identity.get("application_id"), identity.get("application_release_digest"))
            and shared_context.get("navigation_id") == expected_request_id
            and isinstance(application_metadata, Mapping)
            and application_metadata.get("stage") == "stable"
            and application_metadata.get("id") == identity.get("application_id")
            and application_metadata.get("release_digest") == identity.get("application_release_digest")
        ):
            try:
                from adaos.services.application_registry_projection import ApplicationRegistryProjection

                state = Path(getattr(runtime.ctx, "authority_state_dir", None) or runtime.ctx.paths.state_dir())
                shared_cut = ApplicationRegistryProjection(state).navigation.shared_render_cut()
            except (OSError, RuntimeError, ValueError, AttributeError):
                # Unknown/changing policy cannot qualify cross-Application
                # retention. The target still follows its ordinary exact
                # admission and conservative projection path.
                pass
        scope = projection_scope(identity, resolved.source_mode,
                                 shared_context=shared_context, current_shared_cut=shared_cut)
        # Advertise only this rendered cut's selected exact launchers/page.
        # This is one APREG query over actual presentation refs, not a
        # per-widget authority lookup. Client-visible metadata is a hint
        # only; the issuer still consults the private resolver receipt.
        invocation_profile = (dict(prepared_invocation_profile)
                              if invocation_profile_prepared and prepared_invocation_profile is not None else None)
        launch_surfaces = getattr(resolved, "launch_surfaces", None)
        if (not invocation_profile_prepared and isinstance(launch_surfaces, list)
                and str(resolved.source_mode).lower() != "dev"
                and (launch_surfaces or (identity.get("application_id") and identity.get("application_release_digest")))):
            try:
                from adaos.services.application_registry_projection import ApplicationRegistryProjection

                state = Path(getattr(runtime.ctx, "authority_state_dir", None) or runtime.ctx.paths.state_dir())
                invocation_profile = ApplicationRegistryProjection(state).navigation.invocation_launch_profile(
                    webspace_id, projection_scenario, identity, launch_surfaces,
                )
            except (OSError, RuntimeError, ValueError, KeyError, AttributeError):
                # The new profile is an opt-in migration observation. Its
                # absence is not permission or a successful admission.
                logging.getLogger(__name__).debug("invocation launch profile unavailable webspace=%s", webspace_id)
        materialization_contract = dict(materialization_contract)
        materialization_contract.pop("invocation_context_profile", None)
        if invocation_profile is not None:
            materialization_contract["invocation_context_profile"] = invocation_profile
        payload_hash = operations.fingerprint_json_like({
            "scenario_id": resolved.scenario_id,
            "identity": identity,
            "branches": {key: value for key, value in resolved_branch_fingerprints.items()
                         if key not in {"runtime.environment", "runtime.materialization"}},
            **({"invocation_context_profile": invocation_profile} if invocation_profile is not None else {}),
            **({"scenario_ydoc_defaults": operations.fingerprint_json_like(resolved.scenario_ydoc_defaults)}
               if resolved.scenario_ydoc_defaults else {}),
        })
        previous_contract = operations.coerce_dict(runtime_map.get("materialization") or {})
        generation = (previous_contract.get("generation")
                      if previous_contract.get("payload_hash") == payload_hash else None)
        navigation_id = expected_request_id
        if refresh_request:
            navigation_id = rebuild_status["refresh_navigation_fence"]
        elif not navigation_id and not defer_publication:
            navigation_id = materialization_contract.get("navigation_id")
            if not navigation_id and previous_contract.get("scenario_id") == resolved.scenario_id:
                navigation_id = previous_contract.get("navigation_id")
        materialization_contract = dict(materialization_contract) | {
            "generation": generation or uuid.uuid4().hex,
            "payload_hash": payload_hash,
            "navigation_id": navigation_id,
            "complete": True,
        }
        runtime_environment["materialization"] = materialization_contract
        effective_inputs.metadata["materialization"] = materialization_contract
        resolved_branch_fingerprints["runtime.environment"] = operations.fingerprint_json_like(runtime_environment)
        # Keep a server-owned copy outside the browser-owned atomic
        # ``runtime.environment`` value. A stale tab can replace the whole
        # compatibility object during initial sync; startup validation must
        # still retain the exact scenario that was just materialized.
        resolved_branch_fingerprints["runtime.materialization"] = (
            operations.fingerprint_json_like(materialization_contract)
        )
        persisted_branch_fingerprints = operations.read_effective_branch_fingerprints(registry_map)

        def _materialization_snapshot(phase_name: str) -> dict[str, Any]:
            application = operations.coerce_dict(resolved.application or {})
            desktop = operations.coerce_dict(application.get("desktop") or {})
            modals = operations.coerce_dict(application.get("modals") or {})
            page_schema = operations.coerce_dict(desktop.get("pageSchema") or {})
            topbar = desktop.get("topbar") if isinstance(desktop.get("topbar"), list) else []
            page_widgets = page_schema.get("widgets") if isinstance(page_schema.get("widgets"), list) else []
            installed = operations.coerce_dict(resolved.installed or {})
            include_catalog = phase_name != "structure"
            return operations.build_materialization_snapshot(
                webspace_id=webspace_id,
                current_scenario=resolved.scenario_id,
                has_ui_application=bool(application),
                has_desktop_config=bool(desktop),
                has_desktop_page_schema=bool(page_schema),
                has_apps_catalog_modal="apps_catalog" in modals,
                has_widgets_catalog_modal="widgets_catalog" in modals,
                has_catalog_apps=include_catalog and isinstance(resolved.catalog.get("apps"), list),
                has_catalog_widgets=include_catalog and isinstance(resolved.catalog.get("widgets"), list),
                has_data_desktop=include_catalog and isinstance(resolved.desktop, Mapping),
                has_installed_apps=include_catalog and isinstance(installed.get("apps"), list),
                has_installed_widgets=include_catalog and isinstance(installed.get("widgets"), list),
                has_scenario_ui_application=bool(compatibility_presence.get("scenario_ui_application")),
                has_scenario_registry_entry=bool(compatibility_presence.get("scenario_registry_entry")),
                has_scenario_catalog=bool(compatibility_presence.get("scenario_catalog")),
                has_data_webio=include_catalog and isinstance(resolved.webio, Mapping),
                has_data_routing=include_catalog and isinstance(resolved.routing, Mapping),
                has_registry_merged=bool(resolved.registry),
                catalog_apps_count=len(resolved.catalog.get("apps") or []) if include_catalog else 0,
                catalog_widgets_count=len(resolved.catalog.get("widgets") or []) if include_catalog else 0,
                installed_apps_count=len(installed.get("apps") or []) if include_catalog else 0,
                installed_widgets_count=len(installed.get("widgets") or []) if include_catalog else 0,
                topbar_count=len(topbar),
                page_widget_count=len(page_widgets),
                rebuild_state=operations.describe_webspace_rebuild_state(webspace_id),
                required_branches=operations.normalize_materialization_required_branches(materialization_contract)
                or list(operations.default_materialization_required_branches),
                snapshot_source=f"semantic_rebuild:{phase_name}",
                stale=False,
            )

        def _write_runtime_state(txn: Any) -> None:
            for key, value in (("environment", runtime_environment), ("materialization", materialization_contract)):
                branch_started = time.perf_counter()
                path = f"runtime.{key}"
                changed, mode = operations.set_map_value_if_changed(runtime_map, txn, key, value)
                branch_timings_ms[path] = {"apply": operations.elapsed_ms(branch_started)}
                branch_apply_modes[path] = f"{'changed' if changed else 'unchanged'}:{mode}"
                if changed and path not in changed_paths:
                    changed_paths.append(path)

        def _publish_branch_fingerprints(txn: Any, fingerprints: dict[str, str]) -> None:
            operations.write_effective_branch_fingerprints(
                registry_map, txn, current=persisted_branch_fingerprints | fingerprints, updates=fingerprints,
            )

        def _mark_incomplete(txn: Any) -> None:
            # A y-py transaction commits even if an exception leaves its body.
            materialization_contract["complete"] = False
            _write_runtime_state(txn)
            _publish_branch_fingerprints(txn, {
                "runtime.environment": operations.fingerprint_json_like(runtime_environment),
                "runtime.materialization": operations.fingerprint_json_like(materialization_contract),
            })

        def _record_phase(name: str, paths: tuple[str, ...], started: float) -> None:
            changed = [path for path in paths if path in changed_paths]
            phase_summaries[name] = {
                "branch_count": len(paths),
                "changed_branches": len(changed),
                "unchanged_branches": len(paths) - len(changed),
                "failed_branches": 0,
                "changed_paths": changed,
                "branch_timings_ms": {path: branch_timings_ms[path] for path in paths},
                "branch_apply_modes": {path: branch_apply_modes[path] for path in paths},
            }
            phase_timings_ms[f"apply_{name}"] = operations.elapsed_ms(started)

        structure_branches = {"ui.application": resolved.application, "registry.merged": resolved.registry}
        interactive_branches = {
            "data.catalog": resolved.catalog,
            "data.installed": resolved.installed,
            "data.desktop": resolved.desktop,
            "data.webio": resolved.webio,
            "data.routing": resolved.routing,
        }
        combined_started = time.perf_counter()
        with _projection_request_commit(operations, webspace_id, expected_request_id), ydoc.begin_transaction() as txn:
            operations.raise_if_rebuild_request_superseded(webspace_id, expected_request_id)
            try:
                projections, node = open_projection(
                    ui_map, txn, projection_scenario, scope, retain=projection_can_be_retained(identity),
                )
                reuse_projection = (
                    scope is not None
                    and ui_map.get("current_scenario") != projection_scenario
                    and retained_projection_matches(
                        node, payload_hash, structure_branches | interactive_branches,
                        prepared=prepared_projection_branches,
                    )
                )
                phase_started = time.perf_counter()
                try:
                    runtime._apply_ydoc_defaults_in_txn(ydoc, txn, resolved.skill_decls)
                    if resolved.scenario_ydoc_defaults:
                        runtime._apply_scenario_ydoc_defaults_in_txn(ydoc, txn, resolved.scenario_ydoc_defaults)
                except Exception:
                    defaults_failed = True
                    operations.logger.warning("failed to apply ydoc_defaults for webspace=%s", webspace_id, exc_info=True)
                for phase, branches in (("structure", structure_branches), ("interactive", interactive_branches)):
                    operations.raise_if_rebuild_request_superseded(webspace_id, expected_request_id)
                    for path, value in branches.items():
                        branch_started = time.perf_counter()
                        changed = not reuse_projection and (
                            write_prepared_projection_branch(node, txn, path, prepared_projection_branches[path])
                            if prepared_projection_branches is not None
                            else write_projection_branch(node, txn, path, value)
                        )
                        branch_timings_ms[path] = {"apply": operations.elapsed_ms(branch_started)}
                        branch_apply_modes[path] = (
                            "retained:verified_projection" if reuse_projection
                            else "changed:projection_node" if changed else "retained:projection_node"
                        )
                        if changed:
                            changed_paths.append(path)
                    paths = tuple(branches)
                    if phase == "structure":
                        _write_runtime_state(txn)
                        paths += ("runtime.environment", "runtime.materialization")
                    _record_phase(phase, paths, phase_started)
                    phase_started = time.perf_counter()
                if defaults_failed:
                    _mark_incomplete(txn)
                else:
                    operations.raise_if_rebuild_request_superseded(webspace_id, expected_request_id)
                    if projection_scenario:
                        if force_selector_write:
                            selector_changed = ui_map.get("current_scenario") != projection_scenario
                            ui_map.set(txn, "current_scenario", projection_scenario)
                            selector_apply_mode = "reasserted"
                        else:
                            selector_changed, selector_apply_mode = operations.set_map_value_if_changed(
                                ui_map, txn, "current_scenario", projection_scenario,
                            )
                    commit_projection(ydoc, txn, projection_scenario, projections, node, payload_hash)
                    _publish_branch_fingerprints(txn, resolved_branch_fingerprints)
            except BaseException:
                _mark_incomplete(txn)
                raise
        phase_timings_ms["apply_combined_transaction"] = operations.elapsed_ms(combined_started)
        if not defaults_failed:
            detached_surfaces = None
            if isinstance(launch_surfaces, list) and str(resolved.source_mode).lower() != "dev":
                try:
                    detached_surfaces = json.loads(json.dumps(launch_surfaces, allow_nan=False))
                except (ValueError, TypeError):
                    # Preserve ordinary projection publication without
                    # promoting malformed launch facts to admission.
                    pass
            publication = MaterializationPublication(
                request_id=expected_request_id,
                status_request_id=status_request_id,
                contract=detach_projection_contract(materialization_contract),
                launch_surfaces=detached_surfaces,
                materialization=_materialization_snapshot("interactive"),
            )
            runtime._last_projection_publication = publication
            if not defer_publication:
                publish_materialization_observation(operations, webspace_id, publication)
            elif expected_request_id and detached_surfaces is not None:
                # The real YDoc transaction can already be visible to a
                # connected client. Record only the exact pending generation,
                # not a ready/launch receipt before the owner append.
                stage_navigation_generation(webspace_id, expected_request_id, publication.contract)

        runtime._last_apply_summary = {
            "branch_count": len(target_paths),
            "changed_branches": len(changed_paths),
            "unchanged_branches": len(target_paths) - len(changed_paths),
            "failed_branches": 0,
            "changed_paths": list(changed_paths),
            "defaults_failed": defaults_failed,
            "transaction_total": 1,
            "phases": phase_summaries,
            "branch_timings_ms": branch_timings_ms,
            "branch_apply_modes": branch_apply_modes,
            "selector_changed": bool(selector_changed),
            "selector_reasserted": selector_apply_mode == "reasserted",
            "selector_apply_mode": selector_apply_mode,
            "projection_layout": "by_scenario",
            "projection_retention_scope": "shared_workspace" if is_shared_projection_scope(scope) else "exact_target",
        }
        runtime._last_apply_phase_timings_ms = phase_timings_ms or None

