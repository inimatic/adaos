"""Shared, thin SDK adapter for owner-specific Root MCP registry contracts."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Annotated, Any, Literal, Required, TypedDict

from adaos.ports.resource_registry import (
    MAX_REGISTRY_REASON_CODE_LENGTH,
    MAX_REGISTRY_CUT_REF_LENGTH,
    MAX_REGISTRY_CUT_TOKEN_LENGTH,
    REGISTRY_REASON_CODE_PATTERN,
    RegistryReadConstraint,
    RegistryReadFailureStatus,
)


class RegistryCutInput(TypedDict):
    authority_ref: Annotated[
        str,
        {"minLength": 1, "maxLength": MAX_REGISTRY_CUT_REF_LENGTH},
    ]
    collection_ref: Annotated[
        str,
        {"minLength": 1, "maxLength": MAX_REGISTRY_CUT_REF_LENGTH},
    ]
    token: Annotated[
        str,
        {"minLength": 1, "maxLength": MAX_REGISTRY_CUT_TOKEN_LENGTH},
    ]


class RegistryReadInput(TypedDict, total=False):
    mode: Literal["current", "at_least", "exact", "last_known"]
    cut: RegistryCutInput


class RegistryReadErrorDetails(TypedDict, total=False):
    """Typed, caller-safe diagnostics exposed by registry read failures."""

    reason_code: Annotated[
        str | None,
        {
            "minLength": 1,
            "maxLength": MAX_REGISTRY_REASON_CODE_LENGTH,
            "pattern": REGISTRY_REASON_CODE_PATTERN,
        },
    ]
    read_status: RegistryReadFailureStatus
    retryable: bool


class RegistryReadError(TypedDict, total=False):
    code: Required[str]
    message: Required[str]
    details: RegistryReadErrorDetails


DEFAULT_REGISTRY_READ: RegistryReadInput = {"mode": "current"}


def registry_read_payload(read: RegistryReadInput | None) -> dict[str, Any]:
    constraint = RegistryReadConstraint.from_mapping(read if read is not None else {})
    payload: dict[str, Any] = {"mode": constraint.mode}
    if constraint.cut is not None:
        payload["cut"] = {
            "authority_ref": constraint.cut.authority_ref,
            "collection_ref": constraint.cut.collection_ref,
            "token": constraint.cut.token,
        }
    return payload


def registry_cut_payload(cut: RegistryCutInput) -> dict[str, str]:
    """Validate and detach an opaque owner cut for a changes request."""
    constraint = RegistryReadConstraint.from_mapping(
        {"mode": "at_least", "cut": cut}
    )
    if constraint.cut is None:
        raise ValueError("a registry cut is required")
    return {
        "authority_ref": constraint.cut.authority_ref,
        "collection_ref": constraint.cut.collection_ref,
        "token": constraint.cut.token,
    }


def call_skill_registry_tool(
    tool_id: str,
    *,
    arguments: Mapping[str, Any],
    capability: str,
    capability_profile: str,
    context_name: str,
    context_loader: Callable[[str], Any],
    capability_checker: Callable[[Any, str], Any],
) -> dict[str, Any]:
    """Call one curated Root MCP registry contract as the active skill.

    The domain plane retains authority over provider, scope, consistency,
    error mapping and audit. This adapter only binds the skill context and
    carries the exact typed request through the existing local/remote bridge.
    """
    ctx = context_loader(context_name)
    skill_context = getattr(ctx, "skill_ctx", None)
    getter = getattr(skill_context, "get", None)
    skill = getter() if callable(getter) else None
    skill_id = str(getattr(skill, "name", "") or "").strip()
    if not skill_id:
        raise PermissionError("Registry reads require an active skill caller")
    capability_checker(ctx, capability)

    from adaos.sdk.data.root_mcp import call_local_root_mcp_tool

    payload = call_local_root_mcp_tool(
        tool_id,
        arguments=arguments,
        capability_profile=capability_profile,
        actor=f"skill:{skill_id}",
    )
    envelope = payload.get("response") if isinstance(payload, Mapping) else None
    if not isinstance(envelope, Mapping):
        envelope = payload
    if not isinstance(envelope, Mapping):
        raise RuntimeError("Root MCP registry response is not an object")
    return dict(envelope)
