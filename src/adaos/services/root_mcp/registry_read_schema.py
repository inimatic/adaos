"""Shared Root MCP schema fragments for provisional registry reads."""

from __future__ import annotations

from collections.abc import Mapping
from typing import get_args

from adaos.ports.resource_registry import (
    MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_CUT_REF_LENGTH,
    MAX_REGISTRY_CUT_TOKEN_LENGTH,
    MAX_REGISTRY_EVENT_REF_LENGTH,
    MAX_REGISTRY_REASON_CODE_LENGTH,
    MAX_REGISTRY_RESOURCE_REF_LENGTH,
    REGISTRY_CHANGE_KINDS,
    REGISTRY_REASON_CODE_PATTERN,
    RegistryReadFailureStatus,
    REGISTRY_READ_MODES,
)

from .model import schema_object


REGISTRY_READ_WITNESS_FIELDS = ("consistency", "read_mode", "cut")
_REGISTRY_READ_RESULT_MODES = ("current", "at_least", "exact")


def registry_cut_schema() -> dict[str, object]:
    """Return the bounded owner-issued collection-cut wire shape."""
    return schema_object(
        properties={
            "authority_ref": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_REGISTRY_CUT_REF_LENGTH,
            },
            "collection_ref": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_REGISTRY_CUT_REF_LENGTH,
            },
            "token": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_REGISTRY_CUT_TOKEN_LENGTH,
            },
        },
        required=["authority_ref", "collection_ref", "token"],
    )


def registry_read_schema() -> dict[str, object]:
    """Return the common optional consistency-constraint wire shape."""
    return schema_object(
        properties={
            "mode": {
                "type": "string",
                "enum": list(REGISTRY_READ_MODES),
                "default": "current",
            },
            "cut": registry_cut_schema(),
        }
    )


def registry_read_witness_properties(*, addressed: bool = False) -> dict[str, object]:
    """Return the common owner-issued witness fields on a successful read."""
    properties: dict[str, object] = {
        "consistency": {"const": "current"},
        "read_mode": {"type": "string", "enum": list(_REGISTRY_READ_RESULT_MODES)},
        "cut": registry_cut_schema(),
    }
    if addressed:
        properties = {
            "resource_ref": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH,
            },
            "resource_revision": {"type": "integer", "minimum": 1},
            **properties,
        }
    return properties


def registry_read_error_schema() -> dict[str, object]:
    """Return the bounded, typed diagnostics shared by registry error envelopes."""
    return schema_object(
        properties={
            "code": {"type": "string"},
            "message": {"type": "string"},
            "details": schema_object(
                properties={
                    "reason_code": {
                        "type": ["string", "null"],
                        "minLength": 1,
                        "maxLength": MAX_REGISTRY_REASON_CODE_LENGTH,
                        "pattern": REGISTRY_REASON_CODE_PATTERN,
                    },
                    "read_status": {
                        "type": "string",
                        "enum": list(get_args(RegistryReadFailureStatus)),
                    },
                    "retryable": {"type": "boolean"},
                },
                additional_properties=True,
            ),
        },
        required=["code", "message"],
        additional_properties=True,
    )


def registry_change_batch_schema(
    *, cut_schema: dict[str, object], change_schema: dict[str, object],
) -> dict[str, object]:
    """Return the bounded common envelope around owner-specific changes."""
    return schema_object(
        properties={
            "after": cut_schema,
            "next_cut": cut_schema,
            "changes": {
                "type": "array",
                "maxItems": MAX_REGISTRY_CHANGE_BATCH_ITEMS,
                "items": change_schema,
            },
            "has_more": {"type": "boolean"},
        },
        required=["after", "next_cut", "changes", "has_more"],
    )


def registry_change_schema(*, revision_schema: Mapping[str, object]) -> dict[str, object]:
    """Return the shared change identity with an owner-specific revision shape."""
    return schema_object(
        properties={
            "event_ref": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_REGISTRY_EVENT_REF_LENGTH,
            },
            "resource_ref": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH,
            },
            "kind": {"type": "string", "enum": list(REGISTRY_CHANGE_KINDS)},
            "revision": dict(revision_schema),
        },
        required=["event_ref", "resource_ref", "kind", "revision"],
    )
