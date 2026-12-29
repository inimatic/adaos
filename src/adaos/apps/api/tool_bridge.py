# src\adaos\api\tool_bridge.py
import asyncio
import copy
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import mimetypes
import os
import threading
import time
from pathlib import Path
import shutil
from types import SimpleNamespace
from typing import Any, Dict, Literal, Mapping
from urllib.parse import quote, urlparse
from uuid import uuid4

import anyio
import requests
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from adaos.apps.api.auth import require_tool_caller
from adaos.apps.api.attachment_playback import (
    PLAYBACK_QUERY, issue_playback, owned_dev_preview, router as playback_router, same_host_origin,
)
from adaos.apps.api.invocation_context import (
    CONTEXT_HEADER, WEBSPACE_HEADER, invocation_context_service,
    invocation_failure_http, verified_browser_invocation_principal,
)
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.distributed_runtime import PARTITION_READ_ID_PATTERN
from adaos.domain.invocation import (
    ApplicationEditionExecutionIdentity, ApplicationExecutionIdentity, InvocationAdmissionError, InvocationAttempt, InvocationContractError, InvocationControl, InvocationEnvelope,
    InvocationPrincipal, InvocationRequest, LogicalOperationAddress, RuntimeClosureProviderIdentity, normalize_idempotency_key,
    valid_invocation_context_ref,
)
from adaos.domain.personalization_access import ScopeRef
from adaos.domain.node_identity import node_identities_match, node_identity_token
from adaos.services.observe import attach_http_trace_headers
from adaos.services.agent_context import AgentContext, get_ctx
from adaos.services.applications.invocation_execution import (
    PreparedInvocation, prepare_component_binding, prepare_component_runtime, prepare_semantic_operation_contract,
    verify_component_binding,
)
from adaos.services.applications.invocation_execution import workspace_execution_lock as _workspace_runtime_lock
from adaos.services.eventbus import emit
from adaos.services.pending_actions import list_pending_actions_async, publish_pending_action_async
from adaos.services.policy.caller import CallerAccessDenied, current_caller, current_caller_scope
from adaos.services.policy.invocation import ToolCompatibilityEffect, ToolCompatibilityRoute, record_tool_compatibility
from adaos.services.runtime_lifecycle import is_accepting_new_work
from adaos.services.runtime_action_grants import (
    find_runtime_action_grant,
    remember_runtime_action_grant,
)
from adaos.services.skill.manager import SkillManager
from adaos.services.skill.tool_contract import (
    declared_skill_webui_owner as _declared_skill_webui_owner,
    declared_tool_application_access as _declared_tool_application_access,
    declared_tool_contract as _declared_tool_contract,
    declared_tool_permissions as _declared_tool_permissions,
    declared_tool_side_effects as _declared_tool_side_effects,
    side_effects_are_read_only as _declared_side_effects_are_read_only,
    tool_contract_from_manifest,
    tool_spec_from_manifest,
)
from adaos.adapters.db import SqliteSkillRegistry
from adaos.services.registry.subnet_directory import get_directory
from adaos.services.subnet.link_manager import get_hub_link_manager
from adaos.services.yjs.webspace import default_webspace_id


router = APIRouter()
router.include_router(playback_router)
_log = logging.getLogger("adaos.api.tool_bridge")
_large_attachment_ingress = threading.Lock()
_HUB_LOCAL_TOOL_PREFIXES: tuple[str, ...] = (
    "browsers_skill:",
    "infra_access_skill:",
    "slideshow_skill:",
)
_HUB_LOCAL_TOOL_NAMES: tuple[str, ...] = (
    "prompt_engineer_skill:prompt_select_project",
    "web_desktop_runtime_skill:unlink_node",
)
_UI_NAVIGATION_TOOL_NAMES: tuple[str, ...] = (
    "prompt_engineer_skill:prompt_select_project",
)
_WORKSPACE_AUTOSYNC_EXEMPT_TOOL_PREFIXES: tuple[str, ...] = (
    "slideshow_skill:",
)
_DECLARED_SIDE_EFFECT_RISK_CLASS: dict[str, str] = {
    "safe": "safe",
    "none": "safe",
    "read": "safe",
    "read_only": "safe",
    "readonly": "safe",
    "ui_navigation": "ui_navigation",
    "local_write": "local_write",
    "runtime_write": "local_write",
    "external_write": "network",
    "device_control": "device_control",
}


async def _skill_manager_for_context(ctx: AgentContext) -> SkillManager:
    sql = ctx.sql
    registry = getattr(ctx, "_skill_registry", None)
    if registry is None or registry.sql is not sql:
        registry = await asyncio.to_thread(SqliteSkillRegistry, sql)
        if ctx.sql is not sql:
            raise RuntimeError("Skill registry SQL authority changed during initialization")
        if isinstance(ctx, AgentContext):
            ctx._skill_registry = registry
    return SkillManager(
        repo=ctx.skills_repo,
        registry=registry,
        git=ctx.git,
        paths=ctx.paths,
        bus=getattr(ctx, "bus", None),
        caps=ctx.caps,
        settings=ctx.settings,
    )


async def _ensure_on_demand_service_started(skill_name: str) -> bool:
    """Activate a selected service skill only when its stable tool is invoked."""

    from adaos.services.skill.service_supervisor import get_service_supervisor

    supervisor = get_service_supervisor()
    if skill_name not in supervisor._specs:
        await supervisor.refresh_discovered()
        if skill_name not in supervisor._specs:
            return False
    try:
        await supervisor.start(skill_name)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "service_skill_start_failed",
                "skill": skill_name,
                "reason": type(exc).__name__,
                "retryable": True,
            },
        ) from exc
    return True


_LOCAL_WRITE_TOOL_NAMES: tuple[str, ...] = (
    "cv_descriptor:cv_descriptor_configure_model",
    "cv_descriptor:cv_descriptor_save_descriptor",
    "cv_descriptor:cv_descriptor_update_descriptor",
    "cv_descriptor:cv_descriptor_delete_descriptor",
    "cv_descriptor:cv_descriptor_clear",
    "cv_descriptor:cv_descriptor_runtime_command",
    "cv_descriptor:cv_descriptor_record_runtime_event",
    "slideshow_skill:refresh_redevice_slideshow_state",
    "slideshow_skill:select_redevice_endpoint",
    "slideshow_skill:toggle_redevice_endpoint",
    "slideshow_skill:rename_redevice_endpoint",
    "redevice_settings:refresh_redevice_settings_state",
    "redevice_settings:select_redevice_settings_endpoint",
    "redevice_settings:rename_redevice_settings_endpoint",
    "redevice_settings:set_redevice_assignment",
    "browsers_skill:select_browser",
    "browsers_skill:rename_selected_browser",
    "browsers_skill:rename_device",
    "browsers_skill:rename_browser_device_name",
    "browsers_skill:set_browser_media_control",
    "notebook_skill:attach_note_file",
    "notebook_skill:attach_note_upload",
    "notebook_skill:create_note",
    "notebook_skill:delete_note",
    "notebook_skill:save_note",
    "notebook_skill:select_note",
    "prompt_engineer_skill:prompt_save_base_tz",
    "prompt_engineer_skill:prompt_append_tz_addendum",
    "prompt_engineer_skill:prompt_save_project_file",
    "prompt_engineer_skill:prompt_set_workflow_state",
    "prompt_engineer_skill:prompt_create_dev_project",
    "builder_skill:chat",
    "builder_skill:create_scenario_draft",
    "builder_skill:update_application_metadata",
    "builder_skill:update_current_scenario",
    "builder_skill:set_ui_revision_current",
    "builder_skill:set_active_draft",
    "builder_skill:delete_development_skill",
)
_RUNTIME_ACTION_APPROVAL_KIND = "runtime.action_approval"
_RUNTIME_ACTION_APPROVAL_RESPONSE_TOPIC = "runtime.action_approval.response"
_SNAPSHOT_UNAVAILABLE_TTL_S = max(0.0, float(os.getenv("ADAOS_TOOL_BRIDGE_SNAPSHOT_UNAVAILABLE_TTL_S") or "20"))
_SNAPSHOT_UNAVAILABLE_CACHE_LOCK = threading.RLock()
_SNAPSHOT_UNAVAILABLE_CACHE: dict[str, tuple[float, Dict[str, Any]]] = {}
_WORKSPACE_RUNTIME_SYNC_MIN_INTERVAL_S = max(
    0.0,
    float(os.getenv("ADAOS_TOOL_BRIDGE_WORKSPACE_AUTOSYNC_MIN_INTERVAL_S") or "10"),
)
_WORKSPACE_RUNTIME_LAST_SYNC_AT: dict[str, float] = {}
_TOOL_CALL_IDEMPOTENCY_TTL_S = max(
    1.0,
    min(3600.0, float(os.getenv("ADAOS_TOOL_CALL_IDEMPOTENCY_TTL_S") or "180")),
)
_TOOL_CALL_IDEMPOTENCY_WAIT_S = max(
    1.0,
    min(300.0, float(os.getenv("ADAOS_TOOL_CALL_IDEMPOTENCY_WAIT_S") or "65")),
)
_TOOL_CALL_IDEMPOTENCY_LOCK = threading.RLock()
_TOOL_CALL_IDEMPOTENCY_CACHE: dict[tuple[str, str, str], dict[str, Any]] = {}
_EXACT_TRIAL_ASYNC_CACHE_TTL_S = max(
    10.0,
    min(
        600.0,
        float(os.getenv("ADAOS_EXACT_TRIAL_AUTHORITY_CACHE_TTL_S") or "120"),
    ),
)
_EXACT_TRIAL_ASYNC_CACHE_MAX = 128
_EXACT_TRIAL_ASYNC_CACHE: dict[tuple[object, ...], tuple[float, Any]] = {}
_EXACT_TRIAL_ASYNC_INFLIGHT: dict[tuple[object, ...], asyncio.Task[Any]] = {}
_EXACT_TRIAL_MANAGER_CACHE_MAX = 128
_EXACT_TRIAL_MANAGER_CACHE: dict[tuple[object, ...], Any] = {}
_EXACT_TRIAL_MANAGER_INFLIGHT: dict[tuple[object, ...], asyncio.Task[Any]] = {}
_APPLICATION_RUNTIME_ASYNC_CACHE_TTL_S = max(
    10.0,
    min(
        600.0,
        float(os.getenv("ADAOS_APPLICATION_RUNTIME_AUTHORITY_CACHE_TTL_S") or "120"),
    ),
)
_APPLICATION_RUNTIME_ASYNC_CACHE_MAX = 256
_APPLICATION_RUNTIME_ASYNC_CACHE: dict[tuple[object, ...], tuple[float, Any]] = {}
_APPLICATION_RUNTIME_ASYNC_INFLIGHT: dict[tuple[object, ...], asyncio.Task[Any]] = {}
_APPLICATION_ACCESS_ASYNC_CACHE_TTL_S = max(
    1.0,
    min(
        30.0,
        float(os.getenv("ADAOS_APPLICATION_ACCESS_DECISION_CACHE_TTL_S") or "5"),
    ),
)
_APPLICATION_ACCESS_ASYNC_CACHE_MAX = 256
_APPLICATION_ACCESS_ASYNC_CACHE: dict[tuple[object, ...], tuple[float, Any]] = {}
_APPLICATION_ACCESS_ASYNC_INFLIGHT: dict[tuple[object, ...], asyncio.Task[Any]] = {}
_DEV_CONTRACT_ASYNC_CACHE_TTL_S = max(
    1.0,
    min(
        600.0,
        float(os.getenv("ADAOS_DEV_CONTRACT_AUTHORITY_CACHE_TTL_S") or "120"),
    ),
)
_DEV_CONTRACT_ASYNC_CACHE_MAX = 256
_DEV_CONTRACT_ASYNC_CACHE: dict[tuple[object, ...], tuple[float, Any]] = {}
_DEV_CONTRACT_ASYNC_INFLIGHT: dict[tuple[object, ...], asyncio.Task[Any]] = {}
_DEV_APPLICATION_AUTHORITY_ASYNC_CACHE_MAX = 128
_DEV_APPLICATION_AUTHORITY_ASYNC_CACHE: dict[
    tuple[object, ...], tuple[float, Any]
] = {}
_DEV_APPLICATION_AUTHORITY_ASYNC_INFLIGHT: dict[
    tuple[object, ...], asyncio.Task[Any]
] = {}
_WEBSPACE_RUNTIME_CLASS_CACHE_TTL_S = 5.0
_WEBSPACE_RUNTIME_CLASS_CACHE_LOCK = threading.RLock()
_WEBSPACE_RUNTIME_CLASS_CACHE: dict[tuple[int, str], tuple[float, bool]] = {}
_APPROVED_ACTION_STATES = {"approve", "approved", "allowed", "operator_apply_allowed", "responded"}
_RISK_FREEFORM_ARGUMENT_KEYS = {"content", "text"}


def _runtime_action_gate_enabled() -> bool:
    raw = str(os.getenv("ADAOS_RUNTIME_ACTION_RISK_GATE") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off", "disabled"}


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _without_empty(value: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in value.items() if v not in (None, "", {}, [])}


def _risk_relevant_payload(
    payload: Dict[str, Any],
    *,
    include_node_targets: bool,
    ignore_freeform: bool = False,
) -> Dict[str, Any]:
    ignored = {
        "_meta",
        "action_approval",
        "approval",
        "approval_ref",
        "pending_action_approval",
        "pending_action_id",
        "pending_action_status",
        "approved_by",
    }
    if not include_node_targets:
        ignored.update({"target_node_id", "node_id", "node_target_id", "source_node_id"})
    if ignore_freeform:
        ignored.update(_RISK_FREEFORM_ARGUMENT_KEYS)
    return {key: value for key, value in payload.items() if key not in ignored}


def _looks_readonly_tool(public_tool: str) -> bool:
    token = str(public_tool or "").strip().lower().replace("-", "_")
    if not token:
        return False
    readonly_prefixes = (
        "get_",
        "list_",
        "read_",
        "search_",
        "query_",
        "describe_",
        "preview_",
        "validate_",
        "check_",
        "inspect_",
        "prompt_list_",
        "prompt_read_",
    )
    return token in {"get_snapshot", "snapshot"} or token.startswith(readonly_prefixes)


def _looks_ui_navigation_tool(tool_name: str, public_tool: str) -> bool:
    full = str(tool_name or "").strip()
    return full in _UI_NAVIGATION_TOOL_NAMES


def _looks_local_write_tool(tool_name: str, public_tool: str) -> bool:
    full = str(tool_name or "").strip()
    return full in _LOCAL_WRITE_TOOL_NAMES


def _action_risk_may_mutate(action_risk: Mapping[str, Any] | None) -> bool:
    risk = action_risk if isinstance(action_risk, Mapping) else {}
    risk_class = str(risk.get("risk_class") or "").strip().lower().replace("-", "_")
    return risk_class not in {"safe", "none", "read", "read_only", "readonly", "ui_navigation"}


def _webspace_uses_dev_runtime(
    payload: Mapping[str, Any],
    context: Mapping[str, Any] | None = None,
) -> bool:
    """Resolve DEV execution from authoritative webspace metadata."""
    request_context = _mapping(context)
    webspace_id = str(request_context.get("webspace_id") or "").strip()
    if not webspace_id:
        webspace_id = _resolve_tool_webspace_id(payload, context=context)
    if not webspace_id:
        return False
    try:
        from adaos.services.workspaces import index as workspace_index

        # This classification is requested twice per tool call and a mounted
        # page starts several calls concurrently. On Windows the old shape
        # opened SQLite for every check; under a cold YDoc replay those tiny
        # reads queued for seconds before any actual tool work could start.
        # Collapse the burst while keeping workspace-kind changes visible on a
        # short bounded interval.
        try:
            ctx_id = id(get_ctx())
        except Exception:
            ctx_id = 0
        cache_key = (ctx_id, webspace_id)
        now = time.monotonic()
        with _WEBSPACE_RUNTIME_CLASS_CACHE_LOCK:
            cached = _WEBSPACE_RUNTIME_CLASS_CACHE.get(cache_key)
            if cached is not None and now < cached[0]:
                return cached[1]
            manifest = workspace_index.get_workspace(webspace_id)
            is_dev = bool(manifest and manifest.is_dev)
            _WEBSPACE_RUNTIME_CLASS_CACHE[cache_key] = (
                time.monotonic() + _WEBSPACE_RUNTIME_CLASS_CACHE_TTL_S,
                is_dev,
            )
            while len(_WEBSPACE_RUNTIME_CLASS_CACHE) > 64:
                _WEBSPACE_RUNTIME_CLASS_CACHE.pop(next(iter(_WEBSPACE_RUNTIME_CLASS_CACHE)))
            return is_dev
    except Exception:
        _log.debug("failed to resolve runtime space for webspace=%s", webspace_id, exc_info=True)
        return False


def _explicit_risk_class(payload: Dict[str, Any], context: Dict[str, Any] | None = None) -> str:
    meta = _mapping(payload.get("_meta"))
    ctx = _mapping(context)
    for source in (payload, meta, ctx):
        for key in ("risk_class", "side_effect_class", "effect_class", "action_risk_class"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        action_risk = source.get("action_risk")
        if isinstance(action_risk, dict):
            value = action_risk.get("risk_class") or action_risk.get("side_effect_class")
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _runtime_action_risk(
    *,
    body: "ToolCall",
    skill_name: str,
    public_tool: str,
    payload: Dict[str, Any],
    target_node_id: str = "",
    local_node_id: str = "",
    forced_side_effect_class: str = "",
) -> Dict[str, Any]:
    from adaos.services.conversation_safety import classify_action_risk

    explicit = _explicit_risk_class(payload, body.context)
    tool_name = str(body.tool or "").strip()
    effective_target = str(target_node_id or _resolve_target_node_id(payload) or "").strip()
    trusted_side_effect_class = str(forced_side_effect_class or "").strip()
    side_effect_class = trusted_side_effect_class or explicit
    include_node_targets = True
    readonly_tool = _is_readonly_snapshot_tool(tool_name) or _looks_readonly_tool(public_tool)
    local_write_tool = _looks_local_write_tool(tool_name, public_tool)
    if not side_effect_class:
        if readonly_tool:
            side_effect_class = "safe"
            include_node_targets = False
        elif _looks_ui_navigation_tool(tool_name, public_tool):
            side_effect_class = "ui_navigation"
            include_node_targets = False
        elif local_write_tool:
            side_effect_class = "local_write"
            include_node_targets = False
        elif effective_target and not node_identities_match(effective_target, local_node_id):
            if any(tool_name.startswith(prefix) for prefix in _HUB_LOCAL_TOOL_PREFIXES):
                side_effect_class = "local_write"
                include_node_targets = False
            else:
                side_effect_class = "cross_node"
        elif effective_target and node_identities_match(effective_target, local_node_id):
            include_node_targets = False
    normalized_side_effect = str(side_effect_class or "").strip().lower().replace("-", "_")
    declared_risk_class = (
        _DECLARED_SIDE_EFFECT_RISK_CLASS.get(normalized_side_effect)
        if trusted_side_effect_class
        else None
    )
    if declared_risk_class is not None:
        include_node_targets = False
    elif normalized_side_effect in {"safe", "read_only", "readonly", "local_write", "ui_navigation"}:
        include_node_targets = False
    ignore_freeform = declared_risk_class is not None or normalized_side_effect in {
        "safe",
        "read_only",
        "readonly",
        "local_write",
        "ui_navigation",
    }
    if declared_risk_class is not None:
        action = {"side_effect_class": declared_risk_class}
    elif normalized_side_effect in {"safe", "read_only", "readonly"}:
        action = {"side_effect_class": "safe"}
    elif local_write_tool and normalized_side_effect == "local_write":
        action = {"side_effect_class": "local_write"}
    elif _looks_ui_navigation_tool(tool_name, public_tool) and normalized_side_effect == "ui_navigation":
        action = {"side_effect_class": "ui_navigation"}
    else:
        action = _without_empty(
            {
                "tool": tool_name,
                "skill": skill_name,
                "public_tool": public_tool,
                "side_effect_class": side_effect_class,
                "dev_runtime": bool(body.dev),
                "target_node_id": effective_target if include_node_targets else "",
                "arguments": _risk_relevant_payload(
                    payload,
                    include_node_targets=include_node_targets,
                    ignore_freeform=ignore_freeform,
                ),
            }
        )
    return classify_action_risk(action)


def _approval_sources(payload: Dict[str, Any], context: Dict[str, Any] | None = None) -> list[dict[str, Any]]:
    meta = _mapping(payload.get("_meta"))
    ctx = _mapping(context)
    sources: list[dict[str, Any]] = []
    for source in (payload, meta, ctx):
        for key in ("action_approval", "approval", "approval_ref", "pending_action_approval"):
            value = source.get(key)
            if isinstance(value, dict):
                sources.append(dict(value))
        direct_pending_action_id = source.get("pending_action_id")
        if isinstance(direct_pending_action_id, str) and direct_pending_action_id.strip():
            sources.append(
                {
                    "pending_action_id": direct_pending_action_id.strip(),
                    "status": source.get("pending_action_status") or source.get("response_action_id"),
                    "approved_by": source.get("approved_by") or source.get("responder") or source.get("user_id"),
                }
            )
    return sources


def _approval_allows_runtime_action(approval: Dict[str, Any], action_risk: Dict[str, Any]) -> bool:
    if approval.get("approved") is True or approval.get("allowed") is True:
        return bool(_approval_identity(approval))
    status = str(
        approval.get("status")
        or approval.get("decision")
        or approval.get("response_action_id")
        or approval.get("action")
        or ""
    ).strip().lower()
    if status not in _APPROVED_ACTION_STATES:
        return False
    approval_risk_class = str(approval.get("risk_class") or approval.get("approved_risk_class") or "").strip()
    requested_risk_class = str(action_risk.get("risk_class") or "").strip()
    if approval_risk_class and requested_risk_class and approval_risk_class != requested_risk_class:
        return False
    return bool(_approval_identity(approval))


def _approval_identity(approval: Dict[str, Any]) -> str:
    for key in ("approval_id", "pending_action_id", "id", "approved_by", "responder_id", "user_id"):
        value = approval.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    responder = approval.get("responder")
    if isinstance(responder, dict):
        for key in ("user_id", "actor_id", "id"):
            value = responder.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _approval_contract() -> Dict[str, Any]:
    return {
        "accepted_fields": ["action_approval", "_meta.action_approval", "context.action_approval"],
        "required": ["approved/status=approve", "approval_id|pending_action_id|approved_by"],
    }


def _first_text(*values: Any) -> str:
    for value in values:
        token = str(value or "").strip()
        if token:
            return token
    return ""


def _runtime_operator_ui_approval(
    *,
    payload: Dict[str, Any],
    context: Dict[str, Any] | None,
    action_risk: Dict[str, Any],
) -> Dict[str, Any] | None:
    if str(action_risk.get("risk_class") or "").strip() != "device_control":
        return None
    meta = _mapping(payload.get("_meta"))
    ctx = _mapping(context)
    meta_context = _mapping(meta.get("action_context"))
    source = _first_text(meta.get("action_source"), ctx.get("action_source"))
    if source != "operator_ui":
        return None
    auto_action_id = _first_text(
        meta.get("auto_action_id"),
        meta.get("autoActionId"),
        meta_context.get("autoActionId"),
        meta_context.get("auto_action_id"),
        ctx.get("autoActionId"),
        ctx.get("auto_action_id"),
    )
    if auto_action_id:
        return None
    widget_id = _first_text(
        meta.get("widget_id"),
        meta_context.get("widgetId"),
        meta_context.get("widget_id"),
        ctx.get("widgetId"),
        ctx.get("widget_id"),
    )
    event_id = _first_text(
        meta.get("event_id"),
        meta_context.get("eventId"),
        meta_context.get("event_id"),
        ctx.get("eventId"),
        ctx.get("event_id"),
    )
    if not widget_id or not event_id:
        return None
    return {
        "status": "approve",
        "risk_class": "device_control",
        "approved_by": "operator_ui",
        "approval_id": f"operator_ui:{widget_id}:{event_id}",
        "source": "operator_ui",
        "widget_id": widget_id,
        "event_id": event_id,
    }


def _runtime_action_fingerprint_payload(
    *,
    body: "ToolCall",
    skill_name: str,
    public_tool: str,
    payload: Dict[str, Any],
    action_risk: Dict[str, Any],
    target_node_id: str,
    local_node_id: str,
) -> Dict[str, Any]:
    return _without_empty(
        {
            "tool": str(body.tool or ""),
            "skill": skill_name,
            "public_tool": public_tool,
            "webspace_id": _resolve_tool_webspace_id(
                payload, context=body.context
            ),
            "target_node_id": str(target_node_id or _resolve_target_node_id(payload) or "").strip(),
            "local_node_id": str(local_node_id or "").strip(),
            "dev": bool(body.dev),
            "risk_class": str(action_risk.get("risk_class") or "").strip(),
            "arguments": _risk_relevant_payload(payload, include_node_targets=True),
        }
    )


def _stable_json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str)
    except Exception:
        return str(value)


def _tool_call_idempotency_key(body: "ToolCall", request: Request) -> str:
    raw = _first_text(
        getattr(body, "idempotency_key", None),
        getattr(body, "request_id", None),
        request.headers.get("Idempotency-Key") if hasattr(request, "headers") else "",
        request.headers.get("X-Idempotency-Key") if hasattr(request, "headers") else "",
    )
    return normalize_idempotency_key(raw)


def _tool_call_idempotency_fingerprint(body: "ToolCall") -> str:
    payload = {
        "tool": str(body.tool or "").strip(),
        "arguments": body.arguments or {},
        "context": body.context or {},
        "intent": body.intent,
        "timeout": body.timeout,
        "dev": bool(body.dev),
    }
    return hashlib.sha256(_stable_json(payload).encode("utf-8")).hexdigest()


def _tool_call_idempotency_cleanup(now: float) -> None:
    expired = [
        key
        for key, entry in _TOOL_CALL_IDEMPOTENCY_CACHE.items()
        if float(entry.get("expires_at") or 0.0) <= now
        and (not entry.get("strict") or entry.get("done"))
    ]
    for key in expired:
        _TOOL_CALL_IDEMPOTENCY_CACHE.pop(key, None)


def _tool_call_idempotency_begin(
    body: "ToolCall",
    request: Request,
    *,
    admitted_fingerprint: str | None = None,
) -> tuple[str, str, dict[str, Any] | None]:
    key = _tool_call_idempotency_key(body, request)
    if not key:
        return "bypass", "", None
    from adaos.services.policy.caller import current_caller

    caller = current_caller()
    scope = current_caller_scope()
    cache_key = (caller.ref() if caller is not None else "", scope.ref() if scope else "", key)
    fingerprint = admitted_fingerprint or _tool_call_idempotency_fingerprint(body)
    now = time.time()
    with _TOOL_CALL_IDEMPOTENCY_LOCK:
        _tool_call_idempotency_cleanup(now)
        entry = _TOOL_CALL_IDEMPOTENCY_CACHE.get(cache_key)
        if entry is not None:
            if str(entry.get("fingerprint") or "") != fingerprint:
                if admitted_fingerprint is not None:
                    raise invocation_failure_http(InvocationAdmissionError(
                        "idempotency_conflict", "admitted_operation_changed",
                    ))
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "tool_call_idempotency_conflict",
                        "idempotency_key": key,
                        "retryable": False,
                    },
                )
            if bool(entry.get("done")):
                return "cached", key, entry
            return "wait", key, entry
        event = threading.Event()
        entry = {
            "fingerprint": fingerprint,
            "created_at": now,
            "expires_at": now + _TOOL_CALL_IDEMPOTENCY_TTL_S,
            "event": event,
            "done": False,
            "strict": admitted_fingerprint is not None,
            "cache_key": cache_key,
        }
        _TOOL_CALL_IDEMPOTENCY_CACHE[cache_key] = entry
        return "owner", key, entry


def _tool_call_idempotency_release_unaccepted(entry: dict[str, Any], exc: HTTPException) -> None:
    """Wake existing waiters, but allow re-admission of a never-accepted call."""
    _tool_call_idempotency_store_http_error(entry, exc)
    with _TOOL_CALL_IDEMPOTENCY_LOCK:
        key = entry.get("cache_key")
        if _TOOL_CALL_IDEMPOTENCY_CACHE.get(key) is entry:
            _TOOL_CALL_IDEMPOTENCY_CACHE.pop(key, None)


def _tool_call_idempotency_store_result(entry: dict[str, Any], result: Any) -> None:
    from adaos.apps.api.response_work import encode_json_bytes

    # Retain compact immutable wire data, not a second graph of lists/dicts.
    # Encoding happens on the response worker, before the short cache lock.
    try:
        encoded = encode_json_bytes(result)
    except Exception as exc:
        _tool_call_idempotency_store_runtime_error(entry, exc)
        raise
    with _TOOL_CALL_IDEMPOTENCY_LOCK:
        entry["kind"] = "result"
        entry["result_bytes"] = encoded
        entry["done"] = True
        entry["expires_at"] = time.time() + _TOOL_CALL_IDEMPOTENCY_TTL_S
        event = entry.get("event")
        if isinstance(event, threading.Event):
            event.set()


def _tool_call_idempotency_store_http_error(entry: dict[str, Any], exc: HTTPException) -> None:
    with _TOOL_CALL_IDEMPOTENCY_LOCK:
        entry["kind"] = "http_error"
        entry["status_code"] = int(exc.status_code)
        entry["detail"] = copy.deepcopy(exc.detail)
        entry["headers"] = copy.deepcopy(exc.headers)
        entry["done"] = True
        entry["expires_at"] = time.time() + _TOOL_CALL_IDEMPOTENCY_TTL_S
        event = entry.get("event")
        if isinstance(event, threading.Event):
            event.set()


def _tool_call_idempotency_store_runtime_error(entry: dict[str, Any], exc: BaseException) -> None:
    with _TOOL_CALL_IDEMPOTENCY_LOCK:
        entry["kind"] = "runtime_error"
        entry["detail"] = f"{type(exc).__name__}: {exc}"
        entry["done"] = True
        entry["expires_at"] = time.time() + _TOOL_CALL_IDEMPOTENCY_TTL_S
        event = entry.get("event")
        if isinstance(event, threading.Event):
            event.set()


def _tool_call_idempotency_replay(entry: dict[str, Any], response: Response) -> Any:
    kind = str(entry.get("kind") or "")
    try:
        response.headers["X-AdaOS-Idempotency-Replay"] = "1"
    except Exception:
        pass
    if kind == "result":
        return json.loads(entry["result_bytes"])
    if kind == "http_error":
        headers = copy.deepcopy(entry.get("headers") or {}) or {}
        headers["X-AdaOS-Idempotency-Replay"] = "1"
        raise HTTPException(
            status_code=int(entry.get("status_code") or 500),
            detail=copy.deepcopy(entry.get("detail")),
            headers=headers,
        )
    raise HTTPException(
        status_code=500,
        detail={
            "error": "tool_call_idempotent_retry_failed",
            "detail": str(entry.get("detail") or "cached call failed"),
            "retryable": False,
        },
    )


async def _tool_call_idempotency_wait(entry: dict[str, Any], response: Response, *, timeout_s: float | None = None) -> Any:
    from adaos.apps.api.response_work import run_response_work

    event = entry.get("event")
    if not isinstance(event, threading.Event):
        raise HTTPException(status_code=409, detail={"error": "tool_call_idempotency_in_progress"})
    wait_seconds = _TOOL_CALL_IDEMPOTENCY_WAIT_S if timeout_s is None else min(_TOOL_CALL_IDEMPOTENCY_WAIT_S, max(0.0, timeout_s))
    deadline = time.monotonic() + wait_seconds
    while not event.is_set() and time.monotonic() < deadline:
        await asyncio.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    if not event.is_set():
        raise HTTPException(
            status_code=425,
            detail={
                "error": "tool_call_idempotency_in_progress",
                "retryable": True,
                "retry_after_s": min(5.0, _TOOL_CALL_IDEMPOTENCY_WAIT_S),
            },
        )
    return await run_response_work(_tool_call_idempotency_replay, entry, response)


def _tool_call_forward_payload(body: "ToolCall", payload: Dict[str, Any]) -> Dict[str, Any]:
    forward: Dict[str, Any] = {"tool": body.tool, "arguments": payload}
    if body.intent:
        forward["intent"] = body.intent
    if body.timeout is not None:
        forward["timeout"] = body.timeout
    if body.dev:
        forward["dev"] = True
    if body.idempotency_key:
        forward["idempotency_key"] = body.idempotency_key
    if body.request_id:
        forward["request_id"] = body.request_id
    return forward


def _runtime_action_domain_ref(
    *,
    body: "ToolCall",
    skill_name: str,
    public_tool: str,
    payload: Dict[str, Any],
    action_risk: Dict[str, Any],
    target_node_id: str,
    local_node_id: str,
) -> Dict[str, Any]:
    fingerprint_payload = _runtime_action_fingerprint_payload(
        body=body,
        skill_name=skill_name,
        public_tool=public_tool,
        payload=payload,
        action_risk=action_risk,
        target_node_id=target_node_id,
        local_node_id=local_node_id,
    )
    fingerprint = hashlib.sha256(_stable_json(fingerprint_payload).encode("utf-8")).hexdigest()
    verified_application = _mapping(_mapping(body.context).get("_verified_application_access"))
    approval_mode = None
    if verified_application.get("intent_digest") and verified_application.get("consent_resource_ref"):
        approval_mode = "folder_read_once" if verified_application.get("ask_each_time") else "folder_read"
    return _without_empty(
        {
            "tool": str(body.tool or ""),
            "skill": skill_name,
            "public_tool": public_tool,
            "webspace_id": _resolve_tool_webspace_id(
                payload, context=body.context
            ),
            "target_node_id": str(target_node_id or _resolve_target_node_id(payload) or "").strip(),
            "risk_class": str(action_risk.get("risk_class") or "").strip(),
            "arguments_sha256": fingerprint,
            "application_id": verified_application.get("application_id"),
            "release_digest": verified_application.get("release_digest"),
            "permission_profile_digest": verified_application.get("permission_profile_digest"),
            "runtime_root_ref": verified_application.get("runtime_root_ref")
            if verified_application.get("runtime_root_ref") != "workspace" else None,
            "intent_digest": verified_application.get("intent_digest"),
            "resource_ref": verified_application.get("consent_resource_ref"),
            "approval_mode": approval_mode,
            "consent_grant_id": verified_application.get("consent_grant_id"),
            "consent_grant_revision": verified_application.get("consent_grant_revision"),
            "subject_ref": verified_application.get("subject_ref"),
            "permission_id": verified_application.get("permission_id"),
            "app_capability": verified_application.get("app_capability"),
            "holder_ref": verified_application.get("holder_ref"),
        }
    )


def _runtime_action_pending_action_id(domain_ref: Dict[str, Any]) -> str:
    fingerprint = hashlib.sha256(_stable_json(domain_ref).encode("utf-8")).hexdigest()[:24]
    return f"pa.runtime_action.{fingerprint}"


def _runtime_action_grant_ref(
    declaration: Mapping[str, Any] | None,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    spec = dict(declaration) if isinstance(declaration, Mapping) else {}
    scope = _first_text(spec.get("name"), spec.get("scope"))
    resource_argument = _first_text(spec.get("resource_argument"))
    if not scope or not resource_argument:
        return {}
    meta = _mapping(payload.get("_meta"))
    principal_key = _first_text(spec.get("principal_meta_key")) or "controller_device_id"
    controller = _first_text(meta.get(principal_key), payload.get("controller_id"))
    if controller:
        subject = f"controller:{controller}"
    else:
        profile = _first_text(payload.get("profile_id"))
        verified_application = _mapping(spec.get("application_access"))
        verified_subject = _first_text(verified_application.get("subject_ref"))
        if profile:
            subject = f"profile:{profile}"
        elif verified_subject:
            # Application calls already carry a server-verified subject. Reuse
            # that identity for a declared resource scope instead of forcing an
            # app to invent a client-controlled profile/controller identifier.
            subject = verified_subject
        else:
            return {}
    resource = _first_text(payload.get(resource_argument))
    if not resource:
        return {}
    try:
        requested_ttl = int(spec.get("ttl_seconds") or 30 * 24 * 60 * 60)
    except (TypeError, ValueError):
        requested_ttl = 30 * 24 * 60 * 60
    return {
        "subject": subject,
        "scope": scope,
        "resource": resource,
        "webspace_id": _resolve_tool_webspace_id(dict(payload)),
        "ttl_seconds": max(
            300,
            min(365 * 24 * 60 * 60, requested_ttl),
        ),
    }


def _runtime_action_targets_local_resource(
    declaration: Mapping[str, Any] | None,
    payload: Mapping[str, Any],
) -> bool:
    spec = dict(declaration) if isinstance(declaration, Mapping) else {}
    resource_argument = _first_text(spec.get("local_resource_argument"))
    if not resource_argument:
        return False
    meta = _mapping(payload.get("_meta"))
    principal_key = _first_text(spec.get("local_principal_meta_key")) or "controller_endpoint_id"
    principal = _first_text(meta.get(principal_key), payload.get(principal_key))
    resource = _first_text(payload.get(resource_argument))
    return bool(principal and resource and principal == resource)


def _runtime_action_approval_presentation(
    declaration: Mapping[str, Any] | None,
    payload: Mapping[str, Any],
    *,
    tool_name: str,
    risk_class: str,
) -> dict[str, Any]:
    spec = dict(declaration) if isinstance(declaration, Mapping) else {}
    presentation = _mapping(spec.get("presentation"))
    verified_application = _mapping(spec.get("application_access"))
    target_label = _first_text(payload.get("target_label"), payload.get("target_id"))
    params = _without_empty({
        "tool": tool_name,
        "risk_class": risk_class,
        "target": target_label,
        "target_label": target_label,
        "application": verified_application.get("application_title"),
        "permission": verified_application.get("permission_id"),
    })
    application_title = _first_text(verified_application.get("application_title"))
    permission_id = _first_text(verified_application.get("permission_id"))
    resource_ref = _first_text(verified_application.get("consent_resource_ref"))
    if resource_ref:
        params["resource"] = resource_ref.removeprefix("partition:")
        return {
            "title": f"{application_title} wants to read a folder",
            "summary": f"Allow {application_title} to read {params['resource']}?",
            "title_i18n": {"key": "pending_actions.permissions.folder_title", "params": params},
            "summary_i18n": {"key": "pending_actions.permissions.folder_summary", "params": params},
            "waiting_i18n": {"key": "pending_actions.permissions.folder_summary", "params": params},
            "params": params,
        }
    title = _first_text(presentation.get("title")) or (
        f"{application_title} needs approval" if application_title else "Action approval required"
    )
    summary = _first_text(presentation.get("summary")) or (
        f"Approve {permission_id} for {application_title}."
        if application_title and permission_id
        else f"Approve {tool_name} ({risk_class}) before it runs."
    )
    title_key = _first_text(presentation.get("title_i18n_key")) or "pending_actions.runtime.action_approval_title"
    summary_key = _first_text(presentation.get("summary_i18n_key")) or "pending_actions.runtime.action_approval_summary"
    waiting_key = _first_text(presentation.get("waiting_i18n_key")) or summary_key
    return {
        "title": title,
        "title_i18n": {"key": title_key, "params": params},
        "summary": summary,
        "summary_i18n": {"key": summary_key, "params": params},
        "waiting_i18n": {"key": waiting_key, "params": params},
        "params": params,
    }


def _pending_action_domain_matches(action: Dict[str, Any], domain_ref: Dict[str, Any]) -> bool:
    candidate = _mapping(action.get("domain_ref"))
    if not candidate:
        return False
    for key, value in domain_ref.items():
        observed = candidate.get(key)
        if key == "consent_grant_revision":
            # Yjs represents JSON numbers as doubles. Compare the exact revision.
            if type(observed) not in (int, float) or observed != value:
                return False
        elif str(observed or "") != str(value or ""):
            return False
    return True


def _pending_action_approval(action: Dict[str, Any], action_risk: Dict[str, Any]) -> Dict[str, Any] | None:
    if str(action.get("status") or "").strip().lower() != "responded":
        return None
    response = _mapping(action.get("response"))
    resource_approval = (response.get("response_action_id") == "approve_resource"
                         and bool(_mapping(action.get("domain_ref")).get("intent_digest")))
    approval = {
        "status": "approve" if resource_approval else response.get("response_action_id"),
        "resource_approval": resource_approval,
        "pending_action_id": action.get("id"),
        "risk_class": str(action_risk.get("risk_class") or "").strip(),
        "responder": response.get("responder"),
        "responded_at": response.get("responded_at"),
    }
    if _approval_allows_runtime_action(approval, action_risk):
        return approval
    return None


def _approval_actor_ref(approval: Mapping[str, Any]) -> str:
    responder = _mapping(approval.get("responder"))
    explicit = _first_text(
        responder.get("ref"),
        approval.get("approved_by"),
        responder.get("actor_ref"),
    )
    if explicit:
        return explicit if ":" in explicit else f"user:{explicit}"
    kind = _first_text(responder.get("kind"), responder.get("type"), "user")
    identifier = _first_text(
        responder.get("user_id"),
        responder.get("actor_id"),
        responder.get("id"),
    )
    return f"{kind}:{identifier}" if identifier else "user:approved-operator"


async def _materialize_approved_application_grant(
    *,
    application_gate: Mapping[str, Any],
    approval: Mapping[str, Any],
    ctx: AgentContext | None,
) -> Dict[str, Any]:
    decision = _mapping(application_gate.get("decision"))
    verified = _mapping(application_gate.get("context"))
    reason = str(decision.get("reason_code") or "").strip()
    application_id = _first_text(verified.get("application_id"))
    release_digest = _first_text(verified.get("release_digest"))
    profile_digest = _first_text(verified.get("permission_profile_digest"))
    subject_ref = _first_text(verified.get("subject_ref"))
    permission_id = _first_text(verified.get("permission_id"))
    approval_id = _first_text(approval.get("pending_action_id"), approval.get("approval_id"))
    resource_ref = _first_text(verified.get("consent_resource_ref")) or None
    intent_digest = _first_text(verified.get("intent_digest")) or None
    expires_at = None
    issuer_ref = _approval_actor_ref(approval)
    if resource_ref:
        responder = _mapping(approval.get("responder"))
        responded_at = approval.get("responded_at")
        if (reason not in {"application_grant_missing", "permission_not_granted", "resource_scope_required", "resource_scope_mismatch"}
                or not intent_digest or responder.get("verified") is not True or responder.get("actor") != subject_ref
                or not isinstance(responded_at, (int, float)) or not math.isfinite(responded_at)):
            return {}
        deadline = responded_at + 600
        if deadline <= time.time():
            return {}
        if approval.get("resource_approval") is True:
            intent_digest = None
        else:
            expires_at = datetime.fromtimestamp(deadline, timezone.utc).isoformat()
        issuer_ref = subject_ref
    elif reason != "application_grant_missing":
        return {}
    if not all(
        (
            application_id,
            release_digest,
            profile_digest,
            subject_ref,
            permission_id,
            approval_id,
        )
    ):
        return {}
    effective_ctx = ctx or get_ctx()
    paths = getattr(effective_ctx, "paths", None)
    state_dir_getter = getattr(paths, "state_dir", None)
    state_dir = getattr(effective_ctx, "authority_state_dir", None)
    if not state_dir and callable(state_dir_getter):
        state_dir = state_dir_getter()
    if not state_dir:
        return {}
    from adaos.services.applications.access_management import (
        ApplicationAccessManagementService,
    )
    from adaos.services.applications.runtime import get_application_service

    management = ApplicationAccessManagementService(
        get_application_service(Path(state_dir))
    )
    grant = await asyncio.to_thread(
        management.approve_missing_runtime_grant,
        application_id=application_id,
        release_digest=release_digest,
        permission_profile_digest=profile_digest,
        subject_ref=subject_ref,
        permission_id=permission_id,
        approval_id=approval_id,
        issuer_ref=issuer_ref,
        runtime_root_ref=verified.get("runtime_root_ref") or "workspace",
        resource_ref=resource_ref,
        intent_digest=intent_digest if resource_ref else None,
        expires_at=expires_at,
        source_grant_id=verified.get("consent_grant_id"),
        source_grant_revision=verified.get("consent_grant_revision"),
        app_capability=verified.get("app_capability"),
    )
    return grant.to_dict()


async def _find_runtime_action_pending_action(
    *,
    webspace_id: str,
    action_id: str,
    domain_ref: Dict[str, Any],
) -> Dict[str, Any] | None:
    try:
        snapshot = await list_pending_actions_async(webspace_id=webspace_id, include_terminal=True)
    except Exception:
        _log.debug("failed to inspect runtime action pending actions", exc_info=True)
        return None
    by_id = _mapping(snapshot.get("by_id"))
    direct = _mapping(by_id.get(action_id))
    if direct and _pending_action_domain_matches(direct, domain_ref):
        return direct
    for item in by_id.values():
        candidate = _mapping(item)
        if str(candidate.get("kind") or "") != _RUNTIME_ACTION_APPROVAL_KIND:
            continue
        if _pending_action_domain_matches(candidate, domain_ref):
            return candidate
    return None


async def _ensure_runtime_action_pending_action(
    *,
    body: "ToolCall",
    skill_name: str,
    public_tool: str,
    payload: Dict[str, Any],
    action_risk: Dict[str, Any],
    target_node_id: str,
    local_node_id: str,
    approval_scope: Mapping[str, Any] | None = None,
    ctx: AgentContext | None = None,
) -> Dict[str, Any]:
    # The browser keeps the active webspace in the trusted call context.  Many
    # provider tools have no webspace argument of their own; dropping the
    # context here publishes an approval into the process default webspace and
    # makes an approval performed in the Application UI impossible to observe
    # on retry.
    webspace_id = _resolve_tool_webspace_id(payload, context=body.context)
    domain_ref = _runtime_action_domain_ref(
        body=body,
        skill_name=skill_name,
        public_tool=public_tool,
        payload=payload,
        action_risk=action_risk,
        target_node_id=target_node_id,
        local_node_id=local_node_id,
    )
    action_id = _runtime_action_pending_action_id(domain_ref)
    existing = await _find_runtime_action_pending_action(
        webspace_id=webspace_id,
        action_id=action_id,
        domain_ref=domain_ref,
    )
    if existing:
        return existing
    risk_class = str(action_risk.get("risk_class") or "runtime").strip() or "runtime"
    tool_name = str(body.tool or "").strip()
    presentation = _runtime_action_approval_presentation(
        approval_scope,
        payload,
        tool_name=tool_name,
        risk_class=risk_class,
    )
    verified_application = _mapping(
        _mapping(body.context).get("_verified_application_access")
    )
    application_id = _first_text(verified_application.get("application_id"))
    subject_ref = _first_text(verified_application.get("subject_ref"))
    resource_consent = bool(domain_ref.get("approval_mode"))
    permission_choices = [
        {"id": "approve", "label": "Allow once", "label_i18n": {"key": "pending_actions.permissions.allow_once"}},
        {"id": "refuse", "label": "Don't allow", "label_i18n": {"key": "pending_actions.permissions.deny"}},
    ]
    if domain_ref.get("approval_mode") == "folder_read":
        permission_choices.insert(1, {
            "id": "approve_resource", "label": "Allow this folder", "label_i18n": {"key": "pending_actions.permissions.allow_folder"},
        })
    try:
        return await publish_pending_action_async(
            ctx=ctx or get_ctx(),
            webspace_id=webspace_id,
            action_id=action_id,
            kind=_RUNTIME_ACTION_APPROVAL_KIND,
            title=presentation["title"],
            title_i18n=presentation["title_i18n"],
            summary=presentation["summary"],
            summary_i18n=presentation["summary_i18n"],
            # A bounded human-authored purpose distinguishes different frozen
            # requests without exposing arbitrary arguments or credentials.
            request_text=_first_text(
                payload.get("target_label"), _mapping(payload.get("settings")).get("goal")
            )[:240],
            producer={"type": "system", "system_id": "tool_bridge"},
            owner_scope=_without_empty({"webspace_id": webspace_id, "node_id": local_node_id}),
            domain_ref=domain_ref,
            allowed_actions=permission_choices if resource_consent else ["approve", "refuse", "postpone"],
            default_text_binding=False,
            response_route={
                "type": "event",
                "topic": _RUNTIME_ACTION_APPROVAL_RESPONSE_TOPIC,
                "target": {"type": "system", "system_id": "tool_bridge"},
            },
            metadata={
                "source": "tool_bridge",
                "action_risk": action_risk,
                "approval_contract": _approval_contract(),
                "application_access": verified_application,
                "routes": _without_empty(
                    {
                        "application": (
                            f"applications://{application_id}/access"
                            if application_id
                            else "applications://permissions"
                        ),
                        "user": (
                            f"applications://users-access/{subject_ref}"
                            if subject_ref
                            else "applications://users-access"
                        ),
                        "trusted_device": "pending-actions://trusted-device",
                    }
                ),
                "channel_affordances": {
                    "chat": "keyboard",
                    "telegram": "inline_keyboard",
                    "voice": "trusted_device_handoff",
                    "voice_text": "This action needs confirmation on a trusted device.",
                    "voice_text_i18n_key": "runtime.application_approval.voice_handoff",
                },
            },
        )
    except (ValueError, RuntimeError) as exc:
        if not str(exc).endswith(f"pending action already exists: {action_id}"):
            raise
        existing = await _find_runtime_action_pending_action(
            webspace_id=webspace_id,
            action_id=action_id,
            domain_ref=domain_ref,
        )
        if existing:
            return existing
        raise


async def _enforce_runtime_action_gate(
    *,
    body: "ToolCall",
    skill_name: str,
    public_tool: str,
    payload: Dict[str, Any],
    target_node_id: str = "",
    local_node_id: str = "",
    forced_side_effect_class: str = "",
    approval_scope: Mapping[str, Any] | None = None,
    application_access: Mapping[str, Any] | None = None,
    ctx: AgentContext | None = None,
    strict_application: bool = False,
) -> Dict[str, Any]:
    local_resource = _runtime_action_targets_local_resource(approval_scope, payload)
    action_risk = _runtime_action_risk(
        body=body,
        skill_name=skill_name,
        public_tool=public_tool,
        payload=payload,
        target_node_id=target_node_id,
        local_node_id=local_node_id,
        forced_side_effect_class="local_write" if local_resource else forced_side_effect_class,
    )
    application_gate = dict(application_access or {})
    application_decision = _mapping(application_gate.get("decision"))
    if application_decision:
        decision = str(application_decision.get("decision") or "").strip()
        if decision == "allow":
            return {
                **action_risk,
                "approval": {
                    "status": "approve",
                    "source": "application_grant",
                    "approval_id": application_decision.get("approval_id"),
                    "grant_id": application_decision.get("grant_id"),
                    "permission_id": application_decision.get("permission_id"),
                    "application_id": application_decision.get("application_id"),
                },
                "application_access": application_gate,
            }
        if decision == "deny":
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "application_access_denied",
                    "application_id": application_decision.get("application_id"),
                    "permission_id": application_decision.get("permission_id"),
                    "reason": application_decision.get("reason_code"),
                    "policy_explanation": application_decision.get("policy_explanation"),
                    "technical_detail": {"tool": str(body.tool or "")},
                },
            )
    if not _runtime_action_gate_enabled() or (
        not bool(action_risk.get("approval_required")) and not application_decision
    ):
        return action_risk
    verified_application = _mapping(_mapping(body.context).get("_verified_application_access"))
    if verified_application:
        scope = dict(approval_scope or {})
        scope["application_access"] = verified_application
        approval_scope = scope
    grant_ref = _runtime_action_grant_ref(approval_scope, payload)
    if verified_application.get("durable_approval_allowed") is False:
        grant_ref = None
    grant_binding = {
        key: verified_application[key]
        for key in (
            "application_id",
            "release_digest",
            "permission_profile_digest",
            "subject_ref",
            "holder_ref",
            "runtime_root_ref",
        )
        if verified_application.get(key) and (key != "runtime_root_ref" or verified_application[key] != "workspace")
    }
    if grant_ref and not strict_application:
        grant = await asyncio.to_thread(
            find_runtime_action_grant,
            ctx or get_ctx(),
            **{
                key: grant_ref[key]
                for key in ("subject", "scope", "resource", "webspace_id")
            },
            binding=grant_binding,
        )
        if grant:
            return {
                **action_risk,
                "approval": {
                    "status": "approve",
                    "source": "durable_grant",
                    "approval_id": grant["id"],
                    "approved_by": grant.get("approved_by"),
                    "scope": grant.get("scope"),
                    "resource": grant.get("resource"),
                },
            }
    for approval in (() if strict_application else _approval_sources(payload, body.context)):
        if _approval_allows_runtime_action(approval, action_risk):
            accepted = {k: v for k, v in approval.items() if k != "secret"}
            if grant_ref:
                grant = await asyncio.to_thread(
                    remember_runtime_action_grant,
                    ctx or get_ctx(),
                    **grant_ref,
                    approval_id=_first_text(approval.get("approval_id")),
                    approved_by=_approval_identity(approval),
                    binding=grant_binding,
                )
                accepted["durable_grant_id"] = grant["id"]
            return {**action_risk, "approval": accepted}
    operator_approval = None if grant_ref or strict_application else _runtime_operator_ui_approval(
        payload=payload,
        context=body.context,
        action_risk=action_risk,
    )
    if operator_approval:
        return {**action_risk, "approval": operator_approval}
    pending_action: Dict[str, Any] = {}
    pending_action_error = ""
    try:
        pending_action = await _ensure_runtime_action_pending_action(
            body=body,
            skill_name=skill_name,
            public_tool=public_tool,
            payload=payload,
            action_risk=action_risk,
            target_node_id=target_node_id,
            local_node_id=local_node_id,
            approval_scope=approval_scope,
            ctx=ctx,
        )
        approval = _pending_action_approval(pending_action, action_risk)
        if approval:
            pending_reason = str(application_decision.get("reason_code") or "")
            if application_decision:
                if pending_reason == "application_grant_missing" or verified_application.get("consent_resource_ref"):
                    application_grant = await _materialize_approved_application_grant(
                        application_gate=application_gate,
                        approval=approval,
                        ctx=ctx,
                    )
                    if application_grant:
                        approval = {
                            **approval,
                            "source": "application_pending_action",
                            "application_grant_id": application_grant.get("grant_id"),
                        }
                    else:
                        approval = None
                elif pending_reason not in {
                    "permission_not_granted",
                    "guardian_approval_required",
                    "device_trust_required",
                    "session_trust_required",
                }:
                    approval = None
        if approval:
            if grant_ref:
                grant = await asyncio.to_thread(
                    remember_runtime_action_grant,
                    ctx or get_ctx(),
                    **grant_ref,
                    approval_id=_first_text(approval.get("pending_action_id")),
                    approved_by=_approval_identity(approval),
                    binding=grant_binding,
                )
                approval = {**approval, "durable_grant_id": grant["id"]}
            return {**action_risk, "approval": approval}
    except Exception as exc:
        pending_action_error = f"{type(exc).__name__}: {exc}"
        _log.warning("failed to publish runtime action approval pending action tool=%s", body.tool, exc_info=True)
    raise HTTPException(
        status_code=403,
        detail={
            "error": "application_approval_required" if application_decision else "action_approval_required",
            "application_id": application_decision.get("application_id"),
            "permission_id": application_decision.get("permission_id"),
            "reason": application_decision.get("reason_code"),
            "policy_explanation": application_decision.get("policy_explanation"),
            "tool": str(body.tool or ""),
            "action_risk": action_risk,
            "pending_action_id": str(pending_action.get("id") or ""),
            "pending_action_status": str(pending_action.get("status") or ""),
            "approval_contract": _approval_contract(),
            "human_message": _runtime_action_approval_presentation(
                approval_scope,
                payload,
                tool_name=str(body.tool or ""),
                risk_class=str(action_risk.get("risk_class") or "runtime"),
            )["summary"],
            "human_message_i18n": _runtime_action_approval_presentation(
                approval_scope,
                payload,
                tool_name=str(body.tool or ""),
                risk_class=str(action_risk.get("risk_class") or "runtime"),
            )["waiting_i18n"],
            **({"pending_action_error": pending_action_error} if pending_action_error else {}),
        },
    )


def _readonly_snapshot_rpc_timeout_s(requested_timeout: float | None) -> float | None:
    if requested_timeout is not None:
        return requested_timeout
    raw = str(os.getenv("ADAOS_TOOL_BRIDGE_READONLY_SNAPSHOT_RPC_TIMEOUT_S") or "8").strip()
    try:
        value = float(raw)
    except Exception:
        value = 8.0
    if value <= 0.0:
        return None
    return max(1.0, min(value, 30.0))


def _tool_call_max_timeout_s() -> float:
    raw = str(os.getenv("ADAOS_TOOL_CALL_MAX_TIMEOUT_S") or "600").strip()
    try:
        value = float(raw)
    except Exception:
        value = 600.0
    return max(30.0, min(value, 3600.0))


def _bounded_tool_call_timeout_s(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except Exception:
        return None
    if parsed <= 0.0:
        return None
    return max(1.0, min(parsed, _tool_call_max_timeout_s()))


def _request_tool_call_timeout_s(body: "ToolCall", request: Request) -> float | None:
    timeout_s = _bounded_tool_call_timeout_s(body.timeout)
    if timeout_s is not None:
        return timeout_s
    try:
        raw_ms = str(request.headers.get("X-AdaOS-Timeout-Ms") or "").strip()
    except Exception:
        raw_ms = ""
    if raw_ms:
        try:
            parsed_ms = float(raw_ms)
        except Exception:
            parsed_ms = 0.0
        if parsed_ms > 0.0:
            timeout_s = _bounded_tool_call_timeout_s(parsed_ms / 1000.0)
            if timeout_s is not None:
                return timeout_s
    try:
        raw_s = str(request.headers.get("X-AdaOS-Timeout-S") or "").strip()
    except Exception:
        raw_s = ""
    return _bounded_tool_call_timeout_s(raw_s) if raw_s else None


def _debug_autosync_enabled() -> bool:
    """Return whether legacy workspace source autosync was explicitly enabled.

    Debug logging is an observability setting, not a runtime mutation policy.
    Historically ``ADAOS_LOG_LEVEL=DEBUG`` also enabled this path, causing
    every mutating tool call to contend for the per-skill workspace lock and
    potentially rebuild its runtime.  Production-like development nodes often
    use DEBUG logging, so the implicit coupling could turn ordinary navigation
    into a minute-long lock queue.  Keep the compatibility rail available, but
    require an explicit opt-in.
    """
    raw = str(os.getenv("ADAOS_TOOL_BRIDGE_WORKSPACE_AUTOSYNC") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _should_autosync_workspace_runtime(
    *, tool_name: str, declared_read_only: bool = False
) -> bool:
    if not _debug_autosync_enabled():
        return False
    # The resolved manifest is authoritative. Name heuristics only exist for
    # legacy calls that do not carry a declared contract; a provider may use a
    # logical entrypoint such as ``portable_list_messages`` which is read-only
    # even though its prefix is not in the legacy vocabulary. Re-syncing such
    # calls serializes independent provider reads behind the workspace lock.
    if declared_read_only:
        return False
    if _is_readonly_snapshot_tool(tool_name):
        return False
    full_name = str(tool_name or "").strip()
    if full_name.startswith(_WORKSPACE_AUTOSYNC_EXEMPT_TOOL_PREFIXES):
        return False
    public_tool = full_name.split(":", 1)[-1]
    if _looks_readonly_tool(public_tool) or _looks_ui_navigation_tool(full_name, public_tool):
        return False
    return True


def _workspace_runtime_guard_required(
    ctx: AgentContext,
    skill_name: str,
    *,
    tool_name: str,
    declared_read_only: bool = False,
) -> bool:
    if not _should_autosync_workspace_runtime(
        tool_name=tool_name,
        declared_read_only=declared_read_only,
    ):
        return False
    return _workspace_skill_source_exists(ctx, skill_name)


def _workspace_runtime_sync_recent(skill_name: str) -> bool:
    if _WORKSPACE_RUNTIME_SYNC_MIN_INTERVAL_S <= 0.0:
        return False
    last_at = float(_WORKSPACE_RUNTIME_LAST_SYNC_AT.get(str(skill_name or "").strip()) or 0.0)
    return last_at > 0.0 and time.monotonic() - last_at < _WORKSPACE_RUNTIME_SYNC_MIN_INTERVAL_S


def _mark_workspace_runtime_sync_attempt(skill_name: str) -> None:
    if _WORKSPACE_RUNTIME_SYNC_MIN_INTERVAL_S <= 0.0:
        return
    _WORKSPACE_RUNTIME_LAST_SYNC_AT[str(skill_name or "").strip()] = time.monotonic()


def _dev_runtime_sync_key(skill_name: str) -> str:
    return f"dev:{str(skill_name or '').strip()}"


def _repo_workspace_skill_dir(ctx: AgentContext, skill_name: str) -> Path | None:
    try:
        repo_root_attr = getattr(ctx.paths, "repo_root", None)
        repo_root = repo_root_attr() if callable(repo_root_attr) else repo_root_attr
        if not repo_root:
            return None
        candidate = Path(repo_root).expanduser().resolve() / ".adaos" / "workspace" / "skills" / skill_name
        if candidate.exists():
            return candidate
    except Exception:
        return None
    return None


def _workspace_skill_source_exists(ctx: AgentContext, skill_name: str) -> bool:
    try:
        workspace_root = ctx.paths.skills_workspace_dir()
        root = workspace_root() if callable(workspace_root) else workspace_root
        candidate = Path(root).expanduser().resolve() / skill_name
        if candidate.exists():
            return True
    except Exception:
        pass
    return _repo_workspace_skill_dir(ctx, skill_name) is not None


def _dev_skill_source_exists(ctx: AgentContext, skill_name: str) -> bool:
    try:
        dev_root_attr = getattr(ctx.paths, "dev_skills_dir", None)
        dev_root = dev_root_attr() if callable(dev_root_attr) else dev_root_attr
        if not dev_root:
            return False
        candidate = Path(dev_root).expanduser().resolve() / skill_name
        return candidate.exists() and any(candidate.iterdir())
    except Exception:
        return False


def _implicit_dev_runtime_available(ctx: AgentContext, mgr: SkillManager, skill_name: str) -> bool:
    if _dev_skill_source_exists(ctx, skill_name):
        return True
    try:
        mgr.dev_runtime_status(skill_name)
    except RuntimeError as exc:
        if "no versions installed" in str(exc).lower():
            return False
        return True
    except Exception:
        return True
    return True


def _runtime_ready(mgr: SkillManager, skill_name: str) -> bool:
    try:
        status = mgr.runtime_status(skill_name)
    except Exception:
        return False
    if not bool(status.get("ready")):
        return False
    manifest_path = Path(str(status.get("resolved_manifest") or ""))
    if not manifest_path.exists():
        return False
    runtime_skill_root = manifest_path.parent / "src" / "skills" / skill_name
    return runtime_skill_root.exists() and any(runtime_skill_root.iterdir())


def _runtime_repair_target(mgr: SkillManager, skill_name: str) -> tuple[str | None, str | None]:
    try:
        status = mgr.runtime_status(skill_name)
    except Exception:
        return None, None
    slot = str(status.get("pending_slot") or "").strip().upper() or None
    version = str(status.get("pending_version") or "").strip() or None
    return version, slot


def _resolve_tool_webspace_id(
    payload: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> str:
    meta = payload.get("_meta") if isinstance(payload.get("_meta"), Mapping) else {}
    request_context = context if isinstance(context, Mapping) else {}
    token = str(
        payload.get("webspace_id")
        or meta.get("webspace_id")
        or request_context.get("webspace_id")
        or ""
    ).strip()
    return token or default_webspace_id()


def _dev_application_project_ref(body: "ToolCall", ctx: AgentContext) -> str | None:
    """Resolve the DEV Project from the server-owned webspace selection.

    Tool arguments and request context are caller-controlled, so neither may
    select one of several Projects that share a component.  The workspace
    index is the local authority for the current DEV scenario.  Builder uses
    the same stable id for an application's Project and owned scenario; the
    Project ownership check still verifies that it owns the executing skill.
    """

    webspace_id = _resolve_tool_webspace_id(body.arguments or {}, context=body.context)
    try:
        from adaos.services.workspaces import index as workspace_index

        manifest = workspace_index.get_workspace(webspace_id)
        if manifest is None or not bool(getattr(manifest, "is_dev", False)):
            return None
        scenario_id = str(
            getattr(manifest, "current_scenario_overlay", None)
            or getattr(manifest, "home_scenario", None)
            or ""
        ).strip()
        projects_dir = getattr(getattr(ctx, "paths", None), "dev_projects_dir", None)
        if not scenario_id or not callable(projects_dir):
            return None
        project_manifest = Path(projects_dir()) / scenario_id / "project.yaml"
        if not project_manifest.is_file():
            return None
        return f"project:{scenario_id}"
    except Exception:
        _log.debug(
            "failed to resolve DEV Application Project from webspace=%s",
            webspace_id,
            exc_info=True,
        )
        return None


def _resolve_target_node_id(
    payload: Dict[str, Any],
    *,
    local_node_id: str = "",
) -> str:
    meta = payload.get("_meta") if isinstance(payload.get("_meta"), dict) else {}
    target_node_id = node_identity_token(
        payload.get("target_node_id")
        or payload.get("node_id")
        or meta.get("target_node_id")
        or meta.get("node_target_id")
        or ""
    )
    local_token = node_identity_token(local_node_id)
    if local_token and target_node_id.lower() in {"local", "self", "current", "current_node", "home"}:
        return local_token
    return target_node_id


def _is_loopback_base_url(base_url: str | None) -> bool:
    text = str(base_url or "").strip()
    if not text:
        return False
    try:
        parsed = urlparse(text)
        host = str(parsed.hostname or "").strip().lower()
    except Exception:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def _is_readonly_snapshot_tool(tool_name: str) -> bool:
    token = str(tool_name or "").strip()
    public_tool = token.rsplit(":", 1)[-1].rsplit(".", 1)[-1]
    return _looks_readonly_tool(public_tool)


def _target_snapshot_unavailable_response(
    *,
    tool_name: str,
    target_node_id: str,
    reason: str,
    retryable: bool = True,
    retry_after_s: float | None = None,
    cached: bool = False,
) -> Dict[str, Any]:
    payload = {
        "ok": False,
        "degraded": True,
        "unavailable": True,
        "source": "hub_tool_bridge",
        "error": "target_member_unavailable",
        "reason": reason,
        "tool": str(tool_name or ""),
        "target_node_id": str(target_node_id or ""),
        "retryable": bool(retryable),
        "updated_at": time.time(),
        "summary": {
            "value": "unavailable",
            "status": "degraded",
            "label": "Target member snapshot",
            "description": reason,
            "selected_node_id": str(target_node_id or ""),
        },
    }
    if retry_after_s is not None:
        payload["retry_after_s"] = max(0.0, float(retry_after_s))
    if cached:
        payload["cached"] = True
    return {"ok": True, "degraded": True, "result": payload}


def _snapshot_unavailable_cache_key(*, tool_name: str, target_node_id: str, webspace_id: str) -> str:
    return "\0".join([str(tool_name or ""), str(target_node_id or ""), str(webspace_id or "")])


def _snapshot_unavailable_cache_get(*, tool_name: str, target_node_id: str, webspace_id: str) -> Dict[str, Any] | None:
    if _SNAPSHOT_UNAVAILABLE_TTL_S <= 0.0:
        return None
    key = _snapshot_unavailable_cache_key(
        tool_name=tool_name,
        target_node_id=target_node_id,
        webspace_id=webspace_id,
    )
    now = time.time()
    with _SNAPSHOT_UNAVAILABLE_CACHE_LOCK:
        item = _SNAPSHOT_UNAVAILABLE_CACHE.get(key)
        if not item:
            return None
        expires_at, payload = item
        if expires_at <= now:
            _SNAPSHOT_UNAVAILABLE_CACHE.pop(key, None)
            return None
        cached_payload = copy.deepcopy(payload)
    result = cached_payload.get("result") if isinstance(cached_payload.get("result"), dict) else {}
    result["cached"] = True
    result["retry_after_s"] = round(max(0.0, float(expires_at) - now), 3)
    cached_payload["result"] = result
    cached_payload["degraded"] = True
    return cached_payload


def _snapshot_unavailable_cache_set(
    payload: Dict[str, Any],
    *,
    tool_name: str,
    target_node_id: str,
    webspace_id: str,
) -> Dict[str, Any]:
    if _SNAPSHOT_UNAVAILABLE_TTL_S <= 0.0:
        return payload
    key = _snapshot_unavailable_cache_key(
        tool_name=tool_name,
        target_node_id=target_node_id,
        webspace_id=webspace_id,
    )
    with _SNAPSHOT_UNAVAILABLE_CACHE_LOCK:
        _SNAPSHOT_UNAVAILABLE_CACHE[key] = (
            time.time() + _SNAPSHOT_UNAVAILABLE_TTL_S,
            copy.deepcopy(payload),
        )
    return payload


def _snapshot_unavailable_cache_clear(*, tool_name: str, target_node_id: str, webspace_id: str) -> None:
    key = _snapshot_unavailable_cache_key(
        tool_name=tool_name,
        target_node_id=target_node_id,
        webspace_id=webspace_id,
    )
    with _SNAPSHOT_UNAVAILABLE_CACHE_LOCK:
        _SNAPSHOT_UNAVAILABLE_CACHE.pop(key, None)


def _snapshot_unavailable_response_cached(
    *,
    tool_name: str,
    target_node_id: str,
    webspace_id: str,
    reason: str,
    retryable: bool = True,
) -> Dict[str, Any]:
    payload = _target_snapshot_unavailable_response(
        tool_name=tool_name,
        target_node_id=target_node_id,
        reason=reason,
        retryable=retryable,
        retry_after_s=_SNAPSHOT_UNAVAILABLE_TTL_S if _SNAPSHOT_UNAVAILABLE_TTL_S > 0.0 else None,
    )
    return _snapshot_unavailable_cache_set(
        payload,
        tool_name=tool_name,
        target_node_id=target_node_id,
        webspace_id=webspace_id,
    )


def _should_proxy_tool_call_to_target(
    *,
    conf: Any,
    tool_name: str,
    target_node_id: str,
    local_node_id: str,
) -> bool:
    if str(getattr(conf, "role", "") or "").strip().lower() != "hub":
        return False
    if not target_node_id or node_identities_match(target_node_id, local_node_id):
        return False
    tool_token = str(tool_name or "").strip()
    # Member projections and membership changes belong to the hub, including
    # unlinking offline members whose own runtime cannot receive this call.
    if tool_token in _HUB_LOCAL_TOOL_NAMES or any(tool_token.startswith(prefix) for prefix in _HUB_LOCAL_TOOL_PREFIXES):
        return False
    return True


async def _proxy_tool_call_to_node(
    *,
    conf: Any,
    request: Request,
    body: "ToolCall",
    payload: Dict[str, Any],
    target_node_id: str,
) -> Dict[str, Any]:
    if current_caller_scope() is not None:
        raise HTTPException(status_code=403, detail="scoped_caller_forwarding_not_supported")
    directory = get_directory()
    link_manager = get_hub_link_manager()
    webspace_id = _resolve_tool_webspace_id(payload)
    readonly_snapshot = _is_readonly_snapshot_tool(body.tool)
    link_connected = bool(target_node_id and link_manager.is_connected(target_node_id))
    if readonly_snapshot:
        cached = _snapshot_unavailable_cache_get(
            tool_name=body.tool,
            target_node_id=target_node_id,
            webspace_id=webspace_id,
        )
        if cached is not None:
            return cached
    rpc_timeout = _readonly_snapshot_rpc_timeout_s(body.timeout) if readonly_snapshot else body.timeout
    rpc_error: Exception | None = None
    if link_connected:
        try:
            res = await link_manager.rpc_tools_call(
                target_node_id,
                tool=body.tool,
                arguments=payload,
                timeout=rpc_timeout,
                dev=body.dev,
                intent=body.intent,
                request_id=body.request_id,
                idempotency_key=_tool_call_idempotency_key(body, request) or None,
                caller=(current_caller().to_dict() if current_caller() is not None else None),
            )
            if readonly_snapshot:
                _snapshot_unavailable_cache_clear(
                    tool_name=body.tool,
                    target_node_id=target_node_id,
                    webspace_id=webspace_id,
                )
            return {"ok": True, "result": res}
        except Exception as exc:
            rpc_error = exc
            _log.debug("rpc tool proxy failed target_node_id=%s tool=%s", target_node_id, body.tool, exc_info=True)
    base_url = directory.get_node_base_url(target_node_id)
    if _is_loopback_base_url(base_url):
        if readonly_snapshot:
            reason = (
                f"member link rpc failed: {type(rpc_error).__name__}: {rpc_error}"
                if rpc_error is not None
                else "member base_url is loopback-only and the live member link is unavailable"
            )
            return _snapshot_unavailable_response_cached(
                tool_name=body.tool,
                target_node_id=target_node_id,
                webspace_id=webspace_id,
                reason=reason,
            )
        if rpc_error is not None:
            raise HTTPException(status_code=502, detail=f"member link rpc failed: {type(rpc_error).__name__}: {rpc_error}")
        raise HTTPException(status_code=503, detail="member base_url is loopback-only and the live member link is unavailable")
    if not base_url:
        if readonly_snapshot:
            reason = (
                f"member link rpc failed: {type(rpc_error).__name__}: {rpc_error}"
                if rpc_error is not None
                else "no base_url or p2p link for target node"
            )
            return _snapshot_unavailable_response_cached(
                tool_name=body.tool,
                target_node_id=target_node_id,
                webspace_id=webspace_id,
                reason=reason,
            )
        if rpc_error is not None:
            raise HTTPException(status_code=502, detail=f"member link rpc failed: {type(rpc_error).__name__}: {rpc_error}")
        raise HTTPException(status_code=503, detail="no base_url or p2p link for target node")
    forward = _tool_call_forward_payload(body, payload)
    token = conf.token or request.headers.get("X-AdaOS-Token") or "dev-local-token"
    try:
        r = await anyio.to_thread.run_sync(
            lambda: requests.post(
                f"{base_url.rstrip('/')}/api/tools/call",
                json=forward,
                headers={"X-AdaOS-Token": token, "Content-Type": "application/json"},
                timeout=(body.timeout or 10) + 2,
            )
        )
    except Exception as pe:
        if readonly_snapshot:
            return _snapshot_unavailable_response_cached(
                tool_name=body.tool,
                target_node_id=target_node_id,
                webspace_id=webspace_id,
                reason=f"proxy failed: {pe}",
            )
        raise HTTPException(status_code=502, detail=f"proxy failed: {pe}")
    if r.status_code != 200:
        if readonly_snapshot:
            return _snapshot_unavailable_response_cached(
                tool_name=body.tool,
                target_node_id=target_node_id,
                webspace_id=webspace_id,
                reason=f"proxy returned HTTP {r.status_code}: {r.text[:300]}",
            )
        raise HTTPException(status_code=r.status_code, detail=r.text)
    try:
        return r.json()
    except Exception:
        raise HTTPException(status_code=502, detail="invalid JSON from proxied node")


def _maybe_sync_workspace_runtime(ctx: AgentContext, mgr: SkillManager, skill_name: str) -> None:
    if not _debug_autosync_enabled():
        return
    if not _workspace_skill_source_exists(ctx, skill_name):
        return
    try:
        from adaos.services.project_deployment.materialization import (
            active_project_component,
        )

        if active_project_component(ctx, f"skill:{skill_name}"):
            return
    except Exception:
        _log.debug(
            "project component ownership probe failed for skill=%s",
            skill_name,
            exc_info=True,
        )
    if _workspace_runtime_sync_recent(skill_name):
        return
    if not _runtime_ready(mgr, skill_name):
        return
    _mark_workspace_runtime_sync_attempt(skill_name)
    try:
        result = mgr.runtime_update(skill_name, space="workspace")
    except Exception:
        _log.debug("workspace runtime_update failed for skill=%s", skill_name, exc_info=True)
        return
    if isinstance(result, dict) and result.get("ok") is False:
        _log.warning(
            "workspace runtime_update returned not ok for skill=%s reason=%s detail=%s",
            skill_name,
            result.get("reason"),
            result.get("error") or result.get("path") or result.get("source_path"),
        )
    elif isinstance(result, dict) and result.get("changed"):
        _log.info(
            "DEV runtime synchronized before tool preflight skill=%s version=%s slot=%s files=%d tools=%d",
            skill_name,
            result.get("version"),
            result.get("slot"),
            len(result.get("files") or []),
            len(result.get("tools_added") or []),
        )


def _maybe_sync_dev_runtime(ctx: AgentContext, mgr: SkillManager, skill_name: str) -> None:
    """Keep DEV execution and its preflight contract on the same source revision."""

    if not _dev_skill_source_exists(ctx, skill_name):
        return
    sync_key = _dev_runtime_sync_key(skill_name)
    with _workspace_runtime_lock(sync_key):
        if _workspace_runtime_sync_recent(sync_key):
            return
        _mark_workspace_runtime_sync_attempt(sync_key)
        try:
            mgr.dev_runtime_status(skill_name)
        except AttributeError:
            # Compatibility ports used by isolated tests and legacy managers
            # may expose only runtime_update.  Their existing update path
            # remains authoritative.
            pass
        except RuntimeError as exc:
            if "no versions installed" not in str(exc).lower():
                _log.warning(
                    "DEV runtime status failed for skill=%s",
                    skill_name,
                    exc_info=True,
                )
                return
            # A DEV page is allowed to execute the exact skill source declared
            # by that page.  Preparing the first slot here keeps contract
            # admission and execution on the same source, and prevents an
            # inactive runtime from being misclassified as an undeclared tool.
            try:
                slot = mgr.activate_dev_runtime(skill_name)
            except Exception:
                _log.warning(
                    "DEV runtime initial activation failed for skill=%s",
                    skill_name,
                    exc_info=True,
                )
                return
            _log.info(
                "DEV runtime activated before tool preflight skill=%s slot=%s",
                skill_name,
                slot,
            )
            return
        except Exception:
            _log.warning(
                "DEV runtime status failed for skill=%s",
                skill_name,
                exc_info=True,
            )
            return
        if not _dev_runtime_source_changed(ctx, skill_name):
            return
        try:
            result = mgr.runtime_update(skill_name, space="dev", notify_unchanged=False)
        except Exception:
            _log.warning("DEV runtime sync failed for skill=%s", skill_name, exc_info=True)
            return
    if isinstance(result, dict) and result.get("ok") is False:
        _log.warning(
            "DEV runtime sync returned not ok for skill=%s reason=%s detail=%s",
            skill_name,
            result.get("reason"),
            result.get("error") or result.get("path") or result.get("source_path"),
        )


def _dev_runtime_source_changed(ctx: AgentContext, skill_name: str) -> bool:
    """Return whether DEV source may be newer than its active runtime marker."""

    try:
        skills_root = Path(ctx.paths.dev_skills_dir()).expanduser().resolve()
        source_root = (skills_root / str(skill_name or "").strip()).resolve()
        marker = (
            skills_root / ".runtime" / str(skill_name or "").strip() / "current_runtime.json"
        ).resolve()
    except Exception:
        return True
    if not source_root.is_dir() or not marker.is_file():
        return True
    try:
        marker_mtime_ns = int(marker.stat().st_mtime_ns)
    except OSError:
        return True
    excluded = {".git", ".mypy_cache", ".pytest_cache", ".ruff_cache", "__pycache__"}
    try:
        for path in source_root.rglob("*"):
            try:
                relative = path.relative_to(source_root)
            except ValueError:
                return True
            if any(part in excluded for part in relative.parts) or not path.is_file():
                continue
            if int(path.stat().st_mtime_ns) > marker_mtime_ns:
                return True
    except OSError:
        return True
    return False


def _runtime_contract_diagnostics(mgr: SkillManager, skill_name: str, *, dev: bool) -> dict[str, Any]:
    runtime_space = "dev" if dev else "workspace"
    try:
        status = mgr.dev_runtime_status(skill_name) if dev else mgr.runtime_status(skill_name)
    except Exception as exc:
        return {
            "runtime_space": runtime_space,
            "runtime_status": "unavailable",
            "runtime_error": f"{type(exc).__name__}: {exc}",
        }
    return {
        "runtime_space": runtime_space,
        "runtime_status": "ready" if bool(status.get("ready", True)) else "not_ready",
        "runtime_version": str(status.get("version") or "").strip() or None,
        "runtime_slot": str(status.get("active_slot") or "").strip() or None,
        "resolved_manifest": str(status.get("resolved_manifest") or "").strip() or None,
    }


def _repair_workspace_runtime(
    ctx: AgentContext,
    mgr: SkillManager,
    skill_name: str,
    *,
    webspace_id: str,
) -> bool:
    if not _workspace_skill_source_exists(ctx, skill_name):
        return False
    with _workspace_runtime_lock(skill_name):
        try:
            result = mgr.runtime_update(skill_name, space="workspace")
            _mark_workspace_runtime_sync_attempt(skill_name)
        except Exception:
            _log.debug("workspace runtime_update repair failed for skill=%s", skill_name, exc_info=True)
        else:
            if isinstance(result, dict) and result.get("ok") is False:
                _log.warning(
                    "workspace runtime_update repair returned not ok for skill=%s reason=%s detail=%s",
                    skill_name,
                    result.get("reason"),
                    result.get("error") or result.get("path") or result.get("source_path"),
                )
        if _runtime_ready(mgr, skill_name):
            return True
        version, slot = _runtime_repair_target(mgr, skill_name)
        try:
            mgr.activate_for_space(skill_name, space="default", webspace_id=webspace_id, version=version, slot=slot)
            return True
        except Exception:
            _log.debug("workspace runtime activation repair failed for skill=%s", skill_name, exc_info=True)
            return False


class ToolCall(BaseModel):
    """
    Вызов инструмента навыка:
      tool: "<skill_name>:<public_tool_name>"
      arguments: {...}  # опционально
      context:   {...}  # опционально (резерв на будущее)
    """

    tool: str
    arguments: Dict[str, Any] | None = None
    context: Dict[str, Any] | None = None
    intent: Literal["read", "mutation"] | None = Field(
        default=None,
        description="Routing hint; the server verifies it against trusted tool metadata.",
    )
    timeout: float | None = Field(default=None)
    dev: bool = Field(default=False, description="Run tool from DEV workspace instead of installed runtime")
    idempotency_key: str | None = None
    request_id: str | None = None
    invocation_context_ref: str | None = Field(default=None, min_length=1, max_length=64)
    model_config = {"extra": "ignore"}


class LogicalLaunchContext(BaseModel):
    """Only launch claims and the existing reviewed action approval."""

    model_config = {"extra": "forbid", "strict": True}
    webspace_id: str = Field(min_length=1, max_length=200)
    scenario_id: str | None = Field(default=None, min_length=1, max_length=200)
    projection_generation: str | None = Field(default=None, min_length=1, max_length=200)
    application_id: str | None = Field(default=None, min_length=1, max_length=200)
    application_release_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    action_approval: Dict[str, Any] | None = None


class LogicalCapabilityCall(BaseModel):
    """An explicit, versioned logical call; never a compatibility ToolCall."""

    model_config = {"extra": "forbid", "strict": True}
    schema_id: Literal["adaos.invocation.capability_call.v1"] = Field(alias="schema")
    group_id: str | None = Field(default=None, min_length=1, max_length=500)
    capability_ref: str = Field(pattern=r"^capability:[A-Za-z0-9][A-Za-z0-9._:/-]{0,254}$")
    operation_id: str = Field(min_length=1, max_length=200, pattern=r"^[a-z][a-z0-9_.-]*$")
    requirement_ref: str | None = Field(default=None, pattern=r"^requirement:[A-Za-z0-9][A-Za-z0-9._:/-]{0,254}$")
    partition_id: str | None = Field(default=None, pattern=PARTITION_READ_ID_PATTERN)
    invocation_context_ref: str = Field(pattern=r"^ic\.v1\.[A-Za-z0-9_-]{43}$")
    context: LogicalLaunchContext
    arguments: Dict[str, Any] | None = None
    intent: Literal["read", "mutation"] | None = None
    timeout: float | None = Field(default=None, gt=0, le=3600, allow_inf_nan=False)
    request_id: str | None = Field(default=None, min_length=1, max_length=200)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=512)


_DEV_ROLE_SIMULATION_SCHEMA = "adaos.dev_role_simulation.v1"


def _admit_dev_role_simulation(
    body: ToolCall,
    *,
    dev_webspace: bool,
) -> ToolCall:
    """Validate a development-authorized role projection before it reaches a skill.

    The projection is a development test rail, never an identity assertion.
    It is accepted only on an actual development webspace and only at the
    trusted browser ingress (purpose-bound scoped credentials are intentionally
    refused because they cannot prove the interactive developer's authority).
    """

    context = _mapping(body.context)
    raw = context.get("dev_role_simulation")
    if raw is None:
        return body
    if not isinstance(raw, Mapping):
        raise HTTPException(status_code=400, detail="dev_role_simulation_invalid")
    if current_caller_scope() is not None:
        raise HTTPException(status_code=403, detail="dev_role_simulation_browser_ingress_required")
    if not dev_webspace:
        raise HTTPException(status_code=403, detail="dev_role_simulation_requires_dev_webspace")
    from adaos.domain.personalization_access import ALLOWED_ROLE_PRESETS

    schema = str(raw.get("schema") or "").strip()
    role = str(raw.get("role") or "").strip().lower()
    if schema != _DEV_ROLE_SIMULATION_SCHEMA or role not in ALLOWED_ROLE_PRESETS:
        raise HTTPException(status_code=400, detail="dev_role_simulation_invalid")
    updated_context = {
        **context,
        "dev_role_simulation": {
            "schema": _DEV_ROLE_SIMULATION_SCHEMA,
            "role": role,
            "verified": True,
        },
    }
    return body.model_copy(update={"context": updated_context})


def _enforce_dev_role_simulation_effects(body: ToolCall, *, read_only: bool) -> None:
    simulation = _mapping(_mapping(body.context).get("dev_role_simulation"))
    if not simulation or simulation.get("verified") is not True:
        return
    from adaos.domain.personalization_access import ROLE_PRESET_CAPABILITIES

    role = str(simulation.get("role") or "").strip().lower()
    action = "workspace.read" if read_only else "workspace.write"
    if action not in set(ROLE_PRESET_CAPABILITIES.get(role, ())):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "dev_role_simulation_denied",
                "role": role,
                "action": action,
            },
        )


_TOOL_CONTEXT_META_KEYS = frozenset(
    {
        "webspace_id",
        "source_webspace_id",
        "request_webspace_id",
        "reply_webspace_id",
        "builder_source_webspace_id",
        "conversation_id",
        "conversation_thread_id",
        "conversation_topic_id",
        "thread_id",
        "topic_id",
        "channel_id",
        "dialog_channel_id",
        "route_id",
        "transport",
        "chat_id",
        "message_id",
        "request_id",
        "turn_trace_id",
        "input_event_kind",
        "locale",
        "language",
        "builder_context",
        "builder_topic",
        "dev_role_simulation",
    }
)
_TOOL_ACTION_CONTEXT_KEYS = frozenset(
    {"widgetId", "widgetType", "nodeId", "eventId", "button"}
)


def _project_tool_context_meta(
    meta: Mapping[str, Any] | None,
    context: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Project bounded routing context into the skill-call metadata plane.

    ``ToolCall.context`` used to be retained by the HTTP envelope but discarded
    before skill execution.  That silently detached conversational calls from
    their thread/project.  Only routing and presentation identity is projected;
    authority, permissions, principals, and arbitrary caller data remain out of
    ``_meta``.  Explicit argument metadata wins for compatibility with trusted
    internal callers.
    """

    projected = dict(meta or {})
    source = dict(context or {})
    for key in _TOOL_CONTEXT_META_KEYS:
        if key in source and key not in projected:
            projected[key] = copy.deepcopy(source[key])
    action_context = {
        key: copy.deepcopy(source[key])
        for key in _TOOL_ACTION_CONTEXT_KEYS
        if key in source
    }
    if action_context and "action_context" not in projected:
        projected["action_context"] = action_context
    return projected


async def _cached_thread_singleflight(
    *,
    cache: dict[tuple[object, ...], tuple[float, Any]],
    inflight: dict[tuple[object, ...], asyncio.Task[Any]],
    key: tuple[object, ...],
    ttl_s: float,
    max_entries: int,
    invoke,
) -> Any:
    """Collapse duplicate bounded authority reads before they enter workers."""

    now = time.monotonic()
    cached = cache.get(key)
    if cached is not None and now < cached[0]:
        return cached[1]
    task = inflight.get(key)
    if task is None:
        task = asyncio.create_task(asyncio.to_thread(invoke))
        inflight[key] = task
    try:
        resolved = await asyncio.shield(task)
    finally:
        if inflight.get(key) is task and task.done():
            inflight.pop(key, None)
    cache[key] = (time.monotonic() + ttl_s, resolved)
    while len(cache) > max_entries:
        cache.pop(next(iter(cache)))
    return resolved


async def _dev_declared_tool_contract_singleflight(
    manager: SkillManager,
    *,
    skill_name: str,
    public_tool: str,
) -> dict[str, Any]:
    """Collapse concurrent DEV contract reads onto one runtime selection.

    A development first paint can issue several reads from the same skill.
    ``dev_runtime_status`` validates both A/B slots and their metadata, so
    repeating it in independent workers creates filesystem contention without
    adding authority.  The deliberately short TTL bounds how long an in-place
    authoring change can remain unseen; a prepared slot switch is still
    re-resolved after that interval.
    """

    key = (str(skill_name or "").strip(), str(public_tool or "").strip())
    value = await _cached_thread_singleflight(
        cache=_DEV_CONTRACT_ASYNC_CACHE,
        inflight=_DEV_CONTRACT_ASYNC_INFLIGHT,
        key=key,
        ttl_s=_DEV_CONTRACT_ASYNC_CACHE_TTL_S,
        max_entries=_DEV_CONTRACT_ASYNC_CACHE_MAX,
        invoke=lambda: _declared_tool_contract(
            manager,
            skill_name=skill_name,
            public_tool=public_tool,
            dev=True,
        ),
    )
    return dict(value) if isinstance(value, Mapping) else {}


async def _dev_application_permissions_context_singleflight(
    *,
    component_ref: str,
    requested_project_ref: str | None,
    dev_projects_root: Path,
    dev_skills_root: Path,
) -> dict[str, Any]:
    """Share one bounded DEV Project authority projection per first paint."""

    from adaos.services.builder.application_permissions import (
        application_permissions_context,
    )

    key = (
        str(component_ref or "").strip(),
        str(requested_project_ref or "").strip(),
        str(Path(dev_projects_root).resolve()),
        str(Path(dev_skills_root).resolve()),
    )
    value = await _cached_thread_singleflight(
        cache=_DEV_APPLICATION_AUTHORITY_ASYNC_CACHE,
        inflight=_DEV_APPLICATION_AUTHORITY_ASYNC_INFLIGHT,
        key=key,
        ttl_s=_DEV_CONTRACT_ASYNC_CACHE_TTL_S,
        max_entries=_DEV_APPLICATION_AUTHORITY_ASYNC_CACHE_MAX,
        invoke=lambda: application_permissions_context(
            component_ref=component_ref,
            requested_project_ref=requested_project_ref,
            dev_projects_root=Path(dev_projects_root),
            dev_skills_root=Path(dev_skills_root),
        ),
    )
    return copy.deepcopy(value) if isinstance(value, Mapping) else {}


async def _authorize_application_tool_call(
    *,
    body: ToolCall,
    request: Request,
    ctx: AgentContext,
    skill_name: str,
    public_tool: str,
    manager: SkillManager | None,
    declared_side_effects: str,
    component_capabilities: tuple[str, ...],
    application_contract: Mapping[str, Any],
    phase_timings: dict[str, float] | None = None,
    prepared_invocation: PreparedInvocation | None = None,
    execution_payload: Mapping[str, Any] | None = None,
) -> tuple[ToolCall, dict[str, Any] | None]:
    """Resolve and enforce trusted Application context before action approval."""

    if body.dev:
        if not application_contract:
            return body, None
        from adaos.services.applications.access_management import (
            ApplicationAccessManagementService,
        )
        from adaos.services.policy.application import bind_application

        actor = current_caller()
        if actor is None:
            raise HTTPException(status_code=403, detail={"error": "application_actor_missing"})
        paths = getattr(ctx, "paths", None)
        projects_dir = getattr(paths, "dev_projects_dir", None)
        skills_dir = getattr(paths, "dev_skills_dir", None)
        if not callable(projects_dir) or not callable(skills_dir):
            raise HTTPException(
                status_code=503,
                detail={"error": "dev_application_authority_unavailable"},
            )
        request_context = _mapping(body.context)
        requested_project_ref = await asyncio.to_thread(
            _dev_application_project_ref,
            body,
            ctx,
        )
        component_ref = f"skill:{skill_name}"
        authority = await _dev_application_permissions_context_singleflight(
            component_ref=component_ref,
            requested_project_ref=requested_project_ref or None,
            dev_projects_root=Path(projects_dir()),
            dev_skills_root=Path(skills_dir()),
        )
        # A DEV webspace can briefly retain the previous scenario selection
        # while its newly materialized application is already executing.  The
        # workspace remains the preferred authority, but a stale selection
        # must not make the real, uniquely-declared owner unusable.  Fall back
        # only for this exact ownership mismatch; ambiguous ownership and an
        # invalid permission profile still fail closed below.
        diagnostics = {
            str(item).strip()
            for item in authority.get("diagnostics") or ()
            if str(item).strip()
        }
        if (
            requested_project_ref
            and "requested Project does not declare the component" in diagnostics
        ):
            authority = await _dev_application_permissions_context_singleflight(
                component_ref=component_ref,
                requested_project_ref=None,
                dev_projects_root=Path(projects_dir()),
                dev_skills_root=Path(skills_dir()),
            )
        if (
            authority.get("status") != "present"
            or authority.get("authority_status") != "valid"
        ):
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "dev_application_context_invalid",
                    "reason": "project_ownership_or_permission_profile_invalid",
                    "technical_detail": {
                        "tool": body.tool,
                        "diagnostics": list(authority.get("diagnostics") or ())[:8],
                    },
                },
            )
        permission_id, app_capability = ApplicationAccessManagementService.runtime_permission(
            side_effects=declared_side_effects,
            application_access=application_contract,
            component_capabilities=component_capabilities,
        )
        declared_permissions = {
            str(item).strip().lower()
            for item in authority.get("declared") or ()
            if str(item).strip()
        }
        required_permissions = {
            str(item).strip().lower()
            for item in component_capabilities
            if str(item).strip()
        }
        if not permission_id or not required_permissions.issubset(declared_permissions):
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "dev_application_permission_not_declared",
                    "permission_id": permission_id or None,
                    "technical_detail": {
                        "tool": body.tool,
                        "undeclared_permissions": sorted(
                            required_permissions - declared_permissions
                        ),
                    },
                },
            )
        project_ref = str(authority.get("project_ref") or "")
        application_id = project_ref.partition(":")[2]
        if not application_id:
            raise HTTPException(
                status_code=403,
                detail={"error": "dev_application_context_invalid"},
            )
        verified = {
            "application_id": application_id,
            "application_title": application_id,
            "runtime_source": "dev",
            "runtime_root_ref": f"dev:{application_id}",
            "release_digest": authority.get("manifest_digest"),
            "project_ref": project_ref,
            "project_manifest_digest": authority.get("manifest_digest"),
            "permission_profile_digest": authority.get("profile_digest"),
            "permission_profile": dict(_mapping(authority.get("profile"))),
            "external_provider_declarations": list(
                _mapping(authority.get("profile")).get("external_providers") or ()
            ),
            "subject_ref": actor.ref(),
            "holder_ref": actor.ref(),
            "permission_id": permission_id,
            "app_capability": app_capability,
            "component_ref": f"skill:{skill_name}",
            "tool_ref": f"tool:{skill_name}:{public_tool}",
            "webspace_id": _resolve_tool_webspace_id(
                body.arguments or {}, context=body.context
            ),
        }
        bind_application(verified)
        updated_context = {**request_context, "_verified_application_access": verified}
        # This context establishes identity and a declaration ceiling only. DEV
        # never synthesizes an Application grant, so the normal method-level
        # action gate remains authoritative for mutating operations.
        return body.model_copy(update={"context": updated_context}), {
            "context": verified,
            "component_capabilities": list(component_capabilities),
        }
    from adaos.services.applications.access import ApplicationAccessError, application_intent_digest
    from adaos.services.applications.access_management import ApplicationAccessManagementService
    from adaos.services.applications.runtime import get_application_service
    from adaos.services.personalization_runtime import personalization_access_service

    request_context = _mapping(body.context)
    requested_application_id = _first_text(request_context.get("application_id"))
    requested_release_digest = _first_text(
        request_context.get("application_release_digest"),
        _mapping(request_context.get("runtime_selection")).get("release_digest"),
    )
    requested_scenario_id = _first_text(
        request_context.get("scenario_id"),
        request_context.get("current_scenario_id"),
        _mapping(body.arguments).get("scenario_id"),
        _mapping(body.arguments).get("current_scenario"),
        _mapping(_mapping(body.arguments).get("_meta")).get("scenario_id"),
    )
    paths = getattr(ctx, "paths", None)
    state_dir_getter = getattr(paths, "state_dir", None)
    if not callable(state_dir_getter) and not getattr(ctx, "authority_state_dir", None):
        if requested_application_id:
            raise HTTPException(status_code=503, detail={"error": "application_authority_unavailable"})
        return body, None
    state_dir = Path(getattr(ctx, "authority_state_dir", None) or state_dir_getter())
    management = ApplicationAccessManagementService(get_application_service(state_dir))
    admission_timings = phase_timings if phase_timings is not None else {}
    if prepared_invocation is not None:
        # The launch already named one exact, current Application. Do not
        # re-discover authority from the provider or ambient scenario.
        if prepared_invocation.requirement.component_ref != f"skill:{skill_name}":
            raise InvocationAdmissionError("binding_mismatch", "prepared_component_changed")
        runtime = prepared_invocation.selected.runtime_context()
        admission_timings["application_runtime_resolution_ms"] = 0.0
    else:
        # Legacy exact slots recover ownership from their packaged YAML. Resolving
        # that contract may read/parse a large manifest, so admission must not run
        # it on the API/YJS event loop, including on an otherwise warm tool call.
        shared_dependency = bool(requested_application_id) and (
            await asyncio.to_thread(
                _declared_skill_webui_owner,
                manager,
                skill_name=skill_name,
                dev=False,
            )
            == "shared"
        )
        runtime_webspace_id = _resolve_tool_webspace_id(
            body.arguments or {}, context=body.context
        )
        runtime_context_key = (
            str(state_dir),
            skill_name,
            requested_application_id,
            requested_release_digest,
            requested_scenario_id,
            runtime_webspace_id,
        )
        stage_started = time.perf_counter()
        try:
            runtime = await _cached_thread_singleflight(
                cache=_APPLICATION_RUNTIME_ASYNC_CACHE,
                inflight=_APPLICATION_RUNTIME_ASYNC_INFLIGHT,
                key=runtime_context_key,
                ttl_s=_APPLICATION_RUNTIME_ASYNC_CACHE_TTL_S,
                max_entries=_APPLICATION_RUNTIME_ASYNC_CACHE_MAX,
                invoke=lambda: management.resolve_runtime_context(
                    skill_name=skill_name,
                    requested_application_id=requested_application_id,
                    requested_release_digest=requested_release_digest,
                    requested_scenario_id=requested_scenario_id,
                    webspace_id=runtime_webspace_id,
                ),
            )
        except ApplicationAccessError as exc:
            ambiguous = "ambiguous" in str(exc).lower()
            # The page Application can legitimately have both Stable and Trial
            # releases while it consumes a shared dependency. Before the browser
            # receives the materialization digest, that caller identity is
            # ambiguous, but it is not the authority which owns the shared skill.
            # Resolve the unique provider below instead of making first paint race
            # the Yjs materialization metadata. Owned components remain fail-closed.
            if not (ambiguous and shared_dependency):
                raise HTTPException(
                    status_code=409 if ambiguous else 403,
                    detail={
                        "error": (
                            "application_context_ambiguous"
                            if ambiguous
                            else "application_context_invalid"
                        ),
                        "retryable": False,
                        "technical_detail": {
                            "tool": body.tool,
                            "requested_application_id": requested_application_id or None,
                            "requested_scenario_id": requested_scenario_id or None,
                        },
                    },
                ) from exc
            runtime = None
        finally:
            admission_timings["application_runtime_resolution_ms"] = (
                time.perf_counter() - stage_started
            ) * 1000.0
        if (
            runtime is None
            and requested_application_id
            and shared_dependency
        ):
            # A shared skill can render inside another Application's scenario.  In
            # that case the page Application identity is a routing hint for the
            # surface, not the authority that delivers the skill.  Resolve the
            # unique installed owner and still apply its exact release, permission
            # profile and user grant below.  Ambiguous ownership remains fail
            # closed.
            fallback_started = time.perf_counter()
            try:
                runtime = await asyncio.to_thread(
                    management.resolve_runtime_context,
                    skill_name=skill_name,
                    webspace_id=_resolve_tool_webspace_id(
                        body.arguments or {}, context=body.context
                    ),
                )
            except ApplicationAccessError as exc:
                ambiguous = "ambiguous" in str(exc).lower()
                raise HTTPException(
                    status_code=409 if ambiguous else 403,
                    detail={
                        "error": (
                            "application_context_ambiguous"
                            if ambiguous
                            else "application_context_invalid"
                        ),
                        "retryable": False,
                        "technical_detail": {
                            "tool": body.tool,
                            "requested_application_id": requested_application_id,
                            "shared_component_fallback": True,
                        },
                    },
                ) from exc
            finally:
                admission_timings["shared_application_runtime_resolution_ms"] = (
                    time.perf_counter() - fallback_started
                ) * 1000.0
            if runtime is not None:
                _log.info(
                    "resolved shared skill against owning Application skill=%s requested_application=%s resolved_application=%s",
                    skill_name,
                    requested_application_id,
                    runtime.get("application_id"),
                )
        if runtime is None:
            if requested_application_id:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "error": "application_context_invalid",
                        "application_id": requested_application_id,
                        "technical_detail": {"tool": body.tool},
                    },
                )
            return body, None

    # The cheap read-only path may skip manifest loading for legacy skills.
    # Application authorization cannot inherit that shortcut: its permission
    # must be derived from the active runtime contract, never from a tool name.
    if prepared_invocation is None and (
        not declared_side_effects or not component_capabilities or not application_contract
    ):
        # The cheap public read path deliberately arrives without a resolved
        # manifest contract.  Resolve the three authority fields in one worker
        # admission instead of queueing three serial filesystem reads.  This
        # path is hit by every declarative Management datasource on first
        # paint, so the old shape added roughly 150 ms per widget even after
        # runtime-selection caches were warm.
        resolved_contract = await asyncio.to_thread(
            _declared_tool_contract,
            manager,
            skill_name=skill_name,
            public_tool=public_tool,
            dev=False,
        )
        if not declared_side_effects:
            declared_side_effects = str(resolved_contract.get("side_effects") or "")
        if not component_capabilities:
            component_capabilities = tuple(
                str(item)
                for item in resolved_contract.get("permissions") or ()
                if str(item)
            )
        if not application_contract:
            application_contract = dict(
                resolved_contract.get("application_access")
                if isinstance(resolved_contract.get("application_access"), Mapping)
                else {}
            )

    stage_started = time.perf_counter()
    actor = current_caller()
    if actor is None:
        raise HTTPException(status_code=403, detail={"error": "application_actor_missing"})
    subject_ref = actor.ref()
    session_ref = ""
    device_ref = ""
    session_trusted = False
    device_trusted = False
    access_store = None

    def _access_store():
        nonlocal access_store
        if access_store is None:
            access_store = personalization_access_service(ctx).store
        return access_store

    if actor.kind == "session":
        session = await asyncio.to_thread(_access_store().get_session, actor.id)
        if session:
            subject = _mapping(session.get("subject"))
            if subject.get("kind") and subject.get("id"):
                subject_ref = f"{subject['kind']}:{subject['id']}"
            session_ref = f"session:{actor.id}"
            session_trusted = str(session.get("status") or "active") == "active"
            session_device_id = _first_text(session.get("device_id"))
            if session_device_id:
                device_ref = f"device:{session_device_id}"
    header_device_id = _first_text(
        request.headers.get("X-AdaOS-Device-Id"),
        request.headers.get("x-adaos-device-id"),
    )
    if header_device_id:
        if bool(getattr(request.state, "adaos_owner_node_credential", False)):
            device_ref = f"device:{header_device_id}"
            device_trusted = True
        else:
            device = await asyncio.to_thread(_access_store().get_device_key, header_device_id)
            subject_id = subject_ref.partition(":")[2]
            if device and str(device.get("status") or "active") == "active" and str(device.get("user_id") or "") == subject_id:
                device_ref = f"device:{header_device_id}"
                device_trusted = True
    if device_ref and not device_trusted:
        device_id = device_ref.partition(":")[2]
        device = await asyncio.to_thread(_access_store().get_device_key, device_id)
        device_trusted = bool(device and str(device.get("status") or "active") == "active")
    admission_timings["application_identity_resolution_ms"] = (
        time.perf_counter() - stage_started
    ) * 1000.0
    holder_ref = session_ref or device_ref or actor.ref()
    if prepared_invocation is not None and (
        actor != prepared_invocation.principal.actor
        or subject_ref != prepared_invocation.principal.subject.ref()
        or (session_ref or None) != prepared_invocation.principal.session_ref
    ):
        raise InvocationAdmissionError("not_authorized", "launch_subject_changed")
    permission_id, app_capability = management.runtime_permission(
        side_effects=declared_side_effects,
        application_access=application_contract,
        component_capabilities=component_capabilities,
    )
    if not permission_id:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "application_permission_mapping_missing",
                "application_id": runtime["application_id"],
                "technical_detail": {"tool": body.tool},
            },
        )
    payload = dict(body.arguments or {})
    resource_argument = _first_text(application_contract.get("resource_argument"))
    provider_argument = _first_text(application_contract.get("provider_argument"))
    runtime_selection = _mapping(runtime.get("runtime_selection"))
    runtime_root_ref = _first_text(runtime_selection.get("runtime_root_ref"), "workspace")
    logical_address = prepared_invocation.logical_address if prepared_invocation is not None else None
    resource = logical_address.resource_ref if logical_address is not None else None
    request_id = prepared_invocation.request.request_id if prepared_invocation is not None else None
    tool_ref = f"tool:{skill_name}:{public_tool}"
    intent_digest = application_intent_digest(
        launch_id=prepared_invocation.launch.origin.launch_id, request_id=request_id,
        tool_ref=tool_ref, input_digest=canonical_payload_digest(execution_payload if execution_payload is not None else payload),
    ) if resource and request_id else None
    offer_resource_consent = bool(
        intent_digest and permission_id == "workspace.read" and _declared_side_effects_are_read_only(declared_side_effects)
        and personalization_access_service(ctx).owner.ref() == subject_ref
    )
    actor_chain = {
        "user_ref": subject_ref if subject_ref.startswith("user:") else "",
        "subject_ref": subject_ref,
        "application_id": runtime["application_id"],
        "component_ref": f"skill:{skill_name}",
        "tool_ref": tool_ref,
        "device_ref": device_ref,
        "device_trusted": device_trusted,
        "session_ref": session_ref,
        "session_trusted": session_trusted,
        "webspace_id": _resolve_tool_webspace_id(payload, context=body.context),
        "runtime_root_ref": runtime_root_ref,
        "resource_ref": _first_text(payload.get(resource_argument)) if resource_argument else "",
        "intent_digest": intent_digest,
        "external_provider_ref": _first_text(payload.get(provider_argument)) if provider_argument else "",
    }
    stage_started = time.perf_counter()

    def evaluate_current_access():
        evaluate = management.access.decide_observed if prepared_invocation is not None else management.access.decide
        return evaluate(
            runtime["application_id"],
            release_digest=runtime["release_digest"],
            subject_ref=subject_ref,
            permission_id=permission_id,
            app_capability=app_capability,
            actor_chain=actor_chain,
            component_capabilities=component_capabilities,
            observation={
                "network_destination": str(
                    actor_chain.get("external_provider_ref") or ""
                ),
                "data_categories": (),
            },
            defer_audit=True,
            **({"fresh_inputs": True} if prepared_invocation is not None else {}),
            **({"require_resource_scope": True, "offer_resource_consent": offer_resource_consent} if resource else {}),
        )

    if prepared_invocation is not None:
        from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
        from adaos.services.applications.store import ApplicationStoreError

        def evaluate_fresh_access():
            started = time.perf_counter()
            receipt = evaluate_current_access()
            return receipt, (started - submitted) * 1000.0, (time.perf_counter() - started) * 1000.0

        submitted = time.perf_counter()
        try:
            access_receipt, queue_ms, work_ms = await asyncio.to_thread(evaluate_fresh_access)
        except (NavigationProjectionUnavailable, ApplicationStoreError) as exc:
            raise InvocationAdmissionError("authority_invalid", "application_grant_index_unavailable") from exc
        admission_timings["application_access_queue_ms"] = queue_ms
        admission_timings["application_access_work_ms"] = work_ms
        decision = access_receipt.decision
        offer_resource_consent = access_receipt.offer_resource_consent
    else:
        access_receipt = None
        decision_key = (
            str(state_dir),
            runtime["application_id"],
            runtime["release_digest"],
            subject_ref,
            permission_id,
            app_capability,
            json.dumps(actor_chain, sort_keys=True, separators=(",", ":"), default=str),
            tuple(component_capabilities),
        )
        decision = await _cached_thread_singleflight(
            cache=_APPLICATION_ACCESS_ASYNC_CACHE,
            inflight=_APPLICATION_ACCESS_ASYNC_INFLIGHT,
            key=decision_key,
            ttl_s=_APPLICATION_ACCESS_ASYNC_CACHE_TTL_S,
            max_entries=_APPLICATION_ACCESS_ASYNC_CACHE_MAX,
            invoke=evaluate_current_access,
        )
    admission_timings["application_access_decision_ms"] = (
        time.perf_counter() - stage_started
    ) * 1000.0
    stage_started = time.perf_counter()
    if (prepared_invocation is not None and declared_side_effects.strip().lower() == "read_only"
            and decision.decision == "allow"):
        application_title = prepared_invocation.selected.application_title
    else:
        application = await asyncio.to_thread(management.store.get_application, runtime["application_id"])
        application_title = application.display["title"]
    runtime_source = "trial" if runtime_root_ref.startswith("trial:") else "workspace"
    if prepared_invocation is not None:
        package_digest = prepared_invocation.requirement.package_digest
    else:
        component = next((
            item
            for item in runtime["release"].project_release.components
            if item.kind == "skill" and item.artifact_id == skill_name
        ), None)
        package_digest = component.digest if component is not None else ""
    verified = {
        "application_id": runtime["application_id"],
        "application_title": application_title,
        "release_digest": runtime["release_digest"],
        "application_release_version": runtime["release"].project_release.version if package_digest else None,
        "runtime_source": runtime_source,
        "runtime_root_ref": runtime_root_ref,
        "package_digest": package_digest,
        "permission_profile_digest": runtime["permission_profile_digest"],
        "subject_ref": subject_ref,
        "holder_ref": holder_ref,
        "permission_id": permission_id,
        "app_capability": app_capability,
        "component_ref": f"skill:{skill_name}",
        "tool_ref": tool_ref,
        "consent_resource_ref": resource if offer_resource_consent else None,
        "intent_digest": intent_digest if offer_resource_consent else None,
        "device_ref": device_ref,
        "session_ref": session_ref,
        "webspace_id": actor_chain["webspace_id"],
        "_workspace_home_read": (
            runtime["application_id"] == "web_desktop"
            and requested_scenario_id == "web_desktop"
            and skill_name == "web_desktop_runtime_skill"
            and runtime_source == "workspace"
            and runtime.get("installation_revision") is not None
            and not runtime_selection
            and permission_id == "workspace.read"
            and declared_side_effects.strip().lower() == "read_only"
            and decision.decision == "allow"
        ),
        # The Application gate below records this exact release/subject/tool
        # decision. SDK code may reuse it for the same permission instead of
        # reparsing and rewriting the large personalization facts store.
        "_ingress_authorized_permission_id": (
            permission_id if decision.decision == "allow" else ""
        ),
    }
    if prepared_invocation is not None:
        provider = prepared_invocation.requirement.provider.identity
        is_application = isinstance(provider, (ApplicationExecutionIdentity, ApplicationEditionExecutionIdentity))
        verified.update({
            "provider_kind": "selected_application" if isinstance(provider, ApplicationExecutionIdentity) else provider.kind,
            "provider_application_id": provider.application_id if is_application else None,
            "provider_release_digest": provider.release_digest if is_application else None,
            "provider_runtime_root_ref": provider.runtime_root_ref,
        })
    if decision.grant_id:
        grant = access_receipt.grant if access_receipt is not None else await asyncio.to_thread(
            management.store.get_application_access_grant, decision.grant_id,
        )
        if access_receipt is not None:
            if grant is None or grant.grant_id != decision.grant_id:
                raise InvocationAdmissionError("authority_invalid", "decision_grant_mismatch")
            verified["grant_revision"] = grant.revision
            verified["grant_set_digest"] = access_receipt.grant_set_digest
        if offer_resource_consent:
            verified["consent_grant_id"] = grant.grant_id
            verified["consent_grant_revision"] = grant.revision
        if permission_id in grant.constraints.get("ask_each_time", ()):
            verified["ask_each_time"] = True
        verified["durable_approval_allowed"] = bool(
            grant.constraints.get("durable_approvals", True)
        )
    admission_timings["application_projection_ms"] = (
        time.perf_counter() - stage_started
    ) * 1000.0
    from adaos.services.policy.application import bind_application

    bind_application(verified)
    updated_context = {**request_context, "_verified_application_access": verified}
    # Runtime admission is folded into the permission-decision audit above.
    # Both records described the same pre-dispatch event and serializing them
    # separately doubled durable filesystem I/O on every Application tool call.
    admission_timings["application_observation_ms"] = 0.0
    return body.model_copy(update={"context": updated_context}), {
        "decision": decision.to_dict(),
        "context": verified,
        "component_capabilities": list(component_capabilities),
    }


def _apply_application_runtime_headers(
    response: Response, application_access: Mapping[str, Any] | None
) -> None:
    context = _mapping(_mapping(application_access).get("context"))
    runtime_source = _first_text(context.get("runtime_source"))
    release_digest = _first_text(context.get("release_digest"))
    package_digest = _first_text(context.get("package_digest"))
    if runtime_source:
        response.headers["X-AdaOS-Runtime-Source"] = runtime_source
    if release_digest:
        response.headers["X-AdaOS-Release-Digest"] = release_digest
    if package_digest:
        response.headers["X-AdaOS-Package-Digest"] = package_digest


async def call_tool(body: ToolCall, request: Request, response: Response, ctx: AgentContext = Depends(get_ctx)):
    # Preserve the established physical callable/HTTP body contract.
    return await _call_tool_in_scope(body, request, response, ctx)


async def _call_tool_in_scope(body: ToolCall, request: Request, response: Response, ctx: AgentContext,
                              *, logical_address: LogicalOperationAddress | None = None):
    from adaos.services.policy.caller import verified_caller
    from adaos.services.policy.application import clear_application
    from adaos.services.policy.invocation import verified_invocation
    from adaos.services.integrations.ingress import (
        PUBLIC_CONNECTED_ENVIRONMENT_REF,
        bind_ingress_materialization,
        ingress_environment_for_http_route,
    )

    state = getattr(request, "state", None)
    actor = getattr(state, "adaos_verified_caller", None)
    scope = getattr(state, "adaos_verified_caller_scope", None)
    environment_profile_ref = ingress_environment_for_http_route(
        getattr(request, "headers", None)
    )
    zone_id = (
        str(getattr(getattr(ctx, "config", None), "zone_id", "") or "").strip()
        if environment_profile_ref == PUBLIC_CONNECTED_ENVIRONMENT_REF
        else None
    )
    with verified_caller(actor, scope), verified_invocation(
        request_id=body.request_id,
        idempotency_key=_tool_call_idempotency_key(body, request) or None,
        webspace_id=_resolve_tool_webspace_id(
            body.arguments or {}, context=body.context
        ),
    ), bind_ingress_materialization(
        environment_profile_ref,
        zone_id=zone_id,
    ):
        try:
            return await _call_tool_with_identity(
                body, request, response, ctx,
                **({"logical_address": logical_address} if logical_address is not None else {}),
            )
        finally:
            clear_application()


@router.post("/tools/call", dependencies=[Depends(require_tool_caller)], name="call_tool")
async def _http_call_tool(body: ToolCall, request: Request, response: Response, ctx: AgentContext = Depends(get_ctx)):
    from adaos.apps.api.response_work import materialize_json_response

    # Keep the internal callable's plain result contract for continuation and
    # binary egress callers. HTTP alone needs fully rendered response bytes;
    # returning those bytes avoids FastAPI's recursive owner-loop encoder.
    result = await call_tool(body, request, response, ctx)
    if isinstance(result, Response):
        return result
    return await materialize_json_response(
        result, status_code=response.status_code or 200, raw_headers=list(response.raw_headers),
    )


@router.post("/tools/invoke-capability", dependencies=[Depends(require_tool_caller)], name="invoke_capability")
async def _http_invoke_capability(
    body: LogicalCapabilityCall, request: Request, response: Response, ctx: AgentContext = Depends(get_ctx),
):
    from adaos.apps.api.response_work import materialize_json_response

    try:
        address = LogicalOperationAddress(
            body.group_id, body.capability_ref, body.operation_id, body.requirement_ref, body.partition_id,
        )
    except InvocationContractError as exc:
        raise invocation_failure_http(InvocationAdmissionError("authority_invalid", "logical_address_invalid")) from exc
    # The physical operation is selected only from the verified current
    # Application's immutable CBS admission, never from this request.
    transport = ToolCall(
        tool="logical:unresolved", arguments=body.arguments, context=body.context.model_dump(exclude_none=True),
        invocation_context_ref=body.invocation_context_ref, intent=body.intent, timeout=body.timeout,
        idempotency_key=body.idempotency_key, request_id=body.request_id,
    )
    result = await _call_tool_in_scope(transport, request, response, ctx, logical_address=address)
    if isinstance(result, Response):
        return result
    return await materialize_json_response(
        result, status_code=response.status_code or 200, raw_headers=list(response.raw_headers),
    )


def _tool_attachment_result(value: Any) -> dict[str, Any]:
    result = value.get("result") if isinstance(value, Mapping) and "result" in value else value
    if isinstance(result, Mapping) and isinstance(result.get("blob"), Mapping):
        result = result["blob"]
    return dict(result) if isinstance(result, Mapping) else {}


def _tool_attachment_ref(
    *,
    skill_name: str,
    read_tool: str,
    logical_name: str,
    digest: str,
    filename: str,
    webspace_id: str,
    dev: bool,
) -> str:
    hex_digest = digest.removeprefix("sha256:")
    query = []
    if webspace_id:
        query.append(f"webspace_id={quote(webspace_id, safe='')}")
    if dev:
        query.append("dev=true")
    suffix = f"?{'&'.join(query)}" if query else ""
    return (
        f"/api/tools/{quote(skill_name, safe='')}/{quote(read_tool, safe='')}/attachments/"
        f"{quote(logical_name, safe='')}/{hex_digest}/{quote(filename, safe='')}{suffix}"
    )


async def _read_tool_attachment_body(request: Request) -> bytes:
    from adaos.services.storage.upload_context import MAX_TOOL_ATTACHMENT_BYTES

    content_length = str(request.headers.get("content-length") or "").strip()
    if content_length:
        try:
            if int(content_length) > MAX_TOOL_ATTACHMENT_BYTES:
                raise HTTPException(status_code=413, detail="attachment exceeds 64 MiB")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid content length") from exc
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > MAX_TOOL_ATTACHMENT_BYTES:
            raise HTTPException(status_code=413, detail="attachment exceeds 64 MiB")
        content.extend(chunk)
    return bytes(content)


def _tool_attachment_stage(ctx, manager, manifest, skill: str, tool: str, size: int) -> Path | None:
    from adaos.services.skill.data_paths import resolve_skill_data_root

    spec = tool_spec_from_manifest(manifest, tool)
    size_field = (spec.get("schema") or {}).get("input", {}).get("properties", {}).get("size_bytes", {})
    maximum = size_field.get("maximum")
    if type(maximum) is not int or size > maximum:
        return None
    if "storage.blob" not in tool_contract_from_manifest(manifest, tool)["permissions"]:
        return None
    source_path = manifest.get("source")
    if not source_path:
        return None
    source = Path(source_path).resolve()
    if not source.is_dir():
        return None
    data = resolve_skill_data_root(getattr(manager, "ctx", ctx), SimpleNamespace(name=skill, path=source)).resolve()
    stage = data / "attachment_ingress"
    return stage if stage.resolve() == stage else None


def _development_attachment_stage(ctx, manager, skill: str, tool: str, size: int) -> Path | None:
    try:
        status = manager.dev_runtime_status(skill)
    except (OSError, RuntimeError, ValueError):
        return None
    manifest_path = Path(str(status.get("resolved_manifest") or ""))
    if not manifest_path.is_file():
        return None
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return _tool_attachment_stage(ctx, manager, manifest, skill, tool, size)


async def _application_attachment_stage(
    body: ToolCall, request: Request, ctx: AgentContext, size: int,
) -> Path | None:
    from adaos.services.policy.application import clear_application

    try:
        ref = _requested_invocation_context_ref(body, request)
        if ref is None:
            raise InvocationAdmissionError("context_missing", "attachment_launch_reference_required")
        body, prepared, manager, _, _ = await _prepare_tool_from_launch(body, request, ctx, ref)
        if prepared.request.idempotency_key is None:
            raise InvocationAdmissionError("authority_invalid", "mutation_idempotency_required")
        if prepared.binding is None or manager is None:
            raise InvocationAdmissionError("binding_unavailable", "local_executor_witness_missing")
        skill, _, tool = body.tool.partition(":")
        contract = prepared.contract
        _, access = await _authorize_application_tool_call(
            body=body, request=request, ctx=ctx, skill_name=skill, public_tool=tool, manager=manager,
            declared_side_effects=contract["side_effects"],
            component_capabilities=tuple(contract["permissions"]),
            application_contract=_mapping(contract.get("application_access")),
            prepared_invocation=prepared,
        )
        _require_exact_application_access(access)

        def staging_path():
            status, manifest = manager.observe_active_runtime(skill)
            if not isinstance(status, dict) or not isinstance(manifest, dict):
                raise InvocationAdmissionError("binding_unavailable", "resolved_manifest_unavailable")
            verify_component_binding(manager, prepared.binding, status=status, manifest=manifest)
            return _tool_attachment_stage(ctx, manager, manifest, skill, tool, size)

        # Stage only. Normal ingress will admit the tool again with the
        # actual content digest and the still-current launch.
        return await asyncio.to_thread(staging_path)
    except InvocationAdmissionError as exc:
        raise invocation_failure_http(exc) from exc
    except InvocationContractError as exc:
        raise invocation_failure_http(InvocationAdmissionError(
            "authority_invalid", "invocation_contract_invalid",
        )) from exc
    finally:
        clear_application()


@asynccontextmanager
async def _admit_tool_attachment(request, ctx, skill, tool, webspace, filename, field_id, *, dev=False):
    from adaos.services.desktop_access import DesktopAccessService
    from adaos.services.storage.upload_context import (
        MAX_STREAMED_TOOL_ATTACHMENT_BYTES, MAX_TOOL_ATTACHMENT_BYTES, StagedToolUpload,
        VerifiedToolUpload, attachment_field_id, attachment_filename,
    )

    try:
        filename = attachment_filename(filename)
        field_id = attachment_field_id(field_id)
        length = int(request.headers.get("content-length") or "0")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    media_type = str(request.headers.get("content-type") or "application/octet-stream")
    if length <= MAX_TOOL_ATTACHMENT_BYTES:
        try:
            upload = VerifiedToolUpload(filename, field_id, media_type, await _read_tool_attachment_body(request))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        yield upload
        return
    if length > MAX_STREAMED_TOOL_ATTACHMENT_BYTES:
        raise HTTPException(status_code=413, detail="attachment exceeds 3 GB")

    if request.headers.get(CONTEXT_HEADER) is not None:
        body = ToolCall(
            tool=f"{skill}:{tool}", intent="mutation", dev=dev,
            context={"webspace_id": webspace, "binary_ingress": "attachment"},
            arguments={"webspace_id": webspace, "filename": filename, "field_id": field_id,
                       "media_type": media_type, "size_bytes": length},
        )
        stage = await _application_attachment_stage(body, request, ctx, length)
    else:
        state = request.state
        if not getattr(state, "adaos_owner_node_credential", False):
            principal = getattr(state, "adaos_desktop_principal", None)
            if principal is None:
                raise HTTPException(status_code=403, detail="development attachment requires desktop owner access")
            policy = DesktopAccessService()
            subject, _ = await asyncio.to_thread(policy.invocation_subject, principal)
            if subject != policy.access.owner:
                raise HTTPException(status_code=403, detail="development attachment requires desktop owner access")
        if not webspace or not await asyncio.to_thread(_webspace_uses_dev_runtime, {"webspace_id": webspace}):
            raise HTTPException(status_code=413, detail="attachment exceeds 64 MiB")
        manager = await _skill_manager_for_context(ctx)
        stage = await asyncio.to_thread(_development_attachment_stage, ctx, manager, skill, tool, length)
    if stage is None:
        raise HTTPException(status_code=413, detail="attachment exceeds the tool's declared limit")
    if not _large_attachment_ingress.acquire(blocking=False):
        raise HTTPException(status_code=503, detail="another large attachment is being received", headers={"Retry-After": "3"})
    partial = stage / f"{uuid4().hex}.part"
    try:
        stage.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(stage).free < length + 8 * 1024**3:
            raise HTTPException(status_code=507, detail="insufficient node storage for attachment")
        digest = hashlib.sha256()
        received = 0
        async with await anyio.open_file(partial, "xb") as stream:
            async for chunk in request.stream():
                received += len(chunk)
                if received > length:
                    raise HTTPException(status_code=413, detail="attachment exceeds content length")
                digest.update(chunk)
                await stream.write(chunk)
        if received != length:
            raise HTTPException(status_code=400, detail="attachment does not match content length")
        yield VerifiedToolUpload(filename, field_id, media_type, StagedToolUpload(partial, received, f"sha256:{digest.hexdigest()}"))
    finally:
        try:
            partial.unlink(missing_ok=True)
        finally:
            _large_attachment_ingress.release()


def _attachment_invocation_webspace(request: Request, query_webspace: str) -> str:
    if request.headers.get(CONTEXT_HEADER) is None:
        return query_webspace
    header_scope = str(request.headers.get(WEBSPACE_HEADER) or "").strip()
    query_scope = str(query_webspace or "").strip()
    if not (header_scope or query_scope) or header_scope and query_scope and header_scope != query_scope:
        raise invocation_failure_http(InvocationAdmissionError("authority_invalid", "launch_scope_mismatch"))
    return header_scope or query_scope


@router.put(
    "/tools/{skill_name}/{upload_tool}/attachments",
    dependencies=[Depends(require_tool_caller)],
)
async def upload_tool_attachment(
    skill_name: str,
    upload_tool: str,
    request: Request,
    response: Response,
    field_id: str,
    filename: str,
    read_tool: str,
    webspace_id: str = "",
    dev: bool = False,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    """Run an authorized binary-ingress tool and return an app-owned blob ref."""

    from adaos.services.policy.application import clear_application
    from adaos.services.policy.caller import verified_caller
    from adaos.services.policy.invocation import verified_invocation
    from adaos.services.storage.upload_context import verified_tool_upload

    webspace_id = _attachment_invocation_webspace(request, webspace_id)
    skill = str(skill_name or "").strip()
    upload = str(upload_tool or "").strip()
    read = str(read_tool or "").strip()
    if not skill or not upload or not read or any(":" in item for item in (skill, upload, read)):
        raise HTTPException(status_code=400, detail="invalid attachment tool identity")
    body = ToolCall(
        tool=f"{skill}:{upload}", arguments={"webspace_id": webspace_id},
        context={"webspace_id": webspace_id, "binary_ingress": "attachment"},
        intent="mutation", dev=dev,
    )
    state = getattr(request, "state", None)
    actor = getattr(state, "adaos_verified_caller", None)
    scope = getattr(state, "adaos_verified_caller_scope", None)
    with verified_caller(actor, scope), verified_invocation(
        request_id=body.request_id,
        idempotency_key=_tool_call_idempotency_key(body, request) or None,
        webspace_id=_resolve_tool_webspace_id(body.arguments, context=body.context),
    ):
        try:
            async with _admit_tool_attachment(
                request, ctx, skill, upload, webspace_id, filename, field_id, dev=dev,
            ) as admitted:
                body = body.model_copy(update={"arguments": {**admitted.metadata(), "webspace_id": webspace_id}})
                with verified_tool_upload(admitted):
                    envelope = await _call_tool_with_identity(body, request, response, ctx)
        finally:
            clear_application()

    receipt = _tool_attachment_result(envelope)
    if (
        receipt.get("digest") != admitted.digest
        or int(receipt.get("size_bytes") or -1) != admitted.size_bytes
        or receipt.get("owner_ref") != f"skill:{skill}"
        or not str(receipt.get("ref") or "").startswith("adaos-blob:")
    ):
        raise HTTPException(status_code=409, detail="attachment tool returned an invalid blob receipt")
    logical_name = str(receipt.get("logical_name") or "").strip()
    if not logical_name:
        raise HTTPException(status_code=409, detail="attachment tool omitted its logical blob store")
    return {
        "ok": True,
        "ref": _tool_attachment_ref(
            skill_name=skill,
            read_tool=read,
            logical_name=logical_name,
            digest=admitted.digest,
            filename=admitted.filename,
            webspace_id=webspace_id,
            dev=dev,
        ),
        "blob_ref": receipt["ref"],
        "sha256": admitted.digest.removeprefix("sha256:"),
        "size_bytes": admitted.size_bytes,
        "name": admitted.filename,
        **({"invocation": envelope["invocation"], "attempt": envelope["attempt"]}
           if "invocation" in envelope and "attempt" in envelope else {}),
    }


async def _tool_attachment_store(
    body: ToolCall,
    *,
    logical_name: str,
    ctx: AgentContext,
):
    from adaos.services.applications.runtime_selection import selected_trial

    skill_name = body.tool.partition(":")[0]
    webspace = _resolve_tool_webspace_id(body.arguments or {}, context=body.context)
    trial_runtime = None if body.dev else await asyncio.to_thread(
        selected_trial,
        ctx,
        webspace,
        "skill",
        skill_name,
    )
    manager = (
        await _ready_trial_manager_singleflight(trial_runtime, skill_name)
        if trial_runtime is not None
        else await _skill_manager_for_context(ctx)
    )
    implicit_dev = trial_runtime is None and not body.dev and await asyncio.to_thread(
        _webspace_uses_dev_runtime,
        body.arguments or {},
    )
    use_dev = body.dev or (
        implicit_dev
        and await asyncio.to_thread(_implicit_dev_runtime_available, ctx, manager, skill_name)
    )
    if use_dev:
        await asyncio.to_thread(_maybe_sync_dev_runtime, ctx, manager, skill_name)
        status = await asyncio.to_thread(manager.dev_runtime_status, skill_name)
    else:
        status = await asyncio.to_thread(manager.runtime_status, skill_name)
    return await asyncio.to_thread(_bind_tool_attachment_store, manager, status, skill_name, logical_name, ctx)


def _bind_tool_attachment_store(manager, status, skill_name: str, logical_name: str, ctx: AgentContext):
    from adaos.domain.blob_storage import BlobStorageRequirements
    from adaos.services.skill.data_paths import resolve_skill_data_root
    from adaos.services.storage.blob import get_blob_storage_broker

    manifest_path = Path(str(status.get("resolved_manifest") or "")).resolve()
    if not manifest_path.is_file():
        raise FileNotFoundError("active skill runtime manifest is unavailable")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    source = Path(str(manifest.get("source") or "")).resolve()
    if not source.is_dir():
        raise FileNotFoundError("active skill runtime source is unavailable")
    runtime_ctx = getattr(manager, "ctx", ctx)
    data_root = resolve_skill_data_root(
        runtime_ctx,
        SimpleNamespace(name=skill_name, path=source),
    )
    broker = get_blob_storage_broker(runtime_ctx)
    binding = broker.bind(
        owner_ref=f"skill:{skill_name}",
        logical_name=logical_name,
        requirements=BlobStorageRequirements(),
        scope_root=data_root / "files",
    )
    return broker, binding


@contextmanager
def _current_tool_attachment(manager, envelope: InvocationEnvelope):
    from adaos.services.agent_context import use_ctx
    from adaos.services.applications.invocation_execution import verify_current_invocation_access
    from adaos.services.applications.runtime_selection import application_execution

    skill_name = envelope.binding.component_ref.removeprefix("skill:")
    # The read tool admitted this exact provider and data root. Do not run
    # legacy selected_trial(skill_name) again for binary egress.
    with use_ctx(manager.ctx), application_execution(manager.ctx, skill_name):
        verify_component_binding(manager, envelope.binding)
        verify_current_invocation_access(manager.ctx, envelope)
        yield skill_name


def _materialize_exact_tool_attachment(manager, envelope: InvocationEnvelope, logical_name: str, digest: str):
    with _current_tool_attachment(manager, envelope) as skill_name:
        broker, binding = _bind_tool_attachment_store(
            manager, manager.runtime_status(skill_name), skill_name, logical_name, manager.ctx,
        )
        return broker.materialize_digest(binding, digest, owner_ref=envelope.binding.component_ref)


def _dev_attachment_runtime_stamp(manager, skill_name: str) -> tuple[str, str, int]:
    runtime = manager.dev_runtime_status(skill_name)
    if not runtime.get("active") or not runtime.get("ready"):
        raise PermissionError("development playback runtime is unavailable")
    manifest = Path(str(runtime.get("resolved_manifest") or ""))
    if not manifest.is_file():
        raise FileNotFoundError("development playback manifest is unavailable")
    return str(manifest.resolve()), str(runtime.get("slot") or ""), manifest.stat().st_mtime_ns


@router.get(
    "/tools/{skill_name}/{read_tool}/attachments/{logical_name}/{digest}/{filename}",
    dependencies=[Depends(require_tool_caller)],
)
async def download_tool_attachment(
    skill_name: str,
    read_tool: str,
    logical_name: str,
    digest: str,
    filename: str,
    request: Request,
    response: Response,
    webspace_id: str = "",
    dev: bool = False,
    download: bool = False,
    playback: str = "",
    ctx: AgentContext = Depends(get_ctx),
) -> Response:
    """Authorize a read-tool before serving one verified app-owned blob."""

    from adaos.services.policy.application import clear_application
    from adaos.services.policy.caller import verified_caller
    from adaos.services.policy.invocation import verified_invocation
    from adaos.services.storage.upload_context import attachment_filename

    webspace_id = _attachment_invocation_webspace(request, webspace_id)
    wants_playback = playback == PLAYBACK_QUERY and not download
    explicit_context = request.headers.get(CONTEXT_HEADER) is not None
    if wants_playback and not same_host_origin(request):
        raise HTTPException(403, "attachment_playback_context_required")
    state = getattr(request, "state", None)
    actor = getattr(state, "adaos_verified_caller", None)
    scope = getattr(state, "adaos_verified_caller_scope", None)
    preview = None
    preview_principal = None
    preview_manager = None
    preview_runtime = None
    if wants_playback and not explicit_context:
        from adaos.services.desktop_access import DesktopPrincipal

        preview_principal = getattr(state, "adaos_desktop_principal", None)
        if preview_principal is None and actor is not None and getattr(state, "adaos_owner_node_credential", False):
            preview_principal = DesktopPrincipal(actor)
        try:
            preview = await asyncio.to_thread(owned_dev_preview, ctx, preview_principal, webspace_id, skill_name)
            preview_manager = await _skill_manager_for_context(ctx)
            preview_runtime = await asyncio.to_thread(_dev_attachment_runtime_stamp, preview_manager, skill_name)
        except (CallerAccessDenied, OSError, ValueError) as exc:
            raise HTTPException(403, "attachment_playback_preview_unavailable") from exc
    try:
        safe_filename = attachment_filename(filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hex_digest = str(digest or "").strip().lower()
    if len(hex_digest) != 64 or any(character not in "0123456789abcdef" for character in hex_digest):
        raise HTTPException(status_code=400, detail="invalid attachment digest")
    body = ToolCall(
        tool=f"{skill_name}:{read_tool}",
        arguments={
            "ref": f"sha256:{hex_digest}",
            "field_id": "attachment",
            "webspace_id": webspace_id,
        },
        context={"webspace_id": webspace_id, "binary_egress": "attachment"},
        intent="read",
        dev=True if preview else dev,
    )
    with verified_caller(actor, scope), verified_invocation(
        request_id=body.request_id,
        idempotency_key=_tool_call_idempotency_key(body, request) or None,
        webspace_id=_resolve_tool_webspace_id(
            body.arguments or {}, context=body.context
        ),
    ):
        try:
            envelope = await _call_tool_with_identity(body, request, response, ctx)
        finally:
            clear_application()
    authorization = _tool_attachment_result(envelope)
    if authorization.get("ref") != f"sha256:{hex_digest}" or authorization.get("ok") is False:
        raise HTTPException(status_code=403, detail="attachment read tool did not authorize this object")
    if wants_playback and authorization.get("playback") is not True:
        raise HTTPException(403, "attachment playback was not authorized by the read tool")
    exact_envelope = getattr(request.state, "adaos_invocation_envelope", None)
    try:
        if explicit_context:
            from adaos.services.policy.invocation import admitted_invocation

            manager = getattr(request.state, "adaos_invocation_manager", None)
            if not isinstance(exact_envelope, InvocationEnvelope) or manager is None:
                raise InvocationAdmissionError("authority_invalid", "attachment_execution_witness_missing")
            with verified_caller(actor, scope), verified_invocation(
                request_id=body.request_id,
                idempotency_key=_tool_call_idempotency_key(body, request) or None,
                webspace_id=webspace_id,
            ), admitted_invocation(exact_envelope):
                path = await asyncio.to_thread(
                    _materialize_exact_tool_attachment, manager, exact_envelope, logical_name,
                    f"sha256:{hex_digest}",
                )
        else:
            broker, binding = await _tool_attachment_store(body, logical_name=logical_name, ctx=ctx)
            path = await asyncio.to_thread(
                broker.materialize_digest,
                binding,
                f"sha256:{hex_digest}",
                owner_ref=f"skill:{skill_name}",
            )
    except InvocationAdmissionError as exc:
        raise invocation_failure_http(exc) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="attachment not found") from exc
    except (ValueError, NotImplementedError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if wants_playback:
        if preview:
            def verify_preview_playback():
                try:
                    current_preview = owned_dev_preview(ctx, preview_principal, webspace_id, skill_name)
                except CallerAccessDenied as exc:
                    raise PermissionError("development playback owner changed") from exc
                if current_preview != preview or _dev_attachment_runtime_stamp(preview_manager, skill_name) != preview_runtime:
                    raise PermissionError("development playback binding changed")

            try:
                await asyncio.to_thread(verify_preview_playback)
            except OSError as exc:
                raise HTTPException(409, "attachment_playback_preview_changed") from exc
            return issue_playback(request, path, verify_preview_playback)

        def verify_playback():
            with verified_caller(actor, scope), verified_invocation(
                request_id=body.request_id, webspace_id=webspace_id,
            ), admitted_invocation(exact_envelope), _current_tool_attachment(manager, exact_envelope):
                pass

        return issue_playback(request, path, verify_playback)
    guessed = mimetypes.guess_type(safe_filename)[0] or "application/octet-stream"
    allowed_inline = {"image/png", "image/jpeg", "image/gif", "image/webp"}
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store" if explicit_context else "private, max-age=3600",
    }
    headers.update(
        {
            key: value
            for key, value in response.headers.items()
            if key.lower().startswith("x-adaos-")
        }
    )
    return FileResponse(
        path,
        media_type=guessed if guessed in allowed_inline else "application/octet-stream",
        filename=safe_filename,
        content_disposition_type="inline" if guessed in allowed_inline and not download else "attachment",
        headers=headers,
    )


async def _authorize_scoped_tool_call(
    body: ToolCall,
    ctx: AgentContext,
    trial_runtime=None,
    *,
    resolved_manager=None,
) -> None:
    from adaos.domain.personalization_access import ScopeRef
    from adaos.services.personalization_runtime import personalization_access_service
    from adaos.services.policy.caller import current_caller

    scope = current_caller_scope()
    if scope is None:
        return
    if scope.kind == "webspace":
        from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
        target = _resolve_tool_webspace_id(body.arguments or {}, context=body.context)
        actor = current_caller()
        if target != scope.id or body.dev or ":" not in body.tool:
            raise HTTPException(status_code=403, detail="caller_credential_scope_mismatch")
        await asyncio.to_thread(DesktopAccessService().require,
            DesktopPrincipal(actor, actor.id if actor.kind == "session" else None), target)
        return
    skill, separator, tool = body.tool.partition(":")
    if not separator or not skill or not tool or scope != ScopeRef("skill", skill) or body.dev:
        raise HTTPException(status_code=403, detail="caller_credential_scope_mismatch")
    routing = dict(body.arguments or {})
    if not str(routing.get("webspace_id") or "").strip():
        routing["webspace_id"] = (body.context or {}).get("webspace_id")
    if await asyncio.to_thread(_webspace_uses_dev_runtime, routing):
        raise HTTPException(status_code=403, detail="scoped_caller_dev_runtime_not_supported")
    manager = resolved_manager or (
        await _ready_trial_manager_singleflight(trial_runtime, skill)
        if trial_runtime is not None
        else await _skill_manager_for_context(ctx)
    )
    effects = await asyncio.to_thread(_declared_tool_side_effects, manager, skill_name=skill, public_tool=tool, dev=False)
    if not effects:
        raise HTTPException(status_code=403, detail="scoped_tool_effects_undeclared")
    action = "workspace.read" if _declared_side_effects_are_read_only(effects) else "workspace.write"
    actor = current_caller()
    def evaluate():
        return personalization_access_service(ctx).evaluate(actor=actor, action=action, scope=scope,
            resource=f"skill:{skill}", audit_success=action != "workspace.read")
    decision = await asyncio.to_thread(evaluate)
    if decision.decision != "allow":
        raise HTTPException(status_code=403, detail={"error": "caller_access_denied", "reason": decision.reason_code})


def _shared_skill_trial_address(ctx, manager, webspace, host_id, host_digest, skill):
    """Find a separately selected Trial behind a real host's shared skill."""
    from adaos.services.applications.access import ApplicationAccessError
    from adaos.services.applications.access_management import ApplicationAccessManagementService
    from adaos.services.applications.runtime import get_application_service
    from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable

    if _declared_skill_webui_owner(manager, skill_name=skill, dev=False) != "shared":
        return None
    state = Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir())
    management = ApplicationAccessManagementService(get_application_service(state))
    store = management.store
    try:
        active_release = store.get_runtime_selection(webspace, host_id).release_digest
    except FileNotFoundError:
        try:
            installed = store.get_installation(host_id)
        except FileNotFoundError:
            return None
        if installed.status != "active":
            return None
        active_release = installed.installed_release_digest
    if active_release != host_digest:
        raise TrialRuntimeUnavailable("Application release is not active in this Webspace")
    if ("skill", skill) in store.release_component_keys(host_id, host_digest):
        return None
    try:
        provider = management.resolve_runtime_context(skill_name=skill, webspace_id=webspace)
    except ApplicationAccessError as exc:
        raise TrialRuntimeUnavailable("Shared skill provider is ambiguous or unavailable") from exc
    selection = _mapping(_mapping(provider).get("runtime_selection"))
    if not str(selection.get("runtime_root_ref") or "").startswith("trial:"):
        return None
    if (provider["application_id"] == host_id or selection.get("webspace_id") != webspace
            or selection.get("application_id") != provider["application_id"]
            or selection.get("release_digest") != provider["release_digest"]):
        raise TrialRuntimeUnavailable("Shared skill provider selection changed")
    package = next((item for item in provider["release"].project_release.components
                    if item.kind == "skill" and item.artifact_id == skill), None)
    if not package or not package.digest:
        raise TrialRuntimeUnavailable("Selected shared skill package is unavailable")
    return provider["application_id"], provider["release_digest"], package.digest


async def _selected_trial_exact_singleflight(
    ctx: AgentContext,
    webspace: str,
    application_id: str,
    release_digest: str,
    kind: str,
    component_id: str,
    workspace_classified: bool,
) -> Any:
    """Collapse concurrent page reads onto one exact authority lookup.

    The synchronous resolver already validates its filesystem fingerprint.
    This event-loop layer prevents a first-paint fan-out from queueing the same
    resolver N times in the shared worker pool, where unrelated Yjs and skill
    filesystem work can otherwise turn each cache hit into a multi-second wait.
    """

    from adaos.services.applications.runtime_selection import selected_trial_exact

    key = (
        id(ctx),
        str(webspace or "").strip(),
        str(application_id or "").strip(),
        str(release_digest or "").strip(),
        str(kind or "").strip(),
        str(component_id or "").strip(),
        bool(workspace_classified),
    )
    now = time.monotonic()
    cached = _EXACT_TRIAL_ASYNC_CACHE.get(key)
    if cached is not None and now < cached[0]:
        return cached[1]
    task = _EXACT_TRIAL_ASYNC_INFLIGHT.get(key)
    if task is None:
        task = asyncio.create_task(
            asyncio.to_thread(
                selected_trial_exact,
                ctx,
                webspace,
                application_id,
                release_digest,
                kind,
                component_id,
                workspace_classified,
            )
        )
        _EXACT_TRIAL_ASYNC_INFLIGHT[key] = task
    try:
        resolved = await asyncio.shield(task)
    finally:
        if _EXACT_TRIAL_ASYNC_INFLIGHT.get(key) is task and task.done():
            _EXACT_TRIAL_ASYNC_INFLIGHT.pop(key, None)
    _EXACT_TRIAL_ASYNC_CACHE[key] = (
        time.monotonic() + _EXACT_TRIAL_ASYNC_CACHE_TTL_S,
        resolved,
    )
    while len(_EXACT_TRIAL_ASYNC_CACHE) > _EXACT_TRIAL_ASYNC_CACHE_MAX:
        _EXACT_TRIAL_ASYNC_CACHE.pop(next(iter(_EXACT_TRIAL_ASYNC_CACHE)))
    return resolved


async def _ready_trial_manager_singleflight(trial_runtime: Any, skill_name: str) -> Any:
    """Return a manager already verified for an immutable Trial component."""

    identity = trial_runtime.identity(skill_name)
    key = (
        str(getattr(trial_runtime, "root", "")),
        str(identity.get("release_digest") or ""),
        str(identity.get("package_digest") or ""),
        str(skill_name or ""),
    )
    cached = _EXACT_TRIAL_MANAGER_CACHE.get(key)
    if cached is not None:
        return cached
    task = _EXACT_TRIAL_MANAGER_INFLIGHT.get(key)
    if task is None:
        task = asyncio.create_task(
            asyncio.to_thread(trial_runtime.ready_manager, skill_name)
        )
        _EXACT_TRIAL_MANAGER_INFLIGHT[key] = task
    try:
        manager = await asyncio.shield(task)
    finally:
        if _EXACT_TRIAL_MANAGER_INFLIGHT.get(key) is task and task.done():
            _EXACT_TRIAL_MANAGER_INFLIGHT.pop(key, None)
    _EXACT_TRIAL_MANAGER_CACHE[key] = manager
    while len(_EXACT_TRIAL_MANAGER_CACHE) > _EXACT_TRIAL_MANAGER_CACHE_MAX:
        _EXACT_TRIAL_MANAGER_CACHE.pop(next(iter(_EXACT_TRIAL_MANAGER_CACHE)))
    return manager


async def prewarm_selected_application_tool_authority(
    ctx: AgentContext,
    *,
    webspace_id: str,
    application_id: str,
    release_digest: str,
    scenario_id: str,
    skill_name: str,
    public_tools: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Prime immutable execution and Application routing without a caller.

    Caller-specific policy decisions remain fail-closed and are never warmed
    here.  The expensive release/component resolution is independent of the
    user, however, and is shared by every datasource in the selected page.
    """

    from adaos.services.applications.access_management import (
        ApplicationAccessManagementService,
    )
    from adaos.services.applications.runtime import get_application_service
    from adaos.services.applications.access import prewarm_application_access_inputs
    from adaos.services.personalization_runtime import current_user_id

    runtime = await _selected_trial_exact_singleflight(
        ctx,
        webspace_id,
        application_id,
        release_digest,
        "skill",
        skill_name,
        True,
    )
    if runtime is None:
        return {"ok": False, "reason": "selected_trial_missing"}
    manager = await _ready_trial_manager_singleflight(runtime, skill_name)
    paths = getattr(ctx, "paths", None)
    state_dir_getter = getattr(paths, "state_dir", None)
    if not callable(state_dir_getter) and not getattr(ctx, "authority_state_dir", None):
        return {"ok": False, "reason": "application_authority_unavailable"}
    state_dir = Path(getattr(ctx, "authority_state_dir", None) or state_dir_getter())
    management = ApplicationAccessManagementService(get_application_service(state_dir))
    runtime_key = (
        str(state_dir),
        skill_name,
        application_id,
        release_digest,
        scenario_id,
        webspace_id,
    )
    resolved = await _cached_thread_singleflight(
        cache=_APPLICATION_RUNTIME_ASYNC_CACHE,
        inflight=_APPLICATION_RUNTIME_ASYNC_INFLIGHT,
        key=runtime_key,
        ttl_s=_APPLICATION_RUNTIME_ASYNC_CACHE_TTL_S,
        max_entries=_APPLICATION_RUNTIME_ASYNC_CACHE_MAX,
        invoke=lambda: management.resolve_runtime_context(
            skill_name=skill_name,
            requested_application_id=application_id,
            requested_release_digest=release_digest,
            requested_scenario_id=scenario_id,
            webspace_id=webspace_id,
        ),
    )
    access_inputs = await asyncio.to_thread(
        prewarm_application_access_inputs,
        management.store,
        application_id=str(resolved.get("application_id") or application_id),
        release_digest=str(resolved.get("release_digest") or release_digest),
        subject_ref=f"user:{current_user_id(ctx)}",
    )
    contracts: list[str] = []
    for public_tool in tuple(dict.fromkeys(public_tools))[:16]:
        await asyncio.to_thread(
            _declared_tool_contract,
            manager,
            skill_name=skill_name,
            public_tool=public_tool,
            dev=False,
        )
        contracts.append(public_tool)
    return {
        "ok": True,
        "application_id": str(resolved.get("application_id") or application_id),
        "release_digest": str(resolved.get("release_digest") or release_digest),
        "webspace_id": webspace_id,
        "skill": skill_name,
        "contracts": contracts,
        "access_inputs": access_inputs,
    }


def _requested_invocation_context_ref(body: ToolCall, request: Request) -> str | None:
    context = _mapping(body.context)
    values = [
        value for value in (
            body.invocation_context_ref,
            request.headers.get(CONTEXT_HEADER) if hasattr(request, "headers") else None,
            context.get("invocation_context_ref"),
        ) if value is not None
    ]
    if not values:
        return None
    if any(not isinstance(value, str) or not value or len(value) > 64 for value in values):
        raise InvocationAdmissionError("context_missing", "launch_reference_invalid")
    if any(value != values[0] for value in values):
        raise InvocationAdmissionError("authority_invalid", "conflicting_launch_references")
    return values[0]


async def _prepare_tool_from_launch(
    body: ToolCall, request: Request, ctx: AgentContext, ref: str,
    *, logical_address: LogicalOperationAddress | None = None,
):
    """Resolve one explicit Core launch before entering the common action gate."""
    from adaos.services.applications.trial_runtime import NativeTrialRuntime, TrialRuntimeUnavailable
    from adaos.services.applications.runtime_channel import RuntimeChannelConflict

    started_at = time.perf_counter()
    deadline_at = time.time() + (body.timeout if body.timeout is not None else 120.0)
    if body.timeout is not None and (
        not math.isfinite(body.timeout) or not 0 < body.timeout <= 3600
    ):
        raise InvocationAdmissionError("authority_invalid", "invocation_timeout_invalid")
    context = dict(body.context or {})
    arguments = dict(body.arguments or {})
    meta = _mapping(arguments.get("_meta"))
    webspace = context.get("webspace_id")
    if (
        not isinstance(webspace, str) or not webspace or webspace != webspace.strip()
        or any(value not in (None, "", webspace) for value in (
            arguments.get("webspace_id"), meta.get("webspace_id"),
        ))
        or current_caller_scope() not in (None, ScopeRef("webspace", webspace))
    ):
        raise InvocationAdmissionError("authority_invalid", "launch_scope_mismatch")
    if body.dev or context.get("dev_role_simulation") is not None:
        raise InvocationAdmissionError("authority_invalid", "launch_cannot_execute_dev")
    skill, separator, public_tool = body.tool.partition(":")
    if not separator or not skill or not public_tool:
        raise InvocationAdmissionError("binding_unavailable", "tool_identity_invalid")
    if not valid_invocation_context_ref(ref):
        raise InvocationAdmissionError("context_missing", "launch_reference_invalid")
    if logical_address is not None and any(
        key in source for source in (arguments, meta)
        for key in ("node_id", "target_node_id", "node_target_id", "controller_endpoint_id", "controller_surface_instance_id",
                    "controller_device_ref", "controller_playback_target_id")
    ):
        raise InvocationAdmissionError("authority_invalid", "logical_physical_route_override")
    selection_timings = {"request_started_at": started_at}
    worker_queued_at = time.perf_counter()

    def resolve_authority():
        principal_started_at = time.perf_counter()
        selection_timings["selection_worker_queue_ms"] = (principal_started_at - worker_queued_at) * 1000.0
        principal, _desktop = verified_browser_invocation_principal(request, ctx, webspace, production_workspace=True)
        launch_started_at = time.perf_counter()
        selection_timings["selection_desktop_principal_ms"] = (launch_started_at - principal_started_at) * 1000.0
        # Authenticate the caller before canonicalizing attacker-controlled
        # tool arguments. The byte limit bounds this work; it is not an
        # authorization check and must not run on the unauthenticated path.
        claims = dict(
            invocation_context_ref=ref, webspace_id=webspace, scenario_id=context.get("scenario_id"),
            projection_generation=context.get("projection_generation"),
            application_id=context.get("application_id"),
            application_release_digest=context.get("application_release_digest"),
            request_id=_first_text(body.request_id) or None,
            idempotency_key=_tool_call_idempotency_key(body, request) or None,
            intent=body.intent, deadline_at=deadline_at,
        )
        service = invocation_context_service(ctx)
        resolved_skill, resolved_tool, logical_binding = skill, public_tool, None
        if logical_address is None:
            normalized = InvocationRequest.bind(
                arguments=arguments, operation_ref=f"tool:{skill}:{public_tool}", **claims,
            )
            launch, selected = service.resolve(
                normalized.invocation_context_ref, principal, webspace_id=normalized.webspace_id,
                claimed_scenario_id=normalized.scenario_id,
                claimed_generation=normalized.projection_generation,
                claimed_application_id=normalized.application_id,
                claimed_release_digest=normalized.application_release_digest,
            )
        else:
            from adaos.services.applications.logical_invocation import prepare_logical_operation

            # The strict logical request carries only bounded launch claims.
            # Resolve that actual caller before consulting semantic delivery.
            launch, selected = service.resolve(
                ref, principal, webspace_id=webspace, claimed_scenario_id=claims["scenario_id"],
                claimed_generation=claims["projection_generation"],
                claimed_application_id=claims["application_id"],
                claimed_release_digest=claims["application_release_digest"],
            )
            logical_binding = prepare_logical_operation(ctx, selected.identity, logical_address, arguments=arguments)
            resolved_skill = logical_binding.package.artifact_id
            resolved_tool = logical_binding.operation_tool
            normalized = InvocationRequest.bind(
                arguments=arguments, operation_ref=f"tool:{resolved_skill}:{resolved_tool}", **claims,
            )
        component_started_at = time.perf_counter()
        selection_timings["selection_launch_ms"] = (component_started_at - launch_started_at) * 1000.0
        requirement = service.authority.component(
            selected, f"skill:{resolved_skill}", workspace_root=Path(ctx.paths.workspace_dir()),
        )
        selection_timings["selection_component_ms"] = (time.perf_counter() - component_started_at) * 1000.0
        if logical_binding is not None and requirement.package != logical_binding.package:
            raise InvocationAdmissionError("binding_mismatch", "logical_release_component_changed")
        return principal, normalized, launch, selected, requirement, resolved_skill, resolved_tool, logical_binding

    (principal, normalized_request, launch, selected, requirement,
     skill, public_tool, logical_binding) = await asyncio.to_thread(resolve_authority)
    provider = requirement.provider.identity
    trial_runtime = None
    manager, binding, component_runtime = None, None, None
    semantic_first = logical_binding is not None and logical_binding.operation_policy is not None
    try:
        runtime_started_at = time.perf_counter()
        if semantic_first:
            # A real current launch and exact closure already bind this
            # immutable effect declaration. A local slot is not required
            # to evaluate the caller, nor is the declaration a slot grant.
            contract = await asyncio.to_thread(
                prepare_semantic_operation_contract, requirement, public_tool, logical_binding,
            )
        elif provider.runtime_root_ref != "workspace":
            if isinstance(provider, ApplicationEditionExecutionIdentity):
                # The current cross-Application dependency profile admits
                # only exact Workspace editions. Trials use their own
                # committed closure; never invent a provider placement.
                raise InvocationAdmissionError("binding_unavailable", "logical_trial_provider_not_admitted")
            if isinstance(provider, RuntimeClosureProviderIdentity):
                application_id, release_digest = provider.consumer_application_id, provider.consumer_release_digest
            else:
                application_id, release_digest = provider.application_id, provider.release_digest
            # The current launch has already proved selection and component
            # ownership. Resolve the immutable executor from that observation.
            # The executing worker rechecks authority under its own lease.
            def resolve_trial():
                started = time.perf_counter()
                selection_timings["selection_trial_worker_queue_ms"] = (started - runtime_started_at) * 1000.0
                runtime = NativeTrialRuntime.resolve(
                    ctx, provider.runtime_root_ref.removeprefix("trial:"), release_digest, application_id=application_id,
                )
                selection_timings["selection_trial_resolution_ms"] = (time.perf_counter() - started) * 1000.0
                return runtime

            trial_runtime = await asyncio.to_thread(resolve_trial)
            if trial_runtime.component("skill", skill) != requirement.package:
                raise InvocationAdmissionError("binding_mismatch", "selected_provider_changed")
            manager_started_at = time.perf_counter()
            manager = await _ready_trial_manager_singleflight(trial_runtime, skill)
            selection_timings["selection_trial_manager_ms"] = (time.perf_counter() - manager_started_at) * 1000.0
        else:
            manager = await _skill_manager_for_context(ctx)
        binding_started_at = time.perf_counter()
        selection_timings["selection_runtime_ms"] = (binding_started_at - runtime_started_at) * 1000.0
        if not semantic_first:
            component_runtime = await asyncio.to_thread(
                prepare_component_runtime, manager, requirement, public_tool,
                **({"logical_binding": logical_binding} if logical_binding is not None else {}),
            )
            binding, contract = component_runtime.binding, component_runtime.contract
            selection_timings["selection_prepare_binding_ms"] = (time.perf_counter() - binding_started_at) * 1000.0
    except InvocationAdmissionError:
        raise
    except (TrialRuntimeUnavailable, FileNotFoundError, RuntimeChannelConflict) as exc:
        raise InvocationAdmissionError("binding_unavailable", "selected_executor_unavailable") from exc
    if deadline_at <= time.time():
        raise InvocationAdmissionError("deadline_exceeded", "deadline_before_admission")

    # Incoming Application/selection data is a claim only. The same trusted
    # identity now supplies the policy projection and the actual worker fence.
    for key in ("invocation_context_ref", "runtime_selection", "_verified_application_access",
                "verified_preview_data_binding"):
        context.pop(key, None)
    context.update({
        "webspace_id": webspace,
        "scenario_id": launch.origin.scenario_id,
        "projection_generation": launch.origin.materialization_generation,
        "application_id": launch.application.application_id,
        "application_release_digest": launch.application.release_digest,
    })
    if isinstance(arguments.get("_meta"), Mapping):
        arguments["_meta"] = {
            key: value for key, value in meta.items()
            if key not in {
                "invocation_context_ref", "runtime_selection", "_verified_application_access",
                "verified_preview_data_binding", "dev_role_simulation", "invocation_id",
                "application_id", "application_release_digest", "subject_ref", "holder_ref",
                "action_approval", "approval", "approval_ref", "pending_action_approval",
            }
        }
    body = body.model_copy(update={
        "tool": f"{skill}:{public_tool}", "context": context, "arguments": arguments, "invocation_context_ref": ref,
    })
    prepared = PreparedInvocation(launch, principal, selected, requirement, binding, contract,
                                  deadline_at, normalized_request, logical_address, logical_binding,
                                  component_runtime=component_runtime)
    selection_timings["runtime_selection_ms"] = (time.perf_counter() - started_at) * 1000.0
    return body, prepared, manager, trial_runtime, selection_timings


async def _call_tool_from_launch(
    body: ToolCall, request: Request, response: Response, ctx: AgentContext, ref: str,
    *, logical_address: LogicalOperationAddress | None = None,
):
    body, prepared, manager, trial_runtime, selection_timings = await _prepare_tool_from_launch(
        body, request, ctx, ref, logical_address=logical_address,
    )
    return await _call_tool_impl(
        body, request, response, ctx, trial_runtime=trial_runtime, resolved_manager=manager,
        implicit_dev_webspace=False, prepared_invocation=prepared,
        outer_timings=selection_timings,
    )


async def _call_tool_with_identity(body: ToolCall, request: Request, response: Response, ctx: AgentContext,
                                   *, logical_address: LogicalOperationAddress | None = None):
    from adaos.apps.api.response_work import run_response_work
    try:
        ref = _requested_invocation_context_ref(body, request)
        if ref is not None:
            # Explicit context never falls through to the compatibility owner
            # heuristics or the pre-policy transport result cache below.
            return await _call_tool_from_launch(
                body, request, response, ctx, ref,
                **({"logical_address": logical_address} if logical_address is not None else {}),
            )
        if logical_address is not None:
            raise InvocationAdmissionError("context_missing", "logical_launch_reference_required")
    except InvocationAdmissionError as exc:
        raise invocation_failure_http(exc) from exc
    except InvocationContractError as exc:
        raise invocation_failure_http(InvocationAdmissionError(
            "authority_invalid", "invocation_contract_invalid",
        )) from exc
    # Authorization precedes cached results as well as new execution.
    from adaos.services.applications.runtime_selection import selected_trial
    from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable
    from adaos.services.applications.runtime_channel import RuntimeChannelConflict

    request_started_at = time.perf_counter()
    outer_timings: dict[str, float] = {"request_started_at": request_started_at}
    request_context = _mapping(body.context)
    has_exact_application_authority = bool(
        _first_text(request_context.get("application_id"))
        and _first_text(request_context.get("application_release_digest"))
    )
    webspace = str(request_context.get("webspace_id") or "").strip() or _resolve_tool_webspace_id(
        body.arguments or {}, context=body.context
    )
    routing = dict(body.arguments or {})
    if webspace:
        routing["webspace_id"] = webspace
    stage_started = time.perf_counter()
    implicit_dev_webspace = (not body.dev) and await asyncio.to_thread(
        _webspace_uses_dev_runtime,
        routing,
    )
    outer_timings["webspace_runtime_classification_ms"] = (
        time.perf_counter() - stage_started
    ) * 1000.0
    request_state = getattr(request, "state", None)
    if (
        (body.dev or implicit_dev_webspace)
        and bool(getattr(request_state, "adaos_root_routed", False))
        and not bool(getattr(request_state, "adaos_development_access", False))
    ):
        raise HTTPException(status_code=403, detail="development_access_required")
    if request_context.get("dev_role_simulation") is not None:
        dev_webspace = implicit_dev_webspace or await asyncio.to_thread(
            _webspace_uses_dev_runtime,
            routing,
        )
        body = _admit_dev_role_simulation(body, dev_webspace=dev_webspace)
    compatibility_route: ToolCompatibilityRoute = "ambient"
    if body.dev or implicit_dev_webspace:
        compatibility_route = "development"
    elif has_exact_application_authority:
        compatibility_route = "application_claims"
    record_tool_compatibility(compatibility_route, "entered")
    stage_started = time.perf_counter()
    try:
        # A DEV webspace is authoritative for its preview rail. Selecting a
        # production Trial first can otherwise bind one declarative read to an
        # older beta runtime while the rest of the page uses DEV.
        shared_address = None
        if body.dev or implicit_dev_webspace:
            trial_runtime = None
        elif has_exact_application_authority:
            skill = body.tool.partition(":")[0]
            host_id = _first_text(request_context.get("application_id"))
            host_digest = _first_text(request_context.get("application_release_digest"))
            trial_runtime = await _selected_trial_exact_singleflight(
                ctx, webspace, host_id, host_digest, "skill", skill, True,
            )
            # The page can embed a skill from another Application. Select it
            # before comparing the requested effect or scoped grant against a
            # Workspace manifest belonging to an older version.
            if trial_runtime is None and (getattr(ctx, "authority_state_dir", None)
                    or callable(getattr(getattr(ctx, "paths", None), "state_dir", None))):
                workspace_manager = await _skill_manager_for_context(ctx)
                shared_address = await asyncio.to_thread(_shared_skill_trial_address,
                    ctx, workspace_manager, webspace, host_id, host_digest, skill)
                if shared_address:
                    provider_id, provider_digest, package_digest = shared_address
                    trial_runtime = await _selected_trial_exact_singleflight(
                        ctx, webspace, provider_id, provider_digest, "skill", skill, True)
                    if trial_runtime is None or trial_runtime.identity(skill).get("package_digest") != package_digest:
                        raise TrialRuntimeUnavailable("Selected shared skill package changed")
        else:
            trial_runtime = await asyncio.to_thread(
                selected_trial,
                ctx,
                webspace,
                "skill",
                body.tool.partition(":")[0],
            )
        resolved_manager = None
        if trial_runtime is not None:
            if body.dev:
                raise TrialRuntimeUnavailable("A production Trial selection cannot execute DEV tools")
            resolved_manager = await _ready_trial_manager_singleflight(
                trial_runtime,
                body.tool.partition(":")[0],
            )
            if shared_address and await asyncio.to_thread(
                _declared_skill_webui_owner, resolved_manager, skill_name=skill, dev=False
            ) != "shared":
                raise TrialRuntimeUnavailable("Selected provider does not expose a shared skill")
            context = dict(body.context or {})
            context["runtime_selection"] = trial_runtime.identity(body.tool.partition(":")[0])
            body = body.model_copy(update={"context": context})
            response.headers["X-AdaOS-Runtime-Source"] = "trial"
            response.headers["X-AdaOS-Release-Digest"] = trial_runtime.release_digest
            response.headers["X-AdaOS-Package-Digest"] = context["runtime_selection"]["package_digest"]
    except (TrialRuntimeUnavailable, FileNotFoundError, RuntimeChannelConflict) as exc:
        raise HTTPException(status_code=409, detail={"error": "trial_runtime_unavailable", "message": str(exc)}) from exc
    finally:
        outer_timings["runtime_selection_ms"] = (
            time.perf_counter() - stage_started
        ) * 1000.0
    stage_started = time.perf_counter()
    if resolved_manager is None:
        await _authorize_scoped_tool_call(body, ctx, trial_runtime)
    else:
        await _authorize_scoped_tool_call(
            body,
            ctx,
            trial_runtime,
            resolved_manager=resolved_manager,
        )
    outer_timings["scope_admission_ms"] = (
        time.perf_counter() - stage_started
    ) * 1000.0
    stage_started = time.perf_counter()
    # An exact Trial executor selected above is itself the admitted runtime.
    # Re-reading Builder preview state here cannot make it more available and
    # only queues another filesystem job for every first-paint datasource.
    # A development Webspace is an explicit runtime authority, not a fallback
    # for the Trial currently selected in Builder's workbench.  The previous
    # guard inspected that global workbench selection even for requests coming
    # from desktop-dev and consequently disabled unrelated Builder panels as
    # soon as the selected change entered Trial.  Keep fail-closed behaviour
    # on production surfaces, but do not let a Trial selection shadow DEV.
    if trial_runtime is None and not (
        body.dev
        or implicit_dev_webspace
        or has_exact_application_authority
    ):
        await asyncio.to_thread(_reject_unavailable_trial_execution, body, ctx)
    outer_timings["availability_admission_ms"] = (
        time.perf_counter() - stage_started
    ) * 1000.0
    resolved_timeout = _request_tool_call_timeout_s(body, request)
    if resolved_timeout is not None and resolved_timeout != body.timeout:
        body = body.model_copy(update={"timeout": resolved_timeout})
    from adaos.services.tool_continuations import is_replay

    # A Core-owned continuation reconciles one existing operation. Returning
    # its initial transport receipt forever would prevent observing remote
    # completion. This switch cannot be supplied in application arguments.
    mode, key, entry = (("continuation", "", None) if is_replay() else
                        await run_response_work(_tool_call_idempotency_begin, body, request))
    if mode == "cached" and entry is not None:
        record_tool_compatibility(compatibility_route, "transport_replay")
        return await run_response_work(_tool_call_idempotency_replay, entry, response)
    if mode == "wait" and entry is not None:
        record_tool_compatibility(compatibility_route, "transport_wait")
        return await _tool_call_idempotency_wait(entry, response)
    if mode != "owner" or entry is None:
        impl_options = {
            "trial_runtime": trial_runtime,
            "outer_timings": outer_timings,
            "implicit_dev_webspace": implicit_dev_webspace,
            "compatibility_route": compatibility_route,
        }
        if resolved_manager is not None:
            impl_options["resolved_manager"] = resolved_manager
        if shared_address:
            impl_options["shared_provider_address"] = shared_address
        return await _call_tool_impl(body, request, response, ctx, **impl_options)
    try:
        response.headers["X-AdaOS-Idempotency-Key"] = key
    except Exception:
        pass
    try:
        impl_options = {
            "trial_runtime": trial_runtime,
            "outer_timings": outer_timings,
            "implicit_dev_webspace": implicit_dev_webspace,
            "compatibility_route": compatibility_route,
        }
        if resolved_manager is not None:
            impl_options["resolved_manager"] = resolved_manager
        if shared_address:
            impl_options["shared_provider_address"] = shared_address
        result = await _call_tool_impl(body, request, response, ctx, **impl_options)
    except HTTPException as exc:
        try:
            headers = dict(exc.headers or {})
            headers.setdefault("X-AdaOS-Idempotency-Key", key)
            exc.headers = headers
        except Exception:
            pass
        _tool_call_idempotency_store_http_error(entry, exc)
        raise
    except Exception as exc:
        _tool_call_idempotency_store_runtime_error(entry, exc)
        raise
    with anyio.CancelScope(shield=True):
        await run_response_work(_tool_call_idempotency_store_result, entry, result)
    return result


def _existing_trial_preview_target(body: ToolCall, ctx: AgentContext) -> dict[str, Any] | None:
    paths = getattr(ctx, "paths", None)
    if paths is None:
        return None
    from adaos.services.builder.workbench import BuilderWorkbenchService

    webspace = _resolve_tool_webspace_id(body.arguments or {}, context=body.context)
    return BuilderWorkbenchService(state_dir=Path(paths.state_dir())).existing_preview_target(webspace)


def _reject_unavailable_trial_execution(body: ToolCall, ctx: AgentContext) -> None:
    """Never run a Trial's tool against mutable DEV or stable source as fallback."""
    target = _existing_trial_preview_target(body, ctx)
    if not target or target.get("stage") != "trial":
        return
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

    state_dir = Path(ctx.paths.state_dir())
    scenario = str(target.get("scenario_id") or target.get("object_id") or "").strip()
    candidate = str(target.get("candidate_id") or "").strip()
    selector = {"candidate_id": candidate} if candidate else {"revision": target.get("revision")}
    activation = None
    if scenario:
        activation = TrialActivationStore(state_dir / "artifact_pipeline/trial-activations").find_for_target(
            scenario_id=scenario, **selector,
        )
    skill = body.tool.partition(":")[0]
    if activation and not any(item.get("kind") == "skill" and item.get("artifact_id") == skill
                              for item in activation.get("package_refs", [])):
        return
    raise HTTPException(status_code=409, detail={
        "error": "trial_runtime_unavailable",
        "message": "The selected Trial has no admitted isolated skill executor. DEV and stable fallback are disabled.",
        "candidate_id": (activation or {}).get("candidate_ref", {}).get("candidate_id"),
    })


def _reject_obsolete_projection_read(body: ToolCall, *, mutating: bool) -> None:
    # The read classification comes from the admitted manifest. A navigation
    # hint must never cancel an independently running business operation.
    context = _mapping(body.context)
    generation = str(context.get("projection_generation") or "").strip()
    webspace = str(context.get("webspace_id") or "").strip()
    if mutating or not generation or not webspace:
        return
    from adaos.services.yjs.projection_convergence import snapshot

    current = snapshot(webspace)
    if current.get("generation") and generation != current["generation"]:
        raise HTTPException(status_code=409, detail={
            "code": "obsolete_projection_read", "retryable": False,
            "requested_generation": generation, "current_generation": current["generation"],
        })


def _verified_preview_data_binding(
    *,
    body: ToolCall,
    ctx: AgentContext,
    skill_name: str,
) -> dict[str, Any] | None:
    """Resolve one Core-owned Preview data route for the admitted skill."""

    if not body.dev:
        return None
    context = _mapping(body.context)
    scenario_id = _first_text(
        context.get("scenario_id"),
        _mapping(body.arguments).get("scenario_id"),
        _mapping(_mapping(body.arguments).get("_meta")).get("scenario_id"),
    )
    if not scenario_id:
        return None
    webspace_id = _resolve_tool_webspace_id(body.arguments or {}, context=body.context)
    try:
        from adaos.services.builder.dev_dependencies import resolve_preview_data_binding

        binding = resolve_preview_data_binding(
            ctx,
            scenario_id=scenario_id,
            webspace_id=webspace_id,
            skill_name=skill_name,
        )
    except (FileNotFoundError, ValueError):
        return None
    if not binding:
        return None
    if not bool(binding.get("ready")):
        raise HTTPException(
            status_code=409,
            detail={
                "error": "preview_data_profile_unavailable",
                "scenario_id": scenario_id,
                "profile_id": binding.get("profile_id"),
                "retryable": False,
            },
        )
    if not str(binding.get("_data_root") or "").strip():
        raise HTTPException(
            status_code=409,
            detail={
                "error": "preview_live_data_source_unavailable",
                "scenario_id": scenario_id,
                "profile_id": binding.get("profile_id"),
                "skill": skill_name,
                "retryable": False,
            },
        )
    return copy.deepcopy(binding)


def _enforce_preview_data_binding_access(
    binding: Mapping[str, Any] | None,
    *,
    tool: str,
    read_only: bool,
) -> None:
    if not binding:
        return
    if str(binding.get("read_policy") or "none") == "none":
        raise HTTPException(
            status_code=403,
            detail={
                "error": "preview_data_profile_read_denied",
                "tool": tool,
                "profile_id": binding.get("profile_id"),
                "retryable": False,
            },
        )
    if not read_only and str(binding.get("write_policy") or "none") == "none":
        raise HTTPException(
            status_code=403,
            detail={
                "error": "preview_data_profile_readonly",
                "tool": tool,
                "profile_id": binding.get("profile_id"),
                "retryable": False,
            },
        )


def _exact_idempotency_fingerprint(envelope: InvocationEnvelope, payload: Mapping[str, Any]) -> str:
    from adaos.services.invocation_journal import intent_actor
    # A renewal of the same launch is not a new business operation. The
    # current grant is rechecked before *every* replay, but its revision and
    # the transport request/trace ids are not part of semantic input identity.
    semantic = dict(payload)
    meta = dict(_mapping(semantic.get("_meta")))
    for key in ("request_id", "idempotency_key", "trace_id", "turn_trace_id", "invocation_id"):
        meta.pop(key, None)
    if meta:
        semantic["_meta"] = meta
    else:
        semantic.pop("_meta", None)
    private = envelope.to_dict()
    authority = {
        key: value for key, value in private["authority"].items()
        if key not in {"decision_digest", "grant_ref", "grant_revision", "grant_set_digest", "approval_ref"}
    }
    return canonical_payload_digest({
        "schema": "adaos.invocation.idempotency.v1",
        "actor": intent_actor(envelope.principal), "subject": envelope.principal.subject.ref(),
        "authority": authority, "binding": private["binding"], "input": semantic,
        # Logical operation identity is not its transient physical route.
        **({"logical_target": envelope.logical_target.projection()} if envelope.logical_target is not None else {}),
    })


def _remember_exact_execution(ctx: AgentContext, request: Request, response: Response, envelope: InvocationEnvelope,
                              manager: Any, result: Mapping[str, Any]) -> None:
    # Private request-local witness for a binary egress which uses the same
    # actual data root after its read tool authorizes an attachment.
    request.state.adaos_invocation_envelope = envelope
    request.state.adaos_invocation_manager = manager
    invocation = _mapping(result.get("invocation"))
    attempt = _mapping(result.get("attempt"))
    if result.get("ok") is True and invocation.get("invocation_id") == envelope.invocation_id:
        from adaos.services.applications.access import record_application_permission_use
        from adaos.services.applications.runtime import get_application_service

        state = Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir())
        record_application_permission_use(get_application_service(state).store, envelope)
    response.headers["X-AdaOS-Invocation-Id"] = str(invocation.get("invocation_id") or envelope.invocation_id)
    if attempt.get("attempt_id"):
        response.headers["X-AdaOS-Attempt-Id"] = str(attempt["attempt_id"])
    response.headers["X-AdaOS-Runtime-Source"] = (
        "workspace" if envelope.binding.provider.runtime_root_ref == "workspace" else "trial"
    )
    response.headers["X-AdaOS-Release-Digest"] = envelope.application.release_digest
    response.headers["X-AdaOS-Provider-Kind"] = envelope.binding.provider_kind
    if envelope.binding.provider_release_digest is not None:
        response.headers["X-AdaOS-Provider-Release-Digest"] = envelope.binding.provider_release_digest
    response.headers["X-AdaOS-Package-Digest"] = envelope.binding.package_digest


async def _durable_invocation_replay(journal, observation, response: Response, *, deadline: float | None):
    """Resume delivery/status, never execute an accepted business mutation."""
    from adaos.services.invocation_journal import invocation_responses
    from adaos.apps.api.response_work import run_response_work

    invocation_id = observation.attempt.invocation_id
    # Same-process callers can wait for the original response. Across a
    # restart/process boundary only durable status is known; don't suspend
    # a new interactive request indefinitely behind an absent waiter.
    while invocation_responses.active(journal, invocation_id):
        if observation.attempt.outcome not in {"started", "accepted", "completed"}:
            break
        if observation.attempt.outcome == "completed" and invocation_responses.retains(journal, invocation_id):
            break
        if deadline is not None and time.time() >= deadline:
            break
        await asyncio.sleep(0.05)
        observation = await anyio.to_thread.run_sync(journal.current, invocation_id) or observation
    observation = await anyio.to_thread.run_sync(journal.current, invocation_id) or observation
    attempt = observation.attempt
    result = (await run_response_work(invocation_responses.get, journal, invocation_id)
              if attempt.outcome == "completed" else None)
    response.headers["X-AdaOS-Idempotency-Replay"] = "1"
    if result is not None:
        return result
    if attempt.outcome == "completed":
        failure = InvocationAdmissionError("result_unavailable", "completed_result_not_retained")
    elif attempt.outcome == "failed":
        failure = InvocationAdmissionError(attempt.failure_code, observation.failure_reason or "invocation_failed")
    elif attempt.outcome == "cancelled":
        failure = InvocationAdmissionError("cancelled", observation.failure_reason or "invocation_cancelled_before_acceptance")
    elif attempt.outcome == "outcome_unknown" or attempt.accepted_at is not None:
        failure = InvocationAdmissionError("outcome_unknown", observation.failure_reason or "accepted_invocation_result_pending")
    else:
        failure = InvocationAdmissionError("binding_unavailable", observation.failure_reason or "invocation_reservation_pending")
    error = invocation_failure_http(failure)
    error.detail = {**error.detail, "invocation_id": invocation_id,
                    "attempt": attempt.projection(), "observation": observation.projection()}
    error.headers = {"X-AdaOS-Idempotency-Replay": "1",
                     "X-AdaOS-Invocation-Id": invocation_id, "X-AdaOS-Attempt-Id": attempt.attempt_id}
    raise error


def _require_exact_application_access(application_access):
    decision = _mapping(_mapping(application_access).get("decision"))
    verified = _mapping(_mapping(application_access).get("context"))
    if decision.get("decision") != "allow" or not decision.get("grant_id"):
        raise InvocationAdmissionError("not_authorized", "current_application_grant_required")
    if not verified.get("grant_revision") or not verified.get("grant_set_digest"):
        raise InvocationAdmissionError("authority_invalid", "current_grant_witness_missing")
    return decision, verified


async def _execute_exact_invocation(
    body: ToolCall, request: Request, response: Response, ctx: AgentContext,
    manager: Any, prepared: PreparedInvocation, *,
    payload: dict[str, Any], action_risk: Mapping[str, Any],
    application_access: Mapping[str, Any] | None, trace: str,
    call_started_at: float, phase_timings: Mapping[str, float],
):
    setup_started = time.perf_counter()
    from adaos.services.agent_context import use_ctx
    from adaos.services.applications.invocation_attempt import LocalInvocationAttempt
    from adaos.services.applications.invocation_execution import (
        validate_logical_output, validate_operation_input, verify_current_invocation_access,
    )
    from adaos.services.applications.member_execution import dispatch_member_execution, prepare_member_executor
    from adaos.services.applications.member_invocation import MemberExecutionRequest, verify_member_invocation_origin
    from adaos.services.applications.runtime_channel import RuntimeChannelConflict
    from adaos.services.applications.runtime_selection import application_execution
    from adaos.services.applications.trial_runtime import NativeTrialRuntime, TrialRuntimeUnavailable
    from adaos.services.invocation_journal import InvocationJournal, invocation_responses
    from adaos.apps.api.response_work import run_response_work
    from adaos.services.policy.invocation import admitted_invocation
    from adaos.services.tool_continuations import admitted_tool
    from adaos.services.applications.read_observation import collect_read_timings, observe_read, read_phase
    from adaos.sdk.data.preview_binding import _bind_preview_data_binding

    decision, verified = _require_exact_application_access(application_access)
    chain = _mapping(decision.get("actor_chain"))
    principal = InvocationPrincipal(
        prepared.principal.actor, prepared.principal.subject, prepared.principal.session_ref,
        _first_text(verified.get("holder_ref")) or None,
        _first_text(verified.get("device_ref")) or None,
        bool(chain.get("device_trusted")), bool(chain.get("session_trusted")),
    )
    effect = str(prepared.contract["side_effects"])
    mutating = _action_risk_may_mutate(action_risk) or not _declared_side_effects_are_read_only(effect)
    if mutating and prepared.logical_address is not None and prepared.logical_address.partition_id is not None:
        raise InvocationAdmissionError("not_authorized", "logical_partition_read_required")
    key = prepared.request.idempotency_key
    if mutating and key is None:
        raise InvocationAdmissionError("authority_invalid", "mutation_idempotency_required")
    approval = _mapping(action_risk.get("approval"))
    approval_ref = _first_text(decision.get("approval_id"), approval.get("pending_action_id")) or None
    skill, _, public_tool = body.tool.partition(":")
    binding = prepared.binding
    executor_binding_ms = 0.0
    logical_target = None
    member_executor = None
    if prepared.logical_address is not None:
        from adaos.services.applications.logical_invocation import observe_logical_execution_target

        if prepared.logical_binding is None:
            raise InvocationAdmissionError("authority_invalid", "logical_operation_witness_missing")
        if binding is None:
            # Same input policy as the real local slot. An invalid request
            # cannot learn placement or create even a pre-acceptance attempt.
            await run_response_work(
                validate_operation_input, prepared.logical_binding.operation_contract["input_schema"], payload,
            )
        # Placement follows the original Application and action admission.
        logical_target, route = await anyio.to_thread.run_sync(lambda: observe_logical_execution_target(
            ctx, prepared.launch.application, prepared.logical_address,
            binding if binding is not None else prepared.logical_binding,
            expected_binding_digest=prepared.logical_binding.binding_digest,
        ))
        if route.selected is not None and route.selected.transport == "member":
            if binding is not None:
                await run_response_work(
                    validate_operation_input, prepared.logical_binding.operation_contract["input_schema"], payload,
                )
            phase_started = time.perf_counter()
            member_executor = await anyio.to_thread.run_sync(prepare_member_executor, ctx, prepared, route)
            binding = member_executor.binding
            executor_binding_ms = (time.perf_counter() - phase_started) * 1000.0
        elif binding is None:
            if prepared.deadline_at is not None and time.time() >= prepared.deadline_at:
                raise InvocationAdmissionError("deadline_exceeded", "deadline_before_admission")
            phase_started = time.perf_counter()
            try:
                provider = prepared.requirement.provider.identity
                if provider.runtime_root_ref.startswith("trial:"):
                    trial_runtime = await asyncio.to_thread(
                        NativeTrialRuntime.resolve, ctx, provider.runtime_root_ref.removeprefix("trial:"),
                        prepared.launch.application.release_digest, application_id=prepared.launch.application.application_id,
                    )
                    manager = await _ready_trial_manager_singleflight(trial_runtime, skill)
                else:
                    manager = await _skill_manager_for_context(ctx)
                binding, _ = await asyncio.to_thread(
                    prepare_component_binding, manager, prepared.requirement, public_tool,
                    logical_binding=prepared.logical_binding,
                )
            except (FileNotFoundError, TrialRuntimeUnavailable, RuntimeChannelConflict) as exc:
                raise InvocationAdmissionError("binding_unavailable", "selected_executor_unavailable") from exc
            if binding.contract_digest != canonical_payload_digest(prepared.contract):
                raise InvocationAdmissionError("binding_mismatch", "logical_operation_policy_changed")
            executor_binding_ms = (time.perf_counter() - phase_started) * 1000.0
    if binding is None or (manager is None and member_executor is None):
        raise InvocationAdmissionError("authority_invalid", "local_executor_witness_missing")
    if member_executor is not None:
        _reject_obsolete_projection_read(body, mutating=mutating)
    now = time.time()
    if prepared.deadline_at is not None and now >= prepared.deadline_at:
        raise InvocationAdmissionError("deadline_exceeded", "deadline_before_admission")
    decision_digest, input_digest = await run_response_work(lambda: (
        canonical_payload_digest({
            "decision": decision, "grant_revision": verified["grant_revision"],
            "grant_set_digest": verified["grant_set_digest"], "approval_ref": approval_ref,
        }),
        canonical_payload_digest(payload),
    ))
    invocation_id = "inv:" + uuid4().hex
    envelope = InvocationEnvelope(
        invocation_id=invocation_id, root_invocation_id=invocation_id, parent_invocation_id=None,
        created_at=now, principal=principal, application=prepared.launch.application,
        origin=prepared.launch.origin, effective_scope=ScopeRef("webspace", prepared.launch.origin.webspace_id),
        permission_id=str(decision["permission_id"]),
        app_capability=str(decision["app_capability"]),
        decision_digest=decision_digest,
        grant_ref=str(decision["grant_id"]), approval_ref=approval_ref, binding=binding,
        input_digest=input_digest, effect=effect,
        control=InvocationControl(
            prepared.request.request_id or "req:" + uuid4().hex, key, prepared.deadline_at,
        ),
        admitted_by="node:" + (node_identity_token(getattr(getattr(ctx, "config", None), "node_id", "")) or "local"),
        grant_revision=int(verified["grant_revision"]), grant_set_digest=str(verified["grant_set_digest"]),
        logical_target=logical_target,
    )
    state_dir = Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir())
    durable = (
        InvocationJournal(state_dir)
        if mutating or member_executor is not None or (logical_target is not None and key)
        else None
    )
    attempt = LocalInvocationAttempt(envelope, journal=durable) if member_executor is None else None
    reserved_attempt = attempt.snapshot() if attempt is not None else InvocationAttempt(
        attempt_id="attempt:" + uuid4().hex, invocation_id=envelope.invocation_id,
        ordinal=1, node_ref=envelope.executor_node_ref,
        runtime_root_ref=envelope.binding.provider.runtime_root_ref, started_at=time.time(),
    )

    def remaining() -> float | None:
        deadline = envelope.control.deadline_at
        return None if deadline is None else deadline - time.time()

    def fence_replay():
        if member_executor is not None:
            verify_member_invocation_origin(ctx, envelope)
            return
        with use_ctx(manager.ctx), application_execution(manager.ctx, skill):
            verify_component_binding(manager, envelope.binding)
            verify_current_invocation_access(manager.ctx, envelope)

    if durable is not None:
        fingerprint = await run_response_work(_exact_idempotency_fingerprint, envelope, payload)
        # Do not share a second, process-local acceptance authority with
        # the durable mutation journal. A live legacy/read reservation of
        # the same namespace also cannot be turned into a fresh mutation.
        with _TOOL_CALL_IDEMPOTENCY_LOCK:
            _tool_call_idempotency_cleanup(time.time())
            if (principal.actor.ref(), envelope.effective_scope.ref(), key) in _TOOL_CALL_IDEMPOTENCY_CACHE:
                raise InvocationAdmissionError("idempotency_conflict", "ephemeral_intent_already_exists")

        def fingerprint_on_previous_executor(original: InvocationEnvelope) -> str:
            # Leave the current actor, release and operation contract in the
            # fingerprint. A recorded result can survive a new physical slot.
            previous_slot = replace(binding, runtime_slot_ref=original.binding.runtime_slot_ref,
                                    resolved_manifest_digest=original.binding.resolved_manifest_digest)
            return _exact_idempotency_fingerprint(replace(envelope, binding=previous_slot), payload)

        def reserve():
            reservation = durable.reserve(
                envelope, reserved_attempt, fingerprint,
                fingerprint_on_previous_executor=fingerprint_on_previous_executor if logical_target is not None else None,
            )
            if reservation.owner:
                invocation_responses.active(durable, envelope.invocation_id, True)
            return reservation
        reservation = await anyio.to_thread.run_sync(reserve)
        mode, idempotency_key, entry = "durable_owner", key, None
        if not reservation.owner:
            result = await _durable_invocation_replay(durable, reservation.observation, response,
                                                       deadline=envelope.control.deadline_at)
            with admitted_invocation(envelope):
                await anyio.to_thread.run_sync(fence_replay)
            if idempotency_key:
                response.headers["X-AdaOS-Idempotency-Key"] = idempotency_key
            same_local_executor = member_executor is None and reservation.observation.attempt.node_ref == envelope.executor_node_ref
            _remember_exact_execution(ctx, request, response, envelope, manager if same_local_executor else None, result)
            return result
    elif key:
        journal = InvocationJournal(state_dir)
        if await anyio.to_thread.run_sync(journal.has_intent, principal, envelope.effective_scope, key):
            raise InvocationAdmissionError("idempotency_conflict", "durable_intent_already_exists")

        def reserve_read():
            fingerprint = _exact_idempotency_fingerprint(envelope, payload)
            return _tool_call_idempotency_begin(body, request, admitted_fingerprint=fingerprint)

        mode, idempotency_key, entry = await run_response_work(reserve_read)
    else:
        mode, idempotency_key, entry = "bypass", "", None
    if idempotency_key:
        response.headers["X-AdaOS-Idempotency-Key"] = idempotency_key

    if mode in {"cached", "wait"} and entry is not None:
        result = (
            await run_response_work(_tool_call_idempotency_replay, entry, response)
            if mode == "cached" else await _tool_call_idempotency_wait(entry, response, timeout_s=remaining())
        )
        # A waiting result is not a grant. Revocation or cutover while the
        # original accepted operation ran must prevent delivering it here.
        with admitted_invocation(envelope):
            await anyio.to_thread.run_sync(fence_replay)
        _remember_exact_execution(ctx, request, response, envelope, manager, result)
        return result

    dispatch_started = time.perf_counter()

    if member_executor is not None:
        assert durable is not None
        dispatch = MemberExecutionRequest(envelope, reserved_attempt.attempt_id, payload, mutating)
        try:
            with admitted_invocation(envelope):
                report, value, failure = await anyio.to_thread.run_sync(lambda: dispatch_member_execution(
                    ctx, member_executor, dispatch, durable,
                    validate_result=lambda result: validate_logical_output(prepared.logical_binding, result),
                ))
                if failure is not None:
                    error = invocation_failure_http(failure)
                    error.detail = {**error.detail, "invocation_id": envelope.invocation_id, "attempt": report.projection()}
                    if idempotency_key:
                        error.headers = {"X-AdaOS-Idempotency-Key": idempotency_key}
                    raise error
                await anyio.to_thread.run_sync(fence_replay)
            _reject_obsolete_projection_read(body, mutating=mutating)
            result = {"ok": True, "result": value, "trace_id": trace,
                      "invocation": envelope.projection(), "attempt": report.projection()}
            with anyio.CancelScope(shield=True):
                await run_response_work(invocation_responses.put, durable, envelope.invocation_id, result)
            _remember_exact_execution(ctx, request, response, envelope, None, result)
            response.headers["Server-Timing"] = f"member_dispatch;dur={(time.perf_counter()-dispatch_started)*1000.0:.3f}"
            return result
        finally:
            invocation_responses.active(durable, envelope.invocation_id, False)

    execution_started = execution_finished = dispatch_started

    @observe_read("application.invocation_local_execution", log=False)
    def run_local(on_read_execution_deadline=None):
        nonlocal execution_started, execution_finished
        execution_started = time.perf_counter()
        try:
            admitted_body = body.model_copy(update={"arguments": payload, "invocation_context_ref": None})
            _reject_obsolete_projection_read(body, mutating=mutating)
            budget = remaining()
            if budget is not None and budget <= 0:
                raise InvocationAdmissionError("deadline_exceeded", "deadline_before_dispatch")
            with use_ctx(manager.ctx), admitted_tool(
                ctx, manager, admitted_body, request, mutating=mutating,
            ), _bind_preview_data_binding(None):
                if mutating:
                    with _workspace_runtime_lock(skill):
                        budget = remaining()
                        if budget is not None and budget <= 0:
                            raise InvocationAdmissionError("deadline_exceeded", "deadline_before_dispatch")
                        return manager.run_tool(skill, public_tool, payload, timeout=budget)
                with read_phase("runtime_call"):
                    return manager.run_tool(
                        skill, public_tool, payload, on_read_execution_deadline=on_read_execution_deadline,
                        **({"prepared_runtime": prepared.component_runtime} if prepared.component_runtime is not None else {}),
                    )
        finally:
            execution_finished = time.perf_counter()

    try:
        with admitted_invocation(envelope, attempt=attempt), collect_read_timings(phase_timings, prefix="execution"):
            budget = remaining()
            if budget is not None and budget <= 0:
                raise InvocationAdmissionError("deadline_exceeded", "deadline_before_dispatch")
            if mutating:
                result_value = await anyio.to_thread.run_sync(run_local)
            else:
                # Bound the read waiter separately so the dispatch worker can
                # run the handler and keep its capacity slot until it exits.
                loop = asyncio.get_running_loop()
                read_timeout = asyncio.timeout(budget)
                waiting_for_read = True

                def shorten_read_deadline(deadline_at: float) -> None:
                    current_deadline = read_timeout.when()
                    if waiting_for_read and not read_timeout.expired() and (
                        current_deadline is None or deadline_at < current_deadline
                    ):
                        read_timeout.reschedule(deadline_at)

                def on_read_execution_deadline(deadline_at: float) -> None:
                    loop_deadline = loop.time() + (deadline_at - time.monotonic())
                    loop.call_soon_threadsafe(shorten_read_deadline, loop_deadline)

                async with read_timeout:
                    worker = asyncio.create_task(anyio.to_thread.run_sync(run_local, on_read_execution_deadline))
                    try:
                        result_value = await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        worker.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
                        raise
                    finally:
                        waiting_for_read = False
        if not attempt.accepted():
            raise InvocationAdmissionError("authority_invalid", "attempt_acceptance_missing")
        _reject_obsolete_projection_read(body, mutating=mutating)
        def normalize_result(value):
            from fastapi.encoders import jsonable_encoder
            plain = jsonable_encoder(value)
            if prepared.logical_binding is not None:
                validate_logical_output(prepared.logical_binding, plain)
            return plain, canonical_payload_digest({"result": plain})

        result_value, result_digest = await run_response_work(normalize_result, result_value)
        observed = (await anyio.to_thread.run_sync(
            lambda: attempt.finish("completed", result_digest=result_digest),
        ) if durable is not None else attempt.finish("completed", result_digest=result_digest))
        result = {
            "ok": True, "result": result_value, "trace_id": trace,
            "invocation": envelope.projection(), "attempt": observed.projection(),
        }
        if durable is not None:
            with anyio.CancelScope(shield=True):
                await run_response_work(invocation_responses.put, durable, envelope.invocation_id, result)
    except BaseException as exc:
        accepted = attempt.cancel()
        if accepted and mutating:
            failure = InvocationAdmissionError("outcome_unknown", "accepted_mutation_result_unavailable")
            outcome = "outcome_unknown"
        elif isinstance(exc, InvocationAdmissionError):
            failure = exc
            outcome = "cancelled" if exc.code == "cancelled" else "failed"
        elif isinstance(exc, HTTPException) and _mapping(exc.detail).get("code") == "obsolete_projection_read":
            failure = InvocationAdmissionError("context_stale", "materialization_changed")
            outcome = "failed"
        elif isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
            failure = InvocationAdmissionError("cancelled", "invocation_cancelled")
            outcome = "cancelled"
        elif isinstance(exc, TimeoutError):
            failure = InvocationAdmissionError("deadline_exceeded", "invocation_deadline_exceeded")
            outcome = "failed"
        elif isinstance(exc, (CallerAccessDenied, PermissionError)):
            failure = InvocationAdmissionError("not_authorized", "executor_access_denied")
            outcome = "failed"
        else:
            failure = InvocationAdmissionError(
                "execution_failed" if accepted else "binding_unavailable",
                "local_executor_failed",
            )
            outcome = "failed"
        try:
            if durable is not None:
                # Even a cancelled HTTP waiter must preserve the terminal
                # observation if the owner journal remains available.
                with anyio.CancelScope(shield=True):
                    observed = await anyio.to_thread.run_sync(
                        lambda: attempt.finish(outcome, failure_code=failure.code, reason=failure.reason),
                    )
            else:
                observed = attempt.finish(outcome, failure_code=failure.code)
        except InvocationAdmissionError as journal_failure:
            # Acceptance is already durable if effects began. Failure to
            # commit a terminal result must never become success or replay.
            failure = (InvocationAdmissionError("outcome_unknown", "invocation_terminal_receipt_unavailable")
                       if accepted else journal_failure)
            observed = attempt.finish("outcome_unknown" if accepted else "failed",
                                      failure_code=failure.code, persist=False)
        # Retain the actual failure site for diagnosis without storing the
        # exception message, source path, argument values or traceback locals.
        failure_frame = exc.__traceback__
        while failure_frame is not None and failure_frame.tb_next is not None:
            failure_frame = failure_frame.tb_next
        failure_site = (
            f"{Path(failure_frame.tb_frame.f_code.co_filename).name}:"
            f"{failure_frame.tb_frame.f_code.co_name}:{failure_frame.tb_lineno}"
            if failure_frame is not None else "-"
        )
        _log.warning(
            "admitted invocation failed invocation=%s attempt=%s accepted=%s failure=%s reason=%s exception=%s site=%s",
            envelope.invocation_id, observed.attempt_id, accepted, failure.code, failure.reason,
            type(exc).__name__, failure_site[:160],
        )
        error = invocation_failure_http(failure)
        error.detail = {**error.detail, "invocation_id": envelope.invocation_id,
                        "attempt": observed.projection()}
        if idempotency_key:
            error.headers = {"X-AdaOS-Idempotency-Key": idempotency_key}
        if mode == "owner" and entry is not None:
            if accepted:
                _tool_call_idempotency_store_http_error(entry, error)
            else:
                _tool_call_idempotency_release_unaccepted(entry, error)
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
            raise
        raise error from exc
    finally:
        if durable is not None:
            invocation_responses.active(durable, envelope.invocation_id, False)
    if mode == "owner" and entry is not None:
        with anyio.CancelScope(shield=True):
            await run_response_work(_tool_call_idempotency_store_result, entry, result)
    _remember_exact_execution(ctx, request, response, envelope, manager, result)
    dispatch_finished = time.perf_counter()
    response.headers["Server-Timing"] = ", ".join([
        f"runtime-selection;dur={float(phase_timings.get('runtime_selection_ms') or 0):.1f}",
        f"selection-worker-queue;dur={float(phase_timings.get('selection_worker_queue_ms') or 0):.1f}",
        f"selection-desktop-principal;dur={float(phase_timings.get('selection_desktop_principal_ms') or 0):.1f}",
        f"selection-launch;dur={float(phase_timings.get('selection_launch_ms') or 0):.1f}",
        f"selection-component;dur={float(phase_timings.get('selection_component_ms') or 0):.1f}",
        f"selection-runtime;dur={float(phase_timings.get('selection_runtime_ms') or 0):.1f}",
        *(f"selection-trial-{label};dur={phase_timings[key]:.1f}"
          for label, key in (
              ("queue", "selection_trial_worker_queue_ms"),
              ("resolution", "selection_trial_resolution_ms"),
              ("manager", "selection_trial_manager_ms"),
          ) if key in phase_timings),
        f"selection-prepare-binding;dur={float(phase_timings.get('selection_prepare_binding_ms') or 0):.1f}",
        f"application-admission;dur={float(phase_timings.get('application_admission_ms') or 0):.1f}",
        f"application-projection;dur={float(phase_timings.get('application_projection_ms') or 0):.1f}",
        f"application-decision;dur={float(phase_timings.get('application_access_decision_ms') or 0):.1f}",
        f"application-decision-queue;dur={float(phase_timings.get('application_access_queue_ms') or 0):.1f}",
        f"application-decision-work;dur={float(phase_timings.get('application_access_work_ms') or 0):.1f}",
        f"action-admission;dur={float(phase_timings.get('action_admission_ms') or 0):.1f}",
        f"executor-binding;dur={executor_binding_ms:.1f}",
        f"invocation-setup;dur={(dispatch_started - setup_started) * 1000:.1f}",
        f"dispatch-queue;dur={(execution_started - dispatch_started) * 1000:.1f}",
        f"local-execution;dur={(execution_finished - execution_started) * 1000:.1f}",
        *(f"worker-{label};dur={phase_timings[key]:.1f}" for label, key in (
            ("runtime", "execution.application.invocation_local_execution.runtime_call"),
            ("release-authority", "execution.application.invocation_release_authority.total"),
            ("slot-verification", "execution.application.invocation_local_execution.slot_verification"),
            ("access-verification", "execution.application.invocation_local_execution.access_verification"),
            ("access-desktop", "execution.application.invocation_local_execution.access_desktop"),
            ("access-grant-set", "execution.application.invocation_local_execution.access_grant_set"),
            ("acceptance", "execution.application.invocation_local_execution.acceptance"),
            ("provider-call", "execution.application.invocation_local_execution.provider_call"),
            ("result-resolution", "execution.application.invocation_local_execution.result_resolution"),
        ) if key in phase_timings),
        f"result-settlement;dur={(dispatch_finished - execution_finished) * 1000:.1f}",
        f"skill-dispatch;dur={(dispatch_finished - dispatch_started) * 1000:.1f}",
        f"total;dur={(dispatch_finished - call_started_at) * 1000:.1f}",
    ])
    return result


async def _call_tool_impl(
    body: ToolCall,
    request: Request,
    response: Response,
    ctx: AgentContext = Depends(get_ctx),
    *,
    trial_runtime=None,
    resolved_manager=None,
    shared_provider_address: tuple[str, str, str] | None = None,
    outer_timings: Mapping[str, float] | None = None,
    implicit_dev_webspace: bool | None = None,
    prepared_invocation: PreparedInvocation | None = None,
    compatibility_route: ToolCompatibilityRoute | None = None,
):
    from adaos.services.applications.runtime_channel import RuntimeChannelConflict
    call_started_at = float(
        _mapping(outer_timings).get("request_started_at") or time.perf_counter()
    )
    phase_timings: dict[str, float] = {
        key: float(value)
        for key, value in _mapping(outer_timings).items()
        if key != "request_started_at"
    }
    # Разбираем "<skill_name>:<public_tool_name>"
    if ":" not in body.tool:
        raise HTTPException(status_code=400, detail="tool must be in '<skill_name>:<public_tool_name>' format")

    skill_name, public_tool = body.tool.split(":", 1)
    if not skill_name or not public_tool:
        raise HTTPException(status_code=400, detail="invalid tool spec")

    # Используем общий путь исполнения как в CLI (SkillManager.run_tool)
    payload: Dict[str, Any] = dict(body.arguments or {})
    routing_payload = dict(payload)
    routing_context = _mapping(body.context)
    context_webspace_id = str(routing_context.get("webspace_id") or "").strip()
    if context_webspace_id:
        routing_payload["webspace_id"] = context_webspace_id
    phase_started = time.perf_counter()
    if implicit_dev_webspace is None:
        implicit_dev_webspace = (not body.dev) and await asyncio.to_thread(
            _webspace_uses_dev_runtime,
            routing_payload,
        )
    phase_timings["webspace_runtime_recheck_ms"] = (
        time.perf_counter() - phase_started
    ) * 1000.0
    if current_caller_scope() is not None and (body.dev or implicit_dev_webspace):
        raise HTTPException(status_code=403, detail="scoped_caller_dev_runtime_not_supported")

    phase_started = time.perf_counter()
    semantic_first = prepared_invocation is not None and prepared_invocation.binding is None
    mgr = resolved_manager if semantic_first else resolved_manager or (
        await _ready_trial_manager_singleflight(trial_runtime, skill_name)
        if trial_runtime is not None
        else await _skill_manager_for_context(ctx)
    )
    phase_timings["manager_resolution_ms"] = (
        time.perf_counter() - phase_started
    ) * 1000.0
    if trial_runtime is not None:
        implicit_dev_webspace = False
    phase_started = time.perf_counter()
    implicit_dev_runtime_available = bool(
        implicit_dev_webspace
        and await asyncio.to_thread(
            _implicit_dev_runtime_available,
            ctx,
            mgr,
            skill_name,
        )
    )
    phase_timings["dev_runtime_availability_ms"] = (
        time.perf_counter() - phase_started
    ) * 1000.0
    if implicit_dev_runtime_available:
        body = body.model_copy(update={"dev": True})

    preview_data_binding = None
    phase_timings["preview_data_binding_ms"] = 0.0
    if body.dev:
        phase_started = time.perf_counter()
        preview_data_binding = await asyncio.to_thread(
            _verified_preview_data_binding, body=body, ctx=ctx, skill_name=skill_name,
        )
        phase_timings["preview_data_binding_ms"] = (time.perf_counter() - phase_started) * 1000.0

    simulation = _mapping(_mapping(body.context).get("dev_role_simulation"))
    if simulation.get("verified") is True and not body.dev:
        # A simulated role must never escape to an installed/stable fallback.
        # Development webspaces may legitimately call a stable dependency, but
        # that call runs with the authenticated caller, not an emulated role.
        raise HTTPException(
            status_code=409,
            detail={
                "error": "dev_role_simulation_runtime_unavailable",
                "tool": body.tool,
                "message": "The selected skill has no active DEV runtime for role simulation.",
            },
        )

    if body.dev:
        phase_started = time.perf_counter()
        await asyncio.to_thread(_maybe_sync_dev_runtime, ctx, mgr, skill_name)
        phase_timings["dev_runtime_sync_ms"] = (
            time.perf_counter() - phase_started
        ) * 1000.0

    accepting_new_work = is_accepting_new_work()
    # Preserve the cheap legacy path for obviously read-only calls while the
    # runtime is ready. A read intent or a lifecycle exception, however, must
    # always be authorized from the active resolved manifest.
    if (
        prepared_invocation is None
        and trial_runtime is None
        and not body.dev
        and accepting_new_work
        and body.intent != "read"
        and _looks_readonly_tool(public_tool)
    ):
        declared_side_effects = ""
        declared_approval_scope: dict[str, Any] = {}
        declared_component_permissions: tuple[str, ...] = ()
        declared_application_access: dict[str, Any] = {}
    else:
        phase_started = time.perf_counter()
        declared_contract = (
            dict(prepared_invocation.contract)
            if prepared_invocation is not None
            else await _dev_declared_tool_contract_singleflight(
                mgr,
                skill_name=skill_name,
                public_tool=public_tool,
            )
            if body.dev
            else await asyncio.to_thread(
                _declared_tool_contract,
                mgr,
                skill_name=skill_name,
                public_tool=public_tool,
                dev=False,
            )
        )
        declared_side_effects = str(declared_contract.get("side_effects") or "")
        declared_approval_scope = dict(
            declared_contract.get("approval_scope")
            if isinstance(declared_contract.get("approval_scope"), Mapping)
            else {}
        )
        declared_component_permissions = tuple(
            str(item)
            for item in declared_contract.get("permissions") or ()
            if str(item)
        )
        declared_application_access = dict(
            declared_contract.get("application_access")
            if isinstance(declared_contract.get("application_access"), Mapping)
            else {}
        )
        if declared_contract.get("permissions_source") == "legacy_side_effects":
            _log.warning(
                "legacy component capability recovered from declared side effects tool=%s permission=%s",
                body.tool,
                ",".join(declared_component_permissions),
            )
        phase_timings["contract_resolution_ms"] = (
            time.perf_counter() - phase_started
        ) * 1000.0
    trusted_read_only = _declared_side_effects_are_read_only(declared_side_effects)
    _enforce_preview_data_binding_access(
        preview_data_binding,
        tool=body.tool,
        read_only=trusted_read_only,
    )
    _enforce_dev_role_simulation_effects(body, read_only=trusted_read_only)
    if body.intent == "read" and not trusted_read_only:
        runtime_contract = {"runtime_status": "semantic_prepared"} if semantic_first else await asyncio.to_thread(
            _runtime_contract_diagnostics,
            mgr,
            skill_name,
            dev=bool(body.dev),
        )
        _log.warning(
            "tool intent mismatch tool=%s requested=read declared=%s runtime_space=%s version=%s slot=%s manifest=%s",
            body.tool,
            declared_side_effects or "undeclared",
            runtime_contract.get("runtime_space"),
            runtime_contract.get("runtime_version"),
            runtime_contract.get("runtime_slot"),
            runtime_contract.get("resolved_manifest"),
        )
        raise HTTPException(
            status_code=409,
            detail={
                "error": "tool_intent_mismatch",
                "tool": body.tool,
                "requested_intent": "read",
                "declared_side_effects": declared_side_effects or "undeclared",
                "runtime_space": runtime_contract.get("runtime_space"),
                "runtime_version": runtime_contract.get("runtime_version"),
                "runtime_slot": runtime_contract.get("runtime_slot"),
                "runtime_status": runtime_contract.get("runtime_status"),
                "retryable": False,
            },
        )
    if not accepting_new_work and not trusted_read_only:
        raise HTTPException(
            status_code=503,
            detail={"error": "node_draining", "tool": body.tool, "retryable": True},
        )

    trace = attach_http_trace_headers(request.headers, response.headers)
    context = _mapping(body.context)
    meta = _project_tool_context_meta(_mapping(payload.get("_meta")), context)
    action_source = _first_text(meta.get("action_source"), context.get("action_source"))
    if not action_source:
        meta["action_source"] = "api_tool_call"
        meta.setdefault("origin_label", "API")
    meta.setdefault("tool", body.tool)
    meta.setdefault("tool_name", body.tool)
    if preview_data_binding:
        meta["verified_preview_data_binding"] = {
            key: copy.deepcopy(value)
            for key, value in preview_data_binding.items()
            if not str(key).startswith("_")
        }
    if body.idempotency_key:
        meta.setdefault("idempotency_key", body.idempotency_key)
    if body.request_id:
        meta.setdefault("request_id", body.request_id)
    payload["_meta"] = meta
    webspace_id = _resolve_tool_webspace_id(payload)
    conf = getattr(ctx, "config", None)
    local_node_id = node_identity_token(getattr(conf, "node_id", ""))
    target_node_id = _resolve_target_node_id(payload, local_node_id=local_node_id)
    if trial_runtime is not None and target_node_id and target_node_id != local_node_id:
        raise HTTPException(status_code=409, detail={"error": "trial_runtime_unavailable", "message": "Trial node forwarding is not admitted"})
    phase_started = time.perf_counter()
    body, application_access = await _authorize_application_tool_call(
        body=body,
        request=request,
        ctx=ctx,
        skill_name=skill_name,
        public_tool=public_tool,
        manager=mgr,
        declared_side_effects=declared_side_effects,
        component_capabilities=declared_component_permissions,
        application_contract=declared_application_access,
        phase_timings=phase_timings,
        **({"prepared_invocation": prepared_invocation, "execution_payload": payload} if prepared_invocation is not None else {}),
    )
    phase_timings["application_admission_ms"] = (
        time.perf_counter() - phase_started
    ) * 1000.0
    if current_caller_scope() is not None and current_caller_scope().kind == "webspace":
        from adaos.services.policy.application import current_application
        if current_application() is None:
            raise HTTPException(status_code=403, detail="desktop_application_authority_required")
    verified_runtime = _mapping(_mapping(application_access).get("context"))
    if shared_provider_address and (
        tuple(verified_runtime.get(key) for key in ("application_id", "release_digest", "package_digest"))
        != shared_provider_address
        or verified_runtime.get("webspace_id") != _resolve_tool_webspace_id(payload, context=body.context)
        or not str(verified_runtime.get("runtime_root_ref") or "").startswith("trial:")
    ):
        raise HTTPException(status_code=409, detail={"error": "trial_runtime_unavailable",
                            "message": "Shared provider changed during Application admission"})
    if (
        prepared_invocation is None
        and not body.dev
        and trial_runtime is None
        and str(verified_runtime.get("runtime_root_ref") or "").startswith("trial:")
        and verified_runtime.get("package_digest")
    ):
        # A shared modal is addressed by its embedding page. Its provider was
        # resolved and authorized above, but the page's exact Trial did not own
        # this skill, leaving the initial manager on Workspace. Bind the exact
        # authorized provider executor, then repeat contract/intent/access
        # admission against that immutable package before any execution. Never
        # suppress the channel fence or execute the old Workspace package.
        from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable

        try:
            provider_trial = await _selected_trial_exact_singleflight(
                ctx, _resolve_tool_webspace_id(payload, context=body.context),
                str(verified_runtime["application_id"]),
                str(verified_runtime["release_digest"]),
                "skill", skill_name, True,
            )
            if provider_trial is None:
                raise TrialRuntimeUnavailable("The authorized shared provider has no exact Trial executor")
            provider_manager = await _ready_trial_manager_singleflight(provider_trial, skill_name)
        except (TrialRuntimeUnavailable, FileNotFoundError, RuntimeChannelConflict) as exc:
            raise HTTPException(status_code=409, detail={
                "error": "trial_runtime_unavailable", "retryable": False, "message": str(exc),
            }) from exc
        await _authorize_scoped_tool_call(body, ctx, provider_trial, resolved_manager=provider_manager)
        provider_context = {**dict(body.context or {}),
                            "runtime_selection": provider_trial.identity(skill_name)}
        return await _call_tool_impl(
            body.model_copy(update={"context": provider_context}), request, response, ctx,
            trial_runtime=provider_trial, resolved_manager=provider_manager,
            outer_timings={**phase_timings, "request_started_at": call_started_at},
            compatibility_route=compatibility_route,
        )
    _apply_application_runtime_headers(response, application_access)
    gate_started_at = time.perf_counter()
    action_risk = await _enforce_runtime_action_gate(
        body=body,
        skill_name=skill_name,
        public_tool=public_tool,
        payload=payload,
        target_node_id=target_node_id,
        local_node_id=local_node_id,
        forced_side_effect_class=declared_side_effects,
        approval_scope=declared_approval_scope,
        application_access=application_access,
        ctx=ctx,
        **({"strict_application": True} if prepared_invocation is not None else {}),
    )
    mutating_call = _action_risk_may_mutate(action_risk)
    gate_done_at = time.perf_counter()
    phase_timings["action_admission_ms"] = (
        gate_done_at - gate_started_at
    ) * 1000.0
    if prepared_invocation is not None:
        # Reuse the common manifest, intent, current Application access and
        # action-approval gates above. The local exact executor below cannot
        # auto-sync, repair, forward, or substitute a provider after admission.
        if conf and _should_proxy_tool_call_to_target(
            conf=conf, tool_name=body.tool, target_node_id=target_node_id,
            local_node_id=local_node_id,
        ):
            raise InvocationAdmissionError("binding_unavailable", "remote_invocation_adapter_required")
        decision = _mapping(_mapping(application_access).get("decision"))
        if decision.get("decision") == "pending_action":
            # An approved pending action can materialize a real grant. Do
            # not promote an input approval hint or a pending permission to
            # allow: re-read the actual current grant after the owner action.
            body, application_access = await _authorize_application_tool_call(
                body=body, request=request, ctx=ctx, skill_name=skill_name,
                public_tool=public_tool, manager=mgr, declared_side_effects=declared_side_effects,
                component_capabilities=declared_component_permissions,
                application_contract=declared_application_access,
                prepared_invocation=prepared_invocation, execution_payload=payload,
            )
        return await _execute_exact_invocation(
            body, request, response, ctx, mgr, prepared_invocation,
            payload=payload, action_risk=action_risk, application_access=application_access,
            trace=trace, call_started_at=call_started_at, phase_timings=phase_timings,
        )
    compatibility_effect: ToolCompatibilityEffect = "unknown"
    if mutating_call:
        compatibility_effect = "may_mutate"
    elif trusted_read_only:
        compatibility_effect = "read"
    if compatibility_route is not None:
        record_tool_compatibility(compatibility_route, "dispatch_ready", compatibility_effect)
    if conf and _should_proxy_tool_call_to_target(
        conf=conf,
        tool_name=body.tool,
        target_node_id=target_node_id,
        local_node_id=local_node_id,
    ):
        proxied = await _proxy_tool_call_to_node(
            conf=conf,
            request=request,
            body=body,
            payload=payload,
            target_node_id=target_node_id,
        )
        proxied.setdefault("trace_id", trace)
        return proxied
    # Пробуем локально; если навык отсутствует на узле-хабе — проксируем на member
    local_execution_started = False
    try:
        started_at = time.perf_counter()
        local_timings: Dict[str, float] = {}
        if trial_runtime is None and not body.dev:
            service_started_at = time.perf_counter()
            service_started = await _ensure_on_demand_service_started(skill_name)
            if service_started:
                local_timings["service_startup_ms"] = (
                    time.perf_counter() - service_started_at
                ) * 1000.0

        def _invoke_admitted_tool(*, dev: bool = False) -> Any:
            from adaos.services.tool_continuations import admitted_tool
            from adaos.sdk.data.preview_binding import _bind_preview_data_binding

            admitted_body = body.model_copy(update={"arguments": payload})
            with admitted_tool(
                ctx, mgr, admitted_body, request, mutating=mutating_call
            ), _bind_preview_data_binding(preview_data_binding):
                if dev:
                    return mgr.run_dev_tool(skill_name, public_tool, payload, timeout=body.timeout)
                return mgr.run_tool(skill_name, public_tool, payload, timeout=body.timeout)

        def _run_local_tool_unlocked() -> Any:
            nonlocal local_execution_started
            if trial_runtime is not None:
                from adaos.services.agent_context import use_ctx

                local_execution_started = True
                stage_started = time.perf_counter()
                try:
                    with use_ctx(mgr.ctx):
                        return _invoke_admitted_tool()
                finally:
                    # Trial-backed Applications use the same execution path but
                    # previously reported a misleading 0 ms skill-dispatch in
                    # Server-Timing. Keep the public latency split trustworthy;
                    # it is the basis of the Management first-paint RCA.
                    local_timings["run_tool_ms"] = (
                        time.perf_counter() - stage_started
                    ) * 1000.0
            if not body.dev and _should_autosync_workspace_runtime(
                tool_name=body.tool,
                declared_read_only=trusted_read_only,
            ):
                stage_started = time.perf_counter()
                _maybe_sync_workspace_runtime(ctx, mgr, skill_name)
                local_timings["autosync_ms"] = (time.perf_counter() - stage_started) * 1000.0
            if (
                not body.dev
                and mutating_call
                and _workspace_skill_source_exists(ctx, skill_name)
                and not _runtime_ready(mgr, skill_name)
            ):
                prepare_started = time.perf_counter()
                prepared = _repair_workspace_runtime(ctx, mgr, skill_name, webspace_id=webspace_id)
                local_timings["prepare_ms"] = (time.perf_counter() - prepare_started) * 1000.0
                if not prepared:
                    raise FileNotFoundError(f"workspace runtime for skill '{skill_name}' is not ready")
            stage_started = time.perf_counter()
            if body.dev:
                try:
                    local_execution_started = True
                    return _invoke_admitted_tool(dev=True)
                finally:
                    local_timings["run_tool_ms"] = (time.perf_counter() - stage_started) * 1000.0
            try:
                local_execution_started = True
                return _invoke_admitted_tool()
            finally:
                local_timings["run_tool_ms"] = (time.perf_counter() - stage_started) * 1000.0

        def _run_local_tool() -> Any:
            _reject_obsolete_projection_read(body, mutating=mutating_call)
            guard_required = mutating_call or _workspace_runtime_guard_required(
                ctx,
                skill_name,
                tool_name=body.tool,
                declared_read_only=trusted_read_only,
            )
            if body.dev or not guard_required:
                return _run_local_tool_unlocked()
            lock_started = time.perf_counter()
            with _workspace_runtime_lock(skill_name):
                local_timings["workspace_lock_ms"] = (time.perf_counter() - lock_started) * 1000.0
                return _run_local_tool_unlocked()

        result = await anyio.to_thread.run_sync(_run_local_tool)
        _reject_obsolete_projection_read(body, mutating=mutating_call)
        if compatibility_route is not None:
            record_tool_compatibility(compatibility_route, "local_result", compatibility_effect)
        took_ms = (time.perf_counter() - started_at) * 1000.0
        total_ms = (time.perf_counter() - call_started_at) * 1000.0
        admission_ms = sum(
            float(phase_timings.get(key) or 0.0)
            for key in (
                "runtime_selection_ms",
                "scope_admission_ms",
                "availability_admission_ms",
                "application_admission_ms",
                "action_admission_ms",
            )
        )
        skill_startup_ms = float(local_timings.get("service_startup_ms") or 0.0) + float(
            local_timings.get("prepare_ms") or 0.0
        )
        # Keep the coarse groups for dashboards and expose the individual
        # gates for a browser/operator RCA.  Without this split a 700 ms
        # permission lookup and a 700 ms runtime selection were both reported
        # merely as `admission`, which made cold-page regressions opaque.
        server_timing_parts = [
            f"admission;dur={admission_ms:.1f}",
            f"webspace-runtime;dur={float(phase_timings.get('webspace_runtime_classification_ms') or 0.0):.1f}",
            f"webspace-runtime-recheck;dur={float(phase_timings.get('webspace_runtime_recheck_ms') or 0.0):.1f}",
            f"dev-runtime-availability;dur={float(phase_timings.get('dev_runtime_availability_ms') or 0.0):.1f}",
            f"preview-data-binding;dur={float(phase_timings.get('preview_data_binding_ms') or 0.0):.1f}",
            f"dev-runtime-sync;dur={float(phase_timings.get('dev_runtime_sync_ms') or 0.0):.1f}",
            f"runtime-selection;dur={float(phase_timings.get('runtime_selection_ms') or 0.0):.1f}",
            f"scope-admission;dur={float(phase_timings.get('scope_admission_ms') or 0.0):.1f}",
            f"availability-admission;dur={float(phase_timings.get('availability_admission_ms') or 0.0):.1f}",
            f"application-admission;dur={float(phase_timings.get('application_admission_ms') or 0.0):.1f}",
            f"application-runtime;dur={float(phase_timings.get('application_runtime_resolution_ms') or 0.0):.1f}",
            f"application-identity;dur={float(phase_timings.get('application_identity_resolution_ms') or 0.0):.1f}",
            f"application-decision;dur={float(phase_timings.get('application_access_decision_ms') or 0.0):.1f}",
            f"application-projection;dur={float(phase_timings.get('application_projection_ms') or 0.0):.1f}",
            f"action-admission;dur={float(phase_timings.get('action_admission_ms') or 0.0):.1f}",
            f"skill-startup;dur={skill_startup_ms:.1f}",
            f"skill-dispatch;dur={float(local_timings.get('run_tool_ms') or 0.0):.1f}",
        ]
        server_timing = ", ".join(server_timing_parts)
        response.headers["Server-Timing"] = server_timing
        _log.debug(
            "tools.call profile tool=%s total_ms=%.1f webspace_runtime_ms=%.1f "
            "webspace_runtime_recheck_ms=%.1f dev_runtime_availability_ms=%.1f "
            "preview_data_binding_ms=%.1f dev_runtime_sync_ms=%.1f runtime_selection_ms=%.1f "
            "scope_admission_ms=%.1f availability_admission_ms=%.1f "
            "manager_resolution_ms=%.1f contract_resolution_ms=%.1f "
            "application_admission_ms=%.1f application_runtime_resolution_ms=%.1f "
            "application_identity_resolution_ms=%.1f application_access_decision_ms=%.1f "
            "application_projection_ms=%.1f application_observation_ms=%.1f "
            "action_admission_ms=%.1f "
            "workspace_lock_ms=%.1f autosync_ms=%.1f skill_startup_ms=%.1f "
            "skill_dispatch_ms=%.1f",
            body.tool,
            total_ms,
            float(phase_timings.get("webspace_runtime_classification_ms") or 0.0),
            float(phase_timings.get("webspace_runtime_recheck_ms") or 0.0),
            float(phase_timings.get("dev_runtime_availability_ms") or 0.0),
            float(phase_timings.get("preview_data_binding_ms") or 0.0),
            float(phase_timings.get("dev_runtime_sync_ms") or 0.0),
            float(phase_timings.get("runtime_selection_ms") or 0.0),
            float(phase_timings.get("scope_admission_ms") or 0.0),
            float(phase_timings.get("availability_admission_ms") or 0.0),
            float(phase_timings.get("manager_resolution_ms") or 0.0),
            float(phase_timings.get("contract_resolution_ms") or 0.0),
            float(phase_timings.get("application_admission_ms") or 0.0),
            float(phase_timings.get("application_runtime_resolution_ms") or 0.0),
            float(phase_timings.get("application_identity_resolution_ms") or 0.0),
            float(phase_timings.get("application_access_decision_ms") or 0.0),
            float(phase_timings.get("application_projection_ms") or 0.0),
            float(phase_timings.get("application_observation_ms") or 0.0),
            float(phase_timings.get("action_admission_ms") or 0.0),
            float(local_timings.get("workspace_lock_ms") or 0.0),
            float(local_timings.get("autosync_ms") or 0.0),
            skill_startup_ms,
            float(local_timings.get("run_tool_ms") or 0.0),
        )
        if took_ms >= 2000 or total_ms >= 2000:
            _log.warning(
                "tools.call slow tool=%s dev=%s total_ms=%.1f pre_local_ms=%.1f "
                "runtime_selection_ms=%.1f scope_admission_ms=%.1f "
                "availability_admission_ms=%.1f manager_resolution_ms=%.1f "
                "contract_resolution_ms=%.1f application_admission_ms=%.1f "
                "action_admission_ms=%.1f local_total_ms=%.1f workspace_lock_ms=%.1f "
                "autosync_ms=%.1f prepare_ms=%.1f run_tool_ms=%.1f",
                body.tool,
                body.dev,
                total_ms,
                (started_at - call_started_at) * 1000.0,
                float(phase_timings.get("runtime_selection_ms") or 0.0),
                float(phase_timings.get("scope_admission_ms") or 0.0),
                float(phase_timings.get("availability_admission_ms") or 0.0),
                float(phase_timings.get("manager_resolution_ms") or 0.0),
                float(phase_timings.get("contract_resolution_ms") or 0.0),
                float(phase_timings.get("application_admission_ms") or 0.0),
                float(phase_timings.get("action_admission_ms") or 0.0),
                took_ms,
                float(local_timings.get("workspace_lock_ms") or 0.0),
                float(local_timings.get("autosync_ms") or 0.0),
                float(local_timings.get("prepare_ms") or 0.0),
                float(local_timings.get("run_tool_ms") or 0.0),
            )
    except HTTPException:
        # Admission/result fences are protocol outcomes, not execution errors.
        # In particular an obsolete read must stay a non-retryable 409.
        raise
    except CallerAccessDenied as exc:
        raise HTTPException(status_code=403, detail={"error": "caller_access_denied", "reason": str(exc)}) from exc
    except PermissionError as exc:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "tool_permission_denied",
                "tool": body.tool,
                "reason": str(exc) or "permission_denied",
                "retryable": False,
            },
        ) from exc
    except RuntimeChannelConflict as exc:
        raise HTTPException(status_code=409, detail={"error": "application_runtime_inactive",
            # The manifest contract is the authority here. A tool declared
            # read-only is safe to replay after an Application channel cutover,
            # even when a conservative action classifier returned "unknown".
            "message": str(exc), "retryable": bool(trusted_read_only)}) from exc
    except FileExistsError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "tool_target_exists",
                "tool": body.tool,
                "message": exc.strerror or str(exc) or "Target already exists",
                "retryable": False,
            },
        ) from exc
    except (FileNotFoundError, RuntimeError, KeyError) as e:
        if trial_runtime is not None:
            raise HTTPException(status_code=409, detail={"error": "trial_execution_failed", "message": str(e), "retryable": False}) from e
        local_runtime_resolved = local_execution_started and await asyncio.to_thread(
            _runtime_ready,
            mgr,
            skill_name,
        )
        if local_execution_started and (mutating_call or local_runtime_resolved):
            missing_domain_value = isinstance(e, (FileNotFoundError, KeyError))
            raise HTTPException(
                status_code=409 if mutating_call else (404 if missing_domain_value else 500),
                detail={
                    "error": (
                        "tool_execution_failed_no_retry"
                        if mutating_call
                        else ("tool_domain_value_not_found" if missing_domain_value else "tool_execution_failed")
                    ),
                    "tool": body.tool,
                    "retryable": False,
                    "detail": str(e),
                },
            ) from e
        # Если локально не найден навык/слот — попробуем проксировать на участника подсети (только если роль hub)
        if current_caller_scope() is not None:
            raise HTTPException(status_code=403, detail="scoped_caller_forwarding_not_supported") from e
        if not conf or conf.role != "hub":
            # На member нет прокси — вернём исходную ошибку
            raise HTTPException(status_code=404, detail=str(e))

        # Найти online-ноду с этим skill (используем только runtime; workspace-fallback отключён)
        directory = get_directory()
        candidates = await asyncio.to_thread(
            directory.find_nodes_with_skill,
            skill_name,
            require_online=True,
        )
        # Сначала активные, затем по last_seen убыв.
        mgr = get_hub_link_manager()
        candidates.sort(key=lambda n: (not mgr.is_connected(n.get("node_id", "")), not bool(n.get("active"))), reverse=False)
        if not candidates:
            raise HTTPException(
                status_code=503,
                detail=f"skill '{skill_name}', tool '{public_tool}' is not available online in the subnet. In dev: {body.dev}. Candidates: {candidates}. Err: {str(e)}",
            )
        target = candidates[0]
        target_node_id = target.get("node_id", "")
        await _enforce_runtime_action_gate(
            body=body,
            skill_name=skill_name,
            public_tool=public_tool,
            payload=payload,
            target_node_id=target_node_id,
            local_node_id=local_node_id,
            forced_side_effect_class=(
                "safe"
                if trusted_read_only or _looks_readonly_tool(public_tool)
                else ("" if _is_readonly_snapshot_tool(body.tool) else "cross_node")
            ),
            approval_scope=declared_approval_scope,
            ctx=ctx,
        )

        if target_node_id and mgr.is_connected(target_node_id):
            try:
                res = await mgr.rpc_tools_call(
                    target_node_id,
                    tool=body.tool,
                    arguments=payload,
                    timeout=body.timeout,
                    dev=body.dev,
                    intent=body.intent,
                    request_id=body.request_id,
                    idempotency_key=_tool_call_idempotency_key(body, request) or None,
                    caller=(current_caller().to_dict() if current_caller() is not None else None),
                )
                return {"ok": True, "result": res, "trace_id": trace}
            except Exception as exc:
                rpc_error = exc
        else:
            rpc_error = None

        base_url = target.get("base_url") or await asyncio.to_thread(
            directory.get_node_base_url,
            target_node_id,
        )
        if _is_loopback_base_url(base_url):
            if target_node_id and node_identities_match(target_node_id, local_node_id):
                raise HTTPException(
                    status_code=404,
                    detail=f"local skill '{skill_name}', tool '{public_tool}' is unavailable: {e}",
                )
            if rpc_error is not None:
                raise HTTPException(status_code=502, detail=f"member link rpc failed: {type(rpc_error).__name__}: {rpc_error}")
            if _is_readonly_snapshot_tool(body.tool):
                return _target_snapshot_unavailable_response(
                    tool_name=body.tool,
                    target_node_id=target_node_id,
                    reason="member base_url is loopback-only and the live member link is unavailable",
                )
            raise HTTPException(status_code=503, detail="member base_url is loopback-only and the live member link is unavailable")
        if not base_url:
            if target_node_id and node_identities_match(target_node_id, local_node_id):
                raise HTTPException(
                    status_code=404,
                    detail=f"local skill '{skill_name}', tool '{public_tool}' is unavailable: {e}",
                )
            if rpc_error is not None:
                raise HTTPException(status_code=502, detail=f"member link rpc failed: {type(rpc_error).__name__}: {rpc_error}")
            if _is_readonly_snapshot_tool(body.tool):
                return _target_snapshot_unavailable_response(
                    tool_name=body.tool,
                    target_node_id=target_node_id,
                    reason="no base_url or p2p link for target node",
                )
            raise HTTPException(status_code=503, detail="no base_url or p2p link for target node")

        # Проксируем запрос прозрачно
        url = f"{base_url.rstrip('/')}/api/tools/call"
        forward = _tool_call_forward_payload(body, payload)
        token = conf.token or request.headers.get("X-AdaOS-Token") or "dev-local-token"
        try:
            r = await anyio.to_thread.run_sync(
                lambda: requests.post(
                    url,
                    json=forward,
                    headers={"X-AdaOS-Token": token, "Content-Type": "application/json"},
                    timeout=(body.timeout or 10) + 2,
                )
            )
        except Exception as pe:
            raise HTTPException(status_code=502, detail=f"proxy failed: {pe}")
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail=r.text)
        try:
            result_payload = r.json()
        except Exception:
            raise HTTPException(status_code=502, detail="invalid JSON from proxied node")
        # Возвращаем payload как есть от член-узла
        return result_payload
    except TimeoutError as e:
        raise HTTPException(status_code=504, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        _log.exception(
            "local tool call failed tool=%s webspace=%s",
            body.tool,
            str((body.context or {}).get("webspace_id") or ""),
        )
        raise HTTPException(status_code=500, detail=f"run failed: {type(e).__name__}: {e}")

    # Optional routing via local bus: publish ui.notify when result looks like plain text
    try:
        text: str | None = None
        if isinstance(result, str):
            text = result
        elif isinstance(result, dict):
            t = result.get("text") if hasattr(result, "get") else None
            if isinstance(t, str) and t.strip():
                text = t
        if text:
            emit(ctx.bus, "ui.notify", {"text": text}, actor="api.tools")
    except Exception:
        # best-effort: failure to route should not break API response
        pass

    return {"ok": True, "result": result, "trace_id": trace}
