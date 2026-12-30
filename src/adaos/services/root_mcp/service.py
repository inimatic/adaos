from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
import threading
import time
from typing import Any, Callable, Mapping

from adaos.build_info import BUILD_INFO
from adaos.services.agent_context import get_ctx
from adaos.services.id_gen import new_id
from adaos.services.builder.ticket_progress import work_progress_schema

from .audit import (
    append_audit_event,
    list_audit_events,
    target_activity_feed,
    target_capability_usage_summary,
    target_operational_timeline,
)
from .descriptor_search import get_descriptor_item as get_registry_descriptor_item
from .descriptor_search import search_descriptors as search_descriptor_registry
from .infra_access import (
    deploy_local_ref,
    publish_local_memory_profile,
    read_deploy_state,
    read_local_logs,
    read_test_results,
    restart_local_service,
    rollback_local_deploy,
    run_allowed_tests,
    run_local_healthchecks,
    retry_local_memory_profile,
    start_local_memory_profile,
    stop_local_memory_profile,
)
from .infra_access_skill import skill_state as infra_access_skill_state
from .model import (
    ROOT_MCP_RESPONSE_SCHEMA,
    RootMcpAuditEvent,
    RootMcpAvailability,
    RootMcpError,
    RootMcpResponseEnvelope,
    RootMcpSurface,
    RootMcpToolError,
    RootMcpToolContract,
    root_mcp_response_schema,
    schema_object,
)
from .output_profile import DEFAULT_REVIEW_CHARS, audit_search_contracts, measure_output, profile_audit_events
from .memory_reports import (
    get_memory_profile_artifact,
    get_memory_profile_report,
    list_memory_profile_artifacts,
    list_memory_profile_reports,
)
from .policy import _normalize_target_ids, evaluate_tool_access, observe_managed_target_scope
from .registry import (
    descriptor_registry_summary,
    get_descriptor_set,
    list_descriptor_sets,
    plane_registry_payload,
    project_abi_overviews,
    scoped_plane_registry_descriptor,
)
from .reports import control_report_registry_summary, list_control_reports
from .sessions import (
    DEFAULT_CAPABILITY_PROFILES,
    get_mcp_session_lease_record,
    issue_mcp_session_lease,
    list_mcp_session_leases,
    mcp_session_registry_summary,
    revoke_mcp_session_lease,
)
from .targets import get_managed_target as get_target_descriptor
from .targets import list_managed_targets as list_target_descriptors
from .targets import managed_target_registry_summary
from .tokens import (
    access_token_registry_summary,
    get_access_token_record,
    issue_access_token,
    list_access_tokens,
    revoke_access_token,
)
from .applications_plane import contracts as application_tool_contracts
from .applications_plane import handlers as application_tool_handlers
from .subnet_registry_plane import contracts as subnet_node_tool_contracts
from .subnet_registry_plane import handlers as subnet_node_tool_handlers
from .opaque_cursor import decode_opaque_cursor, encode_opaque_cursor
from .companion_plane import contracts as companion_tool_contracts
from .companion_plane import handlers as companion_tool_handlers
from .users_access_plane import contracts as users_access_tool_contracts
from .users_access_plane import handlers as users_access_tool_handlers
from .public_sites_plane import contracts as public_site_tool_contracts
from .public_sites_plane import handlers as public_site_tool_handlers
from .site_studio_entitlements_plane import contracts as site_studio_entitlement_tool_contracts
from .site_studio_entitlements_plane import handlers as site_studio_entitlement_tool_handlers


_DESCRIPTIVE_TOOL_CACHE_TTL_S = max(
    0.0, float(os.getenv("ADAOS_ROOT_MCP_DESCRIPTIVE_CACHE_TTL_S", "30") or "30")
)
_DESCRIPTIVE_TOOL_CACHE_MAX = max(
    16, int(os.getenv("ADAOS_ROOT_MCP_DESCRIPTIVE_CACHE_MAX", "128") or "128")
)
_DESCRIPTIVE_TOOL_CACHE_LOCK = threading.RLock()
_DESCRIPTIVE_TOOL_CACHE: dict[str, tuple[float, Any]] = {}
_DESCRIPTIVE_TOOL_IDS = {
    "nlu_authoring.get_context",
    "desktop.registry.lookup",
    "nlu_authoring.list_training_targets",
    "nlu_authoring.list_templates",
    "sdk.describe_surface",
}

_COLLECTION_PAGE_LIMIT = 24
_COLLECTION_PAGE_MAX = 100
_COLLECTION_KEYS = (
    "items",
    "operations",
    "components",
    "placements",
    "home_targets",
    "releases",
    "grants",
    "reports",
    "intakes",
    "appeals",
    "tickets",
    "feedback",
    "planes",
    "tokens",
    "sessions",
    "incidents",
    "artifacts",
    "templates",
    "training_targets",
    "snapshots",
    "contracts",
    "targets",
)


def _iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _text_or_none(value: Any) -> str | None:
    token = str(value or "").strip()
    return token or None


def _text_list(value: Any) -> list[str]:
    if isinstance(value, str):
        raw_items: list[Any] = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        raw_items = []
    items: list[str] = []
    for item in raw_items:
        token = str(item or "").strip()
        if token and token not in items:
            items.append(token)
    return items


def _run_async_from_sync(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    box: dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["result"] = asyncio.run(coro)
        except BaseException as exc:  # pragma: no cover - re-raised in caller thread
            box["error"] = exc

    thread = threading.Thread(
        target=_runner, name="root-mcp-async-handler", daemon=True
    )
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("result")


def _mcp_context(arguments: Mapping[str, Any]) -> dict[str, Any]:
    raw = arguments.get("_mcp_context")
    return dict(raw) if isinstance(raw, Mapping) else {}


def _mcp_root_scope(arguments: Mapping[str, Any]) -> dict[str, Any]:
    context = _mcp_context(arguments)
    scope = context.get("scope") if isinstance(context.get("scope"), Mapping) else {}
    auth_context = (
        context.get("auth_context")
        if isinstance(context.get("auth_context"), Mapping)
        else {}
    )
    subnet_id = _text_or_none(scope.get("subnet_id")) or _text_or_none(
        auth_context.get("subnet_id")
    )
    zone = _text_or_none(scope.get("zone")) or _text_or_none(auth_context.get("zone"))
    target_id = _text_or_none(arguments.get("target_id")) or _text_or_none(
        scope.get("target_id")
    )
    if target_id is None:
        allowed = auth_context.get("allowed_target_ids")
        if isinstance(allowed, list):
            target_id = next(
                (str(item).strip() for item in allowed if str(item or "").strip()), None
            )
    if target_id is None and subnet_id:
        target_id = f"hub:{subnet_id}"
    out = {"subnet_id": subnet_id, "zone": zone, "target_id": target_id}
    return {k: v for k, v in out.items() if v}


def _locale_order(
    *, request_locale: str | None, preferred_locales: list[str]
) -> list[str]:
    order: list[str] = []
    for item in [request_locale, *preferred_locales, "und"]:
        token = str(item or "").strip().lower()
        if token and token not in order:
            order.append(token)
    return order


def _root_host_summary() -> dict[str, Any]:
    ctx = get_ctx()
    conf = getattr(ctx, "config", None)
    role = str(getattr(conf, "role", "") or "").strip().lower() or "unknown"
    return {
        "node_id": getattr(conf, "node_id", None),
        "subnet_id": getattr(conf, "subnet_id", None),
        "host_role": role,
        "root_hosting_mode": "embedded_dev_root"
        if role == "hub"
        else "external_root_compatible",
    }


def plane_registry() -> dict[str, Any]:
    # Internal catalog projection does not publish another portable descriptor
    # snapshot. Both raw publication and scoped discovery use the same owner.
    payload = plane_registry_payload()
    planes = payload.get("planes") if isinstance(payload.get("planes"), list) else []
    return {
        "available": bool(payload.get("available", True)),
        "kind": str(payload.get("kind") or "mcp_plane_registry"),
        "planes": [dict(item) for item in planes if isinstance(item, dict)],
    }


def _plane_items() -> list[dict[str, Any]]:
    return list(plane_registry().get("planes") or [])


def get_plane(plane_id: str) -> dict[str, Any] | None:
    token = str(plane_id or "").strip().lower()
    if not token:
        return None
    for item in _plane_items():
        if str(item.get("plane_id") or "").strip().lower() == token:
            return item
    return None


def _contract_plane_id(contract: RootMcpToolContract) -> str:
    published_by = (
        str((contract.metadata or {}).get("published_by") or "").strip().lower()
    )
    if published_by.startswith("plane:"):
        return published_by.split(":", 1)[1].strip() or "foundation"
    if contract.id.startswith("adaos_dev."):
        return "adaos_dev"
    if contract.id.startswith("dev_ticket."):
        return "adaos_dev"
    if contract.id.startswith("development_feedback."):
        return "adaos_dev"
    if contract.id.startswith("skill_factory."):
        return "skill_factory_task"
    if contract.id.startswith("hub.memory."):
        return "profile_ops"
    return "foundation"


def _foundation_summary(*, visible_contracts: list[RootMcpToolContract] | None = None,
                        visible_planes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    managed_targets = list_target_descriptors()
    contracts = list_tool_contracts() if visible_contracts is None else visible_contracts
    plane_items = _plane_items() if visible_planes is None else visible_planes
    return {
        "id": "root-mcp-foundation",
        "status": "experimental",
        "build": {
            "version": BUILD_INFO.version,
            "build_date": BUILD_INFO.build_date,
        },
        "root": _root_host_summary(),
        "surfaces": {
            "development": {
                "enabled": True,
                "mode": "root_descriptor_cache",
                "scope": "descriptor registry over internal services, schemas, and stable vocabularies",
            },
            "operations": {
                "enabled": True,
                "mode": "managed-target skeleton",
                "scope": "root-hosted contracts and managed-target descriptors before target-side infra_access_skill execution",
            },
        },
        "planes": {
            str(item.get("plane_id") or ""): item
            for item in plane_items
            if str(item.get("plane_id") or "").strip()
        },
        "entrypoints": {
            "foundation": "/v1/root/mcp/foundation",
            "contracts": "/v1/root/mcp/contracts",
            "descriptors": "/v1/root/mcp/descriptors",
            "targets": "/v1/root/mcp/targets",
            "access_tokens": "/v1/root/mcp/access-tokens",
            "mcp_sessions": "/v1/root/mcp/sessions",
            "call": "/v1/root/mcp/call",
            "audit": "/v1/root/mcp/audit",
            "control_reports": "/v1/hubs/control/reports",
        },
        "registries": {
            "descriptor_registry": descriptor_registry_summary(),
            "managed_target_registry": managed_target_registry_summary(),
            "control_report_registry": control_report_registry_summary(),
            "access_token_registry": access_token_registry_summary(),
            "mcp_session_registry": mcp_session_registry_summary(),
        },
        "managed_targets": {
            "count": len(managed_targets),
            "first_target": "test hub",
            "publication_model": "skill-mediated",
            "preferred_target_surface": "infra_access_skill",
            "registry_status": "report-backed skeleton",
        },
        "infra_access_skill": {
            "state": infra_access_skill_state(),
        },
        "client": {
            "recommended_client": "RootMcpClient",
            "configuration_fields": ["root_url", "access_token", "subnet_id?", "zone?"],
            "intended_use": "external MCP clients such as Codex/VS Code integrations",
            "preferred_bootstrap": "root-issued MCP Session Lease for bearer-only routing context",
        },
        "capability_profiles": {
            "available": True,
            "profiles": sorted(DEFAULT_CAPABILITY_PROFILES.keys()),
        },
        "plane_registry": {
            "available": True,
            "plane_count": len(plane_items),
            "plane_ids": [
                str(item.get("plane_id") or "")
                for item in plane_items
                if str(item.get("plane_id") or "").strip()
            ],
        },
        "descriptor_cache": {
            "enabled": True,
            "mode": "root_descriptor_cache",
            "freshness_contract": "ttl-backed pseudo-static descriptors served directly from root",
        },
        "preferred_descriptive_surface": "adaos_dev",
        "tool_contract_count": len(contracts),
    }


def _placeholder_operational_contracts() -> list[RootMcpToolContract]:
    return []


def _mcp_plane_item_schema() -> dict[str, Any]:
    from .registry_read_schema import registry_read_profile_schema

    string_list = {"type": "array", "items": {"type": "string"}}
    return schema_object(
        properties={
            "plane_id": {"type": "string", "minLength": 1},
            "title": {"type": "string"},
            "enabled": {"type": "boolean"},
            "surface": {"type": "string", "enum": ["development", "operations"]},
            "mode": {"type": "string"},
            "published_by": {"type": "string"},
            "preferred_for": string_list,
            "descriptor_ids": string_list,
            "tool_prefixes": string_list,
            "capability_profiles": string_list,
            "backing_store": {"type": "string"},
            "registry_read_profile": registry_read_profile_schema(),
        },
        required=[
            "plane_id",
            "title",
            "enabled",
            "surface",
            "mode",
            "published_by",
            "preferred_for",
            "descriptor_ids",
            "tool_prefixes",
            "capability_profiles",
            "backing_store",
        ],
    )


def _mcp_tool_contract_schema() -> dict[str, Any]:
    from .registry_read_schema import registry_read_profile_schema

    return schema_object(
        properties={
            "id": {"type": "string"},
            "title": {"type": "string"},
            "surface": {"type": "string", "enum": [item.value for item in RootMcpSurface]},
            "summary": {"type": "string"},
            "input_schema": {"type": "object", "additionalProperties": True},
            "output_schema": {"type": "object", "additionalProperties": True},
            "required_capability": {"type": ["string", "null"]},
            "stability": {"type": "string"},
            "side_effects": {"type": "string"},
            "availability": {"type": "string", "enum": [item.value for item in RootMcpAvailability]},
            "metadata": {"type": "object", "additionalProperties": True, "properties": {
                "registry_provider": {"type": "string"},
                "read_profile": {"type": "string"},
                "registry_read_profile": registry_read_profile_schema(),
            }},
        },
        required=[
            "id",
            "title",
            "surface",
            "summary",
            "input_schema",
            "output_schema",
            "required_capability",
            "stability",
            "side_effects",
            "availability",
            "metadata",
        ],
    )


def _mcp_plane_registry_response_schema() -> dict[str, Any]:
    return root_mcp_response_schema(
        schema_object(
            properties={
                "available": {"type": "boolean"},
                "kind": {"const": "mcp_plane_registry"},
                "planes": {
                    "type": "array",
                    "items": _mcp_plane_item_schema(),
                },
                "discovery_scope": _mcp_discovery_scope_schema(),
                "page": _mcp_discovery_page_schema("planes"),
            },
            required=["available", "kind", "planes"],
        )
    )


def _mcp_plane_response_schema() -> dict[str, Any]:
    return root_mcp_response_schema(
        schema_object(
            properties={"plane": _mcp_plane_item_schema(), "discovery_scope": _mcp_discovery_scope_schema()},
            required=["plane"],
        )
    )


def _mcp_contract_list_response_schema() -> dict[str, Any]:
    return root_mcp_response_schema(
        schema_object(
            properties={
                "contracts": {
                    "type": "array",
                    "maxItems": 64,
                    "items": _mcp_tool_contract_schema(),
                },
                "count": {"type": "integer", "minimum": 0, "maximum": 64},
                "total_count": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 64},
                "offset": {"type": "integer", "minimum": 0},
                "has_more": {"type": "boolean"},
                "next_offset": {"type": ["integer", "null"], "minimum": 0},
                "discovery_scope": _mcp_discovery_scope_schema(),
            },
            required=[
                "contracts",
                "count",
                "total_count",
                "limit",
                "offset",
                "has_more",
                "next_offset",
            ],
        )
    )


def _mcp_discovery_scope_schema() -> dict[str, Any]:
    return schema_object(properties={
        "mode": {"const": "current_target"},
        "target_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "target_independent": {"const": "capability_only"},
        "execution_authority": {"const": False},
    }, required=["mode", "target_id", "target_independent", "execution_authority"])


def _mcp_discovery_page_schema(field: str) -> dict[str, Any]:
    return schema_object(properties={
        "field": {"const": field},
        "count": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": _COLLECTION_PAGE_MAX},
        "offset": {"type": "integer", "minimum": 0},
        "has_more": {"type": "boolean"},
        "digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
        "source_limit_reached": {"type": "boolean"},
        "next_cursor": {"type": ["string", "null"]},
    }, required=["field", "count", "limit", "offset", "has_more", "digest", "source_limit_reached", "next_cursor"])


def _discovery_target_input() -> dict[str, Any]:
    return {"type": "string", "minLength": 1, "maxLength": 200,
            "description": "Optional exact managed target; current target scope/surface filters target-addressed contracts."}


def _implemented_tool_contracts() -> list[RootMcpToolContract]:
    return [
        RootMcpToolContract(
            id="development.describe_foundation",
            title="Describe Root MCP Foundation",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return root-hosted MCP foundation summary and current surface status.",
            input_schema=schema_object(properties={"target_id": _discovery_target_input()}),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.foundation",
            metadata={"published_by": "root", "handler": "describe_foundation"},
        ),
        RootMcpToolContract(
            id="development.list_contracts",
            title="List tool contracts",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return current root MCP tool contracts, including operational placeholders.",
            input_schema=schema_object(
                properties={
                    "surface": {
                        "type": "string",
                        "enum": [item.value for item in RootMcpSurface],
                    },
                    "plane_id": {"type": "string"},
                    "target_id": _discovery_target_input(),
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 64,
                        "default": 8,
                    },
                    "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
                },
            ),
            output_schema=_mcp_contract_list_response_schema(),
            required_capability="development.read.contracts",
            metadata={"published_by": "root", "handler": "list_contracts"},
        ),
        RootMcpToolContract(
            id="development.list_planes",
            title="List MCP planes",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return the published Root MCP plane registry over descriptive and operational planes.",
            input_schema=schema_object(properties={"target_id": _discovery_target_input()}),
            output_schema=_mcp_plane_registry_response_schema(),
            required_capability="development.read.descriptors",
            metadata={"published_by": "root", "handler": "list_planes"},
        ),
        RootMcpToolContract(
            id="development.get_plane",
            title="Get MCP plane",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return one published Root MCP plane descriptor and its current catalog hints.",
            input_schema=schema_object(
                properties={"plane_id": {"type": "string"}, "target_id": _discovery_target_input()}, required=["plane_id"]
            ),
            output_schema=_mcp_plane_response_schema(),
            required_capability="development.read.descriptors",
            metadata={"published_by": "root", "handler": "get_plane"},
        ),
        RootMcpToolContract(
            id="development.list_descriptor_sets",
            title="List descriptor sets",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return the root-curated development descriptor catalog.",
            input_schema=schema_object(
                properties={
                    "limit": {"type": "integer", "minimum": 1, "maximum": 64},
                    "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
                }
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={"published_by": "root", "handler": "list_descriptor_sets"},
        ),
        RootMcpToolContract(
            id="development.get_descriptor_set",
            title="Get descriptor set",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return a root-curated descriptor payload such as sdk metadata, schemas, or template catalog.",
            input_schema=schema_object(
                properties={
                    "descriptor_id": {"type": "string"},
                    "target_id": _discovery_target_input(),
                    "level": {"type": "string", "enum": ["mini", "std", "rich"]},
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 64},
                    "cursor": {"type": "string"},
                    "purpose": {"type": "string", "enum": ["authoring", "migration"]},
                    "consumer": {
                        "type": "string",
                        "enum": ["builder", "migration", "diagnostics"],
                        "default": "builder",
                    },
                    "if_none_match": {"type": "string"},
                    "since_digest": {"type": "string"},
                },
                required=["descriptor_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={"published_by": "root", "handler": "get_descriptor_set"},
        ),
        RootMcpToolContract(
            id="development.search_descriptors",
            title="Search descriptors",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Search compact headers across root-curated descriptor sets without returning full payloads.",
            input_schema=schema_object(
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "descriptor_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 16,
                    },
                    "kinds": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 16,
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 64},
                    "cursor": {"type": "string"},
                },
                required=["query"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={"published_by": "root", "handler": "search_descriptors"},
        ),
        RootMcpToolContract(
            id="development.get_mcp_output_profile",
            title="Get MCP output profile",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return bounded output-size statistics and search pagination contract findings from Root MCP audit evidence.",
            input_schema=schema_object(
                properties={
                    "event_limit": {"type": "integer", "minimum": 1, "maximum": 100000},
                    "top_n": {"type": "integer", "minimum": 1, "maximum": 100},
                }
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.contracts",
            metadata={"published_by": "root", "handler": "get_mcp_output_profile"},
        ),
        RootMcpToolContract(
            id="development.get_descriptor_item",
            title="Get descriptor item",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return one exact descriptor item selected from a descriptor search result.",
            input_schema=schema_object(
                properties={
                    "descriptor_id": {"type": "string"},
                    "item_id": {"type": "string"},
                    "expected_source_digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                    "level": {"type": "string", "enum": ["mini", "std", "rich"]},
                    "purpose": {"type": "string", "enum": ["authoring", "migration"]},
                    "consumer": {
                        "type": "string",
                        "enum": ["builder", "migration", "diagnostics"],
                    },
                },
                required=["descriptor_id", "item_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={"published_by": "root", "handler": "get_descriptor_item"},
        ),
        RootMcpToolContract(
            id="development.get_system_model_vocabulary",
            title="Get system model vocabulary",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return the canonical system-model vocabulary published through the root descriptor registry.",
            input_schema=schema_object(),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.system_model",
            metadata={"published_by": "root", "handler": "get_system_model_vocabulary"},
        ),
        RootMcpToolContract(
            id="development.get_skill_manifest_schema",
            title="Get skill manifest schema",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return the skill manifest schema published through the root descriptor registry.",
            input_schema=schema_object(),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.skill_contracts",
            metadata={"published_by": "root", "handler": "get_skill_manifest_schema"},
        ),
        RootMcpToolContract(
            id="development.get_scenario_manifest_schema",
            title="Get scenario manifest schema",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return the scenario manifest schema published through the root descriptor registry.",
            input_schema=schema_object(),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.scenario_contracts",
            metadata={
                "published_by": "root",
                "handler": "get_scenario_manifest_schema",
            },
        ),
        RootMcpToolContract(
            id="adaos_dev.get_architecture_catalog",
            title="Get AdaOS architecture catalog",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return the root-curated AdaOS architecture catalog for Builder and authoring workflows.",
            input_schema=schema_object(
                properties={
                    "query": {"type": "string"},
                    "roots": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
                    "depth": {"type": "integer", "minimum": 0, "maximum": 3},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 64, "default": 8},
                    "cursor": {"type": "string"},
                    "if_none_match": {"type": "string"},
                    "since_digest": {"type": "string"},
                }
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "adaos_dev_get_architecture_catalog",
            },
        ),
        RootMcpToolContract(
            id="adaos_dev.get_sdk_metadata",
            title="Get AdaOS SDK metadata",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return SDK export metadata through the AdaOSDevPlane typed descriptive surface.",
            input_schema=schema_object(
                properties={
                    "level": {"type": "string", "enum": ["mini", "std", "rich"]},
                    "query": {
                        "type": "string",
                        "description": "Task language used to select relevant public SDK symbols.",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 64, "default": 12},
                    "cursor": {"type": "string"},
                    "purpose": {"type": "string", "enum": ["authoring", "migration"]},
                    "consumer": {
                        "type": "string",
                        "enum": ["builder", "migration", "diagnostics"],
                        "default": "builder",
                    },
                    "if_none_match": {"type": "string"},
                    "since_digest": {"type": "string"},
                }
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "adaos_dev_get_sdk_metadata",
            },
        ),
        RootMcpToolContract(
            id="adaos_dev.get_template_catalog",
            title="Get template catalog",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return root-curated skill and scenario templates through AdaOSDevPlane.",
            input_schema=schema_object(),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "adaos_dev_get_template_catalog",
            },
        ),
        RootMcpToolContract(
            id="adaos_dev.get_public_skill_registry",
            title="Get public skill registry summary",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return the published workspace skill registry summary through AdaOSDevPlane.",
            input_schema=schema_object(
                properties={
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 64},
                    "cursor": {"type": "string"},
                    "if_none_match": {"type": "string"},
                    "since_digest": {"type": "string"},
                }
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "adaos_dev_get_public_skill_registry",
            },
        ),
        RootMcpToolContract(
            id="adaos_dev.get_public_scenario_registry",
            title="Get public scenario registry summary",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return the published workspace scenario registry summary through AdaOSDevPlane.",
            input_schema=schema_object(
                properties={
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 64},
                    "cursor": {"type": "string"},
                    "if_none_match": {"type": "string"},
                    "since_digest": {"type": "string"},
                }
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "adaos_dev_get_public_scenario_registry",
            },
        ),
        RootMcpToolContract(
            id="adaos_dev.get_named_entity_registry",
            title="Get named entity registry",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return the compact read-only canonical named-entity registry through AdaOSDevPlane.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "webspace_id": {"type": "string"},
                    "kind": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 64},
                    "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
                    "include_conflicts": {"type": "boolean", "default": False},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "adaos_dev_get_named_entity_registry",
            },
        ),
        RootMcpToolContract(
            id="builder.get_context",
            title="Get Builder context",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return a compact read-only Builder context bundle with descriptors, provenance, NLU context, and redaction boundaries.",
            input_schema=schema_object(
                properties={
                    "webspace_id": {"type": "string"},
                    "level": {"type": "string", "enum": ["mini", "std", "rich"]},
                    "request_locale": {"type": "string"},
                    "preferred_locales": {"type": "array", "items": {"type": "string"}},
                    "include_live": {"type": "boolean"},
                    "include_hints": {"type": "boolean"},
                    "include_payloads": {"type": "boolean"},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "builder_get_context",
            },
        ),
        RootMcpToolContract(
            id="builder.source_recovery.plan",
            title="Plan Builder source recovery",
            surface=RootMcpSurface.DEVELOPMENT,
            summary=(
                "Compare immutable release, Workspace, and DEV source and return admissible "
                "recovery decisions without mutation."
            ),
            input_schema=schema_object(
                properties={
                    "kind": {
                        "type": "string",
                        "enum": ["project", "scenario", "skill"],
                    },
                    "artifact_id": {"type": "string"},
                    "project_id": {"type": "string"},
                },
                required=["kind", "artifact_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "builder_source_recovery_plan",
            },
        ),
        RootMcpToolContract(
            id="builder.source_recovery.apply",
            title="Apply reviewed Builder source recovery",
            surface=RootMcpSurface.DEVELOPMENT,
            summary=(
                "Apply digest-bound reviewed recovery decisions to DEV, preserve source "
                "evidence, and create a planned Builder Change."
            ),
            input_schema=schema_object(
                properties={
                    "kind": {
                        "type": "string",
                        "enum": ["project", "scenario", "skill"],
                    },
                    "artifact_id": {"type": "string"},
                    "project_id": {"type": "string"},
                    "expected_plan_digest": {
                        "type": "string",
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "decisions": {
                        "type": "object",
                        "additionalProperties": {
                            "type": "string",
                            "enum": [
                                "keep_dev",
                                "adopt_workspace",
                                "reset_to_locked",
                                "read_only",
                            ],
                        },
                    },
                    "actor": {"type": "string"},
                },
                required=["kind", "artifact_id", "expected_plan_digest"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.write.source_recovery",
            side_effects="write",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "builder_source_recovery_apply",
            },
        ),
        RootMcpToolContract(
            id="development_feedback.list",
            title="List development feedback",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Filter model and developer observations by lifecycle, category, source, target, blocker state, and text.",
            input_schema=schema_object(
                properties={
                    "status": {"type": "string"},
                    "category": {"type": "string"},
                    "source": {"type": "string"},
                    "blocking": {"type": "boolean"},
                    "target_ref": {"type": "string"},
                    "search": {"type": "string"},
                    "rejection_class": {"type": "string"},
                    "contract_ref": {"type": "string"},
                    "operation_id": {"type": "string"},
                    "owner_route": {"type": "string"},
                    "qualification_status": {"type": "string"},
                    "updated_since": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.feedback",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "development_feedback_list",
            },
        ),
        RootMcpToolContract(
            id="development_feedback.show",
            title="Show development feedback",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Read one development feedback record with discussion, evidence, relations, and promoted ticket refs.",
            input_schema=schema_object(
                properties={"feedback_id": {"type": "string"}},
                required=["feedback_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.feedback",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "development_feedback_show",
            },
        ),
        RootMcpToolContract(
            id="development_feedback.qualification_preview",
            title="Preview development feedback routing",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Read a deterministic, advisory owner and promotion route without changing feedback authority.",
            input_schema=schema_object(
                properties={"feedback_id": {"type": "string"}},
                required=["feedback_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.feedback",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "development_feedback_qualification_preview",
            },
        ),
        RootMcpToolContract(
            id="development_feedback.qualify",
            title="Qualify development feedback owner",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Persist a reviewed owner route using the authenticated human or policy actor.",
            input_schema=schema_object(
                properties={
                    "feedback_id": {"type": "string"},
                    "owner_route": {"type": "string"},
                    "promotion_route": {
                        "type": "string",
                        "enum": ["project", "sdk_understanding", "core"],
                    },
                    "owner_ref": {"type": "string"},
                    "rationale": {"type": "string"},
                    "expected_revision": {"type": "integer", "minimum": 1},
                },
                required=[
                    "feedback_id",
                    "owner_route",
                    "promotion_route",
                    "rationale",
                ],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.qualify.feedback",
            side_effects="write",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "development_feedback_qualify",
            },
        ),
        RootMcpToolContract(
            id="development_feedback.capture",
            title="Capture development feedback",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Record or deduplicate a typed model/developer observation without creating a Dev Ticket.",
            input_schema=schema_object(
                properties={
                    "summary": {"type": "string"},
                    "source": {"type": "string"},
                    "category": {"type": "string"},
                    "blocking": {"type": "boolean"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "impact": {"type": "array", "items": {"type": "string"}},
                    "target_refs": {"type": "array", "items": {"type": "string"}},
                    "details": {"type": "string"},
                    "recommendation": {"type": "string"},
                    "evidence_refs": {"type": "array", "items": {"type": "object"}},
                    "relation_refs": {"type": "array", "items": {"type": "object"}},
                    "classification": {"type": "object"},
                    "dedup_key": {"type": "string"},
                    "actor": {"type": "string"},
                },
                required=["summary", "source", "category"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.write.feedback",
            side_effects="write",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "development_feedback_capture",
            },
        ),
        RootMcpToolContract(
            id="development_feedback.operate",
            title="Operate development feedback",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Triage, accept, reject, discuss, or promote accepted feedback to an owned Dev Ticket route.",
            input_schema=schema_object(
                properties={
                    "feedback_id": {"type": "string"},
                    "operation": {
                        "type": "string",
                        "enum": ["triage", "accept", "reject", "comment", "promote"],
                    },
                    "actor": {"type": "string"},
                    "reason": {"type": "string"},
                    "body": {"type": "string"},
                    "classification": {"type": "object"},
                    "route": {
                        "type": "string",
                        "enum": ["project", "sdk_understanding", "core", "qualified"],
                    },
                    "payload": {"type": "object"},
                    "expected_revision": {"type": "integer", "minimum": 1},
                },
                required=["feedback_id", "operation"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.write.feedback",
            side_effects="write",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "development_feedback_operate",
            },
        ),
        RootMcpToolContract(
            id="dev_ticket.list",
            title="List relevant Dev Tickets",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Query the authoritative local Dev Ticket inbox by lifecycle, owner, component, text, and update time.",
            input_schema=schema_object(
                properties={
                    "status": {"type": "string"},
                    "status_group": {"type": "string"},
                    "target_id": {"type": "string"},
                    "kind": {"type": "string"},
                    "owner_area": {"type": "string"},
                    "component_ref": {"type": "string"},
                    "search": {"type": "string"},
                    "updated_since": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.tickets",
            metadata={"published_by": "plane:adaos_dev", "handler": "dev_ticket_list"},
        ),
        RootMcpToolContract(
            id="dev_ticket.show",
            title="Show Dev Ticket",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return one Dev Ticket, or its bounded current/retained linked Builder attempt without DEV or task output hydration.",
            input_schema=schema_object(
                properties={"ticket_id": {"type": "string"},
                            "projection": {"type": "string", "enum": ["full", "work_progress"], "default": "full"}},
                required=["ticket_id"],
            ),
            output_schema=root_mcp_response_schema({"oneOf": [
                schema_object(properties={"ticket": {"type": "object"}}, required=["ticket"]),
                work_progress_schema(),
            ]}),
            required_capability="development.read.tickets",
            metadata={"published_by": "plane:adaos_dev", "handler": "dev_ticket_show"},
        ),
        RootMcpToolContract(
            id="dev_ticket.core_backlog",
            title="Inspect Core Dev Ticket backlog",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Read the ranked Core backlog by component, impact, affected projects or subnets, release target, and verification state.",
            input_schema=schema_object(
                properties={
                    "component_ref": {"type": "string"},
                    "impact": {"type": "string"},
                    "status_group": {"type": "string"},
                    "affected_project_id": {"type": "string"},
                    "affected_subnet_id": {"type": "string"},
                    "release_target": {"type": "string"},
                    "verification_state": {"type": "string"},
                    "search": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.tickets",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "dev_ticket_core_backlog",
            },
        ),
        RootMcpToolContract(
            id="dev_ticket.events",
            title="Read Dev Ticket change feed",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Read durable Dev Ticket lifecycle events after an optional cursor, including core capability fanout.",
            input_schema=schema_object(
                properties={
                    "after": {"type": "string"},
                    "updated_since": {"type": "string"},
                    "ticket_id": {"type": "string"},
                    "owner_area": {"type": "string"},
                    "project_id": {"type": "string"},
                    "scenario_id": {"type": "string"},
                    "skill_id": {"type": "string"},
                    "modal_id": {"type": "string"},
                    "component": {"type": "string"},
                    "component_ref": {"type": "string"},
                    "kind": {"type": "string"},
                    "search": {"type": "string"},
                    "status_group": {"type": "string"},
                    "include_snapshot": {"type": "boolean"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 2000},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.tickets",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "dev_ticket_events",
            },
        ),
        RootMcpToolContract(
            id="dev_ticket.create",
            title="Create Dev Ticket",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Create or deduplicate a scoped Dev Ticket instead of leaving a documentation TODO.",
            input_schema=schema_object(
                properties={
                    "summary": {"type": "string"},
                    "kind": {"type": "string"},
                    "signal_kind": {"type": "string"},
                    "target_scope": {"type": "object"},
                    "owner_area": {"type": "string"},
                    "component_ref": {"type": "string"},
                    "severity": {"type": "string"},
                    "blocking": {"type": "boolean"},
                    "status": {"type": "string"},
                    "actor": {"type": "string"},
                    "evidence_refs": {"type": "array", "items": {"type": "object"}},
                    "metadata": {"type": "object"},
                },
                required=["summary"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.write.tickets",
            side_effects="write",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "dev_ticket_create",
            },
        ),
        RootMcpToolContract(
            id="dev_ticket.operate",
            title="Operate Dev Ticket",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Claim, comment, defer, resolve, verify, close, reopen, or transition an owned Core Dev Ticket with evidence gates.",
            input_schema=schema_object(
                properties={
                    "ticket_id": {"type": "string"},
                    "operation": {
                        "type": "string",
                        "enum": [
                            "claim",
                            "start",
                            "comment",
                            "defer",
                            "resolve",
                            "verify",
                            "close",
                            "reopen",
                            "duplicate",
                            "related",
                            "external_draft",
                            "core_transition",
                        ],
                    },
                    "actor": {"type": "string"},
                    "payload": {"type": "object"},
                    "evidence_refs": {"type": "array", "items": {"type": "object"}},
                    "expected_revision": {"type": "integer", "minimum": 1},
                },
                required=["ticket_id", "operation"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.write.tickets",
            side_effects="write",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "dev_ticket_operate",
            },
        ),
        RootMcpToolContract(
            id="dev_ticket.artifacts",
            title="List Dev Ticket artifacts",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="List screenshot and evidence artifact manifests linked to one Dev Ticket.",
            input_schema=schema_object(properties={"ticket_id": {"type": "string"}}),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.ticket_artifacts",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "dev_ticket_artifacts",
            },
        ),
        RootMcpToolContract(
            id="dev_ticket.get_artifact",
            title="Get Dev Ticket artifact",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Resolve a Dev Ticket artifact id to its governed local manifest and logical content location.",
            input_schema=schema_object(
                properties={"artifact_id": {"type": "string"}},
                required=["artifact_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.ticket_artifacts",
            metadata={
                "published_by": "plane:adaos_dev",
                "handler": "dev_ticket_get_artifact",
            },
        ),
        RootMcpToolContract(
            id="context.search",
            title="Search governed context capsules",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Search compact context capsule headers by text and exact scope before selecting one detail record.",
            input_schema=schema_object(
                properties={
                    "query": {"type": "string"},
                    "subject_ref": {"type": "string"},
                    "kind": {"type": "string"},
                    "trust_class": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 64},
                    "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
                },
                required=["query"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="context.read",
            metadata={
                "published_by": "plane:context_control",
                "handler": "context_search",
            },
        ),
        RootMcpToolContract(
            id="context.get_capsule",
            title="Get governed context capsule",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Read one exact context capsule and its content after context.search selection.",
            input_schema=schema_object(
                properties={"capsule_id": {"type": "string"}},
                required=["capsule_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="context.read",
            metadata={
                "published_by": "plane:context_control",
                "handler": "context_get_capsule",
            },
        ),
        RootMcpToolContract(
            id="context.resolve",
            title="Resolve governed context",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Resolve an admissible typed context graph for exact subjects, purpose, audience, policy, and as-of time.",
            input_schema=schema_object(
                properties={
                    "subject_refs": {"type": "array", "items": {"type": "string"}},
                    "scope_ref": {"type": "string"},
                    "purpose": {"type": "string"},
                    "audience": {"type": "string"},
                    "branch": {"type": "string"},
                    "as_of": {"type": "string"},
                    "policy": {"type": "object"},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="context.read",
            metadata={
                "published_by": "plane:context_control",
                "handler": "context_resolve",
            },
        ),
        RootMcpToolContract(
            id="context.plan",
            title="Plan governed context",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Select the minimal deterministic working set under an explicit token and policy budget.",
            input_schema=schema_object(
                properties={
                    "resolution": {"type": "object"},
                    "resolution_ref": {"type": "string"},
                    "token_budget": {"type": "integer", "minimum": 1},
                    "model_profile": {"type": "object"},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="context.read",
            metadata={
                "published_by": "plane:context_control",
                "handler": "context_plan",
            },
        ),
        RootMcpToolContract(
            id="context.compile",
            title="Compile governed context",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Compile one Context Plan into a provider-neutral packet and selected model text layout.",
            input_schema=schema_object(
                properties={
                    "plan": {"type": "object"},
                    "plan_id": {"type": "string"},
                    "plan_ref": {"type": "string"},
                    "base_packet_ref": {"type": "string"},
                    "output_format": {
                        "type": "string",
                        "enum": ["json", "min_json", "jsonl", "toon"],
                    },
                    "role_authority": {"type": "object"},
                    "output_contract": {"type": "object"},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="context.read",
            metadata={
                "published_by": "plane:context_control",
                "handler": "context_compile",
            },
        ),
        RootMcpToolContract(
            id="context.inspect",
            title="Inspect context attribution",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Inspect selected, omitted, denied, cost, cache, and validation receipts for an agent run.",
            input_schema=schema_object(
                properties={"run_ref": {"type": "string"}}, required=["run_ref"]
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="context.read",
            metadata={
                "published_by": "plane:context_control",
                "handler": "context_inspect",
            },
        ),
        RootMcpToolContract(
            id="context.record_receipt",
            title="Record context receipt",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Record immutable context attribution, provider usage, local-Codex usage, and validation evidence.",
            input_schema=schema_object(additional_properties=True),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="context.receipt.write",
            side_effects="write",
            metadata={
                "published_by": "plane:context_control",
                "handler": "context_record_receipt",
            },
        ),
        RootMcpToolContract(
            id="context.propose_memory",
            title="Propose context memory",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Create an unpromoted memory candidate from run evidence; independent qualification remains mandatory.",
            input_schema=schema_object(additional_properties=True),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="context.memory.propose",
            side_effects="write",
            metadata={
                "published_by": "plane:context_control",
                "handler": "context_propose_memory",
            },
        ),
        RootMcpToolContract(
            id="skill_factory.get_status",
            title="Get Skill Factory status",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return Root Skill Factory queue, forge policy, dev-node registry, and ready-event diagnostics.",
            input_schema=schema_object(
                properties={"include_tasks": {"type": "boolean"}}
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="skill_factory.read.status",
            metadata={
                "published_by": "plane:skill_factory_task",
                "handler": "skill_factory_get_status",
            },
        ),
        RootMcpToolContract(
            id="skill_factory.submit_realize_request",
            title="Submit realize request",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Submit a normalized Builder realize_request into the Root development queue.",
            input_schema=schema_object(
                properties={
                    "realize_request": {"type": "object"},
                    "priority": {"type": "integer"},
                    "timeout_seconds": {"type": "integer", "minimum": 60},
                    "max_attempts": {"type": "integer", "minimum": 1},
                },
                additional_properties=True,
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="skill_factory.submit.realize_request",
            side_effects="write",
            metadata={
                "published_by": "plane:skill_factory_task",
                "handler": "skill_factory_submit_realize_request",
            },
        ),
        RootMcpToolContract(
            id="skill_factory.register_dev_node",
            title="Register dev node",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Register or update an isolated Skill Factory development node.",
            input_schema=schema_object(
                properties={"registration": {"type": "object"}},
                additional_properties=True,
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="skill_factory.dev_node.register",
            side_effects="write",
            metadata={
                "published_by": "plane:skill_factory_task",
                "handler": "skill_factory_register_dev_node",
            },
        ),
        RootMcpToolContract(
            id="skill_factory.heartbeat",
            title="Heartbeat dev node",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Update liveness and current status for an isolated development node.",
            input_schema=schema_object(
                properties={
                    "node_id": {"type": "string"},
                    "status": {"type": "string"},
                    "current_task_id": {"type": "string"},
                    "load": {"type": "object"},
                },
                required=["node_id"],
                additional_properties=True,
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="skill_factory.dev_node.heartbeat",
            side_effects="write",
            metadata={
                "published_by": "plane:skill_factory_task",
                "handler": "skill_factory_heartbeat",
            },
        ),
        RootMcpToolContract(
            id="skill_factory.poll_assignment",
            title="Poll task assignment",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Poll Root for the next queued Skill Factory task assignment for a dev node.",
            input_schema=schema_object(
                properties={"node_id": {"type": "string"}}, required=["node_id"]
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="skill_factory.dev_task.poll",
            side_effects="write",
            metadata={
                "published_by": "plane:skill_factory_task",
                "handler": "skill_factory_poll_assignment",
            },
        ),
        RootMcpToolContract(
            id="skill_factory.report_progress",
            title="Report task progress",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Report Skill Factory task progress from an assigned isolated dev node.",
            input_schema=schema_object(
                properties={
                    "task_id": {"type": "string"},
                    "node_id": {"type": "string"},
                    "status": {"type": "string"},
                    "stage": {"type": "string"},
                    "message": {"type": "string"},
                    "details": {"type": "object"},
                },
                required=["task_id"],
                additional_properties=True,
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="skill_factory.dev_task.report",
            side_effects="write",
            metadata={
                "published_by": "plane:skill_factory_task",
                "handler": "skill_factory_report_progress",
            },
        ),
        RootMcpToolContract(
            id="skill_factory.complete_task",
            title="Complete task",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Report a completed Skill Factory dev result and emit a ready event after branch/path validation.",
            input_schema=schema_object(
                properties={"dev_result": {"type": "object"}},
                additional_properties=True,
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="skill_factory.dev_task.report",
            side_effects="write",
            metadata={
                "published_by": "plane:skill_factory_task",
                "handler": "skill_factory_complete_task",
            },
        ),
        RootMcpToolContract(
            id="skill_factory.fail_task",
            title="Fail task",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Report a failed Skill Factory task and optionally requeue it according to retry policy.",
            input_schema=schema_object(
                properties={"failure": {"type": "object"}},
                additional_properties=True,
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="skill_factory.dev_task.report",
            side_effects="write",
            metadata={
                "published_by": "plane:skill_factory_task",
                "handler": "skill_factory_fail_task",
            },
        ),
        RootMcpToolContract(
            id="skill_factory.cancel_task",
            title="Cancel task",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Cancel a queued or active Skill Factory task.",
            input_schema=schema_object(
                properties={
                    "task_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                required=["task_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="skill_factory.dev_task.cancel",
            side_effects="write",
            metadata={
                "published_by": "plane:skill_factory_task",
                "handler": "skill_factory_cancel_task",
            },
        ),
        RootMcpToolContract(
            id="skill_factory.set_queue_paused",
            title="Pause or resume queue",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Pause or resume Skill Factory task assignment without deleting queued tasks.",
            input_schema=schema_object(
                properties={
                    "paused": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                required=["paused"],
                additional_properties=True,
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="skill_factory.operator.control",
            side_effects="write",
            metadata={
                "published_by": "plane:skill_factory_task",
                "handler": "skill_factory_set_queue_paused",
            },
        ),
        RootMcpToolContract(
            id="skill_factory.drain_dev_node",
            title="Drain dev node",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Stop assigning new work to a registered dev node.",
            input_schema=schema_object(
                properties={
                    "node_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                required=["node_id"],
                additional_properties=True,
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="skill_factory.operator.control",
            side_effects="write",
            metadata={
                "published_by": "plane:skill_factory_task",
                "handler": "skill_factory_drain_dev_node",
            },
        ),
        RootMcpToolContract(
            id="skill_factory.quarantine_dev_node",
            title="Quarantine dev node",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Quarantine a dev node so it cannot receive new Skill Factory assignments.",
            input_schema=schema_object(
                properties={
                    "node_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                required=["node_id"],
                additional_properties=True,
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="skill_factory.operator.control",
            side_effects="write",
            metadata={
                "published_by": "plane:skill_factory_task",
                "handler": "skill_factory_quarantine_dev_node",
            },
        ),
        RootMcpToolContract(
            id="skill_factory.revoke_dev_node_credentials",
            title="Revoke dev node credentials",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Mark a dev node's task credentials as revoked and prevent further assignment polling.",
            input_schema=schema_object(
                properties={
                    "node_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                required=["node_id"],
                additional_properties=True,
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="skill_factory.operator.control",
            side_effects="write",
            metadata={
                "published_by": "plane:skill_factory_task",
                "handler": "skill_factory_revoke_dev_node_credentials",
            },
        ),
        RootMcpToolContract(
            id="skill_factory.retry_task",
            title="Retry task",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Requeue a failed, expired, or cancelled Skill Factory task, optionally avoiding the previous node.",
            input_schema=schema_object(
                properties={
                    "task_id": {"type": "string"},
                    "reason": {"type": "string"},
                    "avoid_previous_node": {"type": "boolean"},
                },
                required=["task_id"],
                additional_properties=True,
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="skill_factory.operator.control",
            side_effects="write",
            metadata={
                "published_by": "plane:skill_factory_task",
                "handler": "skill_factory_retry_task",
            },
        ),
        RootMcpToolContract(
            id="nlu_authoring.get_context",
            title="Get NLU authoring context",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return read-only NLU authoring context with named entities, action surface, runtime/process state, hints, locale data, and boundaries.",
            input_schema=schema_object(
                properties={
                    "webspace_id": {"type": "string"},
                    "kind": {"type": "string"},
                    "request_locale": {"type": "string"},
                    "preferred_locales": {"type": "array", "items": {"type": "string"}},
                    "include_live": {"type": "boolean"},
                    "include_hints": {"type": "boolean"},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "nlu_authoring_get_context",
            },
        ),
        RootMcpToolContract(
            id="nlu_authoring.check_phrase",
            title="Check NLU phrase",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Run a side-effect-free NLU phrase probe for Teacher/LLM authoring evidence.",
            input_schema=schema_object(
                properties={
                    "text": {"type": "string"},
                    "target_id": {"type": "string"},
                    "webspace_id": {"type": "string"},
                    "use_rasa": {"type": "boolean"},
                    "use_neuro_lite": {"type": "boolean"},
                    "use_neural": {"type": "boolean"},
                    "collect_all": {"type": "boolean"},
                    "emit_trace": {"type": "boolean"},
                    "request_locale": {"type": "string"},
                    "preferred_locales": {"type": "array", "items": {"type": "string"}},
                },
                required=["text"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            side_effects="trace_optional",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "nlu_authoring_check_phrase",
            },
        ),
        RootMcpToolContract(
            id="nlu_authoring.get_trace",
            title="Get NLU trace",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return read-only NLU trace and Teacher evidence for a request or candidate.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "webspace_id": {"type": "string"},
                    "request_id": {"type": "string"},
                    "candidate_id": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "nlu_authoring_get_trace",
            },
        ),
        RootMcpToolContract(
            id="nlu_authoring.get_dialog_context",
            title="Get NLU dialog context",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return read-only Teacher request/candidate thread context for correction-aware authoring.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "webspace_id": {"type": "string"},
                    "request_id": {"type": "string"},
                    "candidate_id": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "nlu_authoring_get_dialog_context",
            },
        ),
        RootMcpToolContract(
            id="nlu_authoring.get_recent_failures",
            title="Get recent NLU failures",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return recent not-obtained/Teacher failure rows with teachable/provider-state classification.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "webspace_id": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "nlu_authoring_get_recent_failures",
            },
        ),
        RootMcpToolContract(
            id="desktop.registry.lookup",
            title="Lookup desktop registry",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return desktop lookup tables for app, modal, scenario, webspace, skill, and node references.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "webspace_id": {"type": "string"},
                    "include_live": {"type": "boolean"},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "desktop_registry_lookup",
            },
        ),
        RootMcpToolContract(
            id="skill.describe_nlu",
            title="Describe skill NLU",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return read-only NLU intents, regex rules, event surface, and policy for a skill.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "skill_id": {"type": "string"},
                },
                required=["skill_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "skill_describe_nlu",
            },
        ),
        RootMcpToolContract(
            id="scenario.describe_nlu",
            title="Describe scenario NLU",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return read-only NLU intents and regex rules for a scenario.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "scenario_id": {"type": "string"},
                },
                required=["scenario_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "scenario_describe_nlu",
            },
        ),
        RootMcpToolContract(
            id="sdk.describe_surface",
            title="Describe SDK surface",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return descriptive SDK/function-call boundaries for NLU Teacher planning.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "level": {"type": "string", "enum": ["mini", "std", "rich"]},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "sdk_describe_surface",
            },
        ),
        RootMcpToolContract(
            id="nlu_authoring.list_templates",
            title="List NLU templates",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return read-only example, regex, and route templates with stable fingerprints.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "webspace_id": {"type": "string"},
                    "owner_type": {
                        "type": "string",
                        "enum": ["skill", "scenario", "system_action"],
                    },
                    "owner_id": {"type": "string"},
                    "include_system_actions": {"type": "boolean"},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "nlu_authoring_list_templates",
            },
        ),
        RootMcpToolContract(
            id="nlu_authoring.list_training_targets",
            title="List NLU training targets",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Return writable/read-only NLU target surfaces for Teacher candidate placement.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "webspace_id": {"type": "string"},
                    "include_system_actions": {"type": "boolean"},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "nlu_authoring_list_training_targets",
            },
        ),
        RootMcpToolContract(
            id="nlu_authoring.preview_template_patch",
            title="Preview NLU template patch",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Dry-run a Teacher training/template patch and return validation gates without mutating artifacts.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "webspace_id": {"type": "string"},
                    "operation": {
                        "type": "string",
                        "enum": ["add_regex_rule", "save_example"],
                    },
                    "target": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string"},
                            "id": {"type": "string"},
                        },
                        "additionalProperties": True,
                    },
                    "intent": {"type": "string"},
                    "text": {"type": "string"},
                    "pattern": {"type": "string"},
                    "slots": {"type": "object", "additionalProperties": True},
                    "base_fingerprint": {"type": "string"},
                },
                required=["operation", "target", "intent"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "nlu_authoring_preview_template_patch",
            },
        ),
        RootMcpToolContract(
            id="desktop.preview_action",
            title="Preview desktop action",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Dry-run a desktop/system action and return validation gates without dispatching UI events.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "webspace_id": {"type": "string"},
                    "action_id": {"type": "string"},
                    "intent": {"type": "string"},
                    "host_action": {"type": "string"},
                    "params": {"type": "object", "additionalProperties": True},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.read.descriptors",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "desktop_preview_action",
            },
        ),
        RootMcpToolContract(
            id="nlu_authoring.add_device_alias",
            title="Add device alias",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Apply a governed alias add for a browser/member device through the authoritative access-link source.",
            input_schema=schema_object(
                properties={
                    "device_ref": {"type": "string"},
                    "alias": {"type": "string"},
                    "locale": {"type": "string"},
                    "actor": {"type": "string"},
                    "request_id": {"type": "string"},
                    "base_fingerprint": {"type": "string"},
                },
                required=["device_ref", "alias"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.write.named_entities",
            side_effects="write",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "nlu_authoring_add_device_alias",
            },
        ),
        RootMcpToolContract(
            id="nlu_authoring.remove_device_alias",
            title="Remove device alias",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Apply a governed alias removal for a browser/member device through the authoritative access-link source.",
            input_schema=schema_object(
                properties={
                    "device_ref": {"type": "string"},
                    "alias": {"type": "string"},
                    "locale": {"type": "string"},
                    "actor": {"type": "string"},
                    "request_id": {"type": "string"},
                    "base_fingerprint": {"type": "string"},
                },
                required=["device_ref", "alias"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.write.named_entities",
            side_effects="write",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "nlu_authoring_remove_device_alias",
            },
        ),
        RootMcpToolContract(
            id="nlu_authoring.deprecate_device_alias",
            title="Deprecate device alias",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Apply a governed alias deprecation for a browser/member device through the authoritative access-link source.",
            input_schema=schema_object(
                properties={
                    "device_ref": {"type": "string"},
                    "alias": {"type": "string"},
                    "locale": {"type": "string"},
                    "actor": {"type": "string"},
                    "request_id": {"type": "string"},
                    "base_fingerprint": {"type": "string"},
                },
                required=["device_ref", "alias"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="development.write.named_entities",
            side_effects="write",
            metadata={
                "published_by": "plane:nlu_authoring",
                "handler": "nlu_authoring_deprecate_device_alias",
            },
        ),
        RootMcpToolContract(
            id="hub.get_status",
            title="Get hub status",
            surface=RootMcpSurface.OPERATIONS,
            summary="Return the current managed-target descriptor and latest reported control state.",
            input_schema=schema_object(
                properties={"target_id": {"type": "string"}}, required=["target_id"]
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.get_status",
            metadata={
                "published_by": "root",
                "handler": "hub_get_status",
                "environment_scope": "test-first",
            },
        ),
        RootMcpToolContract(
            id="hub.get_runtime_summary",
            title="Get hub runtime summary",
            surface=RootMcpSurface.OPERATIONS,
            summary="Return the latest reported runtime and transport summary for a managed target.",
            input_schema=schema_object(
                properties={"target_id": {"type": "string"}}, required=["target_id"]
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.get_runtime_summary",
            metadata={
                "published_by": "root",
                "handler": "hub_get_runtime_summary",
                "environment_scope": "test-first",
            },
        ),
        RootMcpToolContract(
            id="hub.get_operational_surface",
            title="Get target operational surface",
            surface=RootMcpSurface.OPERATIONS,
            summary="Inspect the published infra_access_skill surface, including web UI, observability, and token-management state.",
            input_schema=schema_object(
                properties={"target_id": {"type": "string"}}, required=["target_id"]
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.get_operational_surface",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_get_operational_surface",
                "environment_scope": "test-first",
            },
        ),
        RootMcpToolContract(
            id="hub.get_activity_log",
            title="Get target activity log",
            surface=RootMcpSurface.OPERATIONS,
            summary="Return the audit-derived recent activity view for infra_access_skill observability. This is not the full typed subnet timeline.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1},
                    "errors_only": {"type": "boolean"},
                },
                required=["target_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.get_activity_log",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_get_activity_log",
                "environment_scope": "test-first",
            },
        ),
        RootMcpToolContract(
            id="hub.get_capability_usage_summary",
            title="Get target capability usage summary",
            surface=RootMcpSurface.OPERATIONS,
            summary="Return aggregated capability-usage counts for a managed target using Root MCP audit history.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1},
                },
                required=["target_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.get_capability_usage_summary",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_get_capability_usage_summary",
                "environment_scope": "test-first",
            },
        ),
        RootMcpToolContract(
            id="hub.get_logs",
            title="Get hub logs",
            surface=RootMcpSurface.OPERATIONS,
            summary="Return a bounded tail of local pilot hub logs through the infra_access_skill local adapter.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "tail": {"type": "integer", "minimum": 1},
                },
                required=["target_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.get_logs",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_get_logs",
                "environment_scope": "test-first",
                "required_execution_mode": "local_process",
            },
        ),
        RootMcpToolContract(
            id="hub.run_healthchecks",
            title="Run hub healthchecks",
            surface=RootMcpSurface.OPERATIONS,
            summary="Run bounded local pilot healthchecks through the infra_access_skill local adapter.",
            input_schema=schema_object(
                properties={"target_id": {"type": "string"}}, required=["target_id"]
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.run_healthchecks",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_run_healthchecks",
                "environment_scope": "test-first",
                "required_execution_mode": "local_process",
            },
        ),
        RootMcpToolContract(
            id="hub.restart_service",
            title="Restart test-hub service",
            surface=RootMcpSurface.OPERATIONS,
            summary="Restart an allowlisted local pilot service through the infra_access_skill local adapter.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "service": {"type": "string"},
                },
                required=["target_id", "service"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.restart_service",
            side_effects="write",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_restart_service",
                "environment_scope": "test-only",
                "required_execution_mode": "local_process",
            },
        ),
        RootMcpToolContract(
            id="hub.run_allowed_tests",
            title="Run allowed tests on test hub",
            surface=RootMcpSurface.OPERATIONS,
            summary="Run allowlisted local pilot tests through the infra_access_skill local adapter.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "tests": {"type": "array", "items": {"type": "string"}},
                },
                required=["target_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.run_allowed_tests",
            side_effects="write",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_run_allowed_tests",
                "environment_scope": "test-only",
                "required_execution_mode": "local_process",
            },
        ),
        RootMcpToolContract(
            id="hub.get_test_results",
            title="Get test results",
            surface=RootMcpSurface.OPERATIONS,
            summary="Return the latest stored local pilot test results for a managed target.",
            input_schema=schema_object(
                properties={"target_id": {"type": "string"}}, required=["target_id"]
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.get_test_results",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_get_test_results",
                "environment_scope": "test-first",
                "required_execution_mode": "local_process",
            },
        ),
        RootMcpToolContract(
            id="hub.deploy_ref",
            title="Deploy ref to test hub",
            surface=RootMcpSurface.OPERATIONS,
            summary="Apply a bounded local-pilot deployment ref through the infra_access_skill local adapter without direct shell or git mutation.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "ref": {"type": "string"},
                    "note": {"type": "string"},
                },
                required=["target_id", "ref"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.deploy_ref",
            side_effects="write",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_deploy_ref",
                "environment_scope": "test-only",
                "required_execution_mode": "local_process",
            },
        ),
        RootMcpToolContract(
            id="hub.rollback_last_test_deploy",
            title="Rollback last test deploy",
            surface=RootMcpSurface.OPERATIONS,
            summary="Rollback the latest bounded local-pilot deployment ref through the infra_access_skill local adapter.",
            input_schema=schema_object(
                properties={"target_id": {"type": "string"}}, required=["target_id"]
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.rollback_last_test_deploy",
            side_effects="write",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_rollback_last_test_deploy",
                "environment_scope": "test-only",
                "required_execution_mode": "local_process",
            },
        ),
        RootMcpToolContract(
            id="operations.list_contracts",
            title="List operational contracts",
            surface=RootMcpSurface.OPERATIONS,
            summary="Return the current operational contract catalog for managed targets and root-routed pilot operations.",
            input_schema=schema_object(properties={"target_id": _discovery_target_input()}),
            output_schema=root_mcp_response_schema(schema_object(properties={
                "contracts": {"type": "array", "items": _mcp_tool_contract_schema()},
                "managed_targets": {"type": "object"},
                "discovery_scope": _mcp_discovery_scope_schema(),
                "page": _mcp_discovery_page_schema("contracts"),
            }, required=["contracts", "managed_targets"])),
            required_capability="operations.read.contracts",
            metadata={"published_by": "root", "handler": "list_operational_contracts"},
        ),
        RootMcpToolContract(
            id="operations.list_managed_targets",
            title="List managed targets",
            surface=RootMcpSurface.OPERATIONS,
            summary="Return root-visible managed targets and their published operational surface descriptors.",
            input_schema=schema_object(properties={"environment": {"type": "string"}}),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="operations.read.targets",
            metadata={"published_by": "root", "handler": "list_managed_targets"},
        ),
        RootMcpToolContract(
            id="operations.get_managed_target",
            title="Get managed target",
            surface=RootMcpSurface.OPERATIONS,
            summary="Return a single managed-target descriptor by target id.",
            input_schema=schema_object(
                properties={"target_id": {"type": "string"}},
                required=["target_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="operations.read.targets",
            metadata={"published_by": "root", "handler": "get_managed_target"},
        ),
        RootMcpToolContract(
            id="operations.create_360log_snapshot",
            title="Create 360log snapshot",
            surface=RootMcpSurface.OPERATIONS,
            summary="Persist a bounded 360log flight-recorder snapshot and return a snapshot id for later analysis.",
            input_schema=schema_object(
                properties={
                    "reason": {"type": "string"},
                    "scope": {"type": "string", "enum": ["auto", "local", "subnet"]},
                    "subnet_id": {"type": "string"},
                    "webspace_id": {"type": "string"},
                    "lines": {"type": "integer", "minimum": 1, "maximum": 2000},
                    "files": {"type": "integer", "minimum": 1, "maximum": 50},
                    "timeout": {"type": "number", "minimum": 0.2, "maximum": 15.0},
                },
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="audit.read",
            metadata={"published_by": "root", "handler": "create_360log_snapshot"},
        ),
        RootMcpToolContract(
            id="operations.list_360log_snapshots",
            title="List 360log snapshots",
            surface=RootMcpSurface.OPERATIONS,
            summary="List persisted 360log flight-recorder snapshots.",
            input_schema=schema_object(
                properties={"limit": {"type": "integer", "minimum": 1, "maximum": 100}}
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="audit.read",
            metadata={"published_by": "root", "handler": "list_360log_snapshots"},
        ),
        RootMcpToolContract(
            id="operations.get_360log_snapshot",
            title="Get 360log snapshot",
            surface=RootMcpSurface.OPERATIONS,
            summary="Return a persisted 360log snapshot by id, optionally with bounded timeline/source payload.",
            input_schema=schema_object(
                properties={
                    "snapshot_id": {"type": "string"},
                    "include_timeline": {"type": "boolean"},
                    "timeline_limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 2000,
                    },
                    "include_sources": {"type": "boolean"},
                },
                required=["snapshot_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="audit.read",
            metadata={"published_by": "root", "handler": "get_360log_snapshot"},
        ),
        RootMcpToolContract(
            id="hub.issue_access_token",
            title="Issue managed-target access token",
            surface=RootMcpSurface.OPERATIONS,
            summary="Issue a bounded target-scoped access token through the target's published infra_access_skill token-management route.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "audience": {"type": "string"},
                    "ttl_seconds": {"type": "integer", "minimum": 60},
                    "capabilities": {"type": "array", "items": {"type": "string"}},
                    "note": {"type": "string"},
                },
                required=["target_id", "audience"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.issue_access_token",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_issue_access_token",
                "environment_scope": "test-first",
                "token_management_route": "root_mcp",
            },
        ),
        RootMcpToolContract(
            id="hub.list_access_tokens",
            title="List managed-target access tokens",
            surface=RootMcpSurface.OPERATIONS,
            summary="List bounded target-scoped access tokens for web-client and MCP-client management.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1},
                    "status": {"type": "string"},
                    "active_only": {"type": "boolean"},
                },
                required=["target_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.list_access_tokens",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_list_access_tokens",
                "environment_scope": "test-first",
                "token_management_route": "root_mcp",
            },
        ),
        RootMcpToolContract(
            id="hub.revoke_access_token",
            title="Revoke managed-target access token",
            surface=RootMcpSurface.OPERATIONS,
            summary="Revoke a bounded target-scoped access token through the target's published infra_access_skill token-management route.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "token_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                required=["target_id", "token_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.revoke_access_token",
            side_effects="write",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_revoke_access_token",
                "environment_scope": "test-only",
                "token_management_route": "root_mcp",
            },
        ),
        RootMcpToolContract(
            id="hub.issue_mcp_session",
            title="Issue target MCP session lease",
            surface=RootMcpSurface.OPERATIONS,
            summary="Issue a target-scoped MCP session lease for external MCP clients such as Codex and VS Code integrations.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "audience": {"type": "string"},
                    "ttl_seconds": {"type": "integer", "minimum": 60},
                    "capability_profile": {"type": "string"},
                    "capabilities": {"type": "array", "items": {"type": "string"}},
                    "note": {"type": "string"},
                },
                required=["target_id", "audience"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.issue_mcp_session",
            side_effects="write",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_issue_mcp_session",
                "environment_scope": "test-first",
                "token_management_route": "root_mcp",
            },
        ),
        RootMcpToolContract(
            id="hub.list_mcp_sessions",
            title="List target MCP session leases",
            surface=RootMcpSurface.OPERATIONS,
            summary="List target-scoped MCP session leases with last-used and usage-count metadata for operator workflows.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1},
                    "status": {"type": "string"},
                    "active_only": {"type": "boolean"},
                    "capability_profile": {"type": "string"},
                },
                required=["target_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.list_mcp_sessions",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_list_mcp_sessions",
                "environment_scope": "test-first",
                "token_management_route": "root_mcp",
            },
        ),
        RootMcpToolContract(
            id="hub.revoke_mcp_session",
            title="Revoke target MCP session lease",
            surface=RootMcpSurface.OPERATIONS,
            summary="Revoke a target-scoped MCP session lease through the target's published infra_access_skill session-management route.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "session_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                required=["target_id", "session_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.revoke_mcp_session",
            side_effects="write",
            metadata={
                "published_by": "skill:infra_access_skill",
                "handler": "hub_revoke_mcp_session",
                "environment_scope": "test-only",
                "token_management_route": "root_mcp",
            },
        ),
        RootMcpToolContract(
            id="hub.memory.get_status",
            title="Get profiler status",
            surface=RootMcpSurface.OPERATIONS,
            summary="Return root-published profiler status and latest session summary for a managed target.",
            input_schema=schema_object(
                properties={"target_id": {"type": "string"}}, required=["target_id"]
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.memory.get_status",
            metadata={
                "published_by": "plane:profile_ops",
                "handler": "hub_memory_get_status",
                "environment_scope": "test-first",
            },
        ),
        RootMcpToolContract(
            id="hub.memory.list_sessions",
            title="List profiler sessions",
            surface=RootMcpSurface.OPERATIONS,
            summary="List root-published profiler sessions for a managed target.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "state": {"type": "string"},
                    "suspected_only": {"type": "boolean"},
                },
                required=["target_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.memory.list_sessions",
            metadata={
                "published_by": "plane:profile_ops",
                "handler": "hub_memory_list_sessions",
                "environment_scope": "test-first",
            },
        ),
        RootMcpToolContract(
            id="hub.memory.get_session",
            title="Get profiler session",
            surface=RootMcpSurface.OPERATIONS,
            summary="Return one root-published profiler session for a managed target.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "session_id": {"type": "string"},
                },
                required=["target_id", "session_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.memory.get_session",
            metadata={
                "published_by": "plane:profile_ops",
                "handler": "hub_memory_get_session",
                "environment_scope": "test-first",
            },
        ),
        RootMcpToolContract(
            id="hub.memory.list_incidents",
            title="List profiler incidents",
            surface=RootMcpSurface.OPERATIONS,
            summary="List suspected profiler incidents for a managed target.",
            input_schema=schema_object(
                properties={"target_id": {"type": "string"}}, required=["target_id"]
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.memory.list_incidents",
            metadata={
                "published_by": "plane:profile_ops",
                "handler": "hub_memory_list_incidents",
                "environment_scope": "test-first",
            },
        ),
        RootMcpToolContract(
            id="hub.memory.list_artifacts",
            title="List profiler artifacts",
            surface=RootMcpSurface.OPERATIONS,
            summary="List root-published profiler artifacts for a profiler session.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "session_id": {"type": "string"},
                },
                required=["target_id", "session_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.memory.list_artifacts",
            metadata={
                "published_by": "plane:profile_ops",
                "handler": "hub_memory_list_artifacts",
                "environment_scope": "test-first",
            },
        ),
        RootMcpToolContract(
            id="hub.memory.get_artifact",
            title="Get profiler artifact",
            surface=RootMcpSurface.OPERATIONS,
            summary="Read one root-published profiler artifact for a profiler session.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "session_id": {"type": "string"},
                    "artifact_id": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 0},
                    "max_bytes": {"type": "integer", "minimum": 1},
                },
                required=["target_id", "session_id", "artifact_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.memory.get_artifact",
            metadata={
                "published_by": "plane:profile_ops",
                "handler": "hub_memory_get_artifact",
                "environment_scope": "test-first",
            },
        ),
        RootMcpToolContract(
            id="hub.memory.start_profile",
            title="Start profiler session",
            surface=RootMcpSurface.OPERATIONS,
            summary="Request a new supervisor-owned profiler session for a managed target.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "profile_mode": {"type": "string"},
                    "reason": {"type": "string"},
                    "trigger_source": {"type": "string"},
                },
                required=["target_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.memory.start_profile",
            side_effects="write",
            metadata={
                "published_by": "plane:profile_ops",
                "handler": "hub_memory_start_profile",
                "environment_scope": "test-only",
                "required_execution_mode": "local_process",
            },
        ),
        RootMcpToolContract(
            id="hub.memory.stop_profile",
            title="Stop profiler session",
            surface=RootMcpSurface.OPERATIONS,
            summary="Request supervisor to stop a profiler session for a managed target.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "session_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                required=["target_id", "session_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.memory.stop_profile",
            side_effects="write",
            metadata={
                "published_by": "plane:profile_ops",
                "handler": "hub_memory_stop_profile",
                "environment_scope": "test-only",
                "required_execution_mode": "local_process",
            },
        ),
        RootMcpToolContract(
            id="hub.memory.retry_profile",
            title="Retry profiler session",
            surface=RootMcpSurface.OPERATIONS,
            summary="Request supervisor to retry a profiler session for a managed target.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "session_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                required=["target_id", "session_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.memory.retry_profile",
            side_effects="write",
            metadata={
                "published_by": "plane:profile_ops",
                "handler": "hub_memory_retry_profile",
                "environment_scope": "test-only",
                "required_execution_mode": "local_process",
            },
        ),
        RootMcpToolContract(
            id="hub.memory.publish_profile",
            title="Publish profiler session",
            surface=RootMcpSurface.OPERATIONS,
            summary="Request supervisor to publish a profiler session to root for a managed target.",
            input_schema=schema_object(
                properties={
                    "target_id": {"type": "string"},
                    "session_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                required=["target_id", "session_id"],
            ),
            output_schema=deepcopy(ROOT_MCP_RESPONSE_SCHEMA),
            required_capability="hub.memory.publish_profile",
            side_effects="write",
            metadata={
                "published_by": "plane:profile_ops",
                "handler": "hub_memory_publish_profile",
                "environment_scope": "test-only",
                "required_execution_mode": "local_process",
            },
        ),
    ]


def _bounded_collection_contract(contract: RootMcpToolContract) -> RootMcpToolContract:
    operation = contract.id.rsplit(".", 1)[-1].lower()
    if not operation.startswith(("list", "search", "query")):
        return contract
    schema = contract.input_schema if isinstance(contract.input_schema, dict) else {}
    properties = schema.setdefault("properties", {})
    if not isinstance(properties, dict):
        properties = {}
        schema["properties"] = properties
    existing_limit = properties.get("limit")
    had_bounded_limit = isinstance(existing_limit, dict) and isinstance(
        existing_limit.get("maximum"), int
    )
    had_pagination = any(
        name in properties for name in ("cursor", "page_token", "pagination_token", "offset")
    )
    requires_projection = not had_bounded_limit or not had_pagination
    limit_schema = properties.setdefault(
        "limit",
        {
            "type": "integer",
            "minimum": 1,
            "maximum": _COLLECTION_PAGE_MAX,
            "default": _COLLECTION_PAGE_LIMIT,
        },
    )
    if isinstance(limit_schema, dict):
        limit_schema.setdefault("minimum", 1)
        limit_schema["maximum"] = min(
            int(limit_schema.get("maximum") or _COLLECTION_PAGE_MAX),
            _COLLECTION_PAGE_MAX,
        )
        limit_schema.setdefault("default", min(_COLLECTION_PAGE_LIMIT, limit_schema["maximum"]))
    if not any(name in properties for name in ("cursor", "page_token", "pagination_token", "offset")):
        properties["cursor"] = {
            "type": "string",
            "description": "Opaque cursor returned by the previous bounded page.",
        }
    contract.input_schema = schema
    contract.metadata = {
        **dict(contract.metadata or {}),
        "boundedness": "bounded_page",
        "pagination": "opaque_cursor",
        "central_pagination": requires_projection,
    }
    return contract


def list_tool_contracts(
    *, surface: str | None = None, plane_id: str | None = None
) -> list[RootMcpToolContract]:
    items = [
        *_implemented_tool_contracts(),
        *application_tool_contracts(),
        *subnet_node_tool_contracts(),
        *companion_tool_contracts(),
        *users_access_tool_contracts(),
        *public_site_tool_contracts(),
        *site_studio_entitlement_tool_contracts(),
        *_placeholder_operational_contracts(),
    ]
    items = [_bounded_collection_contract(item) for item in items]
    if surface:
        token = str(surface or "").strip().lower()
        items = [item for item in items if item.surface.value == token]
    if plane_id:
        token = str(plane_id or "").strip().lower()
        items = [item for item in items if _contract_plane_id(item) == token]
    return items


_TARGET_DISCOVERY_CONTRACTS = frozenset({
    "development.describe_foundation", "development.list_contracts",
    "development.list_planes", "development.get_plane", "development.get_descriptor_set",
    "operations.list_contracts",
})


def _selected_discovery_target(requested: str | None, scope: Mapping[str, Any],
                               auth_context: Mapping[str, Any] | None = None) -> str | None:
    if requested is not None and (not isinstance(requested, str) or not requested.strip() or len(requested) > 200):
        raise RootMcpToolError("invalid_discovery_target", "An exact managed target id is required.")
    target = _text_or_none(requested)
    fixed = _text_or_none(scope.get("target_id"))
    if fixed and target and target != fixed:
        raise RootMcpToolError("target_forbidden", "Requested discovery target is outside the current task scope.")
    if target or fixed:
        return target or fixed
    # A Builder task's allowed targets constrain future tool arguments. The
    # task may be preparing a not-yet-registered node and still needs
    # target-independent authoring descriptors. It has not selected a
    # current target solely by possessing this task lease.
    if (auth_context or {}).get("method") == "skill_factory_task_lease":
        return None
    allowed = _normalize_target_ids((auth_context or {}).get("allowed_target_ids") or [])
    # A single authenticated target scope is exact. A multi-target task is
    # not silently assigned its first target or an inferred subnet hub.
    return allowed[0] if len(allowed) == 1 else None


def discovery_scope_profile(target_id: str | None, scope: Mapping[str, Any] | None = None,
                            auth_context: Mapping[str, Any] | None = None) -> dict[str, Any]:
    selected = _selected_discovery_target(target_id, scope or {}, auth_context)
    return ({"mode": "current_target", "target_id": selected,
             "target_independent": "capability_only", "execution_authority": False} if selected else {})


def _target_addressed_contract(contract: RootMcpToolContract) -> bool:
    properties = contract.input_schema.get("properties")
    return (contract.id not in _TARGET_DISCOVERY_CONTRACTS and isinstance(properties, Mapping)
            and "target_id" in properties)


def _target_policy_facts(target) -> tuple:
    # Exactly the target fields used by the existing target policy. Changes
    # to a report timestamp or display title alone do not alter this view.
    return (target.target_id, target.environment, target.subnet_id, target.zone,
            json.dumps(target.operational_surface or {}, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":"), default=str),
            bool((target.meta or {}).get("report_verified")))


def visible_tool_contracts(
    *,
    actor: str,
    auth_method: str,
    auth_context: Mapping[str, Any] | None,
    scope: Mapping[str, Any] | None = None,
    surface: str | None = None,
    plane_id: str | None = None,
    target_id: str | None = None,
) -> list[RootMcpToolContract]:
    """Return contract metadata the current Root MCP principal can address.

    This is descriptive visibility, not admission. ``invoke_tool`` still
    re-evaluates the exact contract with its actual arguments on every call.
    Optional exact target selection shares one authorized current owner
    observation for target-addressed contracts; target-independent
    contracts keep their capability-only visibility.
    """
    context = dict(auth_context or {})
    effective_scope = dict(scope or {})
    selected = _selected_discovery_target(target_id, effective_scope, context)
    observed = None
    facts = None
    if selected:
        observed, denied = observe_managed_target_scope(selected, actor=actor,
            auth_context=context, scope=effective_scope)
        if denied is not None or observed is None:
            raise RootMcpToolError(denied.code if denied else "target_not_found",
                                   "Requested discovery target is not available in the current scope.")
        facts = _target_policy_facts(observed)
    visible: list[RootMcpToolContract] = []
    for contract in list_tool_contracts(surface=surface, plane_id=plane_id):
        addressed = bool(selected and _target_addressed_contract(contract))
        decision = evaluate_tool_access(
            contract,
            arguments={"target_id": selected} if addressed else {},
            actor=actor,
            auth_method=auth_method,
            scope=effective_scope,
            auth_context=context,
            **({"observed_target": observed} if addressed else {}),
        )
        if decision.allowed:
            visible.append(contract)
    if selected:
        current, denied = observe_managed_target_scope(selected, actor=actor,
            auth_context=context, scope=effective_scope)
        if denied is not None or current is None or _target_policy_facts(current) != facts:
            raise RootMcpToolError("target_discovery_changed", "Current target scope or surface changed during discovery.")
    return visible


def get_tool_contract(tool_id: str) -> RootMcpToolContract | None:
    token = str(tool_id or "").strip()
    if not token:
        return None
    for item in list_tool_contracts():
        if item.id == token:
            return item
    return None


def foundation_snapshot(*, discovery_context: Mapping[str, Any] | None = None,
                        target_id: str | None = None) -> dict[str, Any]:
    if discovery_context is None:
        if target_id is not None:
            raise RootMcpToolError("discovery_context_required", "Target discovery requires current caller context.")
        return _foundation_summary()
    arguments = {"_mcp_context": discovery_context, "target_id": target_id}
    contracts = _visible_contracts_for_discovery(arguments)
    catalog = _project_visible_plane_catalog(contracts)
    result = _foundation_summary(visible_contracts=contracts, visible_planes=catalog["planes"])
    # Other foundation registry summaries remain the existing separately
    # admitted descriptive profile; this projection is not a new grant.
    profile = _discovery_profile_for_arguments(arguments)
    result["discovery_visibility"] = profile or {"mode": "capability_only", "execution_authority": False}
    return result


def list_descriptor_registry() -> list[dict[str, Any]]:
    return project_abi_overviews(list_descriptor_sets())


def get_descriptor(
    descriptor_id: str,
    *,
    level: str = "std",
    query: str | None = None,
    limit: int = 24,
    cursor: str | None = None,
    roots: list[str] | None = None,
    depth: int = 1,
    if_none_match: str | None = None,
    since_digest: str | None = None,
    purpose: str = "authoring",
    consumer: str | None = None,
    discovery_context: Mapping[str, Any] | None = None,
    target_id: str | None = None,
) -> dict[str, Any]:
    if discovery_context is not None and str(descriptor_id or "").strip().lower() == "mcp_plane_registry":
        if cursor:
            raise RootMcpToolError("descriptor_current_scope_cursor_unsupported",
                                   "The current plane view has no retained cursor.")
        payload = _visible_plane_catalog({"_mcp_context": discovery_context, "target_id": target_id})
        return scoped_plane_registry_descriptor(payload, level=level,
                                                if_none_match=if_none_match, since_digest=since_digest)
    if target_id is not None:
        raise RootMcpToolError("descriptor_target_profile_unsupported",
                               "Exact target discovery is supported for the plane registry descriptor.")
    return get_descriptor_set(
        descriptor_id,
        level=level,
        query=query,
        limit=limit,
        cursor=cursor,
        roots=roots,
        depth=depth,
        if_none_match=if_none_match,
        since_digest=since_digest,
        purpose=purpose,
        consumer=consumer,
    )


def search_descriptors(
    query: str,
    *,
    descriptor_ids: list[str] | tuple[str, ...] | None = None,
    kinds: list[str] | tuple[str, ...] | None = None,
    limit: int = 12,
    cursor: str | None = None,
) -> dict[str, Any]:
    return search_descriptor_registry(
        query,
        descriptor_ids=descriptor_ids,
        kinds=kinds,
        limit=limit,
        cursor=cursor,
    )


def get_descriptor_item(
    descriptor_id: str,
    item_id: str,
    *,
    level: str = "std",
    purpose: str = "authoring",
    consumer: str | None = None,
    expected_source_digest: str | None = None,
) -> dict[str, Any]:
    return get_registry_descriptor_item(
        descriptor_id,
        item_id,
        level=level,
        purpose=purpose,
        consumer=consumer,
        expected_source_digest=expected_source_digest,
    )


def list_managed_targets(
    *,
    environment: str | None = None,
    subnet_id: str | None = None,
    zone: str | None = None,
) -> list[dict[str, Any]]:
    return [
        item.to_dict()
        for item in list_target_descriptors(
            environment=environment, subnet_id=subnet_id, zone=zone
        )
    ]


def get_managed_target(target_id: str) -> dict[str, Any] | None:
    item = get_target_descriptor(target_id)
    return item.to_dict() if item is not None else None


def recent_audit_events(
    *,
    limit: int = 50,
    tool_id: str | None = None,
    trace_id: str | None = None,
    actor: str | None = None,
    target_id: str | None = None,
    subnet_id: str | None = None,
) -> list[dict]:
    return list_audit_events(
        limit=limit,
        tool_id=tool_id,
        trace_id=trace_id,
        actor=actor,
        target_id=target_id,
        subnet_id=subnet_id,
    )


def get_target_operational_timeline(
    *,
    target_id: str,
    limit: int = 100,
    include_control_reports: bool = True,
    include_profile_ops: bool = True,
) -> dict[str, Any]:
    return target_operational_timeline(
        target_id=target_id,
        limit=limit,
        include_control_reports=include_control_reports,
        include_profile_ops=include_profile_ops,
    )


def _handle_describe_foundation(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    context = _discovery_context(arguments)
    return foundation_snapshot(discovery_context=context or None, target_id=arguments.get("target_id"))


def _discovery_context(arguments: Mapping[str, Any]) -> dict[str, Any]:
    raw = arguments.get("_mcp_context")
    return dict(raw) if isinstance(raw, Mapping) else {}


def _visible_contracts_for_discovery(
    arguments: Mapping[str, Any], *, surface: str | None = None, plane_id: str | None = None,
) -> list[RootMcpToolContract]:
    context = _discovery_context(arguments)
    auth_context = context.get("auth_context")
    scope = context.get("scope")
    return visible_tool_contracts(
        actor=str(context.get("actor") or ""),
        auth_method=str(context.get("auth_method") or ""),
        auth_context=auth_context if isinstance(auth_context, Mapping) else {},
        scope=scope if isinstance(scope, Mapping) else {},
        surface=surface,
        plane_id=plane_id,
        target_id=arguments.get("target_id"),
    )


def _discovery_profile_for_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    context = _discovery_context(arguments)
    scope, auth_context = context.get("scope"), context.get("auth_context")
    return discovery_scope_profile(arguments.get("target_id"), scope if isinstance(scope, Mapping) else {},
                                   auth_context if isinstance(auth_context, Mapping) else {})


def _project_visible_plane_catalog(contracts: list[RootMcpToolContract]) -> dict[str, Any]:
    catalog = plane_registry()
    visible_ids: dict[str, set[str]] = {}
    for contract in contracts:
        visible_ids.setdefault(_contract_plane_id(contract), set()).add(contract.id)
    planes = []
    for raw in catalog.get("planes") or []:
        if not isinstance(raw, Mapping):
            continue
        plane = dict(raw)
        plane_id = str(plane.get("plane_id") or "").strip().lower()
        plane_contract_ids = visible_ids.get(plane_id, set())
        if not plane_contract_ids:
            continue
        prefixes = plane.get("tool_prefixes")
        if isinstance(prefixes, list):
            plane["tool_prefixes"] = [
                str(prefix)
                for prefix in prefixes
                if str(prefix).strip()
                and any(contract_id.startswith(str(prefix)) for contract_id in plane_contract_ids)
            ]
        planes.append(plane)
    return {**catalog, "planes": planes}


def _visible_plane_catalog(arguments: Mapping[str, Any]) -> dict[str, Any]:
    catalog = _project_visible_plane_catalog(_visible_contracts_for_discovery(arguments))
    profile = _discovery_profile_for_arguments(arguments)
    return {**catalog, **({"discovery_scope": profile} if profile else {})}


def _handle_list_contracts(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    surface = str(arguments.get("surface") or "").strip().lower() or None
    plane_id = str(arguments.get("plane_id") or "").strip().lower() or None
    # Contracts include full JSON Schemas and are therefore comparatively
    # expensive. Keep the default model-facing page below the MCP output
    # review budget; callers can explicitly page further when required.
    limit = max(1, min(int(arguments.get("limit") or 8), 64))
    offset = max(0, min(int(arguments.get("offset") or 0), 1_000_000))
    contracts = _visible_contracts_for_discovery(
        arguments, surface=surface, plane_id=plane_id
    )
    # A fixed item count cannot enforce a budget as schemas grow. Account for
    # the actual serialized contracts and keep a small reserve for pagination
    # metadata. A single unusually large contract still makes forward progress
    # rather than being silently omitted.
    page: list[dict[str, Any]] = []
    chars = 256
    for item in contracts[offset : offset + limit]:
        entry = item.to_dict()
        entry_chars = len(json.dumps(entry, ensure_ascii=False, separators=(",", ":"), default=str)) + 1
        if page and chars + entry_chars > DEFAULT_REVIEW_CHARS:
            break
        page.append(entry)
        chars += entry_chars
    has_more = offset + len(page) < len(contracts)
    profile = _discovery_profile_for_arguments(arguments)
    return {
        "contracts": page,
        "count": len(page),
        "total_count": len(contracts),
        "limit": limit,
        "offset": offset,
        "has_more": has_more,
        "next_offset": offset + len(page) if has_more else None,
        **({"discovery_scope": profile} if profile else {}),
    }


def _handle_list_planes(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return _visible_plane_catalog(arguments)


def _handle_get_plane(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    plane_id = str(arguments.get("plane_id") or "").strip()
    if not plane_id:
        raise ValueError("plane_id is required")
    catalog = _visible_plane_catalog(arguments)
    plane = next(
        (
            item
            for item in catalog.get("planes", [])
            if str(item.get("plane_id") or "").strip().lower() == plane_id.lower()
        ),
        None,
    )
    if plane is None:
        raise KeyError(plane_id)
    return {"plane": plane, **({"discovery_scope": catalog["discovery_scope"]} if "discovery_scope" in catalog else {})}


def _handle_list_descriptor_sets(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    limit = max(1, min(int(arguments.get("limit") or 8), 64))
    offset = max(0, min(int(arguments.get("offset") or 0), 1_000_000))
    descriptors = list_descriptor_sets()
    page = project_abi_overviews(descriptors[offset : offset + limit])
    has_more = offset + len(page) < len(descriptors)
    return {
        "descriptors": page,
        "count": len(page),
        "total_count": len(descriptors),
        "limit": limit,
        "offset": offset,
        "has_more": has_more,
        "next_offset": offset + len(page) if has_more else None,
        "publication_mode": "root-curated",
    }


def _handle_get_descriptor_set(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    descriptor_id = str(arguments.get("descriptor_id") or "").strip()
    if not descriptor_id:
        raise ValueError("descriptor_id is required")
    level = str(arguments.get("level") or "std").strip().lower() or "std"
    return {
        "descriptor": get_descriptor(
            descriptor_id,
            level=level,
            query=_text_or_none(arguments.get("query")),
            limit=max(1, min(int(arguments.get("limit") or 24), 64)),
            cursor=_text_or_none(arguments.get("cursor")),
            if_none_match=_text_or_none(arguments.get("if_none_match")),
            since_digest=_text_or_none(arguments.get("since_digest")),
            purpose=_text_or_none(arguments.get("purpose")) or "authoring",
            consumer=_text_or_none(arguments.get("consumer")),
            discovery_context=_discovery_context(arguments) or None,
            target_id=arguments.get("target_id"),
        )
    }


def _handle_search_descriptors(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    query = str(arguments.get("query") or "").strip()
    if not query:
        raise ValueError("descriptor search query is required")
    descriptor_ids = [
        str(item).strip()
        for item in arguments.get("descriptor_ids") or []
        if str(item).strip()
    ]
    kinds = [
        str(item).strip() for item in arguments.get("kinds") or [] if str(item).strip()
    ]
    return {
        "search": search_descriptors(
            query,
            descriptor_ids=descriptor_ids,
            kinds=kinds,
            limit=max(1, min(int(arguments.get("limit") or 12), 64)),
            cursor=_text_or_none(arguments.get("cursor")),
        )
    }


def _handle_get_mcp_output_profile(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    event_limit = max(1, min(int(arguments.get("event_limit") or 10_000), 100_000))
    top_n = max(1, min(int(arguments.get("top_n") or 10), 100))
    return {
        "profile": profile_audit_events(list_audit_events(limit=event_limit), top_n=top_n),
        "contract_audit": audit_search_contracts(list_tool_contracts()),
    }


def _handle_get_descriptor_item(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    descriptor_id = str(arguments.get("descriptor_id") or "").strip()
    item_id = str(arguments.get("item_id") or "").strip()
    if not descriptor_id:
        raise ValueError("descriptor_id is required")
    if not item_id:
        raise ValueError("item_id is required")
    return {
        "descriptor_item": get_descriptor_item(
            descriptor_id,
            item_id,
            level=str(arguments.get("level") or "std"),
            purpose=_text_or_none(arguments.get("purpose")) or "authoring",
            consumer=_text_or_none(arguments.get("consumer")),
            expected_source_digest=_text_or_none(arguments.get("expected_source_digest")),
        )
    }


def _handle_system_model_vocabulary(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return get_descriptor_set("system_model_vocabulary")["payload"]


def _handle_skill_manifest_schema(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return {"schema": get_descriptor_set("skill_manifest_schema")["payload"]}


def _handle_scenario_manifest_schema(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return {"schema": get_descriptor_set("scenario_manifest_schema")["payload"]}


def _handle_adaos_dev_descriptor(
    arguments: dict[str, Any], *, descriptor_id: str
) -> dict[str, Any]:
    level = str(arguments.get("level") or "mini").strip().lower() or "mini"
    default_limit = 8 if descriptor_id == "architecture_catalog" else 12 if descriptor_id == "sdk_metadata" else 24
    roots = [
        str(item).strip()
        for item in arguments.get("roots") or []
        if str(item).strip()
    ]
    return {
        "descriptor": get_descriptor(
            descriptor_id,
            level=level,
            query=_text_or_none(arguments.get("query")),
            limit=max(1, min(int(arguments.get("limit") or default_limit), 64)),
            cursor=_text_or_none(arguments.get("cursor")),
            roots=roots,
            depth=max(0, min(int(arguments.get("depth") or 1), 3)),
            if_none_match=_text_or_none(arguments.get("if_none_match")),
            since_digest=_text_or_none(arguments.get("since_digest")),
            purpose=_text_or_none(arguments.get("purpose")) or "authoring",
            consumer=_text_or_none(arguments.get("consumer")),
        )
    }


def _handle_adaos_dev_named_entity_registry(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services import named_entities

    descriptor = get_descriptor("named_entity_registry", level="std")
    payload = named_entities.compact_registry_payload(
        kind=str(arguments.get("kind") or "").strip() or None,
        webspace_id=str(arguments.get("webspace_id") or "").strip() or None,
        limit=max(1, min(int(arguments.get("limit") or 20), 64)),
        offset=max(0, min(int(arguments.get("offset") or 0), 1_000_000)),
        include_conflicts=bool(arguments.get("include_conflicts", False)),
    )
    descriptor["payload"] = payload
    return {"descriptor": descriptor}


def _builder_descriptor_summary(
    descriptor: Mapping[str, Any], *, include_payload: bool = False
) -> dict[str, Any]:
    metadata = (
        descriptor.get("metadata")
        if isinstance(descriptor.get("metadata"), Mapping)
        else {}
    )
    payload = (
        descriptor.get("payload")
        if isinstance(descriptor.get("payload"), Mapping)
        else {}
    )
    summary: dict[str, Any] = {
        "descriptor_id": descriptor.get("descriptor_id"),
        "title": descriptor.get("title"),
        "kind": descriptor.get("kind"),
        "payload_keys": sorted(str(key) for key in payload.keys())
        if isinstance(payload, Mapping)
        else [],
        "metadata": {
            "ttl_seconds": metadata.get("ttl_seconds"),
            "fresh_until": descriptor.get("fresh_until") or metadata.get("fresh_until"),
            "freshness": metadata.get("freshness"),
            "provenance": metadata.get("provenance"),
            "stability": metadata.get("stability"),
        },
    }
    for key in (
        "available",
        "kind",
        "item_count",
        "page_count",
        "descriptor_count",
        "template_count",
    ):
        if key in payload:
            summary[key] = payload.get(key)
    heavy_indexes = {
        "architecture_catalog",
        "sdk_metadata",
        "public_skill_registry_summary",
        "public_scenario_registry_summary",
    }
    if include_payload and str(descriptor.get("descriptor_id") or "") not in heavy_indexes:
        summary["payload"] = payload
    elif str(descriptor.get("descriptor_id") or "") in heavy_indexes:
        summary["detail_included"] = False
        summary["discovery"] = {
            "search": "development.search_descriptors",
            "detail": "development.get_descriptor_item",
        }
    return summary


def _builder_nlu_context_summary(value: Mapping[str, Any]) -> dict[str, Any]:
    """Keep mini Builder context routable without embedding the NLU workspace."""

    summary = {
        key: value.get(key)
        for key in (
            "available",
            "status",
            "plane_id",
            "webspace_id",
            "request_locale",
            "resolved_locale",
            "fingerprint",
        )
        if key in value
    }
    summary.update(
        {
            "detail_included": False,
            "detail_reason": "mini_projection",
            "next_tool": "get_nlu_authoring_context",
        }
    )
    return summary


def _handle_builder_context(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    webspace_id = _text_or_none(arguments.get("webspace_id")) or "desktop"
    level = (_text_or_none(arguments.get("level")) or "mini").lower()
    if level not in {"mini", "std", "rich"}:
        level = "mini"
    include_live = bool(arguments.get("include_live", True))
    include_hints = bool(arguments.get("include_hints", True))
    include_payloads = bool(arguments.get("include_payloads", False))
    request_locale = _text_or_none(arguments.get("request_locale"))
    preferred_locales = _text_list(arguments.get("preferred_locales"))
    root_scope = _mcp_root_scope(arguments)

    descriptor_ids = [
        "architecture_catalog",
        "sdk_metadata",
        "template_catalog",
        "public_skill_registry_summary",
        "public_scenario_registry_summary",
        "skill_manifest_schema",
        "scenario_manifest_schema",
        "builder_task_schema",
        "builder_draft_schema",
        "builder_realize_request_schema",
        "skill_factory_dev_task_assignment_schema",
        "skill_factory_dev_result_schema",
        "skill_factory_status",
        "nlu_teacher_schema",
        "descriptor_build_profile",
    ]
    descriptors: dict[str, Any] = {}
    for descriptor_id in descriptor_ids:
        descriptors[descriptor_id] = _builder_descriptor_summary(
            get_descriptor(descriptor_id, level=level),
            include_payload=include_payloads,
        )

    named_entities = _handle_adaos_dev_named_entity_registry(
        {"webspace_id": webspace_id},
        dry_run=True,
    ).get("descriptor")
    try:
        nlu_context = _handle_nlu_authoring_context(
            {
                "webspace_id": webspace_id,
                "request_locale": request_locale,
                "preferred_locales": preferred_locales,
                "include_live": include_live,
                "include_hints": include_hints,
                "_root_scope": root_scope,
            },
            dry_run=True,
        ).get("context")
        if level == "mini" and isinstance(nlu_context, Mapping):
            nlu_context = _builder_nlu_context_summary(nlu_context)
    except (
        Exception
    ) as exc:  # pragma: no cover - defensive best-effort context enrichment.
        nlu_context = {
            "available": False,
            "status": "unavailable",
            "error": type(exc).__name__,
        }
    target_id = _text_or_none(root_scope.get("target_id"))
    runtime_status: dict[str, Any] = {
        "available": False,
        "target_id": target_id,
        "status": "not_requested" if not target_id else "unavailable",
    }
    if target_id and include_live:
        try:
            runtime_status = {
                "available": True,
                "status": "available",
                "summary": _handle_hub_get_runtime_summary(
                    {"target_id": target_id}, dry_run=True
                ),
            }
        except (
            Exception
        ) as exc:  # pragma: no cover - defensive best-effort context enrichment.
            runtime_status["error"] = type(exc).__name__

    return {
        "builder_context": {
            "context_id": "builder_context.v1",
            "version": 1,
            "mode": "read_only_context",
            "webspace_id": webspace_id,
            "target_id": root_scope.get("target_id"),
            "root_scope": root_scope,
            "descriptor_level": level,
            "descriptors": descriptors,
            "named_entities": _builder_descriptor_summary(
                named_entities if isinstance(named_entities, Mapping) else {},
                include_payload=include_payloads,
            ),
            "nlu_authoring": nlu_context if isinstance(nlu_context, Mapping) else {},
            "runtime_status": runtime_status,
            "redaction_policy": {
                "secrets": "never_include_values",
                "tokens": "never_include_bearer_or_session_tokens",
                "user_text": "include_current_task_text_only_when_explicitly_provided",
                "logs": "include_references_or_bounded_excerpts_only",
                "descriptor_payloads": "omitted_by_default; set include_payloads for trusted local debugging",
            },
            "authoring_boundaries": {
                "side_effects": "none",
                "dispatch": False,
                "training_mutation": False,
                "runtime_mutation": False,
                "dry_run": bool(dry_run),
            },
            "next_tools": [
                "adaos_dev.get_template_catalog",
                "nlu_authoring.check_phrase",
                "nlu_authoring.preview_template_patch",
                "desktop.preview_action",
            ],
        }
    }


def _skill_factory_service():
    from adaos.services.skill_factory import SkillFactoryService

    return SkillFactoryService()


def _handle_skill_factory_get_status(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    include_tasks = bool(arguments.get("include_tasks", True))
    return {
        "skill_factory": _skill_factory_service().snapshot(include_tasks=include_tasks)
    }


def _handle_skill_factory_submit_realize_request(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    payload = dict(
        arguments.get("realize_request")
        if isinstance(arguments.get("realize_request"), Mapping)
        else arguments
    )
    if dry_run:
        return {
            "would_enqueue": True,
            "realize_request": _skill_factory_service().normalize_realize_request(
                payload
            ),
        }
    return _skill_factory_service().submit_realize_request(payload)


def _handle_skill_factory_register_dev_node(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    payload = dict(
        arguments.get("registration")
        if isinstance(arguments.get("registration"), Mapping)
        else arguments
    )
    if dry_run:
        return {"would_register": True, "registration": payload}
    return _skill_factory_service().register_dev_node(payload)


def _handle_skill_factory_heartbeat(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    node_id = _text_or_none(arguments.get("node_id"))
    if not node_id:
        raise ValueError("node_id is required")
    if dry_run:
        return {"would_update": True, "node_id": node_id}
    return _skill_factory_service().heartbeat(node_id, arguments)


def _handle_skill_factory_poll_assignment(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    node_id = _text_or_none(arguments.get("node_id"))
    if not node_id:
        raise ValueError("node_id is required")
    if dry_run:
        return {
            "would_poll": True,
            "node_id": node_id,
            "skill_factory": _skill_factory_service().snapshot(include_tasks=False),
        }
    return _skill_factory_service().poll_assignment(node_id)


def _handle_skill_factory_report_progress(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    task_id = _text_or_none(arguments.get("task_id"))
    if not task_id:
        raise ValueError("task_id is required")
    if dry_run:
        return {
            "would_report_progress": True,
            "task_id": task_id,
            "status": arguments.get("status"),
        }
    return _skill_factory_service().report_progress(task_id, arguments)


def _handle_skill_factory_complete_task(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    payload = dict(
        arguments.get("dev_result")
        if isinstance(arguments.get("dev_result"), Mapping)
        else arguments
    )
    if dry_run:
        return {"would_complete": True, "dev_result": payload}
    return _skill_factory_service().complete_task(payload)


def _handle_skill_factory_fail_task(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    payload = dict(
        arguments.get("failure")
        if isinstance(arguments.get("failure"), Mapping)
        else arguments
    )
    if dry_run:
        return {"would_fail": True, "failure": payload}
    return _skill_factory_service().fail_task(payload)


def _handle_skill_factory_cancel_task(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    task_id = _text_or_none(arguments.get("task_id"))
    if not task_id:
        raise ValueError("task_id is required")
    if dry_run:
        return {"would_cancel": True, "task_id": task_id}
    return _skill_factory_service().cancel_task(
        task_id,
        reason=_text_or_none(arguments.get("reason")),
        actor=_text_or_none(_mcp_context(arguments).get("actor")),
    )


def _handle_skill_factory_set_queue_paused(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    paused = bool(arguments.get("paused"))
    if dry_run:
        return {"would_set_queue_paused": True, "paused": paused}
    return _skill_factory_service().set_queue_paused(
        paused=paused,
        reason=_text_or_none(arguments.get("reason")),
        actor=_text_or_none(_mcp_context(arguments).get("actor")),
    )


def _handle_skill_factory_drain_dev_node(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    node_id = _text_or_none(arguments.get("node_id"))
    if not node_id:
        raise ValueError("node_id is required")
    if dry_run:
        return {"would_drain": True, "node_id": node_id}
    return _skill_factory_service().drain_dev_node(
        node_id,
        reason=_text_or_none(arguments.get("reason")),
        actor=_text_or_none(_mcp_context(arguments).get("actor")),
    )


def _handle_skill_factory_quarantine_dev_node(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    node_id = _text_or_none(arguments.get("node_id"))
    if not node_id:
        raise ValueError("node_id is required")
    if dry_run:
        return {"would_quarantine": True, "node_id": node_id}
    return _skill_factory_service().quarantine_dev_node(
        node_id,
        reason=_text_or_none(arguments.get("reason")),
        actor=_text_or_none(_mcp_context(arguments).get("actor")),
    )


def _handle_skill_factory_revoke_dev_node_credentials(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    node_id = _text_or_none(arguments.get("node_id"))
    if not node_id:
        raise ValueError("node_id is required")
    if dry_run:
        return {"would_revoke": True, "node_id": node_id}
    return _skill_factory_service().revoke_dev_node_credentials(
        node_id,
        reason=_text_or_none(arguments.get("reason")),
        actor=_text_or_none(_mcp_context(arguments).get("actor")),
    )


def _handle_skill_factory_retry_task(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    task_id = _text_or_none(arguments.get("task_id"))
    if not task_id:
        raise ValueError("task_id is required")
    avoid_previous_node = bool(arguments.get("avoid_previous_node", True))
    if dry_run:
        return {
            "would_retry": True,
            "task_id": task_id,
            "avoid_previous_node": avoid_previous_node,
        }
    return _skill_factory_service().retry_task(
        task_id,
        reason=_text_or_none(arguments.get("reason")),
        actor=_text_or_none(_mcp_context(arguments).get("actor")),
        avoid_previous_node=avoid_previous_node,
    )


def _handle_nlu_authoring_context(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services import named_entities
    from adaos.services.nlu.teacher_read_model import get_contextual_action_surface

    webspace_id = _text_or_none(arguments.get("webspace_id")) or "desktop"
    root_scope = _mcp_root_scope(arguments)
    kind = _text_or_none(arguments.get("kind"))
    request_locale = _text_or_none(arguments.get("request_locale"))
    preferred_locales = _text_list(arguments.get("preferred_locales"))
    include_live = bool(arguments.get("include_live", True))
    include_hints = bool(arguments.get("include_hints", True))
    registry = named_entities.compact_registry_payload(
        kind=kind, webspace_id=webspace_id
    )
    action_surface = get_contextual_action_surface(
        webspace_id=webspace_id,
        include_live=include_live,
        include_hints=include_hints,
    )
    return {
        "context": {
            "context_id": "nlu_authoring_context.v1",
            "plane_id": "nlu_authoring",
            "version": 1,
            "webspace_id": webspace_id,
            "target_id": root_scope.get("target_id"),
            "root_scope": root_scope,
            "kind_filter": kind,
            "locale": {
                "request_locale": request_locale,
                "preferred_locales": preferred_locales,
                "effective_locale_order": _locale_order(
                    request_locale=request_locale, preferred_locales=preferred_locales
                ),
            },
            "named_entities": registry,
            "runtime_state": action_surface.get("runtime_state")
            if isinstance(action_surface, Mapping)
            else {},
            "action_surface": {
                "surface_id": action_surface.get("surface_id")
                if isinstance(action_surface, Mapping)
                else None,
                "available_actions": list(
                    action_surface.get("available_actions") or []
                )[:200]
                if isinstance(action_surface.get("available_actions"), list)
                else [],
                "voice_capabilities": list(
                    action_surface.get("voice_capabilities") or []
                )[:200]
                if isinstance(action_surface.get("voice_capabilities"), list)
                else [],
                "voice_affordances": list(
                    action_surface.get("voice_affordances") or []
                )[:200]
                if isinstance(action_surface.get("voice_affordances"), list)
                else [],
                "voice_surface": action_surface.get("voice_surface")
                if isinstance(action_surface.get("voice_surface"), Mapping)
                else {},
                "lookup_summary": list(action_surface.get("lookup_summary") or [])
                if isinstance(action_surface.get("lookup_summary"), list)
                else [],
                "fingerprint": action_surface.get("fingerprint")
                if isinstance(action_surface, Mapping)
                else None,
            },
            "process_state": action_surface.get("process_state")
            if isinstance(action_surface, Mapping)
            else {},
            "developer_hints": list(action_surface.get("developer_hints") or [])[:120]
            if isinstance(action_surface.get("developer_hints"), list)
            else [],
            "canonicalization": {
                "canonical_ref_required": True,
                "dispatch_contract": "Resolve labels and aliases to canonical_ref before action selection; labels are never routing keys.",
                "localized_labels_are_metadata": True,
                "fallback_labels_allowed_for_debug_only": True,
            },
            "authoring_boundaries": {
                "mode": "read_only_context",
                "side_effects": "none",
                "dispatch": "not_available",
                "alias_writes": "not_available",
                "training_mutation": "not_available",
                "rasa_training_mutation": False,
            },
            "trace_hints": {
                "include_fields": [
                    "normalized_text",
                    "resolved_entities",
                    "ambiguities",
                    "request_locale",
                    "preferred_locales",
                    "canonical_ref",
                ],
                "low_confidence_behavior": "preserve current nlp.intent.not_obtained fallback until dry-run evidence is visible",
            },
        }
    }


def _handle_nlu_authoring_check_phrase(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.nlu.probe import probe_phrase

    text = _text_or_none(arguments.get("text"))
    if not text:
        return {"ok": False, "status": "invalid", "error": "text_required"}
    webspace_id = _text_or_none(arguments.get("webspace_id")) or "desktop"
    root_scope = _mcp_root_scope(arguments)
    use_rasa = bool(arguments.get("use_rasa", True))
    use_neuro_lite = bool(arguments.get("use_neuro_lite", False))
    use_neural = bool(arguments.get("use_neural", False))
    collect_all = bool(arguments.get("collect_all", False))
    emit_trace = False if dry_run else bool(arguments.get("emit_trace", False))
    request_locale = _text_or_none(arguments.get("request_locale"))
    preferred_locales = _text_list(arguments.get("preferred_locales"))
    result = _run_async_from_sync(
        probe_phrase(
            text,
            webspace_id=webspace_id,
            use_rasa=use_rasa,
            use_neuro_lite=use_neuro_lite,
            use_neural=use_neural,
            collect_all=collect_all,
            emit_trace=emit_trace,
            request_locale=request_locale,
            preferred_locales=preferred_locales,
        )
    )
    return {
        "target_id": root_scope.get("target_id"),
        "root_scope": root_scope,
        "check": dict(result) if isinstance(result, dict) else result,
        "authoring_boundaries": {
            "dispatch": False,
            "training_mutation": False,
            "side_effects": "trace_only" if emit_trace else "none",
            "dry_run": bool(dry_run),
        },
    }


def _handle_nlu_authoring_trace(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.nlu.teacher_read_model import get_nlu_trace

    webspace_id = _text_or_none(arguments.get("webspace_id")) or "desktop"
    root_scope = _mcp_root_scope(arguments)
    result = get_nlu_trace(
        webspace_id=webspace_id,
        request_id=_text_or_none(arguments.get("request_id")),
        candidate_id=_text_or_none(arguments.get("candidate_id")),
        limit=int(arguments.get("limit") or 80),
    )
    result["target_id"] = root_scope.get("target_id")
    result["root_scope"] = root_scope
    return result


def _handle_nlu_authoring_dialog_context(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.nlu.teacher_read_model import get_nlu_dialog_context

    webspace_id = _text_or_none(arguments.get("webspace_id")) or "desktop"
    root_scope = _mcp_root_scope(arguments)
    result = get_nlu_dialog_context(
        webspace_id=webspace_id,
        request_id=_text_or_none(arguments.get("request_id")),
        candidate_id=_text_or_none(arguments.get("candidate_id")),
        limit=int(arguments.get("limit") or 25),
    )
    result["target_id"] = root_scope.get("target_id")
    result["root_scope"] = root_scope
    return result


def _handle_nlu_authoring_recent_failures(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.nlu.teacher_read_model import get_nlu_recent_failures

    webspace_id = _text_or_none(arguments.get("webspace_id")) or "desktop"
    root_scope = _mcp_root_scope(arguments)
    result = get_nlu_recent_failures(
        webspace_id=webspace_id, limit=int(arguments.get("limit") or 50)
    )
    result["target_id"] = root_scope.get("target_id")
    result["root_scope"] = root_scope
    return result


def _handle_desktop_registry_lookup(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.nlu.teacher_read_model import get_desktop_registry_lookup

    webspace_id = _text_or_none(arguments.get("webspace_id")) or "desktop"
    root_scope = _mcp_root_scope(arguments)
    result = get_desktop_registry_lookup(
        webspace_id=webspace_id,
        include_live=bool(arguments.get("include_live", True)),
    )
    result["target_id"] = root_scope.get("target_id")
    result["root_scope"] = root_scope
    return result


def _handle_skill_describe_nlu(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.nlu.teacher_read_model import describe_skill_nlu

    skill_id = _text_or_none(arguments.get("skill_id"))
    root_scope = _mcp_root_scope(arguments)
    if not skill_id:
        return {
            "ok": False,
            "status": "invalid",
            "error": "skill_id_required",
            "root_scope": root_scope,
        }
    result = describe_skill_nlu(skill_id)
    result["target_id"] = root_scope.get("target_id")
    result["root_scope"] = root_scope
    return result


def _handle_scenario_describe_nlu(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.nlu.teacher_read_model import describe_scenario_nlu

    scenario_id = _text_or_none(arguments.get("scenario_id"))
    root_scope = _mcp_root_scope(arguments)
    if not scenario_id:
        return {
            "ok": False,
            "status": "invalid",
            "error": "scenario_id_required",
            "root_scope": root_scope,
        }
    result = describe_scenario_nlu(scenario_id)
    result["target_id"] = root_scope.get("target_id")
    result["root_scope"] = root_scope
    return result


def _handle_sdk_describe_surface(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.nlu.teacher_read_model import describe_sdk_surface

    root_scope = _mcp_root_scope(arguments)
    result = describe_sdk_surface(level=_text_or_none(arguments.get("level")) or "std")
    result["target_id"] = root_scope.get("target_id")
    result["root_scope"] = root_scope
    return result


def _handle_nlu_authoring_list_templates(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.nlu.teacher_read_model import list_nlu_templates

    webspace_id = _text_or_none(arguments.get("webspace_id")) or "desktop"
    root_scope = _mcp_root_scope(arguments)
    result = list_nlu_templates(
        webspace_id=webspace_id,
        owner_type=_text_or_none(arguments.get("owner_type")),
        owner_id=_text_or_none(arguments.get("owner_id")),
        include_system_actions=bool(arguments.get("include_system_actions", True)),
    )
    result["target_id"] = root_scope.get("target_id")
    result["root_scope"] = root_scope
    return result


def _handle_nlu_authoring_list_training_targets(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.nlu.teacher_read_model import list_training_targets

    webspace_id = _text_or_none(arguments.get("webspace_id")) or "desktop"
    root_scope = _mcp_root_scope(arguments)
    result = list_training_targets(
        webspace_id=webspace_id,
        include_system_actions=bool(arguments.get("include_system_actions", True)),
    )
    result["target_id"] = root_scope.get("target_id")
    result["root_scope"] = root_scope
    return result


def _handle_nlu_authoring_preview_template_patch(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.nlu.teacher_read_model import preview_template_patch

    webspace_id = _text_or_none(arguments.get("webspace_id")) or "desktop"
    root_scope = _mcp_root_scope(arguments)
    target = (
        arguments.get("target") if isinstance(arguments.get("target"), Mapping) else {}
    )
    slots = (
        arguments.get("slots") if isinstance(arguments.get("slots"), Mapping) else {}
    )
    result = preview_template_patch(
        webspace_id=webspace_id,
        operation=_text_or_none(arguments.get("operation")) or "",
        target=target,
        intent=_text_or_none(arguments.get("intent")) or "",
        text=_text_or_none(arguments.get("text")),
        pattern=_text_or_none(arguments.get("pattern")),
        slots=slots,
        base_fingerprint=_text_or_none(arguments.get("base_fingerprint")),
    )
    result["target_id"] = root_scope.get("target_id")
    result["root_scope"] = root_scope
    return result


def _handle_desktop_preview_action(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.nlu.teacher_read_model import preview_interface_action

    webspace_id = _text_or_none(arguments.get("webspace_id")) or "desktop"
    root_scope = _mcp_root_scope(arguments)
    params = (
        arguments.get("params") if isinstance(arguments.get("params"), Mapping) else {}
    )
    result = preview_interface_action(
        webspace_id=webspace_id,
        action_id=_text_or_none(arguments.get("action_id")),
        intent=_text_or_none(arguments.get("intent")),
        host_action=_text_or_none(arguments.get("host_action")),
        params=params,
    )
    result["target_id"] = root_scope.get("target_id")
    result["root_scope"] = root_scope
    return result


def _append_named_entity_alias_audit(
    arguments: dict[str, Any],
    result: dict[str, Any],
    *,
    dry_run: bool,
    operation: str = "alias.add",
) -> None:
    if dry_run:
        return
    context = arguments.get("_mcp_context")
    mcp_context = dict(context) if isinstance(context, dict) else {}
    result_payload = (
        dict(result.get("result") or {})
        if isinstance(result.get("result"), dict)
        else {}
    )
    proposal = (
        dict(result_payload.get("proposal") or {})
        if isinstance(result_payload.get("proposal"), dict)
        else {}
    )
    events = (
        list(result_payload.get("events") or [])
        if isinstance(result_payload.get("events"), list)
        else []
    )
    entry = (
        dict(result_payload.get("entry") or {})
        if isinstance(result_payload.get("entry"), dict)
        else {}
    )
    updated_record = (
        dict(result_payload.get("updated_record") or {})
        if isinstance(result_payload.get("updated_record"), dict)
        else {}
    )
    status = (
        str(result.get("status") or result_payload.get("status") or "").strip()
        or "unknown"
    )
    now = _iso_now()
    try:
        append_audit_event(
            RootMcpAuditEvent(
                event_id=new_id(),
                request_id=str(
                    mcp_context.get("request_id")
                    or arguments.get("request_id")
                    or new_id()
                ),
                trace_id=str(mcp_context.get("trace_id") or new_id()),
                tool_id=f"entity.{operation}",
                surface=RootMcpSurface.DEVELOPMENT,
                actor=str(
                    mcp_context.get("actor")
                    or arguments.get("actor")
                    or "root_mcp:nlu_authoring"
                ),
                auth_method=str(mcp_context.get("auth_method") or "unknown"),
                capability="development.write.named_entities",
                policy_decision="allow",
                execution_adapter="named_entities.access_links",
                dry_run=False,
                status="ok" if bool(result.get("ok")) else "error",
                started_at=now,
                finished_at=now,
                result_summary={
                    "status": status,
                    "device_ref": str(
                        result_payload.get("device_ref")
                        or arguments.get("device_ref")
                        or ""
                    ).strip(),
                    "canonical_ref": str(proposal.get("canonical_ref") or "").strip()
                    or None,
                    "alias": str(
                        proposal.get("alias") or arguments.get("alias") or ""
                    ).strip(),
                    "operation": operation,
                    "locale": str(
                        proposal.get("locale") or arguments.get("locale") or "und"
                    ).strip()
                    or "und",
                    "base_fingerprint": str(
                        proposal.get("base_fingerprint")
                        or arguments.get("base_fingerprint")
                        or ""
                    ).strip()
                    or None,
                    "entry_fingerprint": str(
                        entry.get("fingerprint")
                        or updated_record.get("fingerprint")
                        or ""
                    ).strip()
                    or None,
                    "event_topics": [
                        str(item.get("topic") or "").strip()
                        for item in events
                        if isinstance(item, dict)
                        and str(item.get("topic") or "").strip()
                    ],
                },
                meta={
                    "domain": "named_entities",
                    "operation": operation,
                    "entity_ref": str(proposal.get("canonical_ref") or "").strip()
                    or None,
                    "entity_kind": str(proposal.get("entity_kind") or "").strip()
                    or None,
                    "reason": str(proposal.get("reason") or "").strip() or None,
                },
            )
        )
    except Exception:
        return


def _handle_nlu_authoring_device_alias_state_change(
    arguments: dict[str, Any],
    *,
    dry_run: bool,
    action: str,
) -> dict[str, Any]:
    from adaos.services import device_inventory
    from adaos.services import named_entities

    device_ref = _text_or_none(arguments.get("device_ref"))
    alias = _text_or_none(arguments.get("alias"))
    locale = _text_or_none(arguments.get("locale"))
    actor = _text_or_none(arguments.get("actor")) or "root_mcp:nlu_authoring"
    request_id = _text_or_none(arguments.get("request_id"))
    base_fingerprint = _text_or_none(arguments.get("base_fingerprint"))
    if not device_ref:
        return {"ok": False, "status": "invalid", "error": "device_ref_required"}
    if not alias:
        return {
            "ok": False,
            "status": "invalid",
            "error": "alias_required",
            "device_ref": device_ref,
        }

    parsed = device_inventory.parse_device_ref(device_ref)
    canonical_ref = named_entities.canonical_device_ref(device_ref)
    entity_kind = f"device.{parsed[0]}" if parsed is not None else None
    if dry_run:
        if action == "alias.remove":
            proposal_factory = named_entities.propose_alias_remove
        elif action == "alias.deprecate":
            proposal_factory = named_entities.propose_alias_deprecate
        else:
            proposal_factory = named_entities.propose_alias_add
        proposal = proposal_factory(
            canonical_ref=canonical_ref,
            alias=alias,
            locale=locale,
            kind=entity_kind,
            actor=actor,
            source="root_mcp:nlu_authoring",
            request_id=request_id,
            base_fingerprint=base_fingerprint,
        )
        return {
            "ok": bool(proposal.get("ok")),
            "status": proposal.get("status"),
            "dry_run": True,
            "proposal": proposal,
            "side_effects": "none",
        }

    from adaos.sdk.data import entities as sdk_entities

    if action == "alias.remove":
        apply_factory = sdk_entities.remove_device_alias
    elif action == "alias.deprecate":
        apply_factory = sdk_entities.deprecate_device_alias
    else:
        apply_factory = sdk_entities.add_device_alias
    result = apply_factory(
        device_ref,
        alias,
        locale=locale,
        actor=actor,
        request_id=request_id,
        base_fingerprint=base_fingerprint,
    )
    payload = {
        "ok": bool(result.get("ok")),
        "status": result.get("status") or ("applied" if result.get("ok") else "error"),
        "result": result,
    }
    _append_named_entity_alias_audit(
        arguments, payload, dry_run=bool(dry_run), operation=action
    )
    return payload


def _handle_nlu_authoring_add_device_alias(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return _handle_nlu_authoring_device_alias_state_change(
        arguments, dry_run=dry_run, action="alias.add"
    )


def _handle_nlu_authoring_remove_device_alias(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return _handle_nlu_authoring_device_alias_state_change(
        arguments, dry_run=dry_run, action="alias.remove"
    )


def _handle_nlu_authoring_deprecate_device_alias(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return _handle_nlu_authoring_device_alias_state_change(
        arguments, dry_run=dry_run, action="alias.deprecate"
    )


def _handle_operational_contracts(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    items = [
        item.to_dict()
        for item in _visible_contracts_for_discovery(arguments, surface=RootMcpSurface.OPERATIONS.value)
    ]
    profile = _discovery_profile_for_arguments(arguments)
    return {
        "contracts": items,
        **({"discovery_scope": profile} if profile else {}),
        "managed_targets": {
            "first_target": "test hub",
            "publication_model": "skill-mediated",
            "preferred_surface": "infra_access_skill",
        },
    }


def _handle_managed_targets(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    environment = str(arguments.get("environment") or "").strip().lower() or None
    subnet_id = str(arguments.get("subnet_id") or "").strip() or None
    zone = str(arguments.get("zone") or "").strip() or None
    return {
        "targets": list_managed_targets(
            environment=environment, subnet_id=subnet_id, zone=zone
        )
    }


def _handle_get_managed_target(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    target = get_managed_target(target_id)
    if target is None:
        raise KeyError(target_id)
    return {"target": target}


def _latest_control_report(target_id: str) -> dict[str, Any] | None:
    items = list_control_reports(hub_id=target_id)
    if not items:
        return None
    latest = items[0]
    return dict(latest.get("report") or {}) if isinstance(latest, dict) else None


def _handle_hub_get_status(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    target = get_managed_target(target_id)
    if target is None:
        raise KeyError(target_id)
    report = _latest_control_report(target_id)
    return {
        "target": target,
        "lifecycle": dict((report or {}).get("lifecycle") or {}),
        "root_control": dict((report or {}).get("root_control") or {}),
        "route": dict((report or {}).get("route") or {}),
        "deployment_state": read_deploy_state(target_id=target_id),
        "last_reported_at": (report or {}).get("reported_at"),
    }


def _handle_hub_get_runtime_summary(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    target = get_managed_target(target_id)
    if target is None:
        raise KeyError(target_id)
    report = _latest_control_report(target_id)
    return {
        "target_id": target_id,
        "runtime": dict((report or {}).get("runtime") or {}),
        "transport": dict((report or {}).get("transport") or {}),
        "lifecycle": dict((report or {}).get("lifecycle") or {}),
        "operational_surface": dict(
            (report or {}).get("operational_surface")
            or target.get("operational_surface")
            or {}
        ),
        "deployment_state": read_deploy_state(target_id=target_id),
        "last_reported_at": (report or {}).get("reported_at"),
    }


def _handle_hub_get_operational_surface(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    target = get_target_descriptor(target_id)
    if target is None:
        raise KeyError(target_id)
    report = _latest_control_report(target_id)
    surface = dict(target.operational_surface or {})
    token_management = (
        dict(surface.get("token_management") or {})
        if isinstance(surface.get("token_management"), dict)
        else {}
    )
    return {
        "target_id": target_id,
        "operational_surface": surface,
        "webui": dict(surface.get("webui") or {})
        if isinstance(surface.get("webui"), dict)
        else {},
        "observability": dict(surface.get("observability") or {})
        if isinstance(surface.get("observability"), dict)
        else {},
        "token_management": token_management,
        "deployment_state": read_deploy_state(target_id=target_id),
        "access": dict(target.access or {}),
        "policy": dict(target.policy or {}),
        "report": {
            "last_reported_at": (report or {}).get("reported_at")
            or (target.meta or {}).get("last_reported_at"),
            "report_verified": bool((target.meta or {}).get("report_verified")),
            "report_auth_method": str(
                (target.meta or {}).get("report_auth_method") or ""
            ).strip()
            or "unknown",
        },
    }


def _handle_hub_get_activity_log(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    target = get_target_descriptor(target_id)
    if target is None:
        raise KeyError(target_id)
    limit = max(1, min(int(arguments.get("limit") or 50), 200))
    errors_only = bool(arguments.get("errors_only"))
    statuses = ["error"] if errors_only else None
    return {
        "target_id": target_id,
        "activity": target_activity_feed(
            target_id=target_id,
            limit=limit,
            statuses=statuses,
            include_control_reports=True,
        ),
    }


def _handle_hub_get_capability_usage_summary(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    target = get_target_descriptor(target_id)
    if target is None:
        raise KeyError(target_id)
    limit = max(1, min(int(arguments.get("limit") or 200), 1000))
    return {
        "target_id": target_id,
        "usage": target_capability_usage_summary(
            target_id=target_id,
            limit=limit,
            include_control_reports=True,
        ),
    }


def _require_root_token_management(
    target_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    surface = _target_operational_surface(target_id)
    token_management = (
        dict(surface.get("token_management") or {})
        if isinstance(surface.get("token_management"), dict)
        else {}
    )
    if not bool(token_management.get("enabled")):
        raise ValueError(
            f"target '{target_id}' does not expose token management through infra_access_skill"
        )
    issuer_mode = (
        str(token_management.get("issuer_mode") or "").strip().lower() or "unknown"
    )
    if issuer_mode != "root_mcp":
        raise ValueError(
            f"target '{target_id}' does not expose a root_mcp token-management route"
        )
    return surface, token_management


def _handle_hub_issue_access_token(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    audience = str(arguments.get("audience") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if not audience:
        raise ValueError("audience is required")
    target = get_target_descriptor(target_id)
    if target is None:
        raise KeyError(target_id)
    surface, token_management = _require_root_token_management(target_id)
    ttl_seconds = int(arguments.get("ttl_seconds") or 3600)
    raw_caps = arguments.get("capabilities")
    capabilities = (
        [str(item).strip() for item in raw_caps] if isinstance(raw_caps, list) else []
    )
    note = str(arguments.get("note") or "").strip() or None
    issued = issue_access_token(
        audience=audience,
        actor="root:tool",
        auth_method="root_tool",
        ttl_seconds=ttl_seconds,
        capabilities=capabilities,
        subnet_id=target.subnet_id,
        zone=target.zone,
        target_id=target_id,
        note=note,
    )
    return {
        **issued,
        "target_id": target_id,
        "issuer_mode": str(token_management.get("issuer_mode") or "").strip()
        or "root_mcp",
        "published_by": str(surface.get("published_by") or "").strip()
        or "skill:infra_access_skill",
    }


def _handle_hub_list_access_tokens(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    surface, token_management = _require_root_token_management(target_id)
    limit = max(1, min(int(arguments.get("limit") or 50), 200))
    status = str(arguments.get("status") or "").strip() or None
    active_only = bool(arguments.get("active_only"))
    return {
        "target_id": target_id,
        "issuer_mode": str(token_management.get("issuer_mode") or "").strip()
        or "root_mcp",
        "published_by": str(surface.get("published_by") or "").strip()
        or "skill:infra_access_skill",
        "tokens": list_access_tokens(
            limit=limit, status=status, target_id=target_id, active_only=active_only
        ),
    }


def _handle_hub_revoke_access_token(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    token_id = str(arguments.get("token_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if not token_id:
        raise ValueError("token_id is required")
    surface, token_management = _require_root_token_management(target_id)
    record = get_access_token_record(token_id)
    if record is None:
        raise KeyError(token_id)
    target_ids = [
        str(item).strip()
        for item in record.get("target_ids") or []
        if str(item).strip()
    ]
    if target_id not in target_ids:
        raise ValueError(f"token '{token_id}' is not scoped to target '{target_id}'")
    reason = str(arguments.get("reason") or "").strip() or None
    revoked = revoke_access_token(
        token_id,
        actor="root:tool",
        auth_method="root_tool",
        reason=reason,
    )
    return {
        "target_id": target_id,
        "issuer_mode": str(token_management.get("issuer_mode") or "").strip()
        or "root_mcp",
        "published_by": str(surface.get("published_by") or "").strip()
        or "skill:infra_access_skill",
        "token": revoked,
    }


def _handle_hub_issue_mcp_session(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    audience = str(arguments.get("audience") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if not audience:
        raise ValueError("audience is required")
    target = get_target_descriptor(target_id)
    if target is None:
        raise KeyError(target_id)
    surface, token_management = _require_root_token_management(target_id)
    ttl_seconds = int(arguments.get("ttl_seconds") or 3600)
    capability_profile = str(arguments.get("capability_profile") or "").strip() or None
    raw_caps = arguments.get("capabilities")
    capabilities = (
        [str(item).strip() for item in raw_caps] if isinstance(raw_caps, list) else []
    )
    note = str(arguments.get("note") or "").strip() or None
    issued = issue_mcp_session_lease(
        audience=audience,
        actor="root:tool",
        auth_method="root_tool",
        ttl_seconds=ttl_seconds,
        capability_profile=capability_profile,
        capabilities=capabilities,
        subnet_id=target.subnet_id,
        zone=target.zone,
        target_id=target_id,
        note=note,
    )
    return {
        **issued,
        "target_id": target_id,
        "issuer_mode": str(token_management.get("issuer_mode") or "").strip()
        or "root_mcp",
        "published_by": str(surface.get("published_by") or "").strip()
        or "skill:infra_access_skill",
    }


def _handle_hub_list_mcp_sessions(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    surface, token_management = _require_root_token_management(target_id)
    limit = max(1, min(int(arguments.get("limit") or 50), 200))
    status = str(arguments.get("status") or "").strip() or None
    capability_profile = str(arguments.get("capability_profile") or "").strip() or None
    active_only = bool(arguments.get("active_only"))
    return {
        "target_id": target_id,
        "issuer_mode": str(token_management.get("issuer_mode") or "").strip()
        or "root_mcp",
        "published_by": str(surface.get("published_by") or "").strip()
        or "skill:infra_access_skill",
        "sessions": list_mcp_session_leases(
            limit=limit,
            status=status,
            target_id=target_id,
            capability_profile=capability_profile,
            active_only=active_only,
        ),
    }


def _handle_hub_revoke_mcp_session(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    session_id = str(arguments.get("session_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if not session_id:
        raise ValueError("session_id is required")
    surface, token_management = _require_root_token_management(target_id)
    record = get_mcp_session_lease_record(session_id)
    if record is None:
        raise KeyError(session_id)
    target_ids = [
        str(item).strip()
        for item in record.get("target_ids") or []
        if str(item).strip()
    ]
    if target_id not in target_ids:
        raise ValueError(
            f"session '{session_id}' is not scoped to target '{target_id}'"
        )
    reason = str(arguments.get("reason") or "").strip() or None
    revoked = revoke_mcp_session_lease(
        session_id,
        actor="root:tool",
        auth_method="root_tool",
        reason=reason,
    )
    return {
        "target_id": target_id,
        "issuer_mode": str(token_management.get("issuer_mode") or "").strip()
        or "root_mcp",
        "published_by": str(surface.get("published_by") or "").strip()
        or "skill:infra_access_skill",
        "session": revoked,
    }


def _filter_memory_reports_for_target(
    target_id: str, *, state: str | None = None, suspected_only: bool = False
) -> list[dict[str, Any]]:
    return list_memory_profile_reports(
        hub_id=target_id, session_state=state, suspected_only=suspected_only
    )


def _handle_hub_memory_get_status(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    target = get_target_descriptor(target_id)
    if target is None:
        raise KeyError(target_id)
    sessions = _filter_memory_reports_for_target(target_id)
    latest = sessions[0] if sessions else None
    latest_report = dict(latest.get("report") or {}) if isinstance(latest, dict) else {}
    latest_session = (
        dict(latest_report.get("session") or {})
        if isinstance(latest_report.get("session"), dict)
        else {}
    )
    return {
        "target_id": target_id,
        "report_count": len(sessions),
        "latest_session": latest_session,
        "latest_reported_at": latest_report.get("reported_at"),
        "suspected_session_count": len(
            _filter_memory_reports_for_target(target_id, suspected_only=True)
        ),
    }


def _handle_hub_memory_list_sessions(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    state = str(arguments.get("state") or "").strip() or None
    suspected_only = bool(arguments.get("suspected_only"))
    sessions = _filter_memory_reports_for_target(
        target_id, state=state, suspected_only=suspected_only
    )
    return {
        "target_id": target_id,
        "sessions": [
            {
                "session_id": item.get("session_id"),
                "report": dict(item.get("report") or {}),
                "ingest_auth": dict(item.get("ingest_auth") or {}),
                "event_id": item.get("event_id"),
                "server_time_utc": item.get("server_time_utc"),
            }
            for item in sessions
        ],
    }


def _handle_hub_memory_get_session(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    session_id = str(arguments.get("session_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if not session_id:
        raise ValueError("session_id is required")
    item = get_memory_profile_report(session_id)
    if item is None:
        raise KeyError(session_id)
    if str(item.get("hub_id") or "").strip() != target_id:
        raise ValueError(
            f"session '{session_id}' is not scoped to target '{target_id}'"
        )
    return {"target_id": target_id, "session": item}


def _handle_hub_memory_list_incidents(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    sessions = _filter_memory_reports_for_target(target_id, suspected_only=True)
    incidents: list[dict[str, Any]] = []
    for item in sessions:
        report = dict(item.get("report") or {})
        session = (
            dict(report.get("session") or {})
            if isinstance(report.get("session"), dict)
            else {}
        )
        incidents.append(
            {
                "session_id": item.get("session_id"),
                "reported_at": report.get("reported_at"),
                "profile_mode": session.get("profile_mode"),
                "session_state": session.get("session_state"),
                "rss_growth_bytes": session.get("rss_growth_bytes"),
                "peak_rss_bytes": session.get("peak_rss_bytes"),
                "top_growth_sites": list(session.get("top_growth_sites") or [])[:10],
            }
        )
    return {"target_id": target_id, "incidents": incidents}


def _handle_hub_memory_list_artifacts(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    session_id = str(arguments.get("session_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if not session_id:
        raise ValueError("session_id is required")
    session = get_memory_profile_report(session_id)
    if session is None:
        raise KeyError(session_id)
    if str(session.get("hub_id") or "").strip() != target_id:
        raise ValueError(
            f"session '{session_id}' is not scoped to target '{target_id}'"
        )
    artifacts = list_memory_profile_artifacts(session_id)
    if artifacts is None:
        raise KeyError(session_id)
    return {"target_id": target_id, **artifacts}


def _handle_hub_memory_get_artifact(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    session_id = str(arguments.get("session_id") or "").strip()
    artifact_id = str(arguments.get("artifact_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if not session_id:
        raise ValueError("session_id is required")
    if not artifact_id:
        raise ValueError("artifact_id is required")
    session = get_memory_profile_report(session_id)
    if session is None:
        raise KeyError(session_id)
    if str(session.get("hub_id") or "").strip() != target_id:
        raise ValueError(
            f"session '{session_id}' is not scoped to target '{target_id}'"
        )
    artifact = get_memory_profile_artifact(
        session_id,
        artifact_id,
        offset=int(arguments.get("offset") or 0),
        max_bytes=int(arguments.get("max_bytes") or 256 * 1024),
    )
    if artifact is None:
        raise KeyError(artifact_id)
    return {"target_id": target_id, **artifact}


def _handle_hub_memory_start_profile(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if _target_execution_mode(target_id) != "local_process":
        raise ValueError(
            f"target '{target_id}' does not expose local_process infra access execution"
        )
    return {
        "target_id": target_id,
        "execution_mode": "local_process",
        "profile": start_local_memory_profile(
            profile_mode=str(arguments.get("profile_mode") or "sampled_profile"),
            reason=str(arguments.get("reason") or "root_mcp.memory.start"),
            trigger_source=str(arguments.get("trigger_source") or "root_mcp"),
        ),
    }


def _handle_hub_memory_stop_profile(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    session_id = str(arguments.get("session_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if not session_id:
        raise ValueError("session_id is required")
    if _target_execution_mode(target_id) != "local_process":
        raise ValueError(
            f"target '{target_id}' does not expose local_process infra access execution"
        )
    return {
        "target_id": target_id,
        "session_id": session_id,
        "execution_mode": "local_process",
        "profile": stop_local_memory_profile(
            session_id,
            reason=str(arguments.get("reason") or "root_mcp.memory.stop"),
        ),
    }


def _handle_hub_memory_retry_profile(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    session_id = str(arguments.get("session_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if not session_id:
        raise ValueError("session_id is required")
    if _target_execution_mode(target_id) != "local_process":
        raise ValueError(
            f"target '{target_id}' does not expose local_process infra access execution"
        )
    return {
        "target_id": target_id,
        "session_id": session_id,
        "execution_mode": "local_process",
        "profile": retry_local_memory_profile(
            session_id,
            reason=str(arguments.get("reason") or "root_mcp.memory.retry"),
        ),
    }


def _handle_hub_memory_publish_profile(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    session_id = str(arguments.get("session_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if not session_id:
        raise ValueError("session_id is required")
    if _target_execution_mode(target_id) != "local_process":
        raise ValueError(
            f"target '{target_id}' does not expose local_process infra access execution"
        )
    return {
        "target_id": target_id,
        "session_id": session_id,
        "execution_mode": "local_process",
        "profile": publish_local_memory_profile(
            session_id,
            reason=str(arguments.get("reason") or "root_mcp.memory.publish"),
        ),
    }


def _target_execution_mode(target_id: str) -> str:
    target = get_target_descriptor(target_id)
    if target is None:
        raise KeyError(target_id)
    surface = dict(target.operational_surface or {})
    return str(surface.get("execution_mode") or "").strip().lower() or "reported_only"


def _target_operational_surface(target_id: str) -> dict[str, Any]:
    target = get_target_descriptor(target_id)
    if target is None:
        raise KeyError(target_id)
    return dict(target.operational_surface or {})


def _handle_hub_get_logs(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if _target_execution_mode(target_id) != "local_process":
        raise ValueError(
            f"target '{target_id}' does not expose local_process infra access execution"
        )
    tail = int(arguments.get("tail") or 200)
    return {
        "target_id": target_id,
        "execution_mode": "local_process",
        "logs": read_local_logs(tail=tail),
    }


def _handle_hub_run_healthchecks(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if _target_execution_mode(target_id) != "local_process":
        raise ValueError(
            f"target '{target_id}' does not expose local_process infra access execution"
        )
    return {
        "target_id": target_id,
        "execution_mode": "local_process",
        "healthchecks": run_local_healthchecks(),
    }


def _handle_hub_restart_service(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    service_name = str(arguments.get("service") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if not service_name:
        raise ValueError("service is required")
    if _target_execution_mode(target_id) != "local_process":
        raise ValueError(
            f"target '{target_id}' does not expose local_process infra access execution"
        )
    surface = _target_operational_surface(target_id)
    return {
        "target_id": target_id,
        "execution_mode": "local_process",
        "service": restart_local_service(
            service=service_name,
            allowed_services=surface.get("allowed_services")
            if isinstance(surface.get("allowed_services"), list)
            else [],
        ),
    }


def _handle_hub_run_allowed_tests(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if _target_execution_mode(target_id) != "local_process":
        raise ValueError(
            f"target '{target_id}' does not expose local_process infra access execution"
        )
    surface = _target_operational_surface(target_id)
    raw_tests = arguments.get("tests")
    requested_tests = (
        [str(item).strip() for item in raw_tests if str(item).strip()]
        if isinstance(raw_tests, list)
        else []
    )
    return {
        "target_id": target_id,
        "execution_mode": "local_process",
        "tests": run_allowed_tests(
            target_id=target_id,
            allowed_test_paths=surface.get("allowed_test_paths")
            if isinstance(surface.get("allowed_test_paths"), list)
            else [],
            requested_tests=requested_tests,
        ),
    }


def _handle_hub_get_test_results(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if _target_execution_mode(target_id) != "local_process":
        raise ValueError(
            f"target '{target_id}' does not expose local_process infra access execution"
        )
    return {
        "target_id": target_id,
        "execution_mode": "local_process",
        "test_results": read_test_results(target_id=target_id),
    }


def _handle_hub_deploy_ref(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    ref = str(arguments.get("ref") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if not ref:
        raise ValueError("ref is required")
    if _target_execution_mode(target_id) != "local_process":
        raise ValueError(
            f"target '{target_id}' does not expose local_process infra access execution"
        )
    surface = _target_operational_surface(target_id)
    note = str(arguments.get("note") or "").strip() or None
    return {
        "target_id": target_id,
        "execution_mode": "local_process",
        "deployment": deploy_local_ref(
            target_id=target_id,
            ref=ref,
            allowed_refs=surface.get("allowed_deploy_refs")
            if isinstance(surface.get("allowed_deploy_refs"), list)
            else [],
            note=note,
        ),
    }


def _handle_hub_rollback_last_test_deploy(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    target_id = str(arguments.get("target_id") or "").strip()
    if not target_id:
        raise ValueError("target_id is required")
    if _target_execution_mode(target_id) != "local_process":
        raise ValueError(
            f"target '{target_id}' does not expose local_process infra access execution"
        )
    return {
        "target_id": target_id,
        "execution_mode": "local_process",
        "deployment": rollback_local_deploy(target_id=target_id),
    }


def _handle_create_360log_snapshot(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.diag360 import create_360log_snapshot

    query = {
        "reason": str(arguments.get("reason") or "").strip() or None,
        "scope": str(arguments.get("scope") or "auto").strip().lower() or "auto",
        "subnet_id": str(arguments.get("subnet_id") or "").strip() or None,
        "webspace_id": str(arguments.get("webspace_id") or "desktop").strip()
        or "desktop",
        "lines": max(1, min(int(arguments.get("lines") or 300), 2000)),
        "files": max(1, min(int(arguments.get("files") or 8), 50)),
        "timeout": max(0.2, min(float(arguments.get("timeout") or 2.0), 15.0)),
    }
    if query["scope"] not in {"auto", "local", "subnet"}:
        raise ValueError("scope must be one of: auto, local, subnet")
    if dry_run:
        return {"would_create": True, "query": query}
    return create_360log_snapshot(**query)


def _handle_list_360log_snapshots(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.diag360 import list_360log_snapshots

    limit = max(1, min(int(arguments.get("limit") or 20), 100))
    return {"snapshots": list_360log_snapshots(limit=limit)}


def _handle_get_360log_snapshot(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    from adaos.services.diag360 import view_360log_snapshot

    snapshot_id = str(arguments.get("snapshot_id") or "").strip()
    if not snapshot_id:
        raise ValueError("snapshot_id is required")
    return {
        "snapshot": view_360log_snapshot(
            snapshot_id,
            include_timeline=bool(arguments.get("include_timeline", True)),
            timeline_limit=max(
                1, min(int(arguments.get("timeline_limit") or 300), 2000)
            ),
            include_sources=bool(arguments.get("include_sources", True)),
        )
    }


def _context_service():
    from adaos.services.context_control import ContextControlService

    return ContextControlService()


def _handle_context_search(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    query = str(arguments.get("query") or "").strip()
    if not query:
        raise ValueError("context search query is required")
    bounded_limit = max(1, min(int(arguments.get("limit") or 12), 64))
    offset = max(0, min(int(arguments.get("offset") or 0), 1_000_000))
    items = _context_service().list_capsules(
        search=query,
        subject_ref=_text_or_none(arguments.get("subject_ref")),
        kind=_text_or_none(arguments.get("kind")),
        trust_class=_text_or_none(arguments.get("trust_class")),
        limit=bounded_limit + 1,
        offset=offset,
    )
    has_more = len(items) > bounded_limit
    items = items[:bounded_limit]
    compact = [
        {
            "schema": "adaos.context.search_item.v1",
            "capsule_id": item["capsule_id"],
            "digest": item["digest"],
            "kind": item["kind"],
            "subject_refs": item["subject_refs"],
            "authority_ref": item["authority_ref"],
            "trust_class": item["trust_class"],
            "tainted": item["tainted"],
            "sensitivity": item["sensitivity"],
            "locale": item["locale"],
            "recorded_at": item["recorded_at"],
            **({"metadata": item["metadata"]} if item["metadata"] else {}),
            "drill_down": {"capsule_id": item["capsule_id"]},
        }
        for item in items
    ]
    return {
        "search": {
            "schema": "adaos.context.search.v1",
            "query": query,
            "count": len(compact),
            "limit": bounded_limit,
            "offset": offset,
            "has_more": has_more,
            "next_offset": offset + len(compact) if has_more else None,
            "items": compact,
        }
    }


def _handle_context_get_capsule(
    arguments: dict[str, Any],
    *,
    dry_run: bool,
) -> dict[str, Any]:
    capsule_id = str(arguments.get("capsule_id") or "").strip()
    if not capsule_id:
        raise ValueError("capsule_id is required")
    return {
        "capsule": _context_service().get_capsule(
            capsule_id,
            include_content=True,
        )
    }


def _development_ticket_sdk():
    from adaos.sdk import development_tickets

    return development_tickets


def _development_feedback_sdk():
    from adaos.sdk import development_feedback

    return development_feedback


def _handle_development_feedback_list(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    filters = {
        key: value
        for key, value in arguments.items()
        if key
        in {
            "status",
            "category",
            "source",
            "blocking",
            "target_ref",
            "search",
            "rejection_class",
            "contract_ref",
            "operation_id",
            "owner_route",
            "qualification_status",
            "updated_since",
            "limit",
        }
    }
    items = _development_feedback_sdk().list_feedback(**filters)
    return {"items": items, "count": len(items)}


def _handle_development_feedback_show(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    feedback_id = str(arguments.get("feedback_id") or "").strip()
    if not feedback_id:
        raise ValueError("feedback_id is required")
    item = _development_feedback_sdk().get_feedback(feedback_id)
    if item is None:
        raise KeyError(feedback_id)
    return {"feedback": item}


def _handle_development_feedback_qualification_preview(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    feedback_id = str(arguments.get("feedback_id") or "").strip()
    if not feedback_id:
        raise ValueError("feedback_id is required")
    return {"preview": _development_feedback_sdk().qualification_preview(feedback_id)}


def _handle_development_feedback_qualify(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    feedback_id = str(request.get("feedback_id") or "").strip()
    if not feedback_id:
        raise ValueError("feedback_id is required")
    actor = str(_mcp_context(arguments).get("actor") or "").strip()
    if dry_run:
        return {"would_qualify": True, "feedback_id": feedback_id, "actor": actor}
    return {
        "feedback": _development_feedback_sdk().qualify_feedback(
            feedback_id,
            owner_route=str(request.get("owner_route") or ""),
            promotion_route=str(request.get("promotion_route") or ""),
            owner_ref=str(request.get("owner_ref") or ""),
            rationale=str(request.get("rationale") or ""),
            actor=actor,
            expected_revision=request.get("expected_revision"),
        )
    }


def _handle_development_feedback_capture(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    summary = str(request.pop("summary", "") or "").strip()
    if not summary:
        raise ValueError("summary is required")
    request.setdefault("actor", "codex:mcp")
    if dry_run:
        return {"would_capture": True, "summary": summary, "request": request}
    return _development_feedback_sdk().capture_feedback(summary, **request)


def _handle_development_feedback_operate(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    feedback_id = str(request.pop("feedback_id", "") or "").strip()
    operation = str(request.pop("operation", "") or "").strip().lower()
    if not feedback_id or not operation:
        raise ValueError("feedback_id and operation are required")
    request.setdefault("actor", "codex:mcp")
    if dry_run:
        return {
            "would_operate": True,
            "feedback_id": feedback_id,
            "operation": operation,
            "request": request,
        }
    expected_revision = request.pop("expected_revision", None)
    if operation == "comment":
        return {
            "feedback": _development_feedback_sdk().comment_feedback(
                feedback_id,
                str(request.get("body") or ""),
                actor=request["actor"],
                expected_revision=expected_revision,
            )
        }
    if operation == "promote":
        return _development_feedback_sdk().promote_feedback(
            feedback_id,
            str(request.get("route") or ""),
            actor=request["actor"],
            payload=request.get("payload")
            if isinstance(request.get("payload"), dict)
            else {},
            expected_revision=expected_revision,
        )
    statuses = {"triage": "triaged", "accept": "accepted", "reject": "rejected"}
    if operation not in statuses:
        raise ValueError(f"unsupported development feedback operation: {operation}")
    return {
        "feedback": _development_feedback_sdk().transition_feedback(
            feedback_id,
            statuses[operation],
            actor=request["actor"],
            reason=str(request.get("reason") or ""),
            classification=request.get("classification")
            if isinstance(request.get("classification"), dict)
            else {},
            expected_revision=expected_revision,
        )
    }


def _builder_source_recovery_sdk():
    from adaos.sdk.builder import source_recovery

    return source_recovery


def _handle_builder_source_recovery_plan(
    arguments: dict[str, Any],
    *,
    dry_run: bool,
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    return {"plan": _builder_source_recovery_sdk().plan(**request)}


def _handle_builder_source_recovery_apply(
    arguments: dict[str, Any],
    *,
    dry_run: bool,
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    request.setdefault("actor", "builder.mcp")
    if dry_run:
        return {"would_apply": True, "request": request}
    return {"receipt": _builder_source_recovery_sdk().apply(**request)}


def _handle_dev_ticket_list(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    filters = {
        key: value
        for key, value in arguments.items()
        if key
        in {
            "status",
            "status_group",
            "target_id",
            "kind",
            "owner_area",
            "component_ref",
            "search",
            "updated_since",
            "limit",
        }
    }
    tickets = _development_ticket_sdk().list_tickets(**filters)
    return {"tickets": tickets, "count": len(tickets)}


def _handle_dev_ticket_show(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    ticket_id = str(arguments.get("ticket_id") or "").strip()
    if not ticket_id:
        raise ValueError("ticket_id is required")
    projection = arguments.get("projection", "full")
    if projection == "work_progress":
        observed = _development_ticket_sdk().get_ticket_work_progress(ticket_id)
        if observed is None:
            raise KeyError(ticket_id)
        return observed
    if projection != "full":
        raise ValueError("Unknown Dev Ticket projection")
    ticket = _development_ticket_sdk().get_ticket(ticket_id)
    if ticket is None:
        raise KeyError(ticket_id)
    return {"ticket": ticket}


def _handle_dev_ticket_core_backlog(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    filters = {
        key: value
        for key, value in arguments.items()
        if key
        in {
            "component_ref",
            "impact",
            "status_group",
            "affected_project_id",
            "affected_subnet_id",
            "release_target",
            "verification_state",
            "search",
            "limit",
        }
    }
    return _development_ticket_sdk().list_core_backlog(**filters)


def _handle_dev_ticket_events(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    filters = {
        key: value
        for key, value in arguments.items()
        if key
        in {
            "after",
            "updated_since",
            "ticket_id",
            "owner_area",
            "project_id",
            "scenario_id",
            "skill_id",
            "modal_id",
            "component",
            "component_ref",
            "kind",
            "search",
            "status_group",
            "include_snapshot",
            "limit",
        }
    }
    ticket_id = str(filters.pop("ticket_id", "") or "").strip()
    if ticket_id:
        event_filters = {
            key: value
            for key, value in filters.items()
            if key in {"after", "updated_since", "owner_area", "limit"}
        }
        events = _development_ticket_sdk().list_events(
            ticket_id=ticket_id, **event_filters
        )
        ticket = _development_ticket_sdk().get_ticket(ticket_id)
        return {
            "snapshot": [ticket]
            if filters.get("include_snapshot", True)
            and not filters.get("after")
            and ticket
            else [],
            "events": events,
            "count": len(events),
            "cursor": events[-1]["event_id"]
            if events
            else str(arguments.get("after") or "").strip() or None,
        }
    feed = _development_ticket_sdk().read_feed(**filters)
    return {**feed, "count": len(feed.get("events") or [])}


def _handle_dev_ticket_create(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_create": True, "request": request}
    summary = str(request.pop("summary", "") or "").strip()
    if not summary:
        raise ValueError("summary is required")
    return _development_ticket_sdk().create_ticket(summary, **request)


def _handle_dev_ticket_operate(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    ticket_id = str(request.pop("ticket_id", "") or "").strip()
    operation = str(request.pop("operation", "") or "").strip()
    if not ticket_id:
        raise ValueError("ticket_id is required")
    if not operation:
        raise ValueError("operation is required")
    if dry_run:
        return {
            "would_operate": True,
            "ticket_id": ticket_id,
            "operation": operation,
            "request": request,
        }
    return _development_ticket_sdk().operate_ticket(ticket_id, operation, **request)


def _handle_dev_ticket_artifacts(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    ticket_id = str(arguments.get("ticket_id") or "").strip() or None
    artifacts = _development_ticket_sdk().list_artifacts(ticket_id=ticket_id)
    return {"artifacts": artifacts, "count": len(artifacts)}


def _handle_dev_ticket_get_artifact(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    artifact_id = str(arguments.get("artifact_id") or "").strip()
    if not artifact_id:
        raise ValueError("artifact_id is required")
    artifact = _development_ticket_sdk().get_artifact(artifact_id)
    if artifact is None:
        raise KeyError(artifact_id)
    return {"artifact": artifact}


def _handle_context_resolve(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_resolve": True, "request": request}
    return {"resolution": _context_service().resolve(request)}


def _handle_context_plan(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_plan": True, "request": request}
    return {"plan": _context_service().plan(request)}


def _handle_context_compile(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_compile": True, "request": request}
    return {"compilation": _context_service().compile(request)}


def _handle_context_inspect(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    run_ref = str(arguments.get("run_ref") or "").strip()
    if not run_ref:
        raise ValueError("run_ref is required")
    return {"inspection": _context_service().inspect(run_ref)}


def _handle_context_record_receipt(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_record": True, "request": request}
    return {"receipt": _context_service().record_receipt(request)}


def _handle_context_propose_memory(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_propose": True, "request": request}
    return {"candidate": _context_service().propose_memory(request)}


_HANDLERS: dict[str, Callable[[dict[str, Any], bool], dict[str, Any]]] = {
    **application_tool_handlers(),
    **subnet_node_tool_handlers(),
    **companion_tool_handlers(),
    **users_access_tool_handlers(),
    **public_site_tool_handlers(),
    **site_studio_entitlement_tool_handlers(),
    "development.describe_foundation": lambda arguments,
    dry_run=False: _handle_describe_foundation(arguments, dry_run=dry_run),
    "development.list_contracts": lambda arguments,
    dry_run=False: _handle_list_contracts(arguments, dry_run=dry_run),
    "development.list_planes": lambda arguments, dry_run=False: _handle_list_planes(
        arguments, dry_run=dry_run
    ),
    "development.get_plane": lambda arguments, dry_run=False: _handle_get_plane(
        arguments, dry_run=dry_run
    ),
    "development.list_descriptor_sets": lambda arguments,
    dry_run=False: _handle_list_descriptor_sets(arguments, dry_run=dry_run),
    "development.get_descriptor_set": lambda arguments,
    dry_run=False: _handle_get_descriptor_set(arguments, dry_run=dry_run),
    "development.search_descriptors": lambda arguments,
    dry_run=False: _handle_search_descriptors(arguments, dry_run=dry_run),
    "development.get_mcp_output_profile": lambda arguments,
    dry_run=False: _handle_get_mcp_output_profile(arguments, dry_run=dry_run),
    "development.get_descriptor_item": lambda arguments,
    dry_run=False: _handle_get_descriptor_item(arguments, dry_run=dry_run),
    "development.get_system_model_vocabulary": lambda arguments,
    dry_run=False: _handle_system_model_vocabulary(arguments, dry_run=dry_run),
    "development.get_skill_manifest_schema": lambda arguments,
    dry_run=False: _handle_skill_manifest_schema(arguments, dry_run=dry_run),
    "development.get_scenario_manifest_schema": lambda arguments,
    dry_run=False: _handle_scenario_manifest_schema(arguments, dry_run=dry_run),
    "adaos_dev.get_architecture_catalog": lambda arguments,
    dry_run=False: _handle_adaos_dev_descriptor(
        arguments, descriptor_id="architecture_catalog"
    ),
    "adaos_dev.get_sdk_metadata": lambda arguments,
    dry_run=False: _handle_adaos_dev_descriptor(
        arguments, descriptor_id="sdk_metadata"
    ),
    "adaos_dev.get_template_catalog": lambda arguments,
    dry_run=False: _handle_adaos_dev_descriptor(
        arguments, descriptor_id="template_catalog"
    ),
    "adaos_dev.get_public_skill_registry": lambda arguments,
    dry_run=False: _handle_adaos_dev_descriptor(
        arguments, descriptor_id="public_skill_registry_summary"
    ),
    "adaos_dev.get_public_scenario_registry": lambda arguments,
    dry_run=False: _handle_adaos_dev_descriptor(
        arguments, descriptor_id="public_scenario_registry_summary"
    ),
    "adaos_dev.get_named_entity_registry": lambda arguments,
    dry_run=False: _handle_adaos_dev_named_entity_registry(arguments, dry_run=dry_run),
    "builder.get_context": lambda arguments, dry_run=False: _handle_builder_context(
        arguments, dry_run=dry_run
    ),
    "builder.source_recovery.plan": lambda arguments,
    dry_run=False: _handle_builder_source_recovery_plan(arguments, dry_run=dry_run),
    "builder.source_recovery.apply": lambda arguments,
    dry_run=False: _handle_builder_source_recovery_apply(arguments, dry_run=dry_run),
    "development_feedback.list": lambda arguments,
    dry_run=False: _handle_development_feedback_list(arguments, dry_run=dry_run),
    "development_feedback.show": lambda arguments,
    dry_run=False: _handle_development_feedback_show(arguments, dry_run=dry_run),
    "development_feedback.qualification_preview": lambda arguments,
    dry_run=False: _handle_development_feedback_qualification_preview(
        arguments, dry_run=dry_run
    ),
    "development_feedback.qualify": lambda arguments,
    dry_run=False: _handle_development_feedback_qualify(arguments, dry_run=dry_run),
    "development_feedback.capture": lambda arguments,
    dry_run=False: _handle_development_feedback_capture(arguments, dry_run=dry_run),
    "development_feedback.operate": lambda arguments,
    dry_run=False: _handle_development_feedback_operate(arguments, dry_run=dry_run),
    "dev_ticket.list": lambda arguments, dry_run=False: _handle_dev_ticket_list(
        arguments, dry_run=dry_run
    ),
    "dev_ticket.show": lambda arguments, dry_run=False: _handle_dev_ticket_show(
        arguments, dry_run=dry_run
    ),
    "dev_ticket.core_backlog": lambda arguments,
    dry_run=False: _handle_dev_ticket_core_backlog(arguments, dry_run=dry_run),
    "dev_ticket.events": lambda arguments, dry_run=False: _handle_dev_ticket_events(
        arguments, dry_run=dry_run
    ),
    "dev_ticket.create": lambda arguments, dry_run=False: _handle_dev_ticket_create(
        arguments, dry_run=dry_run
    ),
    "dev_ticket.operate": lambda arguments, dry_run=False: _handle_dev_ticket_operate(
        arguments, dry_run=dry_run
    ),
    "dev_ticket.artifacts": lambda arguments,
    dry_run=False: _handle_dev_ticket_artifacts(arguments, dry_run=dry_run),
    "dev_ticket.get_artifact": lambda arguments,
    dry_run=False: _handle_dev_ticket_get_artifact(arguments, dry_run=dry_run),
    "context.search": lambda arguments, dry_run=False: _handle_context_search(
        arguments, dry_run=dry_run
    ),
    "context.get_capsule": lambda arguments, dry_run=False: _handle_context_get_capsule(
        arguments, dry_run=dry_run
    ),
    "context.resolve": lambda arguments, dry_run=False: _handle_context_resolve(
        arguments, dry_run=dry_run
    ),
    "context.plan": lambda arguments, dry_run=False: _handle_context_plan(
        arguments, dry_run=dry_run
    ),
    "context.compile": lambda arguments, dry_run=False: _handle_context_compile(
        arguments, dry_run=dry_run
    ),
    "context.inspect": lambda arguments, dry_run=False: _handle_context_inspect(
        arguments, dry_run=dry_run
    ),
    "context.record_receipt": lambda arguments,
    dry_run=False: _handle_context_record_receipt(arguments, dry_run=dry_run),
    "context.propose_memory": lambda arguments,
    dry_run=False: _handle_context_propose_memory(arguments, dry_run=dry_run),
    "skill_factory.get_status": lambda arguments,
    dry_run=False: _handle_skill_factory_get_status(arguments, dry_run=dry_run),
    "skill_factory.submit_realize_request": lambda arguments,
    dry_run=False: _handle_skill_factory_submit_realize_request(
        arguments, dry_run=dry_run
    ),
    "skill_factory.register_dev_node": lambda arguments,
    dry_run=False: _handle_skill_factory_register_dev_node(arguments, dry_run=dry_run),
    "skill_factory.heartbeat": lambda arguments,
    dry_run=False: _handle_skill_factory_heartbeat(arguments, dry_run=dry_run),
    "skill_factory.poll_assignment": lambda arguments,
    dry_run=False: _handle_skill_factory_poll_assignment(arguments, dry_run=dry_run),
    "skill_factory.report_progress": lambda arguments,
    dry_run=False: _handle_skill_factory_report_progress(arguments, dry_run=dry_run),
    "skill_factory.complete_task": lambda arguments,
    dry_run=False: _handle_skill_factory_complete_task(arguments, dry_run=dry_run),
    "skill_factory.fail_task": lambda arguments,
    dry_run=False: _handle_skill_factory_fail_task(arguments, dry_run=dry_run),
    "skill_factory.cancel_task": lambda arguments,
    dry_run=False: _handle_skill_factory_cancel_task(arguments, dry_run=dry_run),
    "skill_factory.set_queue_paused": lambda arguments,
    dry_run=False: _handle_skill_factory_set_queue_paused(arguments, dry_run=dry_run),
    "skill_factory.drain_dev_node": lambda arguments,
    dry_run=False: _handle_skill_factory_drain_dev_node(arguments, dry_run=dry_run),
    "skill_factory.quarantine_dev_node": lambda arguments,
    dry_run=False: _handle_skill_factory_quarantine_dev_node(
        arguments, dry_run=dry_run
    ),
    "skill_factory.revoke_dev_node_credentials": lambda arguments,
    dry_run=False: _handle_skill_factory_revoke_dev_node_credentials(
        arguments, dry_run=dry_run
    ),
    "skill_factory.retry_task": lambda arguments,
    dry_run=False: _handle_skill_factory_retry_task(arguments, dry_run=dry_run),
    "nlu_authoring.get_context": lambda arguments,
    dry_run=False: _handle_nlu_authoring_context(arguments, dry_run=dry_run),
    "nlu_authoring.check_phrase": lambda arguments,
    dry_run=False: _handle_nlu_authoring_check_phrase(arguments, dry_run=dry_run),
    "nlu_authoring.get_trace": lambda arguments,
    dry_run=False: _handle_nlu_authoring_trace(arguments, dry_run=dry_run),
    "nlu_authoring.get_dialog_context": lambda arguments,
    dry_run=False: _handle_nlu_authoring_dialog_context(arguments, dry_run=dry_run),
    "nlu_authoring.get_recent_failures": lambda arguments,
    dry_run=False: _handle_nlu_authoring_recent_failures(arguments, dry_run=dry_run),
    "desktop.registry.lookup": lambda arguments,
    dry_run=False: _handle_desktop_registry_lookup(arguments, dry_run=dry_run),
    "skill.describe_nlu": lambda arguments, dry_run=False: _handle_skill_describe_nlu(
        arguments, dry_run=dry_run
    ),
    "scenario.describe_nlu": lambda arguments,
    dry_run=False: _handle_scenario_describe_nlu(arguments, dry_run=dry_run),
    "sdk.describe_surface": lambda arguments,
    dry_run=False: _handle_sdk_describe_surface(arguments, dry_run=dry_run),
    "nlu_authoring.list_templates": lambda arguments,
    dry_run=False: _handle_nlu_authoring_list_templates(arguments, dry_run=dry_run),
    "nlu_authoring.list_training_targets": lambda arguments,
    dry_run=False: _handle_nlu_authoring_list_training_targets(
        arguments, dry_run=dry_run
    ),
    "nlu_authoring.preview_template_patch": lambda arguments,
    dry_run=False: _handle_nlu_authoring_preview_template_patch(
        arguments, dry_run=dry_run
    ),
    "desktop.preview_action": lambda arguments,
    dry_run=False: _handle_desktop_preview_action(arguments, dry_run=dry_run),
    "nlu_authoring.add_device_alias": lambda arguments,
    dry_run=False: _handle_nlu_authoring_add_device_alias(arguments, dry_run=dry_run),
    "nlu_authoring.remove_device_alias": lambda arguments,
    dry_run=False: _handle_nlu_authoring_remove_device_alias(
        arguments, dry_run=dry_run
    ),
    "nlu_authoring.deprecate_device_alias": lambda arguments,
    dry_run=False: _handle_nlu_authoring_deprecate_device_alias(
        arguments, dry_run=dry_run
    ),
    "hub.get_status": lambda arguments, dry_run=False: _handle_hub_get_status(
        arguments, dry_run=dry_run
    ),
    "hub.get_runtime_summary": lambda arguments,
    dry_run=False: _handle_hub_get_runtime_summary(arguments, dry_run=dry_run),
    "hub.get_operational_surface": lambda arguments,
    dry_run=False: _handle_hub_get_operational_surface(arguments, dry_run=dry_run),
    "hub.get_activity_log": lambda arguments,
    dry_run=False: _handle_hub_get_activity_log(arguments, dry_run=dry_run),
    "hub.get_capability_usage_summary": lambda arguments,
    dry_run=False: _handle_hub_get_capability_usage_summary(arguments, dry_run=dry_run),
    "hub.get_logs": lambda arguments, dry_run=False: _handle_hub_get_logs(
        arguments, dry_run=dry_run
    ),
    "hub.run_healthchecks": lambda arguments,
    dry_run=False: _handle_hub_run_healthchecks(arguments, dry_run=dry_run),
    "hub.restart_service": lambda arguments, dry_run=False: _handle_hub_restart_service(
        arguments, dry_run=dry_run
    ),
    "hub.run_allowed_tests": lambda arguments,
    dry_run=False: _handle_hub_run_allowed_tests(arguments, dry_run=dry_run),
    "hub.get_test_results": lambda arguments,
    dry_run=False: _handle_hub_get_test_results(arguments, dry_run=dry_run),
    "hub.deploy_ref": lambda arguments, dry_run=False: _handle_hub_deploy_ref(
        arguments, dry_run=dry_run
    ),
    "hub.rollback_last_test_deploy": lambda arguments,
    dry_run=False: _handle_hub_rollback_last_test_deploy(arguments, dry_run=dry_run),
    "hub.issue_access_token": lambda arguments,
    dry_run=False: _handle_hub_issue_access_token(arguments, dry_run=dry_run),
    "hub.list_access_tokens": lambda arguments,
    dry_run=False: _handle_hub_list_access_tokens(arguments, dry_run=dry_run),
    "hub.revoke_access_token": lambda arguments,
    dry_run=False: _handle_hub_revoke_access_token(arguments, dry_run=dry_run),
    "hub.issue_mcp_session": lambda arguments,
    dry_run=False: _handle_hub_issue_mcp_session(arguments, dry_run=dry_run),
    "hub.list_mcp_sessions": lambda arguments,
    dry_run=False: _handle_hub_list_mcp_sessions(arguments, dry_run=dry_run),
    "hub.revoke_mcp_session": lambda arguments,
    dry_run=False: _handle_hub_revoke_mcp_session(arguments, dry_run=dry_run),
    "hub.memory.get_status": lambda arguments,
    dry_run=False: _handle_hub_memory_get_status(arguments, dry_run=dry_run),
    "hub.memory.list_sessions": lambda arguments,
    dry_run=False: _handle_hub_memory_list_sessions(arguments, dry_run=dry_run),
    "hub.memory.get_session": lambda arguments,
    dry_run=False: _handle_hub_memory_get_session(arguments, dry_run=dry_run),
    "hub.memory.list_incidents": lambda arguments,
    dry_run=False: _handle_hub_memory_list_incidents(arguments, dry_run=dry_run),
    "hub.memory.list_artifacts": lambda arguments,
    dry_run=False: _handle_hub_memory_list_artifacts(arguments, dry_run=dry_run),
    "hub.memory.get_artifact": lambda arguments,
    dry_run=False: _handle_hub_memory_get_artifact(arguments, dry_run=dry_run),
    "hub.memory.start_profile": lambda arguments,
    dry_run=False: _handle_hub_memory_start_profile(arguments, dry_run=dry_run),
    "hub.memory.stop_profile": lambda arguments,
    dry_run=False: _handle_hub_memory_stop_profile(arguments, dry_run=dry_run),
    "hub.memory.retry_profile": lambda arguments,
    dry_run=False: _handle_hub_memory_retry_profile(arguments, dry_run=dry_run),
    "hub.memory.publish_profile": lambda arguments,
    dry_run=False: _handle_hub_memory_publish_profile(arguments, dry_run=dry_run),
    "operations.list_contracts": lambda arguments,
    dry_run=False: _handle_operational_contracts(arguments, dry_run=dry_run),
    "operations.list_managed_targets": lambda arguments,
    dry_run=False: _handle_managed_targets(arguments, dry_run=dry_run),
    "operations.get_managed_target": lambda arguments,
    dry_run=False: _handle_get_managed_target(arguments, dry_run=dry_run),
    "operations.create_360log_snapshot": lambda arguments,
    dry_run=False: _handle_create_360log_snapshot(arguments, dry_run=dry_run),
    "operations.list_360log_snapshots": lambda arguments,
    dry_run=False: _handle_list_360log_snapshots(arguments, dry_run=dry_run),
    "operations.get_360log_snapshot": lambda arguments,
    dry_run=False: _handle_get_360log_snapshot(arguments, dry_run=dry_run),
}


def _collection_scope_digest(tool_id: str, arguments: Mapping[str, Any]) -> str:
    scope = {
        str(key): value
        for key, value in arguments.items()
        if key not in {"cursor", "limit", "offset", "_mcp_context"}
    }
    encoded = json.dumps(
        {"tool_id": tool_id, "scope": scope},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _collection_cursor(
    *, tool_id: str, arguments: Mapping[str, Any], offset: int, content_digest: str
) -> str:
    return encode_opaque_cursor(
        namespace=f"root_mcp.collection:{tool_id}", offset=offset,
        query=_collection_scope_digest(tool_id, arguments),
        field_mask=arguments.get("field_mask"), content_digest=content_digest,
    )


def _collection_offset(
    tool_id: str, arguments: Mapping[str, Any], *, content_digest: str | None = None
) -> int:
    explicit = arguments.get("offset")
    if explicit not in (None, "") and not arguments.get("cursor"):
        return max(0, int(explicit))
    cursor = str(arguments.get("cursor") or "").strip()
    if not cursor:
        return 0
    return decode_opaque_cursor(
        cursor, namespace=f"root_mcp.collection:{tool_id}",
        query=_collection_scope_digest(tool_id, arguments),
        field_mask=arguments.get("field_mask"), content_digest=content_digest,
    )


def _collection_handler_arguments(
    contract: RootMcpToolContract, arguments: dict[str, Any]
) -> tuple[dict[str, Any], int, int] | None:
    operation = contract.id.rsplit(".", 1)[-1].lower()
    if not operation.startswith(("list", "search", "query")) or not bool(
        contract.metadata.get("central_pagination")
    ):
        return None
    limit = max(1, min(int(arguments.get("limit") or _COLLECTION_PAGE_LIMIT), _COLLECTION_PAGE_MAX))
    offset = _collection_offset(contract.id, arguments)
    expanded = dict(arguments)
    # Legacy adapters expose one bounded generation. A stable fetch bound is
    # essential: changing it per page would change the cursor's content digest.
    if offset >= 1000:
        raise ValueError("legacy collection snapshot exhausted; use native pagination")
    expanded["limit"] = 1000
    expanded.pop("cursor", None)
    return expanded, offset, limit


def _bounded_collection_result(
    tool_id: str,
    arguments: Mapping[str, Any],
    result: Any,
    *,
    offset: int,
    limit: int,
) -> Any:
    values_for_digest = result if isinstance(result, list) else (
        next((result[name] for name in _COLLECTION_KEYS if isinstance(result.get(name), list)), [])
        if isinstance(result, dict) else []
    )
    content_digest = "sha256:" + hashlib.sha256(json.dumps(
        values_for_digest[:1000], sort_keys=True, separators=(",", ":"), default=str,
    ).encode("utf-8")).hexdigest()
    # Validate against this source generation, not only a client-supplied hash.
    _collection_offset(tool_id, arguments, content_digest=content_digest)
    if isinstance(result, list):
        values = list(result[:1000])
        page = values[offset : offset + limit]
        has_more = offset + len(page) < len(values)
        return {
            "items": page,
            "page": {
                "count": len(page),
                "limit": limit,
                "offset": offset,
                "has_more": has_more,
                "digest": content_digest,
                "source_limit_reached": len(values_for_digest) >= 1000,
                "next_cursor": _collection_cursor(
                    tool_id=tool_id, arguments=arguments, offset=offset + len(page), content_digest=content_digest
                )
                if has_more
                else None,
            },
        }
    if not isinstance(result, dict):
        return result
    key = next(
        (name for name in _COLLECTION_KEYS if isinstance(result.get(name), list)),
        None,
    )
    if key is None:
        return result
    values = list((result.get(key) or [])[:1000])
    page = values[offset : offset + limit]
    has_more = offset + len(page) < len(values)
    return {
        **result,
        key: page,
        "page": {
            "field": key,
            "count": len(page),
            "limit": limit,
            "offset": offset,
            "has_more": has_more,
            "digest": content_digest,
            "source_limit_reached": len(values_for_digest) >= 1000,
            "next_cursor": _collection_cursor(
                tool_id=tool_id, arguments=arguments, offset=offset + len(page), content_digest=content_digest
            )
            if has_more
            else None,
        },
    }


def _result_summary(result: Any) -> dict[str, Any]:
    measurement = measure_output(result)
    if isinstance(result, dict):
        keys = sorted(str(key) for key in result.keys())[:12]
        return {"kind": "object", "keys": keys, **measurement}
    if isinstance(result, list):
        return {"kind": "list", "length": len(result), **measurement}
    return {"kind": type(result).__name__, **measurement}


def _descriptive_cache_key(
    tool_id: str,
    arguments: dict[str, Any],
    scope: dict[str, Any],
    auth_context: dict[str, Any] | None,
) -> str:
    auth_scope = auth_context.get("scope") if isinstance(auth_context, dict) else None
    auth_subnet = (
        auth_context.get("subnet_id") if isinstance(auth_context, dict) else None
    )
    payload = {
        "tool_id": str(tool_id or "").strip(),
        "arguments": arguments,
        "scope": scope,
        "auth_scope": auth_scope,
        "auth_subnet": auth_subnet,
    }
    try:
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    except Exception:
        return str(payload)


def _read_descriptive_cache(key: str) -> Any | None:
    if _DESCRIPTIVE_TOOL_CACHE_TTL_S <= 0:
        return None
    now = time.monotonic()
    with _DESCRIPTIVE_TOOL_CACHE_LOCK:
        item = _DESCRIPTIVE_TOOL_CACHE.get(key)
        if not item:
            return None
        stored_at, result = item
        if now - stored_at > _DESCRIPTIVE_TOOL_CACHE_TTL_S:
            _DESCRIPTIVE_TOOL_CACHE.pop(key, None)
            return None
        return deepcopy(result)


def _write_descriptive_cache(key: str, result: Any) -> None:
    if _DESCRIPTIVE_TOOL_CACHE_TTL_S <= 0:
        return
    now = time.monotonic()
    with _DESCRIPTIVE_TOOL_CACHE_LOCK:
        _DESCRIPTIVE_TOOL_CACHE[key] = (now, deepcopy(result))
        if len(_DESCRIPTIVE_TOOL_CACHE) > _DESCRIPTIVE_TOOL_CACHE_MAX:
            cutoff = now - max(_DESCRIPTIVE_TOOL_CACHE_TTL_S, 1.0)
            stale = [
                item_key
                for item_key, (stored_at, _) in _DESCRIPTIVE_TOOL_CACHE.items()
                if stored_at < cutoff
            ]
            for item_key in stale:
                _DESCRIPTIVE_TOOL_CACHE.pop(item_key, None)
            while len(_DESCRIPTIVE_TOOL_CACHE) > _DESCRIPTIVE_TOOL_CACHE_MAX:
                try:
                    _DESCRIPTIVE_TOOL_CACHE.pop(next(iter(_DESCRIPTIVE_TOOL_CACHE)))
                except StopIteration:
                    break


def _nested_mapping(value: Any, *keys: str) -> dict[str, Any]:
    current: Any = value
    for key in keys:
        if not isinstance(current, dict):
            return {}
        current = current.get(key)
    return dict(current) if isinstance(current, dict) else {}


def _profile_ops_meta(
    tool_id: str, *, arguments: dict[str, Any], result: Any
) -> dict[str, Any]:
    token = str(tool_id or "").strip()
    if token != "hub.memory_profile_report.ingest" and not token.startswith(
        "hub.memory."
    ):
        return {}

    payload: dict[str, Any] = {"plane": "profile_ops"}
    if token == "hub.memory_profile_report.ingest":
        payload["action"] = "report_ingest"
        payload["session_id"] = str(arguments.get("session_id") or "").strip() or None
        payload["profile_mode"] = (
            str(arguments.get("profile_mode") or "").strip() or None
        )
        payload["artifact_id"] = str(arguments.get("artifact_id") or "").strip() or None
        return {key: value for key, value in payload.items() if value is not None}

    payload["action"] = token.removeprefix("hub.memory.")
    session_id = str(arguments.get("session_id") or "").strip() or None
    artifact_id = str(arguments.get("artifact_id") or "").strip() or None
    profile_mode = str(arguments.get("profile_mode") or "").strip() or None

    direct_session = _nested_mapping(result, "session")
    control_session = _nested_mapping(result, "profile", "control", "session")
    if not session_id:
        session_id = (
            str(
                control_session.get("session_id")
                or direct_session.get("session_id")
                or result.get("session_id")
                or ""
            ).strip()
            or None
        )
    if not profile_mode:
        profile_mode = (
            str(
                control_session.get("profile_mode")
                or direct_session.get("profile_mode")
                or ""
            ).strip()
            or None
        )
    if not artifact_id:
        artifact = _nested_mapping(result, "artifact")
        artifact_id = str(artifact.get("artifact_id") or "").strip() or None

    publish_state = (
        str(
            _nested_mapping(result, "profile", "control", "session").get(
                "publish_state"
            )
            or ""
        ).strip()
        or None
    )
    retry_of_session_id = (
        str(
            _nested_mapping(result, "profile", "control").get("retry_of_session_id")
            or ""
        ).strip()
        or None
    )

    payload["session_id"] = session_id
    payload["artifact_id"] = artifact_id
    payload["profile_mode"] = profile_mode
    payload["publish_state"] = publish_state
    payload["retry_of_session_id"] = retry_of_session_id
    return {key: value for key, value in payload.items() if value is not None}


def _redactions_for_tool(tool_id: str) -> list[str]:
    token = str(tool_id or "").strip()
    if token == "applications.issue_trial_access":
        return ["result.trial_access.link"]
    if token == "applications.release_links.issue":
        return ["result.link"]
    if token in {"applications.release_links.plan_install", "applications.resolve_trial_link", "applications.plan_trial_link_install"}:
        return ["arguments.link"]
    if token == "applications.setup.credential":
        return ["arguments.value"]
    if token in {"hub.issue_access_token", "root.access_tokens.issue"}:
        return ["result.access_token"]
    if token in {"hub.issue_mcp_session", "root.mcp_sessions.issue"}:
        return ["result.access_token"]
    return []


def _execution_adapter_for_tool(tool_id: str) -> str:
    token = str(tool_id or "").strip()
    if token.startswith("companion."):
        return "companion_control.semantic_adapter"
    if token in {
        "hub.get_status",
        "hub.get_runtime_summary",
        "hub.get_operational_surface",
    }:
        return "root.control_report_projection"
    if token == "hub.get_activity_log":
        return "root.audit_projection.activity"
    if token == "hub.get_capability_usage_summary":
        return "root.audit_projection.capability_usage"
    if token == "hub.get_logs":
        return "infra_access.local_process.logs"
    if token == "hub.run_healthchecks":
        return "infra_access.local_process.healthchecks"
    if token == "hub.restart_service":
        return "infra_access.local_process.service_restart"
    if token == "hub.run_allowed_tests":
        return "infra_access.local_process.pytest"
    if token == "hub.get_test_results":
        return "infra_access.local_process.test_results"
    if token == "hub.deploy_ref":
        return "infra_access.local_process.deploy_ref"
    if token == "hub.rollback_last_test_deploy":
        return "infra_access.local_process.rollback"
    if token == "hub.issue_access_token":
        return "root.access_token_issuer"
    if token == "hub.list_access_tokens":
        return "root.access_token_registry"
    if token == "hub.revoke_access_token":
        return "root.access_token_revocation"
    if token == "hub.issue_mcp_session":
        return "root.mcp_session_issuer"
    if token == "hub.list_mcp_sessions":
        return "root.mcp_session_registry"
    if token == "hub.revoke_mcp_session":
        return "root.mcp_session_revocation"
    if token == "hub.memory.get_status":
        return "root.memory_profile_projection.status"
    if token == "hub.memory.list_sessions":
        return "root.memory_profile_projection.sessions"
    if token == "hub.memory.get_session":
        return "root.memory_profile_projection.session"
    if token == "hub.memory.list_incidents":
        return "root.memory_profile_projection.incidents"
    if token == "hub.memory.list_artifacts":
        return "root.memory_profile_projection.artifacts"
    if token == "hub.memory.get_artifact":
        return "root.memory_profile_projection.artifact"
    if token == "hub.memory.start_profile":
        return "profile_ops.local_process.start"
    if token == "hub.memory.stop_profile":
        return "profile_ops.local_process.stop"
    if token == "hub.memory.retry_profile":
        return "profile_ops.local_process.retry"
    if token == "hub.memory.publish_profile":
        return "profile_ops.local_process.publish"
    if token.startswith("skill_factory."):
        return "root.skill_factory_queue"
    if token.startswith("nlu_authoring."):
        return "nlu_authoring.context"
    if token.startswith("adaos_dev."):
        return "adaos_dev.descriptor_registry"
    if token.startswith("builder.source_recovery."):
        return "adaos_dev.builder_source_recovery"
    if token.startswith("applications.development."):
        return "sdk.builder.applications"
    if token.startswith("applications."):
        return "sdk.applications"
    if token.startswith("dev_ticket."):
        return "adaos_dev.dev_ticket_store"
    if token.startswith("development_feedback."):
        return "adaos_dev.development_feedback_store"
    if token.startswith("development."):
        return "root.descriptor_registry"
    if token.startswith("operations."):
        if "360log" in token:
            return "root.diag360_snapshot_store"
        return "root.managed_target_registry"
    return "root.local_handler"


def _should_audit_tool(tool_id: str) -> bool:
    token = str(tool_id or "").strip()
    # These tools project the audit log itself; auditing every read causes
    # observability polling to continually grow the same file it scans.
    return token not in {
        "hub.get_activity_log",
        "hub.get_capability_usage_summary",
        "development.get_mcp_output_profile",
    }


def _trace_meta(
    *,
    tool_id: str,
    contract: RootMcpToolContract | None,
    arguments: dict[str, Any],
    scope_meta: dict[str, Any],
    policy_decision: Any,
    routing_mode: str,
    result: Any | None = None,
    result_summary: dict[str, Any] | None = None,
    error_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    policy_meta = policy_decision.to_meta() if policy_decision is not None else {}
    return {
        "request": {
            "argument_keys": sorted(str(key) for key in arguments.keys())[:20],
            "target_id": str(arguments.get("target_id") or "").strip() or None,
            "scope": dict(scope_meta),
        },
        "policy": {
            "decision": str(
                (
                    policy_decision.policy_decision
                    if policy_decision is not None
                    else "allow"
                )
                or "allow"
            ),
            "required_capability": policy_meta.get("required_capability"),
            "grant_source": policy_meta.get("grant_source"),
        },
        "routing": {
            "mode": routing_mode,
            "surface": contract.surface.value
            if contract is not None
            else RootMcpSurface.DEVELOPMENT.value,
            "published_by": (
                contract.metadata.get("published_by") if contract is not None else None
            ),
            "target_environment": policy_meta.get("target_environment"),
            "target_zone": policy_meta.get("target_zone"),
            "target_execution_mode": policy_meta.get("target_execution_mode"),
        },
        "result": dict(result_summary or {}),
        "error": dict(error_summary or {}),
        "redactions": _redactions_for_tool(tool_id),
        "profile_ops": _profile_ops_meta(tool_id, arguments=arguments, result=result),
    }


def invoke_tool(
    tool_id: str,
    *,
    arguments: dict[str, Any] | None = None,
    request_id: str | None = None,
    trace_id: str | None = None,
    actor: str,
    auth_method: str,
    dry_run: bool = False,
    scope: dict[str, Any] | None = None,
    auth_context: dict[str, Any] | None = None,
) -> RootMcpResponseEnvelope:
    started_at = _iso_now()
    started_monotonic = time.perf_counter()
    effective_request_id = str(request_id or new_id())
    effective_trace_id = str(trace_id or new_id())
    tool_token = str(tool_id or "").strip()
    contract = get_tool_contract(tool_token)
    payload_arguments = dict(arguments or {})
    scope_meta = dict(scope or {})
    policy_decision = None
    routing_mode = _execution_adapter_for_tool(tool_token)

    if contract is None:
        response = RootMcpResponseEnvelope(
            request_id=effective_request_id,
            trace_id=effective_trace_id,
            tool_id=tool_token or "unknown",
            surface=RootMcpSurface.DEVELOPMENT,
            ok=False,
            status="error",
            dry_run=bool(dry_run),
            error=RootMcpError(
                code="tool_not_found", message=f"Unknown MCP tool '{tool_token}'."
            ),
            meta=scope_meta,
        )
    else:
        # A discovery target selects a descriptive view, not one command at
        # that target. Admit the discovery capability here; the view itself
        # checks the selected scope/current owner and shares that observation.
        # Do not attach an unrelated target's unfiltered surface as policy
        # metadata to an otherwise filtered discovery response.
        policy_arguments = ({} if contract.id in _TARGET_DISCOVERY_CONTRACTS else payload_arguments)
        policy_decision = evaluate_tool_access(
            contract,
            arguments=policy_arguments,
            actor=actor,
            auth_method=auth_method,
            scope=scope_meta,
            auth_context=auth_context,
        )

        if not policy_decision.allowed:
            trace = _trace_meta(
                tool_id=contract.id,
                contract=contract,
                arguments=payload_arguments,
                scope_meta=scope_meta,
                policy_decision=policy_decision,
                routing_mode=routing_mode,
                error_summary={"code": policy_decision.code},
            )
            response = RootMcpResponseEnvelope(
                request_id=effective_request_id,
                trace_id=effective_trace_id,
                tool_id=contract.id,
                surface=contract.surface,
                ok=False,
                status="error",
                dry_run=bool(dry_run),
                error=RootMcpError(
                    code=policy_decision.code, message=policy_decision.message
                ),
                meta={
                    **scope_meta,
                    **policy_decision.to_meta(),
                    "trace": trace,
                    "redactions": _redactions_for_tool(contract.id),
                },
            )
        elif contract.availability is not RootMcpAvailability.ENABLED:
            trace = _trace_meta(
                tool_id=contract.id,
                contract=contract,
                arguments=payload_arguments,
                scope_meta=scope_meta,
                policy_decision=policy_decision,
                routing_mode=routing_mode,
                error_summary={
                    "code": "tool_not_available",
                    "availability": contract.availability.value,
                },
            )
            response = RootMcpResponseEnvelope(
                request_id=effective_request_id,
                trace_id=effective_trace_id,
                tool_id=contract.id,
                surface=contract.surface,
                ok=False,
                status="error",
                dry_run=bool(dry_run),
                error=RootMcpError(
                    code="tool_not_available",
                    message=f"Tool '{contract.id}' is declared but not executable yet.",
                    details={"availability": contract.availability.value},
                ),
                meta={
                    "availability": contract.availability.value,
                    **scope_meta,
                    **policy_decision.to_meta(),
                    "trace": trace,
                    "redactions": _redactions_for_tool(contract.id),
                },
            )
        else:
            handler = _HANDLERS.get(contract.id)
            if handler is None:
                trace = _trace_meta(
                    tool_id=contract.id,
                    contract=contract,
                    arguments=payload_arguments,
                    scope_meta=scope_meta,
                    policy_decision=policy_decision,
                    routing_mode=routing_mode,
                    error_summary={"code": "handler_missing"},
                )
                response = RootMcpResponseEnvelope(
                    request_id=effective_request_id,
                    trace_id=effective_trace_id,
                    tool_id=contract.id,
                    surface=contract.surface,
                    ok=False,
                    status="error",
                    dry_run=bool(dry_run),
                    error=RootMcpError(
                        code="handler_missing",
                        message=f"No handler is registered for '{contract.id}'.",
                    ),
                    meta={
                        **scope_meta,
                        **policy_decision.to_meta(),
                        "trace": trace,
                        "redactions": _redactions_for_tool(contract.id),
                    },
                )
            else:
                try:
                    cache_key = ""
                    cache_hit = False
                    collection_request = _collection_handler_arguments(
                        contract, payload_arguments
                    )
                    if bool(dry_run) and contract.id in _DESCRIPTIVE_TOOL_IDS:
                        cache_key = _descriptive_cache_key(
                            contract.id, payload_arguments, scope_meta, auth_context
                        )
                        cached_result = _read_descriptive_cache(cache_key)
                        if cached_result is not None:
                            result = cached_result
                            cache_hit = True
                        else:
                            handler_arguments = (
                                dict(collection_request[0])
                                if collection_request is not None
                                else dict(payload_arguments)
                            )
                            handler_arguments["_mcp_context"] = {
                                "request_id": effective_request_id,
                                "trace_id": effective_trace_id,
                                "actor": actor,
                                "auth_method": auth_method,
                                "scope": scope_meta,
                                "auth_context": dict(auth_context or {}),
                            }
                            from .registry_read import verified_registry_ingress

                            with verified_registry_ingress(
                                contract, policy_decision, actor=actor, auth_method=auth_method,
                                arguments=payload_arguments, scope=scope_meta, auth_context=auth_context,
                            ):
                                result = handler(handler_arguments, dry_run=bool(dry_run))
                            if collection_request is not None:
                                result = _bounded_collection_result(
                                    contract.id,
                                    payload_arguments,
                                    result,
                                    offset=collection_request[1],
                                    limit=collection_request[2],
                                )
                            _write_descriptive_cache(cache_key, result)
                    else:
                        handler_arguments = (
                            dict(collection_request[0])
                            if collection_request is not None
                            else dict(payload_arguments)
                        )
                        handler_arguments["_mcp_context"] = {
                            "request_id": effective_request_id,
                            "trace_id": effective_trace_id,
                            "actor": actor,
                            "auth_method": auth_method,
                            "scope": scope_meta,
                            "auth_context": dict(auth_context or {}),
                        }
                        from .registry_read import verified_registry_ingress

                        with verified_registry_ingress(
                            contract, policy_decision, actor=actor, auth_method=auth_method,
                            arguments=payload_arguments, scope=scope_meta, auth_context=auth_context,
                        ):
                            result = handler(handler_arguments, dry_run=bool(dry_run))
                        if collection_request is not None:
                            result = _bounded_collection_result(
                                contract.id,
                                payload_arguments,
                                result,
                                offset=collection_request[1],
                                limit=collection_request[2],
                            )
                    summary = _result_summary(result)
                    trace = _trace_meta(
                        tool_id=contract.id,
                        contract=contract,
                        arguments=payload_arguments,
                        scope_meta=scope_meta,
                        policy_decision=policy_decision,
                        routing_mode=routing_mode,
                        result=result,
                        result_summary=summary,
                    )
                    response = RootMcpResponseEnvelope(
                        request_id=effective_request_id,
                        trace_id=effective_trace_id,
                        tool_id=contract.id,
                        surface=contract.surface,
                        ok=True,
                        status="ok",
                        dry_run=bool(dry_run),
                        result=result,
                        meta={
                            "availability": contract.availability.value,
                            "required_capability": contract.required_capability,
                            "stability": contract.stability,
                            "routing_mode": routing_mode,
                            **scope_meta,
                            **policy_decision.to_meta(),
                            "cache": {"descriptive_tool": True, "hit": True}
                            if cache_hit
                            else {"descriptive_tool": True, "hit": False}
                            if cache_key
                            else {},
                            "trace": trace,
                            "redactions": _redactions_for_tool(contract.id),
                        },
                    )
                except KeyError as exc:
                    missing = str(exc).strip("'")
                    trace = _trace_meta(
                        tool_id=contract.id,
                        contract=contract,
                        arguments=payload_arguments,
                        scope_meta=scope_meta,
                        policy_decision=policy_decision,
                        routing_mode=routing_mode,
                        error_summary={"code": "not_found", "missing": missing},
                    )
                    response = RootMcpResponseEnvelope(
                        request_id=effective_request_id,
                        trace_id=effective_trace_id,
                        tool_id=contract.id,
                        surface=contract.surface,
                        ok=False,
                        status="error",
                        dry_run=bool(dry_run),
                        error=RootMcpError(
                            code="not_found",
                            message=f"Requested MCP object '{missing}' was not found.",
                        ),
                        meta={
                            **scope_meta,
                            **policy_decision.to_meta(),
                            "trace": trace,
                            "redactions": _redactions_for_tool(contract.id),
                        },
                    )
                except RootMcpToolError as exc:
                    trace = _trace_meta(
                        tool_id=contract.id,
                        contract=contract,
                        arguments=payload_arguments,
                        scope_meta=scope_meta,
                        policy_decision=policy_decision,
                        routing_mode=routing_mode,
                        error_summary={"code": exc.code},
                    )
                    response = RootMcpResponseEnvelope(
                        request_id=effective_request_id,
                        trace_id=effective_trace_id,
                        tool_id=contract.id,
                        surface=contract.surface,
                        ok=False,
                        status="error",
                        dry_run=bool(dry_run),
                        error=RootMcpError(
                            code=exc.code,
                            message=str(exc),
                            details=exc.details,
                        ),
                        meta={
                            **scope_meta,
                            **policy_decision.to_meta(),
                            "trace": trace,
                            "redactions": _redactions_for_tool(contract.id),
                        },
                    )
                except ValueError as exc:
                    trace = _trace_meta(
                        tool_id=contract.id,
                        contract=contract,
                        arguments=payload_arguments,
                        scope_meta=scope_meta,
                        policy_decision=policy_decision,
                        routing_mode=routing_mode,
                        error_summary={"code": "invalid_request"},
                    )
                    response = RootMcpResponseEnvelope(
                        request_id=effective_request_id,
                        trace_id=effective_trace_id,
                        tool_id=contract.id,
                        surface=contract.surface,
                        ok=False,
                        status="error",
                        dry_run=bool(dry_run),
                        error=RootMcpError(
                            code="invalid_request",
                            message=str(exc)
                            or f"Invalid arguments for '{contract.id}'.",
                        ),
                        meta={
                            **scope_meta,
                            **policy_decision.to_meta(),
                            "trace": trace,
                            "redactions": _redactions_for_tool(contract.id),
                        },
                    )
                except Exception as exc:
                    trace = _trace_meta(
                        tool_id=contract.id,
                        contract=contract,
                        arguments=payload_arguments,
                        scope_meta=scope_meta,
                        policy_decision=policy_decision,
                        routing_mode=routing_mode,
                        error_summary={"code": "execution_failed"},
                    )
                    response = RootMcpResponseEnvelope(
                        request_id=effective_request_id,
                        trace_id=effective_trace_id,
                        tool_id=contract.id,
                        surface=contract.surface,
                        ok=False,
                        status="error",
                        dry_run=bool(dry_run),
                        error=RootMcpError(
                            code="execution_failed",
                            message=f"Tool '{contract.id}' failed during execution.",
                            details={"error": str(exc)},
                        ),
                        meta={
                            **scope_meta,
                            **policy_decision.to_meta(),
                            "trace": trace,
                            "redactions": _redactions_for_tool(contract.id),
                        },
                    )

    target_id = str(payload_arguments.get("target_id") or "").strip() or None
    audit_trace = (
        dict(response.meta.get("trace") or {})
        if isinstance(response.meta.get("trace"), dict)
        else {}
    )
    profile_ops = (
        dict(audit_trace.get("profile_ops") or {})
        if isinstance(audit_trace.get("profile_ops"), dict)
        else {}
    )
    if _should_audit_tool(response.tool_id):
        audit_summary = _result_summary(response.result) if response.ok else {}
        audit_summary["latency_ms"] = round(
            max(0.0, (time.perf_counter() - started_monotonic) * 1000.0), 3
        )
        cache_meta = response.meta.get("cache") if isinstance(response.meta, dict) else None
        if isinstance(cache_meta, dict) and isinstance(cache_meta.get("hit"), bool):
            audit_summary["cache_hit"] = bool(cache_meta.get("hit"))
        event = RootMcpAuditEvent(
            event_id=new_id(),
            request_id=response.request_id,
            trace_id=response.trace_id,
            tool_id=response.tool_id,
            surface=response.surface,
            actor=actor,
            auth_method=auth_method,
            capability=(contract.required_capability if contract else None),
            target_id=target_id,
            policy_decision=policy_decision.policy_decision
            if policy_decision is not None
            else "allow",
            execution_adapter=_execution_adapter_for_tool(response.tool_id),
            dry_run=bool(dry_run),
            status=response.status,
            started_at=started_at,
            finished_at=_iso_now(),
            result_summary=audit_summary,
            error=(response.error.to_dict() if response.error else {}),
            redactions=_redactions_for_tool(response.tool_id),
            meta={
                "tool_availability": contract.availability.value
                if contract
                else "missing",
                **scope_meta,
                **(policy_decision.to_meta() if policy_decision is not None else {}),
                "trace": audit_trace,
                "profile_ops": profile_ops,
            },
        )
        append_audit_event(event)
        response.audit_event_id = event.event_id
    return response


__all__ = [
    "foundation_snapshot",
    "get_descriptor",
    "get_managed_target",
    "get_target_operational_timeline",
    "get_tool_contract",
    "invoke_tool",
    "list_descriptor_registry",
    "list_managed_targets",
    "list_tool_contracts",
    "recent_audit_events",
]
