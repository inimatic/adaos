from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, TYPE_CHECKING
from collections.abc import Iterable, Mapping
from copy import deepcopy
import atexit
import asyncio
import base64
import hashlib
import inspect
import json
import logging
import os
import re
import secrets
import sys
import threading
import time

import y_py as Y

if TYPE_CHECKING:
    from adaos.services.applications.registry_navigation import ComponentCandidates, MaterializationReadCut
    from adaos.services.applications.runtime_selection import RuntimeAuthorityObservation
    from adaos.services.desktop_access import DesktopPrincipal
    from adaos.services.yjs.projection_convergence import InvocationPublicationCut

from adaos.domain.project_events import (
    BUILDER_CONTEXT_SELECTED,
    PROJECT_CONTENT_CHANGED,
    ProjectEventIdentity,
    legacy_project_event_topic,
)
from adaos.domain.application import ApplicationReleaseChanged, ApplicationReleaseExpectation, RuntimeSelection, SelectedRuntimeEdition
from adaos.services.agent_context import AgentContext, get_ctx
from adaos.services.capacity import get_local_skill_capacity
from adaos.services.node_config import load_config
from adaos.services.node_display import node_display_from_config, node_display_from_directory_node
from adaos.services.yjs.doc import (
    get_ydoc,
    async_get_ydoc,
    async_read_ydoc,
    mutate_live_room,
    try_read_live_map_value,
)
from adaos.services.scenarios import loader as scenarios_loader
from adaos.services.runtime_environment import runtime_environment_payload
from adaos.services.runtime_identity import runtime_shared_state_write_authorized
from adaos.services.runtime_executor import run_runtime_interactive
from adaos.services.browser_assets import (
    BrowserAssetPublishError,
    publish_scenario_resource_descriptor,
    publish_skill_resource_descriptor,
    publish_system_resource_descriptors,
)
from adaos.services.yjs.webspace import default_webspace_id
from adaos.services.workspaces import index as workspace_index
from adaos.services.workspaces.relations import BUILDER_SELF_HOST, relation_purpose_for_scenario
from adaos.services.yjs.scenario_projection import effective_branch
from adaos.services.yjs.store import get_ystore_for_webspace, ystore_write_metadata, ystore_write_metadata_sync
from adaos.services.yjs.bootstrap import ensure_webspace_seeded_from_scenario
from adaos.services.yjs.seed import SEED
from adaos.services.eventbus import emit
from adaos.services.webui_contract import (
    log_webui_contract_issues,
    validate_application_ui_contract,
)
from adaos.sdk.core.decorators import subscribe
from .node_data_scope import local_unscoped_data_path, node_scope_data_path, workspace_default_data_path
from .webspace_components import (
    BuilderPublicationOperations,
    WebspaceMaterializationOperations,
    RebuildOperations,
    WebspaceResolutionOperations,
    ScenarioSwitchOperations,
    WebspaceSkillCatalogOperations,
    WebspaceTaskSchedulingOperations,
    WebspaceRuntimeContainer,
    WebspaceEventOperations,
)
from .workflow_runtime import ScenarioWorkflowRuntime
from .webspace_components.materialization import capture_cpu_timings, source_preparation_timings
from .webspace_components.resolution import (
    MaterializationPublication, publish_materialization_observation, read_scenario_component_updates,
)

_log = logging.getLogger("adaos.scenario.webspace_runtime")
_WS_ID_RE = re.compile(r"[^a-zA-Z0-9-_]+")
_RUNTIME = WebspaceRuntimeContainer.create_default()
_SKILL_DECLS_CACHE_TTL_S = 300.0
_SKILL_SOURCE_FINGERPRINT_CACHE_TTL_S = 600.0


def _is_control_flow_base_exception(exc: BaseException) -> bool:
    return isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit, GeneratorExit))
_RESOLVED_WEBSPACE_CACHE_LIMIT = 16
_MATERIALIZED_WEBSPACE_CACHE_LIMIT = 8
_RESOLVER_POLICY_PROFILE = "resolver:4"
_LOCAL_NODE_DISPLAY_CACHE_TTL_S = 2.0
_LOCAL_NODE_DISPLAY_CONFIG_ID = 0


def _builder_publication_operations() -> BuilderPublicationOperations:
    # Build this adapter per call so compatibility tests and runtime patches of
    # facade-owned boundaries remain observable by the extracted coordinator.
    from adaos.services.builder.dev_dependencies import (
        prepare_dev_prototype_dependencies,
    )

    return BuilderPublicationOperations(
        canonical_materialization_identity=canonical_materialization_identity,
        clone_json_like=_clone_json_like,
        describe_webspace_operational_state=describe_webspace_operational_state,
        elapsed_ms=_elapsed_ms,
        logger=_log,
        payload_command_trace=_payload_command_trace,
        prepare_dev_prototype_dependencies=prepare_dev_prototype_dependencies,
        preflight_validated_scenario=_preflight_validated_scenario,
        rebuild_webspace_from_sources=rebuild_webspace_from_sources,
        reload_webspace_from_scenario=reload_webspace_from_scenario,
        resolve_rebuild_scenario_target=_resolve_rebuild_scenario_target,
        scenario_runtime_type=WebspaceScenarioRuntime,
        scenarios_loader=scenarios_loader,
        skill_sources_fingerprint_for_materialization=(
            _skill_sources_fingerprint_for_materialization
        ),
        workspace_index=workspace_index,
    )


def _selected_preview_inputs(
    webspace_id: str, scenario_id: str | None, *, include_trial: bool = True,
) -> dict[str, Any]:
    return _RUNTIME.builder_publication.selected_preview_inputs(
        webspace_id, scenario_id=scenario_id, operations=_builder_publication_operations(),
        include_trial=include_trial,
    )


def _event_operations() -> WebspaceEventOperations:
    return WebspaceEventOperations(
        default_webspace_id=default_webspace_id,
        rebuild_webspace=rebuild_webspace_from_sources,
        schedule_skill_runtime_rebuild=schedule_skill_runtime_rebuild,
        reload_publication_webspaces=reload_workspace_webspaces_for_publication,
        recover_removed_scenario=_recover_webspaces_after_scenario_removed,
    )


def _materialization_operations() -> WebspaceMaterializationOperations:
    return WebspaceMaterializationOperations(
        build_materialization_snapshot_from_resolved=_build_materialization_snapshot_from_resolved,
        clone_json_like=_clone_json_like,
        coerce_dict=_coerce_dict,
        copy_timing_map=_copy_timing_map,
        default_materialization_required_branches=_DEFAULT_MATERIALIZATION_REQUIRED_BRANCHES,
        describe_webspace_rebuild_state=describe_webspace_rebuild_state,
        effective_branch_paths=_EFFECTIVE_BRANCH_PATHS,
        finalize_timing_map=_finalize_timing_map,
        get_cached_materialized_worker_result=_get_cached_materialized_worker_result,
        get_ystore_for_webspace=get_ystore_for_webspace,
        materialization_worker_enabled=_materialization_worker_enabled,
        materialized_payload_inputs=_materialized_payload_inputs,
        normalize_materialization_required_branches=_normalize_materialization_required_branches,
        open_readonly_operational_ydoc=_open_readonly_operational_ydoc,
        open_rebuild_ydoc_session=_open_rebuild_ydoc_session,
        raise_if_rebuild_request_superseded=_raise_if_rebuild_request_superseded,
        record_timing=_record_timing,
        remember_materialized_worker_result=_remember_materialized_worker_result,
        resolved_outputs_from_cache_payload=_resolved_outputs_from_cache_payload,
        run_materialization_cpu=_run_materialization_cpu,
        run_materialization_sources=_run_materialization_sources,
        run_materialization_worker=_run_materialization_worker,
        scenario_materialization_contract=_scenario_materialization_contract,
        schedule_builder_ystore_snapshot_backup=_schedule_builder_ystore_snapshot_backup,
        set_map_value_if_changed=_set_map_value_if_changed,
        set_webspace_rebuild_status_if_current=_set_webspace_rebuild_status_if_current,
        ystore_write_metadata=ystore_write_metadata,
    )


def _task_scheduling_operations() -> WebspaceTaskSchedulingOperations:
    return WebspaceTaskSchedulingOperations(
        clone_json_like=_clone_json_like,
        complete_scenario_switch_rebuild=_complete_scenario_switch_rebuild,
        copy_timing_map=_copy_timing_map,
        derive_phase_timings=_derive_phase_timings,
        elapsed_ms=_elapsed_ms,
        is_control_flow_base_exception=_is_control_flow_base_exception,
        live_room_refresh_debounce_s=_live_room_refresh_debounce_s,
        live_room_refresh_stats=_live_room_refresh_stats,
        logger=_log,
        mark_member_snapshot_rebuild_dirty=_mark_member_snapshot_rebuild_dirty,
        member_snapshot_rebuild_request_id=_member_snapshot_rebuild_request_id,
        member_snapshot_rebuild_stats=_member_snapshot_rebuild_stats,
        pending_materialization_snapshot=_pending_materialization_snapshot,
        rebuild_webspace_from_sources=rebuild_webspace_from_sources,
        scenario_switch_background_route_yield_s=_scenario_switch_background_route_yield_s,
        scenario_switching=_RUNTIME.scenario_switching,
        scenario_workflow_runtime_type=ScenarioWorkflowRuntime,
        schedule_member_snapshot_rebuild=_schedule_member_snapshot_rebuild,
        seed_member_snapshot_ydoc_defaults=_seed_member_snapshot_ydoc_defaults,
        set_webspace_rebuild_status=_set_webspace_rebuild_status,
        set_webspace_rebuild_status_if_current=_set_webspace_rebuild_status_if_current,
        task_state=_RUNTIME.tasks,
        workflow_sync_debounce_s=_workflow_sync_debounce_s,
        workflow_sync_stats=_workflow_sync_stats,
    )


def _skill_catalog_operations(ctx: Any | None = None) -> WebspaceSkillCatalogOperations:
    return WebspaceSkillCatalogOperations(
        apply_node_context_to_ui=_apply_node_context_to_ui,
        apply_webui_load_hint=_apply_webui_load_hint,
        cache_state=_RUNTIME.cache,
        catalog_entry_is_foreign_relay=_catalog_entry_is_foreign_relay,
        clone_json_like=_clone_json_like,
        coerce_dict=_coerce_dict,
        detached_member_node_ids=_detached_member_node_ids,
        fingerprint_json_like=_fingerprint_json_like,
        get_local_skill_capacity=get_local_skill_capacity,
        load_config=lambda: _runtime_node_config(ctx),
        local_node_id=_local_node_id,
        logger=_log,
        looks_like_skill_ui_interface=_looks_like_skill_ui_interface,
        mark_modal_def=_mark_modal_def,
        member_device_inventory_display_map=_member_device_inventory_display_map,
        node_scope_data_path=node_scope_data_path,
        node_scoped_catalog_id=_node_scoped_catalog_id,
        node_scoped_data_path_node_id=_node_scoped_data_path_node_id,
        node_scoped_modal_ids=_node_scoped_modal_ids,
        normalize_webio_receiver=_normalize_webio_receiver,
        normalize_webui_modal_def=_normalize_webui_modal_def,
        remote_member_node_display=_remote_member_node_display,
        scenario_exists_for_switch=_scenario_exists_for_switch,
        scope_remote_catalog_entry_id=_scope_remote_catalog_entry_id,
        skill_decls_cache_ttl_s=_skill_decls_cache_ttl_s,
    )


def _resolution_operations(ctx: Any | None = None) -> WebspaceResolutionOperations:
    return WebspaceResolutionOperations(
        apply_node_context_to_ui=_apply_node_context_to_ui,
        apply_node_display_to_entry=_apply_node_display_to_entry,
        build_materialization_snapshot=_build_materialization_snapshot,
        clone_json_like=_clone_json_like,
        clone_skill_ui_interface=_clone_skill_ui_interface,
        merge_skill_ui_interfaces=_merge_skill_ui_interfaces,
        coerce_dict=_coerce_dict,
        coerce_live_branch_subset=_coerce_live_branch_subset,
        decl_is_node_owned=_decl_is_node_owned,
        dedupe_str_list=_dedupe_str_list,
        default_materialization_required_branches=_DEFAULT_MATERIALIZATION_REQUIRED_BRANCHES,
        deferred_off_focus_load=_DEFERRED_OFF_FOCUS_LOAD,
        describe_webspace_rebuild_state=describe_webspace_rebuild_state,
        detached_member_node_ids=_detached_member_node_ids,
        effective_branch_paths=_EFFECTIVE_BRANCH_PATHS,
        elapsed_ms=_elapsed_ms,
        extract_scenario_sections_from_content=_extract_scenario_sections_from_content,
        fingerprint_json_like=_fingerprint_json_like,
        load_config=lambda: _runtime_node_config(ctx),
        local_node_id=_local_node_id,
        log_webui_contract_issues=log_webui_contract_issues,
        logger=_log,
        mapping_get=_mapping_get,
        mark_entry=_mark_entry,
        mark_modal_def=_mark_modal_def,
        materialize_scenario_resource_descriptor=_materialize_scenario_resource_descriptor,
        materialize_skill_resource_descriptor=_materialize_skill_resource_descriptor,
        materialized_system_resource_descriptors=_materialized_system_resource_descriptors,
        merge_by_id=_merge_by_id,
        merge_installed_with_auto=_merge_installed_with_auto,
        merge_registry_lists=_merge_registry_lists,
        merge_webio_receivers=_merge_webio_receivers,
        node_display_from_config=_runtime_node_display_from_config,
        node_scoped_catalog_id=_node_scoped_catalog_id,
        node_scoped_modal_ids=_node_scoped_modal_ids,
        normalize_materialization_required_branches=_normalize_materialization_required_branches,
        normalize_overlay_widget_entries=_normalize_overlay_widget_entries,
        preserve_live_remote_catalog_entries=_preserve_live_remote_catalog_entries,
        preserve_live_remote_modals=_preserve_live_remote_modals,
        preserve_live_remote_registry_tokens=_preserve_live_remote_registry_tokens,
        preserve_live_state_on_rebuild_enabled=_preserve_live_state_on_rebuild_enabled,
        raise_if_rebuild_request_superseded=_raise_if_rebuild_request_superseded,
        read_effective_branch_fingerprints=_read_effective_branch_fingerprints,
        read_node_scoped_scenario_entry=_read_node_scoped_scenario_entry,
        record_timing=_record_timing,
        refresh_pinned_widgets_from_catalog_entries=_refresh_pinned_widgets_from_catalog_entries,
        resolved_output_branch_fingerprints=_resolved_output_branch_fingerprints,
        resolve_scenario_sections_in_doc=_resolve_scenario_sections_in_doc,
        resolver_inputs_type=WebspaceResolverInputs,
        resolver_outputs_type=WebspaceResolverOutputs,
        runtime_environment_payload=runtime_environment_payload,
        scenario_loader_space=_scenario_loader_space,
        scenario_materialization_contract=_scenario_materialization_contract,
        scenario_supports_catalog_controls=_scenario_supports_catalog_controls,
        scenarios_loader=scenarios_loader,
        set_map_value_if_changed=_set_map_value_if_changed,
        set_webspace_rebuild_status_if_current=_set_webspace_rebuild_status_if_current,
        validate_application_ui_contract=validate_application_ui_contract,
        write_effective_branch_fingerprints=_write_effective_branch_fingerprints,
        workspace_index=workspace_index,
    )


_EFFECTIVE_BRANCH_PATHS = (
    "ui.application",
    "data.catalog",
    "data.installed",
    "data.desktop",
    "data.webio",
    "data.routing",
    "registry.merged",
    "runtime.environment",
    "runtime.materialization",
)
_DEFAULT_MATERIALIZATION_REQUIRED_BRANCHES = (
    "ui.application",
    "ui.application.desktop.pageSchema",
    "data.catalog",
    "data.installed",
    "data.desktop",
    "data.webio",
    "data.routing",
    "registry.merged",
)


def _normalize_materialization_token(value: Any, *, fallback: str = "") -> str:
    token = str(value or "").strip()
    fallback_token = str(fallback or "").strip()
    if not token:
        token = fallback_token
    token = re.sub(r"[^a-zA-Z0-9_.-]+", "_", token)
    normalized = token.strip("._-")
    if normalized:
        return normalized
    return fallback_token


def _normalize_materialization_roles(value: Any) -> list[str]:
    if isinstance(value, str):
        raw_items: Iterable[Any] = value.split(",")
    elif isinstance(value, Iterable) and not isinstance(value, (bytes, bytearray, str, Mapping)):
        raw_items = value
    else:
        raw_items = []
    roles: list[str] = []
    seen: set[str] = set()
    for raw in raw_items:
        token = str(raw or "").strip().lower()
        if not token or token in seen:
            continue
        seen.add(token)
        roles.append(token)
    roles.sort()
    return roles


def canonical_materialization_identity(
    *,
    webspace_id: str,
    scenario_id: str,
    revision: str | None = None,
    source_fingerprint: str | None = None,
    user_id: str | None = None,
    roles: Any = None,
    policy_fingerprint: str | None = None,
    dependencies_fingerprint: str | None = None,
    application_id: str | None = None,
    application_release_digest: str | None = None,
    runtime_authority_digest: str | None = None,
    data_binding: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Build the access-scoped identity for a resolved effective view.

    This is deliberately safe to expose in diagnostics. Guests are normalized
    to ``user_id=guest`` so cached views cannot accidentally cross privilege
    boundaries when the caller does not provide authenticated identity.
    """
    webspace_token = _normalize_materialization_token(webspace_id, fallback="default")
    scenario_token = _normalize_materialization_token(scenario_id, fallback="web_desktop")
    revision_token = _normalize_materialization_token(revision, fallback="")
    source_token = _normalize_materialization_token(source_fingerprint, fallback="")
    user_token = _normalize_materialization_token(user_id, fallback="guest")
    if not user_token or user_token == "unknown":
        user_token = "guest"
    role_list = _normalize_materialization_roles(roles)
    roles_hash = hashlib.sha1(
        json.dumps(role_list, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]
    version_token = revision_token or source_token or "current"
    if revision_token and source_token:
        # Fingerprints often begin with "automation:sha256:". Truncating the
        # prefix makes different content at one revision share a cache identity.
        source_key = hashlib.sha256(source_token.encode("utf-8")).hexdigest()[:16]
        version_token = f"{revision_token}.{source_key}"
    policy_token = _normalize_materialization_token(policy_fingerprint, fallback="")
    dependencies_token = _normalize_materialization_token(dependencies_fingerprint, fallback="")
    application_token = str(application_id or "").strip()
    application_release_token = str(application_release_digest or "").strip()
    authority_token = str(runtime_authority_digest or "").strip()
    binding = dict(data_binding) if isinstance(data_binding, Mapping) else {}
    binding_profile = str(binding.get("profile_id") or "").strip()
    binding_mode = str(binding.get("mode") or "").strip()
    binding_fingerprint = str(binding.get("fingerprint") or "").strip()
    if any((binding_profile, binding_mode, binding_fingerprint)) and not all(
        (binding_profile, binding_mode, binding_fingerprint)
    ):
        raise ValueError(
            "Materialized data binding requires profile, mode, and fingerprint"
        )
    if bool(application_token) != bool(application_release_token):
        raise ValueError(
            "Application materialization identity requires both id and release digest"
        )
    if authority_token and (not application_token or not authority_token.startswith("sha256:")
                            or len(authority_token) != 71
                            or any(char not in "0123456789abcdef" for char in authority_token[7:])):
        raise ValueError("Application runtime authority requires an exact observation digest")
    key = f"{webspace_token}:{scenario_token}:{version_token}:{user_token}:roles-{roles_hash}"
    if policy_token:
        policy_hash = hashlib.sha256(policy_token.encode("utf-8")).hexdigest()[:16]
        key = f"{key}:policy-{policy_hash}"
    if dependencies_token:
        key = f"{key}:dependencies-{dependencies_token[:12]}"
    if application_token:
        application_hash = hashlib.sha1(
            f"{application_token}:{application_release_token}".encode("utf-8")
        ).hexdigest()[:12]
        key = f"{key}:application-{application_hash}"
    if authority_token:
        key = f"{key}:runtime-{authority_token[7:23]}"
    if binding_fingerprint:
        binding_hash = hashlib.sha1(
            f"{binding_profile}:{binding_mode}:{binding_fingerprint}".encode("utf-8")
        ).hexdigest()[:12]
        key = f"{key}:data-{binding_hash}"
    key_hash = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    return {
        "schema": "adaos.materialization.identity.v1",
        "key": key,
        "key_hash": key_hash,
        "webspace_id": webspace_token,
        "scenario_id": scenario_token,
        "revision": revision_token or None,
        "source_fingerprint": source_token or None,
        "user_id": user_token,
        "guest": user_token == "guest",
        "roles": role_list,
        "roles_hash": roles_hash,
        "policy_fingerprint": policy_token or None,
        "dependencies_fingerprint": dependencies_token or None,
        **(
            {
                "data_binding": {
                    "profile_id": binding_profile,
                    "mode": binding_mode,
                    "fingerprint": binding_fingerprint,
                }
            }
            if binding_fingerprint
            else {}
        ),
        **(
            {
                "application_id": application_token,
                "application_release_digest": application_release_token,
            }
            if application_token
            else {}
        ),
        **({"runtime_authority_digest": authority_token} if authority_token else {}),
    }


def _normalize_materialization_required_branches(value: Any) -> list[str]:
    if isinstance(value, Mapping):
        raw_items = value.get("required_branches")
        if raw_items is None:
            raw_items = value.get("requiredBranches")
    else:
        raw_items = value
    if isinstance(raw_items, str):
        raw_items = [item.strip() for item in raw_items.split(",")]
    if not isinstance(raw_items, Iterable) or isinstance(raw_items, (bytes, bytearray, str)):
        return []
    allowed_roots = {"ui", "data", "registry", "runtime"}
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in raw_items:
        token = str(raw or "").strip().replace("/", ".")
        parts = [part.strip() for part in token.split(".") if part.strip()]
        if len(parts) < 2 or parts[0] not in allowed_roots:
            continue
        path = ".".join(parts)
        if path in seen:
            continue
        seen.add(path)
        normalized.append(path)
    return normalized


def _scenario_materialization_contract(
    scenario_id: str | None,
    *,
    source_mode: str,
    identity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    token = str(scenario_id or "").strip()
    loader_space = _scenario_loader_space(source_mode)
    manifest: Mapping[str, Any] = {}
    if token:
        try:
            manifest = scenarios_loader.read_manifest(token, space=loader_space)
        except Exception:
            manifest = {}
    materialization = manifest.get("materialization") if isinstance(manifest, Mapping) else None
    required = _normalize_materialization_required_branches(materialization)
    source = "scenario_manifest"
    if not required:
        runtime = manifest.get("runtime") if isinstance(manifest, Mapping) else None
        yjs_runtime = runtime.get("yjs") if isinstance(runtime, Mapping) else None
        required = _normalize_materialization_required_branches(yjs_runtime)
        source = "runtime.yjs" if required else "default"
    if not required:
        required = list(_DEFAULT_MATERIALIZATION_REQUIRED_BRANCHES)
    return {
        "required_branches": required,
        "source": source,
        "scenario_id": token or None,
        **({"identity": dict(identity), "key": identity.get("key"), "key_hash": identity.get("key_hash")} if isinstance(identity, Mapping) else {}),
    }


def _member_snapshot_rebuild_min_interval_s() -> float:
    raw = str(os.getenv("ADAOS_MEMBER_SNAPSHOT_REBUILD_MIN_INTERVAL_S", "") or "").strip()
    if raw:
        try:
            return max(0.0, min(float(raw), 60.0))
        except Exception:
            pass
    return 5.0


def _skill_runtime_rebuild_debounce_s() -> float:
    raw = str(os.getenv("ADAOS_SKILL_RUNTIME_REBUILD_DEBOUNCE_S", "") or "").strip()
    if raw:
        try:
            return max(0.0, min(float(raw), 30.0))
        except Exception:
            pass
    return 1.5


def _skill_runtime_rebuild_stats(webspace_id: str) -> Dict[str, Any]:
    key = str(webspace_id or "").strip() or default_webspace_id()
    stats = _RUNTIME.tasks.get_record(_RUNTIME.tasks.SKILL_RUNTIME_STATS, key)
    if stats is None:
        stats = {
            "requested_total": 0,
            "scheduled_total": 0,
            "coalesced_total": 0,
            "completed_total": 0,
            "failed_total": 0,
            "disk_cache_removed_total": 0,
        }
        _RUNTIME.tasks.put_record(_RUNTIME.tasks.SKILL_RUNTIME_STATS, key, stats)
    return stats


def _merge_skill_runtime_rebuild_request(
    *,
    webspace_id: str,
    action: str,
    source_of_truth: str,
    reason: str,
) -> Dict[str, Any]:
    key = str(webspace_id or "").strip() or default_webspace_id()
    pending = _RUNTIME.tasks.get_record(_RUNTIME.tasks.SKILL_RUNTIME_PENDING, key)
    if pending is None:
        pending = {
            "webspace_id": key,
            "actions": [],
            "reasons": [],
            "source_of_truth": str(source_of_truth or "").strip() or "skill_runtime",
            "requested_at": time.time(),
            "updated_at": time.time(),
            "request_count": 0,
        }
        _RUNTIME.tasks.put_record(_RUNTIME.tasks.SKILL_RUNTIME_PENDING, key, pending)
    action_token = str(action or "").strip() or "skill_runtime_sync"
    reason_token = str(reason or "").strip() or action_token
    pending["request_count"] = int(pending.get("request_count") or 0) + 1
    pending["updated_at"] = time.time()
    if action_token not in list(pending.get("actions") or []):
        pending.setdefault("actions", []).append(action_token)
    if reason_token not in list(pending.get("reasons") or []):
        pending.setdefault("reasons", []).append(reason_token)
    return pending


def _coalesced_skill_runtime_action(actions: list[str]) -> str:
    normalized = [str(item or "").strip() for item in actions if str(item or "").strip()]
    unique = list(dict.fromkeys(normalized))
    if len(unique) == 1:
        return unique[0]
    if any(item in unique for item in {"skill_rollback_sync", "skill_uninstall_sync"}):
        return "skill_runtime_sync"
    if any(item == "skill_update_sync" for item in unique):
        return "skill_update_sync"
    if any(item == "skill_activation_sync" for item in unique):
        return "skill_activation_sync"
    return "skill_runtime_sync"


def schedule_skill_runtime_rebuild(
    *,
    webspace_id: str | None = None,
    action: str = "skill_runtime_sync",
    source_of_truth: str = "skill_runtime",
    reason: str = "",
) -> Dict[str, Any]:
    key = str(webspace_id or "").strip() or default_webspace_id()
    invalidate_webspace_materialization_cache(
        key,
        reason=reason or action,
        action=action,
        source_of_truth=source_of_truth,
        defer_disk=True,
    )
    stats = _skill_runtime_rebuild_stats(key)
    stats["requested_total"] = int(stats.get("requested_total") or 0) + 1
    pending = _merge_skill_runtime_rebuild_request(
        webspace_id=key,
        action=action,
        source_of_truth=source_of_truth,
        reason=reason or action,
    )
    existing = _RUNTIME.tasks.active_task(_RUNTIME.tasks.SKILL_RUNTIME, key)
    if existing is not None:
        stats["coalesced_total"] = int(stats.get("coalesced_total") or 0) + 1
        return {
            "scheduled": True,
            "mode": "coalesced",
            "webspace_id": key,
            "action": action,
            "source_of_truth": source_of_truth,
            "pending_count": int(pending.get("request_count") or 0),
            "task": existing.get_name(),
        }
    return _start_skill_runtime_rebuild_task(key, stats=stats, pending=pending)


def _start_skill_runtime_rebuild_task(
    webspace_id: str,
    *,
    stats: Dict[str, Any] | None = None,
    pending: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    key = str(webspace_id or "").strip() or default_webspace_id()
    stats = stats or _skill_runtime_rebuild_stats(key)
    pending = pending or _RUNTIME.tasks.get_record(_RUNTIME.tasks.SKILL_RUNTIME_PENDING, key) or {}
    stats["scheduled_total"] = int(stats.get("scheduled_total") or 0) + 1
    task = asyncio.create_task(
        _run_skill_runtime_rebuild_coalesced(key),
        name=f"skill-runtime-rebuild:{key}",
    )
    _RUNTIME.tasks.put_task(_RUNTIME.tasks.SKILL_RUNTIME, key, task)
    return {
        "scheduled": True,
        "mode": "coalesced",
        "webspace_id": key,
        "action": _coalesced_skill_runtime_action(list(pending.get("actions") or [])),
        "source_of_truth": str(pending.get("source_of_truth") or "skill_runtime"),
        "pending_count": int(pending.get("request_count") or 0),
        "task": task.get_name(),
    }


async def _run_skill_runtime_rebuild_coalesced(webspace_id: str) -> None:
    key = str(webspace_id or "").strip() or default_webspace_id()
    stats = _skill_runtime_rebuild_stats(key)
    try:
        while True:
            delay_s = _skill_runtime_rebuild_debounce_s()
            if delay_s > 0:
                await asyncio.sleep(delay_s)
            pending = _RUNTIME.tasks.pop_record(_RUNTIME.tasks.SKILL_RUNTIME_PENDING, key)
            if not pending:
                return
            actions = list(pending.get("actions") or [])
            reasons = list(pending.get("reasons") or [])
            action = _coalesced_skill_runtime_action(actions)
            source_of_truth = str(pending.get("source_of_truth") or "skill_runtime").strip() or "skill_runtime"
            request_count = int(pending.get("request_count") or 0)
            disk_drop_started = time.perf_counter()
            try:
                disk_removed = await asyncio.to_thread(
                    _drop_materialized_disk_cache_for_webspace,
                    key,
                )
            except Exception:
                disk_removed = 0
                stats["disk_cache_drop_failed_total"] = int(stats.get("disk_cache_drop_failed_total") or 0) + 1
                _log.warning(
                    "deferred materialization disk cache drop failed webspace=%s",
                    key,
                    exc_info=True,
                )
            stats["disk_cache_removed_total"] = int(stats.get("disk_cache_removed_total") or 0) + disk_removed
            stats["last_disk_cache_removed"] = disk_removed
            stats["last_disk_cache_drop_ms"] = _elapsed_ms(disk_drop_started)
            _log.info(
                "running coalesced skill runtime rebuild webspace=%s action=%s requests=%s actions=%s reasons=%s "
                "disk_cache_removed=%s disk_cache_drop_ms=%.3f",
                key,
                action,
                request_count,
                ",".join(str(item) for item in actions) or "-",
                ",".join(str(item) for item in reasons[:8]) or "-",
                disk_removed,
                stats["last_disk_cache_drop_ms"],
            )
            try:
                await rebuild_webspace_from_sources(
                    key,
                    action=action,
                    source_of_truth=source_of_truth,
                )
                stats["completed_total"] = int(stats.get("completed_total") or 0) + 1
            except Exception:
                stats["failed_total"] = int(stats.get("failed_total") or 0) + 1
                _log.warning(
                    "coalesced skill runtime rebuild failed webspace=%s action=%s",
                    key,
                    action,
                    exc_info=True,
                )
            if not _RUNTIME.tasks.has_record(_RUNTIME.tasks.SKILL_RUNTIME_PENDING, key):
                return
    finally:
        current = asyncio.current_task()
        _RUNTIME.tasks.pop_task(_RUNTIME.tasks.SKILL_RUNTIME, key, expected=current)
        if (
            _RUNTIME.tasks.has_record(_RUNTIME.tasks.SKILL_RUNTIME_PENDING, key)
            and _RUNTIME.tasks.active_task(_RUNTIME.tasks.SKILL_RUNTIME, key) is None
        ):
            _start_skill_runtime_rebuild_task(key)


def _member_snapshot_rebuild_request_id(*, webspace_id: str, node_id: str) -> str:
    webspace_token = str(webspace_id or "").strip() or default_webspace_id()
    node_token = str(node_id or "").strip() or "member"
    return f"member-snapshot-rebuild:{webspace_token}:{node_token}:{time.time_ns()}"


def _member_snapshot_desktop_material_fingerprint(node_id: str) -> str:
    try:
        from adaos.services.registry.subnet_directory import get_directory

        node = get_directory().get_node(str(node_id or "").strip()) or {}
    except Exception:
        return ""
    runtime_projection = node.get("runtime_projection") if isinstance(node.get("runtime_projection"), Mapping) else {}
    snapshot = runtime_projection.get("snapshot") if isinstance(runtime_projection.get("snapshot"), Mapping) else {}
    catalog = snapshot.get("desktop_catalog") if isinstance(snapshot.get("desktop_catalog"), Mapping) else {}
    if not catalog:
        return ""
    material = {
        "apps": catalog.get("apps") if isinstance(catalog.get("apps"), list) else [],
        "widgets": catalog.get("widgets") if isinstance(catalog.get("widgets"), list) else [],
        "registry": catalog.get("registry") if isinstance(catalog.get("registry"), Mapping) else {},
        "resources": catalog.get("resources") if isinstance(catalog.get("resources"), Mapping) else {},
        "interfaces": catalog.get("interfaces") if isinstance(catalog.get("interfaces"), Mapping) else {},
        "webio": catalog.get("webio") if isinstance(catalog.get("webio"), Mapping) else {},
        "ydoc_defaults": catalog.get("ydoc_defaults") if isinstance(catalog.get("ydoc_defaults"), Mapping) else {},
    }
    try:
        encoded = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    except Exception:
        return ""
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _member_snapshot_rebuild_stats(task_key: str) -> Dict[str, Any]:
    stats = _RUNTIME.tasks.get_record(_RUNTIME.tasks.MEMBER_SNAPSHOT_STATS, task_key)
    if stats is None:
        stats = {
            "requested_total": 0,
            "scheduled_total": 0,
            "coalesced_running_total": 0,
            "coalesced_interval_total": 0,
            "rerun_total": 0,
            "delayed_total": 0,
            "completed_total": 0,
            "last_reason": "",
            "last_requested_at": 0.0,
            "last_scheduled_at": 0.0,
            "last_completed_at": 0.0,
            "last_request_id": "",
            "current_request_id": "",
            "last_completed_request_id": "",
            "last_delayed_request_id": "",
        }
        _RUNTIME.tasks.put_record(_RUNTIME.tasks.MEMBER_SNAPSHOT_STATS, task_key, stats)
    return stats


def member_snapshot_rebuild_runtime_snapshot(*, limit: int = 25) -> Dict[str, Any]:
    items: list[Dict[str, Any]] = []
    now_ts = time.time()
    for task_key, raw_stats in _RUNTIME.tasks.record_items(_RUNTIME.tasks.MEMBER_SNAPSHOT_STATS):
        if not isinstance(raw_stats, dict):
            continue
        node_id, _, webspace_id = str(task_key or "").partition("\0")
        dirty = dict(_RUNTIME.tasks.get_record(_RUNTIME.tasks.MEMBER_SNAPSHOT_DIRTY, task_key) or {})
        task = _RUNTIME.tasks.get_task(_RUNTIME.tasks.MEMBER_SNAPSHOT, task_key)
        delayed = _RUNTIME.tasks.get_task(_RUNTIME.tasks.MEMBER_SNAPSHOT_DELAYED, task_key)
        last_requested_at = float(raw_stats.get("last_requested_at") or 0.0)
        last_completed_at = float(raw_stats.get("last_completed_at") or 0.0)
        items.append(
            {
                "task_key": task_key,
                "node_id": node_id or "member",
                "webspace_id": webspace_id or default_webspace_id(),
                "requested_total": int(raw_stats.get("requested_total") or 0),
                "scheduled_total": int(raw_stats.get("scheduled_total") or 0),
                "rerun_total": int(raw_stats.get("rerun_total") or 0),
                "completed_total": int(raw_stats.get("completed_total") or 0),
                "coalesced_running_total": int(raw_stats.get("coalesced_running_total") or 0),
                "coalesced_interval_total": int(raw_stats.get("coalesced_interval_total") or 0),
                "delayed_total": int(raw_stats.get("delayed_total") or 0),
                "last_reason": str(raw_stats.get("last_reason") or "").strip() or None,
                "last_request_id": str(raw_stats.get("last_request_id") or "").strip() or None,
                "current_request_id": str(raw_stats.get("current_request_id") or "").strip() or None,
                "last_completed_request_id": str(raw_stats.get("last_completed_request_id") or "").strip() or None,
                "last_delayed_request_id": str(raw_stats.get("last_delayed_request_id") or "").strip() or None,
                "last_requested_at": last_requested_at or None,
                "last_requested_age_s": round(max(0.0, now_ts - last_requested_at), 3) if last_requested_at > 0.0 else None,
                "last_completed_at": last_completed_at or None,
                "last_completed_age_s": round(max(0.0, now_ts - last_completed_at), 3) if last_completed_at > 0.0 else None,
                "active": bool(task is not None and not task.done()),
                "delayed_active": bool(delayed is not None and not delayed.done()),
                "dirty_pending": bool(dirty),
                "dirty_reason": str(dirty.get("last_reason") or "").strip() or None,
                "dirty_mode": str(dirty.get("last_mode") or "").strip() or None,
                "dirty_count": int(dirty.get("count") or 0),
                "dirty_requested_at": dirty.get("last_requested_at"),
                "dirty_request_id": str(dirty.get("last_request_id") or "").strip() or None,
                "correlation_id": (
                    str(raw_stats.get("current_request_id") or "").strip()
                    or str(dirty.get("last_request_id") or "").strip()
                    or str(raw_stats.get("last_request_id") or "").strip()
                    or None
                ),
            }
        )
    items.sort(
        key=lambda item: (
            0 if bool(item.get("active")) else 1,
            0 if bool(item.get("dirty_pending")) else 1,
            -int(item.get("requested_total") or 0),
            -float(item.get("last_requested_at") or 0.0),
            str(item.get("webspace_id") or ""),
        )
    )
    capped = items[: max(1, int(limit or 1))]
    return {
        "tracked_key_total": len(items),
        "active_total": sum(1 for item in items if bool(item.get("active"))),
        "delayed_total": sum(1 for item in items if bool(item.get("delayed_active"))),
        "dirty_total": sum(1 for item in items if bool(item.get("dirty_pending"))),
        "items": capped,
    }


def _member_snapshot_rebuild_reason(evt: Any, payload: Any) -> str:
    event_type = str(
        getattr(evt, "type", "")
        or (payload.get("type") if isinstance(payload, Mapping) else "")
        or "subnet.member.snapshot.changed"
    ).strip()
    source = str(
        getattr(evt, "source", "")
        or (payload.get("source") if isinstance(payload, Mapping) else "")
        or ""
    ).strip()
    if source:
        return f"{event_type}:{source}"
    return event_type


def _mark_member_snapshot_rebuild_dirty(*, task_key: str, reason: str, mode: str, request_id: str | None = None) -> None:
    dirty = _RUNTIME.tasks.get_record(_RUNTIME.tasks.MEMBER_SNAPSHOT_DIRTY, task_key)
    if dirty is None:
        dirty = {
            "count": 0,
            "last_reason": "",
            "last_mode": "",
            "last_requested_at": 0.0,
            "last_request_id": "",
        }
    dirty["count"] = int(dirty.get("count") or 0) + 1
    dirty["last_reason"] = str(reason or "").strip() or "subnet.member.snapshot.changed"
    dirty["last_mode"] = str(mode or "").strip() or "coalesced"
    dirty["last_requested_at"] = time.time()
    dirty["last_request_id"] = str(request_id or "").strip() or str(dirty.get("last_request_id") or "").strip()
    _RUNTIME.tasks.put_record(_RUNTIME.tasks.MEMBER_SNAPSHOT_DIRTY, task_key, dirty)
    stats = _member_snapshot_rebuild_stats(task_key)
    if mode == "task_running":
        stats["coalesced_running_total"] = int(stats.get("coalesced_running_total") or 0) + 1
    else:
        stats["coalesced_interval_total"] = int(stats.get("coalesced_interval_total") or 0) + 1
    stats["last_reason"] = dirty["last_reason"]
    stats["last_requested_at"] = dirty["last_requested_at"]
    stats["last_request_id"] = str(dirty.get("last_request_id") or "").strip()


def _schedule_member_snapshot_rebuild_delayed(
    *,
    webspace_id: str,
    node_id: str,
    delay_s: float,
    reason: str,
    request_id: str | None = None,
) -> None:
    task_key = f"{str(node_id or '').strip()}\0{str(webspace_id or '').strip()}"
    existing = _RUNTIME.tasks.active_task(_RUNTIME.tasks.MEMBER_SNAPSHOT_DELAYED, task_key)
    if existing is not None:
        return
    delayed_request_id = str(request_id or "").strip() or _member_snapshot_rebuild_request_id(
        webspace_id=webspace_id,
        node_id=node_id,
    )
    stats = _member_snapshot_rebuild_stats(task_key)
    stats["last_delayed_request_id"] = delayed_request_id

    async def _runner() -> None:
        try:
            await asyncio.sleep(max(0.0, float(delay_s)))
            if not _RUNTIME.tasks.has_record(_RUNTIME.tasks.MEMBER_SNAPSHOT_DIRTY, task_key):
                return
            current = _RUNTIME.tasks.active_task(_RUNTIME.tasks.MEMBER_SNAPSHOT, task_key)
            if current is not None:
                return
            _RUNTIME.tasks.put_record(_RUNTIME.tasks.MEMBER_SNAPSHOT_LAST_AT, task_key, time.monotonic())
            stats = _member_snapshot_rebuild_stats(task_key)
            stats["delayed_total"] = int(stats.get("delayed_total") or 0) + 1
            dirty = _RUNTIME.tasks.get_record(_RUNTIME.tasks.MEMBER_SNAPSHOT_DIRTY, task_key) or {}
            delayed_reason = str(dirty.get("last_reason") or reason or "").strip() or "subnet.member.snapshot.changed"
            _schedule_member_snapshot_rebuild(
                webspace_id=webspace_id,
                node_id=node_id,
                reason=f"{delayed_reason}:delayed",
                request_id=str(dirty.get("last_request_id") or delayed_request_id),
            )
        finally:
            _RUNTIME.tasks.pop_task(
                _RUNTIME.tasks.MEMBER_SNAPSHOT_DELAYED,
                task_key,
                expected=task,
            )

    task = asyncio.create_task(
        _runner(),
        name=f"member-snapshot-rebuild-delayed:{webspace_id}:{node_id}",
    )
    _RUNTIME.tasks.put_task(_RUNTIME.tasks.MEMBER_SNAPSHOT_DELAYED, task_key, task)


def _webspace_runtime_async_write_meta(*, root_names: list[str], source: str):
    return ystore_write_metadata(
        root_names=root_names,
        source=source,
        owner="core:webspace_runtime",
        channel="core.webspace_runtime.async",
    )


def _webspace_runtime_sync_write_meta(*, root_names: list[str], source: str):
    return ystore_write_metadata_sync(
        root_names=root_names,
        source=source,
        owner="core:webspace_runtime",
        channel="core.webspace_runtime.sync",
    )
_RUNTIME_META_EFFECTIVE_BRANCH_FINGERPRINTS_KEY = "effective_branch_fingerprints"
_MATERIALIZED_PAYLOAD_BRANCH_FINGERPRINTS_KEY = "branch_fingerprints"
_WEBUI_LOAD_PHASES = frozenset({"eager", "visible", "interaction", "deferred"})
_WEBUI_LOAD_FOCUS = frozenset({"primary", "supporting", "off_focus", "background"})
_WEBUI_READINESS_STATES = frozenset({"pending_structure", "first_paint", "interactive", "hydrating", "ready", "degraded"})
_DEFERRED_OFF_FOCUS_LOAD = {
    "structure": "interaction",
    "data": "deferred",
    "focus": "off_focus",
    "offFocusReadyState": "hydrating",
}


def _reload_dedupe_window_s() -> float:
    raw = str(os.getenv("ADAOS_WEBSPACE_RECOVERY_DEDUPE_WINDOW_S") or "").strip()
    if not raw:
        return 1.5
    try:
        value = float(raw)
    except Exception:
        return 1.5
    if value < 0.0:
        return 0.0
    if value > 30.0:
        return 30.0
    return value


def _reload_pending_stale_after_s() -> float:
    raw = str(os.getenv("ADAOS_WEBSPACE_RECOVERY_PENDING_STALE_AFTER_S") or "").strip()
    if not raw:
        return 10.0
    try:
        value = float(raw)
    except Exception:
        return 10.0
    if value < 0.0:
        return 0.0
    if value > 300.0:
        return 300.0
    return value


def _reload_command_dedupe_ttl_s() -> float:
    raw = str(os.getenv("ADAOS_WEBSPACE_RECOVERY_COMMAND_DEDUPE_TTL_S") or "").strip()
    if not raw:
        return 300.0
    try:
        value = float(raw)
    except Exception:
        return 300.0
    if value < 0.0:
        return 0.0
    if value > 3600.0:
        return 3600.0
    return value


def _project_scenario_timeout_s() -> float:
    raw = str(os.getenv("ADAOS_WEBSPACE_PROJECT_SCENARIO_TIMEOUT_S") or "").strip()
    if not raw:
        return 6.0
    try:
        value = float(raw)
    except Exception:
        return 6.0
    if value < 0.0:
        return 0.0
    if value > 120.0:
        return 120.0
    return value


def _normalize_optional_token(value: Any) -> str | None:
    if value is None:
        return None
    token = str(value).strip()
    return token or None


def _runtime_node_config(ctx: Any | None = None) -> Any | None:
    """Return the bootstrap-owned config snapshot without touching storage.

    Webspace resolution runs on the asyncio event-loop thread.  Calling
    ``load_config`` from this path can perform several Windows filesystem
    probes and stall every API connection sharing that loop.  Bootstrap owns
    the live config snapshot, so resolution must consume that authority rather
    than re-read its persistence representation.
    """

    if ctx is None:
        try:
            ctx = get_ctx()
        except Exception:
            return None
    conf = getattr(ctx, "config", None)
    if conf is not None:
        return conf
    # Lightweight compatibility contexts used by synchronous tooling and
    # tests do not own a bootstrap snapshot.  The real AgentContext must never
    # fall back to filesystem I/O from webspace resolution.
    if not isinstance(ctx, AgentContext):
        try:
            return load_config()
        except Exception:
            return None
    return None


def _node_id_from_runtime_config(conf: Any | None) -> str:
    if conf is not None:
        node_id = str(getattr(conf, "node_id", "") or "").strip()
        if node_id:
            return node_id
        nested = str(getattr(getattr(conf, "node_settings", None), "id", "") or "").strip()
        if nested:
            return nested
    return "hub"


def _local_node_id() -> str:
    return _node_id_from_runtime_config(_runtime_node_config())


def _local_node_label() -> str:
    return str(_local_node_display().get("node_label") or "").strip() or _local_node_id()


def _node_display_for_runtime_config(conf: Any | None) -> dict[str, Any]:
    global _LOCAL_NODE_DISPLAY_CONFIG_ID

    config_id = id(conf) if conf is not None else 0
    cached_at, cached = _RUNTIME.cache.get_local_node_display()
    now = time.monotonic()
    if (
        cached
        and config_id == _LOCAL_NODE_DISPLAY_CONFIG_ID
        and (now - cached_at) <= _LOCAL_NODE_DISPLAY_CACHE_TTL_S
    ):
        return dict(cached)
    try:
        display = node_display_from_config(conf) if conf is not None else {}
    except Exception:
        display = {}
    if not display:
        display = {
            "node_label": _node_id_from_runtime_config(conf),
            "node_compact_label": "N0",
            "node_index": 0,
            "node_color": "",
        }
    _LOCAL_NODE_DISPLAY_CONFIG_ID = config_id
    _RUNTIME.cache.put_local_node_display(now, display)
    return dict(display)


def _local_node_display() -> dict[str, Any]:
    return _node_display_for_runtime_config(_runtime_node_config())


def _runtime_node_display_from_config(conf: Any) -> dict[str, Any]:
    """Compatibility adapter backed by the cached runtime display snapshot."""

    return _node_display_for_runtime_config(conf)


_HOME_SCENARIO_REF_UNSET = object()


@dataclass(slots=True)
class WebUIRegistryEntry:
    """
    Effective UI model snapshot for a single webspace after merging:

      - scenario-projected catalog/registry,
      - skill contributions from webui.json,
      - auto-installed items and current desktop overlay state.
    """

    scenario_id: str
    apps: List[Dict[str, Any]] = field(default_factory=list)
    widgets: List[Dict[str, Any]] = field(default_factory=list)
    registry_modals: List[str] = field(default_factory=list)
    registry_widgets: List[str] = field(default_factory=list)
    installed: Dict[str, List[str]] = field(default_factory=lambda: {"apps": [], "widgets": []})


@dataclass(slots=True)
class WebspaceInfo:
    """
    Lightweight snapshot of a webspace entry used by higher-level services
    and SDK helpers. The catalog also identifies registered Builder previews.
    """

    id: str
    title: str
    created_at: int
    kind: str = "workspace"
    home_scenario: str = "web_desktop"
    home_scenario_ref: dict[str, Any] | None = None
    source_mode: str = "workspace"
    node_id: str = "hub"
    node_label: str = "hub"
    node_compact_label: str | None = None
    node_index: int | None = None
    node_color: str | None = None
    is_dev: bool = False
    current_scenario: str | None = None
    stored_home_scenario_exists: bool | None = None
    home_scenario_exists: bool | None = True
    current_scenario_exists: bool | None = None
    degraded: bool = False
    validation_reason: str | None = None
    recommended_action: str | None = None
    preview_purpose: str | None = None


@dataclass(slots=True)
class WebspaceOperationalState:
    """
    Lightweight operational view of a webspace that combines persistent
    manifest metadata with the current live scenario selection from Yjs.

    ``stored_home_scenario`` preserves whether the manifest explicitly stores
    a home scenario. This matters for legacy spaces, where reload/reset should
    still be able to fall back to ``ui.current_scenario`` instead of forcing
    ``web_desktop`` semantics too early.
    """

    webspace_id: str
    title: str
    kind: str
    source_mode: str
    is_dev: bool
    stored_home_scenario: str | None
    effective_home_scenario: str
    home_scenario_ref: dict[str, Any] | None
    current_scenario: str | None
    stored_home_scenario_exists: bool | None = None
    home_scenario_exists: bool = True
    current_scenario_exists: bool | None = None
    degraded: bool = False
    validation_reason: str | None = None
    recommended_action: str | None = None
    # Private navigation preflight observation, not an operational-record
    # authority or a public claim that the catalog/target is admitted.
    application_registry_readiness: str | None = field(default=None, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "webspace_id": self.webspace_id,
            "title": self.title,
            "kind": self.kind,
            "source_mode": self.source_mode,
            "is_dev": self.is_dev,
            "stored_home_scenario": self.stored_home_scenario,
            "home_scenario": self.effective_home_scenario,
            "home_scenario_ref": self.home_scenario_ref,
            "current_scenario": self.current_scenario,
            "stored_home_scenario_exists": self.stored_home_scenario_exists,
            "home_scenario_exists": self.home_scenario_exists,
            "current_scenario_exists": self.current_scenario_exists,
            "degraded": self.degraded,
            "validation_reason": self.validation_reason,
            "recommended_action": self.recommended_action,
            "current_matches_home": bool(self.current_scenario) and self.current_scenario == self.effective_home_scenario,
        }


@dataclass(slots=True)
class WebspaceResolverInputs:
    """
    Explicit resolver inputs for the current light-weight Phase 3 contract.

    `overlay_snapshot` is sourced from persistent webspace metadata and
    represents canonical desktop customization state for the current MVP
    Phase 5 boundary.
    """

    webspace_id: str
    scenario_id: str
    source_mode: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    scenario_application: Dict[str, Any] = field(default_factory=dict)
    scenario_catalog: Dict[str, Any] = field(default_factory=dict)
    scenario_registry: Dict[str, Any] = field(default_factory=dict)
    overlay_snapshot: Dict[str, Any] = field(default_factory=dict)
    live_state: Dict[str, Any] = field(default_factory=dict)
    compatibility_cache_presence: Dict[str, bool] = field(default_factory=dict)
    skill_decls: List[Dict[str, Any]] = field(default_factory=list)
    desktop_scenarios: List[Tuple[str, ...]] = field(default_factory=list)
    scenario_source: str = "legacy_yjs"
    legacy_scenario_fallback: bool = False
    skill_decls_fingerprint: str = ""
    verified_scenario_root: Path | None = None
    # A request-local owner read, prepared on the resolver CPU path. None is
    # unobserved; an empty mapping is a valid observed cut.
    scenario_component_updates: Dict[str, Any] | None = None
    # Fresh bound-Open delivery witness; not serialized into the semantic
    # identity, resolver metadata, or reusable materialized payload.
    shared_projection_context: Dict[str, Any] | None = None
    # Explicit immutable scenario defaults selected from its canonical UI,
    # never mutable room data or an inferred provider state address.
    scenario_ydoc_defaults: Dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class WebspaceResolverOutputs:
    """
    Materialized effective UI state computed from resolver inputs.

    The effective Yjs paths expose these values through the selected scenario projection.
    """

    webspace_id: str
    scenario_id: str
    source_mode: str
    application: Dict[str, Any] = field(default_factory=dict)
    catalog: Dict[str, List[Dict[str, Any]]] = field(default_factory=lambda: {"apps": [], "widgets": []})
    registry: Dict[str, List[str]] = field(default_factory=lambda: {"modals": [], "widgets": []})
    installed: Dict[str, List[str]] = field(default_factory=lambda: {"apps": [], "widgets": []})
    desktop: Dict[str, Any] = field(default_factory=dict)
    webio: Dict[str, Any] = field(default_factory=dict)
    routing: Dict[str, Any] = field(default_factory=dict)
    skill_decls: List[Dict[str, Any]] = field(default_factory=list)
    # Private resolver-origin receipts, never a Yjs branch or user token.
    # None distinguishes legacy/persisted materializations without proof.
    launch_surfaces: List[Dict[str, str]] | None = None
    scenario_ydoc_defaults: Dict[str, Any] = field(default_factory=dict)

    def to_registry_entry(self) -> "WebUIRegistryEntry":
        return WebUIRegistryEntry(
            scenario_id=self.scenario_id,
            apps=[dict(it) for it in (self.catalog.get("apps") or []) if isinstance(it, Mapping)],
            widgets=[dict(it) for it in (self.catalog.get("widgets") or []) if isinstance(it, Mapping)],
            registry_modals=list(self.registry.get("modals") or []),
            registry_widgets=list(self.registry.get("widgets") or []),
            installed={
                "apps": list(self.installed.get("apps") or []),
                "widgets": list(self.installed.get("widgets") or []),
            },
        )


@dataclass(frozen=True, slots=True)
class _PreparedMaterializedProjection:
    """An ephemeral encoding of this exact private resolver payload."""
    payload: Mapping[str, Any]
    resolved: WebspaceResolverOutputs
    branch_fingerprints: Mapping[str, str]
    wire_branches: Mapping[str, Any]


def _mark_entry(entry: Dict[str, Any], *, source: str, dev: bool) -> Dict[str, Any]:
    """
    Attach provenance / dev flag to a catalog entry without overwriting its
    semantic "source" (which may already contain a YDoc path like "y:data/...").
    """
    data = dict(entry)
    # Always keep provenance separate from semantic `source` paths used by
    # widget renderers (e.g. metric tiles reading y:data/...).
    data["origin"] = source
    data["dev"] = dev
    return data


def _mark_modal_def(entry: Any, *, source: str, skill: str, dev: bool) -> Dict[str, Any]:
    data = dict(entry) if isinstance(entry, Mapping) else {}
    skill_token = str(skill or "").strip()
    if source:
        data.setdefault("origin", source)
    if skill_token:
        data.setdefault("originSkill", skill_token)
    data.setdefault("dev", dev)
    meta = dict(data.get("_adaos") or {}) if isinstance(data.get("_adaos"), Mapping) else {}
    if source:
        meta.setdefault("origin", source)
    if skill_token:
        meta.setdefault("originSkill", skill_token)
    if meta:
        data["_adaos"] = meta
    return data


def _apply_node_display_to_entry(
    entry: Dict[str, Any],
    display: Mapping[str, Any] | None,
    *,
    node_id: str | None = None,
    override_existing: bool = False,
) -> Dict[str, Any]:
    data = dict(entry)
    resolved_node_id = str(node_id or data.get("node_id") or "").strip()
    if resolved_node_id and not str(data.get("node_id") or "").strip():
        data["node_id"] = resolved_node_id
    if not isinstance(display, Mapping):
        return data
    node_label = str(display.get("node_label") or "").strip()
    if node_label and (override_existing or not str(data.get("node_label") or "").strip()):
        data["node_label"] = node_label
    compact_label = str(display.get("node_compact_label") or "").strip()
    if compact_label and (override_existing or not str(data.get("node_compact_label") or "").strip()):
        data["node_compact_label"] = compact_label
    node_color = str(display.get("node_color") or "").strip()
    if node_color and (override_existing or not str(data.get("node_color") or "").strip()):
        data["node_color"] = node_color
    node_index = display.get("node_index")
    if node_index is not None and (override_existing or data.get("node_index") is None):
        data["node_index"] = node_index
    return data


def _is_node_owned_skill(skill_name: str) -> bool:
    token = str(skill_name or "").strip()
    return bool(token) and token != "web_desktop_skill"


def _decl_is_node_owned(decl: Mapping[str, Any] | None) -> bool:
    if not isinstance(decl, Mapping):
        return False
    owner = str(decl.get("ui_owner") or "").strip().lower()
    if owner == "shared":
        return False
    if owner == "node":
        return True
    return _is_node_owned_skill(str(decl.get("skill") or ""))


def _scope_node_data_source(data_source: Any, *, node_id: str) -> Any:
    if not isinstance(data_source, Mapping):
        return data_source
    scoped = _clone_json_like(data_source)
    if not isinstance(scoped, dict):
        return data_source
    kind = str(scoped.get("kind") or "").strip().lower()
    if kind == "stream":
        requested_scope = str(scoped.get("scope") or "").strip().lower()
        shared_scope = requested_scope in {"shared", "workspace", "local"}
        if node_id and not shared_scope and not str(scoped.get("nodeId") or scoped.get("node_id") or "").strip():
            scoped["nodeId"] = node_id
    if kind == "y" and scoped.get("path") is not None:
        scoped["path"] = node_scope_data_path(str(scoped.get("path") or ""), node_id)
    if kind == "api":
        if scoped.get("url") == "/api/node/runtime-status" and scoped.get("scope") == "node" and node_id:
            # A pinned operational card belongs to its catalog node, even
            # when a retained declaration carries a different old target.
            scoped["params"] = {**_coerce_dict(scoped.get("params")), "node_id": node_id, "target_node_id": node_id}
        for key in ("params", "body"):
            value = scoped.get(key)
            if isinstance(value, dict) and node_id and not str(value.get("node_id") or value.get("target_node_id") or "").strip():
                value["node_id"] = node_id
                value.setdefault("target_node_id", node_id)
    return scoped


def _scope_node_modal_id(modal_id: Any, *, node_id: str, modal_id_map: Mapping[str, str] | None = None) -> Any:
    if not isinstance(modal_id, str):
        return modal_id
    token = str(modal_id or "").strip()
    if not token or token.startswith("$"):
        return modal_id
    if modal_id_map and token in modal_id_map:
        return modal_id_map[token]
    return _node_scoped_catalog_id(node_id, token)


def _scope_node_observe_spec(observe_spec: Any, *, node_id: str) -> Any:
    if not isinstance(observe_spec, Mapping):
        return observe_spec
    scoped = _clone_json_like(observe_spec)
    if not isinstance(scoped, dict):
        return observe_spec
    kind = str(scoped.get("kind") or "").strip().lower()
    if (not kind or kind == "y") and scoped.get("path") is not None:
        scoped["path"] = node_scope_data_path(str(scoped.get("path") or ""), node_id)
        scoped.setdefault("kind", "y")
    return scoped


def _upgrade_legacy_runtime_widget(entry: Dict[str, Any], *, node_id: str) -> Dict[str, Any]:
    """Keep Infra State truthful while hubs/members carry different releases."""
    identifier = _strip_node_scoped_catalog_prefix(str(entry.get("id") or ""))
    source = entry.get("dataSource")
    if not node_id or identifier not in {"infrastate_widget", "infrastate-summary"} or not isinstance(source, Mapping):
        return entry
    legacy_path = str(source.get("path") or "")
    if source.get("kind") != "y" or legacy_path not in {
        "data/infrastate/summary", f"data/nodes/{node_id}/infrastate/summary",
    }:
        return entry
    # This is a migration of one existing, Core-owned operational surface,
    # not a general rewrite of skill Yjs projections.
    data = dict(entry)
    data["dataSource"] = {
        "kind": "api", "url": "/api/node/runtime-status", "method": "GET",
        "scope": "node", "params": {"target_node_id": node_id, "webspace_id": "$client.webspaceId"},
        "cacheTtlMs": 5000, "preserveLastValue": True,
        "maxRequestHz": 0.2,
        "invalidationTags": ["web_desktop.system", "system.members", "system.update"],
    }
    data["inputs"] = {**_coerce_dict(data.get("inputs")),
                      "emptyText": "Runtime status unavailable", "refreshMs": 10000}
    if identifier == "infrastate_widget":
        actions = [dict(action) for action in data.get("actions") or [] if isinstance(action, Mapping)]
        # The old card had only cancel; keep the same governed host action
        # for the transition choices already offered by Infra State.
        if any(action.get("target") == "infrastate.action" for action in actions):
            for action_id in ("defer_update_5m", "defer_update_15m", "refuse_update"):
                if not any(action.get("on") == f"click:{action_id}" for action in actions):
                    actions.append({"on": f"click:{action_id}", "type": "callHost",
                                    "target": "infrastate.action", "params": {"id": "$event.id"}})
        data["actions"] = actions
    return data


def _apply_node_context_to_ui(
    value: Any,
    display: Mapping[str, Any] | None,
    *,
    node_id: str,
    modal_id_map: Mapping[str, str] | None = None,
    override_node_display: bool = False,
) -> Any:
    if not node_id:
        return _clone_json_like(value)
    if isinstance(value, list):
        return [
            _apply_node_context_to_ui(
                item,
                display,
                node_id=node_id,
                modal_id_map=modal_id_map,
                override_node_display=override_node_display,
            )
            for item in value
        ]
    if not isinstance(value, Mapping):
        return _clone_json_like(value)

    data: Dict[str, Any] = {
        str(key): _apply_node_context_to_ui(
            item,
            display,
            node_id=node_id,
            modal_id_map=modal_id_map,
            override_node_display=override_node_display,
        )
        for key, item in value.items()
    }
    if data.get("id") or data.get("type") or data.get("dataSource") or data.get("actions") or data.get("source"):
        data = _apply_node_display_to_entry(
            data,
            display,
            node_id=node_id,
            override_existing=override_node_display,
        )
    if isinstance(data.get("dataSource"), Mapping):
        data = _upgrade_legacy_runtime_widget(data, node_id=node_id)
        data["dataSource"] = _scope_node_data_source(data.get("dataSource"), node_id=node_id)
    if isinstance(data.get("source"), str):
        data["source"] = node_scope_data_path(str(data.get("source") or ""), node_id)
    if isinstance(data.get("launchModal"), str):
        data["launchModal"] = _scope_node_modal_id(
            data.get("launchModal"),
            node_id=node_id,
            modal_id_map=modal_id_map,
        )
    if isinstance(data.get("_observe"), Mapping):
        data["_observe"] = _scope_node_observe_spec(data.get("_observe"), node_id=node_id)
    params = data.get("params")
    if isinstance(params, dict):
        if isinstance(params.get("modalId"), str):
            params["modalId"] = _scope_node_modal_id(
                params.get("modalId"),
                node_id=node_id,
                modal_id_map=modal_id_map,
            )
        if isinstance(params.get("_observe"), Mapping):
            params["_observe"] = _scope_node_observe_spec(params.get("_observe"), node_id=node_id)
    return data


def _node_scoped_modal_ids(registry: Mapping[str, Any], *, node_id: str) -> Dict[str, str]:
    if not node_id:
        return {}
    modals = registry.get("modals") if isinstance(registry.get("modals"), Mapping) else {}
    if not isinstance(modals, Mapping):
        return {}
    out: Dict[str, str] = {}
    for key in modals.keys():
        token = str(key or "").strip()
        if token:
            scoped = _node_scoped_catalog_id(node_id, token)
            out[token] = scoped
            stripped = _strip_node_scoped_catalog_prefix(token)
            if stripped:
                out[stripped] = scoped
    return out


def _local_catalog_decl_entries(decls: List[Dict[str, Any]]) -> dict[str, Any]:
    display = _local_node_display()
    node_id = _local_node_id()
    apps: List[Dict[str, Any]] = []
    widgets: List[Dict[str, Any]] = []
    registry_modals: Dict[str, Any] = {}
    registry_widgets: Dict[str, Any] = {}
    resources: Dict[str, Any] = _materialized_system_resource_descriptors()
    interfaces: Dict[str, Any] = {}
    webio_receivers: Dict[str, Any] = {}
    ydoc_defaults: Dict[str, Any] = {}
    for decl in decls:
        skill_name = str(decl.get("skill") or "").strip()
        source = f"skill:{skill_name}" if skill_name else "skill:unknown"
        dev_flag = str(decl.get("space") or "default").strip().lower() == "dev"
        node_owned = _decl_is_node_owned(decl)
        reg = decl.get("registry") if isinstance(decl.get("registry"), Mapping) else {}
        modal_id_map = _node_scoped_modal_ids(reg, node_id=node_id) if node_owned else {}
        for app in decl.get("apps") or []:
            if not isinstance(app, dict):
                continue
            entry = _mark_entry(app, source=source, dev=dev_flag)
            if node_owned:
                entry = _apply_node_context_to_ui(entry, display, node_id=node_id, modal_id_map=modal_id_map)
            apps.append(_apply_node_display_to_entry(entry, display, node_id=node_id))
        for widget in decl.get("widgets") or []:
            if not isinstance(widget, dict):
                continue
            entry = _mark_entry(widget, source=source, dev=dev_flag)
            if node_owned:
                entry = _apply_node_context_to_ui(entry, display, node_id=node_id, modal_id_map=modal_id_map)
            widgets.append(_apply_node_display_to_entry(entry, display, node_id=node_id))
        mod_spec = reg.get("modals") if isinstance(reg, Mapping) else {}
        if isinstance(mod_spec, Mapping):
            for key, value in mod_spec.items():
                token = str(key or "").strip()
                if not token:
                    continue
                scoped_token = modal_id_map.get(token, token)
                if scoped_token in registry_modals:
                    continue
                modal_def = (
                    _apply_node_context_to_ui(value, display, node_id=node_id, modal_id_map=modal_id_map)
                    if node_owned
                    else _clone_json_like(value)
                )
                registry_modals[scoped_token] = _mark_modal_def(
                    modal_def,
                    source=source,
                    skill=skill_name,
                    dev=dev_flag,
                )
        wid_spec = reg.get("widgets") if isinstance(reg, Mapping) else {}
        if isinstance(wid_spec, Mapping):
            for key, value in wid_spec.items():
                token = str(key or "").strip()
                if not token or token in registry_widgets:
                    continue
                registry_widgets[token] = (
                    _apply_node_context_to_ui(value, display, node_id=node_id, modal_id_map=modal_id_map)
                    if node_owned
                    else _clone_json_like(value)
                )
        raw_resources = decl.get("resources") if isinstance(decl.get("resources"), Mapping) else {}
        skill_source_path = str(decl.get("source_path") or "").strip() or None
        for key, value in raw_resources.items():
            token = str(key or "").strip()
            if token and token not in resources:
                resources[token] = _materialize_skill_resource_descriptor(
                    token,
                    value,
                    skill_name=skill_name,
                    skill_dir=skill_source_path,
                )
        raw_interface = decl.get("interface") if isinstance(decl.get("interface"), Mapping) else {}
        if raw_interface and skill_name:
            interfaces[skill_name] = _merge_skill_ui_interfaces(
                interfaces.get(skill_name),
                _clone_skill_ui_interface(raw_interface, skill=skill_name, source=source),
            )
        raw_interfaces = decl.get("interfaces") if isinstance(decl.get("interfaces"), Mapping) else {}
        for interface_skill, raw_skill_interface in raw_interfaces.items():
            interface_skill_name = str(interface_skill or "").strip()
            if not interface_skill_name or not isinstance(raw_skill_interface, Mapping):
                continue
            interfaces[interface_skill_name] = _merge_skill_ui_interfaces(
                interfaces.get(interface_skill_name),
                _clone_skill_ui_interface(
                    raw_skill_interface,
                    skill=interface_skill_name,
                    source=f"skill:{interface_skill_name}",
                ),
            )
        webio = decl.get("webio") if isinstance(decl.get("webio"), Mapping) else {}
        receivers = webio.get("receivers") if isinstance(webio.get("receivers"), Mapping) else {}
        for key, value in receivers.items():
            token = str(key or "").strip()
            if token and token not in webio_receivers:
                webio_receivers[token] = _normalize_webio_receiver(value)
        raw_defaults = decl.get("ydoc_defaults") if isinstance(decl.get("ydoc_defaults"), Mapping) else {}
        for path, value in raw_defaults.items():
            token = str(path or "").strip()
            if not token:
                continue
            scoped_path = node_scope_data_path(token, node_id) if node_owned else token
            ydoc_defaults.setdefault(scoped_path, _clone_json_like(value))
    return {
        "captured_at": time.time(),
        "apps": _merge_by_id(apps),
        "widgets": _merge_by_id(widgets),
        "registry": {
            "modals": registry_modals,
            "widgets": registry_widgets,
        },
        "resources": resources,
        "interfaces": interfaces,
        "webio": {"receivers": webio_receivers},
        "ydoc_defaults": ydoc_defaults,
    }


def build_local_desktop_catalog_snapshot(*, mode: str = "workspace", include_remote: bool = True) -> dict[str, Any]:
    runtime = WebspaceScenarioRuntime()
    snapshot = _local_catalog_decl_entries(runtime._collect_skill_decls(
        mode=mode, include_remote=include_remote, include_component_updates=False,
    ))
    try:
        return _overlay_current_ydoc_defaults(snapshot, webspace_id=default_webspace_id())
    except Exception:
        _log.debug("failed to overlay local desktop catalog defaults from YDoc", exc_info=True)
        return snapshot


async def build_local_desktop_catalog_snapshot_async(*, mode: str = "workspace", include_remote: bool = True) -> dict[str, Any]:
    runtime = WebspaceScenarioRuntime()
    snapshot = _local_catalog_decl_entries(runtime._collect_skill_decls(
        mode=mode, include_remote=include_remote, include_component_updates=False,
    ))
    timeout_s = _local_catalog_ydoc_overlay_timeout_s()
    try:
        return await asyncio.wait_for(
            _overlay_current_ydoc_defaults_async(snapshot, webspace_id=default_webspace_id()),
            timeout=timeout_s,
        )
    except asyncio.TimeoutError:
        _log.warning(
            "timed out overlaying local desktop catalog defaults from YDoc timeout_s=%.3f; using declaration catalog",
            timeout_s,
        )
        return snapshot
    except Exception:
        _log.debug("failed to overlay local desktop catalog defaults from YDoc", exc_info=True)
        return snapshot


_YDOC_PATH_MISSING = object()


def _read_current_ydoc_path_value(ydoc: Any, path: str) -> Any:
    segments = [str(seg or "").strip() for seg in str(path or "").split("/") if str(seg or "").strip()]
    if len(segments) < 2:
        return _YDOC_PATH_MISSING
    current: Any = effective_branch(ydoc, *segments[:2])
    if current is None:
        return _YDOC_PATH_MISSING
    for seg in segments[2:]:
        getter = getattr(current, "get", None)
        if not callable(getter):
            return _YDOC_PATH_MISSING
        current = getter(seg)
        if current is None:
            return _YDOC_PATH_MISSING
    return _clone_json_like(current)


def _read_current_ydoc_path_value_with_local_node_fallback(ydoc: Any, path: str) -> Any:
    current = _read_current_ydoc_path_value(ydoc, path)
    if current is not _YDOC_PATH_MISSING:
        return current
    local_path = local_unscoped_data_path(path, _local_node_id())
    if not local_path or local_path == path:
        return _YDOC_PATH_MISSING
    return _read_current_ydoc_path_value(ydoc, local_path)


def _resolve_live_room_ydoc(webspace_id: str) -> Any | None:
    try:
        from adaos.services.yjs.gateway import y_server  # pylint: disable=import-outside-toplevel
    except Exception:
        return None
    room = getattr(y_server, "rooms", {}).get(str(webspace_id or "").strip())
    ydoc = getattr(room, "ydoc", None)
    return ydoc if ydoc is not None else None


def _sync_ydoc_read_allowed() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return True
    return False


def _local_catalog_ydoc_overlay_timeout_s() -> float:
    raw = str(os.getenv("ADAOS_MEMBER_DESKTOP_CATALOG_YDOC_OVERLAY_TIMEOUT_S") or "").strip()
    try:
        value = float(raw or 2.5)
    except Exception:
        value = 2.5
    return max(0.1, min(30.0, value))


def _overlay_current_ydoc_defaults(snapshot: dict[str, Any], *, webspace_id: str) -> dict[str, Any]:
    defaults = snapshot.get("ydoc_defaults") if isinstance(snapshot.get("ydoc_defaults"), dict) else {}
    if not defaults:
        return snapshot
    live_ydoc = _resolve_live_room_ydoc(webspace_id)
    pending_paths = list(defaults.keys())
    if live_ydoc is not None:
        remaining: list[str] = []
        for path in pending_paths:
            live_value = _read_current_ydoc_path_value_with_local_node_fallback(live_ydoc, str(path or ""))
            if live_value is _YDOC_PATH_MISSING:
                remaining.append(str(path))
                continue
            defaults[str(path)] = live_value
        pending_paths = remaining
    if not pending_paths or not _sync_ydoc_read_allowed():
        snapshot["ydoc_defaults"] = defaults
        return snapshot
    try:
        with get_ydoc(webspace_id) as ydoc:
            for path in pending_paths:
                live_value = _read_current_ydoc_path_value_with_local_node_fallback(ydoc, str(path or ""))
                if live_value is _YDOC_PATH_MISSING:
                    continue
                defaults[str(path)] = live_value
    except Exception:
        return snapshot
    snapshot["ydoc_defaults"] = defaults
    return snapshot


async def _overlay_current_ydoc_defaults_async(snapshot: dict[str, Any], *, webspace_id: str) -> dict[str, Any]:
    defaults = snapshot.get("ydoc_defaults") if isinstance(snapshot.get("ydoc_defaults"), dict) else {}
    if not defaults:
        return snapshot
    live_ydoc = _resolve_live_room_ydoc(webspace_id)
    pending_paths = list(defaults.keys())
    if live_ydoc is not None:
        remaining: list[str] = []
        for path in pending_paths:
            live_value = _read_current_ydoc_path_value_with_local_node_fallback(live_ydoc, str(path or ""))
            if live_value is _YDOC_PATH_MISSING:
                remaining.append(str(path))
                continue
            defaults[str(path)] = live_value
        pending_paths = remaining
    if not pending_paths:
        snapshot["ydoc_defaults"] = defaults
        return snapshot
    try:
        async with async_read_ydoc(webspace_id) as ydoc:
            for path in pending_paths:
                live_value = _read_current_ydoc_path_value_with_local_node_fallback(ydoc, str(path or ""))
                if live_value is _YDOC_PATH_MISSING:
                    continue
                defaults[str(path)] = live_value
    except Exception:
        snapshot["ydoc_defaults"] = defaults
        return snapshot
    snapshot["ydoc_defaults"] = defaults
    return snapshot


def _merge_by_id(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: set[str] = set()
    merged: List[Dict[str, Any]] = []
    for item in items:
        item_id = str(item.get("id") or "")
        if not item_id or item_id in seen:
            continue
        seen.add(item_id)
        merged.append(item)
    return merged


def _strip_node_scoped_catalog_prefix(item_id: str) -> str:
    item_token = str(item_id or "").strip()
    while item_token.startswith("node:"):
        _prefix, _node_id, remainder = item_token.split(":", 2) if item_token.count(":") >= 2 else ("", "", "")
        if not remainder:
            break
        item_token = remainder.strip()
    return item_token


def _node_scoped_catalog_id(node_id: str, item_id: str) -> str:
    node_token = str(node_id or "").strip()
    item_token = _strip_node_scoped_catalog_prefix(item_id)
    if not node_token or not item_token:
        return item_token
    return f"node:{node_token}:{item_token}"


def _node_scoped_entry_node_id(item_id: Any) -> str | None:
    token = str(item_id or "").strip()
    if not token.startswith("node:"):
        return None
    parts = token.split(":", 2)
    if len(parts) != 3:
        return None
    node_id = str(parts[1] or "").strip()
    return node_id or None


def _node_scoped_data_path_node_id(path: Any) -> str | None:
    raw = str(path or "").strip()
    if raw.startswith("y:"):
        raw = raw[2:]
    parts = [part for part in raw.split("/") if part]
    if len(parts) < 3 or parts[0] != "data" or parts[1] != "nodes":
        return None
    node_id = str(parts[2] or "").strip()
    return node_id or None


def _catalog_entry_is_foreign_relay(entry: Mapping[str, Any], *, node_id: str) -> bool:
    entry_node_id = _node_scoped_entry_node_id(entry.get("id"))
    if entry_node_id and entry_node_id != str(node_id or "").strip():
        return True
    source = str(entry.get("origin") or entry.get("source") or "").strip()
    if source.startswith("skill:subnet.member."):
        source_node_id = source.removeprefix("skill:subnet.member.").strip()
        if source_node_id and source_node_id != str(node_id or "").strip():
            return True
    return False


def _preserve_live_remote_catalog_entries(
    merged: List[Dict[str, Any]],
    *,
    current_items: Any,
    active_remote_node_ids: set[str],
    detached_remote_node_ids: set[str] | None = None,
) -> List[Dict[str, Any]]:
    if not isinstance(current_items, list):
        return merged
    seen_ids = {
        str(item.get("id") or "").strip()
        for item in merged
        if isinstance(item, Mapping) and str(item.get("id") or "").strip()
    }
    preserved: List[Dict[str, Any]] = list(merged)
    for item in current_items:
        if not isinstance(item, Mapping):
            continue
        item_id = str(item.get("id") or "").strip()
        if not item_id or item_id in seen_ids:
            continue
        node_id = _node_scoped_entry_node_id(item_id)
        if node_id and detached_remote_node_ids and node_id in detached_remote_node_ids:
            continue
        if not node_id or node_id in active_remote_node_ids:
            continue
        preserved.append(dict(item))
        seen_ids.add(item_id)
    return preserved


def _preserve_live_remote_modals(
    merged_modals_map: Dict[str, Any],
    *,
    current_modals: Any,
    active_remote_node_ids: set[str],
    detached_remote_node_ids: set[str] | None = None,
) -> Dict[str, Any]:
    if not isinstance(current_modals, Mapping):
        return merged_modals_map
    preserved = dict(merged_modals_map)
    for key, value in current_modals.items():
        modal_id = str(key or "").strip()
        if not modal_id or modal_id in preserved:
            continue
        node_id = _node_scoped_entry_node_id(modal_id)
        if node_id and detached_remote_node_ids and node_id in detached_remote_node_ids:
            continue
        if not node_id or node_id in active_remote_node_ids:
            continue
        preserved[modal_id] = _clone_json_like(value)
    return preserved


def _preserve_live_remote_registry_tokens(
    merged_tokens: List[str],
    *,
    current_tokens: Any,
    active_remote_node_ids: set[str],
    detached_remote_node_ids: set[str] | None = None,
) -> List[str]:
    tokens = [str(token or "").strip() for token in merged_tokens if str(token or "").strip()]
    seen = set(tokens)
    if not isinstance(current_tokens, list):
        return tokens
    for value in current_tokens:
        token = str(value or "").strip()
        if not token or token in seen:
            continue
        node_id = _node_scoped_entry_node_id(token)
        if node_id and detached_remote_node_ids and node_id in detached_remote_node_ids:
            continue
        if not node_id or node_id in active_remote_node_ids:
            continue
        tokens.append(token)
        seen.add(token)
    return tokens


def _detached_member_node_ids() -> set[str]:
    try:
        from adaos.services.device_inventory import list_devices
    except Exception:
        return set()
    out: set[str] = set()
    try:
        devices = list_devices(kind="member", include_detached=True)
    except Exception:
        return out
    for item in list(devices or []):
        if not isinstance(item, Mapping):
            continue
        policy = item.get("policy") if isinstance(item.get("policy"), Mapping) else {}
        managed_state = str(policy.get("managed_state") or "").strip().lower()
        admission_policy = str(policy.get("admission_policy") or "").strip().lower()
        if (
            not bool(policy.get("revoked"))
            and managed_state not in {"detached", "denied", "revoked"}
            and admission_policy not in {"detached", "deny", "denied"}
        ):
            continue
        identity = item.get("identity") if isinstance(item.get("identity"), Mapping) else {}
        node_id = str(identity.get("node_id") or "").strip()
        if node_id:
            out.add(node_id)
    return out


def _member_device_inventory_display_map() -> dict[str, dict[str, Any]]:
    try:
        from adaos.services.device_inventory import list_devices
    except Exception:
        return {}
    try:
        devices = list_devices(kind="member", include_detached=True)
    except Exception:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in list(devices or []):
        if not isinstance(item, Mapping):
            continue
        identity = item.get("identity") if isinstance(item.get("identity"), Mapping) else {}
        policy = item.get("policy") if isinstance(item.get("policy"), Mapping) else {}
        node_id = str(identity.get("node_id") or "").strip()
        if not node_id:
            continue
        effective_name = (
            str(policy.get("effective_name") or "").strip()
            or str(policy.get("display_name") or "").strip()
        )
        # Inventory identity defaults are not user-facing names.  Let the
        # fresher directory/runtime projection keep its explicit label when
        # inventory only repeats the stable node id.
        if effective_name == node_id:
            effective_name = ""
        display: dict[str, Any] = {}
        if effective_name:
            display["node_label"] = effective_name
        if display:
            out[node_id] = display
    return out


def _remote_member_node_display(
    node: Mapping[str, Any],
    *,
    inventory_display: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    display = node_display_from_directory_node(node)
    node_id = str(node.get("node_id") or "").strip()
    overlay = (
        inventory_display.get(node_id)
        if node_id and isinstance(inventory_display, Mapping)
        else None
    )
    if isinstance(overlay, Mapping):
        for key, value in overlay.items():
            if value is not None and str(value or "").strip():
                display[str(key)] = value
    return display


def _scope_remote_catalog_entry_id(entry: Dict[str, Any], *, node_id: str) -> Dict[str, Any]:
    data = dict(entry)
    remote_node_id = str(node_id or "").strip()
    local_item_id = _strip_node_scoped_catalog_prefix(str(data.get("id") or "").strip())
    if not remote_node_id or not local_item_id:
        return data
    canonical_local_id = _strip_node_scoped_catalog_prefix(
        str(data.get("node_local_id") or data.get("remote_id") or local_item_id).strip()
    )
    data["node_local_id"] = canonical_local_id or local_item_id
    data["remote_id"] = canonical_local_id or local_item_id
    data["id"] = _node_scoped_catalog_id(remote_node_id, local_item_id)
    return data


def _merge_registry_lists(base: List[str], extras: List[List[str]]) -> List[str]:
    seen: set[str] = set()
    merged: List[str] = []
    for value in base:
        token = str(value)
        if token and token not in seen:
            seen.add(token)
            merged.append(token)
    for contrib in extras:
        for token in contrib:
            token = str(token)
            if token and token not in seen:
                seen.add(token)
                merged.append(token)
    return merged


def _dedupe_str_list(values: Any) -> List[str]:
    # YJS may return YArray-like values which are iterable but not `list`.
    if isinstance(values, (str, bytes, bytearray)) or isinstance(values, Mapping):
        return []
    if not isinstance(values, Iterable):
        return []
    out: List[str] = []
    seen: set[str] = set()
    for v in values:
        if not isinstance(v, str):
            continue
        token = v.strip()
        if not token or token in seen:
            continue
        seen.add(token)
        out.append(token)
    return out


def _coerce_dict(value: Any) -> Dict[str, Any]:
    """
    Best-effort conversion of YJS map-like values to a plain dict.

    y_py map objects are not guaranteed to implement `collections.abc.Mapping`
    but they often expose `.items()`. Using `isinstance(..., Mapping)` only
    can silently drop persisted state (e.g. installed apps) during scenario
    switches.
    """
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, (str, bytes, bytearray)):
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    items = getattr(value, "items", None)
    if callable(items):
        try:
            return dict(items())
        except Exception:
            return {}
    return {}


def _looks_like_skill_ui_interface(value: Any) -> bool:
    if not isinstance(value, Mapping):
        return False
    if isinstance(value.get("views"), Mapping):
        return True
    if isinstance(value.get("transitions"), list):
        return True
    if str(value.get("defaultView") or "").strip():
        return True
    schema = str(value.get("schema") or "").strip()
    return schema.startswith("adaos.ui.skill_interface")


def _clone_skill_ui_interface(raw: Any, *, skill: str, source: str) -> Dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {}
    interface_copy = _clone_json_like(raw)
    if not isinstance(interface_copy, dict):
        return {}
    meta = dict(interface_copy.get("_adaos") or {}) if isinstance(interface_copy.get("_adaos"), Mapping) else {}
    if skill:
        meta.setdefault("originSkill", skill)
    if source:
        meta.setdefault("origin", source)
    interface_copy["_adaos"] = meta
    return interface_copy


def _merge_skill_ui_interfaces(primary: Any, supplemental: Any) -> Dict[str, Any]:
    """Merge version-skewed declarations while preserving primary authority."""
    primary_copy = _clone_json_like(primary) if isinstance(primary, Mapping) else {}
    supplemental_copy = _clone_json_like(supplemental) if isinstance(supplemental, Mapping) else {}
    if not isinstance(primary_copy, dict) or not primary_copy:
        return supplemental_copy if isinstance(supplemental_copy, dict) else {}
    if not isinstance(supplemental_copy, dict) or not supplemental_copy:
        return primary_copy

    merged = dict(primary_copy)
    for key, value in supplemental_copy.items():
        if key not in {"views", "transitions"}:
            merged.setdefault(str(key), _clone_json_like(value))

    primary_views = primary_copy.get("views") if isinstance(primary_copy.get("views"), Mapping) else {}
    supplemental_views = (
        supplemental_copy.get("views") if isinstance(supplemental_copy.get("views"), Mapping) else {}
    )
    if primary_views or supplemental_views:
        merged_views = {str(key): _clone_json_like(value) for key, value in primary_views.items()}
        for key, value in supplemental_views.items():
            merged_views.setdefault(str(key), _clone_json_like(value))
        merged["views"] = merged_views

    primary_transitions = primary_copy.get("transitions") if isinstance(primary_copy.get("transitions"), list) else []
    supplemental_transitions = (
        supplemental_copy.get("transitions") if isinstance(supplemental_copy.get("transitions"), list) else []
    )
    if primary_transitions or supplemental_transitions:
        def _transition_identity(item: Any) -> str:
            if isinstance(item, Mapping):
                route = tuple(str(item.get(key) or "").strip() for key in ("from", "on", "to", "surface"))
                if any(route):
                    return "route:" + "\0".join(route)
            try:
                return json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
            except Exception:
                return repr(item)

        merged_transitions = [_clone_json_like(item) for item in primary_transitions]
        seen = {_transition_identity(item) for item in merged_transitions}
        for item in supplemental_transitions:
            item_copy = _clone_json_like(item)
            identity = _transition_identity(item_copy)
            if identity not in seen:
                seen.add(identity)
                merged_transitions.append(item_copy)
        merged["transitions"] = merged_transitions
    return merged


def _mapping_get(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(key, default)
    getter = getattr(value, "get", None)
    if callable(getter):
        try:
            result = getter(key)
            return default if result is None else result
        except Exception:
            return default
    return default


def _coerce_live_branch_subset(value: Any, keys: tuple[str, ...]) -> Dict[str, Any]:
    """
    Read only the live YMap branches the resolver actually needs.

    Full ``dict(y_map.items())`` materialization is expensive on large Yjs
    maps and used to dominate scenario-switch allocation profiles. The
    resolver only needs a few preservation inputs from live state, so keep this
    intentionally shallow and explicit.
    """
    out: Dict[str, Any] = {}
    for key in keys:
        item = _mapping_get(value, key)
        if item is None:
            continue
        if key in {"modals", "installed", "pageSchema", "routes"}:
            out[key] = _coerce_dict(item)
        elif isinstance(item, (list, tuple)):
            out[key] = list(item)
        else:
            out[key] = item
    return out


def _normalize_webui_load_hint(value: Any) -> Dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    out: Dict[str, str] = {}
    structure = str(value.get("structure") or "").strip()
    if structure in _WEBUI_LOAD_PHASES:
        out["structure"] = structure
    data = str(value.get("data") or "").strip()
    if data in _WEBUI_LOAD_PHASES:
        out["data"] = data
    focus = str(value.get("focus") or "").strip()
    if focus in _WEBUI_LOAD_FOCUS:
        out["focus"] = focus
    off_focus_ready = str(value.get("offFocusReadyState") or "").strip()
    if off_focus_ready in _WEBUI_READINESS_STATES:
        out["offFocusReadyState"] = off_focus_ready
    return out


def _apply_webui_load_hint(node: Any) -> Dict[str, Any]:
    item = _coerce_dict(node)
    if not item:
        return {}
    load = _normalize_webui_load_hint(item.get("load"))
    if load:
        item["load"] = load
    else:
        item.pop("load", None)
    return item


def _normalize_webui_widget_config(node: Any) -> Dict[str, Any]:
    return _apply_webui_load_hint(node)


def _normalize_webui_page_schema(node: Any) -> Dict[str, Any]:
    page = _apply_webui_load_hint(node)
    if not page:
        return {}
    widgets = page.get("widgets")
    if isinstance(widgets, list):
        page["widgets"] = [_normalize_webui_widget_config(widget) for widget in widgets if isinstance(widget, Mapping)]
    return page


def _normalize_webui_modal_def(node: Any) -> Dict[str, Any]:
    modal = _apply_webui_load_hint(node)
    if not modal:
        return {}
    schema = modal.get("schema")
    if isinstance(schema, Mapping):
        modal["schema"] = _normalize_webui_page_schema(schema)
    return modal


def _clone_json_like(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    try:
        return json.loads(json.dumps(value))
    except Exception:
        if isinstance(value, dict):
            return {str(k): _clone_json_like(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_clone_json_like(v) for v in value]
        if isinstance(value, tuple):
            return [_clone_json_like(v) for v in value]
        if isinstance(value, Mapping):
            return {str(k): _clone_json_like(v) for k, v in value.items()}
        items = getattr(value, "items", None)
        if callable(items):
            try:
                return {str(k): _clone_json_like(v) for k, v in items()}
            except Exception:
                return {}
        if isinstance(value, Iterable) and not isinstance(value, (str, bytes, bytearray)):
            try:
                return [_clone_json_like(v) for v in value]
            except Exception:
                return []
        return str(value)


def _materialize_skill_resource_descriptor(
    resource_id: str,
    value: Any,
    *,
    skill_name: str | None = None,
    skill_dir: str | Path | None = None,
) -> Any:
    descriptor = _clone_json_like(value)
    if not isinstance(descriptor, dict):
        return descriptor
    skill_token = str(skill_name or "").strip()
    if not skill_token:
        return descriptor
    descriptor.setdefault("scope", "skill")
    descriptor.setdefault("owner", f"skill:{skill_token}")
    delivery = str(descriptor.get("delivery") or "core").strip().lower()
    if delivery == "external" or descriptor.get("url") or descriptor.get("src") or descriptor.get("href"):
        try:
            return publish_skill_resource_descriptor(
                str(resource_id or ""),
                descriptor,
                skill_name=skill_token,
                skill_dir=skill_dir,
            )
        except BrowserAssetPublishError as exc:
            descriptor["published"] = False
            descriptor["publishError"] = str(exc)
        except Exception:
            descriptor["published"] = False
            descriptor["publishError"] = "publish_failed"
        return descriptor
    try:
        return publish_skill_resource_descriptor(
            str(resource_id or ""),
            descriptor,
            skill_name=skill_token,
            skill_dir=skill_dir,
        )
    except BrowserAssetPublishError as exc:
        descriptor["published"] = False
        descriptor["publishError"] = str(exc)
    except Exception:
        descriptor["published"] = False
        descriptor["publishError"] = "publish_failed"
    return descriptor


def _materialize_scenario_resource_descriptor(
    resource_id: str,
    value: Any,
    *,
    scenario_id: str | None = None,
    scenario_dir: str | Path | None = None,
) -> Any:
    descriptor = _clone_json_like(value)
    if not isinstance(descriptor, dict):
        return descriptor
    scenario_token = str(scenario_id or "").strip()
    if not scenario_token:
        return descriptor
    descriptor.setdefault("scope", "scenario")
    descriptor.setdefault("owner", f"scenario:{scenario_token}")
    delivery = str(descriptor.get("delivery") or "core").strip().lower()
    resolved_dir: Path | None = None
    if scenario_dir is not None:
        resolved_dir = Path(scenario_dir)
    else:
        try:
            resolved_dir = scenarios_loader.scenario_root_for_space(scenario_token, "workspace")
        except Exception:
            resolved_dir = None
    if delivery == "external" or descriptor.get("url") or descriptor.get("src") or descriptor.get("href"):
        try:
            return publish_scenario_resource_descriptor(
                str(resource_id or ""),
                descriptor,
                scenario_id=scenario_token,
                scenario_dir=resolved_dir,
            )
        except BrowserAssetPublishError as exc:
            descriptor["published"] = False
            descriptor["publishError"] = str(exc)
        except Exception:
            descriptor["published"] = False
            descriptor["publishError"] = "publish_failed"
        return descriptor
    if resolved_dir is None:
        return descriptor
    try:
        return publish_scenario_resource_descriptor(
            str(resource_id or ""),
            descriptor,
            scenario_id=scenario_token,
            scenario_dir=resolved_dir,
        )
    except BrowserAssetPublishError as exc:
        descriptor["published"] = False
        descriptor["publishError"] = str(exc)
    except Exception:
        descriptor["published"] = False
        descriptor["publishError"] = "publish_failed"
    return descriptor


def _materialized_system_resource_descriptors() -> Dict[str, Any]:
    try:
        result = publish_system_resource_descriptors()
    except Exception:
        return {}
    resources: Dict[str, Any] = {}
    for bucket in ("published", "skipped"):
        items = result.get(bucket) if isinstance(result, Mapping) else {}
        if not isinstance(items, Mapping):
            continue
        for key, value in items.items():
            token = str(key or "").strip()
            if token and isinstance(value, Mapping):
                resources[token] = _clone_json_like(value)
    return resources


_JSON_SCALAR_TYPES = (str, int, float, bool, type(None))


def _json_like_equal(current: Any, next_value: Any) -> bool:
    if current is next_value:
        return True

    if isinstance(current, _JSON_SCALAR_TYPES) and isinstance(next_value, _JSON_SCALAR_TYPES):
        try:
            return current == next_value
        except Exception:
            return False

    if isinstance(current, (list, tuple)) or isinstance(next_value, (list, tuple)):
        if not isinstance(current, (list, tuple)) or not isinstance(next_value, (list, tuple)):
            return False
        if len(current) != len(next_value):
            return False
        return all(_json_like_equal(left, right) for left, right in zip(current, next_value))

    current_items = _mapping_items(current)
    next_items = _mapping_items(next_value)
    if current_items is not None or next_items is not None:
        if current_items is None or next_items is None:
            return False
        if len(current_items) != len(next_items):
            return False
        next_lookup = {key: item for key, item in next_items}
        if len(next_lookup) != len(next_items):
            return False
        for key, current_item in current_items:
            if key not in next_lookup:
                return False
            if not _json_like_equal(current_item, next_lookup[key]):
                return False
        return True

    try:
        return current == next_value
    except Exception:
        return _clone_json_like(current) == _clone_json_like(next_value)


def _merge_nested_json_path(existing: Any, segments: List[str], payload: Any) -> tuple[bool, Any]:
    if not segments:
        if _json_like_equal(existing, payload):
            return False, existing
        return True, _clone_json_like(payload)

    key = str(segments[0] or "")
    if not key:
        return False, _clone_json_like(existing)

    child_existing = None
    items = _mapping_items(existing)
    if items is not None:
        for item_key, item_value in items:
            if item_key == key:
                child_existing = item_value
                break

    changed, merged_child = _merge_nested_json_path(child_existing, segments[1:], payload)
    if not changed:
        return False, existing

    base = _clone_json_like(existing)
    if not isinstance(base, dict):
        base = {}
    merged = dict(base)
    merged[key] = merged_child
    return True, merged


def _nested_json_path_exists(existing: Any, segments: List[str]) -> bool:
    current = existing
    for segment in segments:
        key = str(segment or "")
        if not key:
            return False
        items = _mapping_items(current)
        if items is None:
            return False
        found = False
        for item_key, item_value in items:
            if item_key == key:
                current = item_value
                found = True
                break
        if not found:
            return False
    return True


def _new_default_subtree(segments: tuple[str, ...], value: Any) -> Any:
    result = _clone_json_like(value)
    for segment in reversed(segments):
        result = {segment: result}
    return result


def _fill_missing_json_default(existing: Mapping[str, Any], segments: tuple[str, ...], value: Any) -> Dict[str, Any] | None:
    """Copy only on a missing path; an existing null/scalar/array is state."""
    key, tail = segments[0], segments[1:]
    if key not in existing:
        child = _new_default_subtree(tail, value)
    elif tail and isinstance(existing[key], Mapping):
        child = _fill_missing_json_default(existing[key], tail, value)
        if child is None:
            return None
    else:
        return None
    return dict(existing) | {key: child}


def _is_y_map_value(value: Any) -> bool:
    y_map_type = getattr(Y, "YMap", None)
    return bool(y_map_type) and isinstance(value, y_map_type)


def _mapping_items(value: Any) -> list[tuple[str, Any]] | None:
    if type(value) is dict:
        return [(str(key), item) for key, item in value.items() if str(key)]
    if isinstance(value, Mapping):
        return [(str(key), item) for key, item in value.items() if str(key)]
    items = getattr(value, "items", None)
    if callable(items):
        try:
            return [(str(key), item) for key, item in items() if str(key)]
        except Exception:
            return None
    return None


def _attach_empty_y_map(parent_map: Any, txn: Any, key: str) -> Any | None:
    y_map_type = getattr(Y, "YMap", None)
    if not y_map_type or not _is_y_map_value(parent_map):
        return None
    try:
        parent_map.set(txn, key, y_map_type({}))
        attached = parent_map.get(key)
    except Exception:
        return None
    return attached if _is_y_map_value(attached) else None


def _reconcile_attached_y_map(node: Any, txn: Any, next_value: Any) -> bool:
    next_items = _mapping_items(next_value)
    if next_items is None:
        return False
    changed = False
    next_keys = {key for key, _item in next_items}
    try:
        current_keys = tuple(str(key) for key in node.keys() if str(key))
    except Exception:
        current_keys = ()
    for current_key in current_keys:
        if current_key in next_keys:
            continue
        try:
            node.pop(txn, current_key)
            changed = True
        except Exception:
            continue
    for child_key, raw_child in next_items:
        child_items = _mapping_items(raw_child)
        try:
            current_child = node.get(child_key)
        except Exception:
            current_child = None
        if child_items is not None:
            if _is_y_map_value(current_child):
                if _reconcile_attached_y_map(current_child, txn, raw_child):
                    changed = True
                continue
            if _json_like_equal(current_child, raw_child):
                continue
            attached_child = _attach_empty_y_map(node, txn, child_key)
            if attached_child is None:
                node.set(txn, child_key, _clone_json_like(raw_child))
                changed = True
                continue
            changed = True
            _reconcile_attached_y_map(attached_child, txn, raw_child)
            continue
        if _json_like_equal(current_child, raw_child):
            continue
        node.set(txn, child_key, _clone_json_like(raw_child))
        changed = True
    return changed


def _fingerprint_json_like(value: Any) -> str:
    def _canonicalize_numbers(node: Any) -> Any:
        # y_py exposes JSON numbers as floats after a YDoc round-trip. JSON
        # itself has one numeric type, so 1 and 1.0 must produce the same
        # branch token or every cold-room validation rewrites equal branches.
        if isinstance(node, float):
            return int(node) if node.is_integer() else node
        if isinstance(node, dict):
            # Canonicalization already creates a detached tree. Avoid another
            # full JSON encode/decode of large Any payloads on the YDoc owner
            # loop. Keep the existing coercion for non-JSON mapping keys.
            if any(not isinstance(key, str) for key in node):
                node = _clone_json_like(node)
            return {key: _canonicalize_numbers(item) for key, item in node.items()}
        if isinstance(node, (list, tuple)):
            return [_canonicalize_numbers(item) for item in node]
        if node is None or isinstance(node, (str, int, bool)):
            return node
        return _canonicalize_numbers(_clone_json_like(node))

    try:
        normalized = json.dumps(
            _canonicalize_numbers(value),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
    except Exception:
        normalized = repr(value)
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()


def _resolved_output_branch_fingerprints(resolved: "WebspaceResolverOutputs") -> Dict[str, str]:
    return {
        "ui.application": _fingerprint_json_like(resolved.application),
        "data.catalog": _fingerprint_json_like(resolved.catalog),
        "data.installed": _fingerprint_json_like(resolved.installed),
        "data.desktop": _fingerprint_json_like(resolved.desktop),
        "data.webio": _fingerprint_json_like(resolved.webio),
        "data.routing": _fingerprint_json_like(resolved.routing),
        "registry.merged": _fingerprint_json_like(resolved.registry),
        "runtime.environment": _fingerprint_json_like(runtime_environment_payload()),
    }


def _materialized_payload_branch_fingerprints(payload: Mapping[str, Any] | None) -> Dict[str, str]:
    if not isinstance(payload, Mapping):
        return {}
    raw = payload.get(_MATERIALIZED_PAYLOAD_BRANCH_FINGERPRINTS_KEY)
    fingerprints: Dict[str, str] = {}
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            path = str(key or "").strip()
            token = str(value or "").strip()
            if path and token:
                fingerprints[path] = token

    payload_paths = {
        "ui.application": "application",
        "data.catalog": "catalog",
        "data.installed": "installed",
        "data.desktop": "desktop",
        "data.webio": "webio",
        "data.routing": "routing",
        "registry.merged": "registry",
    }
    for path, key in payload_paths.items():
        if path in fingerprints:
            continue
        if key not in payload:
            continue
        fingerprints[path] = _fingerprint_json_like(payload.get(key))
    if isinstance(payload, dict) and fingerprints:
        payload[_MATERIALIZED_PAYLOAD_BRANCH_FINGERPRINTS_KEY] = dict(fingerprints)
    return fingerprints


def _normalize_webio_receiver(node: Any) -> Dict[str, Any]:
    item = _coerce_dict(node)
    if not item:
        return {}
    out: Dict[str, Any] = {}
    mode = str(item.get("mode") or "").strip().lower()
    if mode in {"replace", "append"}:
        out["mode"] = mode
    collection_key = str(item.get("collectionKey") or "").strip()
    if collection_key:
        out["collectionKey"] = collection_key
    dedupe_by = str(item.get("dedupeBy") or "").strip()
    if dedupe_by:
        out["dedupeBy"] = dedupe_by
    max_items = item.get("maxItems")
    try:
        if max_items is not None and int(max_items) > 0:
            out["maxItems"] = int(max_items)
    except Exception:
        pass
    node_id = str(item.get("nodeId") or item.get("node_id") or "").strip()
    if node_id:
        out["nodeId"] = node_id
    transport = str(item.get("transport") or "").strip().lower()
    if transport in {"auto", "member", "hub"}:
        out["transport"] = transport
    snapshot_policy = str(item.get("snapshotPolicy") or "").strip().lower()
    if snapshot_policy in {"none", "on_subscribe", "on_subscribe_if_stale", "manual"}:
        out["snapshotPolicy"] = snapshot_policy
    ttl_ms = item.get("ttlMs")
    try:
        if ttl_ms is not None and int(ttl_ms) > 0:
            out["ttlMs"] = int(ttl_ms)
    except Exception:
        pass
    sequence_field = str(item.get("sequenceField") or "").strip()
    if sequence_field:
        out["sequenceField"] = sequence_field
    updated_at_field = str(item.get("updatedAtField") or "").strip()
    if updated_at_field:
        out["updatedAtField"] = updated_at_field
    for key in ("budget", "guardVisibility", "route"):
        value = item.get(key)
        if isinstance(value, Mapping):
            out[key] = _clone_json_like(value)
        elif key == "guardVisibility" and isinstance(value, str) and value.strip():
            out[key] = value.strip()
    if "initialState" in item:
        out["initialState"] = _clone_json_like(item.get("initialState"))
    return out


def _merge_webio_receivers(skill_decls: List[Dict[str, Any]]) -> Dict[str, Any]:
    receivers: Dict[str, Any] = {}
    for decl in skill_decls:
        skill_name = str(decl.get("skill") or "").strip()
        webio = decl.get("webio") if isinstance(decl.get("webio"), Mapping) else {}
        raw_receivers = webio.get("receivers") if isinstance(webio.get("receivers"), Mapping) else {}
        for key, value in raw_receivers.items():
            receiver_id = str(key or "").strip()
            if not receiver_id or receiver_id in receivers:
                continue
            normalized = _normalize_webio_receiver(value)
            if not normalized:
                continue
            normalized["id"] = receiver_id
            if skill_name:
                normalized["origin"] = f"skill:{skill_name}"
            receivers[receiver_id] = normalized
    return {"receivers": receivers}


def _read_node_scoped_scenario_entry(
    scenarios_root: Any,
    scenario_id: str,
    *,
    node_id: str | None = None,
) -> Dict[str, Any]:
    target_node_id = str(node_id or "").strip() or _local_node_id()

    local_bucket = _mapping_get(scenarios_root or {}, target_node_id) or {}
    local_entry = _coerce_dict(_mapping_get(local_bucket, scenario_id) or {})
    if local_entry:
        return local_entry

    root_items = _mapping_items(scenarios_root or {}) or []
    for _bucket_key, maybe_bucket in root_items:
        entry = _coerce_dict(_mapping_get(maybe_bucket or {}, scenario_id) or {})
        if entry:
            return entry
    return {}


def _read_effective_branch_fingerprints(registry_map: Any) -> Dict[str, str]:
    runtime_meta = _coerce_dict(registry_map.get("runtime_meta") or {})
    stored = _coerce_dict(runtime_meta.get(_RUNTIME_META_EFFECTIVE_BRANCH_FINGERPRINTS_KEY) or {})
    fingerprints: Dict[str, str] = {}
    for path in _EFFECTIVE_BRANCH_PATHS:
        token = str(stored.get(path) or "").strip()
        if token:
            fingerprints[path] = token
    return fingerprints


def _write_effective_branch_fingerprints(
    registry_map: Any,
    txn: Any,
    *,
    current: Mapping[str, str],
    updates: Mapping[str, str],
) -> bool:
    runtime_meta = _coerce_dict(registry_map.get("runtime_meta") or {})
    next_runtime_meta = dict(runtime_meta)
    next_fingerprints = _coerce_dict(next_runtime_meta.get(_RUNTIME_META_EFFECTIVE_BRANCH_FINGERPRINTS_KEY) or {})
    changed = False
    for path in _EFFECTIVE_BRANCH_PATHS:
        current_value = str(current.get(path) or "").strip()
        next_value = str(updates.get(path) or current_value).strip()
        if not next_value:
            continue
        if str(next_fingerprints.get(path) or "").strip() == next_value:
            continue
        next_fingerprints[path] = next_value
        changed = True
    if not changed:
        return False
    next_runtime_meta[_RUNTIME_META_EFFECTIVE_BRANCH_FINGERPRINTS_KEY] = next_fingerprints
    _set_map_value_if_changed(registry_map, txn, "runtime_meta", next_runtime_meta)
    return True


def _resolver_cache_keys(inputs: WebspaceResolverInputs) -> Dict[str, str]:
    scenario_snapshot = {
        "scenario_id": inputs.scenario_id,
        "source_mode": inputs.source_mode,
        "scenario_source": inputs.scenario_source,
        "legacy_scenario_fallback": inputs.legacy_scenario_fallback,
        "scenario_application": inputs.scenario_application,
        "scenario_catalog": inputs.scenario_catalog,
        "scenario_registry": inputs.scenario_registry,
        "scenario_ydoc_defaults": inputs.scenario_ydoc_defaults,
        "trial_apps": inputs.metadata.get("trial_apps", []),
        "trial_icon_resources": inputs.metadata.get("trial_icon_resources", {}),
        "scenario_component_updates": inputs.scenario_component_updates or {},
    }
    skill_decls_fingerprint = str(getattr(inputs, "skill_decls_fingerprint", "") or "").strip()
    return {
        "scenario": _fingerprint_json_like(scenario_snapshot),
        "skills": skill_decls_fingerprint or _fingerprint_json_like(inputs.skill_decls),
        "overlay": _fingerprint_json_like(inputs.overlay_snapshot),
        "live": _fingerprint_json_like(inputs.live_state),
        "desktop_scenarios": _fingerprint_json_like(inputs.desktop_scenarios),
    }


def _resolver_input_fingerprint(inputs: WebspaceResolverInputs, *, cache_keys: Mapping[str, Any]) -> str:
    snapshot = {
        "webspace_id": inputs.webspace_id,
        "scenario_id": inputs.scenario_id,
        "source_mode": inputs.source_mode,
        "scenario_source": inputs.scenario_source,
        "legacy_scenario_fallback": inputs.legacy_scenario_fallback,
        "metadata": inputs.metadata,
        "cache_keys": dict(cache_keys),
    }
    return _fingerprint_json_like(snapshot)


def _resolver_core_fingerprint(inputs: WebspaceResolverInputs) -> str:
    cache_keys = _resolver_cache_keys(inputs)
    materialization = _coerce_dict(_coerce_dict(inputs.metadata or {}).get("materialization") or {})
    identity = _coerce_dict(materialization.get("identity") or {})
    access_scope = {
        "user_id": str(identity.get("user_id") or "guest"),
        "roles_hash": str(identity.get("roles_hash") or ""),
        "policy_fingerprint": str(identity.get("policy_fingerprint") or ""),
        "revision": str(identity.get("revision") or ""),
        # The Application release is part of the execution authority, not
        # incidental metadata.  Omitting it let an older resolver payload
        # (created before exact Application identity was materialized) survive
        # a restart and silently strip the authority from runtime.environment.
        "application_id": str(identity.get("application_id") or ""),
        "application_release_digest": str(
            identity.get("application_release_digest") or ""
        ),
        "runtime_authority_digest": str(identity.get("runtime_authority_digest") or ""),
    }
    return _fingerprint_json_like(
        {
            "scenario_id": inputs.scenario_id,
            "source_mode": inputs.source_mode,
            "scenario_source": inputs.scenario_source,
            "legacy_scenario_fallback": inputs.legacy_scenario_fallback,
            "scenario": cache_keys.get("scenario"),
            "skills": cache_keys.get("skills"),
            "desktop_scenarios": cache_keys.get("desktop_scenarios"),
            "access_scope": access_scope,
        }
    )


def _debug_page_signature_from_application(application: Mapping[str, Any] | None) -> dict[str, Any]:
    app = _coerce_dict(application or {})
    desktop = _coerce_dict(app.get("desktop") or {})
    page = _coerce_dict(desktop.get("pageSchema") or {})
    widgets = page.get("widgets") if isinstance(page.get("widgets"), list) else []
    cards = next(
        (
            item
            for item in widgets
            if isinstance(item, Mapping) and str(item.get("id") or "") in {"prototype-cards", "items_cards"}
        ),
        {},
    )
    inputs = _coerce_dict(cards.get("inputs") if isinstance(cards, Mapping) else {})
    preview_key = str(inputs.get("previewKey") or "").strip()
    rows = []
    if isinstance(cards, Mapping):
        data_source = _coerce_dict(cards.get("dataSource") or {})
        rows = data_source.get("value") if isinstance(data_source.get("value"), list) else []
    first_row = rows[0] if rows and isinstance(rows[0], Mapping) else {}
    return {
        "title": str(page.get("title") or "").strip() or None,
        "firstTitle": str(first_row.get("title") or "").strip() or None,
        "previewKey": preview_key or None,
        "firstPreview": first_row.get(preview_key) if preview_key and isinstance(first_row, Mapping) else None,
    }


def _materialized_ydoc_default_decls(decls: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Keep only declaration fields consumed while applying a resolved payload."""

    compact: List[Dict[str, Any]] = []
    for decl in decls:
        defaults = decl.get("ydoc_defaults")
        if not isinstance(defaults, Mapping) or not defaults:
            continue
        item: Dict[str, Any] = {"ydoc_defaults": _clone_json_like(defaults)}
        for key in ("skill", "node_id", "ui_owner"):
            value = decl.get(key)
            if value is not None and str(value).strip():
                item[key] = value
        compact.append(item)
    return compact


def _resolved_outputs_to_cache_payload(resolved: WebspaceResolverOutputs) -> Dict[str, Any]:
    payload = {
        "webspace_id": str(resolved.webspace_id or ""),
        "scenario_id": str(resolved.scenario_id or ""),
        "source_mode": str(resolved.source_mode or ""),
        "application": _clone_json_like(resolved.application),
        "catalog": _clone_json_like(resolved.catalog),
        "registry": _clone_json_like(resolved.registry),
        "installed": _clone_json_like(resolved.installed),
        "desktop": _clone_json_like(resolved.desktop),
        "webio": _clone_json_like(resolved.webio),
        "routing": _clone_json_like(resolved.routing),
        "skill_decls": _materialized_ydoc_default_decls(resolved.skill_decls),
        "scenario_ydoc_defaults": _clone_json_like(resolved.scenario_ydoc_defaults),
        "launch_surfaces": _clone_json_like(resolved.launch_surfaces),
    }
    # This cache reconstructs resolver outputs only; its reader discards branch
    # fingerprints. Compute them once at the materialization/apply boundary.
    return payload


def _resolved_outputs_to_materialized_payload(
    resolved: WebspaceResolverOutputs,
    *,
    inputs: WebspaceResolverInputs | None = None,
) -> Dict[str, Any]:
    # Resolver outputs are private plain-Python values at this boundary. The
    # YDoc apply path treats them as immutable, so another full JSON roundtrip
    # only burns route budget and doubles peak allocations.
    payload = {
        "webspace_id": str(resolved.webspace_id or ""),
        "scenario_id": str(resolved.scenario_id or ""),
        "source_mode": str(resolved.source_mode or ""),
        "application": resolved.application,
        "catalog": resolved.catalog,
        "registry": resolved.registry,
        "installed": resolved.installed,
        "desktop": resolved.desktop,
        "webio": resolved.webio,
        "routing": resolved.routing,
        "skill_decls": _materialized_ydoc_default_decls(resolved.skill_decls),
        "scenario_ydoc_defaults": resolved.scenario_ydoc_defaults,
        "launch_surfaces": _clone_json_like(resolved.launch_surfaces),
    }
    _materialized_payload_branch_fingerprints(payload)
    payload["schema"] = "adaos.webspace.materialized_payload.v1"
    if inputs is not None:
        payload["metadata"] = _clone_json_like(inputs.metadata)
        skill_decls_fingerprint = str(getattr(inputs, "skill_decls_fingerprint", "") or "").strip()
        if skill_decls_fingerprint:
            payload["skill_decls_fingerprint"] = skill_decls_fingerprint
        payload["compatibility_cache_presence"] = {
            str(key): bool(value)
            for key, value in (inputs.compatibility_cache_presence or {}).items()
            if str(key).strip()
        }
        payload["scenario_source"] = str(inputs.scenario_source or "")
        payload["legacy_scenario_fallback"] = bool(inputs.legacy_scenario_fallback)
    return payload


def _resolved_outputs_from_cache_payload(payload: Mapping[str, Any]) -> WebspaceResolverOutputs:
    return WebspaceResolverOutputs(
        webspace_id=str(payload.get("webspace_id") or ""),
        scenario_id=str(payload.get("scenario_id") or ""),
        source_mode=str(payload.get("source_mode") or ""),
        application=_coerce_dict(payload.get("application") or {}),
        catalog=_coerce_dict(payload.get("catalog") or {}),
        registry=_coerce_dict(payload.get("registry") or {}),
        installed=_coerce_dict(payload.get("installed") or {}),
        desktop=_coerce_dict(payload.get("desktop") or {}),
        webio=_coerce_dict(payload.get("webio") or {}),
        routing=_coerce_dict(payload.get("routing") or {}),
        skill_decls=[
            dict(item)
            for item in (payload.get("skill_decls") or [])
            if isinstance(item, Mapping)
        ],
        launch_surfaces=_clone_json_like(payload.get("launch_surfaces"))
        if isinstance(payload.get("launch_surfaces"), list) else None,
        scenario_ydoc_defaults=_coerce_dict(_clone_json_like(payload.get("scenario_ydoc_defaults") or {})),
    )


def _prepare_materialized_projection(
    payload: Mapping[str, Any], resident_encodings: Mapping[str, str],
) -> _PreparedMaterializedProjection:
    from adaos.services.yjs.scenario_projection import prepare_projection_branch_values

    # The materialization resolver hands off private plain-Python branch
    # values which its cache and the owner treat as immutable. Do not borrow
    # any YDoc/YMap across the executor boundary, or change its raw payload.
    resolved = _resolved_outputs_from_cache_payload(payload)
    branches = {
        "ui.application": resolved.application,
        "data.catalog": resolved.catalog,
        "data.installed": resolved.installed,
        "data.desktop": resolved.desktop,
        "data.webio": resolved.webio,
        "data.routing": resolved.routing,
        "registry.merged": resolved.registry,
    }
    return _PreparedMaterializedProjection(
        payload, resolved, _materialized_payload_branch_fingerprints(dict(payload)),
        prepare_projection_branch_values(branches, resident_encodings),
    )


def _materialized_payload_inputs(
    webspace_id: str,
    payload: Mapping[str, Any],
    resolved: WebspaceResolverOutputs,
    *,
    materialization_identity: Mapping[str, Any] | None = None,
) -> WebspaceResolverInputs:
    metadata = _coerce_dict(payload.get("metadata") or {})
    if materialization_identity is not None or not isinstance(metadata.get("materialization"), Mapping):
        metadata["materialization"] = _scenario_materialization_contract(
            resolved.scenario_id,
            source_mode=resolved.source_mode,
            identity=materialization_identity,
        )
    compatibility = _coerce_dict(payload.get("compatibility_cache_presence") or {})
    return WebspaceResolverInputs(
        webspace_id=str(webspace_id or resolved.webspace_id or ""),
        scenario_id=str(resolved.scenario_id or ""),
        source_mode=str(resolved.source_mode or ""),
        metadata=metadata,
        compatibility_cache_presence={str(key): bool(value) for key, value in compatibility.items()},
        skill_decls=[dict(item) for item in (resolved.skill_decls or []) if isinstance(item, Mapping)],
        scenario_ydoc_defaults=resolved.scenario_ydoc_defaults,
        skill_decls_fingerprint=str(payload.get("skill_decls_fingerprint") or ""),
        scenario_source=str(payload.get("scenario_source") or metadata.get("scenario_source") or "materialized_payload"),
        legacy_scenario_fallback=bool(payload.get("legacy_scenario_fallback")),
        shared_projection_context=(
            dict(payload["_shared_projection_context"])
            if isinstance(payload.get("_shared_projection_context"), Mapping) else None
        ),
    )


def _get_cached_resolved_outputs(fingerprint: str) -> WebspaceResolverOutputs | None:
    token = str(fingerprint or "").strip()
    if not token:
        return None
    cached = _RUNTIME.cache.get_resolved_webspace(token)
    if not isinstance(cached, Mapping) or not isinstance(cached.get("scenario_ydoc_defaults"), Mapping):
        return None
    return _resolved_outputs_from_cache_payload(cached)


def _approximate_cache_size_bytes(value: Any, seen: set[int] | None = None) -> int:
    visited = seen if seen is not None else set()
    object_id = id(value)
    if object_id in visited:
        return 0
    visited.add(object_id)
    size = int(sys.getsizeof(value, 0))
    if isinstance(value, Mapping):
        return size + sum(
            _approximate_cache_size_bytes(key, visited)
            + _approximate_cache_size_bytes(item, visited)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple, set, frozenset)):
        return size + sum(_approximate_cache_size_bytes(item, visited) for item in value)
    return size


def _resolved_cache_size_bytes(payload: Mapping[str, Any]) -> int:
    """Estimate retained Python memory without recursively walking the UI tree.

    Resolved payloads are JSON-like. CPython container overhead for the current
    catalogs is about 4.4x their compact JSON representation, so a factor of
    five keeps the byte limit conservative while leaving the traversal to the
    C JSON encoder.
    """

    try:
        encoded_size = len(
            json.dumps(
                payload,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        return encoded_size * 5
    except (TypeError, ValueError, OverflowError):
        return _approximate_cache_size_bytes(payload)


def _cache_byte_limit(name: str, default_mb: int) -> int:
    try:
        value = int(str(os.getenv(name) or default_mb).strip())
    except Exception:
        value = default_mb
    return max(1, value) * 1024 * 1024


def _remember_resolved_outputs(fingerprint: str, resolved: WebspaceResolverOutputs) -> None:
    token = str(fingerprint or "").strip()
    if not token:
        return
    payload = _resolved_outputs_to_cache_payload(resolved)
    payload_size = _resolved_cache_size_bytes(payload)
    max_bytes = _cache_byte_limit("ADAOS_WEBSPACE_RESOLVED_CACHE_MAX_MB", 32)
    if payload_size > max_bytes:
        return
    payload["_cache_size_bytes"] = payload_size
    _RUNTIME.cache.put_resolved_webspace(
        token,
        payload,
        max_entries=_RESOLVED_WEBSPACE_CACHE_LIMIT,
        max_bytes=max_bytes,
    )


def _materialized_webspace_cache_enabled() -> bool:
    return _env_flag_default_enabled("ADAOS_WEBSPACE_MATERIALIZATION_CACHE")


def _materialized_webspace_cache_limit() -> int:
    raw = os.getenv("ADAOS_WEBSPACE_MATERIALIZATION_CACHE_LIMIT")
    try:
        value = int(str(raw or _MATERIALIZED_WEBSPACE_CACHE_LIMIT).strip())
    except Exception:
        value = _MATERIALIZED_WEBSPACE_CACHE_LIMIT
    return max(0, min(value, 64))


def _materialized_webspace_disk_cache_enabled() -> bool:
    return _RUNTIME.disk_cache.enabled()


def _materialized_webspace_disk_cache_limit() -> int:
    return _RUNTIME.disk_cache.limit()


def _materialized_webspace_cache_dir() -> Path | None:
    return _RUNTIME.disk_cache.root()


def _materialized_webspace_cache_key(
    identity: Mapping[str, Any] | None,
    *,
    cache_mode: str = "fresh_doc",
) -> str | None:
    if not isinstance(identity, Mapping):
        return None
    key_hash = str(identity.get("key_hash") or "").strip()
    key = str(identity.get("key") or "").strip()
    if key_hash:
        base_key = key_hash
    elif key:
        base_key = hashlib.sha1(key.encode("utf-8", errors="replace")).hexdigest()[:16]
    else:
        return None
    mode = str(cache_mode or "fresh_doc").strip() or "fresh_doc"
    # A payload built before host-selected shared UI or Builder stage metadata
    # was authoritative can have the same release/input identity while carrying
    # Workspace modals or a published-channel badge on a Prototype projection.
    # Version the resolver contract, not the source package or user's data.
    return hashlib.sha1(
        f"shared-ui-authority-v1:builder-stage-authority-v1:scenario-defaults-v1:{mode}:{base_key}".encode("utf-8", errors="replace")
    ).hexdigest()[:16]


def _materialized_webspace_disk_cache_path(cache_key: str) -> Path | None:
    return _RUNTIME.disk_cache.path_for(cache_key)


def _encode_cache_bytes(value: bytes) -> str:
    return base64.b64encode(bytes(value or b"")).decode("ascii")


def _decode_cache_bytes(value: Any) -> bytes:
    if not isinstance(value, str) or not value:
        return b""
    return base64.b64decode(value.encode("ascii"), validate=False)


def _clone_materialized_worker_result(
    value: Mapping[str, Any],
    *,
    cache_key: str,
    cache_source: str,
    require_snapshot: bool = True,
) -> Dict[str, Any] | None:
    payload = value.get("materialized_payload") if isinstance(value.get("materialized_payload"), Mapping) else None
    if payload is None or not isinstance(payload.get("scenario_ydoc_defaults"), Mapping):
        return None
    payload = _clone_json_like(payload)
    if not isinstance(payload, dict):
        return None
    snapshot_update = bytes(value.get("snapshot_update") or b"")
    if require_snapshot and not snapshot_update:
        return None
    _materialized_payload_branch_fingerprints(payload)
    try:
        resolved = _resolved_outputs_from_cache_payload(payload)
        entry = resolved.to_registry_entry()
    except Exception:
        return None
    original_rebuild_timings = _copy_timing_map(value.get("rebuild_timings_ms")) or {}
    original_ydoc_timings = _copy_timing_map(value.get("ydoc_timings_ms")) or {}
    original_apply_summary = dict(value.get("apply_summary") or {}) if isinstance(value.get("apply_summary"), Mapping) else {}
    apply_summary = dict(original_apply_summary)
    apply_summary.update(
        {
            "materialization_cache_hit": True,
            "changed_branches": 0,
            "unchanged_branches": len(_EFFECTIVE_BRANCH_PATHS),
        }
    )
    return {
        "entry": entry,
        "snapshot_update": snapshot_update,
        "state_vector": bytes(value.get("state_vector") or b""),
        "materialized_payload": payload,
        "rebuild_timings_ms": {
            "materialization_cache_hit": 0.0,
            "cached_original_total": float(original_rebuild_timings.get("total") or 0.0),
            "total": 0.0,
        },
        "resolver_debug": {
            "source": "materialization_cache",
            "cache_hit": True,
            "materialization_cache_key": cache_key,
            "materialization_cache_source": cache_source,
            "cached_original": dict(value.get("resolver_debug") or {}),
        },
        "apply_summary": apply_summary,
        "apply_phase_timings_ms": {},
        "ydoc_timings_ms": {
            "materialization_cache_hit": 0.0,
            "cached_original_total": float(original_ydoc_timings.get("total") or 0.0),
            "total": 0.0,
        },
        "materialization_cache": {
            "hit": True,
            "key": cache_key,
            "source": cache_source,
            "created_at": value.get("created_at"),
            "mode": str(value.get("cache_mode") or "fresh_doc"),
        },
    }


def _remember_materialized_worker_result_in_memory(
    cache_key: str,
    value: Mapping[str, Any],
) -> None:
    cached_value = {
        "created_at": value.get("created_at") or time.time(),
        "snapshot_update": bytes(value.get("snapshot_update") or b""),
        "state_vector": bytes(value.get("state_vector") or b""),
        "materialized_payload": _clone_json_like(value.get("materialized_payload") or {}),
        "rebuild_timings_ms": _copy_timing_map(value.get("rebuild_timings_ms")) or {},
        "resolver_debug": dict(value.get("resolver_debug") or {}),
        "apply_summary": dict(value.get("apply_summary") or {}) if isinstance(value.get("apply_summary"), Mapping) else {},
        "ydoc_timings_ms": _copy_timing_map(value.get("ydoc_timings_ms")) or {},
        "identity": dict(value.get("identity") or {}) if isinstance(value.get("identity"), Mapping) else {},
        "cache_mode": str(value.get("cache_mode") or "fresh_doc"),
    }
    # Binary updates cannot pass through JSON, but all remaining fields can.
    # Recursively counting every Python node here used to stall the owner loop
    # for large UI trees after the off-thread materialization had completed.
    cached_size = _resolved_cache_size_bytes({
        key: item for key, item in cached_value.items()
        if key not in {"snapshot_update", "state_vector"}
    }) + sys.getsizeof(cached_value["snapshot_update"]) + sys.getsizeof(cached_value["state_vector"])
    max_bytes = _cache_byte_limit("ADAOS_WEBSPACE_MATERIALIZATION_CACHE_MAX_MB", 64)
    if cached_size > max_bytes:
        return
    cached_value["_cache_size_bytes"] = cached_size
    _RUNTIME.cache.put_materialized_webspace(
        cache_key,
        cached_value,
        max_entries=_materialized_webspace_cache_limit(),
        max_bytes=max_bytes,
    )


def _load_materialized_worker_result_from_disk(
    cache_key: str,
    *,
    identity: Mapping[str, Any],
    cache_mode: str,
    require_snapshot: bool = True,
) -> Dict[str, Any] | None:
    if not _materialized_webspace_disk_cache_enabled():
        return None
    raw = _RUNTIME.disk_cache.load_record(cache_key, identity=identity, cache_mode=cache_mode)
    if not isinstance(raw, Mapping):
        return None
    payload = raw.get("materialized_payload") if isinstance(raw.get("materialized_payload"), Mapping) else None
    snapshot_update = _decode_cache_bytes(raw.get("snapshot_update_b64"))
    if not payload or (require_snapshot and not snapshot_update):
        return None
    value: Dict[str, Any] = {
        "created_at": raw.get("created_at") or time.time(),
        "snapshot_update": snapshot_update,
        "state_vector": _decode_cache_bytes(raw.get("state_vector_b64")),
        "materialized_payload": payload,
        "rebuild_timings_ms": _copy_timing_map(raw.get("rebuild_timings_ms")) or {},
        "resolver_debug": dict(raw.get("resolver_debug") or {}),
        "apply_summary": dict(raw.get("apply_summary") or {}) if isinstance(raw.get("apply_summary"), Mapping) else {},
        "ydoc_timings_ms": _copy_timing_map(raw.get("ydoc_timings_ms")) or {},
        "identity": dict(raw.get("identity") or {}) if isinstance(raw.get("identity"), Mapping) else {},
        "cache_mode": str(raw.get("cache_mode") or "fresh_doc"),
    }
    cloned = _clone_materialized_worker_result(value, cache_key=cache_key, cache_source="disk",
                                               require_snapshot=require_snapshot)
    if cloned is None:
        return None
    _remember_materialized_worker_result_in_memory(cache_key, value)
    return cloned


def _prune_materialized_disk_cache(root: Path) -> None:
    _RUNTIME.disk_cache.prune(root)


def _remember_materialized_worker_result_on_disk(
    cache_key: str,
    value: Mapping[str, Any],
    *,
    cache_mode: str = "fresh_doc",
    require_snapshot: bool = True,
) -> None:
    if not _materialized_webspace_disk_cache_enabled() or _materialized_webspace_disk_cache_limit() <= 0:
        return
    payload = value.get("materialized_payload") if isinstance(value.get("materialized_payload"), Mapping) else None
    snapshot_update = bytes(value.get("snapshot_update") or b"")
    if not payload or (require_snapshot and not snapshot_update):
        return
    record = {
        "cache_mode": str(cache_mode or "fresh_doc").strip() or "fresh_doc",
        "created_at": value.get("created_at") or time.time(),
        "snapshot_update_b64": _encode_cache_bytes(snapshot_update),
        "state_vector_b64": _encode_cache_bytes(bytes(value.get("state_vector") or b"")),
        "materialized_payload": payload,
        "rebuild_timings_ms": _copy_timing_map(value.get("rebuild_timings_ms")) or {},
        "resolver_debug": dict(value.get("resolver_debug") or {}),
        "apply_summary": dict(value.get("apply_summary") or {}) if isinstance(value.get("apply_summary"), Mapping) else {},
        "ydoc_timings_ms": _copy_timing_map(value.get("ydoc_timings_ms")) or {},
        "identity": dict(value.get("identity") or {}) if isinstance(value.get("identity"), Mapping) else {},
    }
    _RUNTIME.disk_cache.store_record(cache_key, record)


def _get_cached_materialized_worker_result(
    identity: Mapping[str, Any] | None,
    *,
    cache_mode: str = "fresh_doc",
    require_snapshot: bool = True,
) -> Dict[str, Any] | None:
    if not _materialized_webspace_cache_enabled():
        return None
    if not isinstance(identity, Mapping):
        return None
    cache_mode = str(cache_mode or "fresh_doc").strip() or "fresh_doc"
    key = _materialized_webspace_cache_key(identity, cache_mode=cache_mode)
    if not key:
        return None
    cached = _RUNTIME.cache.get_materialized_webspace(key, identity=identity, cache_mode=cache_mode)
    if not isinstance(cached, Mapping):
        return _load_materialized_worker_result_from_disk(
            key, identity=identity, cache_mode=cache_mode, require_snapshot=require_snapshot,
        )
    cloned = _clone_materialized_worker_result(cached, cache_key=key, cache_source="memory",
                                               require_snapshot=require_snapshot)
    if cloned is None:
        _RUNTIME.cache.discard_materialized_webspace(key)
        return _load_materialized_worker_result_from_disk(
            key, identity=identity, cache_mode=cache_mode, require_snapshot=require_snapshot,
        )
    return cloned


def _remember_materialized_worker_result(
    identity: Mapping[str, Any] | None,
    worker_result: Mapping[str, Any],
    *,
    cache_mode: str = "fresh_doc",
    require_snapshot: bool = True,
) -> None:
    if not _materialized_webspace_cache_enabled():
        return
    limit = _materialized_webspace_cache_limit()
    if limit <= 0:
        _RUNTIME.cache.clear_materialized_webspaces()
        return
    key = _materialized_webspace_cache_key(identity, cache_mode=cache_mode)
    payload = worker_result.get("materialized_payload") if isinstance(worker_result.get("materialized_payload"), Mapping) else None
    snapshot_update = bytes(worker_result.get("snapshot_update") or b"")
    from .webspace_components.cache import materialized_payload_release_matches

    if (not key or not payload or not isinstance(payload.get("scenario_ydoc_defaults"), Mapping)
            or (require_snapshot and not snapshot_update)
            or not materialized_payload_release_matches(identity, payload)):
        return
    value = {
        "created_at": time.time(),
        "snapshot_update": snapshot_update,
        "state_vector": bytes(worker_result.get("state_vector") or b""),
        "materialized_payload": payload,
        "rebuild_timings_ms": _copy_timing_map(worker_result.get("rebuild_timings_ms")) or {},
        "resolver_debug": dict(worker_result.get("resolver_debug") or {}),
        "apply_summary": dict(worker_result.get("apply_summary") or {}) if isinstance(worker_result.get("apply_summary"), Mapping) else {},
        "ydoc_timings_ms": _copy_timing_map(worker_result.get("ydoc_timings_ms")) or {},
        "identity": dict(identity or {}),
        "cache_mode": str(cache_mode or "fresh_doc").strip() or "fresh_doc",
    }
    _remember_materialized_worker_result_in_memory(key, value)
    _remember_materialized_worker_result_on_disk(
        key,
        value,
        cache_mode=cache_mode,
        require_snapshot=require_snapshot,
    )


def _materialized_cache_value_matches(
    value: Mapping[str, Any],
    *,
    webspace_id: str,
    scenario_id: str | None = None,
) -> bool:
    identity = value.get("identity") if isinstance(value.get("identity"), Mapping) else {}
    if not identity:
        return False
    if str(identity.get("webspace_id") or "").strip() != str(webspace_id or "").strip():
        return False
    scenario_token = str(scenario_id or "").strip()
    if scenario_token and str(identity.get("scenario_id") or "").strip() != scenario_token:
        return False
    return True


def _drop_materialized_disk_cache_for_webspace(
    webspace_id: str,
    *,
    scenario_id: str | None = None,
) -> int:
    target = str(webspace_id or "").strip()
    if not target:
        return 0
    return _RUNTIME.disk_cache.discard_records(
        lambda value: _materialized_cache_value_matches(
            value,
            webspace_id=target,
            scenario_id=scenario_id,
        )
    )


def _drop_materialized_cache_for_webspace(
    webspace_id: str,
    *,
    scenario_id: str | None = None,
    include_disk: bool = True,
) -> dict[str, int]:
    target = str(webspace_id or "").strip()
    if not target:
        return {"memory": 0, "disk": 0}
    memory_removed = _RUNTIME.cache.discard_materialized_webspaces(
        lambda _key, value: _materialized_cache_value_matches(
            value,
            webspace_id=target,
            scenario_id=scenario_id,
        )
    )
    disk_removed = (
        _drop_materialized_disk_cache_for_webspace(target, scenario_id=scenario_id)
        if include_disk
        else 0
    )
    return {"memory": memory_removed, "disk": disk_removed}


def _invalidate_resolved_webspace_cache(*, scenario_id: str | None = None, reason: str | None = None) -> int:
    count = _RUNTIME.cache.clear_resolved_webspaces()
    try:
        _log.debug(
            "invalidated resolved webspace cache scenario=%s reason=%s count=%d",
            str(scenario_id or "").strip() or "-",
            str(reason or "").strip() or "-",
            count,
        )
    except Exception:
        pass
    return count


def _set_map_value_if_changed(y_map: Any, txn: Any, key: str, value: Any) -> tuple[bool, str]:
    next_items = _mapping_items(value)
    try:
        current = y_map.get(key)
    except Exception:
        current = None
    if next_items is not None:
        if _is_y_map_value(current):
            return _reconcile_attached_y_map(current, txn, value), "diff"
        if _json_like_equal(current, value):
            attached = _attach_empty_y_map(y_map, txn, key)
            if attached is not None:
                _reconcile_attached_y_map(attached, txn, value)
                return True, "diff"
            return False, "diff"
        attached = _attach_empty_y_map(y_map, txn, key)
        if attached is not None:
            _reconcile_attached_y_map(attached, txn, value)
            return True, "diff"
        y_map.set(txn, key, _clone_json_like(value))
        return True, "replace"
    if _json_like_equal(current, value):
        return False, "replace"
    y_map.set(txn, key, _clone_json_like(value))
    return True, "replace"


def _merge_installed_with_auto(installed: Dict[str, Any], *, auto_apps: set[str], auto_widgets: set[str]) -> Dict[str, List[str]]:
    """
    Merge existing installed apps/widgets with auto-installed ids while
    preserving user choices across scenario switches.

    Important: we do NOT drop ids that are not present in the current catalog,
    because switching scenarios would otherwise lose installed apps/widgets
    that become available again when returning to the previous scenario.
    """
    apps = _dedupe_str_list(installed.get("apps"))
    widgets = _dedupe_str_list(installed.get("widgets"))
    removed_apps = set(_dedupe_str_list(installed.get("removedApps")))
    removed_widgets = set(_dedupe_str_list(installed.get("removedWidgets")))

    for app_id in sorted(auto_apps):
        if app_id not in removed_apps and app_id not in apps:
            apps.append(app_id)
    for widget_id in sorted(auto_widgets):
        if widget_id not in removed_widgets and widget_id not in widgets:
            widgets.append(widget_id)

    return {"apps": apps, "widgets": widgets}


def _normalize_overlay_widget_entries(values: Any) -> List[Dict[str, Any]]:
    if not isinstance(values, list):
        return []
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, Mapping):
            continue
        item = dict(value)
        item_id = str(item.get("id") or "").strip()
        if not item_id or item_id in seen:
            continue
        seen.add(item_id)
        item["id"] = item_id
        if item.get("type") is not None:
            item["type"] = str(item.get("type"))
        out.append(item)
    return out


def _refresh_pinned_widgets_from_catalog_entries(
    pinned_widgets: Any,
    catalog_widgets: Any,
) -> List[Dict[str, Any]]:
    pinned = _normalize_overlay_widget_entries(pinned_widgets)
    if not pinned or not isinstance(catalog_widgets, list):
        return [_upgrade_legacy_runtime_widget(item, node_id=str(item.get("node_id") or "")) for item in pinned]
    catalog_by_id: Dict[str, Dict[str, Any]] = {}
    for raw in catalog_widgets:
        if not isinstance(raw, Mapping):
            continue
        item_id = str(raw.get("id") or "").strip()
        if item_id and item_id not in catalog_by_id:
            catalog_by_id[item_id] = dict(raw)
    if not catalog_by_id:
        return [_upgrade_legacy_runtime_widget(item, node_id=str(item.get("node_id") or "")) for item in pinned]
    refreshed: List[Dict[str, Any]] = []
    for item in pinned:
        base = catalog_by_id.get(str(item.get("id") or "").strip())
        if not isinstance(base, dict):
            refreshed.append(_upgrade_legacy_runtime_widget(item, node_id=str(item.get("node_id") or "")))
            continue
        merged = dict(item)
        for key in (
            "type",
            "title",
            "source",
            "visibleIf",
            "icon",
            "origin",
            "node_id",
            "node_label",
            "node_compact_label",
            "node_index",
            "node_color",
            "node_local_id",
            "remote_id",
            "groupLabel",
            "dataSource",
            "inputs",
            "actions",
            "dev",
        ):
            if key in base:
                merged[key] = _clone_json_like(base[key])
        refreshed.append(_upgrade_legacy_runtime_widget(merged, node_id=str(merged.get("node_id") or "")))
    return refreshed


def _apply_webspace_overlay_to_resolved(
    core: WebspaceResolverOutputs,
    inputs: WebspaceResolverInputs,
) -> WebspaceResolverOutputs:
    """Clone scenario-invariant output and apply only webspace-owned state."""

    overlay = _coerce_dict(inputs.overlay_snapshot or {})
    installed = _merge_installed_with_auto(
        _coerce_dict(overlay.get("installed") or {}),
        auto_apps=set(_dedupe_str_list(core.installed.get("apps"))),
        auto_widgets=set(_dedupe_str_list(core.installed.get("widgets"))),
    )

    application = _coerce_dict(_clone_json_like(core.application))
    application_desktop = _coerce_dict(application.get("desktop") or {})
    core_pinned = _normalize_overlay_widget_entries(application_desktop.get("pinnedWidgets"))
    pinned_source = (
        _normalize_overlay_widget_entries(overlay.get("pinnedWidgets"))
        if "pinnedWidgets" in overlay
        else core_pinned
    )
    application_desktop["pinnedWidgets"] = _refresh_pinned_widgets_from_catalog_entries(
        pinned_source,
        core.catalog.get("widgets"),
    )
    application_desktop["pinnedApplications"] = (
        _dedupe_str_list(overlay.get("pinnedApplications"))
        if "pinnedApplications" in overlay
        else _dedupe_str_list(installed.get("apps"))
    )
    for key, normalizer in (
        ("iconOrder", _dedupe_str_list),
        ("iconMediaOverrides", _coerce_dict),
        ("widgetOrder", _dedupe_str_list),
        ("hiddenSections", _dedupe_str_list),
    ):
        if key in overlay:
            raw = overlay.get(key)
            application_desktop[key] = normalizer(raw or [])
    if "iconOrder" in overlay:
        application_desktop.pop("iconOrderPositions", None)
    application["desktop"] = application_desktop

    desktop = _coerce_dict(_clone_json_like(core.desktop))
    if "iconOrder" in overlay:
        desktop.pop("iconOrderPositions", None)
    desktop["installed"] = _clone_json_like(installed)
    for key in (
        "topbar",
        "pageSchema",
        "pinnedWidgets",
        "pinnedApplications",
        "iconOrder",
        "iconMediaOverrides",
        "widgetOrder",
        "hiddenSections",
    ):
        desktop[key] = _clone_json_like(application_desktop.get(key))

    catalog = _coerce_dict(_clone_json_like(core.catalog))
    if core.source_mode == "workspace":
        from adaos.services.applications.presentation import (
            shared_workspace_application_layout,
            shared_workspace_desktop_layout,
            shared_workspace_installed_layout,
            shared_workspace_launcher_catalog,
            shared_workspace_launcher_ids,
        )

        catalog = shared_workspace_launcher_catalog(catalog)
        launchers = shared_workspace_launcher_ids(catalog)
        application = shared_workspace_application_layout(application, launchers)
        desktop = shared_workspace_desktop_layout(desktop, launchers)
        installed = shared_workspace_installed_layout(installed, launchers)

    return WebspaceResolverOutputs(
        webspace_id=inputs.webspace_id,
        scenario_id=core.scenario_id,
        source_mode=core.source_mode,
        application=application,
        catalog=catalog,
        registry=_coerce_dict(_clone_json_like(core.registry)),
        installed=installed,
        desktop=desktop,
        webio=_coerce_dict(_clone_json_like(core.webio)),
        routing=_coerce_dict(_clone_json_like(core.routing)),
        skill_decls=[dict(item) for item in core.skill_decls if isinstance(item, Mapping)],
        launch_surfaces=_clone_json_like(core.launch_surfaces),
        scenario_ydoc_defaults=_clone_json_like(core.scenario_ydoc_defaults),
    )


def _built_in_scenario_content(scenario_id: str) -> Dict[str, Any]:
    if str(scenario_id or "").strip() != "web_desktop":
        return {}
    try:
        app = json.loads(json.dumps(((SEED.get("ui") or {}).get("application") or {})))
        data = json.loads(json.dumps((SEED.get("data") or {})))
    except Exception:
        return {}
    catalog = data.get("catalog") if isinstance(data, dict) else {}
    if not isinstance(catalog, dict):
        catalog = {}
    return {
        "id": "web_desktop",
        "ui": {"application": app if isinstance(app, dict) else {}},
        "registry": {},
        "catalog": catalog,
        "data": data if isinstance(data, dict) else {},
    }


def _load_scenario_switch_content(scenario_id: str, *, space: str) -> Dict[str, Any]:
    content = scenarios_loader.read_content(scenario_id, space=space)
    if isinstance(content, dict) and content:
        return content
    fallback = _built_in_scenario_content(scenario_id)
    if fallback:
        _log.info("desktop.scenario.set: using built-in fallback content for scenario=%s", scenario_id)
        return fallback
    return {}


def _scenario_exists_in_webspace(scenario_id: str, *, space: str, webspace_id: str | None = None,
                                require_admission: bool = False, workspace_is_dev: bool | None = None,
                                bound_trial: RuntimeAuthorityObservation | None = None) -> bool:
    # The switch transaction has already classified the manifest. DEV uses
    # mutable development sources and need not rediscover production channels.
    if bound_trial is not None or (webspace_id and workspace_is_dev is not True):
        from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable
        from adaos.services.applications.runtime_selection import (
            addressed_scenario_release_observation,
            selected_application,
            selected_trial,
            verify_bound_trial_scenario_source,
        )

        try:
            ctx = get_ctx()
            if bound_trial is not None:
                if webspace_id is None or not isinstance(bound_trial.authority, RuntimeSelection) or workspace_is_dev is True:
                    raise TrialRuntimeUnavailable("Trial selection does not belong to this Workspace")
                if verify_bound_trial_scenario_source(ctx, webspace_id, scenario_id, bound_trial):
                    return True
                # Another owner commit can advance the projection cut while
                # the original Workspace placement stays valid. Reobserve its
                # addressed authority before opening the same Trial source.
                current = addressed_scenario_release_observation(
                    ctx, webspace_id, scenario_id, workspace_is_dev=workspace_is_dev, open_destination=False,
                )
                if (current is None or current.digest != bound_trial.digest
                        or not verify_bound_trial_scenario_source(ctx, webspace_id, scenario_id, current)):
                    raise TrialRuntimeUnavailable("Trial selection changed before scenario source verification")
                return True

            classification = {"workspace_is_dev": workspace_is_dev} if workspace_is_dev is not None else {}
            application = selected_application(ctx, webspace_id, "scenario", scenario_id, **classification)
            if str(getattr(application, "runtime_root_ref", "") or "").strip() == "workspace":
                return True
            selected = selected_trial(ctx, webspace_id, "scenario", scenario_id)
            if selected is not None:
                selected.verified_source(selected.component("scenario", scenario_id))
                return True
        except TrialRuntimeUnavailable:
            if require_admission:
                raise
            # An unavailable selected Trial is a degraded desktop, not a failed
            # catalog. Do not fall back to a same-named development source.
            return False
        except AttributeError as exc:
            if bound_trial is not None:
                raise TrialRuntimeUnavailable("Trial scenario source is unavailable") from exc
            # Recovery/diagnostic callers may provide a deliberately minimal
            # context without Application paths. The scenario loader remains
            # the authoritative compatibility fallback in that environment.
            pass
    return _scenario_exists_for_switch(scenario_id, space=space)


def _scenario_exists_for_switch(scenario_id: str, *, space: str) -> bool:
    if _built_in_scenario_content(scenario_id):
        return True
    try:
        return bool(scenarios_loader.scenario_exists(scenario_id, space=space))
    except Exception:
        return False


def _scenario_exists_for_source_mode(scenario_id: str | None, *, source_mode: str, webspace_id: str | None = None) -> bool | None:
    token = str(scenario_id or "").strip()
    if not token:
        return None
    return _scenario_exists_in_webspace(token, space=_scenario_loader_space(source_mode), webspace_id=webspace_id)


def _build_webspace_validation(
    *,
    source_mode: str,
    stored_home_scenario: str | None,
    effective_home_scenario: str,
    current_scenario: str | None,
    webspace_id: str | None = None,
    scenario_exists: Any | None = None,
) -> dict[str, Any]:
    exists = scenario_exists or _scenario_exists_for_source_mode
    stored_home_exists = exists(stored_home_scenario, source_mode=source_mode)
    effective_home_exists = bool(exists(effective_home_scenario, source_mode=source_mode))
    current_exists = exists(current_scenario, source_mode=source_mode, webspace_id=webspace_id)

    degraded = False
    reason = None
    recommended_action = None
    if stored_home_scenario and stored_home_exists is False and current_scenario and current_exists is False:
        degraded = True
        reason = "current_and_home_scenario_missing"
        recommended_action = "reload_or_reset"
    elif current_scenario and current_exists is False:
        degraded = True
        reason = "current_scenario_missing"
        recommended_action = "reload_or_reset"
    elif stored_home_scenario and stored_home_exists is False:
        degraded = True
        reason = "home_scenario_missing"
        recommended_action = "go_home_or_set_home"
    elif effective_home_exists is False:
        degraded = True
        reason = "effective_home_scenario_missing"
        recommended_action = "set_home_or_reset"

    return {
        "stored_home_scenario_exists": stored_home_exists,
        "home_scenario_exists": effective_home_exists,
        "current_scenario_exists": current_exists,
        "degraded": degraded,
        "validation_reason": reason,
        "recommended_action": recommended_action,
    }


def _with_webspace_validation(
    *,
    source_mode: str,
    stored_home_scenario: str | None,
    effective_home_scenario: str,
    current_scenario: str | None,
    payload: dict[str, Any],
    scenario_exists: Any | None = None,
) -> dict[str, Any]:
    payload.update(
        _build_webspace_validation(
            source_mode=source_mode,
            stored_home_scenario=stored_home_scenario,
            effective_home_scenario=effective_home_scenario,
            current_scenario=current_scenario,
            webspace_id=payload.get("id"),
            scenario_exists=scenario_exists,
        )
    )
    return payload


def _preflight_validated_scenario(
    scenario_id: str | None,
    *,
    source_mode: str,
    resolution: str,
    webspace_id: str | None = None,
) -> tuple[str, str, dict[str, Any]]:
    requested = str(scenario_id or "").strip() or None
    requested_exists = _scenario_exists_for_source_mode(requested, source_mode=source_mode, webspace_id=webspace_id)
    if requested and requested_exists:
        return requested, resolution, {
            "requested_scenario_id": requested,
            "resolved_scenario_id": requested,
            "requested_scenario_exists": True,
            "fallback_applied": False,
            "reason": None,
        }

    fallback = "web_desktop"
    fallback_exists = bool(_scenario_exists_for_source_mode(fallback, source_mode=source_mode))
    if requested and fallback_exists:
        return fallback, f"{resolution}_fallback", {
            "requested_scenario_id": requested,
            "resolved_scenario_id": fallback,
            "requested_scenario_exists": bool(requested_exists),
            "fallback_applied": True,
            "reason": "scenario_missing",
        }

    return str(requested or ""), resolution, {
        "requested_scenario_id": requested,
        "resolved_scenario_id": requested,
        "requested_scenario_exists": bool(requested_exists),
        "fallback_applied": False,
        "reason": "scenario_missing" if requested else "scenario_unresolved",
    }


def _scenario_loader_space(source_mode: str) -> str:
    return "dev" if str(source_mode or "").strip().lower() == "dev" else "workspace"


def _materialization_content_stamp(path: Path) -> dict[str, Any] | None:
    """Describe materialization input by content, never by physical slot.

    Runtime skill releases are extracted below alternating A/B slot paths.
    Those paths and their mtimes are delivery details, not semantic inputs.
    A content digest preserves exact invalidation while allowing an unchanged
    skill closure to reuse the materialization cache after a core update.
    """

    try:
        content = path.read_bytes()
        return {"name": path.name, "digest": hashlib.sha256(content).hexdigest(), "size": len(content)}
    except Exception:
        return None


def _skill_sources_fingerprint_for_materialization(
    source_mode: str, *, timing_sink: dict[str, float] | None = None,
) -> str:
    started = time.perf_counter()
    mode = _scenario_loader_space(source_mode)
    cache = _RUNTIME.cache
    for _ in range(2):
        generation = cache.skill_declarations_generation()
        now = time.monotonic()
        cached = cache.get_skill_source_fingerprint(mode, expected_generation=generation)
        if cached is not None and now - float(cached[0]) <= _skill_source_fingerprint_cache_ttl_s():
            if timing_sink is not None:
                timing_sink["cache_hit"] = _elapsed_ms(started)
            return str(cached[1] or "")
        fingerprint = _observe_skill_source_fingerprint(mode, timing_sink=timing_sink)
        if not fingerprint or cache.put_skill_source_fingerprint(mode, now, fingerprint, expected_generation=generation):
            return fingerprint
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    raise NavigationProjectionUnavailable("skill_source_generation_changed")


def _observe_skill_source_fingerprint(mode: str, *, timing_sink: dict[str, float] | None = None) -> str:
    try:
        paths = get_ctx().paths
    except Exception:
        return ""
    phase_started = time.perf_counter()
    try:
        skills = get_local_skill_capacity()
    except Exception:
        skills = []
    if not isinstance(skills, list):
        skills = []
    if timing_sink is not None:
        timing_sink["capacity"] = _elapsed_ms(phase_started)

    selected: list[dict[str, Any]] = []
    for rec in skills:
        if not isinstance(rec, Mapping) or not rec.get("active", True):
            continue
        name = str(rec.get("name") or rec.get("id") or "").strip()
        if not name:
            continue
        selected.append(
            {
                "name": name,
                "version": str(rec.get("version") or "unknown"),
                "dev": bool(rec.get("dev", False)),
            }
        )
    if not any(item.get("name") == "web_desktop_skill" for item in selected):
        selected.append({"name": "web_desktop_skill", "version": "built-in", "dev": False})
    selected.sort(key=lambda item: str(item.get("name") or ""))

    skill_roots = {}
    for space in (["dev", "default"] if mode == "dev" else ["default"]):
        try:
            skill_roots[space] = Path(paths.dev_skills_dir() if space == "dev" else paths.skills_dir())
        except Exception:
            continue
    try:
        repo_root_attr = getattr(paths, "repo_root", None)
        repo_root = repo_root_attr() if callable(repo_root_attr) else repo_root_attr
        fallback_root = Path(repo_root).expanduser().resolve() / ".adaos/workspace/skills" if repo_root else None
    except Exception:
        fallback_root = None

    phase_started = time.perf_counter()
    stamps: list[dict[str, Any]] = []
    for item in selected:
        skill_name = item["name"]
        for space, root in skill_roots.items():
            skill_dir = root / skill_name
            if fallback_root is not None and not (skill_dir / "webui.json").exists():
                fallback = fallback_root / skill_name
                if (fallback / "webui.json").exists():
                    skill_dir = fallback
            for candidate in (skill_dir / "skill.yaml", skill_dir / "webui.json"):
                stamp = _materialization_content_stamp(Path(candidate))
                if stamp is not None:
                    stamp["skill"] = skill_name
                    stamp["space"] = space
                    stamps.append(stamp)
    if timing_sink is not None:
        timing_sink["source_content"] = _elapsed_ms(phase_started)
    phase_started = time.perf_counter()
    fingerprint = _fingerprint_json_like(
        {
            "mode": mode,
            "skills": selected,
            "stamps": stamps,
        }
    )
    if timing_sink is not None:
        timing_sink["fingerprint"] = _elapsed_ms(phase_started)
    return fingerprint


def _scenario_source_fingerprint_for_materialization(scenario_id: str, *, source_mode: str) -> str:
    token = str(scenario_id or "").strip()
    if not token:
        return ""
    loader_space = _scenario_loader_space(source_mode)
    try:
        source_fingerprint = scenarios_loader.scenario_source_fingerprint(token, space=loader_space)
    except Exception:
        source_fingerprint = ""
    if source_fingerprint:
        return f"{loader_space}:{source_fingerprint}"
    fallback = _built_in_scenario_content(token)
    if fallback:
        return f"{loader_space}:builtin:{_fingerprint_json_like(fallback)[:16]}"
    return f"{loader_space}:current"


@dataclass(frozen=True, slots=True)
class ScenarioSwitchIdentityBasis:
    """One addressed shared input cut; aggregate consumer rechecks before disclosure."""

    webspace_id: str
    source_mode: str
    registry_cut: MaterializationReadCut
    skill_fingerprint: str
    desktop_scenarios: tuple[tuple[str, ...], ...]
    desktop_overlay: dict[str, Any]
    skill_source_generation: int

    @property
    def registry_generation(self) -> int:
        return self.registry_cut.generation


def _scenario_identity_desktop_overlay(webspace_id: str, *, workspace_row: Any = None) -> dict[str, Any]:
    overlay = (
        _workspace_overlay_observation(webspace_id, workspace_row)
        if workspace_row is not None else describe_webspace_overlay_state(webspace_id)
    )
    # currentScenario/Home are Workspace selection facts, not desktop
    # declarative content. A first selector commit must not invalidate an
    # otherwise identical resident payload.
    return {key: value for key, value in overlay.items() if key != "has_overlay"}


def _observe_current_identity_desktop_overlay(
    webspace_id: str, *, workspace_row: Any = None,
) -> dict[str, Any] | None:
    """Bound Open/observation cannot initialize or normalize a native Workspace."""
    row = workspace_row if workspace_row is not None else workspace_index.observe_workspace_manifest(webspace_id)
    if row is None or row.is_dev or row.effective_source_mode != "workspace":
        return None
    return _scenario_identity_desktop_overlay(webspace_id, workspace_row=row)


def _shared_desktop_projection_context(
    initial_cut: str | None, runtime: Any,
    desktop_scenarios: Iterable[tuple[str, ...]], desktop_overlay: Mapping[str, Any],
) -> dict[str, Any] | None:
    admission = runtime._last_desktop_catalog_admission
    if not initial_cut or admission is None:
        return None
    fingerprint, valid_until = admission
    if valid_until is not None and time.time() >= valid_until:
        return None
    return {
        "schema": "adaos.shared_projection_context.v1",
        "cut": initial_cut,
        "fingerprint": _fingerprint_json_like({
            "desktop_scenarios": list(desktop_scenarios), "desktop_overlay": desktop_overlay,
            "admission": fingerprint,
        }),
        "valid_until": valid_until,
    }


def prepare_scenario_switch_identity_basis(
    webspace_id: str, source_mode: str, *, workspace_row: Any = None,
    timing_sink: dict[str, float] | None = None,
) -> ScenarioSwitchIdentityBasis | None:
    """Capture the preliminary shared inputs of one passive aggregate read.

    This is not a current or independently publishable observation. The
    consumer qualifies its bounded candidate batch under this exact cut
    before candidate expansion, and rechecks the cut before disclosure
    (including an empty batch). A separate immediate cut read here would
    only repeat the next owner check.
    """
    if _scenario_loader_space(source_mode) == "dev":
        return None
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    timings = timing_sink if timing_sink is not None else {}
    phase_started = time.perf_counter()
    ctx = get_ctx()
    navigation = ApplicationRegistryProjection(Path(ctx.paths.state_dir())).navigation
    registry_cut = navigation.materialization_cut(space=source_mode, webspace_id=webspace_id)
    timings["shared_basis.registry_cut"] = _elapsed_ms(phase_started)
    if registry_cut is None:
        return None
    phase_started = time.perf_counter()
    skill_timings: dict[str, float] = {}
    skill_source_generation = _RUNTIME.cache.skill_declarations_generation()
    skill_fingerprint = _skill_sources_fingerprint_for_materialization(source_mode, timing_sink=skill_timings)
    timings["shared_basis.skill_sources"] = _elapsed_ms(phase_started)
    timings.update({f"shared_basis.skill_sources.{key}": value for key, value in skill_timings.items()})
    phase_started = time.perf_counter()
    desktop_runtime = WebspaceScenarioRuntime(ctx)
    rows = desktop_runtime._list_desktop_scenarios(
        space=source_mode, webspace_id=webspace_id, require_addressed=True,
        observed_cut=registry_cut.desktop_cut,
    )
    timings["shared_basis.desktop_catalog"] = _elapsed_ms(phase_started)
    timings.update({f"shared_basis.desktop_catalog.{key}": value
                    for key, value in desktop_runtime._last_desktop_catalog_timings_ms.items()})
    phase_started = time.perf_counter()
    overlay = _observe_current_identity_desktop_overlay(webspace_id, workspace_row=workspace_row)
    timings["shared_basis.overlay"] = _elapsed_ms(phase_started)
    if overlay is None or skill_source_generation != _RUNTIME.cache.skill_declarations_generation():
        return None
    return ScenarioSwitchIdentityBasis(
        webspace_id, source_mode, registry_cut, skill_fingerprint, tuple(rows), overlay, skill_source_generation,
    )


def _scenario_switch_materialization_identity(
    *,
    webspace_id: str,
    scenario_id: str,
    source_mode: str,
    timing_sink: dict[str, float] | None = None,
    require_addressed: bool = False,
    basis: ScenarioSwitchIdentityBasis | None = None,
    authority_sink: dict[str, Any] | None = None,
    retention_sink: dict[str, Any] | None = None,
    candidate_observation: ComponentCandidates | None = None,
) -> dict[str, Any] | None:
    started = time.perf_counter()
    phases_ms = timing_sink if timing_sink is not None else {}
    target_webspace = str(webspace_id or "").strip()
    target_scenario = str(scenario_id or "").strip()
    runtime_authority_source = "not_applicable"
    if retention_sink is not None:
        retention_sink.clear()
    if not target_webspace or not target_scenario:
        return None
    if basis is not None and (basis.webspace_id != target_webspace or basis.source_mode != source_mode):
        raise ValueError("scenario identity basis scope mismatch")
    if candidate_observation is not None:
        if not require_addressed or basis is None or authority_sink is None:
            raise ValueError("candidate observation requires the current shared owner basis")
        if (candidate_observation.generation, candidate_observation.epoch_id) != (
                basis.registry_cut.generation, basis.registry_cut.epoch_id):
            return None
    phase_started = time.perf_counter()
    skill_source_generation = (basis.skill_source_generation if basis is not None
                               else _RUNTIME.cache.skill_declarations_generation())
    skill_fingerprint = basis.skill_fingerprint if basis is not None else _skill_sources_fingerprint_for_materialization(source_mode)
    phases_ms["skill_sources"] = _elapsed_ms(phase_started)
    from adaos.services.applications.runtime_selection import (
        addressed_runtime_authority_fingerprint,
        indexed_trial_resolution,
        observed_scenario_open_authority,
        selected_application,
        selected_trial,
        selected_trial_exact,
    )

    phase_started = time.perf_counter()
    ctx = get_ctx()
    phases_ms["context"] = _elapsed_ms(phase_started)
    # A development Webspace is owned by the mutable DEV sources selected by
    # ``source_mode``. Production RuntimeSelection records are neither an
    # authority nor an invalidation input there. Walking them was semantically
    # wrong (a selected Trial could leak into DEV admission) and made the first
    # scenario switch scan the complete Application catalog before a cached
    # materialization could be addressed.
    is_dev_source = _scenario_loader_space(source_mode) == "dev"
    trial_authority = None
    shared_projection_context = None
    open_observations: list[Any] = []
    owner_observations: list[Any] = []
    if is_dev_source:
        runtime_authority_source = "dev_source"
        selected = None
        application = None
        dependencies_fingerprint = None
    else:
        from adaos.services.applications.runtime_selection import runtime_authority_fingerprint
        from adaos.services.application_registry_projection import ApplicationRegistryProjection
        from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable

        owner = getattr(ctx, "authority_context", None) or ctx
        require_addressed = require_addressed or bool(getattr(owner, "application_registry_profile_required", False))
        state_dir = Path(ctx.paths.state_dir())
        navigation = ApplicationRegistryProjection(state_dir).navigation
        # Basis consumers share one relevant owner cut and recheck it before
        # returning the aggregate observation. Individual exact file reads
        # do not need their own redundant global generation snapshots.
        phase_started = time.perf_counter()
        want_shared = retention_sink is not None and basis is None and str(source_mode).lower() == "workspace"
        registry_cut = (basis.registry_cut if basis is not None else
                        navigation.materialization_cut(space=source_mode, include_shared=want_shared,
                                                       webspace_id=target_webspace))
        phases_ms["registry_cut"] = _elapsed_ms(phase_started) if basis is None else 0.0
        addressed = registry_cut is not None
        current_generation = registry_cut.generation if addressed else None
        if require_addressed and not addressed:
            return None
        phase_started = time.perf_counter()
        shared_cut = registry_cut.shared_render_cut if want_shared and addressed else None
        desktop_runtime = None
        if basis is not None:
            desktop_scenarios = list(basis.desktop_scenarios)
        else:
            desktop_runtime = WebspaceScenarioRuntime(ctx)
            desktop_scenarios = desktop_runtime._list_desktop_scenarios(
                space=source_mode, webspace_id=target_webspace,
                **({"require_addressed": True} if require_addressed else {}),
                **({"observed_cut": registry_cut.desktop_cut} if addressed else {}),
            )
        phases_ms["desktop_catalog"] = _elapsed_ms(phase_started)
        phase_started = time.perf_counter()
        if basis is not None:
            desktop_overlay = basis.desktop_overlay
        elif require_addressed:
            desktop_overlay = _observe_current_identity_desktop_overlay(target_webspace)
        else:
            desktop_overlay = _scenario_identity_desktop_overlay(target_webspace)
        phases_ms["desktop_overlay"] = _elapsed_ms(phase_started)
        if desktop_overlay is None:
            return None
        phase_started = time.perf_counter()
        application = selected_application(
            ctx,
            target_webspace,
            "scenario",
            target_scenario,
            workspace_is_dev=False,
            **({"require_addressed": True} if require_addressed else {}),
            **({"component_observation": open_observations} if require_addressed and authority_sink is not None else {}),
            **({"authority_observation": owner_observations} if addressed else {}),
            **({"candidate_observation": candidate_observation} if candidate_observation is not None else {}),
        )
        if open_observations and (open_observations[0].generation, open_observations[0].epoch_id) != (
                current_generation, registry_cut.epoch_id if addressed else None):
            return None
        phases_ms["selected_application"] = _elapsed_ms(phase_started)
        runtime_root_ref = str(
            getattr(application, "runtime_root_ref", "") or ""
        ).strip()
        if application is None or runtime_root_ref != "workspace":
            phase_started = time.perf_counter()
            if addressed and application is not None:
                # Once the selected Application/release is known, a shared
                # provider elsewhere cannot redefine this launch authority.
                selected = selected_trial_exact(
                    ctx, target_webspace, application.application_id,
                    application.release_digest, "scenario", target_scenario,
                    workspace_classified=True,
                )
                if selected is None:
                    raise TrialRuntimeUnavailable("Selected Application runtime changed during materialization")
                trial_authority = application
            else:
                indexed_trial = indexed_trial_resolution(
                    ctx, target_webspace, "scenario", target_scenario,
                    authority_observation=owner_observations,
                ) if addressed else None
                if indexed_trial is not None:
                    selected, trial_authority = indexed_trial
                elif require_addressed:
                    return None
                else:
                    selected = selected_trial(ctx, target_webspace, "scenario", target_scenario)
            phases_ms["selected_trial"] = _elapsed_ms(phase_started)
        else:
            selected = None
        phase_started = time.perf_counter()
        runtime_authority = addressed_runtime_authority_fingerprint(
            state_dir, application, selected, trial_authority=trial_authority,
            prepared_generation=current_generation,
            observation=owner_observations[0] if owner_observations else None,
        ) if addressed else None
        if runtime_authority is None:
            if require_addressed:
                return None
            runtime_authority_source = "compatibility_global_scan"
            runtime_authority = runtime_authority_fingerprint(state_dir)
        elif application is None and selected is None:
            runtime_authority_source = "addressed_profile_no_selection"
        else:
            runtime_authority_source = "addressed_owner_witnesses"
        phases_ms["runtime_authority"] = _elapsed_ms(phase_started)
        phase_started = time.perf_counter()
        dependencies_fingerprint = _fingerprint_json_like(
            {
                "desktop_scenarios": desktop_scenarios,
                "runtime_authority": runtime_authority,
                "desktop_overlay": desktop_overlay,
            }
        )
        phases_ms["dependencies_fingerprint"] = _elapsed_ms(phase_started)
        if (
            shared_cut and desktop_runtime is not None and application is not None
            and selected is None and runtime_root_ref == "workspace"
        ):
            phase_started = time.perf_counter()
            try:
                from adaos.services.applications.lifecycle import workspace_release_kind
                from adaos.services.applications.store import ApplicationStore

                if workspace_release_kind(ApplicationStore(state_dir), application.application_id,
                                          application.release_digest) == "stable":
                    shared_projection_context = _shared_desktop_projection_context(
                        shared_cut, desktop_runtime, desktop_scenarios, desktop_overlay,
                    )
            except (OSError, RuntimeError, ValueError):
                # A release-stage observation is required only to qualify
                # this shared retention optimization, never to widen Open.
                shared_projection_context = None
            phases_ms["shared_projection_context"] = _elapsed_ms(phase_started)
    if selected is not None:
        source_fingerprint = f"trial:{selected.release_digest}"
        phases_ms["scenario_source"] = 0.0  # immutable release, no Workspace source walk
        # The selected immutable Trial is itself the exact page authority.  A
        # RuntimeSelection created before per-Webspace binding may not be found
        # by ``selected_application`` even though ``selected_trial`` admitted
        # this package.  Omitting the project id here forces every page data
        # read to rediscover all installed Applications and makes first paint
        # both slow and ambiguous.
        application_id = (
            trial_authority.application_id if trial_authority is not None else
            application.application_id if application is not None and application.release_digest == selected.release_digest
            else selected.project_id
        )
        application_release_digest = selected.release_digest
    else:
        phase_started = time.perf_counter()
        source_fingerprint = _scenario_source_fingerprint_for_materialization(
            target_scenario, source_mode=source_mode,
        )
        phases_ms["scenario_source"] = _elapsed_ms(phase_started)
        application_id = application.application_id if application is not None else None
        application_release_digest = (
            application.release_digest if application is not None else None
        )
    phase_started = time.perf_counter()
    identity = canonical_materialization_identity(
        webspace_id=target_webspace,
        scenario_id=target_scenario,
        source_fingerprint=source_fingerprint,
        # Resolver output changed without a package-byte change: retain old
        # disk snapshots for recovery, but prepare the explicit workspace
        # data defaults under a different current policy identity.
        policy_fingerprint=f"{_RESOLVER_POLICY_PROFILE}:skills:{skill_fingerprint or ''}",
        dependencies_fingerprint=dependencies_fingerprint,
        revision=selected.candidate_id if selected is not None else None,
        application_id=application_id,
        application_release_digest=application_release_digest,
        runtime_authority_digest=owner_observations[0].digest if owner_observations else None,
    )
    phases_ms["canonical_identity"] = _elapsed_ms(phase_started)
    effective_authority = trial_authority or application
    selected_placement = (
        isinstance(effective_authority, RuntimeSelection) and effective_authority.webspace_id == target_webspace
    )
    intended_authority = None
    intended_observations = list(owner_observations)
    if authority_sink is not None and require_addressed and not is_dev_source and not selected_placement:
        open_started = time.perf_counter()
        # The explicit Open owner starts with the selected application, not
        # a global Trial inferred from a component dependency. Keep the same
        # destination resolution as addressed_scenario_release_observation.
        intended_authority = observed_scenario_open_authority(ctx, target_webspace, target_scenario, application,
            indexed_application_ids=open_observations[0].runtime_entrypoint_ids if open_observations else None,
            authority_observation=intended_observations)
        phases_ms["open_authority"] = _elapsed_ms(open_started)
    cut_started = time.perf_counter()
    if require_addressed and is_dev_source:
        return None
    if not is_dev_source and basis is None and addressed and (require_addressed or shared_projection_context):
        # The final membership/desktop/optional access observation is one
        # read transaction. An access-cut change discards only shared
        # retention; an identity-cut change cannot certify exact Open.
        try:
            current_cut = navigation.materialization_cut(
                space=source_mode, include_shared=shared_projection_context is not None, webspace_id=target_webspace,
            )
        except (OSError, RuntimeError, ValueError):
            current_cut = None
        if current_cut is None or not registry_cut.same_identity(current_cut):
            if require_addressed:
                return None
            shared_projection_context = None
        elif shared_projection_context and current_cut.shared_render_cut != shared_cut:
            shared_projection_context = None
    phases_ms["registry_cut_recheck"] = _elapsed_ms(cut_started)
    if skill_source_generation != _RUNTIME.cache.skill_declarations_generation():
        return None
    if retention_sink is not None and shared_projection_context:
        # This is a fresh, navigation-local retention witness, not semantic
        # materialization identity. Epoch/access changes must prune retained
        # document branches without invalidating an otherwise exact resident
        # or on-disk payload.
        retention_sink.update(shared_projection_context, identity_key_hash=identity["key_hash"],
            webspace_id=identity["webspace_id"], scenario_id=identity["scenario_id"],
            application_id=identity["application_id"], release_digest=identity["application_release_digest"])
    if authority_sink is not None:
        authority_sink.update(
            application_id=application_id,
            release_digest=application_release_digest,
            runtime_root_ref=getattr(effective_authority, "runtime_root_ref", None),
            selected_placement=selected_placement,
            open_authority=intended_authority,
            authority_observation=owner_observations[0] if owner_observations else None,
            open_authority_observation=(intended_observations[0] if intended_authority is not None
                                       and intended_observations and intended_observations[0].authority == intended_authority
                                       else None),
            runtime_authority_source=runtime_authority_source,
        )
    total_ms = _elapsed_ms(started)
    if total_ms >= 250.0:
        _log.warning(
            "scenario materialization identity slow webspace=%s scenario=%s source_mode=%s "
            "dev_source=%s runtime_authority_source=%s total_ms=%.3f phases_ms=%s",
            target_webspace,
            target_scenario,
            source_mode,
            is_dev_source,
            runtime_authority_source,
            total_ms,
            phases_ms,
        )
    return identity


def _env_flag_enabled(name: str) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _env_flag_default_enabled(name: str) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return True
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _skill_decls_cache_ttl_s() -> float:
    raw = str(os.getenv("ADAOS_WEBSPACE_SKILL_DECLS_CACHE_TTL_S") or "").strip()
    if raw:
        try:
            return max(0.0, min(float(raw), 3600.0))
        except Exception:
            pass
    return _SKILL_DECLS_CACHE_TTL_S


def _skill_source_fingerprint_cache_ttl_s() -> float:
    raw = str(os.getenv("ADAOS_WEBSPACE_SKILL_SOURCE_FINGERPRINT_TTL_S") or "").strip()
    if raw:
        try:
            return max(0.0, min(float(raw), 3600.0))
        except Exception:
            pass
    return _SKILL_SOURCE_FINGERPRINT_CACHE_TTL_S


def _preserve_live_state_on_rebuild_enabled() -> bool:
    return _env_flag_enabled("ADAOS_WEBSPACE_REBUILD_PRESERVE_LIVE_STATE")


def _publish_live_room_during_rebuild_enabled() -> bool:
    return _env_flag_enabled("ADAOS_WEBSPACE_REBUILD_LIVE_ROOM_UPDATES")


def _publish_live_room_for_rebuild(action: str) -> bool:
    action_token = str(action or "").strip().lower()
    if action_token == "runtime_selection_refresh":
        return True
    if action_token == "scenario_switch_rebuild":
        return False
    if action_token == "builder_revision_apply":
        return _env_flag_default_enabled("ADAOS_BUILDER_REVISION_LIVE_ROOM_UPDATES")
    return _publish_live_room_during_rebuild_enabled()


def _builder_revision_projection_refresh_enabled() -> bool:
    return _env_flag_enabled("ADAOS_BUILDER_REVISION_REFRESH_PROJECTION_RULES")


def _builder_revision_rebuild_prefers_live_room() -> bool:
    return _env_flag_enabled("ADAOS_BUILDER_REVISION_REBUILD_PREFER_LIVE_ROOM")


def _builder_revision_detached_direct_live_room_updates_enabled() -> bool:
    return _env_flag_enabled("ADAOS_BUILDER_REVISION_DETACHED_DIRECT_LIVE_ROOM_UPDATES")


def _semantic_rebuild_timeout_s(action: str) -> float | None:
    action_token = str(action or "").strip().lower()
    if action_token == "builder_revision_apply":
        env_name = "ADAOS_BUILDER_REVISION_REBUILD_TIMEOUT_S"
        default_timeout = "30"
    elif action_token == "startup_materialization_hydration":
        env_name = "ADAOS_WEBSPACE_STARTUP_HYDRATION_TIMEOUT_S"
        default_timeout = "20"
    else:
        env_name = "ADAOS_WEBSPACE_REBUILD_TIMEOUT_S"
        default_timeout = "30"
    raw = os.getenv(env_name)
    if raw is None and action_token not in {
        "builder_revision_apply",
        "startup_materialization_hydration",
    }:
        return None
    try:
        value = float(str(raw or default_timeout).strip())
    except Exception:
        value = 30.0
    if value <= 0:
        return None
    return max(1.0, value)


def _refresh_live_room_after_rebuild_enabled() -> bool:
    return _env_flag_default_enabled("ADAOS_WEBSPACE_REBUILD_REFRESH_LIVE_ROOM")


def _rebuild_action_refreshes_live_room(action: str) -> bool:
    action_token = str(action or "").strip().lower()
    if (
        action_token == "startup_materialization_hydration"
        and not runtime_shared_state_write_authorized()
    ):
        return False
    if action_token in {
        "startup_materialization_hydration",
        "scenario_switch_rebuild",
        "builder_revision_apply",
        "builder_aprobation_apply",
        "reload",
        "reset",
        "restore",
        "artifact_subscription_sync",
    }:
        return True
    return action_token.startswith("skill_") and action_token.endswith("_sync")


def _rebuild_action_applies_live_payload(action: str) -> bool:
    action_token = str(action or "").strip().lower()
    if action_token in {
        "startup_materialization_hydration",
        "scenario_switch_rebuild",
        "builder_revision_apply",
        "builder_aprobation_apply",
        "reload",
        "reset",
        "artifact_subscription_sync",
    }:
        return True
    return action_token.startswith("skill_") and action_token.endswith("_sync")


def _defer_live_room_refresh_for_rebuild(action: str) -> bool:
    action_token = str(action or "").strip()
    return action_token == "builder_revision_apply" and _env_flag_enabled(
        "ADAOS_BUILDER_REVISION_DEFER_LIVE_ROOM_REFRESH"
    )


def _live_room_refresh_debounce_s() -> float:
    raw = os.getenv("ADAOS_WEBSPACE_LIVE_ROOM_REFRESH_DEBOUNCE_S")
    try:
        value = float(str(raw or "").strip())
    except Exception:
        value = 0.2
    return max(0.0, min(value, 10.0))


def _scenario_switch_background_route_yield_s() -> float:
    raw = os.getenv("ADAOS_WEBSPACE_SCENARIO_SWITCH_BACKGROUND_ROUTE_YIELD_S")
    if raw is None and _env_flag_enabled("ADAOS_TESTING"):
        return 0.0
    try:
        value = float(str(raw if raw is not None else "0.02").strip())
    except Exception:
        value = 0.02
    return max(0.0, min(value, 1.0))


def _builder_revision_fresh_doc_rebuild_enabled() -> bool:
    return _env_flag_default_enabled("ADAOS_BUILDER_REVISION_FRESH_DOC_REBUILD")


def _builder_revision_replace_ystore_snapshot_enabled() -> bool:
    return _env_flag_default_enabled("ADAOS_BUILDER_REVISION_REPLACE_YSTORE_SNAPSHOT")


def _scenario_switch_inline_listing_sync_enabled() -> bool:
    if _env_flag_enabled("ADAOS_TESTING") and os.getenv("ADAOS_WEBSPACE_SCENARIO_SWITCH_INLINE_LISTING_SYNC") is None:
        return False
    return _env_flag_enabled("ADAOS_WEBSPACE_SCENARIO_SWITCH_INLINE_LISTING_SYNC")


def _defer_workflow_sync_for_rebuild(action: str) -> bool:
    if str(action or "").strip() != "scenario_switch_rebuild":
        return False
    if _env_flag_enabled("ADAOS_TESTING") and os.getenv("ADAOS_WEBSPACE_SCENARIO_SWITCH_DEFER_WORKFLOW_SYNC") is None:
        return False
    return _env_flag_default_enabled("ADAOS_WEBSPACE_SCENARIO_SWITCH_DEFER_WORKFLOW_SYNC")


def _workflow_sync_for_rebuild_enabled(action: str) -> bool:
    action_token = str(action or "").strip()
    if action_token != "scenario_switch_rebuild":
        return action_token in {"restore", "reload", "reset"}
    explicit = os.getenv("ADAOS_WEBSPACE_SCENARIO_SWITCH_WORKFLOW_SYNC")
    if explicit is not None:
        return _env_flag_enabled("ADAOS_WEBSPACE_SCENARIO_SWITCH_WORKFLOW_SYNC")
    return _env_flag_enabled("ADAOS_WEBSPACE_SCENARIO_SWITCH_DEFER_WORKFLOW_SYNC")


def _workflow_sync_debounce_s() -> float:
    raw = os.getenv("ADAOS_WEBSPACE_WORKFLOW_SYNC_DEBOUNCE_S")
    try:
        value = float(str(raw or "").strip())
    except Exception:
        value = 0.2
    return max(0.0, min(value, 10.0))


def _materialization_worker_enabled() -> bool:
    explicit = os.getenv("ADAOS_MATERIALIZATION_WORKER")
    if explicit is not None:
        return _env_flag_enabled("ADAOS_MATERIALIZATION_WORKER")
    return not _env_flag_enabled("ADAOS_TESTING")


def _materialization_cpu_workers() -> int:
    raw = str(os.getenv("ADAOS_MATERIALIZATION_CPU_WORKERS") or "1").strip()
    try:
        value = int(raw)
    except Exception:
        value = 1
    return max(1, min(value, 4))


def _shutdown_materialization_cpu_executor() -> None:
    _RUNTIME.materialization_executor.shutdown()


async def _run_materialization_cpu(function: Any, /, *args: Any, **kwargs: Any) -> Any:
    # CLI one-shot execution has no persistent owner loop.  Running a resolver
    # that still holds any y_py-backed value in the shared CPU executor can
    # make its YDoc finalize on the worker thread during interpreter shutdown.
    # Keep this rare diagnostic/control path single-threaded; persistent API
    # runtimes continue to use the bounded executor.
    return await _RUNTIME.materialization_executor.run_cpu(
        function,
        *args,
        max_workers=_materialization_cpu_workers(),
        oneshot=str(os.getenv("ADAOS_DEV_TOOL_EXECUTION_MODE") or "").strip().lower() == "oneshot",
        **kwargs,
    )


async def _run_materialization_sources(function: Any, /, *args: Any, **kwargs: Any) -> Any:
    return await _RUNTIME.materialization_executor.run_sources(function, *args,
        oneshot=str(os.getenv("ADAOS_DEV_TOOL_EXECUTION_MODE") or "").strip().lower() == "oneshot",
        **kwargs)


atexit.register(_shutdown_materialization_cpu_executor)


async def _run_observed_materialization_cpu(timings, stage, function, /, *args, **kwargs):
    with capture_cpu_timings(timings, stage):
        return await _run_materialization_cpu(function, *args, **kwargs)


async def prepare_live_materialized_projection(
    ydoc: Y.YDoc, payload: Mapping[str, Any], timings: dict[str, float],
) -> _PreparedMaterializedProjection:
    """Keep canonical JSON/gzip preparation off a live room's owner loop."""
    from adaos.services.yjs.scenario_projection import observe_resident_projection_encodings

    started = time.perf_counter()
    resident = observe_resident_projection_encodings(ydoc, str(payload.get("scenario_id") or ""))
    _record_timing(timings, "projection_encoding_capture", started)
    # This is interactive delivery of an admitted request, not opportunistic
    # background warming. Reuse the existing bounded materialization lane.
    with capture_cpu_timings(timings, "projection_encoding", interactive=True):
        return await _run_materialization_cpu(_prepare_materialized_projection, payload, resident)


def _materialization_worker_timeout_s() -> float:
    raw = os.getenv("ADAOS_MATERIALIZATION_WORKER_TIMEOUT_S")
    try:
        value = float(str(raw or "180").strip())
    except Exception:
        value = 180.0
    return max(10.0, value)


def _materialization_worker_max_rss_bytes() -> int:
    raw = os.getenv("ADAOS_MATERIALIZATION_WORKER_MAX_RSS_MB")
    try:
        value = int(str(raw or "2048").strip())
    except Exception:
        value = 2048
    return max(256, value) * 1024 * 1024


def _materialization_worker_max_result_bytes() -> int:
    raw = os.getenv("ADAOS_MATERIALIZATION_WORKER_MAX_RESULT_MB")
    try:
        value = int(str(raw or "512").strip())
    except Exception:
        value = 512
    return max(16, value) * 1024 * 1024


async def _run_materialization_worker(
    webspace_id: str,
    *,
    mode: str,
    request_id: str | None = None,
    scenario_id: str | None = None,
    materialization_identity: Mapping[str, Any] | None = None,
    skill_decls_snapshot: Iterable[Mapping[str, Any]] | None = None,
    skill_decls_fingerprint: str | None = None,
    scenario_content_override: Mapping[str, Any] | None = None,
    skill_source_mode: str | None = None,
) -> dict[str, Any]:
    request = {
        "schema": "adaos.webspace.materialization_worker_request.v1",
        "mode": str(mode or "").strip(),
        "webspace_id": str(webspace_id or "").strip(),
        "request_id": str(request_id or "").strip() or None,
        "scenario_id": str(scenario_id or "").strip() or None,
        "materialization_identity": (
            _clone_json_like(materialization_identity)
            if isinstance(materialization_identity, Mapping)
            else None
        ),
        "skill_decls_snapshot": (
            [dict(item) for item in skill_decls_snapshot if isinstance(item, Mapping)]
            if skill_decls_snapshot is not None
            else None
        ),
        "skill_decls_fingerprint": str(skill_decls_fingerprint or "").strip() or None,
        "scenario_content_override": (
            _clone_json_like(scenario_content_override)
            if isinstance(scenario_content_override, Mapping)
            else None
        ),
        "skill_source_mode": str(skill_source_mode or "").strip() or None,
    }

    return await _RUNTIME.materialization_executor.run_worker(
        request,
        timeout_s=_materialization_worker_timeout_s(),
        max_rss_bytes=_materialization_worker_max_rss_bytes(),
        max_result_bytes=_materialization_worker_max_result_bytes(),
        result_adapter=lambda payload: _resolved_outputs_from_cache_payload(payload).to_registry_entry(),
    )

def _scenario_switch_mode() -> str:
    return _RUNTIME.scenario_switching.mode()


def _extract_scenario_sections_from_content(content: Mapping[str, Any] | None) -> tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    payload = _coerce_dict(content or {})
    ui_section = _coerce_dict(_coerce_dict(payload.get("ui") or {}).get("application") or {})
    registry_section = _coerce_dict(payload.get("registry") or {})
    catalog_section = _coerce_dict(payload.get("catalog") or {})
    return ui_section, catalog_section, registry_section, scenarios_loader.scenario_workspace_ydoc_defaults(payload)


def _read_legacy_materialized_scenario_sections(
    ui_map: Any,
    data_map: Any,
    registry_map: Any,
    scenario_id: str,
) -> tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    scenarios_ui = _mapping_get(ui_map, "scenarios") or {}
    scenario_ui_entry = _read_node_scoped_scenario_entry(scenarios_ui, scenario_id)
    scenario_app_ui = _coerce_dict(scenario_ui_entry.get("application") or {})

    scenarios_data = _mapping_get(data_map, "scenarios") or {}
    scenario_entry = _read_node_scoped_scenario_entry(scenarios_data, scenario_id)
    base_catalog = _coerce_dict(scenario_entry.get("catalog") or {})

    scenario_registry_map = _mapping_get(registry_map, "scenarios") or {}
    registry_entry = _read_node_scoped_scenario_entry(scenario_registry_map, scenario_id)
    return scenario_app_ui, base_catalog, registry_entry


def _resolve_scenario_sections_in_doc(
    ydoc: Any,
    *,
    webspace_id: str,
    scenario_id: str,
    source_mode: str,
) -> tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], Dict[str, Any], str, bool]:
    ui_map = ydoc.get_map("ui")
    data_map = ydoc.get_map("data")
    registry_map = ydoc.get_map("registry")

    loader_space = _scenario_loader_space(source_mode)
    content = _load_scenario_switch_content(scenario_id, space=loader_space)
    if isinstance(content, Mapping) and content:
        ui_section, catalog_section, registry_section, defaults = _extract_scenario_sections_from_content(content)
        return ui_section, catalog_section, registry_section, defaults, f"loader:{loader_space}", False

    scenario_app_ui, base_catalog, registry_entry = _read_legacy_materialized_scenario_sections(
        ui_map,
        data_map,
        registry_map,
        scenario_id,
    )
    if scenario_app_ui or base_catalog or registry_entry:
        _log.info(
            "resolver using legacy materialized scenario payload webspace=%s scenario=%s source_mode=%s",
            webspace_id,
            scenario_id,
            source_mode,
        )
        return scenario_app_ui, base_catalog, registry_entry, {}, "legacy_yjs", True

    _log.warning(
        "resolver found no canonical or legacy scenario payload webspace=%s scenario=%s source_mode=%s",
        webspace_id,
        scenario_id,
        source_mode,
    )
    return {}, {}, {}, {}, "missing", True


def _scenario_supports_catalog_controls(
    scenario_id: str,
    scenario_application: Mapping[str, Any] | None,
) -> bool:
    scenario_token = str(scenario_id or "").strip()
    if scenario_token == "web_desktop":
        return True
    app = _coerce_dict(scenario_application or {})
    desktop = _coerce_dict(app.get("desktop") or {})
    page_schema = _coerce_dict(desktop.get("pageSchema") or {})
    widgets = page_schema.get("widgets") or []
    if isinstance(widgets, list):
        for raw in widgets:
            if not isinstance(raw, Mapping):
                continue
            widget_type = str(raw.get("type") or "").strip()
            if widget_type == "desktop.widgets":
                return True
            data_source = _coerce_dict(raw.get("dataSource") or {})
            if (
                widget_type == "collection.grid"
                and str(data_source.get("transform") or "").strip() == "desktop.icons"
            ):
                return True
    topbar = desktop.get("topbar") or []
    if isinstance(topbar, list):
        for raw in topbar:
            if not isinstance(raw, Mapping):
                continue
            action = _coerce_dict(raw.get("action") or {})
            modal_id = str(action.get("openModal") or action.get("modalId") or "").strip()
            if modal_id in {"apps_catalog", "widgets_catalog"}:
                return True
    return False


def _collect_materialization_missing_branches(
    *,
    has_ui_application: bool,
    has_desktop_config: bool,
    has_desktop_page_schema: bool,
    has_apps_catalog_modal: bool,
    has_widgets_catalog_modal: bool,
    has_catalog_apps: bool,
    has_catalog_widgets: bool,
    has_data_desktop: bool,
    has_installed_apps: bool,
    has_installed_widgets: bool,
) -> list[str]:
    missing: list[str] = []
    if not has_ui_application:
        missing.append("ui.application")
    if not has_desktop_config:
        missing.append("ui.application.desktop")
    if not has_desktop_page_schema:
        missing.append("ui.application.desktop.pageSchema")
    if not has_apps_catalog_modal:
        missing.append("ui.application.modals.apps_catalog")
    if not has_widgets_catalog_modal:
        missing.append("ui.application.modals.widgets_catalog")
    if not has_catalog_apps:
        missing.append("data.catalog.apps")
    if not has_catalog_widgets:
        missing.append("data.catalog.widgets")
    if not has_data_desktop:
        missing.append("data.desktop")
    if not has_installed_apps:
        missing.append("data.installed.apps")
    if not has_installed_widgets:
        missing.append("data.installed.widgets")
    return missing


def _derive_materialization_readiness_state(
    *,
    ready: bool,
    current_scenario: str | None,
    has_ui_application: bool,
    has_desktop_config: bool,
    has_desktop_page_schema: bool,
    has_apps_catalog_modal: bool,
    has_widgets_catalog_modal: bool,
    has_catalog_apps: bool,
    has_catalog_widgets: bool,
    has_data_desktop: bool,
    has_installed_apps: bool,
    has_installed_widgets: bool,
) -> str:
    if ready:
        return "ready"
    has_effective_data = has_data_desktop and has_installed_apps and has_installed_widgets
    if has_desktop_page_schema and has_catalog_apps and has_catalog_widgets and has_effective_data:
        return "interactive"
    if has_desktop_page_schema and (
        has_catalog_apps
        or has_catalog_widgets
        or has_apps_catalog_modal
        or has_widgets_catalog_modal
        or has_effective_data
    ):
        return "hydrating"
    if has_desktop_page_schema:
        return "first_paint"
    if current_scenario or has_ui_application or has_desktop_config:
        return "pending_structure"
    return "degraded"


def _collect_compatibility_cache_required_branches(current_scenario: str | None) -> list[str]:
    scenario_id = str(current_scenario or "").strip()
    if not scenario_id:
        return []
    node_id = _local_node_id()
    return [
        f"ui.scenarios.{node_id}.{scenario_id}.application",
        f"registry.scenarios.{node_id}.{scenario_id}",
        f"data.scenarios.{node_id}.{scenario_id}.catalog",
    ]


def _describe_compatibility_caches(
    *,
    current_scenario: str | None,
    has_scenario_ui_application: bool,
    has_scenario_registry_entry: bool,
    has_scenario_catalog: bool,
    effective_ready: bool,
    rebuild_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    required_branches = _collect_compatibility_cache_required_branches(current_scenario)
    present_flags = (
        has_scenario_ui_application,
        has_scenario_registry_entry,
        has_scenario_catalog,
    )
    present_branches = [path for path, present in zip(required_branches, present_flags) if present]
    missing_branches = [path for path, present in zip(required_branches, present_flags) if not present]
    resolver = (
        rebuild_state.get("resolver")
        if isinstance(rebuild_state, Mapping) and isinstance(rebuild_state.get("resolver"), Mapping)
        else {}
    )
    legacy_fallback_active = bool(resolver.get("legacy_fallback"))
    switch_writes_enabled = False
    runtime_removal_blockers: list[str] = []
    if not str(current_scenario or "").strip():
        runtime_removal_blockers.append("current_scenario_missing")
    if not effective_ready:
        runtime_removal_blockers.append("effective_materialization_not_ready")
    if legacy_fallback_active:
        runtime_removal_blockers.append("resolver_legacy_fallback_active")
    return {
        "current_scenario": str(current_scenario or "").strip() or None,
        "required_branches": required_branches,
        "present_branches": present_branches,
        "missing_branches": missing_branches,
        "present_count": len(present_branches),
        "required_count": len(required_branches),
        "present": bool(present_branches),
        "complete": bool(required_branches) and not missing_branches,
        "client_fallback_readable": bool(str(current_scenario or "").strip() and has_scenario_ui_application),
        "switch_writes_enabled": switch_writes_enabled,
        "legacy_fallback_active": legacy_fallback_active,
        "runtime_removal_ready": not runtime_removal_blockers,
        "runtime_removal_blockers": runtime_removal_blockers,
    }


def _copy_materialization_snapshot(value: Any) -> Dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    try:
        return json.loads(json.dumps(dict(value)))
    except Exception:
        return dict(value)


def _build_materialization_snapshot(
    *,
    webspace_id: str,
    current_scenario: str | None,
    has_ui_application: bool,
    has_desktop_config: bool,
    has_desktop_page_schema: bool,
    has_apps_catalog_modal: bool,
    has_widgets_catalog_modal: bool,
    has_catalog_apps: bool,
    has_catalog_widgets: bool,
    has_data_desktop: bool,
    has_installed_apps: bool,
    has_installed_widgets: bool,
    has_scenario_ui_application: bool,
    has_scenario_registry_entry: bool,
    has_scenario_catalog: bool,
    has_data_webio: bool | None = None,
    has_data_routing: bool | None = None,
    has_registry_merged: bool | None = None,
    catalog_apps_count: int,
    catalog_widgets_count: int,
    installed_apps_count: int,
    installed_widgets_count: int,
    topbar_count: int,
    page_widget_count: int,
    rebuild_state: Mapping[str, Any] | None = None,
    required_branches: list[str] | tuple[str, ...] | None = None,
    snapshot_source: str,
    stale: bool = False,
    error: str | None = None,
) -> dict[str, Any]:
    missing_branches = _collect_materialization_missing_branches(
        has_ui_application=has_ui_application,
        has_desktop_config=has_desktop_config,
        has_desktop_page_schema=has_desktop_page_schema,
        has_apps_catalog_modal=has_apps_catalog_modal,
        has_widgets_catalog_modal=has_widgets_catalog_modal,
        has_catalog_apps=has_catalog_apps,
        has_catalog_widgets=has_catalog_widgets,
        has_data_desktop=has_data_desktop,
        has_installed_apps=has_installed_apps,
        has_installed_widgets=has_installed_widgets,
    )
    declared_required_branches = list(required_branches or _DEFAULT_MATERIALIZATION_REQUIRED_BRANCHES)
    branch_presence = {
        "ui.application": bool(has_ui_application),
        "ui.application.desktop": bool(has_desktop_config),
        "ui.application.desktop.pageSchema": bool(has_desktop_page_schema),
        "ui.application.modals.apps_catalog": bool(has_apps_catalog_modal),
        "ui.application.modals.widgets_catalog": bool(has_widgets_catalog_modal),
        "data.catalog": bool(has_catalog_apps and has_catalog_widgets),
        "data.catalog.apps": bool(has_catalog_apps),
        "data.catalog.widgets": bool(has_catalog_widgets),
        "data.desktop": bool(has_data_desktop),
        "data.installed": bool(has_installed_apps and has_installed_widgets),
        "data.installed.apps": bool(has_installed_apps),
        "data.installed.widgets": bool(has_installed_widgets),
        "data.webio": bool(has_data_webio) if has_data_webio is not None else bool(has_catalog_apps or has_catalog_widgets),
        "data.routing": bool(has_data_routing) if has_data_routing is not None else bool(has_desktop_page_schema),
        "registry.merged": bool(has_registry_merged) if has_registry_merged is not None else bool(has_ui_application),
    }
    missing_required_branches = [
        branch for branch in declared_required_branches if branch_presence.get(str(branch), False) is False
    ]
    ready = not missing_required_branches
    readiness_state = _derive_materialization_readiness_state(
        ready=ready,
        current_scenario=current_scenario,
        has_ui_application=has_ui_application,
        has_desktop_config=has_desktop_config,
        has_desktop_page_schema=has_desktop_page_schema,
        has_apps_catalog_modal=has_apps_catalog_modal,
        has_widgets_catalog_modal=has_widgets_catalog_modal,
        has_catalog_apps=has_catalog_apps,
        has_catalog_widgets=has_catalog_widgets,
        has_data_desktop=has_data_desktop,
        has_installed_apps=has_installed_apps,
        has_installed_widgets=has_installed_widgets,
    )
    compatibility_caches = _describe_compatibility_caches(
        current_scenario=current_scenario,
        has_scenario_ui_application=has_scenario_ui_application,
        has_scenario_registry_entry=has_scenario_registry_entry,
        has_scenario_catalog=has_scenario_catalog,
        effective_ready=ready,
        rebuild_state=rebuild_state,
    )
    snapshot = {
        "ready": ready,
        "readiness_state": readiness_state,
        "missing_branches": missing_branches,
        "required_branches": declared_required_branches,
        "missing_required_branches": missing_required_branches,
        "compatibility_caches": compatibility_caches,
        "webspace_id": str(webspace_id or "").strip() or "default",
        "current_scenario": str(current_scenario or "").strip() or None,
        "has_ui_application": bool(has_ui_application),
        "has_desktop_config": bool(has_desktop_config),
        "has_desktop_page_schema": bool(has_desktop_page_schema),
        "has_apps_catalog_modal": bool(has_apps_catalog_modal),
        "has_widgets_catalog_modal": bool(has_widgets_catalog_modal),
        "has_catalog_apps": bool(has_catalog_apps),
        "has_catalog_widgets": bool(has_catalog_widgets),
        "has_data_desktop": bool(has_data_desktop),
        "has_installed_apps": bool(has_installed_apps),
        "has_installed_widgets": bool(has_installed_widgets),
        "catalog_counts": {
            "apps": int(catalog_apps_count or 0),
            "widgets": int(catalog_widgets_count or 0),
        },
        "installed_counts": {
            "apps": int(installed_apps_count or 0),
            "widgets": int(installed_widgets_count or 0),
        },
        "topbar_count": int(topbar_count or 0),
        "page_widget_count": int(page_widget_count or 0),
        "snapshot_source": str(snapshot_source or "").strip() or "unknown",
        "observed_at": time.time(),
        "stale": bool(stale),
    }
    error_text = str(error or "").strip()
    if error_text:
        snapshot["error"] = error_text
    return snapshot


def _build_materialization_snapshot_from_resolved(
    *,
    webspace_id: str,
    resolved: WebspaceResolverOutputs,
    compatibility_presence: Mapping[str, Any] | None = None,
    rebuild_state: Mapping[str, Any] | None = None,
    required_branches: list[str] | tuple[str, ...] | None = None,
    snapshot_source: str,
    phase_name: str = "complete",
    stale: bool = False,
    error: str | None = None,
) -> dict[str, Any]:
    application = _coerce_dict(resolved.application or {})
    desktop = _coerce_dict(application.get("desktop") or {})
    modals = _coerce_dict(application.get("modals") or {})
    page_schema = _coerce_dict(desktop.get("pageSchema") or {})
    topbar = desktop.get("topbar") if isinstance(desktop.get("topbar"), list) else []
    page_widgets = page_schema.get("widgets") if isinstance(page_schema.get("widgets"), list) else []
    installed = _coerce_dict(resolved.installed or {})
    include_catalog = str(phase_name or "").strip() != "structure"
    if not required_branches:
        materialization_contract = _scenario_materialization_contract(
            resolved.scenario_id,
            source_mode=resolved.source_mode,
        )
        required_branches = _normalize_materialization_required_branches(materialization_contract)
    presence = dict(compatibility_presence or {})
    return _build_materialization_snapshot(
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
        has_scenario_ui_application=bool(presence.get("scenario_ui_application")),
        has_scenario_registry_entry=bool(presence.get("scenario_registry_entry")),
        has_scenario_catalog=bool(presence.get("scenario_catalog")),
        has_data_webio=include_catalog and isinstance(resolved.webio, Mapping),
        has_data_routing=include_catalog and isinstance(resolved.routing, Mapping),
        has_registry_merged=bool(resolved.registry),
        catalog_apps_count=len(resolved.catalog.get("apps") or []) if include_catalog else 0,
        catalog_widgets_count=len(resolved.catalog.get("widgets") or []) if include_catalog else 0,
        installed_apps_count=len(installed.get("apps") or []) if include_catalog else 0,
        installed_widgets_count=len(installed.get("widgets") or []) if include_catalog else 0,
        topbar_count=len(topbar),
        page_widget_count=len(page_widgets),
        rebuild_state=rebuild_state,
        required_branches=list(required_branches or _DEFAULT_MATERIALIZATION_REQUIRED_BRANCHES),
        snapshot_source=snapshot_source,
        stale=stale,
        error=error,
    )


def _pending_materialization_snapshot(
    webspace_id: str,
    *,
    scenario_id: str | None,
    snapshot_source: str,
    rebuild_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return _build_materialization_snapshot(
        webspace_id=webspace_id,
        current_scenario=scenario_id,
        has_ui_application=False,
        has_desktop_config=False,
        has_desktop_page_schema=False,
        has_apps_catalog_modal=False,
        has_widgets_catalog_modal=False,
        has_catalog_apps=False,
        has_catalog_widgets=False,
        has_data_desktop=False,
        has_installed_apps=False,
        has_installed_widgets=False,
        has_scenario_ui_application=False,
        has_scenario_registry_entry=False,
        has_scenario_catalog=False,
        catalog_apps_count=0,
        catalog_widgets_count=0,
        installed_apps_count=0,
        installed_widgets_count=0,
        topbar_count=0,
        page_widget_count=0,
        rebuild_state=rebuild_state,
        snapshot_source=snapshot_source,
        stale=True,
    )


def _set_webspace_rebuild_status(webspace_id: str, **fields: Any) -> dict[str, Any]:
    target = str(webspace_id or "").strip()
    current = dict(_RUNTIME.tasks.get_record(_RUNTIME.tasks.WEBSPACE_REBUILD_STATUS, target) or {})
    if "request_id" in fields and fields["request_id"] != current.get("request_id"):
        current.pop("payload_preparation", None)
    if fields.get("action") and fields["action"] != "runtime_selection_refresh":
        current.pop("refresh_navigation_fence", None)
        current.pop("refresh_generation", None)
    current.update(fields)
    if str(current.get("status") or "").strip() == "ready" and "invalidation_reason" not in fields:
        current.pop("invalidation_reason", None)
    if str(current.get("status") or "").strip() != "ready" and "materialized_payload" not in fields:
        current.pop("materialized_payload", None)
    if "error" in fields and "error_detail" not in fields:
        current.pop("error_detail", None)
    current["webspace_id"] = target
    current["updated_at"] = time.time()
    _RUNTIME.tasks.put_record(_RUNTIME.tasks.WEBSPACE_REBUILD_STATUS, target, current)
    return dict(current)


def invalidate_webspace_materialization_cache(
    webspace_id: str | None = None,
    *,
    reason: str,
    action: str | None = None,
    source_of_truth: str | None = None,
    scenario_id: str | None = None,
    defer_disk: bool = False,
    changed_artifact_refs: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    target = str(webspace_id or "").strip() or default_webspace_id()
    current = dict(_RUNTIME.tasks.get_record(_RUNTIME.tasks.WEBSPACE_REBUILD_STATUS, target) or {})
    current_materialization = (
        current.get("materialization") if isinstance(current.get("materialization"), Mapping) else {}
    )
    effective_scenario = (
        str(scenario_id or "").strip()
        or str(current.get("scenario_id") or "").strip()
        or str(current_materialization.get("current_scenario") or "").strip()
        or None
    )
    reason_token = str(reason or "").strip() or "runtime_mutation"
    materialization = _pending_materialization_snapshot(
        target,
        scenario_id=effective_scenario,
        snapshot_source=f"invalidate:{reason_token}",
        rebuild_state=current,
    )
    materialization["stale_reason"] = reason_token
    previous_source = str(current_materialization.get("snapshot_source") or "").strip()
    if previous_source:
        materialization["previous_snapshot_source"] = previous_source
    if current_materialization.get("observed_at") is not None:
        materialization["previous_observed_at"] = current_materialization.get("observed_at")
    explicit_scenario = str(scenario_id or "").strip() or None
    dropped_cache = _drop_materialized_cache_for_webspace(
        target,
        scenario_id=explicit_scenario,
        include_disk=not defer_disk,
    )
    dependencies = changed_artifact_refs
    if dependencies is None and explicit_scenario:
        dependencies = (f"scenario:{explicit_scenario}",)
    catalog_invalidation = _RUNTIME.cache.invalidate_catalog_dependencies(dependencies)
    materialization["catalog_invalidation"] = catalog_invalidation
    materialization["desktop_scenario_cache_dropped"] = catalog_invalidation["desktop_scenarios"]
    materialization["cache_dropped"] = dropped_cache
    materialization["disk_cache_drop_deferred"] = bool(defer_disk)
    materialization["cache_drop_scope"] = "scenario" if explicit_scenario else "webspace"
    return _set_webspace_rebuild_status(
        target,
        status="invalidated",
        pending=True,
        background=False,
        action=str(action or current.get("action") or "").strip() or "materialization_cache_invalidated",
        source_of_truth=str(source_of_truth or current.get("source_of_truth") or "").strip() or "runtime_mutation",
        scenario_id=effective_scenario,
        requested_at=time.time(),
        started_at=time.time(),
        finished_at=None,
        invalidation_reason=reason_token,
        materialization=materialization,
        error=None,
    )


def _elapsed_ms(started_at: float) -> float:
    return round((time.perf_counter() - started_at) * 1000.0, 3)


def _record_timing(timings: Dict[str, float], key: str, started_at: float) -> float:
    value = _elapsed_ms(started_at)
    timings[str(key or "").strip() or "unknown"] = value
    return value


def _copy_timing_map(value: Any) -> Dict[str, float] | None:
    if not isinstance(value, Mapping):
        return None
    out: Dict[str, float] = {}
    for raw_key, raw_value in value.items():
        key = str(raw_key or "").strip()
        if not key:
            continue
        try:
            out[key] = round(float(raw_value), 3)
        except Exception:
            continue
    return out or None


def _compact_apply_summary_for_log(value: Any) -> Dict[str, Any]:
    source = value if isinstance(value, Mapping) else {}
    keys = (
        "changed_branches",
        "unchanged_branches",
        "failed_branches",
        "diff_applied_branches",
        "patch_applied_branches",
        "replaced_branches",
        "fingerprint_unchanged_branches",
        "trusted_fingerprint_unchanged_branches",
        "trusted_previous_fingerprint_patch_branches",
        "stale_fingerprint_branches",
        "patch_fallback_branches",
    )
    out: Dict[str, Any] = {key: source.get(key) for key in keys if source.get(key) is not None}
    for key in (
        "changed_paths",
        "fingerprint_unchanged_paths",
        "trusted_fingerprint_unchanged_paths",
        "trusted_previous_fingerprint_patch_paths",
        "stale_fingerprint_paths",
        "patch_fallback_paths",
    ):
        raw = source.get(key)
        if isinstance(raw, (list, tuple)):
            out[key] = [str(item) for item in list(raw)[:12]]
    return out


def _compact_live_room_refresh_result_for_log(value: Any) -> Dict[str, Any]:
    source = value if isinstance(value, Mapping) else {}
    materialized = source.get("materialized_payload") if isinstance(source.get("materialized_payload"), Mapping) else {}
    broadcast = source.get("broadcast_diagnostics") if isinstance(source.get("broadcast_diagnostics"), Mapping) else {}
    return {
        "ok": bool(source.get("ok")),
        "ready": source.get("ready"),
        "materialized_payload_applied": bool(source.get("materialized_payload_applied")),
        "materialized_payload_update_bytes": source.get("materialized_payload_update_bytes"),
        "fallback_repair": bool(source.get("fallback_repair")),
        "semantic_repair": bool(source.get("semantic_repair")),
        "closed_connections": source.get("closed_connections"),
        "closed_webrtc_peers": source.get("closed_webrtc_peers"),
        "phase_timings_ms": _copy_timing_map(source.get("phase_timings_ms")),
        "broadcast": {
            "bytes": broadcast.get("bytes"),
            "client_count": broadcast.get("client_count"),
            "client_sync_done": broadcast.get("client_sync_done"),
            "client_sync_reason": broadcast.get("client_sync_reason"),
            "timed_out": broadcast.get("timed_out"),
            "phase_timings_ms": _copy_timing_map(broadcast.get("phase_timings_ms")),
        },
        "materialized_payload": {
            "ok": materialized.get("ok"),
            "ready": materialized.get("ready"),
            "broadcast_update_bytes": materialized.get("broadcast_update_bytes"),
            "full_state_update_bytes": materialized.get("full_state_update_bytes"),
            "force_full_state_update": materialized.get("force_full_state_update"),
            "full_state_snapshot_persisted": materialized.get("full_state_snapshot_persisted"),
            "phase_timings_ms": _copy_timing_map(materialized.get("phase_timings_ms")),
            "apply_summary": _compact_apply_summary_for_log(materialized.get("apply_summary")),
        },
    }


def _sum_timing_values(timings: Mapping[str, Any] | None, *keys: str) -> float | None:
    if not isinstance(timings, Mapping):
        return None
    total = 0.0
    seen = False
    for key in keys:
        try:
            value = timings.get(key)
        except Exception:
            value = None
        if value is None:
            continue
        try:
            total += float(value)
            seen = True
        except Exception:
            continue
    if not seen:
        return None
    return round(total, 3)


def _derive_phase_timings(
    *,
    switch_timings_ms: Mapping[str, Any] | None = None,
    rebuild_timings_ms: Mapping[str, Any] | None = None,
    semantic_rebuild_timings_ms: Mapping[str, Any] | None = None,
    switch_mode: str | None = None,
) -> Dict[str, float] | None:
    phase: Dict[str, float] = {}

    switch_total = None
    if isinstance(switch_timings_ms, Mapping):
        try:
            switch_total = float(switch_timings_ms.get("total")) if switch_timings_ms.get("total") is not None else None
        except Exception:
            switch_total = None
    rebuild_total = None
    if isinstance(rebuild_timings_ms, Mapping):
        try:
            rebuild_total = float(rebuild_timings_ms.get("total")) if rebuild_timings_ms.get("total") is not None else None
        except Exception:
            rebuild_total = None

    if switch_total is not None:
        phase["time_to_accept"] = round(switch_total, 3)

    eager_selector_commit = bool(
        isinstance(switch_timings_ms, Mapping)
        and "write_switch_pointer" in switch_timings_ms
    )
    atomic_selector_commit = bool(
        isinstance(switch_timings_ms, Mapping)
        and "defer_switch_pointer" in switch_timings_ms
    )
    if eager_selector_commit:
        pointer_update = _sum_timing_values(
            switch_timings_ms,
            "describe_state_before",
            "resolve_manifest_policy",
            "validate_scenario",
            "write_switch_pointer",
        )
        if pointer_update is not None:
            phase["time_to_pointer_update"] = pointer_update

    rebuild_before_semantic = _sum_timing_values(
        rebuild_timings_ms,
        "resolve_materialization_identity",
        "resolve_rebuild_target",
        "reseed_pointer",
        "invalidate_loader_cache",
        "reset_runtime_state",
        "seed_from_scenario",
        "sync_listing",
        "projection_refresh",
    )
    readiness_timings = dict(semantic_rebuild_timings_ms) if isinstance(semantic_rebuild_timings_ms, Mapping) else None
    # CPU dispatch contains resolve + serialization + queue/resume overhead.
    # Count this parent interval once, never again through its nested metrics.
    resolve_dispatch = _sum_timing_values(readiness_timings, "resolve_payload.dispatch_wall")
    if readiness_timings is not None and resolve_dispatch is not None:
        readiness_timings["resolve"] = resolve_dispatch
        readiness_timings["build_materialized_payload"] = 0.0
    semantic_time_to_first_structure = _sum_timing_values(
        readiness_timings,
        "open_operational_doc",
        "prepare_skill_decls",
        "prepare_catalog_sources",
        "prepare_external_sources",
        "collect_inputs",
        "resolve",
        "build_materialized_payload",
        "apply_structure",
    )
    semantic_time_to_interactive = _sum_timing_values(
        readiness_timings,
        "open_operational_doc",
        "prepare_skill_decls",
        "prepare_catalog_sources",
        "prepare_external_sources",
        "collect_inputs",
        "resolve",
        "build_materialized_payload",
        "apply_structure",
        "apply_interactive",
    )
    semantic_total = None
    if isinstance(semantic_rebuild_timings_ms, Mapping):
        try:
            raw_semantic_total = semantic_rebuild_timings_ms.get("total")
            semantic_total = round(float(raw_semantic_total), 3) if raw_semantic_total is not None else None
        except Exception:
            semantic_total = None

    baseline = 0.0
    if switch_total is not None:
        baseline += switch_total
    if rebuild_before_semantic is not None:
        baseline += rebuild_before_semantic
    queue_wait = _sum_timing_values(rebuild_timings_ms, "background_queue_wait") or 0.0
    baseline += queue_wait
    if queue_wait:
        phase["background_queue_wait"] = queue_wait

    if semantic_time_to_first_structure is not None:
        phase["time_to_first_structure"] = round(baseline + semantic_time_to_first_structure, 3)
    if semantic_time_to_interactive is not None:
        phase["time_to_interactive_focus"] = round(baseline + semantic_time_to_interactive, 3)
    if "time_to_first_structure" not in phase and switch_total is not None and rebuild_total is not None:
        full_ready = round(switch_total + queue_wait + rebuild_total, 3)
        phase["time_to_first_structure"] = full_ready
        phase["time_to_interactive_focus"] = full_ready

    if semantic_total is not None:
        phase["time_to_full_hydration"] = round(baseline + semantic_total, 3)
    elif switch_total is not None and rebuild_total is not None:
        phase["time_to_full_hydration"] = round(switch_total + queue_wait + rebuild_total, 3)
    elif rebuild_total is not None:
        phase["time_to_full_hydration"] = round(queue_wait + rebuild_total, 3)

    if (
        atomic_selector_commit
        and isinstance(rebuild_timings_ms, Mapping)
        and "live_room_refresh" in rebuild_timings_ms
        and rebuild_total is not None
    ):
        # A cached/detached semantic payload is not visible in the live YDoc.
        # Its zero-duration cache receipt cannot stand in for owner apply and
        # publication. Include the complete rebuild and prior scheduling wait.
        phase["time_to_full_hydration"] = round((switch_total or 0.0) + queue_wait + rebuild_total, 3)

    if atomic_selector_commit and "time_to_full_hydration" in phase:
        atomic_commit_ready = phase["time_to_full_hydration"]
        phase["time_to_pointer_update"] = atomic_commit_ready
        phase["time_to_first_structure"] = atomic_commit_ready
        phase["time_to_interactive_focus"] = atomic_commit_ready

    return phase or None


def _finalize_timing_map(timings: Dict[str, float], *, started_at: float) -> Dict[str, float]:
    finalized = dict(timings)
    finalized["total"] = _elapsed_ms(started_at)
    return finalized


def _set_webspace_rebuild_status_if_current(webspace_id: str, request_id: str | None, **fields: Any) -> dict[str, Any]:
    target = str(webspace_id or "").strip()
    request_token = str(request_id or "").strip()
    if request_token:
        current = dict(_RUNTIME.tasks.get_record(_RUNTIME.tasks.WEBSPACE_REBUILD_STATUS, target) or {})
        from adaos.services.yjs.projection_convergence import (
            navigation_can_commit, navigation_request_known, navigation_status_write,
        )
        navigation = (
            request_token.startswith("nav:") or navigation_request_known(target, request_token)
            or (current.get("action") == "scenario_switch_rebuild" and current.get("request_id") == request_token)
        )
        materialization = fields.get("materialization")
        establishing_readiness = (
            fields.get("status") in {"scheduled", "running", "ready"}
            or (isinstance(materialization, Mapping) and materialization.get("ready") is True)
        )
        if request_token.startswith("refresh:"):
            from adaos.services.yjs.projection_convergence import runtime_refresh_status_write

            if (current.get("request_id") != request_token
                    or current.get("action") != "runtime_selection_refresh"
                    or "refresh_navigation_fence" not in current):
                return current
            fence = current["refresh_navigation_fence"]
            with runtime_refresh_status_write(target, fence) as fence_current:
                current = dict(_RUNTIME.tasks.get_record(_RUNTIME.tasks.WEBSPACE_REBUILD_STATUS, target) or {})
                if (current.get("request_id") != request_token
                        or current.get("action") != "runtime_selection_refresh"
                        or current.get("refresh_navigation_fence") != fence):
                    return current
                if establishing_readiness and not fence_current:
                    return _set_webspace_rebuild_status(
                        target, status="cancelled", pending=False, finished_at=time.time(),
                        error="navigation_superseded",
                    )
                if establishing_readiness and current.get("status") in {"failed", "cancelled"}:
                    return current
                fields.setdefault("request_id", request_token)
                return _set_webspace_rebuild_status(target, **fields)
        if navigation:
            with navigation_status_write(target, request_token) as is_current:
                current = dict(_RUNTIME.tasks.get_record(_RUNTIME.tasks.WEBSPACE_REBUILD_STATUS, target) or {})
                if (not is_current or (establishing_readiness and not navigation_can_commit(target, request_token))
                        or (current.get("request_id") and current.get("request_id") != request_token)):
                    return current
                fields.setdefault("request_id", request_token)
                return _set_webspace_rebuild_status(target, **fields)
        current_request = str(current.get("request_id") or "").strip()
        if current_request and current_request != request_token:
            return current
    if request_token and "request_id" not in fields:
        fields["request_id"] = request_token
    return _set_webspace_rebuild_status(target, **fields)


async def _set_webspace_rebuild_status_if_current_async(
    webspace_id: str, request_id: str | None, **fields: Any,
) -> dict[str, Any]:
    from adaos.services.yjs.projection_convergence import navigation_fenced_call

    return await navigation_fenced_call(
        webspace_id, _set_webspace_rebuild_status_if_current, webspace_id, request_id, **fields,
    )


class _StaleRebuildRequestError(RuntimeError):
    def __init__(self, webspace_id: str, expected_request_id: str, current_request_id: str | None) -> None:
        self.webspace_id = str(webspace_id or "").strip()
        self.expected_request_id = str(expected_request_id or "").strip()
        self.current_request_id = str(current_request_id or "").strip() or None
        super().__init__(
            f"stale rebuild request superseded for webspace={self.webspace_id}: "
            f"expected={self.expected_request_id} current={self.current_request_id or '-'}"
        )


def _raise_if_rebuild_request_superseded(webspace_id: str, request_id: str | None) -> None:
    request_token = str(request_id or "").strip()
    if not request_token:
        return
    from adaos.services.yjs.projection_convergence import navigation_can_commit, navigation_request_known

    state = describe_webspace_rebuild_state(webspace_id)
    current_request = str(state.get("request_id") or "").strip()
    if request_token.startswith("refresh:"):
        from adaos.services.yjs.projection_convergence import current_navigation_fence

        if (
            current_request != request_token or state.get("action") != "runtime_selection_refresh"
            or state.get("status") != "running" or "refresh_navigation_fence" not in state
            or current_navigation_fence(webspace_id) != state["refresh_navigation_fence"]
        ):
            raise _StaleRebuildRequestError(webspace_id, request_token, current_request or "newer_navigation")
        return
    navigation = (
        request_token.startswith("nav:") or navigation_request_known(webspace_id, request_token)
        or (state.get("action") == "scenario_switch_rebuild" and current_request == request_token)
    )
    if navigation and not navigation_can_commit(webspace_id, request_token):
        raise _StaleRebuildRequestError(webspace_id, request_token, "newer_navigation")
    if current_request and current_request != request_token:
        raise _StaleRebuildRequestError(webspace_id, request_token, current_request)


def _projection_basis_in_doc(ydoc: Any) -> tuple[str, str]:
    scenario = str(ydoc.get_map("ui").get("current_scenario") or "web_desktop").strip() or "web_desktop"
    runtime = ydoc.get_map("runtime")
    marker = _coerce_dict(runtime.get("materialization"))
    if not marker:
        marker = _coerce_dict(_coerce_dict(runtime.get("environment")).get("materialization"))
    return scenario, str(marker.get("generation") or "")


def validate_materialization_publication(
    publication: MaterializationPublication | None, *, request_id: str, scenario_id: str,
) -> MaterializationPublication:
    if (not isinstance(publication, MaterializationPublication)
            or publication.request_id != request_id
            or publication.contract.get("navigation_id") != request_id
            or publication.contract.get("scenario_id") != scenario_id
            or publication.contract.get("complete") is not True
            or publication.materialization.get("current_scenario") != scenario_id
            or publication.materialization.get("ready") is not True):
        raise RuntimeError("materialization_publication_mismatch")
    return publication


_UNBOUND_RUNTIME_AUTHORITY = object()


def _verify_expected_scenario_release(
    webspace_id: str, scenario_id: str, expectation: ApplicationReleaseExpectation,
    runtime_authority_digest: Any = _UNBOUND_RUNTIME_AUTHORITY,
    return_observation: bool = False,
    *,
    component_cut: tuple[int, str] | None = None,
    verified_component_cut: list[tuple[int, str]] | None = None,
    workspace_is_dev: bool | None = None,
    open_destination: bool = True,
) -> bool | RuntimeAuthorityObservation:
    from adaos.services.applications.lifecycle import trial_launcher_blocker
    from adaos.services.applications.runtime_selection import (
        addressed_scenario_release_observation, recheck_bound_placed_scenario_release,
    )
    from adaos.services.applications.store import ApplicationStoreError
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.applications.runtime_channel import RuntimeChannelConflict
    from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable

    ctx = get_ctx()
    workspace_classification = {"workspace_is_dev": workspace_is_dev} if workspace_is_dev is not None else {}
    try:
        if (component_cut is not None and not return_observation
                and isinstance(runtime_authority_digest, str)):
            current = recheck_bound_placed_scenario_release(
                ctx, webspace_id, scenario_id, expectation.application_id,
                expectation.release_digest, runtime_authority_digest, component_cut, **workspace_classification,
            )
            if current is not None:
                if current and verified_component_cut is not None:
                    verified_component_cut.append(component_cut)
                return current
        observed = addressed_scenario_release_observation(
            ctx, webspace_id, scenario_id, observe_admission=True, **workspace_classification,
            **({} if open_destination else {"open_destination": False}),
        )
        if observed is None or not expectation.matches(observed.authority.application_id, observed.authority.release_digest):
            return False
        # A preflight before placement attachment binds the requested
        # release. Publication of an actual materialization additionally
        # requires the exact native/installation/source witness used by its
        # resolver; a missing witness is not the current-format proof.
        if runtime_authority_digest is not _UNBOUND_RUNTIME_AUTHORITY and observed.digest != runtime_authority_digest:
            return False
        if observed.admission_fact is None or trial_launcher_blocker(observed.admission_fact) is not None:
            return False
        if verified_component_cut is not None and observed.component_cut is not None:
            verified_component_cut.append(observed.component_cut)
        return observed if return_observation else True
    except (NavigationProjectionUnavailable, RuntimeChannelConflict, TrialRuntimeUnavailable,
            ApplicationStoreError, OSError, ValueError, KeyError, TypeError):
        return False


def _prepare_current_navigation_release_check(
    webspace_id: str, request_id: str, scenario_id: str, identity: Any,
    *,
    launch_surfaces: list[dict[str, str]] | None = None,
    launch_profile_state: Path | None = None,
    transport_only: bool = False,
) -> Callable[[], dict[str, Any] | None] | None:
    """Capture one request's exact current check, not a reusable admission.

    The returned synchronous operation reads the same current owners. Keeping
    it separate from dispatch lets the confirmed post-append continuation use
    one worker handoff without removing its current access/release checks.
    """
    from adaos.services.yjs.projection_convergence import (
        navigation_target, require_navigation_release_identity, navigation_runtime_authority_component_cut,
        navigation_request_projected,
    )
    from adaos.services.applications.read_observation import observe_read

    target = navigation_target(webspace_id, request_id)
    if transport_only and not navigation_request_projected(webspace_id, request_id):
        raise ApplicationReleaseChanged()
    expectation = target.release_expectation if target is not None else None
    # A transport-only republication has no new navigation/selector effect.
    # Its independently admitted repairing peer must not inherit (or depend
    # on) the historical navigator's credential. The exact release fence
    # remains mandatory; all effect paths use the default origin recheck.
    desktop_access = target.desktop_access if target is not None and not transport_only else None
    prepare_launch_profile = (launch_profile_state is not None and isinstance(launch_surfaces, list)
                              and isinstance(identity, Mapping)
                              and (launch_surfaces or (identity.get("application_id") and identity.get("application_release_digest"))))
    if expectation is None and not prepare_launch_profile and desktop_access is None:
        return None
    if expectation is not None:
        require_navigation_release_identity(webspace_id, request_id, scenario_id, identity)
    component_cut = navigation_runtime_authority_component_cut(webspace_id, request_id)

    def verify_options(workspace_is_dev: bool | None) -> dict[str, Any]:
        options: dict[str, Any] = {}
        if component_cut is not None:
            options["component_cut"] = component_cut
        if workspace_is_dev is not None:
            options["workspace_is_dev"] = workspace_is_dev
        return options

    @observe_read("navigation.desktop_access", log=False)
    def verify_desktop_access() -> bool | None:
        if desktop_access is None:
            return None
        from adaos.services.desktop_applications import require_desktop_navigation_access

        actual_identity = identity if isinstance(identity, Mapping) else {}
        workspace_kinds: list[str | None] = []
        require_desktop_navigation_access(
            webspace_id, desktop_access.principal, bound=desktop_access,
            administer=target.set_home,
            application_id=actual_identity.get("application_id"),
            release_digest=actual_identity.get("application_release_digest"),
            **({"workspace_kind_sink": workspace_kinds} if expectation is not None else {}),
        )
        observed_kind = workspace_kinds[0] if workspace_kinds else None
        return observed_kind == workspace_index.KIND_DEV if observed_kind is not None else None

    if not prepare_launch_profile:
        def verify_current():
            workspace_is_dev = verify_desktop_access()
            if expectation is not None and not _verify_expected_scenario_release(
                webspace_id, scenario_id, expectation, identity.get("runtime_authority_digest"),
                **verify_options(workspace_is_dev),
            ):
                raise ApplicationReleaseChanged()
            return None
        return verify_current

    def observe_and_verify():
        # The profile is an optional non-authorizing hint. Do not issue a
        # second synchronous APREG read on the YDoc owner. A bound Open
        # discloses it only if the exact following native admission observes
        # the same prepared discovery cut.
        workspace_is_dev = verify_desktop_access()
        profile, cut = None, None
        try:
            from adaos.services.application_registry_projection import ApplicationRegistryProjection

            profile, cut = ApplicationRegistryProjection(launch_profile_state).navigation.observe_invocation_launch_profile(
                webspace_id, scenario_id, identity, launch_surfaces,
            )
        except (OSError, RuntimeError, ValueError, KeyError, AttributeError):
            pass
        if expectation is None:
            return profile
        verified_cut: list[tuple[int, str]] = []
        allowed = _verify_expected_scenario_release(
            webspace_id, scenario_id, expectation, identity.get("runtime_authority_digest"),
            **verify_options(workspace_is_dev), **({"verified_component_cut": verified_cut} if cut is not None else {}),
        )
        if not allowed:
            raise ApplicationReleaseChanged()
        return profile if cut is not None and verified_cut == [cut] else None

    return observe_and_verify


async def require_current_navigation_release(
    webspace_id: str, request_id: str, scenario_id: str, identity: Any,
    *,
    launch_surfaces: list[dict[str, str]] | None = None,
    launch_profile_state: Path | None = None,
    transport_only: bool = False,
) -> dict[str, Any] | None:
    """Recheck the current intended release and external access at the owner boundary."""
    check = _prepare_current_navigation_release_check(
        webspace_id, request_id, scenario_id, identity, launch_surfaces=launch_surfaces,
        launch_profile_state=launch_profile_state, transport_only=transport_only,
    )
    if check is None:
        return None
    launch_profile = await run_runtime_interactive(check)
    _raise_if_rebuild_request_superseded(webspace_id, request_id)
    return launch_profile


async def persist_confirmed_navigation_selector(
    webspace_id: str, request_id: str, scenario_id: str,
    *, identity: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    from adaos.services.yjs.projection_convergence import confirm_navigation_selection, navigation_fenced_call

    receipt = await navigation_fenced_call(
        webspace_id, confirm_navigation_selection, webspace_id, request_id, scenario_id,
        **({"identity": identity} if identity is not None else {}),
    )
    if receipt is None:
        return None
    # The writer owns both the fast transaction and its deferred retry. A
    # cancelled async waiter must not leave an old detached worker free to
    # invent a selector, nor overwrite a newer actual selection.
    return await run_runtime_interactive(workspace_index.apply_navigation_selector_receipt, receipt)


async def commit_materialization_publication(
    webspace_id: str, publication: MaterializationPublication | None, *,
    request_id: str, scenario_id: str,
    phase_timings_ms: dict[str, float] | None = None,
) -> dict[str, Any] | None:
    """Establish the exact resolver receipt only after owner write confirmation."""
    def observed(name: str, started: float) -> None:
        if phase_timings_ms is not None:
            phase_timings_ms[name] = round((time.perf_counter() - started) * 1000, 3)

    started = time.perf_counter()
    publication = validate_materialization_publication(
        publication, request_id=request_id, scenario_id=scenario_id,
    )
    observed("publication_validate", started)
    identity = publication.contract.get("identity")
    check = _prepare_current_navigation_release_check(webspace_id, request_id, scenario_id, identity)
    if check is None:
        # Unbound/internal compatibility commands keep their original path.
        started = time.perf_counter()
        observed("post_append_release_check", started)
        started = time.perf_counter()
        try:
            overlay = await persist_confirmed_navigation_selector(
                webspace_id, request_id, scenario_id, identity=identity,
            )
        finally:
            observed("navigation_selector_receipt", started)
    else:
        from adaos.services.applications.read_observation import collect_read_timings
        from adaos.services.yjs.projection_convergence import (
            NavigationSuperseded, confirm_navigation_selection, navigation_commit,
        )

        cancelled = threading.Event()
        worker_phases: dict[str, float] = {}
        dispatched_at = time.perf_counter()

        def settle_confirmed_owner_append():
            worker_started = time.perf_counter()
            worker_phases["selector_worker_queue_wait"] = round((worker_started - dispatched_at) * 1000, 3)
            try:
                started = time.perf_counter()
                try:
                    if cancelled.is_set():
                        raise NavigationSuperseded()
                    with collect_read_timings(worker_phases, prefix="post_append_release_check"):
                        check()
                    _raise_if_rebuild_request_superseded(webspace_id, request_id)
                finally:
                    worker_phases["post_append_release_check"] = round((time.perf_counter() - started) * 1000, 3)
                started = time.perf_counter()
                try:
                    # The actual owner append has already been confirmed by
                    # the caller. A cancelled waiter cannot mint a selector
                    # from a later detached check. Once this exact receipt is
                    # committed, its native writer owns completion/retry.
                    with navigation_commit(webspace_id, request_id):
                        # This claim under the existing gate is the boundary:
                        # cancellation after it cannot undo the actual owner
                        # append/confirmed selector, just as before dispatch.
                        if cancelled.is_set():
                            raise NavigationSuperseded()
                        receipt = confirm_navigation_selection(
                            webspace_id, request_id, scenario_id, identity=identity,
                        )
                    return (workspace_index.apply_navigation_selector_receipt(receipt)
                            if receipt is not None else None)
                finally:
                    worker_phases["navigation_selector_receipt"] = round((time.perf_counter() - started) * 1000, 3)
            finally:
                worker_phases["selector_worker_execution"] = round((time.perf_counter() - worker_started) * 1000, 3)

        try:
            # Reuse the same interactive lane, native owner and current
            # policy checks. Remove only a worker -> owner -> worker roundtrip.
            overlay = await run_runtime_interactive(settle_confirmed_owner_append)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        finally:
            if not cancelled.is_set() and phase_timings_ms is not None:
                phase_timings_ms.update(worker_phases)
                phase_timings_ms["selector_worker_dispatch_wall"] = round((time.perf_counter() - dispatched_at) * 1000, 3)
    if overlay is not None and overlay.get("state") == "failed":
        raise RuntimeError("navigation_selector_persistence_failed")
    from adaos.services.yjs.projection_convergence import navigation_commit_async

    started = time.perf_counter()
    try:
        async with navigation_commit_async(webspace_id, request_id):
            publish_materialization_observation(_resolution_operations(), webspace_id, publication)
    finally:
        observed("publication_observation", started)
    return overlay


def describe_webspace_rebuild_state(webspace_id: str) -> dict[str, Any]:
    target = str(webspace_id or "").strip()
    current = dict(_RUNTIME.tasks.get_record(_RUNTIME.tasks.WEBSPACE_REBUILD_STATUS, target) or {})
    if not current:
        return {
            "webspace_id": target,
            "status": "idle",
            "pending": False,
            "background": False,
            "updated_at": None,
        }
    from adaos.services.log_redaction import redact_log_text

    error_detail = str(current.get("error_detail") or "").strip()
    overlay_persistence = None
    bound_runtime_authority = None
    if current.get("action") == "scenario_switch_rebuild" and current.get("request_id"):
        from adaos.services.yjs.projection_convergence import navigation_selector_persistence, navigation_runtime_authority_digest

        bound_runtime_authority = navigation_runtime_authority_digest(target, str(current["request_id"]))

        overlay_persistence = navigation_selector_persistence(target, str(current["request_id"])) or {
            "request_id": str(current["request_id"]),
            "scenario_id": current.get("scenario_id"),
            "state": "awaiting_materialization" if current.get("pending") else "not_committed",
            "pending": bool(current.get("pending")),
        }
    return {
        "webspace_id": target,
        "status": str(current.get("status") or "idle"),
        "pending": bool(current.get("pending")),
        "background": bool(current.get("background")),
        "action": str(current.get("action") or "") or None,
        "request_id": str(current.get("request_id") or "") or None,
        **({
            "refresh_navigation_fence": current["refresh_navigation_fence"],
            "refresh_generation": current.get("refresh_generation"),
        } if current.get("action") == "runtime_selection_refresh" and "refresh_navigation_fence" in current else {}),
        **({"runtime_authority_digest": bound_runtime_authority} if bound_runtime_authority else {}),
        "request_source": str(current.get("request_source") or "") or None,
        "request_client": str(current.get("request_client") or "") or None,
        "source_of_truth": str(current.get("source_of_truth") or "") or None,
        "scenario_id": str(current.get("scenario_id") or "") or None,
        "scenario_resolution": str(current.get("scenario_resolution") or "") or None,
        "overlay_persistence": overlay_persistence,
        "payload_preparation": dict(current["payload_preparation"])
        if isinstance(current.get("payload_preparation"), Mapping) else None,
        "switch_mode": str(current.get("switch_mode") or "") or None,
        "invalidation_reason": str(current.get("invalidation_reason") or "") or None,
        "requested_at": current.get("requested_at"),
        "started_at": current.get("started_at"),
        "finished_at": current.get("finished_at"),
        "updated_at": current.get("updated_at"),
        "projection_refresh": dict(current.get("projection_refresh") or {})
        if isinstance(current.get("projection_refresh"), Mapping)
        else None,
        "registry_summary": dict(current.get("registry_summary") or {})
        if isinstance(current.get("registry_summary"), Mapping)
        else None,
        "resolver": dict(current.get("resolver") or {})
        if isinstance(current.get("resolver"), Mapping)
        else None,
        "apply_summary": dict(current.get("apply_summary") or {})
        if isinstance(current.get("apply_summary"), Mapping)
        else None,
        "timings_ms": _copy_timing_map(current.get("timings_ms")),
        "switch_timings_ms": _copy_timing_map(current.get("switch_timings_ms")),
        "semantic_rebuild_timings_ms": _copy_timing_map(current.get("semantic_rebuild_timings_ms")),
        "ydoc_timings_ms": _copy_timing_map(current.get("ydoc_timings_ms")),
        "phase_timings_ms": _copy_timing_map(current.get("phase_timings_ms")),
        "materialization": _copy_materialization_snapshot(current.get("materialization")),
        "builder_preview_receipt": dict(current["builder_preview_receipt"])
        if isinstance(current.get("builder_preview_receipt"), Mapping)
        and current.get("status") == "ready"
        and current["builder_preview_receipt"].get("request_id") == current.get("request_id")
        else None,
        "live_room_update_requested": bool(current.get("live_room_update_requested"))
        if current.get("live_room_update_requested") is not None
        else None,
        "live_room_publish": bool(current.get("live_room_publish"))
        if current.get("live_room_publish") is not None
        else None,
        "live_room_refresh": dict(current.get("live_room_refresh") or {})
        if isinstance(current.get("live_room_refresh"), Mapping)
        else current.get("live_room_refresh"),
        "recovery_fingerprint": str(current.get("recovery_fingerprint") or "") or None,
        "recovery_duplicate_total": int(current.get("recovery_duplicate_total") or 0),
        "recovery_last_duplicate_at": current.get("recovery_last_duplicate_at"),
        "recovery_last_duplicate_reason": str(current.get("recovery_last_duplicate_reason") or "") or None,
        "recovery_last_duplicate_age_s": current.get("recovery_last_duplicate_age_s"),
        "recovery_last_command_client": str(current.get("recovery_last_command_client") or "") or None,
        "recovery_last_command_id": str(current.get("recovery_last_command_id") or "") or None,
        "recovery_last_command_seq": int(current.get("recovery_last_command_seq") or 0),
        "error": str(current.get("error") or "") or None,
        **({"error_detail": redact_log_text(error_detail)[:1000]} if error_detail else {}),
    }


def get_webspace_rebuild_materialized_payload(webspace_id: str) -> dict[str, Any] | None:
    target = str(webspace_id or "").strip()
    current = _RUNTIME.tasks.get_record(_RUNTIME.tasks.WEBSPACE_REBUILD_STATUS, target)
    if not isinstance(current, Mapping):
        return None
    if str(current.get("status") or "").strip() != "ready" or bool(current.get("pending")):
        return None
    payload = current.get("materialized_payload")
    if not isinstance(payload, Mapping) or not payload:
        return None
    try:
        return json.loads(json.dumps(dict(payload)))
    except Exception:
        return dict(payload)


def observe_invocation_materialization(
    webspace_id: str, generation: str, scenario_id: str, *,
    modal_id: str | None = None, launcher_id: str | None = None,
    expected_publication: InvocationPublicationCut | None = None,
):
    """Address the ready resolver receipt without cloning the UI payload."""
    from adaos.domain.invocation import InvocationAdmissionError
    from adaos.services.yjs.projection_convergence import invocation_surface

    current = _RUNTIME.tasks.get_record(_RUNTIME.tasks.WEBSPACE_REBUILD_STATUS, webspace_id)
    committed_navigation_id = None
    superseded_rebuild_id = None
    if isinstance(current, Mapping) and (
        current.get("pending") or current.get("status") not in {None, "ready"}
    ):
        # Navigation publication commits the exact Application generation
        # before listing synchronization, workflow and final diagnostics.
        # Those trailing phases must not reject the new page's first reads.
        # Invalidation, reseed, failure and uncommitted navigation still fence
        # invocations. The projection owner checks this request under its lock.
        request_id = current.get("request_id")
        status = current.get("status")
        if current.get("action") == "scenario_switch_rebuild" and isinstance(request_id, str) and request_id:
            if status == "running" and current.get("scenario_id") == scenario_id:
                committed_navigation_id = request_id
            elif status in {"running", "failed", "cancelled"}:
                superseded_rebuild_id = request_id
        if committed_navigation_id is None and superseded_rebuild_id is None:
            raise InvocationAdmissionError("context_stale", "materialization_rebuilding")
    return invocation_surface(
        webspace_id, generation, scenario_id, modal_id=modal_id, launcher_id=launcher_id,
        committed_navigation_id=committed_navigation_id,
        expected_publication=expected_publication,
        **({"superseded_rebuild_id": superseded_rebuild_id} if superseded_rebuild_id is not None else {}),
    )


async def commit_cached_startup_materializations_after_promotion() -> dict[str, Any]:
    """Publish candidate-computed startup payloads after authority commits."""

    if not runtime_shared_state_write_authorized():
        return {
            "ok": True,
            "accepted": False,
            "reason": "shared_state_write_not_authorized",
            "committed_total": 0,
            "already_committed_total": 0,
            "failed_total": 0,
            "webspaces": [],
        }

    from adaos.services.yjs.gateway import apply_materialized_payload_to_live_room

    items: list[dict[str, Any]] = []
    for webspace_id, raw_record in _RUNTIME.tasks.record_items(
        _RUNTIME.tasks.WEBSPACE_REBUILD_STATUS
    ):
        record = dict(raw_record) if isinstance(raw_record, Mapping) else {}
        if str(record.get("action") or "").strip() != "startup_materialization_hydration":
            continue
        if str(record.get("status") or "").strip() != "ready" or bool(record.get("pending")):
            continue
        payload = record.get("materialized_payload")
        if not isinstance(payload, Mapping) or not payload:
            continue
        refresh = record.get("live_room_refresh")
        if isinstance(refresh, Mapping) and bool(refresh.get("materialized_payload_applied")):
            items.append(
                {
                    "webspace_id": webspace_id,
                    "ok": True,
                    "committed": False,
                    "reason": "already_committed",
                }
            )
            continue
        request_id = str(record.get("request_id") or "").strip() or None
        try:
            _raise_if_rebuild_request_superseded(webspace_id, request_id)
            result = await apply_materialized_payload_to_live_room(
                webspace_id,
                materialized_payload=dict(payload),
                reason="candidate_promotion:startup_materialization_hydration",
                persist_repair=True,
            )
            refresh_result = (
                dict(result)
                if isinstance(result, Mapping)
                else {
                    "ok": result is not None,
                    "materialized_payload_applied": False,
                    "warning": "live_room_refresh_returned_non_mapping",
                }
            )
            committed = bool(refresh_result.get("materialized_payload_applied"))
            await _set_webspace_rebuild_status_if_current_async(
                webspace_id,
                request_id,
                live_room_refresh=refresh_result,
                promotion_materialization_committed_at=time.time() if committed else None,
            )
            items.append(
                {
                    "webspace_id": webspace_id,
                    "ok": bool(refresh_result.get("ok", committed)),
                    "committed": committed,
                    "reason": "committed" if committed else "apply_not_confirmed",
                }
            )
        except BaseException as exc:
            if _is_control_flow_base_exception(exc):
                raise
            failure = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            await _set_webspace_rebuild_status_if_current_async(
                webspace_id,
                request_id,
                live_room_refresh=failure,
            )
            items.append(
                {
                    "webspace_id": webspace_id,
                    "ok": False,
                    "committed": False,
                    "reason": "apply_failed",
                    "error_type": type(exc).__name__,
                }
            )
            _log.warning(
                "failed to commit cached startup materialization after promotion webspace=%s",
                webspace_id,
                exc_info=True,
            )

    committed_total = sum(1 for item in items if item.get("committed"))
    already_committed_total = sum(1 for item in items if item.get("reason") == "already_committed")
    failed_total = sum(1 for item in items if not item.get("ok"))
    return {
        "ok": failed_total == 0,
        "accepted": bool(items),
        "reason": "completed" if items else "no_cached_startup_materializations",
        "committed_total": committed_total,
        "already_committed_total": already_committed_total,
        "failed_total": failed_total,
        "webspaces": items,
    }


class WebspaceScenarioRuntime:
    """
    Core runtime responsible for computing and applying the effective UI
    (application + catalog + registry + installed) for a given webspace.

    It reads:
      - ui.current_scenario,
      - scenario content from loader-backed canonical sources,
      - legacy Yjs scenario materialization as fallback only,
      - skill webui.json declarations (apps/widgets/registry/contributions),
      - persistent webspace desktop overlay,
    and writes:
      - ui.application,
      - data.catalog,
      - data.installed,
      - data.desktop,
      - data.webio,
      - registry.merged.
    """

    def __init__(self, ctx: Optional[AgentContext] = None) -> None:
        self.ctx: AgentContext = ctx or get_ctx()
        # Cached snapshot of desktop scenarios discovered on disk.
        self._desktop_scenarios: Optional[List[Tuple[str, ...]]] = None
        self._last_desktop_catalog_admission: tuple[str, float | None] | None = None
        self._last_desktop_catalog_timings_ms: dict[str, float] = {}
        self._last_rebuild_timings_ms: Dict[str, float] | None = None
        self._last_rebuild_ydoc_timings_ms: Dict[str, float] | None = None
        self._last_resolver_debug: Dict[str, Any] | None = None
        self._last_collect_inputs_timings_ms: Dict[str, float] | None = None
        self._last_skill_catalog_timings_ms: Dict[str, float] | None = None
        self._last_apply_summary: Dict[str, Any] | None = None
        self._last_apply_phase_timings_ms: Dict[str, float] | None = None
        self._last_materialized_payload: Dict[str, Any] | None = None
        self._last_projection_publication: MaterializationPublication | None = None
        self._last_rebuild_snapshot_update: bytes | None = None
        self._last_rebuild_state_vector: bytes | None = None
        self._last_worker_diagnostics: Dict[str, Any] | None = None

    # --- scenario helpers -------------------------------------------------

    def _desktop_catalog_source_stamp(
        self, root: Path, state: Path, *, space: str, require_addressed: bool = False,
        observed_cut: str | None = None, webspace_id: str = "",
    ) -> tuple[tuple[str, int, int], ...]:
        """Discovery inputs from which a new current launcher can appear.

        Definitions, releases and activation receipts are read dependencies of
        particular selected/installed Applications, not discovery collections.
        Enumerating all of those directories made every cache hit proportional
        to the entire development and release history of the node.
        """
        applications = state / "applications"
        rows: list[tuple[str, int, int]] = []

        def add(path: str, stat) -> None:
            try:
                stamp = stat()
            except FileNotFoundError:
                return
            # Reads can create and remove an empty SQLite journal. Keep the
            # database stamp and nonempty journals to detect committed changes.
            if path.endswith(".sqlite3-wal") and stamp.st_size == 0:
                return
            rows.append((path, stamp.st_mtime_ns, stamp.st_size))

        def scan(directory: str | Path) -> list[os.DirEntry[str]]:
            try:
                with os.scandir(directory) as entries:
                    return list(entries)
            except (FileNotFoundError, NotADirectoryError):
                return []

        manifest_roots = [root]
        if space == "dev":
            manifest_roots.append(Path(self.ctx.paths.dev_scenarios_dir()))
        from adaos.services.workspace_registry import workspace_registry_path
        from adaos.services.application_registry_projection import ApplicationRegistryProjection

        catalog_cut = (observed_cut if observed_cut is not None else
                       ApplicationRegistryProjection(state).navigation.desktop_catalog_cut(space=space, webspace_id=webspace_id))
        if require_addressed and catalog_cut is None:
            from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
            raise NavigationProjectionUnavailable("desktop_catalog_unprepared")
        for parent in manifest_roots:
            registry_path = workspace_registry_path(parent.parent)
            add(str(registry_path), registry_path.stat)
            if catalog_cut is not None:
                # The committed Application/Project membership is the launcher
                # candidate set. Source manifests for those candidates are
                # exact read dependencies of the catalog below.
                continue
            for child in scan(parent):
                if child.is_dir():
                    for entry in scan(child.path):
                        if entry.name in {"scenario.yaml", "scenario.json"}:
                            add(entry.path, entry.stat)

        if catalog_cut is not None:
            # Current launcher facts and project projections are already
            # aggregated. An unrelated release, operation tick or unpublished
            # definition no longer forces a catalog-wide filesystem stamp.
            rows.append(("apreg:desktop:" + catalog_cut, 0, 0))
            return tuple(sorted(rows))
        for collection in ("installations", "runtime_selections"):
            for child in scan(applications / collection):
                if child.is_dir():
                    current = Path(child.path) / "current.json"
                    add(str(current), current.stat)
        for directory, suffixes in (
            (applications / "runtime_channels", (".sqlite3", ".sqlite3-wal")),
        ):
            for entry in scan(directory):
                if entry.name.endswith(suffixes):
                    add(entry.path, entry.stat)
        for name in ("registry.sqlite3", "registry.sqlite3-wal"):
            path = applications / name
            add(str(path), path.stat)
        return tuple(sorted(rows))

    @staticmethod
    def _desktop_catalog_dependency_stamp(path: str | Path) -> tuple[str, int, int, int]:
        path = Path(path)
        try:
            stamp = path.stat()
        except FileNotFoundError:
            return (str(path), -1, -1, -1)
        return (str(path), stamp.st_mtime_ns, stamp.st_ctime_ns, stamp.st_size)

    def _list_desktop_scenarios(
        self,
        space: str,
        *,
        webspace_id: str | None = None,
        require_addressed: bool = False,
        observed_cut: str | None = None,
    ) -> List[Tuple[str, ...]]:
        """
        Publish only the primary scenario of a declared Application.
        A desktop scenario on disk does not grant a Home launcher. Installed
        Applications use their effective release and runtime admission;
        supporting scenarios remain internal navigation surfaces.
        Tuples contain scenario, title, icon, optional icon text and Application id.

        ``space`` controls which manifest metadata is preferred:
          - ``workspace`` - use workspace manifests only,
          - ``dev`` - prefer dev manifests, fallback to workspace.
        """
        from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
        from adaos.services.application_registry_projection import ApplicationRegistryProjection

        entries: List[Tuple[str, ...]] = []
        self._last_desktop_catalog_admission = None
        timings: dict[str, float] = {}
        self._last_desktop_catalog_timings_ms = timings
        phase_started = time.perf_counter()
        try:
            root = Path(self.ctx.paths.scenarios_dir())
            state_dir = Path(self.ctx.paths.state_dir())
            now = time.time()
            # An unchanged source snapshot remains reusable. Only the selected
            # Trial's real expiry (not a timer on the catalog itself) requires
            # reconsideration in the absence of an authority/source mutation.
            expires_at = float("inf")
            target_webspace = str(webspace_id or "").strip()
            cache_key = f"{space}:{root}:{state_dir}:{target_webspace or '*'}"
            catalog_generation = _RUNTIME.cache.desktop_scenarios_generation()
            cached = _RUNTIME.cache.get_desktop_scenarios(cache_key)
            stamp = self._desktop_catalog_source_stamp(
                root, state_dir, space=space, webspace_id=target_webspace,
                **({"require_addressed": True} if require_addressed else {}),
                **({"observed_cut": observed_cut} if observed_cut is not None else {}),
            )
            timings["discovery_cut"] = _elapsed_ms(phase_started)
            phase_started = time.perf_counter()
            current_cut = next((row[0] for row in stamp if row[0].startswith("apreg:desktop:")), None)
            if (
                cached is not None
                and cached.cached_at <= now < cached.expires_at
                and cached.discovery_stamp == stamp
                and all(self._desktop_catalog_dependency_stamp(row[0]) == row
                        for row in cached.dependencies)
                and catalog_generation == _RUNTIME.cache.desktop_scenarios_generation()
            ):
                timings["cache_validation"] = _elapsed_ms(phase_started)
                if cached.admission_fingerprint is not None:
                    self._last_desktop_catalog_admission = (
                        cached.admission_fingerprint, cached.admission_expires_at,
                    )
                return list(cached.entries)
            timings["cache_validation"] = _elapsed_ms(phase_started)
            phase_started = time.perf_counter()
            children = (
                [child for child in root.iterdir() if child.is_dir()]
                if current_cut is None and root.is_dir() else []
            )
            cacheable = True
            shared_admission_qualified = current_cut is not None
            shared_admission_expiry: float | None = None
            trial_admissions: list[tuple[Any, ...]] = []
            dependencies: dict[str, tuple[str, int, int, int]] = {}
            prepared_metadata_dependencies: dict[str, tuple[str, int, int, int]] = {}

            def observe_dependency(path: Path, *, owner_prepared: bool = False) -> None:
                # Register the first observation before reading any bytes.
                # Re-check after building so concurrent changes never publish
                # an old projection under a newer dependency stamp.
                key = str(path)
                target = prepared_metadata_dependencies if current_cut is not None and owner_prepared else dependencies
                if key not in target:
                    target[key] = self._desktop_catalog_dependency_stamp(path)

            project_rows: list[tuple[int, dict[str, Any]]] = []
            selected_releases: list[tuple[str, str, int]] = []
            immutable_scenarios: set[str] = set()
            authoritative_applications: set[str] = set()
            application_records: dict[str, Any] = {}
            indexed_inventory = None
            # Stable Applications and selected local Trials may live only in
            # immutable archives. Their ApplicationRelease is the launcher
            # authority; materializing Home must not require copying Beta code
            # into the mutable Workspace.
            try:
                from adaos.services.applications.store import (
                    ApplicationStore, application_definition_record_path,
                    application_release_record_path,
                )

                application_store = ApplicationStore(state_dir)
                indexed_inventory = ApplicationRegistryProjection(state_dir).navigation.desktop_inventory(
                    space=space, webspace_id=target_webspace)
                if indexed_inventory is None:
                    if require_addressed:
                        raise NavigationProjectionUnavailable("desktop_inventory_unprepared")
                    installations = application_store.list_installations()
                    snapshots, _ = application_store.runtime_channel_catalog_snapshot(include_pending=False)
                    runtime_selections = tuple(item for snapshot in snapshots for item in snapshot.placements)
                    selected_editions = tuple(snapshot.selected_edition for snapshot in snapshots
                                              if snapshot.selected_edition is not None)
                    shared_admission_qualified = False
                else:
                    if current_cut != "apreg:desktop:" + indexed_inventory.cut:
                        raise NavigationProjectionUnavailable("desktop_catalog_changed_during_read")
                    installations = indexed_inventory.installations
                    runtime_selections = indexed_inventory.selections
                    selected_editions = indexed_inventory.selected_editions
                    # The native channel commit publishes the selection and
                    # pending-transition fence under this same launcher cut.
                    # Execution still takes its exact native channel lease.
            except NavigationProjectionUnavailable:
                raise
            except Exception:
                if require_addressed:
                    raise NavigationProjectionUnavailable("desktop_inventory_unavailable")
                installations = ()
                runtime_selections = ()
                selected_editions = ()
                application_store = None
                cacheable = False
                _log.debug(
                    "failed to list selected Application desktop metadata",
                    exc_info=True,
                )
            timings["inventory"] = _elapsed_ms(phase_started)

            def reserve_application(application_id: str) -> None:
                nonlocal cacheable
                authoritative_applications.add(application_id)
                if application_id in application_records or application_store is None:
                    return
                try:
                    application = indexed_inventory.definitions.get(application_id) if indexed_inventory else None
                    if application is None:
                        # An old/unresolved exact metadata projection may
                        # still be observed from its single native address.
                        # Unlike prepared facts, retain the actual source
                        # witness for this explicit compatibility read.
                        observe_dependency(application_definition_record_path(state_dir, application_id),
                                           owner_prepared=indexed_inventory is None)
                        application = application_store.get_application(application_id)
                    application_records[application_id] = application
                    authoritative_applications.add(str(getattr(application, "legacy_project_id", "")))
                except (OSError, ValueError, RuntimeError):
                    cacheable = False
                    _log.debug("unavailable Application launcher definition application=%s", application_id, exc_info=True)

            def append_release(
                application_id: str,
                release_digest: str,
                *,
                source_priority: int,
            ) -> None:
                nonlocal cacheable
                if application_store is None:
                    return
                try:
                    application = application_records.get(application_id)
                    if application is None:
                        if require_addressed and indexed_inventory is not None:
                            raise NavigationProjectionUnavailable("desktop_definition_metadata_unavailable")
                        return
                    if application.lifecycle != "active":
                        return
                    from adaos.services.applications.presentation import effective_release_entrypoints, primary_scenario_entrypoint

                    release = indexed_inventory.releases.get((application_id, release_digest)) if indexed_inventory else None
                    if release is None:
                        observe_dependency(application_release_record_path(state_dir, application_id, release_digest),
                                           owner_prepared=indexed_inventory is None)
                        release = application_store.get_verified_release_projection(
                            application_id, release_digest, include_components=True
                        )
                    primary = primary_scenario_entrypoint(effective_release_entrypoints(
                        application.entrypoints, status=release.get("entrypoint_status", "legacy"),
                        release_entrypoints=release.get("entrypoints", ()),
                    ))
                    kind, _, component_id = str((primary or {}).get("presentation_ref") or "").partition(":")
                    if kind != "scenario" or not component_id:
                        return
                    if (kind, component_id) not in release["component_keys"]:
                        return
                    catalog = release["catalog"]
                    declared_icon = str(catalog.get("icon") or (getattr(application, "display", {}) or {}).get("icon") or "").strip()
                    immutable_scenarios.add(component_id)
                    project_rows.append(
                        (
                            source_priority,
                            {
                                "id": application_id,
                                "primary_ref": f"scenario:{component_id}",
                                "application_release_digest": release_digest,
                                "title": str(catalog.get("title") or application_id),
                                "icon": declared_icon,
                                "icon_defined": bool(declared_icon),
                                "visibility": "listed",
                            },
                        )
                    )
                except NavigationProjectionUnavailable:
                    raise
                except Exception as exc:
                    if require_addressed and indexed_inventory is not None:
                        raise NavigationProjectionUnavailable("desktop_release_metadata_unavailable") from exc
                    cacheable = False
                    _log.debug(
                        "failed to resolve Application release desktop metadata "
                        "application=%s release=%s",
                        application_id,
                        release_digest,
                        exc_info=True,
                    )

            trials_by_application = {
                item.application_id: item for item in selected_editions
                if item.source == "local_trial"
            } if space != "dev" else {}
            phase_started = time.perf_counter()
            for application_id, selection in trials_by_application.items():
                reserve_application(application_id)
                from adaos.services.applications.lifecycle import observe_runtime_admission, timestamp, trial_launcher_blocker
                from adaos.services.applications.local_beta_admission import admission_path
                from adaos.services.artifact_pipeline.candidates import CandidateStore
                from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

                try:
                    runtime_root = str(getattr(selection, "runtime_root_ref", "") or "")
                    if runtime_root.startswith("trial:"):
                        candidate_id = runtime_root.removeprefix("trial:")
                        observe_dependency(TrialActivationStore(state_dir / "artifact_pipeline/trial-activations").path(candidate_id))
                        observe_dependency(admission_path(state_dir, candidate_id))
                        observe_dependency(CandidateStore(state_dir / "artifact_pipeline/candidates").path(candidate_id))
                    admission = observe_runtime_admission(
                        state_dir, selection, store=application_store,
                        transition_pending=(
                            application_id in indexed_inventory.pending_application_ids
                            if indexed_inventory is not None else None
                        ),
                    )
                except (OSError, ValueError, RuntimeError):
                    cacheable = False
                    admission = {"admission": "unavailable"}
                    _log.debug("unavailable Application launcher admission application=%s", application_id, exc_info=True)
                admitted = trial_launcher_blocker(admission) is None
                # Include every current selected Trial, even one contributing
                # only a shared skill and no primary launcher. Its lease can
                # change without an Application registry write.
                trial_admissions.append((
                    application_id, selection.release_digest, str(getattr(selection, "runtime_root_ref", "") or ""),
                    admission.get("admission"), admission.get("reason"),
                    admission.get("admission_kind"), admission.get("expires_at"),
                ))
                if admitted:
                    selected_releases.append((application_id, selection.release_digest, 3))
                    remaining = admission.get("remaining_seconds")
                    if isinstance(remaining, int):
                        expires_at = min(expires_at, now + remaining)
                    if admission.get("admission_kind") != "installed_local_beta":
                        try:
                            expiry = timestamp(admission.get("expires_at"))
                            if expiry is None:
                                shared_admission_qualified = False
                            else:
                                until = expiry.timestamp()
                                shared_admission_expiry = (
                                    min(shared_admission_expiry, until)
                                    if shared_admission_expiry is not None else until
                                )
                        except (TypeError, ValueError, OSError, OverflowError):
                            shared_admission_qualified = False
            timings["trial_admission"] = _elapsed_ms(phase_started)

            phase_started = time.perf_counter()
            for installation in installations:
                reserve_application(installation.application_id)
                if installation.status != "active":
                    continue
                if installation.application_id not in trials_by_application:
                    selected_releases.append((installation.application_id, installation.installed_release_digest, 2))
            for selection in (runtime_selections if target_webspace else selected_editions):
                if target_webspace and selection.webspace_id != target_webspace:
                    continue
                if selection.source not in {"local_trial", "stable_installation"}:
                    continue
                if selection.application_id in trials_by_application:
                    continue
                reserve_application(selection.application_id)
                selected_releases.append((selection.application_id, selection.release_digest,
                    3 if selection.source == "local_trial" else 2))
            timings["installed_selection"] = _elapsed_ms(phase_started)
            phase_started = time.perf_counter()
            try:
                if indexed_inventory is not None:
                    workspace_projects = indexed_inventory.workspace_projects
                    development_projects = indexed_inventory.development_projects
                else:
                    projection = ApplicationRegistryProjection(state_dir)
                    workspace_projects = projection.list_workspace_projects(include_hidden=False, limit=5000)
                    development_projects = projection.list_development_projects(limit=5000) if space == "dev" else ()
                project_rows.extend(
                    (0, project)
                    for project in workspace_projects
                    if str(project.get("id") or "") not in authoritative_applications
                )
                if space == "dev":
                    project_rows.extend(
                        (1, project)
                        for project in development_projects
                    )
            except Exception:
                cacheable = False
                _log.debug("failed to resolve desktop Application metadata", exc_info=True)
            timings["compatibility_projects"] = _elapsed_ms(phase_started)
            phase_started = time.perf_counter()
            for application_id, release_digest, priority in dict.fromkeys(selected_releases):
                append_release(application_id, release_digest, source_priority=priority)
            timings["release_metadata"] = _elapsed_ms(phase_started)
            phase_started = time.perf_counter()
            application_by_scenario: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}
            for source_priority, project in project_rows:
                if project.get("visibility") == "hidden":
                    continue
                primary_ref = str(project.get("primary_ref") or "").strip()
                if not project.get("id"):
                    continue
                if source_priority < 2 and not any(
                    (entry.get("presentation") or entry.get("presentation_ref")) == primary_ref
                    for entry in project.get("entrypoints") or ()
                ):
                    continue
                kind, separator, component_id = primary_ref.partition(":")
                if separator and kind == "scenario" and component_id:
                    if space == "dev" and source_priority != 1 and not (
                        component_id == "applications" or relation_purpose_for_scenario(component_id) == BUILDER_SELF_HOST
                    ):
                        continue
                    icon = str(project.get("icon") or "").strip()
                    rank = (
                        source_priority,
                        int(str(project.get("visibility") or "") == "listed"),
                        int(bool(icon and icon != "apps-outline")),
                    )
                    current = application_by_scenario.get(component_id)
                    if current is None or rank > current[0]:
                        application_by_scenario[component_id] = (rank, project)

            children_by_id = {child.name: child for child in children}
            scenario_ids = sorted(application_by_scenario if current_cut is not None or space == "dev"
                                  else set(children_by_id) | immutable_scenarios)
            for scenario_id in scenario_ids:
                if scenario_id == "web_desktop":
                    continue
                selected_project = application_by_scenario.get(scenario_id)
                if selected_project is None:
                    continue
                project = selected_project[1]
                manifest: Mapping[str, Any] = {}
                if scenario_id not in immutable_scenarios or selected_project[0][0] == 1:
                    manifest_options = {}
                    if current_cut is not None:
                        # Preserve the workspace-child requirement of the
                        # legacy launcher contract without enumerating unrelated
                        # directories. Missing candidates must also invalidate
                        # their exact witness if they later appear.
                        if (scenario_id in {".", ".."} or Path(scenario_id).name != scenario_id
                                or "/" in scenario_id or "\\" in scenario_id):
                            continue
                        candidate = (
                            scenarios_loader.scenario_root_for_space(scenario_id, "dev")
                            if space == "dev" and selected_project[0][0] == 1
                            else root / scenario_id
                        )
                        observe_dependency(candidate)
                        if not candidate.is_dir():
                            continue
                        manifest_options["observe_candidate"] = observe_dependency
                    if space == "dev":
                        manifest = scenarios_loader.read_manifest(scenario_id, space="dev", **manifest_options)
                        if not isinstance(manifest, dict) or not manifest:
                            manifest = scenarios_loader.read_manifest(
                                scenario_id, space="workspace", **manifest_options,
                            )
                    else:
                        manifest = scenarios_loader.read_manifest(
                            scenario_id, space="workspace", **manifest_options,
                        )
                    if not isinstance(manifest, dict) or not manifest:
                        continue
                    if manifest.get("type") != "desktop":
                        continue
                title = str(
                    project.get("title")
                    or manifest.get("title")
                    or manifest.get("name")
                    or scenario_id
                )
                icon = str(project.get("icon") or "apps-outline").strip() or "apps-outline"
                # Only the selected immutable Application release on the
                # prepared addressed profile advertises the caller precondition.
                # Standalone compatibility and Workspace/DEV projects do not
                # claim support for the addressed launcher observation.
                release_digest = (str(project.get("application_release_digest") or "")
                                  if indexed_inventory is not None and selected_project[0][0] >= 2
                                  and space != "dev" else "")
                if not project.get("icon_defined", bool(project.get("icon"))):
                    from adaos.services.applications.presentation import icon_fallback
                    entry = (scenario_id, title, icon, icon_fallback(title)["iconText"], str(project["id"]))
                else:
                    entry = (scenario_id, title, icon, "", str(project["id"]))
                entries.append((*entry, release_digest) if release_digest else entry)
            timings["launcher_merge"] = _elapsed_ms(phase_started)
            phase_started = time.perf_counter()
            # A concurrent installation or Trial change invalidates the read as
            # a reusable snapshot even if this request completed successfully.
            final_stamp = self._desktop_catalog_source_stamp(
                root, state_dir, space=space, webspace_id=target_webspace,
                **({"require_addressed": True} if require_addressed else {}),
            ) if (
                cacheable or current_cut is not None) else ()
            if current_cut is not None and current_cut not in {row[0] for row in final_stamp}:
                raise NavigationProjectionUnavailable("desktop_catalog_changed_during_read")
            if (
                cacheable
                and stamp == final_stamp
                and all(self._desktop_catalog_dependency_stamp(row[0]) == row
                        for row in (*dependencies.values(), *prepared_metadata_dependencies.values()))
            ):
                admission_fingerprint = (
                    _fingerprint_json_like(sorted(trial_admissions))
                    if shared_admission_qualified and space != "dev" else None
                )
                stored = _RUNTIME.cache.put_desktop_scenarios(
                    cache_key, now, expires_at, stamp, entries,
                    # The committed checkpoint covers prepared owner metadata.
                    # Unprojected Trial admission/transition and mutable
                    # compatibility manifests retain their actual witnesses.
                    dependencies=tuple(sorted(dependencies.values())),
                    expected_generation=catalog_generation,
                    admission_fingerprint=admission_fingerprint,
                    admission_expires_at=shared_admission_expiry,
                )
                if stored and admission_fingerprint is not None:
                    self._last_desktop_catalog_admission = (admission_fingerprint, shared_admission_expiry)
            timings["final_witness"] = _elapsed_ms(phase_started)
        except NavigationProjectionUnavailable:
            # A dirty current catalog is not an authoritative empty desktop.
            raise
        except Exception:
            if require_addressed:
                raise NavigationProjectionUnavailable("desktop_catalog_unavailable")
            _log.debug("failed to list desktop scenarios", exc_info=True)
        return entries

    # --- helpers ---------------------------------------------------------

    def _load_webui(
        self,
        skill_name: str,
        space: str,
        *,
        log_missing: bool = False,
        root_override: Path | None = None,
        source_authority_override: str | None = None,
        include_component_updates: bool = True,
    ) -> dict[str, Any] | None:
        return _RUNTIME.skill_catalog.load_webui(
            self,
            _skill_catalog_operations(self.ctx),
            skill_name,
            space,
            log_missing=log_missing,
            root_override=root_override,
            source_authority_override=source_authority_override,
            include_component_updates=include_component_updates,
        )

    def _collect_skill_decls(
        self,
        mode: str = "mixed",
        *,
        include_remote: bool = True,
        include_component_updates: bool = True,
    ) -> list[dict[str, Any]]:
        return _RUNTIME.skill_catalog.collect_skill_decls(
            self,
            _skill_catalog_operations(self.ctx),
            mode,
            include_remote=include_remote,
            include_component_updates=include_component_updates,
        )

    def _collect_remote_skill_decls(self) -> list[dict[str, Any]]:
        return _RUNTIME.skill_catalog.collect_remote_skill_decls(
            self,
            _skill_catalog_operations(self.ctx),
        )

    def _collect_skill_decls_from_root(self, skills_root: Path) -> list[dict[str, Any]]:
        return _RUNTIME.skill_catalog.collect_skill_decls_from_root(
            self,
            _skill_catalog_operations(self.ctx),
            skills_root,
        )

    def _apply_ydoc_defaults_in_txn(self, ydoc: Y.YDoc, txn: Any, decls: List[Dict[str, Any]]) -> None:  # type: ignore[override]
        spec: Dict[str, Any] = {}
        for decl in decls:
            raw = decl.get("ydoc_defaults") or {}
            if not isinstance(raw, dict):
                continue
            node_id = str(decl.get("node_id") or "").strip()
            for path, default in raw.items():
                if not isinstance(path, str):
                    continue
                if _decl_is_node_owned(decl) and node_id:
                    path = node_scope_data_path(path, node_id)
                # Preserve first writer semantics for conflicting defaults.
                spec.setdefault(path, default)

        current_top_cache: Dict[tuple[str, str], Any] = {}
        missing = object()
        for path, default in spec.items():
            segments = [s for s in path.split("/") if s]
            if len(segments) < 2:
                continue
            root_name, key = segments[0], segments[1]
            root = ydoc.get_map(root_name)
            cache_key = (root_name, key)
            if len(segments) == 2:
                current_top = current_top_cache.get(cache_key, missing)
                if current_top is missing:
                    current_top = root.get(key)
                    current_top_cache[cache_key] = current_top
                if current_top is not None:
                    continue
                try:
                    value = json.loads(json.dumps(default))
                except Exception:
                    value = default
                _set_map_value_if_changed(root, txn, key, value)
                current_top_cache[cache_key] = root.get(key)
                continue
            current_top = current_top_cache.get(cache_key, missing)
            if current_top is missing:
                current_top = root.get(key)
                current_top_cache[cache_key] = current_top
            tail = segments[2:]
            if _nested_json_path_exists(current_top, tail):
                continue
            try:
                value = json.loads(json.dumps(default))
            except Exception:
                value = default
            changed, merged = _merge_nested_json_path(current_top, tail, value)
            if changed:
                _set_map_value_if_changed(root, txn, key, merged)
                current_top_cache[cache_key] = root.get(key)

    def _apply_scenario_ydoc_defaults_in_txn(self, ydoc: Y.YDoc, txn: Any, defaults: Mapping[str, Any]) -> None:
        """Initialize explicit scenario workspace data under the same owner cut.

        Do not re-seed the room, overwrite an existing value (including null),
        or replace an attached map. Skill defaults retain their existing owner
        order. A scenario never creates data under a remote/node address.
        """
        if not defaults:
            return
        root = ydoc.get_map("data")
        missing = object()
        for path, value in defaults.items():
            parts = workspace_default_data_path(path)
            if parts is None:
                continue
            cursor = root
            for index, key in enumerate(parts[1:], start=1):
                tail = parts[index + 1:]
                current = cursor.get(key, missing)
                if current is missing:
                    next_value = _new_default_subtree(tail, value)
                    if next_value is None:
                        cursor.set(txn, key, None)
                    else:
                        _set_map_value_if_changed(cursor, txn, key, next_value)
                    break
                if not tail:
                    break
                if _is_y_map_value(current):
                    cursor = current
                    continue
                if isinstance(current, Mapping):
                    updated = _fill_missing_json_default(current, tail, value)
                    if updated is not None:
                        # Keep the encoding of an existing atomic JSON branch;
                        # attached YMaps above are updated in-place instead.
                        cursor.set(txn, key, updated)
                break

    def _collect_resolver_inputs_in_doc(
        self,
        ydoc: Y.YDoc,
        webspace_id: str,
        *,
        materialization_identity: Mapping[str, Any] | None = None,
        scenario_id_override: str | None = None,
        skill_decls_override: Iterable[Mapping[str, Any]] | None = None,
        skill_decls_fingerprint_override: str | None = None,
        desktop_scenarios_override: Iterable[tuple[str, ...]] | None = None,
        scenario_content_override: Mapping[str, Any] | None = None,
        external_inputs_override: Mapping[str, Any] | None = None,
    ) -> WebspaceResolverInputs:
        collect_inputs = _RUNTIME.resolution.collect_inputs
        kwargs: dict[str, Any] = {
            "materialization_identity": materialization_identity,
            "scenario_id_override": scenario_id_override,
            "skill_decls_override": skill_decls_override,
            "skill_decls_fingerprint_override": skill_decls_fingerprint_override,
            "desktop_scenarios_override": desktop_scenarios_override,
            "scenario_content_override": scenario_content_override,
            "external_inputs_override": external_inputs_override,
        }
        try:
            signature = inspect.signature(collect_inputs)
            parameters = signature.parameters
            supports_extra_kwargs = any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            )
            if not supports_extra_kwargs:
                kwargs = {
                    key: value
                    for key, value in kwargs.items()
                    if key in parameters
                }
        except Exception:
            pass
        return collect_inputs(
            self,
            _resolution_operations(self.ctx),
            ydoc,
            webspace_id,
            **kwargs,
        )

    def resolve_webspace(self, inputs: WebspaceResolverInputs) -> WebspaceResolverOutputs:
        # Component notices belong to the actual room. Prepare them before
        # cache lookup; the shared scenario core's synthetic room must never
        # be used as a placement boundary, and its key includes this cut.
        if inputs.scenario_component_updates is None:
            inputs = replace(inputs, scenario_component_updates=read_scenario_component_updates(
                inputs.webspace_id, inputs.scenario_id, inputs.desktop_scenarios,
            ))
        cache_keys = _resolver_cache_keys(inputs)
        resolver_fingerprint = _resolver_input_fingerprint(inputs, cache_keys=cache_keys)
        resolver_debug = {
            "source": str(inputs.scenario_source or ""),
            "legacy_fallback": bool(inputs.legacy_scenario_fallback),
            "cache_keys": dict(cache_keys),
            "input_fingerprint": resolver_fingerprint,
            "cache_hit": False,
            "source_page": _debug_page_signature_from_application(inputs.scenario_application),
        }
        cached = _get_cached_resolved_outputs(resolver_fingerprint)
        if cached is not None:
            resolver_debug["cache_hit"] = True
            resolver_debug["resolved_page"] = _debug_page_signature_from_application(cached.application)
            self._last_resolver_debug = resolver_debug
            return cached

        # A Trial is selected per Webspace, even when the catalog contains no
        # Trial launchers. Its selected release must reach the resolver intact.
        has_trial_selection = inputs.scenario_source == "application_trial" or bool(inputs.metadata.get("trial_apps"))
        shared_core_eligible = not has_trial_selection and not any(
            bool(value) for value in _coerce_dict(inputs.live_state or {}).values()
        )
        if shared_core_eligible:
            core_inputs = replace(
                inputs,
                webspace_id="__shared_materialization_core__",
                metadata={},
                overlay_snapshot={},
                live_state={},
            )
            core_fingerprint = _resolver_core_fingerprint(inputs)
            core = _get_cached_resolved_outputs(core_fingerprint)
            core_cache_hit = core is not None
            if core is None:
                core = self._resolve_webspace_uncached(core_inputs)
                _remember_resolved_outputs(core_fingerprint, core)
            resolved = _apply_webspace_overlay_to_resolved(core, inputs)
            resolver_debug["core_cache_hit"] = core_cache_hit
            resolver_debug["core_fingerprint"] = core_fingerprint
        else:
            resolved = self._resolve_webspace_uncached(inputs)
            resolver_debug["core_cache_hit"] = False
            resolver_debug["core_cache_bypass"] = "runtime_selection" if has_trial_selection else "live_state"

        _remember_resolved_outputs(resolver_fingerprint, resolved)
        resolver_debug["resolved_page"] = _debug_page_signature_from_application(resolved.application)
        self._last_resolver_debug = resolver_debug
        return resolved

    def _resolve_webspace_uncached(self, inputs: WebspaceResolverInputs) -> WebspaceResolverOutputs:
        return _RUNTIME.resolution.resolve(self, _resolution_operations(self.ctx), inputs)

    def _apply_resolved_state_in_doc(
        self,
        ydoc: Y.YDoc,
        webspace_id: str,
        resolved: WebspaceResolverOutputs,
        *,
        inputs: WebspaceResolverInputs | None = None,
        resolved_branch_fingerprints_override: Mapping[str, Any] | None = None,
        expected_request_id: str | None = None,
        force_selector_write: bool = False,
        defer_publication: bool = False,
        prepared_projection_branches: Mapping[str, Any] | None = None,
        invocation_profile_prepared: bool = False,
        prepared_invocation_profile: Mapping[str, Any] | None = None,
    ) -> None:
        _RUNTIME.resolution.apply(
            self,
            _resolution_operations(self.ctx),
            ydoc,
            webspace_id,
            resolved,
            inputs=inputs,
            resolved_branch_fingerprints_override=resolved_branch_fingerprints_override,
            expected_request_id=expected_request_id,
            force_selector_write=force_selector_write,
            defer_publication=defer_publication,
            prepared_projection_branches=prepared_projection_branches,
            invocation_profile_prepared=invocation_profile_prepared,
            prepared_invocation_profile=prepared_invocation_profile,
        )

    def apply_materialized_payload_to_doc(
        self,
        ydoc: Y.YDoc,
        webspace_id: str,
        payload: Mapping[str, Any],
        *,
        expected_request_id: str | None = None,
        materialization_identity: Mapping[str, Any] | None = None,
        defer_publication: bool = False,
        prepared_projection: _PreparedMaterializedProjection | None = None,
        invocation_profile_prepared: bool = False,
        prepared_invocation_profile: Mapping[str, Any] | None = None,
    ) -> WebUIRegistryEntry:
        apply_started = time.perf_counter()
        timings: Dict[str, float] = {}
        self._last_resolver_debug = None
        self._last_apply_summary = None
        self._last_apply_phase_timings_ms = None
        self._last_materialized_payload = None
        self._last_projection_publication = None

        # Canonical identity tokens normalize punctuation (including ':').
        policy_prefix = _normalize_materialization_token(_RESOLVER_POLICY_PROFILE) + "_"
        payload_metadata = payload.get("metadata")
        payload_contract = payload_metadata.get("materialization") if isinstance(payload_metadata, Mapping) else None
        payload_identity = payload_contract.get("identity") if isinstance(payload_contract, Mapping) else None
        current_profile = any(
            isinstance(identity, Mapping) and str(identity.get("policy_fingerprint") or "").startswith(policy_prefix)
            for identity in (materialization_identity, payload_identity)
        )
        if (current_profile
                and not isinstance(payload.get("scenario_ydoc_defaults"), Mapping)):
            # An old or incomplete worker payload cannot be relabelled as the
            # current resolver contract. The recovery path must prepare again.
            raise RuntimeError("materialized_payload_defaults_missing")

        if expected_request_id:
            from adaos.services.yjs.projection_convergence import navigation_target, require_navigation_release_identity

            target = navigation_target(webspace_id, expected_request_id)
            if target is not None and target.release_expectation is not None:
                from .webspace_components.cache import materialized_payload_release_matches

                scenario = payload.get("scenario_id")
                # Never relabel the actual resolved payload with the earlier
                # admission identity after a release cutover.
                require_navigation_release_identity(webspace_id, expected_request_id, scenario, materialization_identity)
                if not materialized_payload_release_matches(materialization_identity, payload):
                    raise ApplicationReleaseChanged()

        stage_started = time.perf_counter()
        if prepared_projection is None:
            payload_branch_fingerprints = _materialized_payload_branch_fingerprints(payload)
            resolved = _resolved_outputs_from_cache_payload(payload)
            wire_branches = None
        else:
            if prepared_projection.payload is not payload:
                raise RuntimeError("materialized_payload_preparation_mismatch")
            payload_branch_fingerprints = prepared_projection.branch_fingerprints
            resolved = prepared_projection.resolved
            wire_branches = prepared_projection.wire_branches
            if isinstance(payload, dict) and payload_branch_fingerprints:
                payload[_MATERIALIZED_PAYLOAD_BRANCH_FINGERPRINTS_KEY] = dict(payload_branch_fingerprints)
        inputs = _materialized_payload_inputs(
            webspace_id,
            payload,
            resolved,
            materialization_identity=materialization_identity,
        )
        _record_timing(timings, "load_materialized_payload", stage_started)

        _raise_if_rebuild_request_superseded(webspace_id, expected_request_id)
        stage_started = time.perf_counter()
        self._apply_resolved_state_in_doc(
            ydoc,
            webspace_id,
            resolved,
            inputs=inputs,
            resolved_branch_fingerprints_override=payload_branch_fingerprints,
            expected_request_id=expected_request_id,
            force_selector_write=True,
            defer_publication=defer_publication,
            **({"prepared_projection_branches": wire_branches} if wire_branches is not None else {}),
            **({"invocation_profile_prepared": True, "prepared_invocation_profile": prepared_invocation_profile}
               if invocation_profile_prepared else {}),
        )
        _record_timing(timings, "apply", stage_started)
        apply_phase_timings = _copy_timing_map(self._last_apply_phase_timings_ms) or {}
        timings.update(apply_phase_timings)

        stage_started = time.perf_counter()
        entry = resolved.to_registry_entry()
        _record_timing(timings, "to_registry_entry", stage_started)
        self._last_rebuild_timings_ms = _finalize_timing_map(timings, started_at=apply_started)
        self._last_resolver_debug = {
            "source": "materialized_payload",
            "cache_hit": True,
            "scenario_id": resolved.scenario_id,
        }
        if isinstance(payload, Mapping):
            last_payload = dict(payload)
            last_payload.pop("_shared_projection_context", None)
            last_payload.setdefault("schema", "adaos.webspace.materialized_payload.v1")
            last_payload["metadata"] = _clone_json_like(inputs.metadata)
            last_payload["compatibility_cache_presence"] = {
                str(key): bool(value)
                for key, value in (inputs.compatibility_cache_presence or {}).items()
                if str(key).strip()
            }
            last_payload["scenario_source"] = str(inputs.scenario_source or "")
            last_payload["legacy_scenario_fallback"] = bool(inputs.legacy_scenario_fallback)
            self._last_materialized_payload = last_payload
        else:
            self._last_materialized_payload = _resolved_outputs_to_materialized_payload(resolved, inputs=inputs)
        return entry

    def _resolve_in_doc(self, ydoc: Y.YDoc, webspace_id: str) -> WebspaceResolverOutputs:
        return self.resolve_webspace(self._collect_resolver_inputs_in_doc(ydoc, webspace_id))

    def _rebuild_in_doc(
        self,
        ydoc: Y.YDoc,
        webspace_id: str,
        *,
        expected_request_id: str | None = None,
        materialization_identity: Mapping[str, Any] | None = None,
        skill_decls_override: Iterable[Mapping[str, Any]] | None = None,
        skill_decls_fingerprint_override: str | None = None,
    ) -> WebUIRegistryEntry:
        rebuild_started = time.perf_counter()
        timings: Dict[str, float] = {}
        self._last_resolver_debug = None
        self._last_collect_inputs_timings_ms = None
        self._last_apply_summary = None
        self._last_apply_phase_timings_ms = None
        self._last_materialized_payload = None

        stage_started = time.perf_counter()
        inputs = self._collect_resolver_inputs_in_doc(
            ydoc,
            webspace_id,
            materialization_identity=materialization_identity,
            skill_decls_override=skill_decls_override,
            skill_decls_fingerprint_override=skill_decls_fingerprint_override,
        )
        _record_timing(timings, "collect_inputs", stage_started)
        collect_phase_timings = _copy_timing_map(self._last_collect_inputs_timings_ms) or {}
        timings.update(collect_phase_timings)

        stage_started = time.perf_counter()
        resolved = self.resolve_webspace(inputs)
        _record_timing(timings, "resolve", stage_started)

        _raise_if_rebuild_request_superseded(webspace_id, expected_request_id)
        stage_started = time.perf_counter()
        self._apply_resolved_state_in_doc(
            ydoc,
            webspace_id,
            resolved,
            inputs=inputs,
            expected_request_id=expected_request_id,
        )
        _record_timing(timings, "apply", stage_started)
        apply_phase_timings = _copy_timing_map(self._last_apply_phase_timings_ms) or {}
        timings.update(apply_phase_timings)

        stage_started = time.perf_counter()
        entry = resolved.to_registry_entry()
        _record_timing(timings, "to_registry_entry", stage_started)
        self._last_rebuild_timings_ms = _finalize_timing_map(timings, started_at=rebuild_started)
        self._last_materialized_payload = _resolved_outputs_to_materialized_payload(resolved, inputs=inputs)

        try:
            _log.debug(
                "rebuilt webspace=%s scenario=%s source=%s legacy_fallback=%s cache_hit=%s apply=%d/%d apps=%d widgets=%d timings_ms=%s",
                webspace_id,
                resolved.scenario_id,
                str(inputs.scenario_source or ""),
                bool(inputs.legacy_scenario_fallback),
                bool((self._last_resolver_debug or {}).get("cache_hit")),
                int((self._last_apply_summary or {}).get("changed_branches") or 0),
                int((self._last_apply_summary or {}).get("branch_count") or 0),
                len(entry.apps),
                len(entry.widgets),
                self._last_rebuild_timings_ms,
            )
        except Exception:
            pass

        return entry

    async def _rebuild_in_doc_async(
        self,
        ydoc: Y.YDoc,
        webspace_id: str,
        *,
        expected_request_id: str | None = None,
        materialization_identity: Mapping[str, Any] | None = None,
    ) -> WebUIRegistryEntry:
        """Resolve plain materialization data off the YDoc owner event loop."""

        rebuild_started = time.perf_counter()
        timings: Dict[str, float] = {}
        self._last_resolver_debug = None
        self._last_collect_inputs_timings_ms = None
        self._last_apply_summary = None
        self._last_apply_phase_timings_ms = None
        self._last_materialized_payload = None

        stage_started = time.perf_counter()
        ui_map = ydoc.get_map("ui")
        scenario_id = (
            str(ui_map.get("current_scenario") or "web_desktop").strip()
            or "web_desktop"
        )
        # Unsolicited lifecycle/reload work has no navigation request to fence.
        # It must not publish the old page after a newer projection has landed.
        projection_basis = (
            _projection_basis_in_doc(ydoc)
            if not expected_request_id or expected_request_id.startswith("refresh:") else None
        )
        if expected_request_id and expected_request_id.startswith("refresh:"):
            state = describe_webspace_rebuild_state(webspace_id)
            if (
                state.get("scenario_id") != scenario_id
                or state.get("refresh_generation") and projection_basis[1]
                and projection_basis[1] != state["refresh_generation"]
            ):
                raise _StaleRebuildRequestError(webspace_id, expected_request_id, "projection_basis_changed")

        def _check_background_projection_basis() -> None:
            if projection_basis is not None and _projection_basis_in_doc(ydoc) != projection_basis:
                raise _StaleRebuildRequestError(webspace_id, "background_projection", "projection_basis_changed")

        with capture_cpu_timings(timings, "prepare_catalog_sources"):
            (
                prepared_skill_decls,
                prepared_skill_fingerprint,
                desktop_scenarios,
                external_inputs,
            ) = await _run_materialization_sources(
                self._prepare_materialization_catalog_sources_sync,
                webspace_id,
                scenario_id,
                materialization_identity,
            )
        _record_timing(timings, "prepare_catalog_sources", stage_started)

        timings.update(source_preparation_timings(external_inputs))
        _check_background_projection_basis()
        _raise_if_rebuild_request_superseded(webspace_id, expected_request_id)
        stage_started = time.perf_counter()
        inputs = self._collect_resolver_inputs_in_doc(
            ydoc,
            webspace_id,
            materialization_identity=materialization_identity,
            skill_decls_override=prepared_skill_decls,
            skill_decls_fingerprint_override=prepared_skill_fingerprint,
            desktop_scenarios_override=desktop_scenarios,
            external_inputs_override=external_inputs,
        )
        _record_timing(timings, "collect_inputs", stage_started)
        timings.update(_copy_timing_map(self._last_collect_inputs_timings_ms) or {})

        _raise_if_rebuild_request_superseded(webspace_id, expected_request_id)
        with capture_cpu_timings(timings, "resolve_payload"):
            resolved, payload, worker_timings = await _run_materialization_cpu(
                self._resolve_materialized_payload_from_inputs_sync,
                inputs,
            )
        timings.update(worker_timings)

        _check_background_projection_basis()
        _raise_if_rebuild_request_superseded(webspace_id, expected_request_id)
        stage_started = time.perf_counter()
        from adaos.services.yjs.projection_convergence import navigation_gate_async

        async with navigation_gate_async(
            webspace_id, required=str(expected_request_id or "").startswith(("nav:", "refresh:")),
        ):
            self._apply_resolved_state_in_doc(
                ydoc,
                webspace_id,
                resolved,
                inputs=inputs,
                expected_request_id=expected_request_id,
            )
        _record_timing(timings, "apply", stage_started)
        timings.update(_copy_timing_map(self._last_apply_phase_timings_ms) or {})

        stage_started = time.perf_counter()
        entry = resolved.to_registry_entry()
        _record_timing(timings, "to_registry_entry", stage_started)
        self._last_rebuild_timings_ms = _finalize_timing_map(
            timings,
            started_at=rebuild_started,
        )
        self._last_materialized_payload = payload
        return entry

    def _resolve_materialized_payload_from_inputs_sync(
        self,
        inputs: WebspaceResolverInputs,
    ) -> tuple[WebspaceResolverOutputs, Dict[str, Any], Dict[str, float]]:
        """Resolve and serialize plain data off the YDoc owner loop."""

        timings: Dict[str, float] = {}
        stage_started = time.perf_counter()
        resolved = self.resolve_webspace(inputs)
        _record_timing(timings, "resolve", stage_started)
        stage_started = time.perf_counter()
        payload = _resolved_outputs_to_materialized_payload(resolved, inputs=inputs)
        _record_timing(timings, "build_materialized_payload", stage_started)
        return resolved, payload, timings

    def _prepare_materialization_skill_decls_sync(
        self,
        webspace_id: str,
        source_mode_override: str | None = None,
    ) -> tuple[List[Dict[str, Any]], str]:
        source_mode = str(source_mode_override or "").strip() or _resolve_projection_refresh_space(webspace_id)
        declarations = self._collect_skill_decls(source_mode)
        fingerprint = str(getattr(self, "_last_skill_decls_fingerprint", "") or "").strip()
        return declarations, fingerprint

    def _prepare_materialization_catalog_sources_sync(
        self,
        webspace_id: str,
        scenario_id: str,
        materialization_identity: Mapping[str, Any] | None = None,
        *,
        source_mode_override: str | None = None,
    ) -> tuple[
        List[Dict[str, Any]],
        str,
        List[Tuple[str, ...]],
        Dict[str, Any],
    ]:
        """Collect filesystem-backed resolver inputs outside the owner loop."""

        source_mode = (
            str(source_mode_override or "").strip()
            or _resolve_projection_refresh_space(webspace_id)
        )
        dependency_preflight: dict[str, Any] = {}
        dependency_preflight_ms = 0.0
        if _scenario_loader_space(source_mode) == "dev":
            from adaos.services.builder.dev_dependencies import (
                prepare_dev_prototype_dependencies,
            )

            dependency_preflight_started = time.perf_counter()
            dependency_preflight = prepare_dev_prototype_dependencies(
                scenario_id,
                webspace_id=webspace_id,
            )
            dependency_preflight_ms = _elapsed_ms(dependency_preflight_started)
            if not bool(dependency_preflight.get("ok")):
                code = dependency_preflight.get("error") or "builder_dev_dependency_preflight_failed"
                remedy = dependency_preflight.get("remediation")
                raise RuntimeError(f"{code}. {remedy}" if remedy else str(code))
        stage_started = time.perf_counter()
        declarations = self._collect_skill_decls(source_mode)
        declaration_ms = _elapsed_ms(stage_started)
        declaration_timings = dict(self._last_skill_catalog_timings_ms or {})
        fingerprint = str(getattr(self, "_last_skill_decls_fingerprint", "") or "").strip()
        prepared = self._prepare_materialization_external_sources_sync(
            webspace_id,
            scenario_id,
            declarations,
            fingerprint,
            materialization_identity,
            source_mode_override=source_mode,
        )
        external = dict(prepared[3])
        if dependency_preflight:
            external["dependency_preflight"] = dependency_preflight
        external["source_stage_timings_ms"] = {
            **external.get("source_stage_timings_ms", {}),
            "dependency_preflight": dependency_preflight_ms,
            "skill_declarations": declaration_ms,
            **{f"skill_catalog.{key}": value for key, value in declaration_timings.items()},
        }
        return prepared[0], prepared[1], prepared[2], external

    def _prepare_materialization_external_sources_sync(
        self,
        webspace_id: str,
        scenario_id: str,
        declarations: Iterable[Mapping[str, Any]],
        fingerprint: str,
        materialization_identity: Mapping[str, Any] | None = None,
        *,
        source_mode_override: str | None = None,
    ) -> tuple[
        List[Dict[str, Any]],
        str,
        List[Tuple[str, ...]],
        Dict[str, Any],
    ]:
        """Prepare filesystem-backed inputs when declarations already exist."""

        source_mode = (
            str(source_mode_override or "").strip()
            or _resolve_projection_refresh_space(webspace_id)
        )
        prepared_declarations = [
            dict(item) for item in declarations if isinstance(item, Mapping)
        ]
        prepared_fingerprint = str(fingerprint or "").strip()
        stage_started = time.perf_counter()
        desktop_scenarios = self._list_desktop_scenarios(space=source_mode, webspace_id=webspace_id)
        desktop_scenarios_ms = _elapsed_ms(stage_started)
        prepare_external_inputs = getattr(_RUNTIME.resolution, "prepare_external_inputs", None)
        if not callable(prepare_external_inputs):
            if not prepared_fingerprint:
                prepared_fingerprint = _fingerprint_json_like(prepared_declarations)
            return (
                prepared_declarations,
                prepared_fingerprint,
                desktop_scenarios,
                {},
            )
        prepared_declarations, prepared_fingerprint, external_inputs = (
            prepare_external_inputs(
                self,
                _resolution_operations(self.ctx),
                webspace_id,
                scenario_id,
                source_mode=source_mode,
                skill_decls=prepared_declarations,
                skill_decls_fingerprint=prepared_fingerprint,
                materialization_identity=materialization_identity,
            )
        )
        external_inputs["source_stage_timings_ms"] = {
            **external_inputs.get("source_stage_timings_ms", {}), "desktop_scenarios": desktop_scenarios_ms}
        return (
            prepared_declarations,
            prepared_fingerprint,
            desktop_scenarios,
            external_inputs,
        )

    async def resolve_materialized_payload_from_doc_async(
        self,
        ydoc: Y.YDoc,
        webspace_id: str,
        *,
        request_id: str | None = None,
        scenario_id: str | None = None,
        materialization_identity: Mapping[str, Any] | None = None,
        skill_decls_snapshot: Iterable[Mapping[str, Any]] | None = None,
        skill_decls_fingerprint: str | None = None,
        scenario_content_override: Mapping[str, Any] | None = None,
        skill_source_mode: str | None = None,
    ) -> WebUIRegistryEntry:
        """Resolve a payload from an owner-loop YDoc without mutating it."""

        started = time.perf_counter()
        timings: Dict[str, float] = {}
        self._last_resolver_debug = None
        self._last_collect_inputs_timings_ms = None
        self._last_apply_summary = None
        self._last_apply_phase_timings_ms = None
        self._last_materialized_payload = None
        self._last_worker_diagnostics = None

        if materialization_identity is None and scenario_content_override is None:
            selected = await _run_observed_materialization_cpu(
                timings, "selected_preview_inputs", _selected_preview_inputs, webspace_id, scenario_id,
            )
            if selected:
                scenario_id = selected["scenario_id"]
                scenario_content_override = selected["scenario_content_override"]
                skill_decls_snapshot = selected["skill_decls_snapshot"]
                skill_decls_fingerprint = selected["skill_decls_fingerprint"]
                materialization_identity = selected["materialization_identity"]

        prepared_skill_decls = skill_decls_snapshot
        prepared_skill_fingerprint = str(skill_decls_fingerprint or "").strip()
        prepared_scenario_id = str(scenario_id or "").strip()
        if not prepared_scenario_id:
            ui_map = ydoc.get_map("ui")
            prepared_scenario_id = (
                str(ui_map.get("current_scenario") or "web_desktop").strip()
                or "web_desktop"
            )
        if prepared_skill_decls is None:
            stage_started = time.perf_counter()
            (
                prepared_skill_decls,
                prepared_skill_fingerprint,
                desktop_scenarios,
                external_inputs,
            ) = await _run_observed_materialization_cpu(
                timings, "prepare_catalog_sources", self._prepare_materialization_catalog_sources_sync,
                webspace_id,
                prepared_scenario_id,
                materialization_identity,
                source_mode_override=skill_source_mode,
            )
            _record_timing(timings, "prepare_catalog_sources", stage_started)
        else:
            stage_started = time.perf_counter()
            (
                prepared_skill_decls,
                prepared_skill_fingerprint,
                desktop_scenarios,
                external_inputs,
            ) = await _run_observed_materialization_cpu(
                timings, "prepare_external_sources", self._prepare_materialization_external_sources_sync,
                webspace_id,
                prepared_scenario_id,
                prepared_skill_decls,
                prepared_skill_fingerprint,
                materialization_identity,
                source_mode_override=skill_source_mode,
            )
            _record_timing(timings, "prepare_external_sources", stage_started)

        timings.update(source_preparation_timings(external_inputs))
        _raise_if_rebuild_request_superseded(webspace_id, request_id)
        stage_started = time.perf_counter()
        inputs = self._collect_resolver_inputs_in_doc(
            ydoc,
            webspace_id,
            materialization_identity=materialization_identity,
            scenario_id_override=scenario_id,
            skill_decls_override=prepared_skill_decls,
            skill_decls_fingerprint_override=prepared_skill_fingerprint,
            desktop_scenarios_override=desktop_scenarios,
            scenario_content_override=scenario_content_override,
            external_inputs_override=external_inputs,
        )
        _record_timing(timings, "collect_inputs", stage_started)
        timings.update(_copy_timing_map(self._last_collect_inputs_timings_ms) or {})

        _raise_if_rebuild_request_superseded(webspace_id, request_id)
        resolved, payload, worker_timings = await _run_observed_materialization_cpu(
            timings, "resolve_payload", self._resolve_materialized_payload_from_inputs_sync,
            inputs,
        )
        timings.update(worker_timings)
        self._last_materialized_payload = payload
        self._last_rebuild_timings_ms = _finalize_timing_map(timings, started_at=started)
        self._last_rebuild_ydoc_timings_ms = {
            "payload_only": 0.0,
            "total": self._last_rebuild_timings_ms["total"],
        }
        self._last_apply_summary = {
            "branch_count": len(_EFFECTIVE_BRANCH_PATHS),
            "changed_branches": 0,
            "unchanged_branches": 0,
            "failed_branches": 0,
            "payload_only": True,
        }
        return resolved.to_registry_entry()

    async def resolve_materialized_payload_async(
        self,
        webspace_id: str,
        *,
        request_id: str | None = None,
        scenario_id: str | None = None,
        materialization_identity: Mapping[str, Any] | None = None,
        isolate_process: bool | None = None,
        skill_decls_snapshot: Iterable[Mapping[str, Any]] | None = None,
        skill_decls_fingerprint: str | None = None,
        scenario_content_override: Mapping[str, Any] | None = None,
        skill_source_mode: str | None = None,
        operational_ydoc: Any | None = None,
    ) -> WebUIRegistryEntry:
        if materialization_identity is None and scenario_content_override is None:
            selected = await _run_materialization_cpu(
                _selected_preview_inputs, webspace_id, scenario_id,
            )
            if selected:
                scenario_id = selected["scenario_id"]
                scenario_content_override = selected["scenario_content_override"]
                skill_decls_snapshot = selected["skill_decls_snapshot"]
                skill_decls_fingerprint = selected["skill_decls_fingerprint"]
                materialization_identity = selected["materialization_identity"]
        return await _RUNTIME.materialization.resolve_payload(
            self,
            _materialization_operations(),
            webspace_id,
            request_id=request_id,
            scenario_id=scenario_id,
            materialization_identity=materialization_identity,
            isolate_process=isolate_process,
            skill_decls_snapshot=skill_decls_snapshot,
            skill_decls_fingerprint=skill_decls_fingerprint,
            scenario_content_override=scenario_content_override,
            skill_source_mode=skill_source_mode,
            operational_ydoc=operational_ydoc,
        )

    # --- public API ------------------------------------------------------

    def compute_registry_for_webspace(
        self,
        webspace_id: str,
        *,
        request_id: str | None = None,
        materialization_identity: Mapping[str, Any] | None = None,
    ) -> WebUIRegistryEntry:
        """
        Compute and apply the effective UI model for the given webspace.

        This is a synchronous helper that loads the YDoc via get_ydoc(),
        rebuilds ui.application/data.catalog/data.installed/registry.merged
        and returns the resulting registry snapshot.
        """
        with _webspace_runtime_sync_write_meta(
            root_names=["ui", "data", "registry", "runtime"],
            source="webspace_runtime.rebuild_sync",
        ):
            with get_ydoc(webspace_id) as ydoc:
                return self._rebuild_in_doc(
                    ydoc,
                    webspace_id,
                    expected_request_id=request_id,
                    materialization_identity=materialization_identity,
                )

    def _rebuild_fresh_doc_snapshot_sync(
        self,
        webspace_id: str,
        *,
        request_id: str | None = None,
        initial_scenario_id: str | None = None,
        materialization_identity: Mapping[str, Any] | None = None,
        skill_decls_snapshot: Iterable[Mapping[str, Any]] | None = None,
        skill_decls_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        """Build a fresh materialization snapshot in the calling thread.

        ``y_py`` documents must be created and dropped in the same thread. This
        helper intentionally returns only plain Python data and encoded bytes.
        """
        rebuild_started = time.perf_counter()
        ydoc_timings: Dict[str, float] = {}
        worker_runtime = WebspaceScenarioRuntime(self.ctx)
        ydoc: Any | None = None
        try:
            ydoc = Y.YDoc()
            ydoc_timings["ystore_apply_updates"] = 0.0
            seed_scenario = str(initial_scenario_id or "").strip()
            if seed_scenario:
                stage_started = time.perf_counter()
                ui_map = ydoc.get_map("ui")
                with ydoc.begin_transaction() as txn:
                    _set_map_value_if_changed(ui_map, txn, "current_scenario", seed_scenario)
                _record_timing(ydoc_timings, "seed_initial_scenario", stage_started)
            stage_started = time.perf_counter()
            entry = worker_runtime._rebuild_in_doc(
                ydoc,
                webspace_id,
                expected_request_id=request_id,
                materialization_identity=materialization_identity,
                skill_decls_override=skill_decls_snapshot,
                skill_decls_fingerprint_override=skill_decls_fingerprint,
            )
            _record_timing(ydoc_timings, "in_doc_rebuild", stage_started)
            stage_started = time.perf_counter()
            snapshot_update = Y.encode_state_as_update(ydoc)  # type: ignore[arg-type]
            state_vector = Y.encode_state_vector(ydoc)  # type: ignore[arg-type]
            _record_timing(ydoc_timings, "encode_snapshot", stage_started)
            ydoc_timings["encode_diff"] = 0.0
            ydoc_timings["ystore_write_update"] = 0.0
            ydoc_timings["room_update"] = 0.0
            return {
                "entry": entry,
                "snapshot_update": bytes(snapshot_update or b""),
                "state_vector": bytes(state_vector or b""),
                "materialized_payload": _clone_json_like(worker_runtime._last_materialized_payload or {}),
                "rebuild_timings_ms": _copy_timing_map(worker_runtime._last_rebuild_timings_ms),
                "resolver_debug": dict(worker_runtime._last_resolver_debug or {}),
                "apply_summary": dict(worker_runtime._last_apply_summary or {}),
                "apply_phase_timings_ms": _copy_timing_map(worker_runtime._last_apply_phase_timings_ms),
                "ydoc_timings_ms": _finalize_timing_map(ydoc_timings, started_at=rebuild_started),
            }
        except Exception as exc:
            ydoc = None
            raise RuntimeError(f"fresh_doc_materialization_failed: {type(exc).__name__}: {exc}") from None
        finally:
            ydoc = None

    async def rebuild_webspace_async(
        self,
        webspace_id: str,
        *,
        request_id: str | None = None,
        publish_live_room: bool = True,
        prefer_live_room: bool | None = None,
        initial_scenario_id: str | None = None,
        materialization_identity: Mapping[str, Any] | None = None,
        fresh_doc: bool = False,
        replace_ystore_snapshot: bool = False,
    ) -> WebUIRegistryEntry:
        return await _RUNTIME.materialization.rebuild(
            self,
            _materialization_operations(),
            webspace_id,
            request_id=request_id,
            publish_live_room=publish_live_room,
            prefer_live_room=prefer_live_room,
            initial_scenario_id=initial_scenario_id,
            materialization_identity=materialization_identity,
            fresh_doc=fresh_doc,
            replace_ystore_snapshot=replace_ystore_snapshot,
        )


# --- webspace helpers ---------------------------------------------------


def _payload(evt: Any) -> Dict[str, Any]:
    if hasattr(evt, "payload"):
        data = getattr(evt, "payload") or {}
        if isinstance(data, dict):
            return data
    if isinstance(evt, dict):
        return evt
    return {}


def _event_type(evt: Any) -> str | None:
    if hasattr(evt, "type"):
        token = str(getattr(evt, "type") or "").strip()
        if token:
            return token
    if isinstance(evt, dict):
        direct = str(evt.get("_event_type") or "").strip()
        if direct:
            return direct
        if "payload" in evt and "type" in evt:
            token = str(evt.get("type") or "").strip()
            if token:
                return token
        meta = evt.get("_meta")
        if isinstance(meta, dict):
            token = str(meta.get("event_type") or "").strip()
            if token:
                return token
    return None


def _webspace_id(payload: Dict[str, Any]) -> str:
    """
    Resolve target webspace id for an event payload.

    Explicit fields on the payload (webspace_id/workspace_id) take
    precedence over metadata injected by the transport (_meta).
    """
    if isinstance(payload, dict):
        direct = payload.get("webspace_id") or payload.get("workspace_id")
        if direct:
            return str(direct)
        meta = payload.get("_meta")
        if isinstance(meta, dict):
            token = meta.get("webspace_id") or meta.get("workspace_id")
            if token:
                return str(token)
    return default_webspace_id()


def _payload_command_trace(payload: Dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    meta = payload.get("_meta") if isinstance(payload.get("_meta"), dict) else {}
    return {
        "cmd_id": str(meta.get("cmd_id") or "").strip() or None,
        "gateway_client": str(meta.get("gateway_client") or "").strip() or None,
        "gateway_command_seq": int(meta.get("gateway_command_seq") or 0),
        "gateway_command_fingerprint": str(meta.get("gateway_command_fingerprint") or "").strip() or None,
        "device_id": str(meta.get("device_id") or "").strip() or None,
        "trace_id": str(meta.get("trace_id") or "").strip() or None,
    }


async def _resolve_rebuild_scenario_target(
    webspace_id: str,
    requested_scenario_id: str | None,
    *,
    prefer_manifest_home_before_current: bool = False,
) -> tuple[WebspaceOperationalState, str, str]:
    """
    Resolve the effective scenario target for backend-owned rebuild flows.

    ``prefer_manifest_home_before_current`` preserves legacy reload/reset
    behaviour where the stored manifest home scenario remains authoritative
    unless the caller explicitly overrides it.
    """
    state = await describe_webspace_operational_state(webspace_id)
    requested = str(requested_scenario_id or "").strip()
    if requested:
        return state, requested, "explicit"

    stored_home = str(state.stored_home_scenario or "").strip() or None
    current = str(state.current_scenario or "").strip() or None
    effective_home = str(state.effective_home_scenario or "").strip() or None

    if prefer_manifest_home_before_current:
        if stored_home:
            return state, stored_home, "manifest_home"
        if current:
            return state, current, "current_scenario"
    else:
        if current:
            return state, current, "current_scenario"
        if effective_home:
            return state, effective_home, "manifest_home"

    return state, "web_desktop", "default"


def _resolve_projection_refresh_space(webspace_id: str) -> str:
    # Development webspaces have an invariant DEV source mode. Resolving this
    # through ``get_workspace`` opened SQLite and ran schema/default
    # normalization for every materialization identity lookup. A browser opens
    # several rebuild paths at once, turning that redundant catalog read into
    # seconds of lock and disk contention before the source cache can even be
    # addressed.
    token = str(webspace_id or "").strip()
    try:
        if workspace_index._is_dev_workspace_id(token):
            return "dev"
    except Exception:
        if token.lower().endswith("-dev"):
            return "dev"
    try:
        row = workspace_index.get_workspace(token) or workspace_index.ensure_workspace(token)
        return _RUNTIME.projections.space_for_source(getattr(row, "effective_source_mode", ""))
    except Exception:
        return "workspace"


async def _refresh_projection_rules_for_rebuild(
    ctx: AgentContext,
    webspace_id: str,
    *,
    scenario_id: str | None = None,
    scenario_resolution: str | None = None,
) -> dict[str, Any]:
    async def _resolve_target(target: str, requested: str | None):
        return await _resolve_rebuild_scenario_target(
            target,
            requested,
            prefer_manifest_home_before_current=False,
        )

    result = await _RUNTIME.projections.refresh_for_rebuild(
        registry=getattr(ctx, "projections", None),
        webspace_id=webspace_id,
        scenario_id=scenario_id,
        scenario_resolution=scenario_resolution,
        resolve_target=_resolve_target,
        resolve_space=_resolve_projection_refresh_space,
    )
    if result.get("error"):
        _log.debug(
            "failed to refresh data_projections for scenario=%s: %s",
            result.get("scenario_id"),
            result["error"],
        )
    return result


def _slugify_webspace_id(raw: str | None) -> str:
    if not raw:
        return ""
    # Preserve original casing while normalising invalid characters so that
    # webspace ids used in events and YDoc room names stay identical.
    token = _WS_ID_RE.sub("-", str(raw).strip())
    return token.strip("-")


def _allocate_webspace_id(raw: str | None) -> str:
    candidate = _slugify_webspace_id(raw)
    if not candidate:
        candidate = f"space-{secrets.token_hex(2)}"
    base = candidate
    suffix = 1
    while workspace_index.get_workspace(candidate):
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _is_dev_title(title: Optional[str]) -> bool:
    if not title:
        return False
    return str(title).lstrip().upper().startswith("DEV:")


def _display_name_for_kind(title: Optional[str], *, webspace_id: str, kind: str) -> str:
    raw_title = (title or webspace_id).strip() or webspace_id
    if kind == "dev":
        if _is_dev_title(raw_title):
            return raw_title
        return f"DEV: {raw_title}"
    if _is_dev_title(raw_title):
        return raw_title.lstrip()[4:].lstrip() or webspace_id
    return raw_title


def _workspace_manifest_current_scenario(row: workspace_index.WebspaceManifest) -> str | None:
    """
    Return the workspace-owned current scenario pointer.

    ``ui.current_scenario`` is a rendered/live selector and can survive room
    eviction or YStore reuse. For manifests that already have an explicit home
    scenario, absence of this overlay means "use home", not "trust whatever is
    left in the live YDoc". Legacy manifests without stored home_scenario keep
    the old live-pointer fallback.
    """
    try:
        if getattr(row, "has_current_scenario_overlay", False):
            return str(getattr(row, "current_scenario_overlay", "") or "").strip() or None
        if getattr(row, "home_scenario", None) is None:
            return _try_read_live_current_scenario(row.workspace_id)
    except Exception:
        return None
    return None


def _webspace_listing(*, validate: bool = True) -> List[Dict[str, Any]]:
    rows = workspace_index.list_workspaces()
    local_display = _local_node_display()
    scenario_existence: dict[tuple[str, str], bool | None] = {}

    def _catalog_scenario_exists(
        scenario_id: str | None,
        *,
        source_mode: str,
        webspace_id: str | None = None,
    ) -> bool | None:
        token = str(scenario_id or "").strip()
        if not token:
            return None
        # Home validation is repeated across many rows. Resolve each mutable
        # source scenario once per catalog projection. Current-scenario checks
        # remain Webspace-aware because immutable Trial selections can differ.
        if webspace_id:
            return _scenario_exists_for_source_mode(
                token,
                source_mode=source_mode,
                webspace_id=webspace_id,
            )
        key = (_scenario_loader_space(source_mode), token)
        if key not in scenario_existence:
            scenario_existence[key] = _scenario_exists_for_source_mode(
                token,
                source_mode=source_mode,
            )
        return scenario_existence[key]

    result: list[dict[str, Any]] = []
    for row in rows:
        payload = {
            "id": row.workspace_id,
            "title": row.title,
            "created_at": row.created_at,
            "kind": row.effective_kind,
            "home_scenario": row.effective_home_scenario,
            "home_scenario_ref": getattr(row, "home_scenario_ref_overlay", {}) or None,
            "source_mode": row.effective_source_mode,
            "node_id": _local_node_id(),
            "node_label": local_display.get("node_label"),
            "node_compact_label": local_display.get("node_compact_label"),
            "node_index": local_display.get("node_index"),
            "node_color": local_display.get("node_color"),
        }
        if not validate:
            payload.update(
                {
                    "stored_home_scenario_exists": None,
                    "home_scenario_exists": None,
                    "current_scenario_exists": None,
                    "degraded": False,
                    "validation_reason": None,
                    "recommended_action": None,
                }
            )
            result.append(payload)
            continue
        result.append(_with_webspace_validation(
            source_mode=row.effective_source_mode,
            stored_home_scenario=str(row.home_scenario).strip() if row.home_scenario else None,
            effective_home_scenario=row.effective_home_scenario,
            # A global catalog projection must not open a legacy YDoc for
            # every row. Explicit manifest overlays remain authoritative;
            # targeted operational reads retain the legacy live fallback.
            current_scenario=(
                str(getattr(row, "current_scenario_overlay", "") or "").strip()
                if getattr(row, "has_current_scenario_overlay", False)
                else None
            ),
            scenario_exists=_catalog_scenario_exists,
            payload=payload,
        ))
    return result


def _webspace_info_from_row(
    row: workspace_index.WebspaceManifest,
    *,
    local_display: Mapping[str, Any] | None = None,
    current_scenario: Any = _HOME_SCENARIO_REF_UNSET,
    validate: bool = True,
    preview_purpose: str | None = None,
) -> WebspaceInfo:
    resolved_display = dict(local_display) if isinstance(local_display, Mapping) else _local_node_display()
    if current_scenario is _HOME_SCENARIO_REF_UNSET:
        current_scenario = (
            _workspace_manifest_current_scenario(row) if validate else
            str(getattr(row, "current_scenario_overlay", "") or "").strip() or None
        )
    validation = _build_webspace_validation(
        source_mode=row.effective_source_mode,
        webspace_id=str(getattr(row, "workspace_id", "") or ""),
        stored_home_scenario=str(row.home_scenario).strip() if row.home_scenario else None,
        effective_home_scenario=row.effective_home_scenario,
        current_scenario=current_scenario,
    ) if validate else {}
    return WebspaceInfo(
        id=row.workspace_id,
        title=row.title,
        created_at=row.created_at,
        kind=row.effective_kind,
        home_scenario=row.effective_home_scenario,
        home_scenario_ref=getattr(row, "home_scenario_ref_overlay", {}) or None,
        source_mode=row.effective_source_mode,
        node_id=_local_node_id(),
        node_label=str(resolved_display.get("node_label") or _local_node_label()),
        node_compact_label=str(resolved_display.get("node_compact_label") or "") or None,
        node_index=resolved_display.get("node_index"),
        node_color=str(resolved_display.get("node_color") or "") or None,
        is_dev=row.is_dev,
        current_scenario=current_scenario,
        stored_home_scenario_exists=validation.get("stored_home_scenario_exists"),
        home_scenario_exists=validation.get("home_scenario_exists"),
        current_scenario_exists=validation.get("current_scenario_exists"),
        degraded=bool(validation.get("degraded")),
        validation_reason=str(validation.get("validation_reason") or "").strip() or None,
        recommended_action=str(validation.get("recommended_action") or "").strip() or None,
        preview_purpose=preview_purpose,
    )


def _describe_webspace_manifest_state_sync(
    target_webspace_id: str,
) -> tuple[workspace_index.WebspaceManifest, str | None, dict[str, Any]]:
    row = workspace_index.get_workspace(target_webspace_id) or workspace_index.ensure_workspace(target_webspace_id)
    current_scenario = _workspace_manifest_current_scenario(row)
    validation = _build_webspace_validation(
        source_mode=row.effective_source_mode,
        webspace_id=str(getattr(row, "workspace_id", "") or target_webspace_id),
        stored_home_scenario=str(row.home_scenario).strip() if row.home_scenario else None,
        effective_home_scenario=row.effective_home_scenario,
        current_scenario=current_scenario,
    )
    return row, current_scenario, validation


async def describe_webspace_operational_state(webspace_id: str) -> WebspaceOperationalState:
    """
    Return the combined manifest + live scenario state for a webspace.

    The helper intentionally keeps both the raw stored ``home_scenario`` and
    the effective fallback value so Phase 2 callers can preserve legacy reload
    behaviour while still exposing stable operational semantics to control
    surfaces.
    """
    target_webspace_id = str(webspace_id or "").strip() or default_webspace_id()
    row, current_scenario, validation = await asyncio.to_thread(
        _describe_webspace_manifest_state_sync,
        target_webspace_id,
    )
    if current_scenario is not None:
        return WebspaceOperationalState(
            webspace_id=target_webspace_id,
            title=row.title,
            kind=row.effective_kind,
            source_mode=row.effective_source_mode,
            is_dev=row.is_dev,
            stored_home_scenario=str(row.home_scenario).strip() if row.home_scenario else None,
            effective_home_scenario=row.effective_home_scenario,
            home_scenario_ref=getattr(row, "home_scenario_ref_overlay", {}) or None,
            current_scenario=current_scenario,
            stored_home_scenario_exists=validation.get("stored_home_scenario_exists"),
            home_scenario_exists=bool(validation.get("home_scenario_exists")),
            current_scenario_exists=validation.get("current_scenario_exists"),
            degraded=bool(validation.get("degraded")),
            validation_reason=str(validation.get("validation_reason") or "").strip() or None,
            recommended_action=str(validation.get("recommended_action") or "").strip() or None,
        )

    if row.home_scenario is None and current_scenario is None:
        try:
            async with _open_readonly_operational_ydoc(target_webspace_id) as ydoc:
                ui_map = ydoc.get_map("ui")
                raw_current = ui_map.get("current_scenario")
                if raw_current is not None:
                    current_scenario = _normalize_optional_token(raw_current)
        except Exception:
            current_scenario = None

    validation = await asyncio.to_thread(
        _build_webspace_validation,
        source_mode=row.effective_source_mode,
        stored_home_scenario=str(row.home_scenario).strip() if row.home_scenario else None,
        effective_home_scenario=row.effective_home_scenario,
        current_scenario=current_scenario,
    )
    return WebspaceOperationalState(
        webspace_id=target_webspace_id,
        title=str(getattr(row, "title", "") or target_webspace_id),
        kind=str(getattr(row, "effective_kind", "") or "workspace"),
        source_mode=str(getattr(row, "effective_source_mode", "") or "workspace"),
        is_dev=bool(getattr(row, "is_dev", False)),
        stored_home_scenario=(
            str(getattr(row, "home_scenario", "") or "").strip() or None
        ),
        effective_home_scenario=str(
            getattr(row, "effective_home_scenario", "") or "web_desktop"
        ),
        home_scenario_ref=getattr(row, "home_scenario_ref_overlay", {}) or None,
        current_scenario=current_scenario,
        stored_home_scenario_exists=validation.get("stored_home_scenario_exists"),
        home_scenario_exists=bool(validation.get("home_scenario_exists")),
        current_scenario_exists=validation.get("current_scenario_exists"),
        degraded=bool(validation.get("degraded")),
        validation_reason=str(validation.get("validation_reason") or "").strip() or None,
        recommended_action=str(validation.get("recommended_action") or "").strip() or None,
    )


def _read_webspace_switch_snapshot_sync(
    target_webspace_id: str,
) -> tuple[WebspaceOperationalState, Any]:
    """Read only state required to decide a navigation transaction.

    The full operational-state read validates home and current scenarios and is
    appropriate for diagnostics.  A switch validates its target separately;
    repeating three catalog/application lookups before accepting the command
    made every desktop launch pay a multi-second diagnostic tax.
    """

    row = workspace_index.get_workspace(target_webspace_id) or workspace_index.ensure_workspace(
        target_webspace_id
    )
    registry_readiness = None
    if _scenario_loader_space(row.effective_source_mode) != "dev":
        from adaos.services.application_registry_projection import ApplicationRegistryProjection
        from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

        try:
            ctx = get_ctx()
            registry_readiness = ApplicationRegistryProjection(
                Path(ctx.paths.state_dir())
            ).navigation.interactive_navigation_readiness(
                require_prepared=bool(getattr(ctx, "application_registry_profile_required", False)),
            )
        except NavigationProjectionUnavailable as exc:
            registry_readiness = "unavailable"
            _log.info("navigation registry preflight unavailable webspace=%s reason=%s",
                      target_webspace_id, exc.reason_code)
    state = WebspaceOperationalState(
        webspace_id=target_webspace_id,
        title=str(getattr(row, "title", "") or target_webspace_id),
        kind=str(getattr(row, "effective_kind", "") or "workspace"),
        source_mode=str(getattr(row, "effective_source_mode", "") or "workspace"),
        is_dev=bool(getattr(row, "is_dev", False)),
        stored_home_scenario=(
            str(getattr(row, "home_scenario", "") or "").strip() or None
        ),
        effective_home_scenario=str(
            getattr(row, "effective_home_scenario", "") or "web_desktop"
        ),
        home_scenario_ref=getattr(row, "home_scenario_ref_overlay", {}) or None,
        current_scenario=_workspace_manifest_current_scenario(row),
        stored_home_scenario_exists=None,
        home_scenario_exists=True,
        current_scenario_exists=None,
        degraded=False,
        validation_reason=None,
        recommended_action=None,
        application_registry_readiness=registry_readiness,
    )
    return state, row


def _describe_webspace_switch_state_sync(target_webspace_id: str) -> WebspaceOperationalState:
    return _read_webspace_switch_snapshot_sync(target_webspace_id)[0]


async def _read_webspace_switch_snapshot(webspace_id: str) -> tuple[WebspaceOperationalState, Any]:
    target = str(webspace_id or "").strip() or default_webspace_id()
    return await run_runtime_interactive(_read_webspace_switch_snapshot_sync, target)


async def _describe_webspace_switch_state(webspace_id: str) -> WebspaceOperationalState:
    target_webspace_id = str(webspace_id or "").strip() or default_webspace_id()
    return await run_runtime_interactive(
        _describe_webspace_switch_state_sync,
        target_webspace_id,
    )


async def describe_webspace_validation_state(webspace_id: str) -> dict[str, Any]:
    state = await describe_webspace_operational_state(webspace_id)
    return {
        "webspace_id": state.webspace_id,
        "source_mode": state.source_mode,
        "stored_home_scenario": state.stored_home_scenario,
        "home_scenario": state.effective_home_scenario,
        "current_scenario": state.current_scenario,
        "stored_home_scenario_exists": state.stored_home_scenario_exists,
        "home_scenario_exists": state.home_scenario_exists,
        "current_scenario_exists": state.current_scenario_exists,
        "degraded": state.degraded,
        "validation_reason": state.validation_reason,
        "recommended_action": state.recommended_action,
    }


def _workspace_overlay_observation(target_webspace_id: str, row: workspace_index.WebspaceManifest) -> dict[str, Any]:
    """Project one normalized native overlay; do not reparse it for each field."""
    # The native manifest's ui_overlay property already performs the complete
    # persisted legacy/canonical normalization and returns a fresh JSON tree.
    # Its individual derived properties repeat that entire decode (and
    # normalization), once or twice for each field. The aggregate consumer
    # needs one cut of the same normalized owner data, not those repeated
    # projections. Keep independent copies for the duplicate public fields.
    overlay = row.ui_overlay
    desktop = dict(overlay.get("desktop") or {})
    return {
        "webspace_id": target_webspace_id,
        "source": "workspace_manifest_overlay",
        "has_overlay": bool(overlay),
        "has_installed": "installed" in desktop,
        "has_pinned_widgets": "pinnedWidgets" in desktop,
        "has_topbar": "topbar" in desktop,
        "has_page_schema": "pageSchema" in desktop,
        "has_icon_order": "iconOrder" in desktop,
        "has_widget_order": "widgetOrder" in desktop,
        "desktop": desktop,
        "installed": deepcopy(desktop.get("installed", {
            "apps": [], "widgets": [], "removedApps": [], "removedWidgets": [],
        })),
        "pinned_widgets": _normalize_overlay_widget_entries(deepcopy(desktop.get("pinnedWidgets", []))),
        "topbar": deepcopy(desktop.get("topbar", [])),
        "page_schema": deepcopy(desktop.get("pageSchema", {})),
        "icon_order": list(desktop.get("iconOrder", [])),
        "widget_order": list(desktop.get("widgetOrder", [])),
    }


def describe_webspace_overlay_state(webspace_id: str) -> dict[str, Any]:
    target_webspace_id = str(webspace_id or "").strip() or default_webspace_id()
    row = workspace_index.get_workspace(target_webspace_id) or workspace_index.ensure_workspace(target_webspace_id)
    return _workspace_overlay_observation(target_webspace_id, row)


async def describe_webspace_projection_state(
    webspace_id: str,
    *,
    scenario_id: str | None = None,
) -> dict[str, Any]:
    """
    Return a lightweight snapshot of the projection lifecycle for a webspace.

    This is a read-only control-surface helper: it does not refresh or mutate
    the active registry, it only explains which scenario the current layer is
    targeting and whether that matches the active scenario layer in memory.
    """
    operational = await describe_webspace_operational_state(webspace_id)
    registry = get_ctx().projections
    return _RUNTIME.projections.describe(
        operational=operational,
        scenario_id=scenario_id,
        registry=registry,
    )


async def _resolve_reload_scenario_target(
    webspace_id: str,
    requested_scenario_id: str | None,
) -> tuple[WebspaceOperationalState, str, str]:
    """
    Resolve the scenario source for reload/reset.

    Ordering intentionally preserves Phase 1 / Phase 2 compatibility:

    1. explicit scenario override
    2. explicit stored manifest home_scenario
    3. current live scenario for legacy spaces without stored home
    4. default ``web_desktop``
    """
    return await _resolve_rebuild_scenario_target(
        webspace_id,
        requested_scenario_id,
        prefer_manifest_home_before_current=True,
    )


def _try_read_live_current_scenario(webspace_id: str) -> str | None:
    live_hit, raw_current = try_read_live_map_value(webspace_id, "ui", "current_scenario")
    if not live_hit:
        return None
    return _normalize_optional_token(raw_current)


def _materialization_scenario_from_environment(environment: Any) -> str | None:
    raw_environment = _coerce_dict(environment)
    raw_materialization = _coerce_dict(raw_environment.get("materialization"))
    return _normalize_optional_token(raw_materialization.get("scenario_id"))


def _materialization_scenario_from_rebuild_state(rebuild_state: Mapping[str, Any] | None) -> str | None:
    state = _coerce_dict(rebuild_state)
    materialization = _coerce_dict(state.get("materialization"))
    if materialization.get("ready") is not True or materialization.get("stale") is True:
        return None
    candidates = (
        materialization.get("current_scenario"),
        materialization.get("scenario_id"),
    )
    for candidate in candidates:
        token = _normalize_optional_token(candidate)
        if token:
            return token
    return None


def _open_readonly_operational_ydoc(webspace_id: str):
    """
    Open a read-only YDoc session for operational/status reads.

    Prefer the modern live-room-aware accessor, but degrade gracefully to the
    legacy helper or a bare async getter while tests and older wrappers still
    patch narrower call signatures during the migration.
    """
    try:
        return async_get_ydoc(
            webspace_id,
            read_only=True,
            prefer_live_room=True,
        )
    except TypeError:
        try:
            return async_get_ydoc(webspace_id)
        except TypeError:
            return async_read_ydoc(webspace_id)


async def _read_effective_materialization_scenario(webspace_id: str) -> str | None:
    try:
        live_hit, raw_environment = try_read_live_map_value(webspace_id, "runtime", "environment")
        if live_hit:
            return _materialization_scenario_from_environment(raw_environment)
    except Exception:
        pass

    try:
        async with _open_readonly_operational_ydoc(webspace_id) as ydoc:
            runtime_map = ydoc.get_map("runtime")
            return _materialization_scenario_from_environment(runtime_map.get("environment"))
    except Exception:
        return None


def _open_rebuild_ydoc_session(
    webspace_id: str,
    *,
    timings: dict[str, float] | None = None,
    publish_live_room: bool = True,
    prefer_live_room: bool | None = None,
):
    """
    Open a writable YDoc session for semantic rebuild.

    Production code prefers the live-room-aware async accessor with timing
    capture, but tests and older shims may still expose a narrower
    `async_get_ydoc(webspace_id)` contract.
    """
    use_live_room = bool(publish_live_room) if prefer_live_room is None else bool(prefer_live_room)
    try:
        return async_get_ydoc(
            webspace_id,
            prefer_live_room=use_live_room,
            publish_live_room=bool(publish_live_room),
            timings=timings,
            load_mark_roots=["ui", "data", "registry", "runtime"],
            governed=True,
            write_source="webspace_runtime.rebuild_async",
            write_owner="core:webspace_runtime",
            write_channel="core.webspace_runtime.async",
        )
    except TypeError:
        try:
            return async_get_ydoc(
                webspace_id,
                prefer_live_room=use_live_room,
                timings=timings,
            )
        except TypeError:
            return async_get_ydoc(webspace_id)


async def _sync_webspace_listing(
    webspace_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Publish the catalog only into rooms that already exist.

    SQLite plus its monotonic catalog version is authoritative. This
    compatibility projection must never open YDocs as a side effect.
    """
    listing, catalog_version = await asyncio.to_thread(
        lambda: (_webspace_listing(validate=False), workspace_index.workspace_catalog_version())
    )
    payload = {
        "schema": "adaos.workspace_catalog.v1",
        "version": catalog_version,
        "items": listing,
    }
    if webspace_ids is None:
        try:
            from adaos.services.yjs.gateway_ws import live_webspace_ids  # pylint: disable=import-outside-toplevel

            targets = live_webspace_ids(require_transport=True)
        except Exception:
            targets = []
    else:
        targets = sorted(
            {
                str(item or "").strip()
                for item in webspace_ids
                if str(item or "").strip()
            }
        )
    updated: list[str] = []
    skipped: list[str] = []
    for webspace_id in targets:
        # Every participant receives the whole document. The compatibility
        # projection may therefore describe only this desktop, never its
        # caller-dependent neighbors. Discovery is an authenticated API read.
        local_payload = {"schema": payload["schema"], "version": 1,
                         "items": [item for item in listing if item.get("id") == webspace_id]}
        def _mutator(doc: Any, txn: Any) -> None:
            data_map = doc.get_map("data")
            _set_map_value_if_changed(data_map, txn, "webspaces", local_payload)

        if mutate_live_room(
            webspace_id,
            _mutator,
            root_names=["data"],
            source="webspace_runtime.sync_listing",
            owner="core:webspace_runtime",
            channel="core.webspace_runtime.catalog",
        ):
            updated.append(webspace_id)
        else:
            skipped.append(webspace_id)
    return {
        "catalog_version": payload["version"],
        "targeted": targets,
        "updated": updated,
        "skipped_not_live": skipped,
    }


async def _sync_webspace_listing_target(webspace_id: str) -> dict[str, Any] | None:
    """Call the targeted catalog projection with legacy test/plugin fallback."""
    try:
        return await _sync_webspace_listing([webspace_id])
    except TypeError as exc:
        if "positional argument" not in str(exc) and "given" not in str(exc):
            raise
        return await _sync_webspace_listing()


def _schedule_webspace_listing_sync(
    *,
    reason: str,
    webspace_id: str | None = None,
) -> dict[str, Any]:
    task_key = "listing"
    current = _RUNTIME.tasks.active_task(_RUNTIME.tasks.WEBSPACE_LISTING, task_key)
    if current is not None:
        return {
            "scheduled": True,
            "coalesced": True,
            "reason": reason,
            "task": current.get_name(),
        }

    async def _runner() -> None:
        started = time.perf_counter()
        try:
            if webspace_id:
                await _sync_webspace_listing_target(webspace_id)
            else:
                await _sync_webspace_listing()
            _log.info(
                "post-ready webspace listing sync completed reason=%s duration_ms=%.3f",
                reason,
                _elapsed_ms(started),
            )
        except Exception:
            _log.warning("post-ready webspace listing sync failed reason=%s", reason, exc_info=True)
        finally:
            _RUNTIME.tasks.pop_task(
                _RUNTIME.tasks.WEBSPACE_LISTING,
                task_key,
                expected=task,
            )

    task = asyncio.create_task(
        _runner(),
        name=f"webspace-listing-sync:{str(reason or 'background')[:40]}",
    )
    _RUNTIME.tasks.put_task(_RUNTIME.tasks.WEBSPACE_LISTING, task_key, task)
    return {
        "scheduled": True,
        "coalesced": False,
        "reason": reason,
        "task": task.get_name(),
    }


def _live_room_refresh_stats(webspace_id: str) -> Dict[str, Any]:
    key = str(webspace_id or "").strip()
    stats = _RUNTIME.tasks.get_record(_RUNTIME.tasks.LIVE_ROOM_REFRESH_STATS, key)
    if stats is None:
        stats = {
            "requested_total": 0,
            "scheduled_total": 0,
            "coalesced_total": 0,
            "completed_total": 0,
            "failed_total": 0,
            "last_reason": "",
            "last_requested_at": 0.0,
            "last_completed_at": 0.0,
        }
        _RUNTIME.tasks.put_record(_RUNTIME.tasks.LIVE_ROOM_REFRESH_STATS, key, stats)
    return stats


def _schedule_live_room_refresh(
    *,
    webspace_id: str,
    reason: str,
    persist_repair: bool | None = None,
    force_full_state_update: bool = False,
    materialized_payload: Mapping[str, Any] | None = None,
    materialization_identity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return _RUNTIME.scheduling.schedule_live_room_refresh(
        _task_scheduling_operations(),
        webspace_id=webspace_id,
        reason=reason,
        persist_repair=persist_repair,
        force_full_state_update=force_full_state_update,
        materialized_payload=materialized_payload,
        materialization_identity=materialization_identity,
    )


def _schedule_builder_ystore_snapshot_backup(
    webspace_id: str,
    *,
    reason: str,
) -> dict[str, Any]:
    key = str(webspace_id or "").strip() or default_webspace_id()
    reason_token = str(reason or "").strip() or "builder_revision_snapshot_backup"
    current = _RUNTIME.tasks.active_task(_RUNTIME.tasks.BUILDER_YSTORE_BACKUP, key)
    if current is not None:
        return {
            "scheduled": True,
            "coalesced": True,
            "reason": reason_token,
            "task": current.get_name(),
        }
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return {
            "scheduled": False,
            "coalesced": False,
            "reason": reason_token,
            "error": "no_running_loop",
        }

    async def _runner() -> None:
        try:
            await asyncio.sleep(0.05)
            store = get_ystore_for_webspace(key)
            await store.backup_to_disk(
                compact_runtime=True,
                backup_kind=reason_token,
            )
        except Exception:
            _log.warning(
                "builder YStore snapshot background backup failed webspace=%s reason=%s",
                key,
                reason_token,
                exc_info=True,
            )

    task = loop.create_task(_runner(), name=f"builder-ystore-backup:{key}"[:120])
    _RUNTIME.tasks.put_task(_RUNTIME.tasks.BUILDER_YSTORE_BACKUP, key, task)

    def _done(done: asyncio.Task[Any]) -> None:
        _RUNTIME.tasks.pop_task(
            _RUNTIME.tasks.BUILDER_YSTORE_BACKUP,
            key,
            expected=done,
        )
        try:
            done.result()
        except asyncio.CancelledError:
            return
        except Exception:
            _log.warning(
                "builder YStore snapshot background backup task failed webspace=%s reason=%s",
                key,
                reason_token,
                exc_info=True,
            )

    task.add_done_callback(_done)
    return {
        "scheduled": True,
        "coalesced": False,
        "reason": reason_token,
        "task": task.get_name(),
    }


def _workflow_sync_stats(webspace_id: str) -> Dict[str, Any]:
    key = str(webspace_id or "").strip()
    stats = _RUNTIME.tasks.get_record(_RUNTIME.tasks.WORKFLOW_SYNC_STATS, key)
    if stats is None:
        stats = {
            "requested_total": 0,
            "scheduled_total": 0,
            "coalesced_total": 0,
            "completed_total": 0,
            "failed_total": 0,
            "last_reason": "",
            "last_scenario_id": "",
            "last_requested_at": 0.0,
            "last_completed_at": 0.0,
        }
        _RUNTIME.tasks.put_record(_RUNTIME.tasks.WORKFLOW_SYNC_STATS, key, stats)
    return stats


def _schedule_workflow_sync(
    ctx: AgentContext,
    *,
    webspace_id: str,
    scenario_id: str,
    reason: str,
) -> dict[str, Any]:
    return _RUNTIME.scheduling.schedule_workflow_sync(
        _task_scheduling_operations(),
        ctx,
        webspace_id=webspace_id,
        scenario_id=scenario_id,
        reason=reason,
    )


class WebspaceService:
    """
    Helper for managing webspaces (workspaces) from core services and SDK.

    This service centralises CRUD logic that was previously spread across
    event handlers so that higher-level callers do not need to touch YDoc
    or SQLite details directly.
    """

    def __init__(self, ctx: Optional[AgentContext] = None) -> None:
        self.ctx: AgentContext = ctx or get_ctx()

    def _require_system_access(self, desktop_id: str | None, *, capability: str | None = None) -> None:
        # Trusted Core background work has no caller. External invocations
        # retain their verified context even when an Application calls the
        # service directly instead of using the desktop SDK wrappers.
        from adaos.services.policy.caller import current_caller
        from adaos.services.personalization_runtime import personalization_access_service
        from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
        actor = current_caller()
        if actor is not None:
            DesktopAccessService(personalization_access_service(self.ctx)).require(
                DesktopPrincipal(actor, actor.id if actor.kind == "session" else None), desktop_id,
                administer=capability is None, capability=capability)

    def list_ids(self, *, mode: str = "mixed") -> List[str]:
        rows = workspace_index.list_workspaces()
        ids: List[str] = []
        for row in rows:
            kind = row.effective_kind
            if mode == "workspace" and kind != "workspace":
                continue
            if mode == "dev" and kind != "dev":
                continue
            token = str(row.workspace_id or "").strip()
            if token:
                ids.append(token)
        return ids

    def get(self, webspace_id: str) -> WebspaceInfo | None:
        """Read one existing Webspace with the same validation as inventory.

        Targeted runtime admission must not enumerate or repair unrelated
        Webspaces, nor create a catalog row for a missing identifier.
        """
        row = workspace_index.get_workspace(webspace_id)
        return _webspace_info_from_row(row, local_display=_local_node_display()) if row is not None else None

    def list(self, *, mode: str = "mixed", validate: bool = True) -> List[WebspaceInfo]:
        """
        List known webspaces.

        Inventory callers use ``validate=False`` to read durable metadata
        without opening legacy YDocs or verifying every Application package.
        Targeted admission and operational reads retain source validation.

        mode:
          - \"workspace\" — only non-dev webspaces,
          - \"dev\"       — only dev webspaces,
          - \"mixed\"     — all (default).
        """
        rows = workspace_index.list_workspaces() if validate else workspace_index.observe_catalog_manifests()
        infos: List[WebspaceInfo] = []
        local_display = _local_node_display()
        for row in rows:
            kind = row.effective_kind
            if mode == "workspace" and kind != "workspace":
                continue
            if mode == "dev" and kind != "dev":
                continue
            infos.append(_webspace_info_from_row(row, local_display=local_display, validate=validate))
        return infos

    def observe_desktop_catalog(
        self, *, workspace_ids: tuple[str, ...] | None = None, include_owner_version: bool = False,
    ) -> tuple[List[WebspaceInfo], int | None]:
        """Read the existing discoverable inventory without effects."""
        observed = workspace_index.observe_catalog(workspace_ids, discoverable=True,
                                                    owner_version=include_owner_version)
        local_display = _local_node_display()
        return ([_webspace_info_from_row(
                    row, local_display=local_display, validate=False,
                    preview_purpose=observed.preview_purposes.get(row.workspace_id),
                 )
                 for row in observed.manifests], observed.owner_version)

    async def _sync_listing(self, webspace_id: str | None = None) -> None:
        if webspace_id:
            await _sync_webspace_listing_target(webspace_id)
        else:
            await _sync_webspace_listing()

    async def create(
        self,
        requested_id: Optional[str],
        title: Optional[str],
        *,
        scenario_id: str = "web_desktop",
        scenario_ref: Any = None,
        dev: bool = False,
    ) -> WebspaceInfo:
        self._require_system_access(None)
        preview_relation = None
        if not dev and _slugify_webspace_id(requested_id).endswith("-dev"):
            raise ValueError("Webspace names ending in -dev are reserved for Builder Preview")
        if dev:
            from adaos.services.workspaces.relations import WebspaceRelationshipRegistry, preview_webspace_id

            preview_relation = WebspaceRelationshipRegistry(self.ctx.sql).require_preview_target(requested_id)
            if preview_webspace_id(preview_relation.source_webspace_id) != requested_id:
                raise ValueError("Builder Preview must use the paired Webspace name")
        webspace_id = _allocate_webspace_id(requested_id)
        if dev and webspace_id != requested_id:
            raise ValueError("Paired DEV webspace already exists; reuse it instead of allocating another")
        _log.info("creating webspace %s (requested=%s dev=%s)", webspace_id, requested_id, dev)
        kind = "dev" if dev else "workspace"
        source_mode = "dev" if dev else "workspace"
        if preview_relation and workspace_index.is_workspace_deleted(webspace_id):
            await self._reopen_builder_preview(webspace_id, (preview_relation.relation_id, preview_relation.generation))
        else:
            workspace_index.ensure_workspace(webspace_id)
        display_name = _display_name_for_kind(title, webspace_id=webspace_id, kind=kind)
        row = workspace_index.set_workspace_manifest(
            webspace_id,
            display_name=display_name,
            kind=kind,
            home_scenario=str(scenario_id or "").strip() or "web_desktop",
            source_mode=source_mode,
        )
        if isinstance(scenario_ref, Mapping):
            row = workspace_index.set_workspace_home_scenario_ref_overlay(webspace_id, dict(scenario_ref))
        await _seed_webspace_from_scenario(webspace_id, scenario_id, dev=dev)
        await rebuild_webspace_from_sources(
            webspace_id,
            action="create",
            scenario_id=str(scenario_id or "").strip() or "web_desktop",
            scenario_resolution="explicit",
            source_of_truth="webspace_create",
        )
        await self._sync_listing(webspace_id)
        return _webspace_info_from_row(row)

    async def _reopen_builder_preview(self, webspace_id: str, relation_identity: tuple[str, int]) -> None:
        """Clear the retired Preview before reusing its reserved public name."""
        from adaos.services.mutation_lock import mutation_lock
        from adaos.services.yjs.gateway import reset_live_webspace_room
        from adaos.services.yjs.store import reset_ystore_for_webspace_async

        loop = asyncio.get_running_loop()

        async def clear_retired_room():
            await reset_live_webspace_room(webspace_id, close_reason="builder_preview_reopened",
                                           persist_ystore_snapshot=False, prewarm_after_reset=False)
            await reset_ystore_for_webspace_async(webspace_id)

        def reopen():
            path = workspace_index.ystore_path_for_webspace(webspace_id)
            with mutation_lock(Path(str(path) + ".preview-reopen.lock"), timeout_s=15):
                if workspace_index.is_workspace_deleted(webspace_id):
                    asyncio.run_coroutine_threadsafe(clear_retired_room(), loop).result()
                    with workspace_index.workspace_lifecycle_lock(webspace_id):
                        workspace_index.ensure_workspace(webspace_id, _preview_reopen=relation_identity)

        await asyncio.to_thread(reopen)

    async def rename(self, webspace_id: str, title: str) -> Optional[WebspaceInfo]:
        self._require_system_access(webspace_id, capability="desktop.rename")
        webspace_id = (webspace_id or "").strip()
        title = (title or "").strip()
        if not webspace_id or not title:
            return None
        row = workspace_index.get_workspace(webspace_id)
        if not row:
            _log.warning("cannot rename missing webspace %s", webspace_id)
            return None
        display_name = _display_name_for_kind(title, webspace_id=webspace_id, kind=row.effective_kind)
        row = workspace_index.set_workspace_manifest(
            webspace_id,
            display_name=display_name,
            kind=row.effective_kind,
            source_mode=row.effective_source_mode,
        )
        await self._sync_listing(webspace_id)
        return _webspace_info_from_row(row)

    async def update_metadata(
        self,
        webspace_id: str,
        *,
        title: str | None = None,
        home_scenario: str | None = None,
        home_scenario_ref: Any = _HOME_SCENARIO_REF_UNSET,
    ) -> Optional[WebspaceInfo]:
        self._require_system_access(webspace_id, capability="desktop.rename"
                                    if not home_scenario and home_scenario_ref is _HOME_SCENARIO_REF_UNSET else None)
        webspace_id = str(webspace_id or "").strip()
        if not webspace_id:
            return None
        row = workspace_index.get_workspace(webspace_id)
        if not row:
            _log.warning("cannot update missing webspace %s", webspace_id)
            return None

        manifest_kwargs: Dict[str, Any] = {}
        next_title = str(title or "").strip()
        if next_title:
            manifest_kwargs["display_name"] = _display_name_for_kind(
                next_title,
                webspace_id=webspace_id,
                kind=row.effective_kind,
            )

        next_home_scenario = str(home_scenario or "").strip()
        if next_home_scenario:
            manifest_kwargs["home_scenario"] = next_home_scenario

        if not manifest_kwargs and home_scenario_ref is _HOME_SCENARIO_REF_UNSET:
            return _webspace_info_from_row(row)

        updated = row if not manifest_kwargs else workspace_index.set_workspace_manifest(webspace_id, **manifest_kwargs)
        if home_scenario_ref is not _HOME_SCENARIO_REF_UNSET:
            updated = workspace_index.set_workspace_home_scenario_ref_overlay(webspace_id, home_scenario_ref)
        await self._sync_listing(webspace_id)
        return _webspace_info_from_row(updated)

    async def set_home_scenario(
        self,
        webspace_id: str,
        scenario_id: str,
        *,
        home_scenario_ref: Any = _HOME_SCENARIO_REF_UNSET,
    ) -> Optional[WebspaceInfo]:
        self._require_system_access(webspace_id)
        webspace_id = (webspace_id or "").strip()
        scenario_id = (scenario_id or "").strip()
        if not webspace_id or not scenario_id:
            return None
        row = workspace_index.get_workspace(webspace_id)
        if not row:
            _log.warning("cannot set home_scenario for missing webspace %s", webspace_id)
            return None
        row = workspace_index.set_workspace_manifest(webspace_id, home_scenario=scenario_id)
        if home_scenario_ref is not _HOME_SCENARIO_REF_UNSET:
            row = workspace_index.set_workspace_home_scenario_ref_overlay(webspace_id, home_scenario_ref)
        await self._sync_listing(webspace_id)
        return _webspace_info_from_row(row)

    async def ensure_dev_for_scenario(
        self,
        scenario_id: str,
        *,
        requested_id: Optional[str] = None,
        title: Optional[str] = None,
    ) -> tuple[WebspaceInfo, bool]:
        scenario_id = str(scenario_id or "").strip()
        requested_id = str(requested_id or "").strip() or None
        title = str(title or "").strip() or None
        if not scenario_id:
            raise ValueError("scenario_id is required")

        from adaos.services.workspaces.relations import WebspaceRelationshipRegistry

        if requested_id is None:
            raise ValueError("Select a Builder preview first; scenario IDs do not allocate DEV webspaces")
        WebspaceRelationshipRegistry(self.ctx.sql).require_preview_target(requested_id)

        existing: Optional[workspace_index.WebspaceManifest] = None
        if requested_id:
            row = workspace_index.get_workspace(requested_id)
            if row and not row.is_dev:
                raise ValueError("requested webspace is not a dev webspace")
            existing = row
        created = False
        if existing is None:
            info = await self.create(
                requested_id,
                title or scenario_id,
                scenario_id=scenario_id,
                dev=True,
            )
            created = True
        else:
            info = _webspace_info_from_row(existing)

        return info, created

    async def delete(self, webspace_id: str) -> bool:
        self._require_system_access(webspace_id)
        webspace_id = (webspace_id or "").strip()
        if not webspace_id or webspace_id == default_webspace_id():
            return False
        _log.info("deleting webspace %s via WebspaceService", webspace_id)
        try:
            await asyncio.to_thread(workspace_index.delete_workspace, webspace_id)
        except Exception as exc:
            _log.warning("failed to delete webspace %s: %s", webspace_id, exc)
            return False
        try:
            from adaos.services.applications.runtime_placement import reconcile_deleted_workspace_placements

            placement_cleanup = await asyncio.to_thread(
                reconcile_deleted_workspace_placements, self.ctx, webspace_id, apply=True,
            )
            if not placement_cleanup.get("complete"):
                _log.warning(
                    "deleted webspace placements require reconciliation webspace=%s observations=%s",
                    webspace_id, placement_cleanup.get("placements"),
                )
        except Exception:
            # The Workspace tombstone is already committed. Do not report
            # an undeletion or retire a global edition to hide cleanup debt.
            _log.warning("deleted webspace placement cleanup unavailable webspace=%s", webspace_id, exc_info=True)
        try:
            from adaos.services.yjs.gateway import reset_live_webspace_room  # pylint: disable=import-outside-toplevel
            from adaos.services.yjs.store import reset_ystore_for_webspace_async  # pylint: disable=import-outside-toplevel
 
            try:
                from adaos.services.yjs.gateway_ws import _publish_runtime_event
                _publish_runtime_event("desktop.deleted", {"webspace_id": webspace_id}, source="webspace_runtime")
                await reset_live_webspace_room(webspace_id, close_reason="desktop_deleted",
                                              persist_ystore_snapshot=False, prewarm_after_reset=False)
            except Exception:
                pass
            try:
                await reset_ystore_for_webspace_async(webspace_id)
            except Exception:
                pass
        except Exception:
            _log.warning("failed to reset ystore for webspace=%s", webspace_id, exc_info=True)
        await self._sync_listing(webspace_id)
        return True

    async def refresh(self) -> None:
        self._require_system_access(None)
        try:
            workspace_index.normalize_workspaces()
        except Exception:
            _log.debug("failed to normalize webspace manifests before refresh", exc_info=True)
        await self._sync_listing()


async def _seed_webspace_from_scenario(webspace_id: str, scenario_id: str, *, dev: Optional[bool] = None) -> None:
    """
    Seed a webspace YDoc from the given scenario package using the standard
    ScenarioManager.sync_to_yjs* projection path, falling back to static
    seeds inside ensure_webspace_seeded_from_scenario when needed.
    """
    await _seed_webspace_from_scenario_with_options(
        webspace_id,
        scenario_id,
        dev=dev,
    )


def _resolve_webspace_source_mode(webspace_id: str, *, dev: Optional[bool] = None) -> str:
    source_mode = "workspace"
    if dev is None:
        try:
            row = workspace_index.get_workspace(webspace_id)
            if row:
                dev = row.is_dev
                source_mode = row.effective_source_mode
            else:
                dev = False
        except Exception:
            dev = False
    elif dev:
        source_mode = "dev"
    return source_mode


def _build_scenario_manager():
    from adaos.adapters.db import SqliteScenarioRegistry  # pylint: disable=import-outside-toplevel
    from adaos.services.scenario.manager import ScenarioManager  # pylint: disable=import-outside-toplevel

    ctx = get_ctx()
    reg = SqliteScenarioRegistry(ctx.sql)
    return ScenarioManager(
        repo=ctx.scenarios_repo,
        registry=reg,
        git=ctx.git,
        paths=ctx.paths,
        bus=ctx.bus,
        caps=ctx.caps,
    )


async def _project_webspace_from_scenario(
    webspace_id: str,
    scenario_id: str,
    *,
    dev: Optional[bool] = None,
    emit_event: bool = True,
) -> None:
    source_mode = _resolve_webspace_source_mode(webspace_id, dev=dev)
    _log.debug(
        "projecting webspace=%s scenario=%s source_mode=%s emit_event=%s",
        webspace_id,
        scenario_id,
        source_mode,
        emit_event,
    )
    timeout_s = _project_scenario_timeout_s()
    result = await _RUNTIME.projections.project(
        operation=lambda: _build_scenario_manager().sync_to_yjs_async(
            scenario_id or "web_desktop",
            webspace_id,
            space=source_mode,
            emit_event=emit_event,
        ),
        timeout_s=timeout_s,
    )
    if result["status"] == "timed_out":
        _log.warning(
            "timed out projecting webspace=%s from scenario=%s timeout_s=%s",
            webspace_id,
            scenario_id,
            _project_scenario_timeout_s(),
        )
    elif result["status"] == "failed":
        _log.warning(
            "failed to project webspace=%s from scenario=%s: %s",
            webspace_id,
            scenario_id,
            result.get("error"),
        )


async def _seed_webspace_from_scenario_with_options(
    webspace_id: str,
    scenario_id: str,
    *,
    dev: Optional[bool] = None,
) -> None:
    ystore = get_ystore_for_webspace(webspace_id)
    source_mode = _resolve_webspace_source_mode(webspace_id, dev=dev)
    _log.debug("seeding webspace=%s scenario=%s dev=%s", webspace_id, scenario_id, dev)
    try:
        await ensure_webspace_seeded_from_scenario(
            ystore,
            webspace_id=webspace_id,
            default_scenario_id=scenario_id or "web_desktop",
            space=source_mode,
            prefer_default_scenario=True,
        )
    except Exception:
        _log.warning("failed to seed webspace=%s from scenario=%s", webspace_id, scenario_id, exc_info=True)


# --- event subscriptions (core-level) -----------------------------------


@subscribe("scenarios.synced")
async def _on_scenarios_synced(evt: Dict[str, Any]) -> None:
    await _RUNTIME.events.scenarios_synced(evt, _event_operations())


@subscribe("skills.activated")
async def _on_skill_activated(evt: Dict[str, Any]) -> None:
    _RUNTIME.events.skill_changed(
        evt,
        _event_operations(),
        action="skill_activation_sync",
        topic="skills.activated",
        allow_defer=True,
    )


@subscribe("skills.updated")
async def _on_skill_updated(evt: Dict[str, Any]) -> None:
    _RUNTIME.events.skill_changed(
        evt,
        _event_operations(),
        action="skill_update_sync",
        topic="skills.updated",
        allow_defer=True,
    )


@subscribe("skills.rolledback")
async def _on_skill_rolled_back(evt: Dict[str, Any]) -> None:
    _RUNTIME.events.skill_changed(
        evt,
        _event_operations(),
        action="skill_rollback_sync",
        topic="skills.rolledback",
        allow_defer=False,
    )


@subscribe("skill.uninstalled")
async def _on_skill_uninstalled(evt: Dict[str, Any]) -> None:
    _RUNTIME.events.skill_changed(
        evt,
        _event_operations(),
        action="skill_uninstall_sync",
        topic="skill.uninstalled",
        allow_defer=False,
    )


async def _recover_webspaces_after_scenario_removed(
    scenario_id: str,
    event: Mapping[str, Any],
) -> dict[str, Any]:
    """Move every affected Webspace to a valid scenario after source removal."""

    removed_id = str(scenario_id or "").strip()
    if not removed_id:
        return {"ok": False, "error": "scenario_id_required", "recovered": []}
    try:
        rows = await asyncio.to_thread(workspace_index.list_workspaces)
    except Exception:
        rows = []
    recovered: list[dict[str, Any]] = []
    recovered_webspaces: set[str] = set()
    for row in rows:
        webspace_id = str(getattr(row, "workspace_id", "") or "").strip()
        if not webspace_id:
            continue
        state = await describe_webspace_operational_state(webspace_id)
        current_id = str(state.current_scenario or "").strip()
        home_id = str(state.effective_home_scenario or "").strip()
        if removed_id not in {current_id, home_id}:
            continue
        loader_space = _scenario_loader_space(state.source_mode)
        candidates = [
            candidate
            for candidate in (current_id, home_id, "web_desktop")
            if candidate and candidate != removed_id
        ]
        fallback_id = next(
            (
                candidate
                for candidate in dict.fromkeys(candidates)
                if _scenario_exists_for_switch(candidate, space=loader_space)
            ),
            "web_desktop",
        )
        home_replaced = home_id == removed_id
        if home_replaced:
            await asyncio.to_thread(
                workspace_index.set_workspace_manifest,
                webspace_id,
                home_scenario=fallback_id,
            )
        switch_result = await switch_webspace_scenario(
            webspace_id,
            fallback_id,
            set_home=False,
            wait_for_rebuild=True,
            request_source="scenario.removed",
        )
        recovered_webspaces.add(webspace_id)
        recovered.append(
            {
                "webspace_id": webspace_id,
                "removed_scenario_id": removed_id,
                "fallback_scenario_id": fallback_id,
                "home_replaced": home_replaced,
                "accepted": bool(switch_result.get("accepted")),
                "error": switch_result.get("error"),
            }
        )

    refresh_webspace = str(event.get("webspace_id") or default_webspace_id()).strip()
    if refresh_webspace and refresh_webspace not in recovered_webspaces:
        await rebuild_webspace_from_sources(
            refresh_webspace,
            action="scenario_uninstall_sync",
            source_of_truth="scenario_projection",
        )
    return {
        "ok": all(bool(item.get("accepted")) for item in recovered),
        "removed_scenario_id": removed_id,
        "recovered": recovered,
        "catalog_refresh_webspace_id": (
            refresh_webspace if refresh_webspace not in recovered_webspaces else None
        ),
    }


@subscribe("scenario.removed")
async def _on_scenario_removed(evt: Dict[str, Any]) -> None:
    await _RUNTIME.events.scenario_removed(evt, _event_operations())


def _member_snapshot_rebuild_targets() -> list[str]:
    try:
        rows = [row for row in workspace_index.list_workspaces() if not bool(getattr(row, "is_dev", False))]
    except Exception:
        rows = []
    return [
        str(getattr(row, "workspace_id", "") or "").strip()
        for row in rows
        if str(getattr(row, "workspace_id", "") or "").strip()
    ] or [default_webspace_id()]


def _member_desktop_catalog_expected_ids(node_id: str, snapshot: Mapping[str, Any]) -> dict[str, set[str]]:
    catalog = snapshot.get("desktop_catalog") if isinstance(snapshot.get("desktop_catalog"), Mapping) else {}
    expected: dict[str, set[str]] = {"apps": set(), "widgets": set()}
    for kind in ("apps", "widgets"):
        items = catalog.get(kind) if isinstance(catalog.get(kind), list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            if _catalog_entry_is_foreign_relay(item, node_id=node_id):
                continue
            entry = _scope_remote_catalog_entry_id(_clone_json_like(item), node_id=node_id)
            entry_id = str(entry.get("id") or "").strip()
            if entry_id:
                expected[kind].add(entry_id)
    return expected


def _catalog_ids_from_snapshot(catalog: Any, kind: str) -> set[str]:
    if not isinstance(catalog, Mapping):
        return set()
    items = catalog.get(kind) if isinstance(catalog.get(kind), list) else []
    return {str(item.get("id") or "").strip() for item in items if isinstance(item, Mapping) and str(item.get("id") or "").strip()}


def _member_catalog_projection_missing_from_catalog(catalog: Any, expected: Mapping[str, set[str]]) -> bool:
    if catalog is _YDOC_PATH_MISSING:
        return True
    current_apps = _catalog_ids_from_snapshot(catalog, "apps")
    current_widgets = _catalog_ids_from_snapshot(catalog, "widgets")
    return bool((set(expected.get("apps") or set()) - current_apps) or (set(expected.get("widgets") or set()) - current_widgets))


async def _read_persisted_catalog_for_member_projection_check(webspace_id: str) -> Any:
    try:
        async with async_read_ydoc(webspace_id, prefer_live_room=False) as ydoc:
            return _read_current_ydoc_path_value(ydoc, "data/catalog")
    except TypeError:
        try:
            async with async_read_ydoc(webspace_id) as ydoc:
                return _read_current_ydoc_path_value(ydoc, "data/catalog")
        except Exception:
            return _YDOC_PATH_MISSING
    except Exception:
        return _YDOC_PATH_MISSING


async def _refresh_live_room_for_member_catalog_projection(webspace_id: str, *, node_id: str) -> bool:
    try:
        from adaos.services.yjs.gateway import reconcile_live_webspace_effective_branches  # pylint: disable=import-outside-toplevel

        result = await reconcile_live_webspace_effective_branches(
            webspace_id,
            reason=f"member_snapshot_refreshed_catalog_present:{node_id}",
        )
        return bool(result.get("ok") is not False)
    except Exception:
        _log.debug(
            "failed to refresh live Yjs room for member catalog projection webspace=%s node_id=%s",
            webspace_id,
            node_id,
            exc_info=True,
        )
        return False


async def _member_catalog_projection_missing(*, webspace_id: str, node_id: str) -> bool:
    try:
        from adaos.services.registry.subnet_directory import get_directory

        node = get_directory().get_node(node_id) or {}
    except Exception:
        return False
    runtime_projection = node.get("runtime_projection") if isinstance(node.get("runtime_projection"), Mapping) else {}
    snapshot = runtime_projection.get("snapshot") if isinstance(runtime_projection.get("snapshot"), Mapping) else {}
    expected = _member_desktop_catalog_expected_ids(node_id, snapshot)
    if not expected["apps"] and not expected["widgets"]:
        return False

    catalog: Any = _YDOC_PATH_MISSING
    live_ydoc = _resolve_live_room_ydoc(webspace_id)
    if live_ydoc is not None:
        catalog = _read_current_ydoc_path_value(live_ydoc, "data/catalog")
        if not _member_catalog_projection_missing_from_catalog(catalog, expected):
            return False
        persisted_catalog = await _read_persisted_catalog_for_member_projection_check(webspace_id)
        if not _member_catalog_projection_missing_from_catalog(persisted_catalog, expected):
            if await _refresh_live_room_for_member_catalog_projection(webspace_id, node_id=node_id):
                return False
            return True
        return True

    catalog = await _read_persisted_catalog_for_member_projection_check(webspace_id)
    return _member_catalog_projection_missing_from_catalog(catalog, expected)


def _member_entity_event_node_id(payload: Mapping[str, Any] | None) -> str:
    data = payload if isinstance(payload, Mapping) else {}
    scope = data.get("scope") if isinstance(data.get("scope"), Mapping) else {}
    entity_ref = str(data.get("entity_ref") or "").strip()
    entity_kind = str(data.get("entity_kind") or "").strip().lower()
    link_kind = str(scope.get("link_kind") or "").strip().lower()
    if link_kind and link_kind != "member":
        return ""
    if entity_kind and entity_kind != "device.member":
        return ""
    if entity_ref and not entity_ref.startswith("device:member:"):
        return ""
    node_id = (
        str(scope.get("device_id") or "").strip()
        or str(scope.get("node_id") or "").strip()
    )
    if not node_id and entity_ref.startswith("device:member:"):
        node_id = entity_ref.removeprefix("device:member:").strip()
    return node_id


async def _schedule_member_snapshot_rebuild_from_event(
    evt: Any,
    *,
    only_when_catalog_missing: bool = False,
    force_rebuild: bool = False,
) -> None:
    payload = _payload(evt)
    node_id = str(payload.get("node_id") or "").strip() or "member"
    reason = _member_snapshot_rebuild_reason(evt, payload)
    now = time.monotonic()
    interval_s = _member_snapshot_rebuild_min_interval_s()
    targets = _member_snapshot_rebuild_targets()
    if only_when_catalog_missing:
        targets = [webspace_id for webspace_id in targets
                   if await _member_catalog_projection_missing(webspace_id=webspace_id, node_id=node_id)]
    if targets:
        _RUNTIME.cache.clear_member_skill_declarations()
    for webspace_id in targets:
        key = f"{node_id}\0{webspace_id}"
        stats = _member_snapshot_rebuild_stats(key)
        request_id = _member_snapshot_rebuild_request_id(webspace_id=webspace_id, node_id=node_id)
        stats["requested_total"] = int(stats.get("requested_total") or 0) + 1
        stats["last_reason"] = reason
        stats["last_requested_at"] = time.time()
        stats["last_request_id"] = request_id
        if force_rebuild:
            _RUNTIME.tasks.pop_record(
                _RUNTIME.tasks.MEMBER_SNAPSHOT_MATERIAL_FINGERPRINT,
                key,
            )
        material_fingerprint = _member_snapshot_desktop_material_fingerprint(node_id)
        if material_fingerprint:
            previous_fingerprint = _RUNTIME.tasks.get_record(
                _RUNTIME.tasks.MEMBER_SNAPSHOT_MATERIAL_FINGERPRINT,
                key,
            )
            if previous_fingerprint == material_fingerprint and not force_rebuild:
                stats["skipped_unchanged_total"] = int(stats.get("skipped_unchanged_total") or 0) + 1
                stats["last_skipped_unchanged_at"] = time.time()
                stats["last_material_fingerprint"] = material_fingerprint
                _log.debug(
                    "skipped unchanged member snapshot rebuild webspace=%s node_id=%s reason=%s fingerprint=%s",
                    webspace_id,
                    node_id,
                    reason,
                    material_fingerprint[:12],
                )
                continue
            _RUNTIME.tasks.put_record(
                _RUNTIME.tasks.MEMBER_SNAPSHOT_MATERIAL_FINGERPRINT,
                key,
                material_fingerprint,
            )
            stats["last_material_fingerprint"] = material_fingerprint
        existing = _RUNTIME.tasks.active_task(_RUNTIME.tasks.MEMBER_SNAPSHOT, key)
        if existing is not None:
            _mark_member_snapshot_rebuild_dirty(task_key=key, reason=reason, mode="task_running", request_id=request_id)
            continue
        last_at = float(_RUNTIME.tasks.get_record(_RUNTIME.tasks.MEMBER_SNAPSHOT_LAST_AT, key) or 0.0)
        if not force_rebuild and interval_s > 0 and last_at > 0 and now - last_at < interval_s:
            _mark_member_snapshot_rebuild_dirty(task_key=key, reason=reason, mode="interval_window", request_id=request_id)
            _schedule_member_snapshot_rebuild_delayed(
                webspace_id=webspace_id,
                node_id=node_id,
                delay_s=max(0.0, interval_s - (now - last_at)),
                reason=reason,
                request_id=request_id,
            )
            continue
        _RUNTIME.tasks.put_record(_RUNTIME.tasks.MEMBER_SNAPSHOT_LAST_AT, key, now)
        _schedule_member_snapshot_rebuild(webspace_id=webspace_id, node_id=node_id, reason=reason, request_id=request_id)


@subscribe("subnet.member.snapshot.changed")
async def _on_subnet_member_snapshot_changed(evt: Any) -> None:
    await _schedule_member_snapshot_rebuild_from_event(evt)


@subscribe("subnet.member.snapshot.refreshed")
async def _on_subnet_member_snapshot_refreshed(evt: Any) -> None:
    await _schedule_member_snapshot_rebuild_from_event(evt, only_when_catalog_missing=True)


@subscribe("subnet.member.access.reactivated")
async def _on_subnet_member_access_reactivated(evt: Any) -> None:
    await _schedule_member_snapshot_rebuild_from_event(evt, force_rebuild=True)


@subscribe("subnet.member.meta.changed")
async def _on_subnet_member_meta_changed(evt: Any) -> None:
    await _schedule_member_snapshot_rebuild_from_event(evt, force_rebuild=True)


@subscribe("entity.display_name.changed")
@subscribe("entity.observed")
async def _on_member_entity_name_changed(evt: Any) -> None:
    payload = _payload(evt)
    node_id = _member_entity_event_node_id(payload)
    if not node_id:
        return
    await _schedule_member_snapshot_rebuild_from_event(
        {
            "node_id": node_id,
            "type": _event_type(evt) or str(payload.get("reason") or "entity.name.changed"),
            "source": str(payload.get("source") or "").strip() or "entity",
        },
        force_rebuild=True,
    )


def _schedule_member_snapshot_rebuild(
    *,
    webspace_id: str,
    node_id: str,
    reason: str = "subnet.member.snapshot.changed",
    request_id: str | None = None,
) -> None:
    _RUNTIME.scheduling.schedule_member_snapshot_rebuild(
        _task_scheduling_operations(),
        webspace_id=webspace_id,
        node_id=node_id,
        reason=reason,
        request_id=request_id,
    )


async def _seed_member_snapshot_ydoc_defaults(*, webspace_id: str, node_id: str) -> None:
    try:
        from adaos.services.registry.subnet_directory import get_directory

        node = get_directory().get_node(node_id) or {}
    except Exception:
        return
    runtime_projection = node.get("runtime_projection") if isinstance(node.get("runtime_projection"), Mapping) else {}
    snapshot = runtime_projection.get("snapshot") if isinstance(runtime_projection.get("snapshot"), Mapping) else {}
    desktop_catalog = snapshot.get("desktop_catalog") if isinstance(snapshot.get("desktop_catalog"), Mapping) else {}
    defaults = desktop_catalog.get("ydoc_defaults") if isinstance(desktop_catalog.get("ydoc_defaults"), Mapping) else {}
    if not defaults:
        return

    async with _webspace_runtime_async_write_meta(root_names=["data"], source="member_snapshot.seed_defaults"):
        async with async_get_ydoc(webspace_id, prefer_live_room=True) as ydoc:
            with ydoc.begin_transaction() as txn:
                for raw_path, raw_value in defaults.items():
                    path = str(raw_path or "").strip()
                    if not path:
                        continue
                    segments = [segment for segment in path.split("/") if segment]
                    if len(segments) < 2:
                        continue
                    root_name = segments[0]
                    root = ydoc.get_map(root_name)
                    value = _clone_json_like(raw_value)
                    if len(segments) == 2:
                        key = segments[1]
                        current = root.get(key)
                        if _json_like_equal(current, value):
                            continue
                        root.set(txn, key, value)
                        continue
                    top_key = segments[1]
                    current_top = root.get(top_key)
                    changed, merged = _merge_nested_json_path(current_top, segments[2:], value)
                    if changed:
                        root.set(txn, top_key, merged)


@subscribe("desktop.webspace.create")
async def _on_webspace_create(evt: Dict[str, Any]) -> None:
    payload = _payload(evt)
    _log.debug("desktop.webspace.create payload=%s", payload)
    requested = payload.get("id") or payload.get("webspace_id")
    title = payload.get("title")
    scenario_id = str(payload.get("scenario_id") or "web_desktop")
    scenario_ref = payload.get("scenario_ref") if isinstance(payload.get("scenario_ref"), Mapping) else None
    dev = bool(payload.get("dev"))
    svc = WebspaceService(get_ctx())
    await svc.create(
        str(requested) if requested is not None else None,
        str(title) if title is not None else None,
        scenario_id=scenario_id,
        scenario_ref=scenario_ref,
        dev=dev,
    )


@subscribe("desktop.webspace.rename")
async def _on_webspace_rename(evt: Dict[str, Any]) -> None:
    payload = _payload(evt)
    webspace_id = str(payload.get("id") or "")
    title = str(payload.get("title") or "").strip()
    if not webspace_id or not title:
        return
    svc = WebspaceService(get_ctx())
    await svc.rename(webspace_id, title)


@subscribe("desktop.webspace.update")
async def _on_webspace_update(evt: Dict[str, Any]) -> None:
    payload = _payload(evt)
    webspace_id = str(payload.get("id") or payload.get("webspace_id") or "").strip()
    if not webspace_id:
        return
    title = str(payload.get("title") or "").strip() or None
    home_scenario = str(payload.get("home_scenario") or payload.get("scenario_id") or "").strip() or None
    home_scenario_ref = (
        payload.get("home_scenario_ref")
        if "home_scenario_ref" in payload
        else _HOME_SCENARIO_REF_UNSET
    )
    svc = WebspaceService(get_ctx())
    await svc.update_metadata(
        webspace_id,
        title=title,
        home_scenario=home_scenario,
        home_scenario_ref=home_scenario_ref,
    )


@subscribe("desktop.webspace.delete")
async def _on_webspace_delete(evt: Dict[str, Any]) -> None:
    payload = _payload(evt)
    webspace_id = str(payload.get("id") or "")
    svc = WebspaceService(get_ctx())
    await svc.delete(webspace_id)


@subscribe("desktop.webspace.refresh")
async def _on_webspace_refresh(evt: Dict[str, Any]) -> None:  # noqa: ARG001
    svc = WebspaceService(get_ctx())
    await svc.refresh()


def _rebuild_operations() -> RebuildOperations:
    return RebuildOperations(
        scenario_workflow_runtime_type=ScenarioWorkflowRuntime,
        webspace_scenario_runtime_type=WebspaceScenarioRuntime,
        stale_request_error_type=_StaleRebuildRequestError,
        builder_revision_detached_direct_live_room_updates_enabled=_builder_revision_detached_direct_live_room_updates_enabled,
        builder_revision_fresh_doc_rebuild_enabled=_builder_revision_fresh_doc_rebuild_enabled,
        builder_revision_projection_refresh_enabled=_builder_revision_projection_refresh_enabled,
        builder_revision_rebuild_prefers_live_room=_builder_revision_rebuild_prefers_live_room,
        builder_revision_replace_ystore_snapshot_enabled=_builder_revision_replace_ystore_snapshot_enabled,
        clone_json_like=_clone_json_like,
        compact_live_room_refresh_result_for_log=_compact_live_room_refresh_result_for_log,
        copy_materialization_snapshot=_copy_materialization_snapshot,
        copy_timing_map=_copy_timing_map,
        defer_live_room_refresh_for_rebuild=_defer_live_room_refresh_for_rebuild,
        defer_workflow_sync_for_rebuild=_defer_workflow_sync_for_rebuild,
        derive_phase_timings=_derive_phase_timings,
        finalize_timing_map=_finalize_timing_map,
        invalidate_resolved_webspace_cache=_invalidate_resolved_webspace_cache,
        is_control_flow_base_exception=_is_control_flow_base_exception,
        log=_log,
        pending_materialization_snapshot=_pending_materialization_snapshot,
        project_webspace_from_scenario=_project_webspace_from_scenario,
        publish_live_room_for_rebuild=_publish_live_room_for_rebuild,
        rebuild_action_applies_live_payload=_rebuild_action_applies_live_payload,
        rebuild_action_refreshes_live_room=_rebuild_action_refreshes_live_room,
        record_timing=_record_timing,
        refresh_live_room_after_rebuild_enabled=_refresh_live_room_after_rebuild_enabled,
        refresh_projection_rules_for_rebuild=_refresh_projection_rules_for_rebuild,
        resolve_projection_refresh_space=_resolve_projection_refresh_space,
        resolve_rebuild_scenario_target=_resolve_rebuild_scenario_target,
        run_materialization_identity=run_runtime_interactive,
        scenario_switch_inline_listing_sync_enabled=_scenario_switch_inline_listing_sync_enabled,
        scenario_switch_materialization_identity=_scenario_switch_materialization_identity,
        schedule_live_room_refresh=_schedule_live_room_refresh,
        schedule_workflow_sync=_schedule_workflow_sync,
        seed_webspace_from_scenario_with_options=_seed_webspace_from_scenario_with_options,
        semantic_rebuild_timeout_s=_semantic_rebuild_timeout_s,
        set_rebuild_status=_set_webspace_rebuild_status,
        set_rebuild_status_if_current=_set_webspace_rebuild_status_if_current,
        sync_webspace_listing_target=_sync_webspace_listing_target,
        write_meta=_webspace_runtime_async_write_meta,
        workflow_sync_for_rebuild_enabled=_workflow_sync_for_rebuild_enabled,
        async_get_ydoc=async_get_ydoc,
        describe_rebuild_state=describe_webspace_rebuild_state,
        emit=emit,
        get_ctx=get_ctx,
        scenarios_loader=scenarios_loader,
    )


async def rebuild_webspace_from_sources(
    webspace_id: str,
    *,
    action: str = "rebuild",
    scenario_id: str | None = None,
    scenario_resolution: str | None = None,
    source_of_truth: str = "current_runtime",
    reseed_from_scenario: bool = False,
    event_payload: dict[str, Any] | None = None,
    request_id: str | None = None,
    switch_mode: str | None = None,
    switch_timings_ms: Mapping[str, Any] | None = None,
    materialization_identity: Mapping[str, Any] | None = None,
    scenario_content_override: Mapping[str, Any] | None = None,
    skill_source_mode: str | None = None,
    skill_decls_snapshot: Iterable[Mapping[str, Any]] | None = None,
    skill_decls_fingerprint: str | None = None,
    refresh_basis: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    requested_action = str(action).strip().lower()
    is_refresh = requested_action == "runtime_selection_refresh"
    if (requested_action.startswith("skill_") and source_of_truth == "skill_runtime"
            and request_id is None and refresh_basis is None and materialization_identity is None
            and scenario_content_override is None and not reseed_from_scenario):
        from adaos.services.yjs.projection_convergence import observed_room_projection, runtime_refresh_basis

        current = runtime_refresh_basis(webspace_id)
        current_scenario = current["scenario_id"]
        projection = observed_room_projection(webspace_id, current_scenario) if current_scenario else None
        active_application = (projection or {}).get("identity", {}).get("application_id")
        pending_navigation = not current["ready"] and current["navigation_fence"] is not None
        if (active_application or pending_navigation) and (not scenario_id or scenario_id == current_scenario):
            # A skill activation can refresh the current Application view
            # using the same owner fence as a release lifecycle refresh.
            is_refresh = True
            action = "runtime_selection_refresh"
            refresh_basis = current
            scenario_id = current_scenario
            scenario_resolution = scenario_resolution or "active_projection"
    if is_refresh:
        from uuid import uuid4
        from adaos.services.yjs.projection_convergence import retained_projection_contract, runtime_refresh_basis

        current = runtime_refresh_basis(webspace_id)
        if (not current["ready"] or refresh_basis is not None and dict(refresh_basis) != current
                or scenario_id and current["scenario_id"] and scenario_id != current["scenario_id"]):
            return {"ok": False, "accepted": False, "error": "refresh_basis_changed",
                    "webspace_id": webspace_id, "scenario_id": scenario_id}
        # A refresh is a distinct attempt. A persisted/retained navigation is
        # a projection fence, not a request that can be executed again.
        request_id = request_id if str(request_id or "").startswith("refresh:") else "refresh:" + uuid4().hex
        refresh_basis = current
        previous_scenario = current["scenario_id"]
        restoration_scenario = (
            previous_scenario if (previous_scenario and current["generation"]
                                 and retained_projection_contract(webspace_id, previous_scenario) is None) else None
        )
    elif refresh_basis is not None:
        raise ValueError("refresh basis requires runtime_selection_refresh")
    try:
        result = await _RUNTIME.rebuild.rebuild(
            _rebuild_operations(),
            webspace_id,
            action=action,
            scenario_id=scenario_id,
            scenario_resolution=scenario_resolution,
            source_of_truth=source_of_truth,
            reseed_from_scenario=reseed_from_scenario,
            event_payload=event_payload,
            request_id=request_id,
            switch_mode=switch_mode,
            switch_timings_ms=switch_timings_ms,
            materialization_identity=materialization_identity,
            scenario_content_override=scenario_content_override,
            skill_source_mode=skill_source_mode,
            skill_decls_snapshot=skill_decls_snapshot,
            skill_decls_fingerprint=skill_decls_fingerprint,
            **({"refresh_basis": refresh_basis} if is_refresh else {}),
        )
    except (asyncio.CancelledError, Exception) as exc:
        if is_refresh:
            current = describe_webspace_rebuild_state(webspace_id)
            if current.get("request_id") == request_id and current.get("pending"):
                cancelled = isinstance(exc, asyncio.CancelledError)
                await _set_webspace_rebuild_status_if_current_async(
                    webspace_id, request_id, status="cancelled" if cancelled else "failed",
                    pending=False, finished_at=time.time(),
                    error="runtime_refresh_cancelled" if cancelled else "runtime_refresh_failed",
                )
        raise
    if is_refresh:
        current = describe_webspace_rebuild_state(webspace_id)
        if result.get("ok") and (
            current.get("request_id") != request_id or current.get("status") != "ready"
        ):
            result = {**result, "ok": False, "accepted": False, "error": "runtime_refresh_superseded"}
        if not result.get("ok") and current.get("request_id") == request_id and current.get("pending"):
            await _set_webspace_rebuild_status_if_current_async(
                webspace_id, request_id, status="failed", pending=False, finished_at=time.time(),
                error=str(result.get("error") or "runtime_refresh_failed")[:120],
            )
        if result.get("ok") and restoration_scenario:
            from adaos.services.runtime_identity import runtime_shared_state_write_authorized

            observed = runtime_refresh_basis(webspace_id)
            if (runtime_shared_state_write_authorized() and observed["ready"]
                    and observed["scenario_id"] == restoration_scenario
                    and observed["navigation_fence"] == refresh_basis["navigation_fence"]):
                restored = retained_projection_contract(webspace_id, restoration_scenario)
                if restored and restored.get("generation") == observed["generation"]:
                    from adaos.services.yjs.gateway_ws import _publish_runtime_event

                    # The committing refresh owns the advisory, including a
                    # lifecycle refresh that wins over the room's attempt.
                    _publish_runtime_event("desktop.materialization.restored", {
                        "webspace_id": webspace_id, "request_id": request_id,
                        "generation": restored["generation"],
                    }, source="scenario.webspace_runtime")
    return result


async def _complete_scenario_switch_rebuild(
    webspace_id: str,
    *,
    scenario_id: str,
    scenario_resolution: str | None,
    skill_source_mode: str | None = None,
    request_id: str | None = None,
    switch_mode: str | None = None,
    switch_timings_ms: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from adaos.services.yjs.projection_convergence import fail_navigation_commit, navigation_fenced_call

    try:
        # A browser can reopen the same DEV scenario without a revision in its
        # URL. The paired workbench still owns any exact Preview selected there.
        # Rebuild that selection if needed, just as on room bootstrap.
        preview_inputs = (
            await run_runtime_interactive(_selected_preview_inputs, webspace_id, scenario_id, include_trial=False)
            if skill_source_mode == "dev" else {}
        )
        preview_inputs.pop("scenario_id", None)
        result = await rebuild_webspace_from_sources(
            webspace_id,
            action="scenario_switch_rebuild",
            scenario_id=scenario_id,
            scenario_resolution=scenario_resolution,
            source_of_truth="scenario_switch",
            reseed_from_scenario=False,
            request_id=request_id,
            switch_mode=switch_mode,
            switch_timings_ms=switch_timings_ms,
            skill_source_mode=skill_source_mode,
            **preview_inputs,
        )
    except (asyncio.CancelledError, Exception):
        if request_id:
            await navigation_fenced_call(webspace_id, fail_navigation_commit, webspace_id, request_id)
        raise
    if request_id and (result.get("ok") is False or result.get("accepted") is not True):
        await navigation_fenced_call(webspace_id, fail_navigation_commit, webspace_id, request_id)
    return result


def _schedule_scenario_switch_rebuild(
    webspace_id: str,
    *,
    scenario_id: str,
    scenario_resolution: str | None,
    skill_source_mode: str | None = None,
    switch_mode: str | None = None,
    switch_timings_ms: Mapping[str, Any] | None = None,
    request_id: str | None = None,
    request_source: str | None = None,
    request_client: str | None = None,
) -> None:
    _RUNTIME.scheduling.schedule_scenario_switch_rebuild(
        _task_scheduling_operations(),
        webspace_id,
        scenario_id=scenario_id,
        scenario_resolution=scenario_resolution,
        skill_source_mode=skill_source_mode,
        switch_mode=switch_mode,
        switch_timings_ms=switch_timings_ms,
        request_id=request_id,
        request_source=request_source,
        request_client=request_client,
    )


async def reload_webspace_from_scenario(
    webspace_id: str,
    *,
    scenario_id: str | None = None,
    action: str = "reload",
    event_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Re-seed a single webspace from its current or explicit scenario source and
    rebuild its effective UI/runtime projection.

    This is the explicit operator-facing sync recovery path used by event
    handlers as well as local control API endpoints.
    """
    webspace_id = str(webspace_id or "").strip()
    if not webspace_id:
        raise ValueError("webspace_id is required")

    requested_action = "reset" if str(action or "").strip().lower() == "reset" else "reload"
    state, scenario_id, scenario_resolution = await _resolve_reload_scenario_target(webspace_id, scenario_id)
    scenario_id, scenario_resolution, preflight = await asyncio.to_thread(
        _preflight_validated_scenario,
        scenario_id,
        source_mode=state.source_mode,
        resolution=scenario_resolution,
        webspace_id=webspace_id,
    )
    if not scenario_id:
        return {
            "ok": False,
            "accepted": False,
            "action": requested_action,
            "webspace_id": webspace_id,
            "scenario_id": None,
            "scenario_resolution": scenario_resolution,
            "kind": state.kind,
            "source_mode": state.source_mode,
            "home_scenario": state.effective_home_scenario,
            "current_scenario_before": state.current_scenario,
            "validation": preflight,
            "error": "scenario_not_found",
        }

    command_trace = _payload_command_trace(event_payload or {})
    rebuild_state_before = describe_webspace_rebuild_state(webspace_id)
    recovery_decision = _RUNTIME.recovery.begin(
        webspace_id=webspace_id,
        action=requested_action,
        scenario_id=scenario_id,
        command_trace=command_trace,
        previous_state=rebuild_state_before,
        command_ttl_s=_reload_command_dedupe_ttl_s(),
        duplicate_window_s=_reload_dedupe_window_s(),
        pending_stale_after_s=_reload_pending_stale_after_s(),
    )
    recovery_fingerprint = recovery_decision.fingerprint
    previous_fingerprint = str(rebuild_state_before.get("recovery_fingerprint") or "").strip()
    if recovery_decision.previous_pending_stale:
        _log.warning(
            "stale pending webspace recovery will be superseded webspace=%s action=%s scenario=%s prev_status=%s age_s=%s stale_after_s=%s fp=%s",
            webspace_id,
            requested_action,
            scenario_id,
            recovery_decision.previous_status or "-",
            recovery_decision.duplicate_age_s if recovery_decision.duplicate_age_s is not None else "-",
            recovery_decision.pending_stale_after_s,
            previous_fingerprint or "-",
        )

    if recovery_decision.deduplicated:
        duplicate_total = int(rebuild_state_before.get("recovery_duplicate_total") or 0) + 1
        _set_webspace_rebuild_status(
            webspace_id,
            recovery_fingerprint=recovery_fingerprint,
            recovery_duplicate_total=duplicate_total,
            recovery_last_duplicate_at=time.time(),
            recovery_last_duplicate_reason=recovery_decision.duplicate_reason,
            recovery_last_duplicate_age_s=recovery_decision.duplicate_age_s,
            recovery_last_command_client=command_trace.get("gateway_client"),
            recovery_last_command_id=command_trace.get("cmd_id"),
            recovery_last_command_seq=int(command_trace.get("gateway_command_seq") or 0),
        )
        _log.warning(
            "deduplicated webspace recovery webspace=%s action=%s scenario=%s reason=%s prev_status=%s age_s=%s cmd=%s seq=%s client=%s fp=%s dup_total=%s",
            webspace_id,
            requested_action,
            scenario_id,
            recovery_decision.duplicate_reason,
            recovery_decision.previous_status or "-",
            recovery_decision.duplicate_age_s if recovery_decision.duplicate_age_s is not None else "-",
            command_trace.get("cmd_id") or "-",
            command_trace.get("gateway_command_seq") or 0,
            command_trace.get("gateway_client") or "-",
            recovery_fingerprint,
            duplicate_total,
        )
        return {
            "ok": True,
            "accepted": True,
            "deduplicated": True,
            "skip_reason": recovery_decision.duplicate_reason,
            "action": requested_action,
            "webspace_id": webspace_id,
            "scenario_id": scenario_id,
            "scenario_resolution": scenario_resolution,
            "kind": state.kind,
            "source_mode": state.source_mode,
            "home_scenario": state.effective_home_scenario,
            "current_scenario_before": state.current_scenario,
            "recovery_fingerprint": recovery_fingerprint,
            "recovery_duplicate_total": duplicate_total,
            "duplicate_age_s": recovery_decision.duplicate_age_s,
            "rebuild": describe_webspace_rebuild_state(webspace_id),
        }

    _set_webspace_rebuild_status(
        webspace_id,
        recovery_fingerprint=recovery_fingerprint,
        recovery_last_command_client=command_trace.get("gateway_client"),
        recovery_last_command_id=command_trace.get("cmd_id"),
        recovery_last_command_seq=int(command_trace.get("gateway_command_seq") or 0),
    )

    verb = "resetting" if requested_action == "reset" else "reloading"
    _log.info(
        "%s webspace %s from scenario %s (resolution=%s kind=%s source_mode=%s current=%s home=%s cmd=%s seq=%s client=%s device=%s trace=%s fp=%s)",
        verb,
        webspace_id,
        scenario_id,
        scenario_resolution,
        state.kind,
        state.source_mode,
        state.current_scenario,
        state.effective_home_scenario,
        command_trace.get("cmd_id") or "-",
        command_trace.get("gateway_command_seq") or 0,
        command_trace.get("gateway_client") or "-",
        command_trace.get("device_id") or "-",
        command_trace.get("trace_id") or "-",
        recovery_fingerprint,
    )

    result = await rebuild_webspace_from_sources(
        webspace_id,
        action=requested_action,
        scenario_id=scenario_id,
        scenario_resolution=scenario_resolution,
        source_of_truth="scenario",
        reseed_from_scenario=True,
        event_payload=event_payload,
    )
    result.update(
        {
            "kind": state.kind,
            "source_mode": state.source_mode,
            "home_scenario": state.effective_home_scenario,
            "current_scenario_before": state.current_scenario,
            "validation": preflight,
        }
    )
    return result


def _builder_preview_content_override(
    scenario_id: str,
    *,
    stage: str,
    revision: str | None,
    label: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    return _RUNTIME.builder_publication.preview_content_override(
        scenario_id,
        stage=stage,
        revision=revision,
        label=label,
        operations=_builder_publication_operations(),
    )


async def apply_builder_revision_materialization(
    webspace_id: str,
    *,
    scenario_id: str,
    revision: str | None = None,
    preview_stage: str | None = None,
    preview_label: str | None = None,
    source_fingerprint: str | None = None,
    user_id: str | None = None,
    roles: Any = None,
    policy_fingerprint: str | None = None,
    event_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return await _RUNTIME.builder_publication.apply_revision_materialization(
        webspace_id,
        scenario_id=scenario_id,
        revision=revision,
        preview_stage=preview_stage,
        preview_label=preview_label,
        source_fingerprint=source_fingerprint,
        user_id=user_id,
        roles=roles,
        policy_fingerprint=policy_fingerprint,
        event_payload=event_payload,
        operations=_builder_publication_operations(),
    )


async def restore_webspace_from_snapshot(webspace_id: str) -> dict[str, Any]:
    """Restore persisted state and run coordinator-owned semantic reconcile."""
    webspace_id = str(webspace_id or "").strip()
    if not webspace_id:
        raise ValueError("webspace_id is required")

    from adaos.services.yjs.gateway import reset_live_webspace_room  # pylint: disable=import-outside-toplevel
    from adaos.services.yjs.store import restore_ystore_for_webspace  # pylint: disable=import-outside-toplevel

    async def _reset_room(target: str) -> dict[str, Any]:
        return await reset_live_webspace_room(target, close_reason="webspace_restore")

    async def _read_current_scenario(target: str) -> str | None:
        async with _open_readonly_operational_ydoc(target) as ydoc:
            return _normalize_optional_token(ydoc.get_map("ui").get("current_scenario"))

    async def _rebuild(target: str, restore_result: Mapping[str, Any]) -> dict[str, Any]:
        return await rebuild_webspace_from_sources(
            target,
            action="restore",
            source_of_truth="snapshot",
            reseed_from_scenario=False,
            event_payload={"snapshot_path": str(restore_result.get("snapshot_path") or "")},
        )

    def _on_error(stage: str, _exc: BaseException) -> None:
        log = _log.warning if stage == "reset_room" else _log.debug
        log(
            "webspace snapshot restore stage failed stage=%s webspace=%s",
            stage,
            webspace_id,
            exc_info=True,
        )

    return await _RUNTIME.recovery.restore_snapshot(
        webspace_id=webspace_id,
        restore_store=restore_ystore_for_webspace,
        reset_room=_reset_room,
        read_current_scenario=_read_current_scenario,
        persist_current_scenario=workspace_index.set_workspace_current_scenario_overlay,
        rebuild=_rebuild,
        on_error=_on_error,
    )


def _scenario_switch_operations(
    webspace_id: str | None = None, *, home_navigation: bool = False,
) -> ScenarioSwitchOperations:
    from adaos.services.applications.runtime_placement import attach_scenario_runtime

    return ScenarioSwitchOperations(
        task_state=_RUNTIME.tasks,
        log=_log,
        workspace_index=workspace_index,
        describe_operational_state=_describe_webspace_switch_state,
        describe_rebuild_state=describe_webspace_rebuild_state,
        record_timing=_record_timing,
        materialization_scenario_from_rebuild_state=_materialization_scenario_from_rebuild_state,
        read_effective_materialization_scenario=_read_effective_materialization_scenario,
        scenario_switch_mode=_scenario_switch_mode,
        copy_timing_map=_copy_timing_map,
        derive_phase_timings=_derive_phase_timings,
        finalize_timing_map=_finalize_timing_map,
        scenario_exists_for_switch=lambda scenario_id, *, space, bound_trial=None: _scenario_exists_in_webspace(
            scenario_id, space=space, webspace_id=webspace_id, require_admission=True,
            workspace_is_dev=(space == "dev"), bound_trial=bound_trial),
        set_rebuild_status=_set_webspace_rebuild_status,
        set_rebuild_status_if_current=_set_webspace_rebuild_status_if_current,
        sync_webspace_listing_target=_sync_webspace_listing_target,
        schedule_scenario_switch_rebuild=_schedule_scenario_switch_rebuild,
        complete_scenario_switch_rebuild=_complete_scenario_switch_rebuild,
        prepare_scenario_runtime=lambda target, scenario, *, workspace, **authority: attach_scenario_runtime(
            get_ctx(), target, scenario, home_navigation=home_navigation, workspace=workspace, **authority,
        ),
        read_switch_snapshot=_read_webspace_switch_snapshot,
        home_navigation=home_navigation,
        verify_scenario_release=lambda target, scenario, expectation: _verify_expected_scenario_release(
            target, scenario, expectation, _UNBOUND_RUNTIME_AUTHORITY, True,
        ),
    )


async def switch_webspace_scenario(
    webspace_id: str,
    scenario_id: str,
    *,
    set_home: bool | None = None,
    wait_for_rebuild: bool = True,
    request_id: str | None = None,
    request_source: str | None = None,
    request_client: str | None = None,
    home_navigation: bool = False,
    expected_application_id: str | None = None,
    expected_release_digest: str | None = None,
    expected_runtime_authority_digest: str | None = None,
    desktop_principal: DesktopPrincipal | None = None,
) -> dict[str, Any]:
    return await _RUNTIME.scenario_switching.switch(
        _scenario_switch_operations(webspace_id, home_navigation=home_navigation),
        webspace_id,
        scenario_id,
        set_home=set_home,
        wait_for_rebuild=wait_for_rebuild,
        request_id=request_id,
        request_source=request_source,
        request_client=request_client,
        expected_application_id=expected_application_id,
        expected_release_digest=expected_release_digest,
        expected_runtime_authority_digest=expected_runtime_authority_digest,
        **({"desktop_principal": desktop_principal} if desktop_principal is not None else {}),
    )


async def go_home_webspace(
    webspace_id: str,
    *,
    wait_for_rebuild: bool = False,
    request_id: str | None = None,
    request_source: str | None = None,
    desktop_principal: DesktopPrincipal | None = None,
) -> dict[str, Any]:
    from uuid import uuid4

    from adaos.services.yjs.projection_convergence import (
        NavigationSuperseded, claim_navigation, fail_navigation_commit, navigation_can_commit, navigation_commit_async,
        navigation_fenced_call,
        reject_navigation_before_materialization,
    )

    webspace_id = str(webspace_id or "").strip()
    if not webspace_id:
        raise ValueError("webspace_id is required")
    request_id = str(request_id or "").strip() or f"nav:core:{uuid4().hex}"
    if not await navigation_fenced_call(webspace_id, claim_navigation, webspace_id, request_id):
        raise NavigationSuperseded()
    try:
        state = await _describe_webspace_switch_state(webspace_id)
        scenario_id, scenario_resolution, preflight = await run_runtime_interactive(
            _preflight_validated_scenario,
            state.effective_home_scenario,
            source_mode=state.source_mode,
            resolution="manifest_home",
        )
    except (asyncio.CancelledError, Exception):
        await navigation_fenced_call(webspace_id, fail_navigation_commit, webspace_id, request_id)
        raise
    if not navigation_can_commit(webspace_id, request_id):
        raise NavigationSuperseded()
    if not scenario_id:
        previous_scenario = str(getattr(state, "current_scenario", None) or "").strip() or None
        if (previous_scenario == state.effective_home_scenario
                or describe_webspace_rebuild_state(webspace_id).get("pending")):
            previous_scenario = None
        async with navigation_commit_async(webspace_id, request_id):
            reject_navigation_before_materialization(
                webspace_id, request_id, previous_scenario=previous_scenario,
            )
        return {
            "ok": False,
            "accepted": False,
            "action": "go_home",
            "source_of_truth": "manifest_home_scenario",
            "webspace_id": webspace_id,
            "request_id": request_id,
            "scenario_id": None,
            "scenario_resolution": scenario_resolution,
            "validation": preflight,
            "error": "scenario_not_found",
        }
    result = await switch_webspace_scenario(
        webspace_id,
        scenario_id,
        set_home=False,
        wait_for_rebuild=wait_for_rebuild,
        request_id=request_id,
        request_source=request_source,
        home_navigation=True,
        **({"desktop_principal": desktop_principal} if desktop_principal is not None else {}),
    )
    overlay = result.get("overlay_persistence")
    if isinstance(overlay, Mapping):
        result["current_scenario_overlay_cleared"] = bool(
            overlay.get("home_navigation") and overlay.get("state") == "ready"
        )
    result["action"] = "go_home"
    result["source_of_truth"] = "manifest_home_scenario"
    result["scenario_resolution"] = scenario_resolution
    result["validation"] = preflight
    return result


async def set_current_webspace_home(webspace_id: str) -> dict[str, Any]:
    webspace_id = str(webspace_id or "").strip()
    if not webspace_id:
        raise ValueError("webspace_id is required")
    state = await describe_webspace_operational_state(webspace_id)
    scenario_id = str(state.current_scenario or "").strip()
    if not scenario_id:
        return {
            "ok": False,
            "accepted": False,
            "action": "set_home_current",
            "source_of_truth": "current_scenario",
            "webspace_id": webspace_id,
            "scenario_id": None,
            "current_scenario": None,
            "home_scenario_before": state.effective_home_scenario,
            "error": "current_scenario_unavailable",
        }
    svc = WebspaceService(get_ctx())
    info = await svc.set_home_scenario(webspace_id, scenario_id, home_scenario_ref=None)
    if info is None:
        return {
            "ok": False,
            "accepted": False,
            "action": "set_home_current",
            "source_of_truth": "current_scenario",
            "webspace_id": webspace_id,
            "scenario_id": scenario_id,
            "current_scenario": scenario_id,
            "home_scenario_before": state.effective_home_scenario,
            "error": "webspace_not_found",
        }
    return {
        "ok": True,
        "accepted": True,
        "action": "set_home_current",
        "source_of_truth": "current_scenario",
        "webspace_id": info.id,
        "scenario_id": scenario_id,
        "current_scenario": scenario_id,
        "home_scenario_before": state.effective_home_scenario,
        "home_scenario": info.home_scenario,
        "changed": str(state.effective_home_scenario or "").strip() != str(info.home_scenario or "").strip(),
        "kind": info.kind,
        "source_mode": info.source_mode,
    }


async def ensure_dev_webspace_for_scenario(
    scenario_id: str,
    *,
    requested_id: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    scenario_id = str(scenario_id or "").strip()
    if not scenario_id:
        raise ValueError("scenario_id is required")
    svc = WebspaceService(get_ctx())
    info, created = await svc.ensure_dev_for_scenario(
        scenario_id,
        requested_id=requested_id,
        title=title,
    )
    return {
        "ok": True,
        "accepted": True,
        "created": created,
        "webspace_id": info.id,
        "scenario_id": scenario_id,
        "home_scenario": info.home_scenario,
        "kind": info.kind,
        "source_mode": info.source_mode,
    }


async def reload_preview_webspaces_for_project(
    object_type: str,
    object_id: str,
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    return await _RUNTIME.builder_publication.reload_preview_webspaces_for_project(
        object_type,
        object_id,
        reason=reason,
        operations=_builder_publication_operations(),
    )


@subscribe("desktop.webspace.reload")
async def _on_webspace_reload(evt: Dict[str, Any]) -> None:
    """
    Re-seed the current webspace from its scenario, effectively
    rebuilding ui/data/registry for debugging or recovery.
    """
    payload = _payload(evt)
    event_type = _event_type(evt) or _event_type(payload)
    if event_type and event_type != "desktop.webspace.reload":
        _log.debug("ignoring non-command webspace reload event type=%s", event_type)
        return
    webspace_id = _webspace_id(payload)
    if not webspace_id:
        return
    recreate_room = bool(payload.get("recreate_room"))
    await reload_webspace_from_scenario(
        webspace_id,
        scenario_id=str(payload.get("scenario_id") or "").strip() or None,
        action="reset" if recreate_room else "reload",
        event_payload=payload,
    )


@subscribe("builder.ui_revision.materialize")
async def _on_builder_ui_revision_materialize(evt: Dict[str, Any]) -> None:
    """
    Apply a Builder UI revision from the runtime/event-loop owner context.

    Skill tool handlers may run in worker threads. They must not mutate Yjs
    documents directly from those threads because y-py/yrs state-vector
    encoding is not a safe cross-thread boundary. The Builder skill publishes
    this command instead; the async subscriber owns the actual materialization.
    """
    payload = _payload(evt)
    event_type = _event_type(evt) or _event_type(payload)
    if event_type and event_type != "builder.ui_revision.materialize":
        _log.debug("ignoring non-command builder materialize event type=%s", event_type)
        return
    webspace_id = _webspace_id(payload)
    scenario_id = str(payload.get("scenario_id") or "").strip()
    if not webspace_id or not scenario_id:
        return
    try:
        delay_s = max(0.0, min(float(payload.get("delay_s") or 0.0), 10.0))
    except Exception:
        delay_s = 0.0
    if delay_s > 0:
        await asyncio.sleep(delay_s)
    meta = payload.get("_meta") if isinstance(payload.get("_meta"), Mapping) else {}
    try:
        started = time.perf_counter()
        revision_token = str(payload.get("revision") or payload.get("ui_revision") or "").strip() or None
        _log.info(
            "builder materialization event handling started webspace=%s scenario=%s revision=%s delay_s=%.3f",
            webspace_id,
            scenario_id,
            revision_token or "-",
            delay_s,
        )
        result = await apply_builder_revision_materialization(
            webspace_id,
            scenario_id=scenario_id,
            revision=revision_token,
            source_fingerprint=str(payload.get("source_fingerprint") or "").strip() or None,
            user_id=str(payload.get("user_id") or meta.get("user_id") or "guest").strip() or "guest",
            roles=payload.get("roles") if "roles" in payload else meta.get("roles"),
            policy_fingerprint=str(payload.get("policy_fingerprint") or "").strip() or None,
            event_payload=payload,
        )
        _log.info(
            "builder materialization event handled webspace=%s scenario=%s revision=%s ok=%s duration_ms=%.3f",
            webspace_id,
            scenario_id,
            revision_token or "-",
            bool(result.get("ok")) if isinstance(result, Mapping) else False,
            _elapsed_ms(started),
        )
    except Exception:
        _log.warning(
            "builder ui revision materialization failed webspace=%s scenario=%s revision=%s",
            webspace_id,
            scenario_id,
            str(payload.get("revision") or payload.get("ui_revision") or "").strip() or "-",
            exc_info=True,
        )


@subscribe("desktop.webspace.reset")
async def _on_webspace_reset(evt: Dict[str, Any]) -> None:
    """
    Hard reset of the current webspace from its scenario.

    Unlike desktop.webspace.reload, this recovery path intentionally resets
    the live room and persisted YStore before reseeding the scenario payload.
    """
    payload = _payload(evt)
    event_type = _event_type(evt) or _event_type(payload)
    if event_type and event_type != "desktop.webspace.reset":
        _log.debug("ignoring non-command webspace reset event type=%s", event_type)
        return
    webspace_id = _webspace_id(payload)
    if not webspace_id:
        return
    await reload_webspace_from_scenario(
        webspace_id,
        scenario_id=str(payload.get("scenario_id") or "").strip() or None,
        action="reset",
        event_payload=payload,
    )


@subscribe("desktop.webspace.go_home")
async def _on_webspace_go_home(evt: Dict[str, Any]) -> None:
    payload = _payload(evt)
    webspace_id = _webspace_id(payload)
    if not webspace_id:
        return
    wait_for_rebuild = bool(payload.get("wait_for_rebuild")) if "wait_for_rebuild" in payload else False
    await go_home_webspace(
        webspace_id,
        wait_for_rebuild=wait_for_rebuild,
        request_id=str(payload.get("navigation_id") or payload.get("request_id") or "").strip() or None,
        request_source="events.desktop.webspace.go_home",
    )


async def prewarm_webspace_materialization_sources() -> dict[str, Any]:
    """Build the process-owned skill declaration catalog before first use."""
    return await _RUNTIME.builder_publication.prewarm_materialization_sources(
        operations=_builder_publication_operations()
    )


def _startup_materialization_hydration_concurrency() -> int:
    raw = str(os.getenv("ADAOS_WEBSPACE_STARTUP_HYDRATION_CONCURRENCY") or "2").strip()
    try:
        value = int(raw)
    except Exception:
        value = 2
    return max(1, min(value, 8))


def _startup_materialization_hydration_mode() -> str:
    value = str(os.getenv("ADAOS_WEBSPACE_STARTUP_HYDRATION_MODE") or "opt_in").strip().lower()
    if value in {"all", "none", "opt_in"}:
        return value
    return "opt_in"


def _startup_materialization_scenario(row: Any) -> tuple[str, str]:
    overlay = getattr(row, "workspace_overlay", None)
    if not isinstance(overlay, Mapping):
        overlay = {}
    scenario_id = str(
        overlay.get("currentScenario")
        or overlay.get("current_scenario")
        or getattr(row, "effective_home_scenario", None)
        or getattr(row, "home_scenario", None)
        or ""
    ).strip()
    source_mode = str(
        getattr(row, "effective_source_mode", None)
        or getattr(row, "source_mode", None)
        or "workspace"
    ).strip()
    return scenario_id, source_mode if source_mode in {"workspace", "dev"} else "workspace"


def _startup_materialization_allowed(
    row: Any,
    *,
    default_webspace: bool = False,
) -> tuple[bool, str, str, str]:
    mode = _startup_materialization_hydration_mode()
    scenario_id, source_mode = _startup_materialization_scenario(row)
    if mode == "all":
        return True, scenario_id, source_mode, "compatibility_all"
    if mode == "none":
        return False, scenario_id, source_mode, "disabled"
    if not scenario_id:
        return False, scenario_id, source_mode, "scenario_unknown"
    if default_webspace:
        return True, scenario_id, source_mode, "default_webspace"
    try:
        manifest = scenarios_loader.read_manifest(scenario_id, space=source_mode)
    except Exception:
        return False, scenario_id, source_mode, "manifest_unavailable"
    runtime = manifest.get("runtime") if isinstance(manifest, Mapping) else None
    activation = runtime.get("activation") if isinstance(runtime, Mapping) else None
    allowed = isinstance(activation, Mapping) and activation.get("startup_allowed") is True
    return allowed, scenario_id, source_mode, "manifest_opt_in" if allowed else "manifest_not_opted_in"


def _startup_materialization_skill_decls(
    prewarm_sources: Mapping[str, Any] | None,
    source_mode: str,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    if not isinstance(prewarm_sources, Mapping):
        return None, None
    modes = prewarm_sources.get("modes")
    if not isinstance(modes, Mapping):
        return None, None
    details = modes.get(str(source_mode or "").strip() or "workspace")
    if not isinstance(details, Mapping):
        return None, None
    raw_decls = details.get("skill_decls_snapshot")
    declarations = (
        [dict(item) for item in raw_decls if isinstance(item, Mapping)]
        if isinstance(raw_decls, list)
        else None
    )
    fingerprint = str(
        details.get("skill_decls_fingerprint") or details.get("fingerprint") or ""
    ).strip()
    return declarations, fingerprint or None


async def hydrate_webspace_materialization_statuses(
    prewarm_sources: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Hydrate explicitly opted-in scenarios and defer inactive webspaces."""
    started = time.perf_counter()
    phases_ms: dict[str, float] = {}
    phase_started = time.perf_counter()
    rows = await asyncio.to_thread(workspace_index.list_workspaces)
    phases_ms["list_workspaces"] = _elapsed_ms(phase_started)
    phase_started = time.perf_counter()
    default_id = default_webspace_id()
    rows_by_id = {
        str(getattr(row, "workspace_id", "") or "").strip(): row
        for row in rows
        if str(getattr(row, "workspace_id", "") or "").strip()
    }
    webspace_ids = sorted(rows_by_id, key=lambda item: (item != default_id, item))
    phases_ms["index_workspaces"] = _elapsed_ms(phase_started)
    concurrency = _startup_materialization_hydration_concurrency()
    semaphore = asyncio.Semaphore(concurrency)

    async def _hydrate(webspace_id: str) -> dict[str, Any]:
        item_started = time.perf_counter()
        timings_ms: dict[str, float] = {}
        row = rows_by_id[webspace_id]
        stage_started = time.perf_counter()
        allowed, scenario_id, source_mode, admission_reason = await asyncio.to_thread(
            _startup_materialization_allowed,
            row,
            default_webspace=webspace_id == default_id,
        )
        timings_ms["admission"] = _elapsed_ms(stage_started)
        if not allowed:
            stage_started = time.perf_counter()
            materialization = _pending_materialization_snapshot(
                webspace_id,
                scenario_id=scenario_id or None,
                snapshot_source="startup_hydration:deferred",
            )
            _set_webspace_rebuild_status(
                webspace_id,
                status="deferred",
                pending=True,
                background=False,
                action="startup_materialization_hydration",
                source_of_truth="startup_runtime",
                scenario_id=scenario_id or None,
                requested_at=time.time(),
                started_at=None,
                finished_at=None,
                error=None,
                materialization=materialization,
            )
            timings_ms["record_deferred_status"] = _elapsed_ms(stage_started)
            return {
                "webspace_id": webspace_id,
                "ok": True,
                "accepted": False,
                "ready": False,
                "deferred": True,
                "scenario_id": scenario_id or None,
                "admission_reason": admission_reason,
                "error": None,
                "timings_ms": timings_ms,
                "duration_ms": _elapsed_ms(item_started),
            }
        try:
            stage_started = time.perf_counter()
            skill_decls_snapshot, skill_decls_fingerprint = _startup_materialization_skill_decls(
                prewarm_sources,
                source_mode,
            )
            timings_ms["resolve_prewarmed_sources"] = _elapsed_ms(stage_started)
            semaphore_started = time.perf_counter()
            async with semaphore:
                timings_ms["semaphore_wait"] = _elapsed_ms(semaphore_started)
                rebuild_started = time.perf_counter()
                result = await rebuild_webspace_from_sources(
                    webspace_id,
                    action="startup_materialization_hydration",
                    source_of_truth="startup_runtime",
                    request_id=f"startup-materialization:{webspace_id}:{time.time_ns()}",
                    skill_decls_snapshot=skill_decls_snapshot,
                    skill_decls_fingerprint=skill_decls_fingerprint,
                )
                timings_ms["rebuild"] = _elapsed_ms(rebuild_started)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:1000]
            materialization = _pending_materialization_snapshot(
                webspace_id,
                scenario_id=None,
                snapshot_source="startup_hydration:failed",
            )
            _set_webspace_rebuild_status(
                webspace_id,
                status="failed",
                pending=False,
                background=False,
                action="startup_materialization_hydration",
                source_of_truth="startup_runtime",
                finished_at=time.time(),
                error="startup_materialization_hydration_failed",
                error_detail=error,
                materialization=materialization,
            )
            _log.warning(
                "startup webspace materialization hydration failed webspace=%s error=%s",
                webspace_id,
                error,
                exc_info=True,
            )
            return {
                "webspace_id": webspace_id,
                "ok": False,
                "accepted": False,
                "ready": False,
                "scenario_id": None,
                "error": "startup_materialization_hydration_failed",
                "timings_ms": timings_ms,
                "duration_ms": _elapsed_ms(item_started),
            }
        materialization = (
            result.get("materialization")
            if isinstance(result.get("materialization"), Mapping)
            else {}
        )
        return {
            "webspace_id": webspace_id,
            "ok": bool(result.get("ok")),
            "accepted": bool(result.get("accepted")),
            "ready": bool(materialization.get("ready")),
            "deferred": False,
            "scenario_id": str(result.get("scenario_id") or "").strip() or None,
            "admission_reason": admission_reason,
            "error": str(result.get("error") or "").strip() or None,
            "timings_ms": timings_ms,
            "rebuild_timings_ms": dict(result.get("timings_ms") or {})
            if isinstance(result.get("timings_ms"), Mapping)
            else {},
            "semantic_rebuild_timings_ms": dict(
                result.get("semantic_rebuild_timings_ms") or {}
            )
            if isinstance(result.get("semantic_rebuild_timings_ms"), Mapping)
            else {},
            "ydoc_timings_ms": dict(result.get("ydoc_timings_ms") or {})
            if isinstance(result.get("ydoc_timings_ms"), Mapping)
            else {},
            "phase_timings_ms": dict(result.get("phase_timings_ms") or {})
            if isinstance(result.get("phase_timings_ms"), Mapping)
            else {},
            "duration_ms": _elapsed_ms(item_started),
        }

    phase_started = time.perf_counter()
    items = list(await asyncio.gather(*(_hydrate(webspace_id) for webspace_id in webspace_ids)))
    phases_ms["hydrate_webspaces"] = _elapsed_ms(phase_started)
    ready_total = sum(1 for item in items if item["ok"] and item["ready"])
    deferred_total = sum(1 for item in items if item.get("deferred"))
    failed_total = sum(1 for item in items if not item["ok"])
    summary = {
        "ok": failed_total == 0,
        "mode": _startup_materialization_hydration_mode(),
        "webspace_total": len(items),
        "ready_total": ready_total,
        "deferred_total": deferred_total,
        "failed_total": failed_total,
        "concurrency": concurrency,
        "phases_ms": phases_ms,
        "duration_ms": _elapsed_ms(started),
        "webspaces": items,
    }
    log = _log.info if summary["ok"] else _log.warning
    log(
        "startup webspace materialization hydration finished summary=%s",
        json.dumps(summary, ensure_ascii=True, sort_keys=True),
    )
    return summary


async def reload_workspace_webspaces_for_publication(
    object_type: str,
    object_id: str,
) -> dict[str, Any]:
    return await _RUNTIME.builder_publication.reload_workspace_webspaces_for_publication(
        object_type,
        object_id,
        operations=_builder_publication_operations(),
    )


@subscribe("registry.scenarios.published")
async def _on_scenario_published(evt: Dict[str, Any]) -> None:
    payload = _payload(evt)
    await _RUNTIME.events.publication(payload, _event_operations(), object_type="scenario")


@subscribe("registry.skills.published")
async def _on_skill_published(evt: Dict[str, Any]) -> None:
    payload = _payload(evt)
    await _RUNTIME.events.publication(payload, _event_operations(), object_type="skill")


@subscribe("desktop.webspace.set_home")
async def _on_webspace_set_home(evt: Dict[str, Any]) -> None:
    payload = _payload(evt)
    webspace_id = _webspace_id(payload)
    scenario_id = str(payload.get("scenario_id") or "").strip()
    if not webspace_id or not scenario_id:
        return
    svc = WebspaceService(get_ctx())
    home_scenario_ref = (
        payload.get("home_scenario_ref")
        if "home_scenario_ref" in payload
        else _HOME_SCENARIO_REF_UNSET
    )
    await svc.set_home_scenario(webspace_id, scenario_id, home_scenario_ref=home_scenario_ref)


@subscribe("desktop.webspace.set_home_current")
async def _on_webspace_set_home_current(evt: Dict[str, Any]) -> None:
    payload = _payload(evt)
    webspace_id = _webspace_id(payload)
    if not webspace_id:
        return
    await set_current_webspace_home(webspace_id)


@subscribe("desktop.scenario.set")
async def _on_desktop_scenario_set(evt: Dict[str, Any]) -> None:
    """
    Switch the current desktop scenario for a webspace and re-sync the
    target YDoc from the selected scenario package.

    Payload:
      - scenario_id: id of the desktop scenario (required)
      - webspace_id / workspace_id: optional, defaults to current/default.
    """
    payload = _payload(evt)
    scenario_id = str(payload.get("scenario_id") or "").strip()
    if not scenario_id:
        return
    webspace_id = _webspace_id(payload)
    set_home: bool | None = None
    if "set_home" in payload:
        set_home = bool(payload.get("set_home"))
    elif "persist_home" in payload:
        set_home = bool(payload.get("persist_home"))
    wait_for_rebuild = bool(payload.get("wait_for_rebuild")) if "wait_for_rebuild" in payload else False
    await switch_webspace_scenario(
        webspace_id,
        scenario_id,
        set_home=set_home,
        wait_for_rebuild=wait_for_rebuild,
    )


@subscribe(PROJECT_CONTENT_CHANGED)
async def _on_project_content_changed(evt: Dict[str, Any]) -> None:
    payload = _payload(evt)
    identity = ProjectEventIdentity.from_payload(payload)
    if identity is None:
        return
    reason = str(payload.get("reason") or "").strip()
    if reason in {
        "builder_project_updated",
        "builder_ui_revision_written",
    }:
        _log.debug(
            "prompt project change uses builder-managed preview refresh; skipping runtime reload object=%s:%s reason=%s",
            identity.kind,
            identity.project_id,
            reason,
        )
        return
    if identity.kind in {"scenario", "skill"} and reason in {
        "candidate_promoted",
        "project_published",
        "subscription_activated",
    }:
        await reload_workspace_webspaces_for_publication(
            identity.kind,
            identity.project_id,
        )
    await reload_preview_webspaces_for_project(
        identity.kind,
        identity.project_id,
        reason=reason or None,
    )


@subscribe("prompt.project.changed")
async def _on_prompt_project_changed(evt: Dict[str, Any]) -> None:
    """Compatibility adapter for the former overloaded Prompt IDE event."""

    payload = _payload(evt)
    reason = str(payload.get("reason") or "").strip()
    if legacy_project_event_topic(reason) == BUILDER_CONTEXT_SELECTED:
        _log.debug("legacy project selection does not reload previews reason=%s", reason or "-")
        return
    await _on_project_content_changed(payload)


__all__ = [
    "WebUIRegistryEntry",
    "WebspaceResolverInputs",
    "WebspaceResolverOutputs",
    "WebspaceScenarioRuntime",
    "describe_webspace_operational_state",
    "describe_webspace_validation_state",
    "describe_webspace_overlay_state",
    "describe_webspace_projection_state",
    "describe_webspace_rebuild_state",
    "commit_cached_startup_materializations_after_promotion",
    "get_webspace_rebuild_materialized_payload",
    "invalidate_webspace_materialization_cache",
    "hydrate_webspace_materialization_statuses",
    "prewarm_webspace_materialization_sources",
    "reload_workspace_webspaces_for_publication",
    "set_current_webspace_home",
    "rebuild_webspace_from_sources",
    "canonical_materialization_identity",
    "apply_builder_revision_materialization",
]
