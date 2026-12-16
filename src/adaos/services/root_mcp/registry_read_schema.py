"""Shared Root MCP schema fragments for provisional registry reads."""

from __future__ import annotations

from collections.abc import Mapping
from typing import get_args

from adaos.ports.resource_registry import (
    CURRENT_REGISTRY_READ_MODES,
    MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_CURSOR_LENGTH,
    MAX_REGISTRY_CUT_REF_LENGTH,
    MAX_REGISTRY_CUT_TOKEN_LENGTH,
    MAX_REGISTRY_EVENT_REF_LENGTH,
    MAX_REGISTRY_REASON_CODE_LENGTH,
    MAX_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_RESOURCE_REF_LENGTH,
    REGISTRY_CHANGE_KINDS,
    REGISTRY_REASON_CODE_PATTERN,
    RegistryReadFailureStatus,
    REGISTRY_READ_MODES,
)

from .model import schema_object


REGISTRY_READ_WITNESS_FIELDS = ("consistency", "read_mode", "cut")
_REGISTRY_READ_RESULT_MODES = CURRENT_REGISTRY_READ_MODES


def registry_read_profile_schema() -> dict[str, object]:
    """Optional discovery description; never an entitlement or wire request."""
    collection = {"type": "string", "minLength": 1, "maxLength": MAX_REGISTRY_CUT_REF_LENGTH}
    names = {"type": "array", "items": {"type": "string"}, "uniqueItems": True}
    def changes_schema(*, filtered: bool):
        return schema_object(properties={
            "collection_ref": collection, "maximum_items": {"const": MAX_REGISTRY_CHANGE_BATCH_ITEMS},
            "filtered": {"const": filtered}, "semantics": {"const": "invalidation"},
            "snapshot_query": schema_object(properties={
                "view": {"type": "string"}, "aggregate_only": {"type": "boolean"},
                "include_projects": {"type": "boolean"}, "offset": {"type": "integer", "minimum": 0},
                "cursor": {"type": "string", "maxLength": MAX_REGISTRY_CURSOR_LENGTH},
                "installed_only": {"type": "boolean"}, "catalog_only": {"type": "boolean"},
            }, additional_properties=True),
            "resume": {"const": "complete_snapshot_cut"},
        }, required=["collection_ref", "maximum_items", "filtered", "semantics", "snapshot_query", "resume"])

    properties = {
        "schema": {"const": "adaos.registry.read_profile.v1"},
        "stability": {"const": "provisional"},
        "provider": {"type": "string"},
        "resource_kind": {"type": "string"},
        "required_capability": {"type": "string"},
        "scope_kind": {"const": "subnet"},
        "authority_routing": {"const": "local_only"},
        "explicit_subnet_scope": {"type": "boolean"},
        "read_modes": {"type": "array", "items": {"enum": list(CURRENT_REGISTRY_READ_MODES)},
                       "minItems": 1, "maxItems": len(CURRENT_REGISTRY_READ_MODES), "uniqueItems": True},
        "exact": {"const": "current_cut_only"},
        "at_least": {"enum": ["same_epoch_current_or_later", "unsupported"]},
        "retained_snapshots": {"const": False},
        "cut_binding": {"type": "string"},
        "page": {"anyOf": [schema_object(properties={
            "collection_ref": collection, "maximum_items": {"const": MAX_REGISTRY_PAGE_ITEMS},
            "cursor": {"const": "current_cut_opaque"},
        }, required=["collection_ref", "maximum_items", "cursor"]), schema_object(properties={
            "collection_ref": collection, "supported": {"const": False},
            "reason_code": {"const": "registry_query_unsupported"},
        }, required=["collection_ref", "supported", "reason_code"])]},
        "changes": {"anyOf": [changes_schema(filtered=False),
            schema_object(properties={
                "supported": {"const": False},
                "reason_code": {"const": "registry_changes_unsupported"},
            }, required=["supported", "reason_code"])]},
        "installed_changes": changes_schema(filtered=True),
        "public_catalog_changes": changes_schema(filtered=True),
        "cut_covers": names,
        "cut_excludes": names,
        "policy": {"const": "verified_ingress_and_current_scope_recheck"},
        "entitlement": {"const": False},
        "visibility": {"const": "filtered_before_owner_read"},
        "maximum_observed_addresses": {"type": "integer", "minimum": 1},
    }
    return schema_object(properties=properties, required=[
        key for key in properties if key not in {
            "visibility", "maximum_observed_addresses", "installed_changes", "public_catalog_changes",
        }
    ])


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


def registry_read_witness_properties(
    *, addressed: bool = False, resource_revision_schema: Mapping[str, object] | None = None,
) -> dict[str, object]:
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
            "resource_revision": dict(resource_revision_schema) if resource_revision_schema is not None
            else {"type": "integer", "minimum": 1},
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
                        "type": "string",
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
