"""Shared Root MCP schema fragments for provisional registry reads."""

from __future__ import annotations

from adaos.ports.resource_registry import (
    MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_CUT_REF_LENGTH,
    MAX_REGISTRY_CUT_TOKEN_LENGTH,
    REGISTRY_READ_MODES,
)

from .model import schema_object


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
