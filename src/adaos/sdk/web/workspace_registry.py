"""Bounded Workspace descriptor reads for a verified local Desktop caller."""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated, Any, Literal, TypedDict

from adaos.domain.personalization_access import ScopeRef
from adaos.ports.resource_registry import (
    DEFAULT_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_CURSOR_LENGTH,
    MAX_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_RESOURCE_REF_LENGTH,
    RegistryCursorCodec,
    RegistryPage,
    RegistryReadConstraint,
    RegistryReadStatus,
)
from adaos.sdk._registry_read import RegistryCutInput, RegistryReadInput
from adaos.sdk.core.contracts import public_contract
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.workspaces.registry_read import WorkspaceRegistryReadProvider, workspace_registry_read_profile


class WorkspaceDescriptorValue(TypedDict):
    id: str
    title: str
    created_at: int
    kind: str
    home_scenario: str
    source_mode: str


class WorkspaceDescriptorRecord(TypedDict):
    resource_ref: str
    revision: str
    value: WorkspaceDescriptorValue


class WorkspaceRegistryPage(TypedDict):
    schema: Literal["adaos.workspace.registry.page.v1"]
    profile: dict[str, Any]
    status: RegistryReadStatus
    cut: RegistryCutInput | None
    records: Annotated[list[WorkspaceDescriptorRecord], {"maxItems": MAX_REGISTRY_PAGE_ITEMS}]
    next_cursor: Annotated[str | None, {"maxLength": MAX_REGISTRY_CURSOR_LENGTH}]
    reason_code: str | None
    position: int | None


def _payload(page: RegistryPage) -> WorkspaceRegistryPage:
    result = asdict(page)
    result["records"] = list(result["records"])
    return {"schema": "adaos.workspace.registry.page.v1", "profile": workspace_registry_read_profile(), **result}


def _provider() -> WorkspaceRegistryReadProvider | RegistryPage:
    """Map only the already verified local Desktop-subnet caller.

    A skill/Application invocation permission is not a Desktop catalog
    entitlement. Root MCP/service/device identities and narrower or absent
    effective scopes are intentionally unqualified by this first adapter.
    """
    from adaos.services.node_config import load_config
    from adaos.services.personalization_runtime import current_subnet_id
    from adaos.services.policy.caller import current_caller, current_caller_scope
    from adaos.services.policy.invocation import current_envelope
    from adaos.services.root_mcp.opaque_cursor import encode_opaque_cursor, decode_opaque_cursor

    actor = current_caller()
    if actor is None or actor.kind not in {"user", "session"} or current_envelope() is not None:
        return RegistryPage("denied", reason_code="registry_scope_denied")
    try:
        scope = ScopeRef("subnet", current_subnet_id())
        if current_caller_scope() != scope:
            return RegistryPage("denied", reason_code="registry_scope_denied")
        if str(getattr(load_config(), "role", "")).strip().lower() != "hub":
            return RegistryPage("unsupported", reason_code="registry_local_hub_required")
        return WorkspaceRegistryReadProvider(
            principal=DesktopPrincipal(actor, actor.id if actor.kind == "session" else None),
            scope=scope,
            policy=DesktopAccessService(subnet_id=scope.id),
            cursor_codec=RegistryCursorCodec(encode_opaque_cursor, decode_opaque_cursor),
        )
    except (OSError, RuntimeError, ValueError):
        return RegistryPage("unavailable", reason_code="registry_owner_unavailable")


_RUNTIME_SUPPORT = {
    "registry_read_profile": workspace_registry_read_profile(),
    "sdk_ingress": "verified_local_desktop_subnet",
    "application_invocation_mapping": "unsupported",
    "root_mcp_personalization_mapping": "unsupported",
}


@public_contract(
    permissions=("workspace.read",),
    effects=("desktop_registry_read",),
    errors=("registry_scope_denied", "registry_visibility_changed", "registry_cut_changed",
            "registry_cursor_mismatch", "registry_owner_unavailable", "registry_policy_unavailable",
            "registry_query_invalid", "registry_at_least_unsupported", "registry_retained_snapshot_unavailable",
            "registry_local_hub_required"),
    boundedness={"kind": "bounded_page", "maximum_items": MAX_REGISTRY_PAGE_ITEMS},
    pagination={"supported": True, "arguments": ["limit", "cursor"], "cursor": "opaque"},
    stability="experimental",
    runtime_support=_RUNTIME_SUPPORT,
)
def webspace_registry_query(
    *,
    limit: Annotated[int, {"minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}] = DEFAULT_REGISTRY_PAGE_ITEMS,
    cursor: Annotated[str | None, {"maxLength": MAX_REGISTRY_CURSOR_LENGTH}] = None,
    read: RegistryReadInput | None = None,
) -> WorkspaceRegistryPage:
    """Read a bounded current/exact page of visible local Workspace descriptors.

    Requires a Core-verified Desktop user/session in the actual local subnet
    scope. Does not infer authority from skill, device, Root MCP or request
    arguments. The opaque cut/continuation is not a grant or mutation revision.
    """
    constraint = RegistryReadConstraint.from_mapping(read if read is not None else {})
    provider = _provider()
    if isinstance(provider, RegistryPage):
        return _payload(provider)
    return _payload(provider.query({"view": "summary", "limit": limit, "cursor": cursor},
                                  actor=provider.actor, scope=provider.scope, read=constraint))


@public_contract(
    permissions=("workspace.read",),
    effects=("desktop_registry_read",),
    errors=("registry_scope_denied", "registry_record_not_found", "registry_cut_changed",
            "registry_owner_unavailable", "registry_policy_unavailable", "registry_resource_ref_invalid",
            "registry_at_least_unsupported", "registry_retained_snapshot_unavailable", "registry_local_hub_required"),
    boundedness={"kind": "addressed_read", "maximum_items": 1},
    stability="experimental",
    runtime_support=_RUNTIME_SUPPORT,
)
def webspace_registry_get(
    resource_ref: Annotated[str, {"maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH}],
    *,
    read: RegistryReadInput | None = None,
) -> WorkspaceRegistryPage:
    """Read one exact visible Workspace descriptor using its owner resource ref.

    A hidden and a nonexistent address return the same typed not_found.
    This local Desktop profile does not expose private overlays, business
    state, runtime readiness, historical snapshots or permission to act.
    """
    constraint = RegistryReadConstraint.from_mapping(read if read is not None else {})
    provider = _provider()
    if isinstance(provider, RegistryPage):
        return _payload(provider)
    return _payload(provider.get(resource_ref, actor=provider.actor, scope=provider.scope, read=constraint))
