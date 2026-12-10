"""Root MCP contracts for the stable subnet node descriptor registry."""
from __future__ import annotations

from typing import Any, Callable, Mapping

from adaos.ports.resource_registry import (
    DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS,
    DEFAULT_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_CURSOR_LENGTH,
    MAX_REGISTRY_PAGE_ITEMS,
    RegistryReadConstraint,
)
from adaos.services.root_mcp_errors import RootMcpToolError
from adaos.services.registry.subnet_node_registry_read import subnet_node_registry_read_profile

from .model import (
    RootMcpSurface,
    RootMcpToolContract,
    root_mcp_response_schema,
    schema_object,
)
from .registry_read_schema import (
    REGISTRY_READ_WITNESS_FIELDS as _read_witness_fields,
    registry_cut_schema as _cut_schema,
    registry_change_batch_schema as _change_batch_schema,
    registry_change_schema as _change_schema,
    registry_read_error_schema as _read_error_schema,
    registry_read_schema as _read_schema,
    registry_read_witness_properties as _read_witness_properties,
)


_CAPABILITY = "subnet.nodes.read"
_PROVIDER = "subnet_nodes"


def _registry_response(result_schema: dict[str, Any]) -> dict[str, Any]:
    response = root_mcp_response_schema(result_schema)
    response["properties"]["error"] = _read_error_schema()
    return response


def _response(result: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return _registry_response(schema_object(properties=result, required=required))


def _descriptor_schema() -> dict[str, Any]:
    return schema_object(properties={
        "node_id": {"type": "string", "minLength": 1, "maxLength": 300},
        "subnet_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "roles": {"type": "array", "items": {"type": "string"}},
        "hostname": {"type": ["string", "null"]},
    }, required=["node_id", "subnet_id", "roles", "hostname"])


def _base_metadata(read_profile: str) -> dict[str, Any]:
    return {
        "published_by": "plane:subnet_nodes",
        "adapter": "adaos.services.registry.SubnetRepo",
        "registry_provider": _PROVIDER,
        "read_profile": read_profile,
        "registry_read_profile": subnet_node_registry_read_profile(),
    }


def contracts() -> list[RootMcpToolContract]:
    descriptor = _descriptor_schema()
    page = schema_object(properties={
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS,
                  "default": DEFAULT_REGISTRY_PAGE_ITEMS},
        "cursor": {"type": "string", "maxLength": MAX_REGISTRY_CURSOR_LENGTH,
                       "description": "Opaque current-cut cursor returned by the prior page."},
        "read": {**_read_schema(),
                 "description": "Optional consistency constraint. at_least/exact require a subnet.nodes cut; the response returns the current cut."},
    })
    return [
        RootMcpToolContract(
            id="subnet.nodes.list",
            title="List stable subnet node descriptors",
            surface=RootMcpSurface.OPERATIONS,
            stability="experimental",
            summary=("List bounded stable descriptors in the explicitly scoped local subnet. "
                     "This excludes liveness, capacity, endpoint and runtime observations."),
            required_capability=_CAPABILITY,
            input_schema=page,
            output_schema=_response({
                "nodes": {"type": "array", "maxItems": MAX_REGISTRY_PAGE_ITEMS, "items": descriptor},
                "page": schema_object(properties={
                    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS},
                    "returned": {"type": "integer", "minimum": 0, "maximum": MAX_REGISTRY_PAGE_ITEMS},
                    "has_more": {"type": "boolean"},
                    "next_cursor": {"type": ["string", "null"], "maxLength": MAX_REGISTRY_CURSOR_LENGTH},
                    **_read_witness_properties(),
                }, required=["limit", "returned", "has_more", "next_cursor", *_read_witness_fields]),
            }, ["nodes", "page"]),
            metadata={**_base_metadata("subnet_node_descriptor_page"), "handler": "subnet_nodes_list"},
        ),
        RootMcpToolContract(
            id="subnet.nodes.show",
            title="Show stable subnet node descriptor",
            surface=RootMcpSurface.OPERATIONS,
            stability="experimental",
            summary="Read one stable node descriptor by ID inside the explicitly scoped local subnet. Optional at_least/exact constraints check a prior subnet.nodes cut.",
            required_capability=_CAPABILITY,
            input_schema=schema_object(properties={
                "node_id": {"type": "string", "minLength": 1, "maxLength": 300},
                "read": {**_read_schema(),
                         "description": "Optional consistency constraint. at_least/exact require a cut from subnet.nodes."},
            }, required=["node_id"]),
            output_schema=_response({
                "node": descriptor,
                "registry": schema_object(properties={
                    **_read_witness_properties(addressed=True),
                }, required=["resource_ref", "resource_revision", *_read_witness_fields]),
            }, ["node", "registry"]),
            metadata={**_base_metadata("subnet_node_descriptor_get"), "handler": "subnet_nodes_show"},
        ),
        RootMcpToolContract(
            id="subnet.nodes.changes",
            title="Observe stable subnet node descriptor changes",
            surface=RootMcpSurface.OPERATIONS,
            stability="experimental",
            summary="Read bounded subnet-local descriptor invalidations after a cut from subnet.nodes.list.",
            required_capability=_CAPABILITY,
            input_schema=schema_object(properties={
                "after": _cut_schema(),
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_REGISTRY_CHANGE_BATCH_ITEMS, "default": DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS},
            }, required=["after"]),
            output_schema=_registry_response(_change_batch_schema(
                cut_schema=_cut_schema(),
                change_schema=_change_schema(
                    revision_schema={"type": ["integer", "null"], "minimum": 1},
                ),
            )),
            metadata={**_base_metadata("subnet_node_descriptor_changes"), "handler": "subnet_nodes_changes"},
        ),
    ]


def _binding():
    from .registry_read import current_subnet_node_registry_reader

    binding = current_subnet_node_registry_reader()
    if binding is None:
        raise RootMcpToolError(
            "registry_read_unsupported",
            "A verified subnet.nodes.read ingress with an explicit local subnet scope is required.",
        )
    return binding


def _cut_payload(cut: Any) -> dict[str, str]:
    return {"authority_ref": cut.authority_ref, "collection_ref": cut.collection_ref, "token": cut.token}


def _read_error(status: str, reason: str | None) -> RootMcpToolError:
    code = {
        "denied": "forbidden",
        "not_found": "not_found",
        "resync_required": "registry_resync_required",
        "unsupported": "registry_read_unsupported",
        "invalid": "invalid_request",
    }.get(status, "subnet_node_registry_unavailable")
    return RootMcpToolError(
        code,
        "Subnet node descriptor registry read is not available for this request.",
        details={"reason_code": reason, "read_status": status, "retryable": status == "unavailable"},
    )


def _read_constraint(arguments: Mapping[str, Any]) -> RegistryReadConstraint:
    if "read" not in arguments:
        return RegistryReadConstraint()
    try:
        return RegistryReadConstraint.from_mapping(arguments["read"])
    except (TypeError, ValueError) as exc:
        raise RootMcpToolError("invalid_request", "Invalid subnet node registry read constraint.") from exc


def _handle_list(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    from .registry_read import registry_page_limit

    raw_limit = registry_page_limit(arguments)
    raw_cursor = arguments.get("cursor")
    if raw_cursor is not None and not isinstance(raw_cursor, str):
        raise RootMcpToolError("invalid_request", "cursor must be an opaque string.")
    cursor = raw_cursor or None
    read = _read_constraint(arguments)
    binding = _binding()
    page = binding.provider.query(
        {"limit": raw_limit, **({"cursor": cursor} if cursor is not None else {})},
        actor=binding.actor,
        scope=binding.scope,
        read=read,
    )
    if page.status != "ready":
        raise _read_error(page.status, page.reason_code)
    return {
        "nodes": [dict(record.value) for record in page.records],
        "page": {
            "limit": raw_limit,
            "returned": len(page.records),
            "has_more": page.next_cursor is not None,
            "next_cursor": page.next_cursor,
            "consistency": "current",
            "read_mode": read.mode,
            "cut": _cut_payload(page.cut),
        },
    }


def _handle_show(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    node_id = arguments.get("node_id")
    if not isinstance(node_id, str) or not node_id.strip():
        raise RootMcpToolError("invalid_request", "node_id is required.")
    read = _read_constraint(arguments)
    binding = _binding()
    page = binding.provider.get(
        f"subnet.node:{node_id}", actor=binding.actor, scope=binding.scope,
        read=read,
    )
    if page.status != "ready":
        raise _read_error(page.status, page.reason_code)
    record = page.records[0]
    return {
        "node": dict(record.value),
        "registry": {
            "resource_ref": record.resource_ref,
            "resource_revision": record.revision,
            "consistency": "current",
            "read_mode": read.mode,
            "cut": _cut_payload(page.cut),
        },
    }


def _handle_changes(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    from .registry_read import registry_change_batch_limit

    raw = arguments.get("after")
    if not isinstance(raw, Mapping):
        raise RootMcpToolError("invalid_request", "A subnet node collection cut is required.")
    try:
        from adaos.ports.resource_registry import RegistryCut

        after = RegistryCut.from_mapping(raw)
    except (KeyError, TypeError, ValueError) as exc:
        raise RootMcpToolError("invalid_request", "Invalid subnet node collection cut.") from exc
    binding = _binding()
    batch = binding.provider.changes(
        after=after,
        actor=binding.actor,
        scope=binding.scope,
        limit=registry_change_batch_limit(arguments),
    )
    if batch.status != "ready":
        raise _read_error(batch.status, batch.reason_code)
    return {
        "after": _cut_payload(batch.after),
        "next_cut": _cut_payload(batch.next_cut),
        "changes": [{
            "event_ref": item.event_ref,
            "resource_ref": item.resource_ref,
            "kind": item.kind,
            "revision": item.revision,
        } for item in batch.changes],
        "has_more": batch.has_more,
    }


def handlers() -> dict[str, Callable[..., dict[str, Any]]]:
    return {
        "subnet.nodes.list": _handle_list,
        "subnet.nodes.show": _handle_show,
        "subnet.nodes.changes": _handle_changes,
    }


__all__ = ["contracts", "handlers"]
