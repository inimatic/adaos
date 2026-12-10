"""Typed SDK reads for stable subnet node descriptor resources."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Literal, Required, TypedDict

from adaos.ports.resource_registry import (
    DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS,
    DEFAULT_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_CURSOR_LENGTH,
    MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_PAGE_ITEMS,
)
from adaos.sdk._registry_read import (
    DEFAULT_REGISTRY_READ,
    RegistryCutInput,
    RegistryReadError,
    RegistryReadInput,
    call_skill_registry_tool,
    registry_cut_payload,
    registry_read_payload,
)
from adaos.sdk.core._ctx import require_ctx
from adaos.sdk.core.contracts import public_contract
from adaos.services.registry.subnet_node_registry_read import subnet_node_registry_read_profile
from adaos.services.policy.skill_capabilities import require_skill_capability


class SubnetNodeDescriptor(TypedDict):
    node_id: Annotated[str, {"minLength": 1, "maxLength": 300}]
    subnet_id: Annotated[str, {"minLength": 1, "maxLength": 128}]
    roles: list[str]
    hostname: str | None


class SubnetNodePageMetadata(TypedDict):
    limit: Annotated[int, {"minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}]
    returned: Annotated[int, {"minimum": 0, "maximum": MAX_REGISTRY_PAGE_ITEMS}]
    has_more: bool
    next_cursor: Annotated[str | None, {"maxLength": MAX_REGISTRY_CURSOR_LENGTH}]
    consistency: Literal["current"]
    read_mode: Literal["current", "at_least", "exact"]
    cut: RegistryCutInput


class SubnetNodeEntryMetadata(TypedDict):
    resource_ref: str
    resource_revision: Annotated[int, {"minimum": 1}]
    consistency: Literal["current"]
    read_mode: Literal["current", "at_least", "exact"]
    cut: RegistryCutInput


class SubnetNodeChange(TypedDict):
    event_ref: str
    resource_ref: str
    kind: Literal["upsert", "remove"]
    revision: Annotated[int | None, {"minimum": 1}]


class SubnetNodeCatalogPageResult(TypedDict):
    nodes: Annotated[list[SubnetNodeDescriptor], {"maxItems": MAX_REGISTRY_PAGE_ITEMS}]
    page: SubnetNodePageMetadata


class SubnetNodeCatalogEntryResult(TypedDict):
    node: SubnetNodeDescriptor
    registry: SubnetNodeEntryMetadata


class SubnetNodeChangesResult(TypedDict):
    after: RegistryCutInput
    next_cut: RegistryCutInput
    changes: Annotated[list[SubnetNodeChange], {"maxItems": MAX_REGISTRY_CHANGE_BATCH_ITEMS}]
    has_more: bool


class SubnetNodeCatalogPageEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: SubnetNodeCatalogPageResult
    error: RegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


class SubnetNodeCatalogEntryEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: SubnetNodeCatalogEntryResult
    error: RegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


class SubnetNodeChangesEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: SubnetNodeChangesResult
    error: RegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


def _call_subnet_node_registry_tool(
    tool_id: str, *, arguments: Mapping[str, Any]
) -> dict[str, Any]:
    return call_skill_registry_tool(
        tool_id,
        arguments=arguments,
        capability="subnet.nodes.read",
        capability_profile="SubnetObserver",
        context_name="sdk.subnet_nodes",
        context_loader=require_ctx,
        capability_checker=require_skill_capability,
    )


@public_contract(
    capabilities=("subnet.nodes.read",),
    effects=("root_control_plane_read",),
    errors=(
        "registry_resync_required",
        "registry_read_unsupported",
        "subnet_node_registry_unavailable",
        "invalid_request",
        "forbidden",
    ),
    boundedness={"kind": "bounded_page", "maximum_items": MAX_REGISTRY_PAGE_ITEMS},
    pagination={"supported": True, "arguments": ["limit", "cursor"], "cursor": "opaque"},
    stability="beta",
    since="1.5.0",
    runtime_support={"registry_read_profile": subnet_node_registry_read_profile(), "registry_operation": "query"},
)
def read_subnet_node_catalog_page(
    *,
    read: Annotated[
        RegistryReadInput,
        {
            "description": "Optional read guarantee; omission requests current data.",
            "default": {"mode": "current"},
        },
    ] = DEFAULT_REGISTRY_READ,
    limit: Annotated[int, {"minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}] = DEFAULT_REGISTRY_PAGE_ITEMS,
    cursor: Annotated[str | None, {"maxLength": MAX_REGISTRY_CURSOR_LENGTH}] = None,
) -> SubnetNodeCatalogPageEnvelope:
    """Read one bounded page of stable node descriptors from the local subnet."""
    if type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_PAGE_ITEMS:
        raise ValueError(
            f"limit must be an integer from 1 through {MAX_REGISTRY_PAGE_ITEMS}"
        )
    if cursor is not None and (
        not isinstance(cursor, str) or len(cursor) > MAX_REGISTRY_CURSOR_LENGTH
    ):
        raise ValueError(
            f"cursor must be an opaque string of at most {MAX_REGISTRY_CURSOR_LENGTH} characters"
        )
    arguments: dict[str, Any] = {
        "read": registry_read_payload(read),
        "limit": limit,
    }
    if cursor is not None:
        arguments["cursor"] = cursor
    return _call_subnet_node_registry_tool("subnet.nodes.list", arguments=arguments)


@public_contract(
    capabilities=("subnet.nodes.read",),
    effects=("root_control_plane_read",),
    errors=(
        "registry_resync_required",
        "registry_read_unsupported",
        "subnet_node_registry_unavailable",
        "not_found",
        "invalid_request",
        "forbidden",
    ),
    boundedness={"kind": "single_result"},
    pagination={"supported": False, "arguments": []},
    stability="beta",
    since="1.5.0",
    runtime_support={"registry_read_profile": subnet_node_registry_read_profile(), "registry_operation": "get"},
)
def read_subnet_node_catalog_entry(
    node_id: Annotated[str, {"minLength": 1, "maxLength": 300}],
    *,
    read: Annotated[
        RegistryReadInput,
        {
            "description": "Optional read guarantee; omission requests current data.",
            "default": {"mode": "current"},
        },
    ] = DEFAULT_REGISTRY_READ,
) -> SubnetNodeCatalogEntryEnvelope:
    """Read one stable node descriptor by ID inside the local subnet."""
    if not isinstance(node_id, str) or not node_id.strip() or len(node_id.strip()) > 300:
        raise ValueError("node_id must be a nonblank string of at most 300 characters")
    return _call_subnet_node_registry_tool(
        "subnet.nodes.show",
        arguments={
            "node_id": node_id.strip(),
            "read": registry_read_payload(read),
        },
    )


@public_contract(
    capabilities=("subnet.nodes.read",),
    effects=("root_control_plane_read",),
    errors=(
        "registry_resync_required",
        "subnet_node_registry_unavailable",
        "invalid_request",
        "forbidden",
    ),
    boundedness={"kind": "bounded_batch", "maximum_items": MAX_REGISTRY_CHANGE_BATCH_ITEMS},
    pagination={"supported": True, "arguments": ["after", "limit"], "cursor": "cut"},
    stability="beta",
    since="1.5.0",
    runtime_support={"registry_read_profile": subnet_node_registry_read_profile(), "registry_operation": "changes"},
)
def read_subnet_node_changes(
    after: RegistryCutInput,
    *,
    limit: Annotated[int, {"minimum": 1, "maximum": MAX_REGISTRY_CHANGE_BATCH_ITEMS}] = DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS,
) -> SubnetNodeChangesEnvelope:
    """Read bounded descriptor invalidations after a prior page cut."""
    if type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_CHANGE_BATCH_ITEMS:
        raise ValueError(
            f"limit must be an integer from 1 through {MAX_REGISTRY_CHANGE_BATCH_ITEMS}"
        )
    return _call_subnet_node_registry_tool(
        "subnet.nodes.changes",
        arguments={"after": registry_cut_payload(after), "limit": limit},
    )


__all__ = [
    "read_subnet_node_catalog_entry",
    "read_subnet_node_catalog_page",
    "read_subnet_node_changes",
]
