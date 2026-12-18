from __future__ import annotations
import asyncio
import ipaddress
import json
import hashlib
import os
import re
import socket
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, ValidationError

from adaos.adapters.db import sqlite as sqlite_db
from adaos.apps.api.auth import require_owner_token
from adaos.services.agent_context import get_ctx
from adaos.services.diag360 import create_360log_snapshot, list_360log_snapshots, view_360log_snapshot
from adaos.services.id_gen import new_id
from adaos.services.join_codes import (
    JoinCodeConsumed,
    JoinCodeExpired,
    JoinCodeNotFound,
    consume_any as consume_join_code_any,
    create as create_join_code,
)
from adaos.services.root_mcp.service import (
    discovery_scope_profile,
    foundation_snapshot,
    get_descriptor,
    get_managed_target,
    get_target_operational_timeline,
    invoke_tool,
    list_descriptor_registry,
    list_managed_targets,
    visible_tool_contracts,
    recent_audit_events,
)
from adaos.services.root_mcp_errors import RootMcpToolError
from adaos.services.root_mcp.audit import append_audit_event
from adaos.services.root_mcp.codex_bridge import (
    CodexBridgeProfile,
    CodexRootMcpBridge,
    CurrentBridgeCatalog,
    current_bridge_catalog,
)
from adaos.services.skill_factory_mcp import task_scope_enabled_tools
from adaos.services.root_mcp.model import RootMcpAuditEvent, RootMcpSurface
from adaos.services.root_mcp.policy import evaluate_direct_access
from adaos.services.root_mcp.reports import ingest_control_report, list_control_reports
from adaos.services.root_mcp.logs import aggregate_subnet_logs, list_local_logs, normalize_log_category, root_logs_dir, tail_text_lines
from adaos.services.root_mcp.memory_reports import (
    get_memory_profile_artifact,
    list_memory_profile_artifacts,
    get_memory_profile_report,
    ingest_memory_profile_report,
    list_memory_profile_reports,
)
from adaos.services.root_mcp.sessions import (
    get_mcp_session_lease_record,
    issue_mcp_session_lease,
    list_mcp_session_leases,
    revoke_mcp_session_lease,
    validate_mcp_session_lease,
)
from adaos.services.root_mcp.targets import upsert_managed_target
from adaos.services.root_mcp.tokens import issue_access_token, list_access_tokens, revoke_access_token, validate_access_token
from adaos.services.browser_assets import (
    PUBLIC_ASSET_MAX_BYTES,
    BrowserAssetPublishError,
    assets_root,
    browser_asset_diagnostics,
    collect_browser_asset_garbage,
    public_blob_delivery_url,
    public_blob_file_for_digest,
    publish_public_blob_bytes,
)
from adaos.services.drive_public_links import (
    DrivePublicLinkError,
    build_root_public_content_url,
    build_root_public_list_url,
    list_hub_public_link,
    map_public_link_exception,
    register_root_public_link,
    revoke_root_public_link,
    resolve_root_public_link,
    root_public_link_metadata,
    stream_hub_public_link,
)
from adaos.services.zone_hosts import DEFAULT_PUBLIC_APP_BASE_URL, canonical_zone_id

router = APIRouter()
root_router = APIRouter(prefix="/v1/root", tags=["root"])
subnet_router = APIRouter(prefix="/v1/subnets", tags=["subnets"])
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_ASSET_OWNER_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _get_directory():
    from adaos.services.registry.subnet_directory import get_directory

    return get_directory()


def _get_hub_link_manager():
    from adaos.services.subnet.link_manager import get_hub_link_manager

    return get_hub_link_manager()


def _list_yjs_load_mark_history_rows(*args, **kwargs):
    from adaos.services.yjs.load_mark_history import list_history_rows

    return list_history_rows(*args, **kwargs)


def _resolve_owner_id(owner_token: str) -> str:
    require_owner_token(owner_token)
    return os.getenv("ADAOS_ROOT_OWNER_ID") or "local-owner"


def _append_direct_root_mcp_audit(
    *,
    tool_id: str,
    actor: str,
    auth_method: str,
    capability: str,
    status: str,
    target_id: str | None = None,
    meta: dict[str, Any] | None = None,
    result_summary: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
    redactions: list[str] | None = None,
) -> str:
    finished_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    event = RootMcpAuditEvent(
        event_id=new_id(),
        request_id=new_id(),
        trace_id=new_id(),
        tool_id=tool_id,
        surface=RootMcpSurface.OPERATIONS,
        actor=actor,
        auth_method=auth_method,
        capability=capability,
        target_id=target_id,
        policy_decision="allow",
        execution_adapter="root.direct_endpoint",
        dry_run=False,
        status=status,
        started_at=finished_at,
        finished_at=finished_at,
        result_summary=result_summary or {},
        error=error or {},
        redactions=list(redactions or []),
        meta=meta or {},
    )
    append_audit_event(event)
    return event.event_id


def _register_subnet_with_root_auth(owner_token: str, csr_pem: str, fingerprint: str, hints: dict[str, Any] | None = None) -> dict[str, Any]:
    from adaos.services.root.service import RootAuthService

    return RootAuthService.register_subnet(owner_token, csr_pem, fingerprint, hints=hints)


def _require_root_write_auth(*, authorization: str | None, owner_token: str | None) -> dict[str, Any]:
    """
    Root-side write auth (best-effort for dev/self-hosted root).

    Accepted methods:
    - `X-Owner-Token` (matches `ADAOS_ROOT_OWNER_TOKEN` or `ROOT_TOKEN` via require_owner_token)
    - `Authorization: Bearer ...` (optionally checked against `ADAOS_ROOT_BEARER_TOKEN` if set)
    """
    if owner_token:
        require_owner_token(owner_token)
        owner_id = _resolve_owner_id(owner_token)
        return {"method": "owner_token", "owner_id": owner_id, "actor": f"owner:{owner_id}"}

    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        if not token:
            raise HTTPException(status_code=401, detail="Invalid bearer token")
        expected = os.getenv("ADAOS_ROOT_BEARER_TOKEN") or ""
        if expected and token != expected:
            raise HTTPException(status_code=401, detail="Invalid bearer token")
        return {
            "method": "bearer",
            "verified": bool(expected),
            "actor": "bearer:root",
        }

    raise HTTPException(status_code=401, detail="Missing Authorization bearer token or X-Owner-Token")


_TASK_MCP_SCOPE_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "read_capability_snapshot": (
        "development.read.foundation",
        "development.read.contracts",
        "development.read.descriptors",
    ),
    "read_requirements": (
        "development.read.contracts",
        "development.read.descriptors",
        "development.read.system_model",
        "development.read.skill_contracts",
        "development.read.scenario_contracts",
    ),
    "read_mock_data": ("development.read.descriptors",),
    "run_staging_validation": (
        "operations.read.contracts",
        "operations.read.targets",
    ),
    "read_runtime_diagnostics": ("audit.read",),
    "read_development_tickets": ("development.read.tickets",),
}


def _skill_factory_task_auth(access_token: str, *, task_id: str | None = None) -> dict[str, Any] | None:
    token = str(access_token or "").strip()
    if not token.startswith("sf_task_"):
        return None
    try:
        from adaos.services.skill_factory import SkillFactoryService

        lease = SkillFactoryService().validate_task_access_token(token, task_id=task_id)
    except (KeyError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=401, detail="Invalid or inactive Builder task access lease") from exc

    capabilities: list[str] = []
    for scope in lease.get("scopes") or []:
        for capability in _TASK_MCP_SCOPE_CAPABILITIES.get(str(scope), ()):
            if capability not in capabilities:
                capabilities.append(capability)
    return {
        "method": "skill_factory_task_lease",
        "verified": True,
        "actor": f"builder_task:{lease.get('task_id')}",
        "grant_source": "skill_factory_task_lease",
        "capabilities": capabilities,
        "task_id": lease.get("task_id"),
        "dev_node_id": lease.get("node_id"),
        "task_scopes": list(lease.get("scopes") or []),
        "task_context_query": lease.get("context_query"),
        "task_access_lease_id": lease.get("lease_id"),
        "allowed_target_ids": list(lease.get("allowed_target_ids") or []),
        "subnet_id": lease.get("subnet_id"),
        "audience": "adaos-builder-task",
    }


def _require_root_access_auth(*, authorization: str | None, owner_token: str | None) -> dict[str, Any]:
    if owner_token:
        return _require_root_write_auth(authorization=authorization, owner_token=owner_token)

    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        if not token:
            raise HTTPException(status_code=401, detail="Invalid bearer token")

        expected = os.getenv("ADAOS_ROOT_BEARER_TOKEN") or ""
        if expected and token == expected:
            return {
                "method": "bearer",
                "verified": True,
                "actor": "bearer:root",
            }

        record = validate_access_token(token)
        if record is not None:
            return {
                "method": "mcp_access_token",
                "verified": True,
                "actor": f"mcp_access_token:{record.get('token_id')}",
                "grant_source": "issued_access_token",
                "capabilities": list(record.get("capabilities") or []),
                "subnet_id": record.get("subnet_id"),
                "zone": record.get("zone"),
                "allowed_target_ids": list(record.get("target_ids") or []),
                "access_token_id": record.get("token_id"),
                "audience": record.get("audience"),
            }
        session_record = validate_mcp_session_lease(token)
        if session_record is not None:
            return {
                "method": "mcp_session_lease",
                "verified": True,
                "actor": f"mcp_session_lease:{session_record.get('session_id')}",
                "grant_source": "issued_session_lease",
                "capabilities": list(session_record.get("capabilities") or []),
                "subnet_id": session_record.get("subnet_id"),
                "zone": session_record.get("zone"),
                "allowed_target_ids": list(session_record.get("target_ids") or []),
                "mcp_session_id": session_record.get("session_id"),
                "audience": session_record.get("audience"),
                "capability_profile": session_record.get("capability_profile"),
            }
        task_auth = _skill_factory_task_auth(token)
        if task_auth is not None:
            return task_auth

    raise HTTPException(status_code=401, detail="Missing Authorization bearer token or X-Owner-Token")


def _require_task_mcp_auth(*, task_id: str, authorization: str | None) -> dict[str, Any]:
    token = _authorization_bearer(authorization)
    if not token:
        raise HTTPException(status_code=401, detail="Missing Builder task access lease")
    auth = _skill_factory_task_auth(token, task_id=task_id)
    if auth is None:
        raise HTTPException(status_code=401, detail="Invalid Builder task access lease")
    return auth


def _legacy_root_token_auth(root_token: str | None) -> dict[str, Any] | None:
    token = str(root_token or "").strip()
    if not token:
        return None
    expected = (
        os.getenv("ROOT_TOKEN")
        or os.getenv("ADAOS_ROOT_BEARER_TOKEN")
        or os.getenv("ADAOS_ROOT_TOKEN")
        or os.getenv("HUB_ROOT_TOKEN")
        or ""
    )
    if expected and token != expected:
        raise HTTPException(status_code=401, detail="Invalid X-Root-Token")
    return {
        "method": "root_token",
        "verified": bool(expected),
        "actor": "root_token:root",
        "capabilities": ["*"],
        "grant_source": "legacy_root_token",
    }


def _hub_report_token_auth(hub_report_token: str | None) -> dict[str, Any] | None:
    token = str(hub_report_token or "").strip()
    if not token:
        return None
    expected = os.getenv("ADAOS_ROOT_HUB_REPORT_TOKEN") or ""
    if not expected:
        return None
    if token != expected:
        raise HTTPException(status_code=401, detail="Invalid X-AdaOS-Hub-Report-Token")
    return {
        "method": "hub_report_token",
        "verified": True,
        "actor": "hub_report:verified",
        "grant_source": "hub_report_token",
    }


def _require_root_read_auth_or_legacy_root_token(
    *,
    authorization: str | None,
    owner_token: str | None,
    root_token: str | None,
) -> dict[str, Any]:
    legacy = _legacy_root_token_auth(root_token)
    if legacy is not None:
        return legacy
    return _require_root_access_auth(authorization=authorization, owner_token=owner_token)


def _resolve_hub_control_report_auth(
    *,
    authorization: str | None,
    owner_token: str | None,
    root_token: str | None,
    hub_report_token: str | None,
) -> dict[str, Any]:
    if owner_token or authorization:
        return _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    report_token_auth = _hub_report_token_auth(hub_report_token)
    if report_token_auth is not None:
        return report_token_auth
    legacy = _legacy_root_token_auth(root_token)
    if legacy is not None:
        return legacy
    return {
        "method": "hub_control_report_unverified",
        "verified": False,
        "actor": "hub_report:unverified",
        "grant_source": "transport_expected",
    }


def _mcp_scope(*, subnet_id: str | None, zone: str | None) -> dict[str, Any]:
    scope: dict[str, Any] = {}
    token = str(subnet_id or "").strip()
    if token:
        scope["subnet_id"] = token
    token = str(zone or "").strip()
    if token:
        scope["zone"] = token
    return scope


def _effective_mcp_scope(*, auth: dict[str, Any], subnet_id: str | None, zone: str | None) -> dict[str, Any]:
    scope = _mcp_scope(subnet_id=subnet_id, zone=zone)
    auth_subnet = str(auth.get("subnet_id") or "").strip()
    if auth_subnet:
        if scope.get("subnet_id") and scope["subnet_id"] != auth_subnet:
            raise HTTPException(status_code=403, detail={"code": "scope_mismatch", "message": "Requested subnet scope does not match access token scope."})
        scope["subnet_id"] = auth_subnet
    auth_zone = str(auth.get("zone") or "").strip()
    if auth_zone:
        if scope.get("zone") and scope["zone"] != auth_zone:
            raise HTTPException(status_code=403, detail={"code": "zone_mismatch", "message": "Requested zone scope does not match access token scope."})
        scope["zone"] = auth_zone
    return scope


def _authorization_bearer(authorization: str | None) -> str | None:
    token = str(authorization or "").strip()
    if not token.lower().startswith("bearer "):
        return None
    bearer = token[7:].strip()
    return bearer or None


def _request_root_base_url(request: Request) -> str:
    forwarded_host = str(request.headers.get("x-forwarded-host") or "").strip()
    forwarded_proto = str(request.headers.get("x-forwarded-proto") or "").strip()
    host = forwarded_host or str(request.headers.get("host") or "").strip()
    if host:
        proto = forwarded_proto or str(request.url.scheme or "https").strip() or "https"
        return f"{proto}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


def _root_mcp_http_bridge(
    *,
    request: Request,
    auth: dict[str, Any],
    authorization: str | None,
    scope: dict[str, Any],
) -> CodexRootMcpBridge:
    bearer = _authorization_bearer(authorization)
    target_ids = _allowed_target_ids(auth)
    # A verified allowed-target restriction is not an ordering relation.
    # Only one allowed target can provide an implicit argument binding.
    target_id = target_ids[0] if len(target_ids) == 1 else None
    profile = CodexBridgeProfile(
        root_url=_request_root_base_url(request),
        target_id=target_id,
        subnet_id=str(scope.get("subnet_id") or auth.get("subnet_id") or "").strip() or None,
        zone=str(scope.get("zone") or auth.get("zone") or "").strip() or None,
        bootstrap_mode=str(auth.get("method") or "remote_mcp"),
        session_id=str(auth.get("mcp_session_id") or "").strip() or None,
        task_id=str(auth.get("task_id") or "").strip() or None,
        task_scopes=[str(item) for item in auth.get("task_scopes") or [] if str(item).strip()],
        context_query=str(auth.get("task_context_query") or "").strip() or None,
        capability_profile=str(auth.get("capability_profile") or "").strip() or None,
        access_token=bearer,
        server_name="adaos-root",
        audience=str(auth.get("audience") or "openai-remote-mcp"),
        capabilities=list(auth.get("capabilities") or []),
        enabled_tools=(
            task_scope_enabled_tools(
                [str(item) for item in auth.get("task_scopes") or []],
                bound_target_id=target_id,
            )
            if auth.get("task_id")
            else None
        ),
    )
    def current_visibility() -> CurrentBridgeCatalog:
        context = _mcp_discovery_context(auth, scope)
        contracts = visible_tool_contracts(**context)
        def allows_direct(capability: str) -> bool:
            return evaluate_direct_access(
                capability, actor=context["actor"], auth_method=context["auth_method"],
                auth_context=auth,
            ).allowed
        return current_bridge_catalog(contracts, allows_direct)
    # Discovery performs no self-HTTP call and does not create a new
    # execution grant. Known alias invocation still passes independently
    # through its existing Root HTTP/dispatcher authority.
    return CodexRootMcpBridge(profile, current_tool_visibility=current_visibility)


def _allowed_target_ids(auth: dict[str, Any]) -> list[str]:
    raw = auth.get("allowed_target_ids") or []
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        token = str(item or "").strip()
        if token and token not in out:
            out.append(token)
    return out


def _root_logs_dir():
    return root_logs_dir()


def _tail_text_lines(path, *, max_lines: int) -> list[str]:
    return tail_text_lines(path, max_lines=max_lines)


def _list_root_local_logs(
    *,
    category: str,
    limit: int = 5,
    lines: int = 200,
    contains: str | None = None,
    query: str | None = None,
    cursor: str | None = None,
    page_size: int = 50,
    skill: str | None = None,
    file: str | None = None,
) -> dict[str, Any]:
    payload = list_local_logs(
        category=category,
        limit=limit,
        lines=lines,
        contains=contains,
        query=query,
        cursor=cursor,
        page_size=page_size,
        skill=skill,
        file=file,
        logs_dir=_root_logs_dir(),
        source_mode="root_local_logs_dir",
    )
    for item in list(payload.get("items") or []):
        if isinstance(item, dict) and item.get("modified_at") is not None:
            item["modified_at"] = _iso_utc(item["modified_at"])
    return payload


def _build_root_subnet_info(*, auth: dict[str, Any], subnet_id: str | None = None, target_id: str | None = None) -> dict[str, Any]:
    scope_subnet = str(auth.get("subnet_id") or "").strip()
    allowed_target_ids = _allowed_target_ids(auth)
    requested_target_id = str(target_id or "").strip()
    if requested_target_id and allowed_target_ids and requested_target_id not in allowed_target_ids:
        raise HTTPException(status_code=403, detail={"code": "target_forbidden", "message": "Managed target is outside the token target allowlist."})
    effective_target_id = requested_target_id or (allowed_target_ids[0] if allowed_target_ids else "")
    inferred_subnet = (
        str(subnet_id or "").strip()
        or (effective_target_id[len("hub:") :] if effective_target_id.startswith("hub:") else "")
        or scope_subnet
    )
    if not inferred_subnet:
        raise HTTPException(status_code=400, detail={"code": "missing_params", "message": "subnet_id or target_id is required."})
    if scope_subnet and inferred_subnet != scope_subnet:
        raise HTTPException(status_code=403, detail={"code": "scope_mismatch", "message": "Requested subnet scope does not match access token scope."})
    target = get_managed_target(effective_target_id) if effective_target_id else None
    directory = _get_directory()
    nodes = [item for item in directory.list_known_nodes() if str(item.get("subnet_id") or "").strip() == inferred_subnet]
    link_snapshot = _get_hub_link_manager().snapshot()
    connected_members = {
        str(item.get("node_id") or "").strip(): dict(item)
        for item in list(link_snapshot.get("members") or [])
        if str(item.get("node_id") or "").strip()
    }
    active_nodes = [
        item
        for item in nodes
        if bool(item.get("online")) or str(item.get("node_id") or "").strip() in connected_members
    ]
    sessions = list_mcp_session_leases(limit=200, target_id=effective_target_id or None, active_only=False)
    visible_sessions = [
        item
        for item in sessions
        if str(item.get("subnet_id") or "").strip() == inferred_subnet
        or (effective_target_id and effective_target_id in list(item.get("target_ids") or []))
    ]
    return {
        "source_mode": "root_known_subnet_state",
        "subnet_id": inferred_subnet,
        "zone": str(auth.get("zone") or "").strip() or None,
        "target_id": effective_target_id or None,
        "allowed_target_ids": allowed_target_ids,
        "managed_target": target,
        "known_nodes": nodes,
        "active_nodes": active_nodes,
        "node_summary": {
            "total_known": len(nodes),
            "online_known": sum(1 for item in nodes if bool(item.get("online"))),
            "active_known": len(active_nodes),
            "connected_members": sum(1 for item in nodes if str(item.get("node_id") or "").strip() in connected_members),
            "active_node_ids": [
                str(item.get("node_id") or "").strip()
                for item in active_nodes
                if str(item.get("node_id") or "").strip()
            ],
        },
        "hub_link": {
            "member_total": int(link_snapshot.get("member_total") or 0),
            "connected_total": int(link_snapshot.get("connected_total") or 0),
            "connected_node_ids": sorted(connected_members.keys()),
        },
        "visible_sessions": visible_sessions[:25],
        "session_summary": {
            "total_visible": len(visible_sessions),
            "active_visible": sum(1 for item in visible_sessions if str(item.get("status") or "") == "active"),
            "visible_session_ids": [
                str(item.get("session_id") or "").strip()
                for item in visible_sessions[:25]
                if str(item.get("session_id") or "").strip()
            ],
        },
        "aggregation": {
            "logs": {
                "scopes": ["root_local", "subnet_active"],
                "categories": ["adaos", "events", "yjs", "skills"],
                "transport": "hub_runtime_local",
                "admin_route": "/api/admin/root_mcp/logs/{category}",
                "member_route": "/api/node/logs/{category}",
            }
        },
    }


def _parse_iso_datetime(value: Any) -> datetime | None:
    token = str(value or "").strip()
    if not token:
        return None
    if token.endswith("Z"):
        token = token[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(token)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _age_seconds_from_iso(value: Any) -> float | None:
    parsed = _parse_iso_datetime(value)
    if parsed is None:
        return None
    return max(0.0, (datetime.now(timezone.utc) - parsed).total_seconds())


def _status_from_score(score: int) -> str:
    bounded = max(0, min(int(score), 100))
    if bounded >= 85:
        return "healthy"
    if bounded >= 60:
        return "degraded"
    return "unavailable"


def _latest_timestamp(values: list[str]) -> str | None:
    best: datetime | None = None
    for value in values:
        parsed = _parse_iso_datetime(value)
        if parsed is None:
            continue
        if best is None or parsed > best:
            best = parsed
    if best is None:
        return None
    return best.replace(microsecond=0).isoformat().replace("+00:00", "Z")


async def _probe_subnet_log_health(
    *,
    subnet_id: str,
    lines: int,
    include_hub: bool,
) -> dict[str, Any]:
    categories = ["adaos", "events", "yjs", "skills"]
    probes = await asyncio.gather(
        *[
            aggregate_subnet_logs(
                category=category,
                subnet_id=subnet_id,
                limit=1,
                lines=lines,
                include_hub=include_hub,
            )
            for category in categories
        ],
        return_exceptions=True,
    )
    category_results: list[dict[str, Any]] = []
    scores: list[int] = []

    for category, probe in zip(categories, probes, strict=False):
        if isinstance(probe, Exception):
            category_results.append(
                {
                    "category": category,
                    "status": "unavailable",
                    "score": 10,
                    "summary": f"log probe failed: {type(probe).__name__}",
                    "error": f"{type(probe).__name__}: {probe}",
                }
            )
            scores.append(10)
            continue

        aggregation = dict(probe.get("aggregation") or {}) if isinstance(probe, dict) else {}
        included_total = int(aggregation.get("included_total") or 0)
        ok_total = int(aggregation.get("ok_total") or 0)
        active_total = int(aggregation.get("active_total") or 0)
        error_total = int(aggregation.get("error_total") or 0)
        item_total = 0
        nodes_with_items = 0
        for node in list(probe.get("nodes") or []) if isinstance(probe, dict) else []:
            if not isinstance(node, dict):
                continue
            logs = dict(node.get("logs") or {}) if isinstance(node.get("logs"), dict) else {}
            items = logs.get("items") if isinstance(logs.get("items"), list) else []
            item_count = len(items)
            item_total += item_count
            if item_count > 0:
                nodes_with_items += 1

        if included_total <= 0 and active_total <= 0:
            score = 30
            summary = "no active subnet nodes were available for log aggregation"
        elif included_total <= 0:
            score = 35
            summary = "active nodes exist but none were included in the log probe"
        elif ok_total <= 0:
            score = 35
            summary = "log aggregation reached nodes but no probe succeeded"
        elif ok_total == included_total and item_total > 0:
            score = 100
            summary = "log aggregation succeeded across all included nodes"
        elif ok_total == included_total:
            score = 78
            summary = "log aggregation transport succeeded but no matching files were returned"
        else:
            score = 68
            summary = "log aggregation returned partial results across included nodes"

        category_results.append(
            {
                "category": category,
                "status": _status_from_score(score),
                "score": score,
                "summary": summary,
                "source_mode": probe.get("source_mode") if isinstance(probe, dict) else None,
                "aggregation": aggregation,
                "nodes_with_items": nodes_with_items,
                "item_total": item_total,
                "error_total": error_total,
            }
        )
        scores.append(score)

    overall_score = int(round(sum(scores) / len(scores))) if scores else 0
    return {
        "status": _status_from_score(overall_score),
        "score": overall_score,
        "provenance": "subnet_active",
        "probe": {
            "categories": categories,
            "lines": lines,
            "include_hub": include_hub,
        },
        "categories": category_results,
    }


async def _build_root_subnet_analysis_health(
    *,
    auth: dict[str, Any],
    subnet_id: str | None,
    target_id: str | None,
    probe_logs: bool,
    lines: int,
    include_hub: bool,
) -> dict[str, Any]:
    subnet_info = _build_root_subnet_info(auth=auth, subnet_id=subnet_id, target_id=target_id)
    effective_subnet_id = str(subnet_info.get("subnet_id") or "").strip() or None
    effective_target_id = str(subnet_info.get("target_id") or "").strip() or None
    if not effective_target_id and effective_subnet_id:
        effective_target_id = f"hub:{effective_subnet_id}"

    managed_target = dict(subnet_info.get("managed_target") or {}) if isinstance(subnet_info.get("managed_target"), dict) else {}
    node_summary = dict(subnet_info.get("node_summary") or {}) if isinstance(subnet_info.get("node_summary"), dict) else {}
    active_known = int(node_summary.get("active_known") or 0)
    total_known = int(node_summary.get("total_known") or 0)
    connected_members = int(node_summary.get("connected_members") or 0)

    if active_known > 0:
        subnet_score = 100
        subnet_summary = "root currently sees active nodes in the subnet"
    elif total_known > 0:
        subnet_score = 55
        subnet_summary = "root knows subnet nodes but none currently appear active"
    else:
        subnet_score = 25
        subnet_summary = "root does not currently know any nodes for the subnet"
    subnet_state_channel = {
        "status": _status_from_score(subnet_score),
        "score": subnet_score,
        "summary": subnet_summary,
        "known_total": total_known,
        "active_total": active_known,
        "connected_members": connected_members,
    }

    reports = list_control_reports(hub_id=effective_target_id) if effective_target_id else []
    latest_report = dict(reports[0] or {}) if reports else {}
    latest_report_payload = dict(latest_report.get("report") or {}) if isinstance(latest_report.get("report"), dict) else {}
    latest_ingest_auth = dict(latest_report.get("ingest_auth") or {}) if isinstance(latest_report.get("ingest_auth"), dict) else {}
    target_meta = dict(managed_target.get("meta") or {}) if isinstance(managed_target.get("meta"), dict) else {}
    root_control = dict(latest_report_payload.get("root_control") or {}) if isinstance(latest_report_payload.get("root_control"), dict) else {}
    reported_at = (
        latest_report_payload.get("reported_at")
        or target_meta.get("last_reported_at")
    )
    report_age_seconds = _age_seconds_from_iso(reported_at)
    report_verified = bool(latest_ingest_auth.get("verified") or target_meta.get("report_verified"))
    if not reports and not reported_at:
        report_score = 20
        report_summary = "no control report is currently available on root"
    elif report_age_seconds is None:
        report_score = 55
        report_summary = "control report exists but freshness could not be determined"
    elif report_age_seconds <= 15 * 60 and report_verified:
        report_score = 100
        report_summary = "control report is fresh and verified"
    elif report_age_seconds <= 60 * 60:
        report_score = 70 if report_verified else 62
        report_summary = "control report is available but no longer fresh"
    else:
        report_score = 45 if report_verified else 35
        report_summary = "control report is stale for live operational analysis"
    control_report_channel = {
        "status": _status_from_score(report_score),
        "score": report_score,
        "summary": report_summary,
        "reported_at": reported_at,
        "age_seconds": report_age_seconds,
        "verified": report_verified,
        "report_auth_method": str(latest_ingest_auth.get("method") or target_meta.get("report_auth_method") or "").strip() or None,
        "runtime_instance_id": str(latest_report_payload.get("runtime_instance_id") or ((latest_report_payload.get("runtime") or {}) if isinstance(latest_report_payload.get("runtime"), dict) else {}).get("runtime_instance_id") or target_meta.get("runtime_instance_id") or "").strip() or None,
        "last_incident_class": str(root_control.get("last_incident_class") or "").strip() or None,
    }

    sessions = list_mcp_session_leases(limit=200, target_id=effective_target_id or None, active_only=False)
    visible_sessions = [
        item
        for item in sessions
        if (
            effective_subnet_id
            and str(item.get("subnet_id") or "").strip() == effective_subnet_id
        )
        or (
            effective_target_id
            and effective_target_id in list(item.get("target_ids") or [])
        )
    ]
    now = datetime.now(timezone.utc)
    stale_active_ids: list[str] = []
    for item in visible_sessions:
        expires_at = _parse_iso_datetime(item.get("expires_at"))
        if str(item.get("status") or "").strip() == "active" and expires_at is not None and expires_at < now:
            token = str(item.get("session_id") or "").strip()
            if token:
                stale_active_ids.append(token)
    stale_active_count = len(stale_active_ids)
    if stale_active_count <= 0:
        session_score = 100
        session_summary = "visible session registry is freshness-consistent"
    elif stale_active_count <= 3:
        session_score = 65
        session_summary = "session registry shows a small number of stale active leases"
    else:
        session_score = 40
        session_summary = "session registry shows multiple stale active leases"
    session_registry_channel = {
        "status": _status_from_score(session_score),
        "score": session_score,
        "summary": session_summary,
        "visible_total": len(visible_sessions),
        "active_total": sum(1 for item in visible_sessions if str(item.get("status") or "").strip() == "active"),
        "stale_active_total": stale_active_count,
        "stale_active_session_ids": stale_active_ids[:10],
    }

    audit_events = recent_audit_events(limit=50, target_id=effective_target_id, subnet_id=effective_subnet_id)
    latest_audit_at = _latest_timestamp(
        [
            str(item.get("finished_at") or item.get("started_at") or "").strip()
            for item in audit_events
            if isinstance(item, dict)
        ]
    )
    if audit_events:
        audit_score = 100
        audit_summary = "root audit history contains recent target-scoped events"
    else:
        audit_score = 80
        audit_summary = "root audit channel is readable but the sampled window is empty"
    audit_history_channel = {
        "status": _status_from_score(audit_score),
        "score": audit_score,
        "summary": audit_summary,
        "history_kind": "root_audit",
        "recent_event_total": len(audit_events),
        "latest_event_at": latest_audit_at,
    }

    if probe_logs and effective_subnet_id:
        log_aggregation_channel = await _probe_subnet_log_health(
            subnet_id=effective_subnet_id,
            lines=max(1, min(int(lines), 200)),
            include_hub=bool(include_hub),
        )
    else:
        log_aggregation_channel = {
            "status": "skipped",
            "score": None,
            "summary": "log aggregation probe was not requested" if not probe_logs else "log aggregation probe requires an effective subnet scope",
            "provenance": "subnet_active",
        }

    channels = {
        "subnet_state": subnet_state_channel,
        "control_report": control_report_channel,
        "session_registry": session_registry_channel,
        "audit_history": audit_history_channel,
        "log_aggregation": log_aggregation_channel,
    }
    implemented_scores = [
        int(channel.get("score"))
        for channel in channels.values()
        if isinstance(channel, dict) and isinstance(channel.get("score"), int)
    ]
    overall_score = int(round(sum(implemented_scores) / len(implemented_scores))) if implemented_scores else 0
    trustworthy_for: list[str] = []
    if subnet_score >= 60 and report_score >= 60:
        trustworthy_for.append("current subnet snapshot analysis")
    if session_score >= 60:
        trustworthy_for.append("session lease visibility")
    if audit_score >= 60:
        trustworthy_for.append("root audit review")
    if isinstance(log_aggregation_channel.get("score"), int) and int(log_aggregation_channel.get("score")) >= 60:
        trustworthy_for.append("runtime log correlation")

    not_reliable_for = ["full runtime-native operational history reconstruction"]
    if isinstance(log_aggregation_channel.get("score"), int) and int(log_aggregation_channel.get("score")) < 60:
        not_reliable_for.append("runtime log-based diagnosis")
    if report_score < 60:
        not_reliable_for.append("fresh live-state inference")

    recommendations: list[str] = []
    if report_age_seconds is not None and report_age_seconds > 15 * 60:
        recommendations.append("Treat control-report-derived state as stale until a fresh report is ingested.")
    if reports and not report_verified:
        recommendations.append("Control reports are present but not verified; trust them cautiously.")
    if stale_active_count > 0:
        recommendations.append("Normalize or validate MCP session leases before using active-session counts operationally.")
    if isinstance(log_aggregation_channel.get("score"), int) and int(log_aggregation_channel.get("score")) < 60:
        recommendations.append("Prefer root-known snapshot data over subnet-active log analysis until log aggregation recovers.")

    return {
        "target_id": effective_target_id,
        "subnet_id": effective_subnet_id,
        "scope": {
            "subnet_id": subnet_id,
            "zone": auth.get("zone"),
        },
        "overall": {
            "status": _status_from_score(overall_score),
            "score": overall_score,
            "trustworthy_for": trustworthy_for,
            "not_reliable_for": not_reliable_for,
        },
        "channels": channels,
        "gaps": [
            {
                "id": "operational_history_surface",
                "status": "partial",
                "message": "A typed subnet timeline is now available, but it is still derived mainly from Root MCP audit plus report-ingest events rather than full runtime-native history.",
            }
        ],
        "recommendations": recommendations,
        "subnet": {
            "source_mode": subnet_info.get("source_mode"),
            "node_summary": node_summary,
            "hub_link": subnet_info.get("hub_link"),
        },
    }


def _current_control_report_ref(
    *,
    managed_target: dict[str, Any],
    target_id: str | None,
) -> dict[str, Any]:
    reports = list_control_reports(hub_id=target_id) if target_id else []
    latest_report = dict(reports[0] or {}) if reports else {}
    latest_report_payload = dict(latest_report.get("report") or {}) if isinstance(latest_report.get("report"), dict) else {}
    latest_ingest_auth = dict(latest_report.get("ingest_auth") or {}) if isinstance(latest_report.get("ingest_auth"), dict) else {}
    target_meta = dict(managed_target.get("meta") or {}) if isinstance(managed_target.get("meta"), dict) else {}
    root_control = dict(latest_report_payload.get("root_control") or {}) if isinstance(latest_report_payload.get("root_control"), dict) else {}
    runtime = dict(latest_report_payload.get("runtime") or {}) if isinstance(latest_report_payload.get("runtime"), dict) else {}
    reported_at = latest_report_payload.get("reported_at") or target_meta.get("last_reported_at")
    return {
        "reported_at": reported_at,
        "report_verified": bool(latest_ingest_auth.get("verified") or target_meta.get("report_verified")),
        "report_auth_method": str(latest_ingest_auth.get("method") or target_meta.get("report_auth_method") or "").strip() or None,
        "runtime_instance_id": str(latest_report_payload.get("runtime_instance_id") or runtime.get("runtime_instance_id") or target_meta.get("runtime_instance_id") or "").strip() or None,
        "last_incident_class": str(root_control.get("last_incident_class") or "").strip() or None,
    }


def _profile_report_sort_key(item: dict[str, Any]) -> tuple[int, str]:
    report = dict(item.get("report") or {}) if isinstance(item.get("report"), dict) else {}
    reported_at = _parse_iso_datetime(report.get("reported_at"))
    timestamp = int(reported_at.timestamp()) if reported_at is not None else 0
    return (timestamp, str(item.get("session_id") or "").strip())


def _compact_memory_profile_session(item: dict[str, Any], *, current_runtime_instance_id: str | None = None) -> dict[str, Any]:
    report = dict(item.get("report") or {}) if isinstance(item.get("report"), dict) else {}
    session = dict(report.get("session") or {}) if isinstance(report.get("session"), dict) else {}
    runtime_instance_id = str(report.get("runtime_instance_id") or "").strip() or None
    artifact_refs = list(session.get("artifact_refs") or []) if isinstance(session.get("artifact_refs"), list) else []
    return {
        "session_id": str(item.get("session_id") or "").strip() or None,
        "reported_at": report.get("reported_at"),
        "runtime_instance_id": runtime_instance_id,
        "current_runtime_match": bool(
            current_runtime_instance_id
            and runtime_instance_id
            and current_runtime_instance_id == runtime_instance_id
        ),
        "profile_mode": str(session.get("profile_mode") or "").strip() or None,
        "session_state": str(session.get("session_state") or "").strip() or None,
        "suspected_leak": bool(session.get("suspected_leak")),
        "baseline_rss_bytes": int(session.get("baseline_rss_bytes") or 0) if session.get("baseline_rss_bytes") is not None else None,
        "peak_rss_bytes": int(session.get("peak_rss_bytes") or 0) if session.get("peak_rss_bytes") is not None else None,
        "rss_growth_bytes": int(session.get("rss_growth_bytes") or 0) if session.get("rss_growth_bytes") is not None else None,
        "retry_of_session_id": str(session.get("retry_of_session_id") or "").strip() or None,
        "artifact_total": len([entry for entry in artifact_refs if isinstance(entry, dict)]),
    }


def _build_root_subnet_diagnostics(
    *,
    auth: dict[str, Any],
    subnet_id: str | None,
    target_id: str | None,
    session_limit: int,
) -> dict[str, Any]:
    subnet_info = _build_root_subnet_info(auth=auth, subnet_id=subnet_id, target_id=target_id)
    effective_subnet_id = str(subnet_info.get("subnet_id") or "").strip() or None
    effective_target_id = str(subnet_info.get("target_id") or "").strip() or None
    if not effective_target_id and effective_subnet_id:
        effective_target_id = f"hub:{effective_subnet_id}"

    managed_target = dict(subnet_info.get("managed_target") or {}) if isinstance(subnet_info.get("managed_target"), dict) else {}
    reports = list_control_reports(hub_id=effective_target_id) if effective_target_id else []
    latest_report = dict(reports[0] or {}) if reports else {}
    latest_report_payload = dict(latest_report.get("report") or {}) if isinstance(latest_report.get("report"), dict) else {}
    latest_ingest_auth = dict(latest_report.get("ingest_auth") or {}) if isinstance(latest_report.get("ingest_auth"), dict) else {}
    target_meta = dict(managed_target.get("meta") or {}) if isinstance(managed_target.get("meta"), dict) else {}
    protocol_runtime = dict(latest_report_payload.get("protocol_runtime") or {}) if isinstance(latest_report_payload.get("protocol_runtime"), dict) else {}
    yjs_runtime = dict(latest_report_payload.get("yjs_runtime") or {}) if isinstance(latest_report_payload.get("yjs_runtime"), dict) else {}
    root_control = dict(latest_report_payload.get("root_control") or {}) if isinstance(latest_report_payload.get("root_control"), dict) else {}
    route = dict(latest_report_payload.get("route") or {}) if isinstance(latest_report_payload.get("route"), dict) else {}
    current_runtime_instance_id = str(
        latest_report_payload.get("runtime_instance_id")
        or ((latest_report_payload.get("runtime") or {}) if isinstance(latest_report_payload.get("runtime"), dict) else {}).get("runtime_instance_id")
        or target_meta.get("runtime_instance_id")
        or ""
    ).strip() or None

    route_runtime = dict(protocol_runtime.get("route_runtime") or {}) if isinstance(protocol_runtime.get("route_runtime"), dict) else {}
    route_flows = dict(route_runtime.get("flows") or {}) if isinstance(route_runtime.get("flows"), dict) else {}
    route_control_flow = dict(route_flows.get("control") or {}) if isinstance(route_flows.get("control"), dict) else {}
    route_frame_flow = dict(route_flows.get("frame") or {}) if isinstance(route_flows.get("frame"), dict) else {}
    integration_outboxes = dict(protocol_runtime.get("integration_outboxes") or {}) if isinstance(protocol_runtime.get("integration_outboxes"), dict) else {}
    telegram_outbox = dict(integration_outboxes.get("telegram") or {}) if isinstance(integration_outboxes.get("telegram"), dict) else {}
    control_authority = dict(protocol_runtime.get("control_authority") or {}) if isinstance(protocol_runtime.get("control_authority"), dict) else {}
    protocol_assessment = dict(protocol_runtime.get("assessment") or {}) if isinstance(protocol_runtime.get("assessment"), dict) else {}

    yjs_assessment = dict(yjs_runtime.get("assessment") or {}) if isinstance(yjs_runtime.get("assessment"), dict) else {}
    yjs_transport = dict(yjs_runtime.get("transport") or {}) if isinstance(yjs_runtime.get("transport"), dict) else {}
    yjs_selected_webspace = dict(yjs_runtime.get("selected_webspace") or {}) if isinstance(yjs_runtime.get("selected_webspace"), dict) else {}
    yjs_selected_store_runtime = dict(yjs_selected_webspace.get("store_runtime") or {}) if isinstance(yjs_selected_webspace.get("store_runtime"), dict) else {}
    yjs_selected_gateway_room = dict(yjs_selected_webspace.get("gateway_room") or {}) if isinstance(yjs_selected_webspace.get("gateway_room"), dict) else {}
    yjs_selected_room_diag = dict(yjs_selected_gateway_room.get("diagnostic") or {}) if isinstance(yjs_selected_gateway_room.get("diagnostic"), dict) else {}
    yjs_selected_send_stream = dict(yjs_selected_gateway_room.get("send_stream") or {}) if isinstance(yjs_selected_gateway_room.get("send_stream"), dict) else {}
    yjs_selected_ystore = dict(yjs_selected_gateway_room.get("ystore") or {}) if isinstance(yjs_selected_gateway_room.get("ystore"), dict) else {}

    memory_reports = list_memory_profile_reports(
        hub_id=effective_target_id,
        subnet_id=effective_subnet_id,
        zone=str(auth.get("zone") or "").strip() or None,
    )
    memory_reports.sort(key=_profile_report_sort_key, reverse=True)
    recent_memory = memory_reports[: max(1, min(int(session_limit), 10))]
    running_total = 0
    suspected_total = 0
    for item in memory_reports:
        report = dict(item.get("report") or {}) if isinstance(item.get("report"), dict) else {}
        session = dict(report.get("session") or {}) if isinstance(report.get("session"), dict) else {}
        if str(session.get("session_state") or "").strip().lower() == "running":
            running_total += 1
        if bool(session.get("suspected_leak")):
            suspected_total += 1
    latest_memory = _compact_memory_profile_session(recent_memory[0], current_runtime_instance_id=current_runtime_instance_id) if recent_memory else None
    latest_suspected_raw = next(
        (
            item
            for item in memory_reports
            if isinstance(item, dict)
            and bool(
                (
                    ((item.get("report") or {}) if isinstance(item.get("report"), dict) else {}).get("session")
                    if isinstance(((item.get("report") or {}) if isinstance(item.get("report"), dict) else {}).get("session"), dict)
                    else {}
                ).get("suspected_leak")
            )
        ),
        None,
    )
    latest_suspected = (
        _compact_memory_profile_session(latest_suspected_raw, current_runtime_instance_id=current_runtime_instance_id)
        if isinstance(latest_suspected_raw, dict)
        else None
    )
    if suspected_total > 0:
        memory_assessment = {
            "state": "pressure",
            "reason": "suspected memory leak sessions are present in the root-side report registry",
        }
    elif running_total > 0:
        memory_assessment = {
            "state": "observing",
            "reason": "a runtime memory profile session is currently running or awaiting publish",
        }
    elif recent_memory:
        memory_assessment = {
            "state": "history_present",
            "reason": "root has recent memory-profile history for this subnet",
        }
    else:
        memory_assessment = {
            "state": "idle",
            "reason": "root has no published memory-profile sessions for this subnet yet",
        }

    return {
        "target_id": effective_target_id,
        "subnet_id": effective_subnet_id,
        "current": {
            "reported_at": latest_report_payload.get("reported_at") or target_meta.get("last_reported_at"),
            "report_verified": bool(latest_ingest_auth.get("verified") or target_meta.get("report_verified")),
            "report_auth_method": str(latest_ingest_auth.get("method") or target_meta.get("report_auth_method") or "").strip() or None,
            "runtime_instance_id": current_runtime_instance_id,
            "transition_role": str(
                latest_report_payload.get("transition_role")
                or ((latest_report_payload.get("runtime") or {}) if isinstance(latest_report_payload.get("runtime"), dict) else {}).get("transition_role")
                or target_meta.get("transition_role")
                or ""
            ).strip() or None,
        },
        "route_pressure": {
            "available": bool(protocol_runtime),
            "provenance": "root_control_report",
            "assessment": {
                "state": str(protocol_assessment.get("state") or "").strip() or ("unavailable" if not protocol_runtime else None),
                "reason": str(protocol_assessment.get("reason") or "").strip()
                or ("control reports do not yet publish compact hub-root protocol diagnostics" if not protocol_runtime else None),
            },
            "root_control": {
                "status": str(root_control.get("status") or "").strip() or None,
                "stability_state": str(root_control.get("stability_state") or "").strip() or None,
                "last_incident_class": str(root_control.get("last_incident_class") or "").strip() or None,
            },
            "route": {
                "status": str(route.get("status") or "").strip() or None,
                "stability_state": str(route.get("stability_state") or "").strip() or None,
                "last_incident_class": str(route.get("last_incident_class") or "").strip() or None,
            },
            "pending_ack_streams": int(protocol_runtime.get("pending_ack_streams") or 0),
            "route_backlog": {
                "pending_events": int(route_runtime.get("pending_events") or 0),
                "max_pending_events": int(route_runtime.get("max_pending_events") or 0),
                "pending_chunks": int(route_runtime.get("pending_chunks") or 0),
                "active_tunnels": int(route_runtime.get("active_tunnels") or 0),
                "pending_tunnels": int(route_runtime.get("pending_tunnels") or 0),
                "updated_at": route_runtime.get("updated_at"),
                "last_publish_fail_at": route_runtime.get("last_publish_fail_at"),
                "last_no_upstream_at": route_runtime.get("last_no_upstream_at"),
                "last_force_close_at": route_runtime.get("last_force_close_at"),
                "last_reset_at": route_runtime.get("last_reset_at"),
                "last_reset_reason": str(route_runtime.get("last_reset_reason") or "").strip() or None,
            },
            "flows": {
                "control": {
                    "state": str(route_control_flow.get("state") or "").strip() or None,
                    "reason": str(route_control_flow.get("reason") or "").strip() or None,
                    "last_event": str(route_control_flow.get("last_event") or "").strip() or None,
                    "last_error": str(route_control_flow.get("last_error") or "").strip() or None,
                },
                "frame": {
                    "state": str(route_frame_flow.get("state") or "").strip() or None,
                    "reason": str(route_frame_flow.get("reason") or "").strip() or None,
                    "last_event": str(route_frame_flow.get("last_event") or "").strip() or None,
                    "last_error": str(route_frame_flow.get("last_error") or "").strip() or None,
                },
            },
            "integration_outboxes": {
                "telegram": {
                    "size": int(telegram_outbox.get("size") or 0),
                    "max_size": int(telegram_outbox.get("max_size") or 0) if telegram_outbox.get("max_size") is not None else None,
                    "durable_store": bool(telegram_outbox.get("durable_store")),
                    "publish_ok": int(telegram_outbox.get("publish_ok") or 0),
                    "publish_fail": int(telegram_outbox.get("publish_fail") or 0),
                    "last_error": str(telegram_outbox.get("last_error") or "").strip() or None,
                    "last_error_at": telegram_outbox.get("last_error_at"),
                }
            },
            "control_authority": {
                "state": str(control_authority.get("state") or "").strip() or None,
                "reason": str(control_authority.get("reason") or "").strip() or None,
                "stale_after_s": control_authority.get("stale_after_s"),
                "ack_age_s": control_authority.get("ack_age_s"),
                "issue_age_s": control_authority.get("issue_age_s"),
                "issued_cursor": int(control_authority.get("issued_cursor") or 0),
                "acked_cursor": int(control_authority.get("acked_cursor") or 0),
                "pending": bool(control_authority.get("pending")),
            },
        },
        "yjs_pressure": {
            "available": bool(yjs_runtime),
            "provenance": "root_control_report",
            "assessment": {
                "state": str(yjs_assessment.get("state") or "").strip() or ("unavailable" if not yjs_runtime else None),
                "reason": str(yjs_assessment.get("reason") or "").strip()
                or ("control reports do not yet publish compact YJS runtime diagnostics" if not yjs_runtime else None),
            },
            "selected_webspace_id": str(yjs_runtime.get("selected_webspace_id") or "").strip() or None,
            "webspace_total": int(yjs_runtime.get("webspace_total") or 0),
            "active_webspace_total": int(yjs_runtime.get("active_webspace_total") or 0),
            "compaction_eligible_webspace_total": int(yjs_runtime.get("compaction_eligible_webspace_total") or 0),
            "update_log_total": int(yjs_runtime.get("update_log_total") or 0),
            "replay_window_total": int(yjs_runtime.get("replay_window_total") or 0),
            "replay_window_byte_total": int(yjs_runtime.get("replay_window_byte_total") or 0),
            "transport": {
                "active_yws_connections": int(yjs_transport.get("active_yws_connections") or 0),
                "storm_detected": bool(yjs_transport.get("storm_detected")),
                "recent_open_60s": int(yjs_transport.get("recent_open_60s") or 0),
                "server_ready": bool(yjs_transport.get("server_ready")),
                "active_room_total": int(yjs_transport.get("active_room_total") or 0),
                "room_reset_total": int(yjs_transport.get("room_reset_total") or 0),
                "reload_recent_60s": int(yjs_transport.get("reload_recent_60s") or 0),
                "reset_recent_60s": int(yjs_transport.get("reset_recent_60s") or 0),
                "update_stream_buffer_used_total": int(yjs_transport.get("update_stream_buffer_used_total") or 0),
                "update_stream_waiting_send_total": int(yjs_transport.get("update_stream_waiting_send_total") or 0),
                "update_stream_waiting_receive_total": int(yjs_transport.get("update_stream_waiting_receive_total") or 0),
            },
            "selected_webspace": {
                "title": str(yjs_selected_webspace.get("title") or "").strip() or None,
                "kind": str(yjs_selected_webspace.get("kind") or "").strip() or None,
                "source_mode": str(yjs_selected_webspace.get("source_mode") or "").strip() or None,
                "rebuild_status": str(yjs_selected_webspace.get("rebuild_status") or "").strip() or None,
                "store_runtime": {
                    "log_mode": str(yjs_selected_store_runtime.get("log_mode") or "").strip() or None,
                    "update_log_entries": int(yjs_selected_store_runtime.get("update_log_entries") or 0),
                    "max_update_log_entries": int(yjs_selected_store_runtime.get("max_update_log_entries") or 0),
                    "replay_window_entries": int(yjs_selected_store_runtime.get("replay_window_entries") or 0),
                    "replay_window_limit": int(yjs_selected_store_runtime.get("replay_window_limit") or 0),
                    "replay_window_bytes": int(yjs_selected_store_runtime.get("replay_window_bytes") or 0),
                    "replay_window_byte_limit": int(yjs_selected_store_runtime.get("replay_window_byte_limit") or 0),
                    "runtime_compaction_eligible": bool(yjs_selected_store_runtime.get("runtime_compaction_eligible")),
                    "snapshot_file_exists": bool(yjs_selected_store_runtime.get("snapshot_file_exists")),
                    "snapshot_file_size": int(yjs_selected_store_runtime.get("snapshot_file_size") or 0),
                },
                "gateway_room": {
                    "client_total": int(yjs_selected_gateway_room.get("client_total") or 0),
                    "ready": bool(yjs_selected_gateway_room.get("ready")),
                    "started": bool(yjs_selected_gateway_room.get("started")),
                    "task_group_active": bool(yjs_selected_gateway_room.get("task_group_active")),
                    "ystore_attached": bool(yjs_selected_gateway_room.get("ystore_attached")),
                    "diagnostic": {
                        "pending_send_tasks": int(yjs_selected_room_diag.get("pending_send_tasks") or 0),
                        "pending_store_tasks": int(yjs_selected_room_diag.get("pending_store_tasks") or 0),
                        "update_total": int(yjs_selected_room_diag.get("update_total") or 0),
                        "update_bytes_total": int(yjs_selected_room_diag.get("update_bytes_total") or 0),
                    },
                    "send_stream": {
                        "current_buffer_used": int(yjs_selected_send_stream.get("current_buffer_used") or 0),
                        "max_buffer_size": int(yjs_selected_send_stream.get("max_buffer_size") or 0),
                        "tasks_waiting_send": int(yjs_selected_send_stream.get("tasks_waiting_send") or 0),
                        "tasks_waiting_receive": int(yjs_selected_send_stream.get("tasks_waiting_receive") or 0),
                    },
                    "ystore": {
                        "update_log_entries": int(yjs_selected_ystore.get("update_log_entries") or 0),
                        "update_log_bytes": int(yjs_selected_ystore.get("update_log_bytes") or 0),
                        "replay_window_bytes": int(yjs_selected_ystore.get("replay_window_bytes") or 0),
                        "last_update_bytes": int(yjs_selected_ystore.get("last_update_bytes") or 0),
                    },
                },
            },
        },
        "memory_pressure": {
            "available": True,
            "provenance": "root_memory_profile_reports",
            "assessment": memory_assessment,
            "recent_session_total": len(memory_reports),
            "running_session_total": running_total,
            "suspected_session_total": suspected_total,
            "latest_session": latest_memory,
            "latest_suspected_session": latest_suspected,
            "recent_sessions": [
                _compact_memory_profile_session(item, current_runtime_instance_id=current_runtime_instance_id)
                for item in recent_memory
            ],
        },
    }


def _build_root_subnet_timeline(
    *,
    auth: dict[str, Any],
    subnet_id: str | None,
    target_id: str | None,
    limit: int,
    include_control_reports: bool,
    include_profile_ops: bool,
) -> dict[str, Any]:
    subnet_info = _build_root_subnet_info(auth=auth, subnet_id=subnet_id, target_id=target_id)
    effective_subnet_id = str(subnet_info.get("subnet_id") or "").strip() or None
    effective_target_id = str(subnet_info.get("target_id") or "").strip() or None
    if not effective_target_id and effective_subnet_id:
        effective_target_id = f"hub:{effective_subnet_id}"
    managed_target = dict(subnet_info.get("managed_target") or {}) if isinstance(subnet_info.get("managed_target"), dict) else {}
    if not effective_target_id:
        raise HTTPException(status_code=400, detail={"code": "missing_target", "message": "Unable to resolve target_id for subnet timeline."})
    timeline = get_target_operational_timeline(
        target_id=effective_target_id,
        limit=max(1, min(int(limit), 300)),
        include_control_reports=bool(include_control_reports),
        include_profile_ops=bool(include_profile_ops),
    )
    summary = dict(timeline.get("summary") or {}) if isinstance(timeline.get("summary"), dict) else {}
    current_control_report = _current_control_report_ref(managed_target=managed_target, target_id=effective_target_id)
    summary["latest_control_report_at"] = current_control_report.get("reported_at")
    timeline["summary"] = summary
    timeline["subnet_id"] = effective_subnet_id
    timeline["target_id"] = effective_target_id
    timeline["current"] = {
        "managed_target_status": managed_target.get("status"),
        "control_report": current_control_report,
    }
    return timeline


def _enforce_mcp_capability(required_capability: str, *, auth: dict[str, Any]) -> None:
    decision = evaluate_direct_access(
        required_capability,
        actor=str(auth.get("actor") or "root:unknown"),
        auth_method=str(auth.get("method") or "unknown"),
        auth_context=auth,
    )
    if not decision.allowed:
        raise HTTPException(status_code=403, detail={"code": decision.code, "message": decision.message})


@root_router.post("/register")
def root_register() -> dict:
    """Legacy bootstrap endpoint has been replaced by owner-based flow."""
    raise RuntimeError("legacy endpoint removed; use owner login flow")


class SubnetRegisterRequest(BaseModel):
    csr_pem: str
    fingerprint: str
    owner_token: str
    hints: dict[str, Any] | None = None


def _canonical_body(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


@subnet_router.post("/register")
async def subnet_register(
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Response:
    payload_raw = await request.json()
    if not isinstance(payload_raw, dict):
        raise HTTPException(status_code=422, detail="Invalid request body")
    try:
        payload = SubnetRegisterRequest.model_validate(payload_raw)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc

    require_owner_token(payload.owner_token)
    owner_id = _resolve_owner_id(payload.owner_token)
    canonical_source = payload.model_dump(mode="python")
    body_hash = hashlib.sha256(_canonical_body(canonical_source).encode("utf-8")).hexdigest()

    if idempotency_key:
        cached = sqlite_db.idem_get(idempotency_key, "POST", "/v1/subnets/register", owner_id, body_hash)
        if cached:
            return Response(content=cached["body_json"], status_code=cached["status_code"], media_type="application/json")

    result = _register_subnet_with_root_auth(payload.owner_token, payload.csr_pem, payload.fingerprint, hints=payload.hints)
    response_body = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    if idempotency_key:
        sqlite_db.idem_put(
            idempotency_key,
            "POST",
            "/v1/subnets/register",
            owner_id,
            body_hash,
            200,
            response_body,
            result["event_id"],
            result["server_time_utc"],
        )
    return Response(content=response_body, status_code=200, media_type="application/json")


@subnet_router.get("/register/status")
async def subnet_register_status(
    fingerprint: str,
    owner_token: str = Header(..., alias="X-Owner-Token"),
) -> dict:
    require_owner_token(owner_token)
    owner_id = _resolve_owner_id(owner_token)
    subnet = sqlite_db.subnet_get_or_create(owner_id)
    device = sqlite_db.device_get_by_fingerprint(subnet["subnet_id"], fingerprint)
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    if device:
        data = {
            "subnet_id": subnet["subnet_id"],
            "hub_device_id": device["device_id"],
            "cert_pem": device["cert_pem"],
        }
    else:
        data = None
    return {"data": data, "event_id": new_id(), "server_time_utc": now_iso}


class RootJoinCodeCreateRequest(BaseModel):
    subnet_id: str = Field(..., min_length=1, max_length=128)
    # Deprecated: in Root-proxy routing the hub does not need to expose a public URL and
    # Root does not need a hub token to route traffic (hub uses its local token).
    hub_url: str | None = Field(
        default=None,
        min_length=3,
        max_length=2048,
        description="[deprecated] Hub base URL used as rendezvous for members",
    )
    token: str | None = Field(
        default=None,
        min_length=1,
        max_length=2048,
        description="[deprecated] Subnet token required by the hub",
    )
    ttl_minutes: int = Field(15, ge=1, le=60)
    length: int = Field(8, ge=8, le=12)


class RootJoinCodeCreateResponse(BaseModel):
    ok: bool
    code: str
    expires_at_utc: str


@subnet_router.post("/join-code", response_model=RootJoinCodeCreateResponse)
async def subnet_join_code_create(
    payload: RootJoinCodeCreateRequest,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
) -> RootJoinCodeCreateResponse:
    auth = _require_root_write_auth(authorization=authorization, owner_token=owner_token)
    deprecated_fields: list[str] = []
    if payload.hub_url:
        deprecated_fields.append("hub_url")
    if payload.token:
        deprecated_fields.append("token")
    info = await asyncio.to_thread(
        create_join_code,
        subnet_id=str(payload.subnet_id).strip(),
        ttl_seconds=int(payload.ttl_minutes) * 60,
        length=int(payload.length),
        meta={
            "kind": "subnet.member.join",
            "issued_by": "root",
            "auth": auth,
            "deprecated_fields": deprecated_fields,
            **({"hub_url": str(payload.hub_url).strip()} if payload.hub_url else {}),
            **({"token": str(payload.token).strip()} if payload.token else {}),
        },
        ctx=get_ctx(),
    )
    return RootJoinCodeCreateResponse(ok=True, code=info.code, expires_at_utc=_iso_utc(info.expires_at))


class RootSubnetJoinRequest(BaseModel):
    code: str = Field(..., min_length=4, max_length=64)
    node_id: str | None = None
    hostname: str | None = None


class RootSubnetJoinResponse(BaseModel):
    ok: bool
    subnet_id: str
    token: str
    root_url: str
    hub_url: str
    diagnostics: dict[str, Any]


@subnet_router.post("/join", response_model=RootSubnetJoinResponse)
async def subnet_join_consume(req: Request, payload: RootSubnetJoinRequest) -> RootSubnetJoinResponse:
    """
    Root-mediated join:

    - member posts a short one-time join-code to Root
    - Root returns subnet_id + hub rendezvous URL + subnet token
    """
    code = str(payload.code or "").strip()
    if not code:
        raise HTTPException(status_code=422, detail="code is required")

    try:
        rec = await asyncio.to_thread(consume_join_code_any, code=code, ctx=get_ctx())
    except JoinCodeNotFound:
        raise HTTPException(status_code=404, detail="join-code not found") from None
    except JoinCodeExpired:
        raise HTTPException(status_code=410, detail="join-code expired") from None
    except JoinCodeConsumed:
        raise HTTPException(status_code=409, detail="join-code already used") from None

    subnet_id = str(rec.get("subnet_id") or "").strip()
    meta = rec.get("meta") or {}
    if not isinstance(meta, dict):
        meta = {}
    root_url = str(req.base_url).rstrip("/")
    hub_url = str(meta.get("hub_url") or "").strip()
    if not hub_url:
        hub_url = f"{root_url}/hubs/{subnet_id}"

    # For self-hosted dev Root we may not have a session-JWT signer; return a best-effort token.
    # In production Root this is a web-session JWT accepted by the Root proxy.
    token = str(meta.get("token") or "").strip() or f"dev-session:{new_id()}"

    if not subnet_id or not token or not hub_url:
        raise HTTPException(status_code=500, detail="invalid join-code record (missing subnet_id/token/hub_url)")

    diags = {
        "subnet_id": subnet_id,
        "node_id_hint": (payload.node_id or "").strip() or None,
        "hostname_hint": (payload.hostname or "").strip() or None,
        "code_created_at_utc": _iso_utc(float(rec.get("created_at") or 0.0)) if rec.get("created_at") else None,
        "code_expires_at_utc": _iso_utc(float(rec.get("expires_at") or 0.0)) if rec.get("expires_at") else None,
        "issued_by": meta.get("issued_by") or None,
        "deprecated_fields": meta.get("deprecated_fields") or [],
        "hub_url": hub_url,
        "root_url": root_url,
        "server_time_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    return RootSubnetJoinResponse(ok=True, subnet_id=subnet_id, token=token, root_url=root_url, hub_url=hub_url, diagnostics=diags)


class RootMcpCallRequest(BaseModel):
    tool_id: str = Field(..., min_length=1, max_length=128)
    request_id: str | None = Field(default=None, min_length=1, max_length=128)
    trace_id: str | None = Field(default=None, min_length=1, max_length=128)
    dry_run: bool = False
    arguments: dict[str, Any] = Field(default_factory=dict)


class RootMcpTargetUpsertRequest(BaseModel):
    target_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=256)
    kind: str = Field(..., min_length=1, max_length=64)
    environment: str = Field(..., min_length=1, max_length=32)
    status: str = Field(default="unknown", min_length=1, max_length=64)
    zone: str | None = Field(default=None, max_length=128)
    subnet_id: str | None = Field(default=None, max_length=128)
    transport: dict[str, Any] = Field(default_factory=dict)
    operational_surface: dict[str, Any] = Field(default_factory=dict)
    access: dict[str, Any] = Field(default_factory=dict)
    policy: dict[str, Any] = Field(default_factory=dict)
    meta: dict[str, Any] = Field(default_factory=dict)


class RootMcpAccessTokenIssueRequest(BaseModel):
    audience: str = Field(..., min_length=1, max_length=128)
    ttl_seconds: int = Field(default=3600, ge=60, le=86400)
    capabilities: list[str] = Field(default_factory=list)
    subnet_id: str | None = Field(default=None, max_length=128)
    zone: str | None = Field(default=None, max_length=128)
    target_id: str | None = Field(default=None, max_length=128)
    target_ids: list[str] = Field(default_factory=list)
    note: str | None = Field(default=None, max_length=512)


class RootMcp360LogSnapshotRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=512)
    scope: str = Field(default="auto", pattern="^(auto|local|subnet)$")
    subnet_id: str | None = Field(default=None, max_length=128)
    webspace_id: str | None = Field(default="desktop", max_length=128)
    lines: int = Field(default=300, ge=1, le=2000)
    files: int = Field(default=8, ge=1, le=50)
    timeout: float = Field(default=2.0, ge=0.2, le=15.0)


class RootMcpAccessTokenRevokeRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=512)


class RootMcpSessionLeaseIssueRequest(BaseModel):
    audience: str = Field(..., min_length=1, max_length=128)
    target_id: str = Field(..., min_length=1, max_length=128)
    ttl_seconds: int = Field(default=14_400, ge=60, le=86_400)
    capability_profile: str | None = Field(default=None, max_length=128)
    capabilities: list[str] = Field(default_factory=list)
    subnet_id: str | None = Field(default=None, max_length=128)
    zone: str | None = Field(default=None, max_length=128)
    note: str | None = Field(default=None, max_length=512)


class RootMcpSessionLeaseRevokeRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=512)


class RootBrowserAssetEnsureRequest(BaseModel):
    cacheKey: str | None = None
    digest: str | None = None
    sourceUrl: str | None = None
    filename: str | None = None
    mime: str | None = None
    sizeBytes: int | None = Field(default=None, ge=0)


class RootBrowserAssetGcRequest(BaseModel):
    dryRun: bool = True
    olderThanSeconds: float = Field(default=0.0, ge=0.0)


def _safe_asset_owner_token(value: str) -> str:
    return _SAFE_ASSET_OWNER_RE.sub("_", str(value or "").strip()).strip("._-") or "unknown"


def _normalize_browser_asset_digest(*, cache_key: str | None = None, digest: str | None = None) -> str:
    token = str(digest or "").strip()
    if not token:
        raw_cache_key = str(cache_key or "").strip()
        token = raw_cache_key.split(":", 1)[1].strip() if raw_cache_key.lower().startswith("sha256:") else raw_cache_key
    if not _SHA256_RE.match(token):
        raise HTTPException(status_code=422, detail="invalid_sha256_digest")
    return token.lower()


def _public_browser_asset_blob_file(digest: str) -> Path | None:
    return public_blob_file_for_digest(digest, ctx=get_ctx())


def _public_browser_asset_delivery_url(path: Path) -> str:
    try:
        return public_blob_delivery_url(path, ctx=get_ctx())
    except Exception as exc:
        raise HTTPException(status_code=404, detail="browser_asset_not_found") from exc


def _browser_asset_manifest_path(owner_kind: str, owner_id: str) -> Path:
    kind = _safe_asset_owner_token(owner_kind)
    bucket = kind if kind.endswith("s") else f"{kind}s"
    return assets_root(get_ctx()) / "manifests" / bucket / f"{_safe_asset_owner_token(owner_id)}.json"


def _source_filename(source_url: str, fallback_digest: str) -> str:
    parsed = urlparse(source_url)
    name = Path(parsed.path or "").name
    return name or f"{fallback_digest}.bin"


def _is_public_browser_asset_host(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
    except socket.gaierror as exc:
        raise HTTPException(status_code=502, detail="browser_asset_source_unresolvable") from exc
    if not addresses:
        raise HTTPException(status_code=502, detail="browser_asset_source_unresolvable")
    for address in addresses:
        try:
            if not ipaddress.ip_address(address).is_global:
                return False
        except ValueError:
            return False
    return True


def _validate_public_browser_asset_source_url(source_url: str) -> None:
    parsed = urlparse(str(source_url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(status_code=422, detail="invalid_browser_asset_source_url")
    if parsed.username or parsed.password:
        raise HTTPException(status_code=422, detail="invalid_browser_asset_source_url")
    if not _is_public_browser_asset_host(parsed.hostname):
        raise HTTPException(status_code=422, detail="browser_asset_source_private_host")


class _BrowserAssetRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        _validate_public_browser_asset_source_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_public_browser_asset_source(source_url: str) -> tuple[bytes, str | None]:
    source_url = str(source_url or "").strip()
    _validate_public_browser_asset_source_url(source_url)
    req = urllib.request.Request(
        source_url,
        headers={"User-Agent": "AdaOS-Root-BrowserAssetCache/1.0"},
    )
    try:
        opener = urllib.request.build_opener(_BrowserAssetRedirectHandler)
        with opener.open(req, timeout=10) as response:
            data = response.read(PUBLIC_ASSET_MAX_BYTES + 1)
            mime = response.headers.get("Content-Type")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail="browser_asset_source_unreachable") from exc
    if len(data) > PUBLIC_ASSET_MAX_BYTES:
        raise HTTPException(status_code=413, detail="browser_asset_source_too_large")
    return data, mime


class DrivePublicLinkRegisterRequest(BaseModel):
    public_token: str = Field(..., min_length=16, max_length=160)
    hub_token: str = Field(..., min_length=16, max_length=160)
    subnet_id: str = Field(..., min_length=1)
    hub_id: str | None = None
    node_id: str | None = None
    skill: str = "adaos_drive"
    zone: str | None = None
    zone_id: str | None = None
    filename: str | None = None
    name: str | None = None
    size_bytes: int | None = None
    mime_type: str | None = None
    mime: str | None = None
    resource_kind: str | None = None
    capabilities: list[str] | None = None
    modified_at: str | None = None
    expires_at: str | float | int | None = None
    ttl_seconds: int | None = None
    url: str | None = None
    view_url: str | None = None
    app_base: str | None = None
    public_app_base_url: str | None = None
    download_url: str | None = None
    root_download_url: str | None = None
    list_url: str | None = None
    assistant_name: str | None = None
    subnet_name: str | None = None
    subnet_display_name: str | None = None
    owner_name: str | None = None
    display_name: str | None = None
    metadata: dict[str, Any] | None = None


def _drive_public_app_url(public_token: str, zone_id: str | None, app_base: Any = None) -> str:
    base = str(app_base or os.getenv("ADAOS_PUBLIC_APP_URL") or DEFAULT_PUBLIC_APP_BASE_URL).strip().rstrip("/")
    if not base:
        base = DEFAULT_PUBLIC_APP_BASE_URL
    if "://" not in base:
        base = f"https://{base}"
    zone = canonical_zone_id(zone_id) or "lo"
    query = urlencode(
        {
            "intent": "drive.view",
            "zone": zone,
            "public_token": str(public_token or "").strip(),
        }
    )
    return f"{base}/?{query}"


def _drive_public_http_error(exc: Exception) -> HTTPException:
    status, detail = map_public_link_exception(exc)
    return HTTPException(status_code=status, detail=detail)


@router.post("/v1/drive/public-links/register")
async def drive_public_link_register(
    body: DrivePublicLinkRegisterRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    root_token: str | None = Header(default=None, alias="X-Root-Token"),
) -> dict[str, Any]:
    auth = _require_root_read_auth_or_legacy_root_token(
        authorization=authorization,
        owner_token=owner_token,
        root_token=root_token,
    )
    try:
        dump = getattr(body, "model_dump", None)
        payload = dump(exclude_none=True) if callable(dump) else body.dict(exclude_none=True)
        public_token = str(payload.get("public_token") or "")
        zone_id = str(payload.get("zone") or payload.get("zone_id") or "").strip()
        root_base = str(request.base_url).rstrip("/")
        root_download_url = build_root_public_content_url(root_base, public_token, download=True)
        root_list_url = build_root_public_list_url(root_base, public_token)
        app_view_url = _drive_public_app_url(
            public_token,
            zone_id,
            payload.get("app_base") or payload.get("public_app_base_url"),
        )
        payload.setdefault("url", app_view_url)
        payload.setdefault("view_url", app_view_url)
        payload.setdefault("root_download_url", root_download_url)
        payload.setdefault("download_url", app_view_url)
        payload.setdefault("list_url", root_list_url)
        record = register_root_public_link(payload, ctx=get_ctx())
        link = dict(record)
        link["root_download_url"] = root_download_url
        if not str(link.get("url") or "").strip():
            link["url"] = app_view_url
        if not str(link.get("view_url") or "").strip():
            link["view_url"] = str(link.get("url") or app_view_url)
        if not str(link.get("download_url") or "").strip():
            link["download_url"] = str(payload.get("download_url") or app_view_url)
        if not str(link.get("list_url") or "").strip():
            link["list_url"] = root_list_url
        return {
            "ok": True,
            "auth": {"method": auth.get("method")},
            "link": link,
            "root_download_url": root_download_url,
            "list_url": root_list_url,
        }
    except Exception as exc:
        if isinstance(exc, (ValueError, DrivePublicLinkError)):
            raise _drive_public_http_error(exc) from exc
        raise


@router.get("/v1/drive/public-links/{public_token}/meta")
@router.get("/v1/drive/public-links/{public_token}/resolve")
@router.get("/v1/public/grants/{public_token}/meta")
@router.get("/v1/public/grants/{public_token}/resolve")
async def drive_public_link_meta(public_token: str) -> dict[str, Any]:
    try:
        return {"ok": True, "link": root_public_link_metadata(public_token, ctx=get_ctx())}
    except Exception as exc:
        if isinstance(exc, (ValueError, DrivePublicLinkError)):
            raise _drive_public_http_error(exc) from exc
        raise


async def _drive_public_link_content_response(
    public_token: str,
    request: Request,
    *,
    download: bool = False,
):
    try:
        root_record = resolve_root_public_link(public_token, ctx=get_ctx())
        hub_token = str(root_record.get("hub_token") or "").strip()
        return stream_hub_public_link(public_token, hub_token, request, download=download, ctx=get_ctx())
    except Exception as exc:
        if isinstance(exc, (ValueError, DrivePublicLinkError)):
            raise _drive_public_http_error(exc) from exc
        raise


@router.get("/v1/drive/public-links/{public_token}/content")
@router.get("/v1/public/grants/{public_token}/content")
async def drive_public_link_content(
    public_token: str,
    request: Request,
    download: bool = False,
):
    return await _drive_public_link_content_response(public_token, request, download=download)


@router.head("/v1/drive/public-links/{public_token}/content")
@router.head("/v1/public/grants/{public_token}/content")
async def drive_public_link_content_head(
    public_token: str,
    request: Request,
    download: bool = False,
):
    return await _drive_public_link_content_response(public_token, request, download=download)


@router.get("/v1/drive/public-links/{public_token}/list")
@router.get("/v1/drive/public-links/{public_token}/tree")
@router.get("/v1/public/grants/{public_token}/list")
async def drive_public_link_list(
    public_token: str,
    path: str = "",
    limit: int = 500,
) -> dict[str, Any]:
    try:
        root_record = resolve_root_public_link(public_token, ctx=get_ctx())
        hub_token = str(root_record.get("hub_token") or "").strip()
        return list_hub_public_link(public_token, hub_token, rel_path=path, limit=limit, ctx=get_ctx())
    except Exception as exc:
        if isinstance(exc, (ValueError, DrivePublicLinkError)):
            raise _drive_public_http_error(exc) from exc
        raise


@router.post("/v1/drive/public-links/{public_token}/revoke")
@router.post("/v1/public/grants/{public_token}/revoke")
async def drive_public_link_revoke(
    public_token: str,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    root_token: str | None = Header(default=None, alias="X-Root-Token"),
) -> dict[str, Any]:
    auth = _require_root_read_auth_or_legacy_root_token(
        authorization=authorization,
        owner_token=owner_token,
        root_token=root_token,
    )
    try:
        link = revoke_root_public_link(public_token, ctx=get_ctx())
        return {"ok": True, "auth": {"method": auth.get("method")}, "link": link}
    except Exception as exc:
        if isinstance(exc, (ValueError, DrivePublicLinkError)):
            raise _drive_public_http_error(exc) from exc
        raise


@router.post("/v1/hub/control/report")
async def hub_control_report_ingest(
    request: Request,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    root_token: str | None = Header(default=None, alias="X-Root-Token"),
    hub_report_token: str | None = Header(default=None, alias="X-AdaOS-Hub-Report-Token"),
) -> dict[str, Any]:
    auth = _resolve_hub_control_report_auth(
        authorization=authorization,
        owner_token=owner_token,
        root_token=root_token,
        hub_report_token=hub_report_token,
    )
    payload_raw = await request.json()
    if not isinstance(payload_raw, dict):
        raise HTTPException(status_code=422, detail="Invalid request body")
    result = ingest_control_report(payload_raw, ingest_auth=auth)
    protocol = payload_raw.get("_protocol") if isinstance(payload_raw.get("_protocol"), dict) else {}
    audit_event = RootMcpAuditEvent(
        event_id=new_id(),
        request_id=str(protocol.get("message_id") or result.get("event_id") or new_id()),
        trace_id=str(protocol.get("flow_id") or new_id()),
        tool_id="hub.control_report.ingest",
        surface=RootMcpSurface.OPERATIONS,
        actor=str(auth.get("actor") or "hub_report:unknown"),
        auth_method=str(auth.get("method") or "unknown"),
        capability="hub.control_report.ingest",
        target_id=str(result.get("target_id") or ""),
        policy_decision="allow",
        execution_adapter="hub_root_protocol",
        dry_run=False,
        status="duplicate" if bool(result.get("duplicate")) else "ok",
        started_at=str(payload_raw.get("reported_at") or result.get("server_time_utc") or ""),
        finished_at=str(result.get("server_time_utc") or ""),
        result_summary={"kind": "control_report", "duplicate": bool(result.get("duplicate"))},
        meta={
            "report_verified": bool(result.get("report_verified")),
            "report_auth_method": str(result.get("report_auth_method") or ""),
            "subnet_id": str(payload_raw.get("subnet_id") or ""),
            "zone": str(payload_raw.get("zone") or ""),
            "message_id": str(protocol.get("message_id") or ""),
        },
    )
    append_audit_event(audit_event)
    return {
        **result,
        "auth": {"method": auth.get("method")},
        "audit_event_id": audit_event.event_id,
    }


@router.get("/v1/hubs/control/reports")
async def hub_control_reports(
    hub_id: str | None = None,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    root_token: str | None = Header(default=None, alias="X-Root-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_read_auth_or_legacy_root_token(authorization=authorization, owner_token=owner_token, root_token=root_token)
    _enforce_mcp_capability("operations.read.targets", auth=auth)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    allowed_target_ids = _allowed_target_ids(auth)
    target_filter = str(hub_id or "").strip() or None
    if target_filter and allowed_target_ids and target_filter not in allowed_target_ids:
        raise HTTPException(status_code=403, detail={"code": "target_forbidden", "message": "Managed target is outside the token target allowlist."})

    items: list[dict[str, Any]] = []
    for item in list_control_reports(hub_id=target_filter):
        target = item.get("target") if isinstance(item.get("target"), dict) else {}
        target_id = str(item.get("hub_id") or "").strip()
        if allowed_target_ids and target_id not in allowed_target_ids:
            continue
        if scope.get("subnet_id") and target.get("subnet_id") and scope["subnet_id"] != target["subnet_id"]:
            if target_filter:
                raise HTTPException(status_code=403, detail={"code": "scope_mismatch", "message": "Managed target is outside the requested subnet scope."})
            continue
        if scope.get("zone") and target.get("zone") and scope["zone"] != target["zone"]:
            if target_filter:
                raise HTTPException(status_code=403, detail={"code": "zone_mismatch", "message": "Managed target is outside the requested zone scope."})
            continue
        items.append(item)
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "reports": items,
    }


@router.post("/v1/hub/memory_profile/report")
async def hub_memory_profile_report_ingest(
    request: Request,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    root_token: str | None = Header(default=None, alias="X-Root-Token"),
    hub_report_token: str | None = Header(default=None, alias="X-AdaOS-Hub-Report-Token"),
) -> dict[str, Any]:
    auth = _resolve_hub_control_report_auth(
        authorization=authorization,
        owner_token=owner_token,
        root_token=root_token,
        hub_report_token=hub_report_token,
    )
    payload_raw = await request.json()
    if not isinstance(payload_raw, dict):
        raise HTTPException(status_code=422, detail="Invalid request body")
    result = ingest_memory_profile_report(payload_raw, ingest_auth=auth)
    protocol = payload_raw.get("_protocol") if isinstance(payload_raw.get("_protocol"), dict) else {}
    audit_event = RootMcpAuditEvent(
        event_id=new_id(),
        request_id=str(protocol.get("message_id") or result.get("event_id") or new_id()),
        trace_id=str(protocol.get("flow_id") or new_id()),
        tool_id="hub.memory_profile_report.ingest",
        surface=RootMcpSurface.OPERATIONS,
        actor=str(auth.get("actor") or "hub_report:unknown"),
        auth_method=str(auth.get("method") or "unknown"),
        capability="hub.memory_profile_report.ingest",
        target_id=str(result.get("hub_id") or ""),
        policy_decision="allow",
        execution_adapter="hub_root_protocol",
        dry_run=False,
        status="duplicate" if bool(result.get("duplicate")) else "ok",
        started_at=str(payload_raw.get("reported_at") or result.get("server_time_utc") or ""),
        finished_at=str(result.get("server_time_utc") or ""),
        result_summary={
            "kind": "memory_profile_report",
            "duplicate": bool(result.get("duplicate")),
            "session_id": str(result.get("session_id") or ""),
        },
        meta={
            "report_verified": bool(result.get("report_verified")),
            "report_auth_method": str(result.get("report_auth_method") or ""),
            "subnet_id": str(payload_raw.get("subnet_id") or ""),
            "zone": str(payload_raw.get("zone") or ""),
            "session_id": str(result.get("session_id") or ""),
            "message_id": str(protocol.get("message_id") or ""),
            "profile_ops": {
                "plane": "profile_ops",
                "action": "report_ingest",
                "session_id": str(result.get("session_id") or ""),
                "profile_mode": str(((payload_raw.get("session") or {}) if isinstance(payload_raw.get("session"), dict) else {}).get("profile_mode") or ""),
            },
        },
    )
    append_audit_event(audit_event)
    return {
        **result,
        "auth": {"method": auth.get("method")},
        "audit_event_id": audit_event.event_id,
    }


@router.get("/v1/hubs/memory_profile/reports")
async def hub_memory_profile_reports(
    hub_id: str | None = None,
    session_id: str | None = None,
    state: str | None = None,
    suspected_only: bool = False,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    root_token: str | None = Header(default=None, alias="X-Root-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_read_auth_or_legacy_root_token(
        authorization=authorization,
        owner_token=owner_token,
        root_token=root_token,
    )
    _enforce_mcp_capability("operations.read.targets", auth=auth)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    allowed_target_ids = _allowed_target_ids(auth)
    target_filter = str(hub_id or "").strip() or None
    if target_filter and allowed_target_ids and target_filter not in allowed_target_ids:
        raise HTTPException(status_code=403, detail={"code": "target_forbidden", "message": "Managed target is outside the token target allowlist."})

    items: list[dict[str, Any]] = []
    for item in list_memory_profile_reports(
        hub_id=target_filter,
        session_id=session_id,
        session_state=state,
        suspected_only=suspected_only,
        subnet_id=scope.get("subnet_id"),
        zone=scope.get("zone"),
    ):
        report = item.get("report") if isinstance(item.get("report"), dict) else {}
        target_subnet = str(report.get("subnet_id") or "").strip()
        target_zone = str(report.get("zone") or "").strip()
        target_id = str(item.get("hub_id") or "").strip()
        if allowed_target_ids and target_id not in allowed_target_ids:
            continue
        if scope.get("subnet_id") and target_subnet and scope["subnet_id"] != target_subnet:
            if target_filter:
                raise HTTPException(status_code=403, detail={"code": "scope_mismatch", "message": "Managed target is outside the requested subnet scope."})
            continue
        if scope.get("zone") and target_zone and scope["zone"] != target_zone:
            if target_filter:
                raise HTTPException(status_code=403, detail={"code": "zone_mismatch", "message": "Managed target is outside the requested zone scope."})
            continue
        items.append(item)
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "reports": items,
    }


@router.get("/v1/hubs/memory_profile/reports/{session_id}")
async def hub_memory_profile_report(
    session_id: str,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    root_token: str | None = Header(default=None, alias="X-Root-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_read_auth_or_legacy_root_token(
        authorization=authorization,
        owner_token=owner_token,
        root_token=root_token,
    )
    _enforce_mcp_capability("operations.read.targets", auth=auth)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    item = get_memory_profile_report(session_id)
    if item is None:
        raise HTTPException(status_code=404, detail="memory profile report was not found")
    report = item.get("report") if isinstance(item.get("report"), dict) else {}
    target_id = str(item.get("hub_id") or "").strip()
    allowed_target_ids = _allowed_target_ids(auth)
    if allowed_target_ids and target_id not in allowed_target_ids:
        raise HTTPException(status_code=403, detail={"code": "target_forbidden", "message": "Managed target is outside the token target allowlist."})
    target_subnet = str(report.get("subnet_id") or "").strip()
    target_zone = str(report.get("zone") or "").strip()
    if scope.get("subnet_id") and target_subnet and scope["subnet_id"] != target_subnet:
        raise HTTPException(status_code=403, detail={"code": "scope_mismatch", "message": "Managed target is outside the requested subnet scope."})
    if scope.get("zone") and target_zone and scope["zone"] != target_zone:
        raise HTTPException(status_code=403, detail={"code": "zone_mismatch", "message": "Managed target is outside the requested zone scope."})
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "report": item,
    }


@router.get("/v1/hubs/memory_profile/reports/{session_id}/artifacts/{artifact_id}")
async def hub_memory_profile_artifact(
    session_id: str,
    artifact_id: str,
    offset: int = 0,
    max_bytes: int = 256 * 1024,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    root_token: str | None = Header(default=None, alias="X-Root-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_read_auth_or_legacy_root_token(
        authorization=authorization,
        owner_token=owner_token,
        root_token=root_token,
    )
    _enforce_mcp_capability("operations.read.targets", auth=auth)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    report_item = get_memory_profile_report(session_id)
    if report_item is None:
        raise HTTPException(status_code=404, detail="memory profile report was not found")
    report = report_item.get("report") if isinstance(report_item.get("report"), dict) else {}
    target_id = str(report_item.get("hub_id") or "").strip()
    allowed_target_ids = _allowed_target_ids(auth)
    if allowed_target_ids and target_id not in allowed_target_ids:
        raise HTTPException(status_code=403, detail={"code": "target_forbidden", "message": "Managed target is outside the token target allowlist."})
    target_subnet = str(report.get("subnet_id") or "").strip()
    target_zone = str(report.get("zone") or "").strip()
    if scope.get("subnet_id") and target_subnet and scope["subnet_id"] != target_subnet:
        raise HTTPException(status_code=403, detail={"code": "scope_mismatch", "message": "Managed target is outside the requested subnet scope."})
    if scope.get("zone") and target_zone and scope["zone"] != target_zone:
        raise HTTPException(status_code=403, detail={"code": "zone_mismatch", "message": "Managed target is outside the requested zone scope."})
    artifact = get_memory_profile_artifact(
        session_id,
        artifact_id,
        offset=offset,
        max_bytes=max_bytes,
    )
    if artifact is None:
        raise HTTPException(status_code=404, detail="memory profile artifact was not found")
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        **artifact,
    }


@router.get("/v1/hubs/memory_profile/reports/{session_id}/artifacts")
async def hub_memory_profile_artifacts(
    session_id: str,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    root_token: str | None = Header(default=None, alias="X-Root-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_read_auth_or_legacy_root_token(
        authorization=authorization,
        owner_token=owner_token,
        root_token=root_token,
    )
    _enforce_mcp_capability("operations.read.targets", auth=auth)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    report_item = get_memory_profile_report(session_id)
    if report_item is None:
        raise HTTPException(status_code=404, detail="memory profile report was not found")
    report = report_item.get("report") if isinstance(report_item.get("report"), dict) else {}
    target_id = str(report_item.get("hub_id") or "").strip()
    allowed_target_ids = _allowed_target_ids(auth)
    if allowed_target_ids and target_id not in allowed_target_ids:
        raise HTTPException(status_code=403, detail={"code": "target_forbidden", "message": "Managed target is outside the token target allowlist."})
    target_subnet = str(report.get("subnet_id") or "").strip()
    target_zone = str(report.get("zone") or "").strip()
    if scope.get("subnet_id") and target_subnet and scope["subnet_id"] != target_subnet:
        raise HTTPException(status_code=403, detail={"code": "scope_mismatch", "message": "Managed target is outside the requested subnet scope."})
    if scope.get("zone") and target_zone and scope["zone"] != target_zone:
        raise HTTPException(status_code=403, detail={"code": "zone_mismatch", "message": "Managed target is outside the requested zone scope."})
    artifacts = list_memory_profile_artifacts(session_id)
    if artifacts is None:
        raise HTTPException(status_code=404, detail="memory profile report was not found")
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        **artifacts,
    }


def _mcp_discovery_context(auth: dict[str, Any], scope: dict[str, Any]) -> dict[str, Any]:
    return {"actor": str(auth.get("actor") or "root:unknown"),
            "auth_method": str(auth.get("method") or "unknown"),
            "auth_context": auth, "scope": scope}


def _mcp_discovery_http_error(error: RootMcpToolError) -> HTTPException:
    status = (403 if error.code in {"target_forbidden", "scope_mismatch", "zone_mismatch"} else
              404 if error.code == "target_not_found" else
              409 if error.code == "target_discovery_changed" else 400)
    return HTTPException(status_code=status, detail={"code": error.code, "message": str(error)})


@root_router.get("/mcp/foundation")
async def root_mcp_foundation(
    target_id: str | None = None,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("development.read.foundation", auth=auth)
    try:
        foundation = foundation_snapshot(discovery_context=_mcp_discovery_context(auth, scope), target_id=target_id)
    except RootMcpToolError as exc:
        raise _mcp_discovery_http_error(exc) from None
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "foundation": foundation,
    }


@root_router.get("/mcp/contracts")
async def root_mcp_contracts(
    surface: str | None = None,
    plane_id: str | None = None,
    target_id: str | None = None,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("development.read.contracts" if str(surface or "").strip().lower() != "operations" else "operations.read.contracts", auth=auth)
    try:
        contracts = [
            item.to_dict()
            for item in visible_tool_contracts(
                **_mcp_discovery_context(auth, scope), surface=surface, plane_id=plane_id, target_id=target_id,
            )
        ]
        discovery_profile = discovery_scope_profile(target_id, scope, auth)
    except RootMcpToolError as exc:
        raise _mcp_discovery_http_error(exc) from None
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "contracts": contracts,
        **({"discovery_scope": discovery_profile} if discovery_profile else {}),
    }


@root_router.get("/browser-assets/cache-contract")
async def root_browser_assets_cache_contract(
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("development.read.contracts", auth=auth)
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "contract": {
            "schema": "adaos.root.browser_assets.cache_contract.v1",
            "state": "partial",
            "cacheKey": {
                "algorithm": "sha256",
                "format": "sha256:<hex>",
                "immutable": True,
            },
            "memberManifestSource": "materialized webspace resources",
            "rootStore": ".adaos/assets/public/blobs/sha256",
            "plannedEndpoints": {
                "getBlob": "/v1/root/browser-assets/blobs/sha256/{digest}",
                "ensureBlob": "/v1/root/browser-assets/cache/ensure",
                "manifest": "/v1/root/browser-assets/manifests/{subnet_id}/{owner_kind}/{owner_id}",
            },
            "deliveryUrl": "/assets/blobs/sha256/<aa>/<bb>/<digest>/<filename>",
            "privateResources": "deferred",
        },
    }


@root_router.post("/browser-assets/cache/ensure")
async def root_browser_assets_cache_ensure(
    body: RootBrowserAssetEnsureRequest,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("development.read.contracts", auth=auth)
    if body.sourceUrl:
        _enforce_mcp_capability("operations.write.targets", auth=auth)
    digest = _normalize_browser_asset_digest(cache_key=body.cacheKey, digest=body.digest)
    blob = _public_browser_asset_blob_file(digest)
    pulled = False
    if blob is None and body.sourceUrl:
        data, source_mime = await asyncio.to_thread(_fetch_public_browser_asset_source, body.sourceUrl)
        if body.sizeBytes is not None and int(body.sizeBytes) != len(data):
            raise HTTPException(status_code=409, detail="browser_asset_size_mismatch")
        try:
            publish_public_blob_bytes(
                data,
                filename=str(body.filename or "").strip() or _source_filename(body.sourceUrl, digest),
                mime=str(body.mime or source_mime or "").strip() or None,
                expected_digest=digest,
                ctx=get_ctx(),
            )
        except BrowserAssetPublishError as exc:
            status = 409 if str(exc) == "asset_digest_mismatch" else 422
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        pulled = True
        blob = _public_browser_asset_blob_file(digest)
    delivery_url = _public_browser_asset_delivery_url(blob) if blob is not None else None
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "cacheKey": f"sha256:{digest}",
        "present": blob is not None,
        "pulled": pulled,
        "deliveryUrl": delivery_url,
        "byteServing": "static:/assets" if blob is not None else None,
    }


@root_router.get("/browser-assets/blobs/sha256/{digest}")
async def root_browser_assets_blob_redirect(
    digest: str,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> RedirectResponse:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("development.read.contracts", auth=auth)
    normalized = _normalize_browser_asset_digest(digest=digest)
    blob = _public_browser_asset_blob_file(normalized)
    if blob is None:
        raise HTTPException(status_code=404, detail="browser_asset_not_found")
    return RedirectResponse(url=_public_browser_asset_delivery_url(blob), status_code=307)


@root_router.get("/browser-assets/manifests/{subnet_id}/{owner_kind}/{owner_id}")
async def root_browser_assets_manifest(
    subnet_id: str,
    owner_kind: str,
    owner_id: str,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("development.read.contracts", auth=auth)
    path = _browser_asset_manifest_path(owner_kind, owner_id)
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="browser_asset_manifest_not_found") from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="browser_asset_manifest_unreadable") from exc
    if not isinstance(manifest, dict):
        raise HTTPException(status_code=500, detail="browser_asset_manifest_invalid")
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "subnetId": subnet_id,
        "manifest": manifest,
    }


@root_router.get("/browser-assets/diagnostics")
async def root_browser_assets_diagnostics(
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("development.read.contracts", auth=auth)
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "diagnostics": browser_asset_diagnostics(ctx=get_ctx()),
    }


@root_router.post("/browser-assets/gc")
async def root_browser_assets_gc(
    body: RootBrowserAssetGcRequest,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("operations.write.targets", auth=auth)
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "gc": collect_browser_asset_garbage(
            dry_run=bool(body.dryRun),
            older_than_s=float(body.olderThanSeconds or 0.0),
            ctx=get_ctx(),
        ),
    }


@root_router.get("/mcp/descriptors")
async def root_mcp_descriptors(
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("development.read.descriptors", auth=auth)
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "descriptors": await asyncio.to_thread(list_descriptor_registry),
    }


@root_router.get("/mcp/descriptors/{descriptor_id}")
async def root_mcp_descriptor(
    descriptor_id: str,
    response: Response,
    level: str = "std",
    query: str | None = None,
    limit: int = 24,
    cursor: str | None = None,
    roots: list[str] | None = None,
    depth: int = 1,
    purpose: str = "authoring",
    if_none_match: str | None = None,
    since_digest: str | None = None,
    target_id: str | None = None,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("development.read.descriptors", auth=auth)
    try:
        descriptor = get_descriptor(
            descriptor_id,
            level=level,
            query=query,
            limit=max(1, min(int(limit or 24), 64)),
            cursor=cursor,
            roots=[str(item).strip() for item in roots or [] if str(item).strip()],
            depth=max(0, min(int(depth or 0), 3)),
            purpose=purpose,
            if_none_match=if_none_match,
            since_digest=since_digest,
            discovery_context=_mcp_discovery_context(auth, scope),
            target_id=target_id,
        )
    except RootMcpToolError as exc:
        raise _mcp_discovery_http_error(exc) from None
    except KeyError:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": f"Descriptor '{descriptor_id}' was not found."}) from None
    etag = str(descriptor.get("etag") or "").strip()
    if etag:
        response.headers["ETag"] = f'"{etag}"'
        response.headers["Cache-Control"] = "private, must-revalidate"
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "descriptor": descriptor,
    }


@root_router.get("/mcp/targets")
async def root_mcp_targets(
    environment: str | None = None,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    _enforce_mcp_capability("operations.read.targets", auth=auth)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    targets = list_managed_targets(environment=environment, subnet_id=scope.get("subnet_id"), zone=scope.get("zone"))
    allowed_target_ids = _allowed_target_ids(auth)
    if allowed_target_ids:
        targets = [item for item in targets if str(item.get("target_id") or "") in allowed_target_ids]
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "targets": targets,
    }


@root_router.post("/mcp/targets")
async def root_mcp_upsert_target(
    payload: RootMcpTargetUpsertRequest,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
) -> dict[str, Any]:
    auth = _require_root_write_auth(authorization=authorization, owner_token=owner_token)
    _enforce_mcp_capability("operations.write.targets", auth=auth)
    target = upsert_managed_target(payload.model_dump(mode="python"))
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "target": target.to_dict(),
    }


@root_router.get("/mcp/targets/{target_id}")
async def root_mcp_target(
    target_id: str,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    _enforce_mcp_capability("operations.read.targets", auth=auth)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    target = get_managed_target(target_id)
    if target is None:
        raise HTTPException(status_code=404, detail={"code": "target_not_found", "message": f"Managed target '{target_id}' was not found."})
    allowed_target_ids = _allowed_target_ids(auth)
    if allowed_target_ids and target_id not in allowed_target_ids:
        raise HTTPException(status_code=403, detail={"code": "target_forbidden", "message": "Managed target is outside the token target allowlist."})
    if scope.get("subnet_id") and target.get("subnet_id") and scope["subnet_id"] != target["subnet_id"]:
        raise HTTPException(status_code=403, detail={"code": "scope_mismatch", "message": "Managed target is outside the requested subnet scope."})
    if scope.get("zone") and target.get("zone") and scope["zone"] != target["zone"]:
        raise HTTPException(status_code=403, detail={"code": "zone_mismatch", "message": "Managed target is outside the requested zone scope."})
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "target": target,
    }


@root_router.get("/mcp/audit")
async def root_mcp_audit(
    limit: int = 50,
    tool_id: str | None = None,
    trace_id: str | None = None,
    actor: str | None = None,
    target_id: str | None = None,
    subnet_filter: str | None = None,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("audit.read", auth=auth)
    events = recent_audit_events(
        limit=max(1, min(int(limit), 200)),
        tool_id=tool_id,
        trace_id=trace_id,
        actor=actor,
        target_id=target_id,
        subnet_id=subnet_filter,
    )
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "events": events,
    }


@root_router.get("/mcp/yjs/load-mark/history")
async def root_mcp_yjs_load_mark_history(
    limit: int = 100,
    webspace_id: str | None = None,
    kind: str | None = None,
    bucket_id: str | None = None,
    display_contains: str | None = None,
    status: str | None = None,
    last_source: str | None = None,
    since_ts: float | None = None,
    until_ts: float | None = None,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("audit.read", auth=auth)
    history = _list_yjs_load_mark_history_rows(
        limit=max(1, min(int(limit), 2000)),
        webspace_id=webspace_id,
        kind=kind,
        bucket_id=bucket_id,
        display_contains=display_contains,
        status=status,
        last_source=last_source,
        since_ts=since_ts,
        until_ts=until_ts,
    )
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "history": history,
    }


@root_router.get("/mcp/logs/{category}")
async def root_mcp_logs(
    category: str,
    limit: int = 5,
    lines: int = 200,
    contains: str | None = None,
    query: str | None = None,
    cursor: str | None = None,
    page_size: int = 50,
    skill: str | None = None,
    file: str | None = None,
    scope: str | None = None,
    include_hub: bool = True,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    try:
        category_token = normalize_log_category(category)
    except ValueError:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Unknown log category."})
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    effective_scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("audit.read", auth=auth)
    requested_scope = str(scope or "").strip().lower() or "root_local"
    if requested_scope == "subnet_active":
        if not effective_scope.get("subnet_id"):
            raise HTTPException(status_code=400, detail={"code": "missing_scope", "message": "subnet_active logs require subnet scope."})
        payload = await aggregate_subnet_logs(
            category=category_token,
            subnet_id=str(effective_scope.get("subnet_id") or ""),
            limit=limit,
            lines=lines,
            contains=contains,
            query=query,
            cursor=cursor,
            page_size=page_size,
            skill=skill,
            file=file,
            include_hub=include_hub,
        )
    else:
        payload = _list_root_local_logs(
            category=category_token,
            limit=limit,
            lines=lines,
            contains=contains,
            query=query,
            cursor=cursor,
            page_size=page_size,
            skill=skill,
            file=file,
        )
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": effective_scope,
        "logs": payload,
    }


@root_router.get("/mcp/subnet/info")
async def root_mcp_subnet_info(
    target_id: str | None = None,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("operations.read.targets", auth=auth)
    info = _build_root_subnet_info(auth=auth, subnet_id=scope.get("subnet_id"), target_id=target_id)
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "subnet": info,
    }


@root_router.get("/mcp/subnet/analysis-health")
async def root_mcp_subnet_analysis_health(
    target_id: str | None = None,
    probe_logs: bool = True,
    lines: int = 20,
    include_hub: bool = True,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("operations.read.targets", auth=auth)
    _enforce_mcp_capability("audit.read", auth=auth)
    analysis = await _build_root_subnet_analysis_health(
        auth=auth,
        subnet_id=scope.get("subnet_id"),
        target_id=target_id,
        probe_logs=bool(probe_logs),
        lines=max(1, min(int(lines), 200)),
        include_hub=bool(include_hub),
    )
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "analysis": analysis,
    }


@root_router.get("/mcp/subnet/timeline")
async def root_mcp_subnet_timeline(
    target_id: str | None = None,
    limit: int = 100,
    include_control_reports: bool = True,
    include_profile_ops: bool = True,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("operations.read.targets", auth=auth)
    _enforce_mcp_capability("audit.read", auth=auth)
    timeline = _build_root_subnet_timeline(
        auth=auth,
        subnet_id=scope.get("subnet_id"),
        target_id=target_id,
        limit=max(1, min(int(limit), 300)),
        include_control_reports=bool(include_control_reports),
        include_profile_ops=bool(include_profile_ops),
    )
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "timeline": timeline,
    }


@root_router.get("/mcp/subnet/diagnostics")
async def root_mcp_subnet_diagnostics(
    target_id: str | None = None,
    session_limit: int = 5,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("operations.read.targets", auth=auth)
    diagnostics = _build_root_subnet_diagnostics(
        auth=auth,
        subnet_id=scope.get("subnet_id"),
        target_id=target_id,
        session_limit=max(1, min(int(session_limit), 10)),
    )
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "diagnostics": diagnostics,
    }


@root_router.post("/mcp/360log/snapshots")
async def root_mcp_create_360log_snapshot(
    payload: RootMcp360LogSnapshotRequest,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("audit.read", auth=auth)
    result = await asyncio.to_thread(
        create_360log_snapshot,
        reason=payload.reason,
        scope=payload.scope,
        subnet_id=payload.subnet_id or scope.get("subnet_id"),
        webspace_id=payload.webspace_id,
        lines=payload.lines,
        files=payload.files,
        timeout=payload.timeout,
    )
    audit_event_id = _append_direct_root_mcp_audit(
        tool_id="operations.create_360log_snapshot",
        actor=str(auth.get("actor") or "root:unknown"),
        auth_method=str(auth.get("method") or "unknown"),
        capability="audit.read",
        status="ok",
        meta={"scope": scope, "query": payload.model_dump()},
        result_summary={
            "kind": "360log_snapshot",
            "snapshot_id": result.get("snapshot_id"),
            "items_total": result.get("items_total"),
        },
    )
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "snapshot": result,
        "audit_event_id": audit_event_id,
    }


@root_router.get("/mcp/360log/snapshots")
async def root_mcp_list_360log_snapshot(
    limit: int = 20,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("audit.read", auth=auth)
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "snapshots": list_360log_snapshots(limit=max(1, min(int(limit), 100))),
    }


@root_router.get("/mcp/360log/snapshots/{snapshot_id}")
async def root_mcp_get_360log_snapshot(
    snapshot_id: str,
    include_timeline: bool = True,
    timeline_limit: int = 300,
    include_sources: bool = True,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    _enforce_mcp_capability("audit.read", auth=auth)
    try:
        snapshot = view_360log_snapshot(
            snapshot_id,
            include_timeline=bool(include_timeline),
            timeline_limit=max(1, min(int(timeline_limit), 2000)),
            include_sources=bool(include_sources),
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail={"code": "snapshot_not_found", "message": "360log snapshot was not found."}) from None
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "scope": scope,
        "snapshot": snapshot,
    }


@root_router.post("/mcp/access-tokens")
async def root_mcp_issue_access_token(
    payload: RootMcpAccessTokenIssueRequest,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
) -> dict[str, Any]:
    auth = _require_root_write_auth(authorization=authorization, owner_token=owner_token)
    _enforce_mcp_capability("operations.issue.tokens", auth=auth)
    issued = issue_access_token(
        audience=payload.audience,
        actor=str(auth.get("actor") or "root:unknown"),
        auth_method=str(auth.get("method") or "unknown"),
        ttl_seconds=payload.ttl_seconds,
        capabilities=list(payload.capabilities or []),
        subnet_id=payload.subnet_id,
        zone=payload.zone,
        target_id=payload.target_id,
        target_ids=list(payload.target_ids or []),
        note=payload.note,
    )
    audit_event_id = _append_direct_root_mcp_audit(
        tool_id="root.access_tokens.issue",
        actor=str(auth.get("actor") or "root:unknown"),
        auth_method=str(auth.get("method") or "unknown"),
        capability="operations.issue.tokens",
        status="ok",
        target_id=payload.target_id,
        meta={
            "subnet_id": issued.get("subnet_id"),
            "zone": issued.get("zone"),
            "audience": issued.get("audience"),
            "token_id": issued.get("token_id"),
        },
        result_summary={"kind": "access_token", "token_id": issued.get("token_id")},
        redactions=["result.access_token"],
    )
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "token": issued,
        "audit_event_id": audit_event_id,
    }


@root_router.get("/mcp/access-tokens")
async def root_mcp_list_access_tokens(
    limit: int = 100,
    status: str | None = None,
    audience: str | None = None,
    target_id: str | None = None,
    active_only: bool = False,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    _enforce_mcp_capability("operations.read.tokens", auth=auth)
    tokens = list_access_tokens(
        limit=max(1, min(int(limit), 200)),
        status=status,
        audience=audience,
        target_id=target_id,
        active_only=active_only,
    )
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "tokens": tokens,
    }


@root_router.post("/mcp/access-tokens/{token_id}/revoke")
async def root_mcp_revoke_access_token(
    token_id: str,
    payload: RootMcpAccessTokenRevokeRequest,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
) -> dict[str, Any]:
    auth = _require_root_write_auth(authorization=authorization, owner_token=owner_token)
    _enforce_mcp_capability("operations.revoke.tokens", auth=auth)
    try:
        record = revoke_access_token(
            token_id,
            actor=str(auth.get("actor") or "root:unknown"),
            auth_method=str(auth.get("method") or "unknown"),
            reason=payload.reason,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail={"code": "token_not_found", "message": "Access token not found."}) from None
    audit_event_id = _append_direct_root_mcp_audit(
        tool_id="root.access_tokens.revoke",
        actor=str(auth.get("actor") or "root:unknown"),
        auth_method=str(auth.get("method") or "unknown"),
        capability="operations.revoke.tokens",
        status="ok",
        target_id=str(record.get("primary_target_id") or ""),
        meta={
            "subnet_id": record.get("subnet_id"),
            "zone": record.get("zone"),
            "audience": record.get("audience"),
            "token_id": record.get("token_id"),
        },
        result_summary={"kind": "access_token", "token_id": record.get("token_id"), "status": record.get("status")},
    )
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "token": record,
        "audit_event_id": audit_event_id,
    }


@root_router.post("/mcp/sessions")
async def root_mcp_issue_session_lease(
    payload: RootMcpSessionLeaseIssueRequest,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
) -> dict[str, Any]:
    auth = _require_root_write_auth(authorization=authorization, owner_token=owner_token)
    _enforce_mcp_capability("operations.issue.tokens", auth=auth)
    issued = issue_mcp_session_lease(
        audience=payload.audience,
        actor=str(auth.get("actor") or "root:unknown"),
        auth_method=str(auth.get("method") or "unknown"),
        ttl_seconds=payload.ttl_seconds,
        capability_profile=payload.capability_profile,
        capabilities=list(payload.capabilities or []),
        subnet_id=payload.subnet_id,
        zone=payload.zone,
        target_id=payload.target_id,
        note=payload.note,
    )
    audit_event_id = _append_direct_root_mcp_audit(
        tool_id="root.mcp_sessions.issue",
        actor=str(auth.get("actor") or "root:unknown"),
        auth_method=str(auth.get("method") or "unknown"),
        capability="operations.issue.tokens",
        status="ok",
        target_id=payload.target_id,
        meta={
            "subnet_id": issued.get("subnet_id"),
            "zone": issued.get("zone"),
            "audience": issued.get("audience"),
            "session_id": issued.get("session_id"),
            "capability_profile": issued.get("capability_profile"),
        },
        result_summary={"kind": "mcp_session_lease", "session_id": issued.get("session_id")},
        redactions=["result.access_token"],
    )
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "session": issued,
        "audit_event_id": audit_event_id,
    }


@root_router.get("/mcp/sessions")
async def root_mcp_list_session_leases(
    limit: int = 100,
    status: str | None = None,
    audience: str | None = None,
    target_id: str | None = None,
    capability_profile: str | None = None,
    active_only: bool = False,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    _enforce_mcp_capability("operations.read.tokens", auth=auth)
    sessions = list_mcp_session_leases(
        limit=max(1, min(int(limit), 200)),
        status=status,
        audience=audience,
        target_id=target_id,
        capability_profile=capability_profile,
        active_only=active_only,
    )
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "sessions": sessions,
    }


@root_router.get("/mcp/sessions/{session_id}")
async def root_mcp_get_session_lease(
    session_id: str,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    _enforce_mcp_capability("operations.read.tokens", auth=auth)
    record = get_mcp_session_lease_record(session_id)
    if record is None:
        raise HTTPException(status_code=404, detail={"code": "session_not_found", "message": "MCP session lease was not found."})
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "session": record,
    }


@root_router.get("/mcp/sessions/{session_id}/openai-tool")
async def root_mcp_session_openai_tool(
    session_id: str,
    request: Request,
    server_label: str = "adaos_root",
    require_approval: str = "never",
    allowed_tools: str | None = None,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    same_session = str(auth.get("mcp_session_id") or "") == str(session_id)
    if not same_session:
        _enforce_mcp_capability("operations.read.tokens", auth=auth)

    record = get_mcp_session_lease_record(session_id)
    if record is None:
        raise HTTPException(status_code=404, detail={"code": "session_not_found", "message": "MCP session lease was not found."})
    if same_session and str(record.get("status") or "").strip().lower() != "active":
        raise HTTPException(status_code=401, detail={"code": "session_inactive", "message": "MCP session lease is not active."})
    access_token = _authorization_bearer(authorization) if same_session else str(record.get("access_token") or "")
    if not access_token:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "session_token_not_recoverable",
                "message": "OpenAI tool descriptor with authorization must be requested using the active MCP session bearer.",
            },
        )

    base_url = str(request.base_url).rstrip("/")
    tool: dict[str, Any] = {
        "type": "mcp",
        "server_label": str(server_label or "adaos_root").strip() or "adaos_root",
        "server_url": f"{base_url}/v1/root/mcp",
        "authorization": access_token,
        "require_approval": str(require_approval or "never").strip() or "never",
    }
    parsed_allowed_tools = [item.strip() for item in str(allowed_tools or "").split(",") if item.strip()]
    if parsed_allowed_tools:
        tool["allowed_tools"] = parsed_allowed_tools

    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "session": {
            "session_id": record.get("session_id"),
            "audience": record.get("audience"),
            "target_id": record.get("target_id"),
            "subnet_id": record.get("subnet_id"),
            "zone": record.get("zone"),
            "capability_profile": record.get("capability_profile"),
            "status": record.get("status"),
            "expires_at": record.get("expires_at"),
        },
        "openai": {
            "responses_tool": tool,
            "notes": [
                "Pass this object as one item in the OpenAI Responses API tools array.",
                "The LLM gateway must preserve MCP output items such as mcp_list_tools and mcp_call in traces.",
            ],
        },
    }


@root_router.post("/mcp/sessions/{session_id}/revoke")
async def root_mcp_revoke_session_lease(
    session_id: str,
    payload: RootMcpSessionLeaseRevokeRequest,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
) -> dict[str, Any]:
    auth = _require_root_write_auth(authorization=authorization, owner_token=owner_token)
    _enforce_mcp_capability("operations.revoke.tokens", auth=auth)
    try:
        record = revoke_mcp_session_lease(
            session_id,
            actor=str(auth.get("actor") or "root:unknown"),
            auth_method=str(auth.get("method") or "unknown"),
            reason=payload.reason,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail={"code": "session_not_found", "message": "MCP session lease was not found."}) from None
    audit_event_id = _append_direct_root_mcp_audit(
        tool_id="root.mcp_sessions.revoke",
        actor=str(auth.get("actor") or "root:unknown"),
        auth_method=str(auth.get("method") or "unknown"),
        capability="operations.revoke.tokens",
        status="ok",
        target_id=str(record.get("target_id") or ""),
        meta={
            "subnet_id": record.get("subnet_id"),
            "zone": record.get("zone"),
            "audience": record.get("audience"),
            "session_id": record.get("session_id"),
            "capability_profile": record.get("capability_profile"),
        },
        result_summary={"kind": "mcp_session_lease", "session_id": record.get("session_id"), "status": record.get("status")},
    )
    return {
        "ok": True,
        "auth": {"method": auth.get("method")},
        "session": record,
        "audit_event_id": audit_event_id,
    }


@root_router.post("/mcp/call")
async def root_mcp_call(
    payload: RootMcpCallRequest,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> dict[str, Any]:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    response = await asyncio.to_thread(
        invoke_tool,
        payload.tool_id,
        arguments=payload.arguments,
        request_id=payload.request_id,
        trace_id=payload.trace_id,
        actor=str(auth.get("actor") or "root:unknown"),
        auth_method=str(auth.get("method") or "unknown"),
        dry_run=payload.dry_run,
        scope=scope,
        auth_context=auth,
    )
    return {"ok": response.ok, "scope": scope, "response": response.to_dict()}


async def _dispatch_root_mcp_jsonrpc(
    payload: dict[str, Any] | list[Any],
    request: Request,
    response: Response,
    *,
    auth: dict[str, Any],
    authorization: str | None,
    scope: dict[str, Any],
) -> Any:
    bridge = _root_mcp_http_bridge(request=request, auth=auth, authorization=authorization, scope=scope)

    async def _handle_one(item: Any) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid JSON-RPC request."},
            }
        return await asyncio.to_thread(bridge.handle_request, item)

    if isinstance(payload, list):
        results = []
        for item in payload:
            result = await _handle_one(item)
            if result is not None:
                results.append(result)
        if not results:
            response.status_code = 202
            return {}
        return results

    result = await _handle_one(payload)
    if result is None:
        response.status_code = 202
        return {}
    return result


@root_router.post("/mcp/task/{task_id}")
async def root_task_mcp_jsonrpc(
    task_id: str,
    payload: dict[str, Any] | list[Any],
    request: Request,
    response: Response,
    authorization: str | None = Header(default=None),
) -> Any:
    auth = _require_task_mcp_auth(task_id=task_id, authorization=authorization)
    return await _dispatch_root_mcp_jsonrpc(
        payload,
        request,
        response,
        auth=auth,
        authorization=authorization,
        scope={},
    )


@root_router.post("/mcp")
async def root_mcp_jsonrpc(
    payload: dict[str, Any] | list[Any],
    request: Request,
    response: Response,
    authorization: str | None = Header(default=None),
    owner_token: str | None = Header(default=None, alias="X-Owner-Token"),
    subnet_id: str | None = Header(default=None, alias="X-AdaOS-Subnet-Id"),
    zone: str | None = Header(default=None, alias="X-AdaOS-Zone"),
) -> Any:
    auth = _require_root_access_auth(authorization=authorization, owner_token=owner_token)
    scope = _effective_mcp_scope(auth=auth, subnet_id=subnet_id, zone=zone)
    return await _dispatch_root_mcp_jsonrpc(
        payload,
        request,
        response,
        auth=auth,
        authorization=authorization,
        scope=scope,
    )


router.include_router(root_router)
router.include_router(subnet_router)
