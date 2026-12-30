from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from typing import Any, Callable, Mapping

from adaos.ports.resource_registry import (
    MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_CURSOR_LENGTH,
    MAX_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_RESOURCE_REF_LENGTH,
    DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS,
    DEFAULT_REGISTRY_PAGE_ITEMS,
)
from adaos.services.applications.federated_components import PUBLIC_COMPONENT_REF_PATTERN
from adaos.services.applications.federated_permission_profile import PUBLIC_PRIVACY_LABELS, PUBLIC_PROFILE_GROUPS
from adaos.services.applications.node_availability import (
    NODE_AVAILABILITY_CAPABILITY, NODE_AVAILABILITY_TOOL, NodeAvailabilityAddress, node_availability_fact_schema,
)
from adaos.services.applications.registry_cbs_dependencies import CBS_ASSESSMENT_REF_PATTERN, CBS_IMPACT_KINDS
from adaos.services.applications.registry_federation import FEDERATED_RELEASE_STATUSES, FederatedReleaseAddress
from adaos.services.applications.registry_read import (
    DEVELOPMENT_CBS_CAPABILITY, DEVELOPMENT_CBS_TOOL, PACKAGE_IMPACT_COMPONENT_PATTERN,
    application_registry_read_profile, cbs_dependency_impact_read_profile, cbs_requirement_contracts_read_profile,
    cbs_requirements_read_profile,
    cbs_summary_read_profile, development_cbs_read_profile, federated_release_read_profile, node_availability_read_profile,
    package_impact_read_profile, release_tool_interface_read_profile,
)
from adaos.services.applications.release_tool_interfaces import (
    RELEASE_TOOL_COMPONENT_PATTERN, ReleaseToolInterfaceAddress,
)
from adaos.services.applications.trusted_metadata import PUBLIC_CATALOG_CHANNELS

from .model import (
    ROOT_MCP_RESPONSE_SCHEMA,
    RootMcpSurface,
    RootMcpToolContract,
    RootMcpToolError,
    schema_object,
)
from .registry_read_schema import (
    REGISTRY_READ_WITNESS_FIELDS as _registry_read_witness_fields,
    registry_cut_schema as _registry_cut_schema,
    registry_change_batch_schema as _registry_change_batch_schema,
    registry_change_schema as _registry_change_schema,
    registry_read_schema as _registry_read_schema,
    registry_read_error_schema as _registry_read_error_schema,
    registry_read_witness_properties as _registry_read_witness_properties,
)


def result_response(
    result_schema: Mapping[str, Any],
    *,
    error_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    envelope = deepcopy(ROOT_MCP_RESPONSE_SCHEMA)
    envelope["properties"]["result"] = dict(result_schema)
    if error_schema is not None:
        envelope["properties"]["error"] = dict(error_schema)
    return envelope


def _node_availability_tool(metadata: Mapping[str, Any]) -> RootMcpToolContract:
    address = NodeAvailabilityAddress.model_json_schema()
    address["properties"]["read"] = _registry_read_schema()
    response = result_response(schema_object(properties={
        "observation": node_availability_fact_schema(),
        "registry": schema_object(properties={
            **_registry_read_witness_properties(addressed=True),
            "resource_revision": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
        }, required=["resource_ref", "resource_revision", *_registry_read_witness_fields]),
    }, required=["observation", "registry"]), error_schema=_registry_read_error_schema())
    return RootMcpToolContract(
        id=NODE_AVAILABILITY_TOOL, title="Observe Application availability on a node",
        surface=RootMcpSurface.OPERATIONS, stability="experimental",
        summary="Read the exact installation and edition on a local or paired node, or one signed remote node observation.",
        required_capability=NODE_AVAILABILITY_CAPABILITY, input_schema=address, output_schema=response,
        metadata={**metadata, "handler": "applications_observe_node_availability", "registry_provider": "applications",
                  "registry_read_profile": node_availability_read_profile()},
    )


def _home_pin_response_schemas() -> dict[str, dict[str, Any]]:
    text = {"type": "string"}
    flag = {"type": "boolean"}
    home = schema_object(properties={
        "schema": {"const": "adaos.application.home_projection.v1"},
        "application_id": text, "application_ref": text, "webspace_id": text,
        "application_release_digest": {
            "type": "string", "pattern": "^sha256:[0-9a-f]{64}$",
            "description": "Exact release used by the current Desktop pin choice, when backed by an Application release.",
        },
        "installed": flag, "pinnable": flag, "pinned": flag, "projection_reconciled": flag,
        "status": {"const": "ready"},
    }, required=["schema", "application_id", "application_ref", "webspace_id", "installed", "pinnable", "pinned", "status"])
    target_fields = {"id": text, "webspace_id": text, "title": text, "kind": text, "installed": flag, "pinned": flag}
    target_ids = {"type": "array", "items": text, "uniqueItems": True}
    target_list = {
        "schema": {"const": "adaos.application.home_targets.v1"}, "application_id": text,
        "targets": {"type": "array", "items": schema_object(properties=target_fields, required=list(target_fields))},
        "pinned_webspace_ids": target_ids,
    }
    applied_set = {**target_list, "changed": {"type": "array", "items": home}, "status": {"const": "ready"}}

    def outcome(field: str, applied: dict[str, Any], preview: dict[str, Any] | None = None) -> dict[str, Any]:
        result = schema_object(properties={field: applied}, required=[field])
        if preview is not None:
            result = {"oneOf": [result, schema_object(properties=preview, required=list(preview))]}
        return result_response(result)

    return {
        "list": outcome("home_targets", schema_object(properties=target_list, required=list(target_list))),
        "set": outcome("home", home, {
            "would_set_home_pin": {"const": True}, "application_id": text, "pinned": flag, "webspace_id": text,
        }),
        "set_many": outcome("home_targets", schema_object(properties=applied_set, required=list(applied_set)), {
            "would_set_home_pins": {"const": True}, "application_id": text, "webspace_ids": target_ids,
        }),
    }


def _federated_release_tool(metadata: Mapping[str, Any]) -> RootMcpToolContract:
    digest = {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"}
    application_id = {"type": "string", "pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}
    release = {
        "application_id": application_id,
        "release_digest": digest,
        "publisher_ref": {"type": "string", "pattern": "^subnet:[a-z0-9][a-z0-9_.-]{0,127}$"},
        "version": {"type": "string", "maxLength": 128},
        "declared_channels": {"type": "array", "items": application_id, "maxItems": 16, "uniqueItems": True},
        "status": {"enum": list(FEDERATED_RELEASE_STATUSES)},
    }
    required_release_fields = list(release)
    pointer = {"channel": {"enum": list(PUBLIC_CATALOG_CHANNELS)}, "pointer_digest": digest,
               "published_at": {"type": "string", "format": "date-time"}}
    release["channel_pointers"] = {"type": "array", "minItems": 1, "maxItems": len(PUBLIC_CATALOG_CHANNELS),
                                   "items": schema_object(properties=pointer, required=list(pointer))}
    declaration_ids = schema_object(properties={
        "ids": {"type": "array", "items": application_id, "maxItems": MAX_REGISTRY_PAGE_ITEMS, "uniqueItems": True},
        "count": {"type": "integer", "minimum": 0},
    }, required=["ids", "count"])
    public_profile = {
        "profile_digest": digest,
        "role_set_digest": digest,
        **dict.fromkeys(PUBLIC_PROFILE_GROUPS, declaration_ids),
        "sensitive_role_count": {"type": "integer", "minimum": 0},
        "privacy_labels": schema_object(properties={name: {"type": "boolean"} for name in PUBLIC_PRIVACY_LABELS},
                                        required=list(PUBLIC_PRIVACY_LABELS)),
    }
    release["permission_profile_summary"] = schema_object(properties=public_profile, required=list(public_profile))
    component = {
        "component_ref": {"type": "string", "pattern": PUBLIC_COMPONENT_REF_PATTERN},
        "package_digest": digest,
        "exposure": {"const": "application"},
        "lifecycle": {"enum": ["bound", "shared"]},
    }
    release["component_summary"] = schema_object(properties={
        "items": {"type": "array", "maxItems": MAX_REGISTRY_PAGE_ITEMS, "uniqueItems": True,
                  "items": schema_object(properties=component, required=list(component))},
        "count": {"type": "integer", "minimum": 0},
    }, required=["items", "count"])
    observation = {
        "state": {"const": "current"},
        "authority_ref": {"type": "string", "pattern": "^metadata-root:sha256:[0-9a-f]{64}$"},
        "origin_ref": release["publisher_ref"],
        "observed_at": {"type": "string", "format": "date-time"},
        "expires_at": {"type": "string", "format": "date-time"},
        "bundle_digest": digest,
        "release": schema_object(properties=release, required=required_release_fields),
    }
    return RootMcpToolContract(
        id="applications.observe_federated_release", title="Observe a signed public Application release",
        surface=RootMcpSurface.OPERATIONS, stability="experimental", required_capability="applications.read",
        summary=("Read one public release from a metadata root already admitted by this Core. "
                 "Supports current reads and exact reads at a still-current cut. Reports signed availability "
                 "and declared channels, with public channel pointers, component declarations, and permission disclosure when present. "
                 "Installation, selection and access use their own authority."),
        input_schema=schema_object(properties={
            "application_id": application_id, "release_digest": digest, "metadata_root_key_id": digest,
            "read": _registry_read_schema(),
        }, required=["application_id", "release_digest", "metadata_root_key_id"]),
        output_schema=result_response(schema_object(properties={
            "observation": schema_object(properties=observation, required=list(observation)),
            "registry": schema_object(
                properties=_registry_read_witness_properties(addressed=True, resource_revision_schema=digest),
                required=["resource_ref", "resource_revision", *_registry_read_witness_fields],
            ),
        }, required=["observation", "registry"]), error_schema=_registry_read_error_schema()),
        metadata={**metadata, "handler": "applications_observe_federated_release",
                  "registry_provider": "applications", "read_profile": "federated_application_release",
                  "registry_read_profile": federated_release_read_profile()},
    )


def _cbs_summary_tool(metadata: Mapping[str, Any]) -> RootMcpToolContract:
    from adaos.services.applications.cbs_browser import cbs_browser_summary_schema

    identity = {"type": "string", "pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}
    return RootMcpToolContract(
        id="applications.observe_cbs", title="Observe Application CBS stages",
        surface=RootMcpSurface.OPERATIONS, stability="experimental", required_capability="applications.read",
        summary=("Read the requirement, resolution, plan, activation and Workspace lock states for one "
                 "Application's current edition. Reports bounded counts and retained evidence freshness."),
        input_schema=schema_object(properties={"application_id": identity, "read": _registry_read_schema()},
                                   required=["application_id"]),
        output_schema=result_response(schema_object(properties={
            "application_id": identity, "summary": cbs_browser_summary_schema(), "registry": schema_object(
                properties=_registry_read_witness_properties(addressed=True, resource_revision_schema={
                    "type": "string", "pattern": "^sha256:[0-9a-f]{64}$",
                }), required=["resource_ref", "resource_revision", *_registry_read_witness_fields],
            ),
        }, required=["application_id", "summary", "registry"]), error_schema=_registry_read_error_schema()),
        metadata={**metadata, "handler": "applications_observe_cbs",
                  "registry_provider": "applications", "read_profile": "cbs_lifecycle_summary",
                  "registry_read_profile": cbs_summary_read_profile(),
                  "webui_data_binding": {
                      "schema": "adaos.root_mcp.webui_data_binding.v1",
                      "transport_envelope": "node_root_mcp_bridge.v1",
                      "result_paths": {"summary": "response.result.summary"},
                  }},
    )


def _release_tool_interface_tool(metadata: Mapping[str, Any]) -> RootMcpToolContract:
    digest = {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"}
    address = {
        "application_id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"},
        "release_digest": digest,
        "component_ref": {"type": "string", "pattern": RELEASE_TOOL_COMPONENT_PATTERN,
                          "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH},
        "tool_name": {"type": "string", "minLength": 1, "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH},
    }
    observation = {
        **address,
        **dict.fromkeys(("package_digest", "package_manifest_digest", "package_interface_digest", "tool_interface_digest",
                        "input_schema_digest", "output_schema_digest", "policy_digest"), digest),
        "read_only": {"type": "boolean"}, "permission_count": {"type": "integer", "minimum": 0},
    }
    logical_operation = {
        **dict.fromkeys(("operation_id", "capability_ref", "capability_version",
                        "binding_definition_ref", "binding_definition_version"), {"type": "string", "minLength": 1}),
        **dict.fromkeys(("capability_contract_digest", "binding_definition_digest", "binding_delivery_digest"), digest),
    }
    return RootMcpToolContract(
        id="applications.observe_tool_interface", title="Observe an exact Application tool interface",
        surface=RootMcpSurface.OPERATIONS, stability="experimental", required_capability="applications.read",
        summary="Read schema and policy digests and the authored logical operation of a Skill tool in one exact Application release.",
        input_schema=schema_object(properties={**address, "read": _registry_read_schema()}, required=list(address)),
        output_schema=result_response(schema_object(properties={
            "observation": schema_object(
                properties={**observation, "logical_operation": schema_object(
                    properties=logical_operation, required=list(logical_operation),
                )},
                required=list(observation),
            ),
            "registry": schema_object(
                properties=_registry_read_witness_properties(addressed=True, resource_revision_schema=digest),
                required=["resource_ref", "resource_revision", *_registry_read_witness_fields],
            ),
        }, required=["observation", "registry"]), error_schema=_registry_read_error_schema()),
        metadata={**metadata, "handler": "applications_observe_tool_interface", "registry_provider": "applications",
                  "registry_read_profile": release_tool_interface_read_profile()},
    )


def _cbs_requirements_tool(metadata: Mapping[str, Any]) -> RootMcpToolContract:
    from adaos.services.applications.cbs_browser import cbs_requirement_schema

    identity = {"type": "string", "pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}
    digest = {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"}
    limit = {"type": "integer", "minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}
    page = {**_registry_read_witness_properties(), "offset": {"type": "integer", "minimum": 0}, "limit": limit,
            "returned": {"type": "integer", "minimum": 0, "maximum": MAX_REGISTRY_PAGE_ITEMS},
            "has_more": {"type": "boolean"}, "next_cursor": {"type": ["string", "null"], "maxLength": MAX_REGISTRY_CURSOR_LENGTH}}
    return RootMcpToolContract(
        id="applications.list_cbs_requirements", title="Explain requirements of the selected Application release",
        surface=RootMcpSurface.OPERATIONS, stability="experimental", required_capability="applications.read",
        summary=("Page requirements of the exact selected release with bounded reason codes. Returns the selected capability "
                 "contract when available, alongside immutable binding, plan and package digests."),
        input_schema=schema_object(properties={"application_id": identity, "release_digest": digest,
            "limit": {**limit, "default": DEFAULT_REGISTRY_PAGE_ITEMS},
            "cursor": {"type": "string", "minLength": 1, "maxLength": MAX_REGISTRY_CURSOR_LENGTH},
            "read": _registry_read_schema(),
        }, required=["application_id", "release_digest"]),
        output_schema=result_response(schema_object(properties={
            "release_digest": digest,
            "requirements": {"type": "array", "maxItems": MAX_REGISTRY_PAGE_ITEMS, "items": cbs_requirement_schema()},
            "page": schema_object(properties=page, required=list(page)),
        }, required=["release_digest", "requirements", "page"]), error_schema=_registry_read_error_schema()),
        metadata={**metadata, "handler": "applications_list_cbs_requirements", "registry_provider": "applications",
                  "read_profile": "cbs_requirements", "registry_read_profile": cbs_requirements_read_profile()},
    )


def _cbs_requirement_contracts_tool(metadata: Mapping[str, Any]) -> RootMcpToolContract:
    from adaos.services.applications.cbs_browser import cbs_requirement_contract_schema

    digest = {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"}
    identity = {"application_id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"},
                "release_digest": digest, "requirement_digest": digest}
    limit = {"type": "integer", "minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}
    page = {**_registry_read_witness_properties(), "offset": {"type": "integer", "minimum": 0}, "limit": limit,
            "returned": {"type": "integer", "minimum": 0, "maximum": MAX_REGISTRY_PAGE_ITEMS},
            "has_more": {"type": "boolean"}, "next_cursor": {"type": ["string", "null"], "maxLength": MAX_REGISTRY_CURSOR_LENGTH}}
    return RootMcpToolContract(
        id="applications.list_cbs_requirement_contracts", title="List the contracts selected for an Application requirement",
        surface=RootMcpSurface.OPERATIONS, stability="experimental", required_capability="applications.read",
        summary=("Page the capability and state contracts and binding definition of an exact selected release requirement. "
                 "Use a returned kind and digest to look up installed dependency impact."),
        input_schema=schema_object(properties={
            **identity, "limit": {**limit, "default": DEFAULT_REGISTRY_PAGE_ITEMS},
            "cursor": {"type": "string", "minLength": 1, "maxLength": MAX_REGISTRY_CURSOR_LENGTH},
            "read": _registry_read_schema(),
        }, required=list(identity)),
        output_schema=result_response(schema_object(properties={
            **identity, "contracts": {"type": "array", "maxItems": MAX_REGISTRY_PAGE_ITEMS,
                                       "items": cbs_requirement_contract_schema()},
            "page": schema_object(properties=page, required=list(page)),
        }, required=[*identity, "contracts", "page"]), error_schema=_registry_read_error_schema()),
        metadata={**metadata, "handler": "applications_list_cbs_requirement_contracts", "registry_provider": "applications",
                  "read_profile": "cbs_requirement_contracts", "registry_read_profile": cbs_requirement_contracts_read_profile()},
    )


def _development_cbs_tool(metadata: Mapping[str, Any]) -> RootMcpToolContract:
    from adaos.services.applications.registry_development_cbs import DEVELOPMENT_CAPABILITY_PATTERN

    project_id = {"type": "string", "pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}
    capability = {"type": "string", "pattern": DEVELOPMENT_CAPABILITY_PATTERN}
    digest = {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"}
    address = {"project_id": project_id, "capability_ref": capability, "source_digest": digest}
    limit = {"type": "integer", "minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}
    request = schema_object(properties={
        **address, "limit": {**limit, "default": DEFAULT_REGISTRY_PAGE_ITEMS},
        "cursor": {"type": "string", "minLength": 1, "maxLength": MAX_REGISTRY_CURSOR_LENGTH},
        "read": _registry_read_schema(),
    })
    request["oneOf"] = [
        {"required": ["project_id"], "not": {"required": ["capability_ref"]}},
        {"required": ["capability_ref"], "not": {"anyOf": [{"required": ["project_id"]}, {"required": ["source_digest"]}]}},
    ]
    row = {**address, "compilation_digest": digest, "requirement_digest": digest,
           "requirement_ref": {"type": "string", "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH},
           "contract_range": {"type": "string"}}
    page = {**_registry_read_witness_properties(), "offset": {"type": "integer", "minimum": 0}, "limit": limit,
            "returned": {"type": "integer", "minimum": 0, "maximum": MAX_REGISTRY_PAGE_ITEMS},
            "has_more": {"type": "boolean"}, "next_cursor": {"type": ["string", "null"], "maxLength": MAX_REGISTRY_CURSOR_LENGTH}}
    return RootMcpToolContract(
        id=DEVELOPMENT_CBS_TOOL, title="List portable requirements of DEV Projects",
        surface=RootMcpSurface.OPERATIONS, stability="experimental", required_capability=DEVELOPMENT_CBS_CAPABILITY,
        summary=("Read a local DEV Project source or find the committed DEV Projects declaring one capability. "
                 "Use project_id or capability_ref. The result identifies the source revision and portable requirement."),
        input_schema=request,
        output_schema=result_response(schema_object(properties={
            **address, "page": schema_object(properties=page, required=list(page)),
            "requirements": {"type": "array", "maxItems": MAX_REGISTRY_PAGE_ITEMS,
                             "items": schema_object(properties=row, required=list(row))},
        }, required=["requirements", "page"]), error_schema=_registry_read_error_schema()),
        metadata={**metadata, "handler": "applications_development_list_cbs_requirements", "registry_provider": "applications",
                  "local_control_only": True, "read_profile": "development_cbs",
                  "registry_read_profile": development_cbs_read_profile()},
    )


def _package_impact_tool(metadata: Mapping[str, Any]) -> RootMcpToolContract:
    component_ref = {"type": "string", "pattern": PACKAGE_IMPACT_COMPONENT_PATTERN, "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH}
    digest = {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"}
    limit = {"type": "integer", "minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}
    page = {**_registry_read_witness_properties(), "offset": {"type": "integer", "minimum": 0}, "limit": limit,
            "returned": {"type": "integer", "minimum": 0, "maximum": MAX_REGISTRY_PAGE_ITEMS},
            "has_more": {"type": "boolean"}, "next_cursor": {"type": ["string", "null"], "maxLength": MAX_REGISTRY_CURSOR_LENGTH}}
    row = {"application_id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"},
           "release_digest": digest, "installation_revision": {"type": "integer", "minimum": 1},
           "relation": {"enum": ["component", "dependency"]}}
    return RootMcpToolContract(
        id="applications.list_package_impact", title="Find installed Applications that use a component package",
        surface=RootMcpSurface.OPERATIONS, stability="experimental", required_capability="applications.read",
        summary=("Page the installed Application releases that declare or resolve the exact component package. "
                 "Each result identifies the installed release, installation revision and relation."),
        input_schema=schema_object(properties={
            "component_ref": component_ref, "package_digest": digest, "limit": {**limit, "default": DEFAULT_REGISTRY_PAGE_ITEMS},
            "cursor": {"type": "string", "minLength": 1, "maxLength": MAX_REGISTRY_CURSOR_LENGTH}, "read": _registry_read_schema(),
        }, required=["component_ref", "package_digest"]),
        output_schema=result_response(schema_object(properties={
            "component_ref": component_ref, "package_digest": digest,
            "applications": {"type": "array", "maxItems": MAX_REGISTRY_PAGE_ITEMS,
                             "items": schema_object(properties=row, required=list(row))},
            "page": schema_object(properties=page, required=list(page)),
        }, required=["component_ref", "package_digest", "applications", "page"]), error_schema=_registry_read_error_schema()),
        metadata={**metadata, "handler": "applications_list_package_impact", "registry_provider": "applications",
                  "read_profile": "installed_package_impact", "registry_read_profile": package_impact_read_profile()},
    )


def _cbs_dependency_impact_tool(metadata: Mapping[str, Any]) -> RootMcpToolContract:
    digest = {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"}
    identity = {"dependency_kind": {"enum": list(CBS_IMPACT_KINDS)}, "dependency_digest": digest}
    assessment = {"type": "string", "pattern": CBS_ASSESSMENT_REF_PATTERN, "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH,
                  "description": "Stable reference for an exact evidence assessment revision."}
    limit = {"type": "integer", "minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}
    page = {**_registry_read_witness_properties(), "offset": {"type": "integer", "minimum": 0}, "limit": limit,
            "returned": {"type": "integer", "minimum": 0, "maximum": MAX_REGISTRY_PAGE_ITEMS},
            "has_more": {"type": "boolean"}, "next_cursor": {"type": ["string", "null"], "maxLength": MAX_REGISTRY_CURSOR_LENGTH}}
    row = {"application_id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"},
           "release_digest": digest, "installation_revision": {"type": "integer", "minimum": 1},
           "admission_digest": digest}
    return RootMcpToolContract(
        id="applications.list_cbs_dependency_impact", title="Find installed Applications with a committed CBS dependency revision",
        surface=RootMcpSurface.OPERATIONS, stability="experimental", required_capability="applications.read",
        summary=("Page installed releases whose committed Workspace references an exact Application resolution, capability contract, "
                 "state contract, binding definition or instance, state space, or evidence assessment. An assessment can also "
                 "be addressed by its stable reference. A provider observation "
                 "finds installed consumers of its committed BindingInstance. Returns release, installation and admission identities."),
        input_schema=schema_object(properties={
            **identity, "assessment_ref": assessment, "limit": {**limit, "default": DEFAULT_REGISTRY_PAGE_ITEMS},
            "cursor": {"type": "string", "minLength": 1, "maxLength": MAX_REGISTRY_CURSOR_LENGTH}, "read": _registry_read_schema(),
        }, required=list(identity)),
        output_schema=result_response(schema_object(properties={
            **identity, "assessment_ref": assessment, "applications": {"type": "array", "maxItems": MAX_REGISTRY_PAGE_ITEMS,
                                         "items": schema_object(properties=row, required=list(row))},
            "page": schema_object(properties=page, required=list(page)),
        }, required=[*identity, "applications", "page"]), error_schema=_registry_read_error_schema()),
        metadata={**metadata, "handler": "applications_list_cbs_dependency_impact", "registry_provider": "applications",
                  "read_profile": "installed_cbs_dependency_impact", "registry_read_profile": cbs_dependency_impact_read_profile()},
    )


def _sdk():
    from adaos.sdk import applications

    return applications


def _operation_result(operation: dict[str, Any]) -> dict[str, Any]:
    from adaos.services.applications.transition_observation import operation_task, operation_task_action_fields

    if operation.get("schema") == "adaos.application.operation.v1":
        operation = {**operation, "task": operation_task(operation)}
        operation.update(operation_task_action_fields(operation))
    return {"operation": operation}


def _builder_sdk():
    from adaos.sdk.builder import applications

    return applications


def _builder_contracts() -> list[RootMcpToolContract]:
    response = deepcopy(ROOT_MCP_RESPONSE_SCHEMA)
    metadata = {
        "published_by": "plane:applications",
        "adapter": "adaos.sdk.builder.applications",
    }
    application_id = {
        "application_id": {"type": "string", "minLength": 1, "maxLength": 128}
    }
    mutation = {
        **application_id,
        "expected_revision": {"type": "integer", "minimum": 0},
        "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 240},
    }
    mutation_required = ["application_id", "expected_revision", "idempotency_key"]
    source_webspace = {"type": "string", "minLength": 1, "maxLength": 128}
    candidate_id = {"type": "string", "minLength": 1, "maxLength": 180}
    digest_or_null = {
        "type": ["string", "null"],
        "pattern": "^sha256:[0-9a-f]{64}$",
    }
    reports = {
        "type": "array",
        "items": {"type": "string", "minLength": 1, "maxLength": 128},
        "maxItems": 200,
        "uniqueItems": True,
    }
    revision = {"type": "integer", "minimum": 0}
    track_view = schema_object(properties={
        "include_dev_tickets": {"type": "boolean"},
        "revision": revision,
        "admission_notice": {"type": "string"},
        "draft": schema_object(properties={
            "goal": {"type": "string"}, "max_tokens": revision, "cards": {"type": "array", "items": {"type": "object"}},
            "discussion": {"type": "object"},
        }, required=["goal", "max_tokens", "cards"]),
        "cards": {"type": "array", "items": {"type": "object"}},
        "iterations": {"type": "array", "items": {"type": "object"}},
    }, required=["revision", "draft", "cards", "iterations"])
    release_digest = {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"}
    published_position = {"type": ["object", "null"], "properties": {"version": {"type": "string"},
                          "release_digest": release_digest}, "required": ["version", "release_digest"]}
    track_position = schema_object(properties={"draft_count": revision, "private_beta": published_position},
                                   required=["draft_count", "private_beta"])
    edition_view = schema_object(properties={
        "release_digest": release_digest, "version": {"type": "string"}, "source_ref": {"type": "object"},
        "candidate_id": {"type": ["string", "null"]}, "parent_release_digest": digest_or_null,
        "report_digest": digest_or_null, "checks": {"type": "object", "maxProperties": 24},
    }, required=["release_digest", "version", "source_ref", "candidate_id", "parent_release_digest", "report_digest", "checks"])
    result = [
        RootMcpToolContract(
            id="applications.development.get_edition_facts", title="Read publisher edition facts",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Read exact release identities, current work tracks, working source basis and paged Beta history.",
            input_schema=schema_object(properties={**application_id, "webspace_id": source_webspace,
                "history_offset": revision, "history_limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "expected_revision": release_digest}, required=["application_id"]),
            output_schema=result_response(schema_object(properties={
                "schema": {"const": "adaos.applications.edition_facts.v1"}, **application_id, "webspace_id": source_webspace,
                "revision": release_digest, "development": schema_object(properties={
                    "version": {"type": ["string", "null"]}, "basis": {"type": ["object", "null"]}}, required=["version", "basis"]),
                "channels": schema_object(properties={"stable": published_position, "beta": published_position}, required=["stable", "beta"]),
                "tracks": schema_object(properties={"development": track_position, "maintenance": track_position},
                                        required=["development", "maintenance"]),
                "selected": {"type": ["object", "null"], "properties": {"release_digest": release_digest}, "required": ["release_digest"]},
                "history": {"type": "array", "maxItems": 50, "items": {"type": "object"}},
                "history_total": revision, "next_offset": {"type": ["integer", "null"]}},
                required=["schema", "application_id", "webspace_id", "revision", "development", "channels",
                          "tracks", "selected", "history", "history_total", "next_offset"])),
            required_capability="applications.develop", metadata={**metadata, "adapter": "adaos.sdk.applications",
                "handler": "get_edition_facts"}),
        RootMcpToolContract(
            id="applications.development.plan_source_alignment", title="Review development source alignment",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Compare the exact public Stable and its accepted parent with the publisher's whole working Project.",
            input_schema=schema_object(properties={**application_id, "release_digest": release_digest},
                                       required=["application_id", "release_digest"]),
            output_schema=result_response({"type": "object", "required": ["plan_digest", "release_digest", "state",
                "working_digest", "changed_count", "conflict_count", "conflicts"]}),
            required_capability="applications.develop", metadata={**metadata, "adapter": "adaos.sdk.applications",
                "handler": "plan_source_alignment", "prerequisite_reads": ["applications.development.get_edition_facts"]}),
        RootMcpToolContract(
            id="applications.development.apply_source_alignment", title="Adopt reviewed Stable source into development",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Apply or resume the exact publisher-reviewed plan and retain its development source in Forge.",
            input_schema=schema_object(properties={**application_id, "release_digest": release_digest, "plan_digest": release_digest},
                                       required=["application_id", "release_digest", "plan_digest"]),
            output_schema=result_response({"oneOf": [
                {"type": "object", "required": ["schema", "state", "application_id", "release_digest", "plan_digest",
                                                "result_digest", "source_commit", "source_branch"]},
                schema_object(properties={"would_apply": release_digest}, required=["would_apply"])]}), side_effects="write",
            required_capability="applications.develop", metadata={**metadata, "adapter": "adaos.sdk.applications",
                "handler": "apply_source_alignment", "prerequisite_reads": ["applications.development.plan_source_alignment"]}),
        RootMcpToolContract(
            id="applications.development.read_edition_source", title="Read retained edition source",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Inspect one explicit source or test file range from a publisher's confirmed whole-Project release.",
            input_schema=schema_object(properties={
                **application_id, "release_digest": release_digest,
                "component_ref": {"type": "string", "pattern": "^(project|skill|scenario):[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"},
                "entry_name": {"type": "string", "minLength": 1, "maxLength": 400},
                "start_line": {"type": "integer", "minimum": 1}, "line_count": {"type": "integer", "minimum": 1, "maximum": 40}
            }, required=["application_id", "release_digest", "component_ref", "entry_name", "start_line", "line_count"]),
            output_schema=result_response(schema_object(properties={
                "schema": {"const": "adaos.builder.edition_source_excerpt.v1"}, **application_id, "release_digest": release_digest,
                "source_ref": {"type": "object"}, "snapshot_digest": release_digest, "file_digest": release_digest,
                "component_ref": {"type": "string"}, "entry_name": {"type": "string"}, "start_line": revision, "end_line": revision, "total_lines": revision,
                "text": {"type": "string", "maxLength": 8192}
            }, required=["schema", "application_id", "release_digest", "source_ref", "snapshot_digest", "component_ref", "entry_name", "start_line",
                         "file_digest", "end_line", "total_lines", "text"])),
            required_capability="applications.develop", metadata={**metadata, "handler": "publisher_read_edition_source",
                "prerequisite_reads": ["applications.development.compare_editions"]},
        ),
        RootMcpToolContract(
            id="applications.development.compare_editions", title="Compare Application edition evidence",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Inspect named acceptance checks on two exact retained releases and their nearest verified common ancestor.",
            input_schema=schema_object(properties={
                **application_id, "left_release_digest": release_digest, "right_release_digest": release_digest,
                "check_ids": {"type": "array", "minItems": 1, "maxItems": 24, "uniqueItems": True,
                              "items": {"type": "string", "minLength": 1, "maxLength": 128}},
            }, required=["application_id", "left_release_digest", "right_release_digest", "check_ids"]),
            output_schema=result_response(schema_object(properties={
                "schema": {"const": "adaos.builder.edition_comparison.v1"}, **application_id,
                "left": edition_view, "right": edition_view, "common_ancestor": {"anyOf": [edition_view, {"type": "null"}]},
                "ancestry": schema_object(properties={"left": {"type": "string"}, "right": {"type": "string"}},
                                          required=["left", "right"]),
            }, required=["schema", "application_id", "left", "right", "common_ancestor", "ancestry"])),
            required_capability="applications.develop", metadata={**metadata, "handler": "publisher_compare_editions",
                "prerequisite_reads": ["applications.list_releases"]},
        ),
        RootMcpToolContract(
            id="applications.development.list_planning_applications", title="List publisher work plan applications",
            surface=RootMcpSurface.DEVELOPMENT, summary="Page through the publisher's applications and projects available for planning.",
            input_schema=schema_object(properties={"offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100}}),
            output_schema=result_response(schema_object(properties={
                "applications": {"type": "array", "items": schema_object(properties={"application": schema_object(
                    properties={**application_id, "legacy_project_id": {"type": "string"},
                        "display": schema_object(properties={"title": {"type": "string"}}, required=["title"])},
                    required=["application_id", "legacy_project_id", "display"])}, required=["application"])},
                "page": schema_object(properties={"offset": {"type": "integer"}, "limit": {"type": "integer"},
                    "returned": {"type": "integer"}, "has_more": {"type": "boolean"}},
                    required=["offset", "limit", "returned", "has_more"]),
            }, required=["applications", "page"])),
            required_capability="applications.develop", metadata={**metadata, "handler": "publisher_work_plan_applications"},
        ),
        RootMcpToolContract(
            id="applications.development.publication_reports",
            title="Review addressed reports for publication",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="List publisher-accepted reports that may be attached to a reviewed public release.",
            input_schema=schema_object(properties=application_id, required=["application_id"]),
            output_schema=result_response(schema_object(properties={"reports": {
                "type": "array", "maxItems": 100, "items": schema_object(properties={
                    **application_id, "report_id": {"type": "string"}, "summary": {"type": "string"},
                    "status": {"enum": ["planned", "still_reproduces"]},
                }, required=["application_id", "report_id", "summary", "status"]),
            }}, required=["reports"])),
            required_capability="applications.publish",
            metadata={**metadata, "handler": "publisher_publication_reports"},
        ),
        RootMcpToolContract(
            id="applications.development.conversation_context", title="Read the active Builder process",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Inspect the publisher's active Project, Change, phase, generation and offered commands for this Application. Read the work plan for track-specific queue state.",
            input_schema=schema_object(properties={**application_id, "locale": {"type": "string", "enum": ["ru", "en"]}},
                                       required=["application_id"]),
            output_schema=result_response(schema_object(properties={**application_id, "project_id": {"type": "string"},
                "context_digest": release_digest, "view": {"type": "object"}, "evidence": {"type": "array", "maxItems": 16,
                    "items": schema_object(properties={key: {"type": "string"} for key in ("project_ref", "revision", "source_ref", "summary")},
                                           required=["project_ref", "revision", "source_ref", "summary"])}},
                required=["application_id", "project_id", "context_digest", "view"])),
            required_capability="applications.develop", metadata={**metadata, "handler": "publisher_conversation_context"},
        ),
        RootMcpToolContract(
            id="applications.development.work_plan", title="Read publisher work plan",
            surface=RootMcpSurface.DEVELOPMENT, summary="Read both release tracks, draft order, approved packages and observed work.",
            input_schema=schema_object(properties=application_id, required=["application_id"]),
            output_schema=result_response(schema_object(properties={
                "schema": {"const": "adaos.builder.work_plan_board.v1"}, **application_id, "project_id": {"type": "string"},
                "lanes": {"type": "array", "items": {"type": "string"}},
                "tracks": schema_object(properties={"development": track_view, "maintenance": deepcopy(track_view)},
                                        required=["development", "maintenance"]),
            }, required=["schema", "application_id", "project_id", "lanes", "tracks"])),
            required_capability="applications.develop", metadata={**metadata, "handler": "publisher_work_plan"},
        ),
        RootMcpToolContract(
            id="applications.development.change_work_plan", title="Change publisher work plan",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Read the track revision with applications.development.work_plan first. Add edits the draft. Only an explicit enqueue can start approved work.",
            input_schema=schema_object(properties={
                **application_id, "track": {"enum": ["development", "maintenance"]},
                "action": {"enum": ["configure", "configure_ticket_work", "add", "add_review_findings", "remove", "move", "approve", "enqueue", "withdraw", "return_to_draft", "verify_obligation", "review_discussion"]},
                "expected_revision": {"type": "integer", "minimum": 0},
                "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 200},
                "data": schema_object(properties={
                    "goal": {"type": "string", "maxLength": 1000}, "max_tokens": {"type": "integer", "minimum": 1},
                    "enabled": {"type": "boolean"},
                    "item_ref": {"type": "string", "maxLength": 80},
                    "state": {"enum": ["proposed", "agreed", "deferred"]},
                    "ticket_id": {"type": "string", "maxLength": 180}, "outcome": {"type": "string", "maxLength": 500},
                    "ticket_ids": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 180},
                                   "minItems": 1, "maxItems": 50, "uniqueItems": True},
                    "before_ticket_id": {"type": ["string", "null"], "maxLength": 180},
                    "review_ref": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "findings": {"type": "array", "minItems": 1, "maxItems": 50, "items": schema_object(properties={
                        "ticket_id": {"type": "string", "minLength": 1, "maxLength": 180},
                        "outcome": {"type": "string", "minLength": 1, "maxLength": 500},
                        "release_digest": digest_or_null, "reproduction_ref": {"type": "string", "maxLength": 200},
                    }, required=["ticket_id", "outcome"])},
                    "iteration_id": {"type": "string", "maxLength": 180}, "release_digest": digest_or_null,
                    "reproduction_ref": {"type": "string", "maxLength": 200},
                    "report_digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                    "expected_ticket_revision": {"type": "integer", "minimum": 1},
                    "autostart": {"type": "boolean"},
                }),
            }, required=["application_id", "track", "action", "expected_revision", "idempotency_key", "data"]),
            output_schema=result_response({"oneOf": [
                schema_object(properties={
                    "request": {"type": "string", "pattern": "^[0-9a-f]{64}$"}, "action": {"type": "string"}, "revision": revision,
                    "iteration_id": {"type": ["string", "null"]}, "recorded_at": {"type": "string"},
                }, required=["action", "revision", "iteration_id", "recorded_at", "request"]),
                schema_object(properties={
                    "would_apply": {"type": "string"}, "track": {"enum": ["development", "maintenance"]},
                    "expected_revision": revision,
                }, required=["would_apply", "track", "expected_revision"]),
            ]}), required_capability="applications.develop", side_effects="write",
            metadata={**metadata, "handler": "publisher_change_work_plan",
                      "prerequisite_reads": ["applications.development.work_plan"]},
        ),
        RootMcpToolContract(
            id="applications.development.list_operations",
            title="List Application development operations",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="List durable bounded Builder lifecycle operations for one Application.",
            input_schema=schema_object(properties={**application_id}),
            output_schema=deepcopy(response),
            required_capability="applications.develop",
            metadata={
                **metadata,
                "handler": "applications_development_list_operations",
            },
        ),
        RootMcpToolContract(
            id="applications.development.get_operation",
            title="Get Application development operation",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Read one durable Builder lifecycle operation and recovery state.",
            input_schema={**schema_object(
                properties={
                    "operation_id": {"type": "string", "minLength": 1, "maxLength": 180},
                    **application_id,
                    "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 240},
                },
            ), "oneOf": [
                {"required": ["operation_id"], "not": {"required": ["idempotency_key"]}},
                {"required": ["application_id", "idempotency_key"], "not": {"required": ["operation_id"]}},
            ]},
            output_schema=deepcopy(response),
            required_capability="applications.develop",
            metadata={**metadata, "handler": "applications_development_get_operation"},
        ),
        RootMcpToolContract(
            id="applications.development.reconcile_operation",
            title="Reconcile Application development operation",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Recover one unknown Builder operation by replaying only its stored bounded intent.",
            input_schema=schema_object(
                properties={
                    "operation_id": {"type": "string", "minLength": 1, "maxLength": 180},
                    "background": {"type": "boolean"},
                },
                required=["operation_id"],
            ),
            output_schema=deepcopy(response),
            required_capability="applications.recover",
            side_effects="write",
            metadata={
                **metadata,
                "handler": "applications_development_reconcile_operation",
            },
        ),
        RootMcpToolContract(
            id="applications.development.create",
            title="Create Application through Builder",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Create an Application definition and bounded primary composition from a template.",
            input_schema=schema_object(
                properties={
                    **mutation,
                    "title": {"type": "string", "minLength": 1, "maxLength": 200},
                    "summary": {"type": "string", "minLength": 1, "maxLength": 2000},
                    "template": {
                        "type": "string",
                        "pattern": "^[a-z0-9][a-z0-9_.-]{0,63}$",
                    },
                    "visibility": {"enum": ["private", "public"]},
                    "kind": {
                        "enum": ["application", "project"],
                        "default": "application",
                    },
                    "owner_application_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                    },
                    "protection": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "system_application": {"type": "boolean"},
                            "bootstrap_capable": {"type": "boolean"},
                            "active_installation_removable": {"type": "boolean"},
                            "recovery_surfaces": {
                                "type": "array",
                                "uniqueItems": True,
                                "items": {"enum": ["cli", "mcp"]},
                            },
                        },
                    },
                },
                required=[*mutation_required, "title", "summary"],
            ),
            output_schema=deepcopy(response),
            required_capability="applications.develop",
            side_effects="write",
            metadata={**metadata, "handler": "applications_development_create"},
        ),
        RootMcpToolContract(
            id="applications.development.update_metadata",
            title="Update Application metadata through Builder",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Replace bounded catalog metadata for an existing publisher-owned Application.",
            input_schema=schema_object(
                properties={
                    **mutation,
                    "title": {"type": "string", "minLength": 1, "maxLength": 160},
                    "summary": {"type": "string", "minLength": 1, "maxLength": 500},
                    "categories": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1, "maxLength": 64},
                        "maxItems": 12,
                        "uniqueItems": True,
                    },
                },
                required=[*mutation_required, "title", "summary", "categories"],
            ),
            output_schema=deepcopy(response),
            required_capability="applications.develop",
            side_effects="write",
            metadata={
                **metadata,
                "handler": "applications_development_update_metadata",
            },
        ),
        RootMcpToolContract(
            id="applications.development.delete",
            title="Delete local Application development",
            surface=RootMcpSurface.DEVELOPMENT,
            summary=(
                "Delete one exact unpublished, uninstalled, publisher-owned DEV "
                "Application after an explicit confirmation."
            ),
            input_schema=schema_object(
                properties={
                    **mutation,
                    "expected_manifest_digest": {
                        "type": "string",
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "expected_primary_ref": {
                        "type": "string",
                        "pattern": "^(skill|scenario):[a-zA-Z0-9_.-]+$",
                    },
                    "confirmed": {"const": True},
                },
                required=[
                    *mutation_required,
                    "expected_manifest_digest",
                    "expected_primary_ref",
                    "confirmed",
                ],
            ),
            output_schema=deepcopy(response),
            required_capability="applications.develop",
            side_effects="write",
            metadata={
                **metadata,
                "handler": "applications_development_delete",
            },
        ),
        RootMcpToolContract(
            id="applications.development.materialize",
            title="Materialize Application DEV revision",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Materialize one named revision into the isolated DEV runtime.",
            input_schema=schema_object(
                properties={
                    **mutation,
                    "revision": {"type": "string", "minLength": 1, "maxLength": 180},
                    "source_webspace_id": source_webspace,
                },
                required=[*mutation_required, "revision"],
            ),
            output_schema=deepcopy(response),
            required_capability="applications.develop",
            side_effects="write",
            metadata={**metadata, "handler": "applications_development_materialize"},
        ),
        RootMcpToolContract(
            id="applications.development.preview",
            title="Open Application DEV Preview",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Select the Application in the isolated DEV Preview without Workspace mutation.",
            input_schema=schema_object(
                properties={**mutation, "source_webspace_id": source_webspace},
                required=mutation_required,
            ),
            output_schema=deepcopy(response),
            required_capability="applications.develop",
            side_effects="write",
            metadata={**metadata, "handler": "applications_development_preview"},
        ),
        RootMcpToolContract(
            id="applications.development.create_trial",
            title="Create Application Trial",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Create one immutable Candidate and isolated local Trial from reviewed DEV source.",
            input_schema=schema_object(
                properties={
                    **mutation,
                    "source_webspace_id": source_webspace,
                    "permission_decision": {
                        "type": "boolean",
                        "description": (
                            "Explicit decision for permissions introduced by the Trial. "
                            "The authenticated actor is recorded by AdaOS and cannot be "
                            "supplied by the caller."
                        ),
                    },
                },
                required=mutation_required,
            ),
            output_schema=deepcopy(response),
            required_capability="applications.develop",
            side_effects="write",
            metadata={**metadata, "handler": "applications_development_create_trial"},
        ),
        RootMcpToolContract(
            id="applications.development.decide_trial",
            title="Decide Application Trial",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Record the human acceptance or rejection of the exact active Trial.",
            input_schema=schema_object(
                properties={**mutation, "accepted": {"type": "boolean"}},
                required=[*mutation_required, "accepted"],
            ),
            output_schema=deepcopy(response),
            required_capability="applications.develop",
            side_effects="write",
            metadata={**metadata, "handler": "applications_development_decide_trial"},
        ),
        RootMcpToolContract(
            id="applications.development.publish_link_trial",
            title="Publish link-only Application Trial",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Publish an accepted Candidate as an exact access-controlled link-only Trial.",
            input_schema=schema_object(
                properties={
                    **mutation,
                    "candidate_id": candidate_id,
                    "addresses_report_ids": reports,
                },
                required=[*mutation_required, "candidate_id"],
            ),
            output_schema=deepcopy(response),
            required_capability="applications.publish",
            side_effects="write",
            metadata={
                **metadata,
                "handler": "applications_development_publish_link_trial",
            },
        ),
        RootMcpToolContract(
            id="applications.development.publish_prerelease",
            title="Publish Application prerelease",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Move the canonical prerelease channel to one accepted immutable Candidate.",
            input_schema=schema_object(
                properties={
                    **mutation,
                    "candidate_id": candidate_id,
                    "expected_prerelease_digest": digest_or_null,
                    "addresses_report_ids": reports,
                    "background": {"type": "boolean"},
                    "source_webspace_id": source_webspace,
                },
                required=[
                    *mutation_required,
                    "candidate_id",
                    "expected_prerelease_digest",
                ],
            ),
            output_schema=deepcopy(response),
            required_capability="applications.publish",
            side_effects="write",
            metadata={
                **metadata,
                "handler": "applications_development_publish_prerelease",
            },
        ),
        RootMcpToolContract(
            id="applications.development.promote_stable",
            title="Stabilize Private Beta",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Stabilize the exact accepted Beta as Private Stable.",
            input_schema=schema_object(
                properties={
                    **mutation,
                    "candidate_id": candidate_id,
                    "expected_stable_digest": digest_or_null,
                },
                required=[*mutation_required, "candidate_id", "expected_stable_digest"],
            ),
            output_schema=deepcopy(response),
            required_capability="applications.publish",
            side_effects="write",
            metadata={**metadata, "handler": "applications_development_promote_stable"},
        ),
        RootMcpToolContract(
            id="applications.development.publish_to_registry",
            title="Publish Private Stable",
            surface=RootMcpSurface.DEVELOPMENT,
            summary=(
                "Publish the exact Private Stable release as Public Stable with its source "
                "and portable CBS projection."
            ),
            input_schema=schema_object(
                properties={
                    **mutation,
                    "release_digest": {
                        "type": "string",
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "release_notes": {"type": "string", "maxLength": 20000},
                },
                required=[*mutation_required, "release_digest", "release_notes"],
            ),
            output_schema=deepcopy(response),
            required_capability="applications.publish",
            side_effects="write",
            metadata={
                **metadata,
                "handler": "applications_development_publish_to_registry",
            },
        ),
        RootMcpToolContract(
            id="applications.development.publish_stable_source",
            title="Publish stable Application source",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Project the exact public stable source closure to the configured Git destination.",
            input_schema=schema_object(
                properties={
                    **mutation,
                    "release_digest": {
                        "type": "string",
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "release_notes": {"type": "string", "maxLength": 20000},
                },
                required=[*mutation_required, "release_digest", "release_notes"],
            ),
            output_schema=deepcopy(response),
            required_capability="applications.publish",
            side_effects="write",
            metadata={
                **metadata,
                "handler": "applications_development_publish_stable_source",
            },
        ),
    ]


    from adaos.services.applications.development_contract import typed_publication_response
    return [replace(contract, output_schema=typed) if (typed := typed_publication_response(contract.id, response))
            else contract for contract in result]


def _lifecycle_contracts() -> list[RootMcpToolContract]:
    """Common Core operational surface; no Builder-specific lifecycle policy."""
    digest = {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"}
    identity = {"application_id": {"type": "string", "minLength": 1},
                "webspace_id": {"type": "string"}}
    operation = {"operation_id": {"type": "string", "minLength": 1},
                 "plan_digest": digest, "idempotency_key": {"type": "string", "minLength": 1}}
    specs = [
        ("applications.lifecycle.source", "Resolve Core lifecycle for an authoring source", {
            "source_kind": {"enum": ["project", "skill", "scenario"]}, "source_id": {"type": "string", "minLength": 1},
            "webspace_id": {"type": "string"}}, ["source_kind", "source_id"], "applications.read", False),
        ("applications.lifecycle.operations", "Read correlated Core lifecycle operations", {**identity,
            "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, ["application_id"], "applications.read", False),
        ("applications.lifecycle.trials", "Read Core Trial inventory", {**identity,
            "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "offset": {"type": "integer", "minimum": 0},
            "include_storage": {"type": "boolean"}}, ["application_id"], "applications.read", False),
        ("applications.lifecycle.events", "Read Core lifecycle events", {
            "application_id": {"type": ["string", "null"]}, "cursor": {"type": ["string", "null"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, [], "applications.read", False),
        ("applications.lifecycle.prepare", "Prepare exact local Trial through Core", {**identity,
            "candidate_id": {"type": "string", "minLength": 1},
            "beta_data_source": {"enum": ["continue_beta", "stable_snapshot", "empty"]},
            "acknowledge_beta_data_reset": {"type": "boolean"},
            "idempotency_key": {"type": "string", "minLength": 1}},
            ["application_id", "candidate_id", "idempotency_key"], "applications.develop", True),
        ("applications.lifecycle.decide", "Decide exact local Candidate through Core", {**identity,
            "candidate_id": {"type": "string", "minLength": 1}, "expected_candidate_digest": digest,
            "accepted": {"type": "boolean"}, "acknowledge_write_loss": {"type": "boolean"},
            "idempotency_key": {"type": "string", "minLength": 1}},
            ["application_id", "candidate_id", "expected_candidate_digest", "accepted", "idempotency_key"], "applications.develop", True),
        ("applications.lifecycle.show", "Read Core Application lifecycle", identity,
         ["application_id"], "applications.read", False),
        ("applications.lifecycle.plan", "Review local Application lifecycle transition", {
            **identity, "action": {"enum": ["renew_beta", "promote_stable", "retain_local_beta", "deactivate_beta", "restore_stable", "uninstall", "uninstall_beta", "delete_trial", "recover_runtime", "select_runtime"]},
            "target_position_id": {"enum": ["private_beta", "private_stable"]}, "release_digest": digest,
            "expected_revision": digest, "candidate_id": {"type": ["string", "null"]},
            "acknowledge_write_loss": {"type": "boolean"},
            "idempotency_key": {"type": "string", "minLength": 1}},
         ["application_id", "action", "expected_revision", "idempotency_key"], "applications.plan", True),
        ("applications.lifecycle.apply", "Apply reviewed Core lifecycle transition", operation,
         list(operation), "applications.apply", True),
        ("applications.lifecycle.publish", "Stabilize reviewed Private Beta", {
            **operation, "recover": {"type": "boolean"}}, list(operation), "applications.publish", True),
        ("applications.lifecycle.finalize", "Stabilize Private Beta", {
            **identity, "candidate_id": {"type": "string", "minLength": 1}, "release_digest": digest,
            "expected_revision": digest, "idempotency_key": {"type": "string", "minLength": 1}},
         ["application_id", "candidate_id", "release_digest", "expected_revision", "idempotency_key"], "applications.publish", True),
        ("applications.lifecycle.recover", "Recover exact Core lifecycle operation", operation,
         list(operation), "applications.recover", True),
        ("applications.cancel_operation", "Cancel unstarted reviewed operation", operation,
         list(operation), "applications.plan", True),
    ]
    def output(tool_id):
        envelope = deepcopy(ROOT_MCP_RESPONSE_SCHEMA)
        if tool_id in {'applications.lifecycle.plan', 'applications.lifecycle.apply', 'applications.lifecycle.publish', 'applications.lifecycle.finalize',
                       'applications.lifecycle.recover', 'applications.cancel_operation'}:
            from adaos.services.applications.lifecycle_contract import lifecycle_operation_result_schema
            envelope['properties']['result'] = lifecycle_operation_result_schema()
        return envelope

    return [RootMcpToolContract(id=tool_id, title=title, surface=RootMcpSurface.OPERATIONS,
        summary=title + "; Core owns admission, data protection and operation history.",
        input_schema=schema_object(properties=properties, required=required),
        output_schema=output(tool_id), required_capability=capability,
        side_effects="write" if mutation else "none",
        metadata={"published_by": "plane:applications", "adapter": "adaos.sdk.applications",
                  "handler": tool_id.replace(".", "_")})
        for tool_id, title, properties, required, capability, mutation in specs]


def local_lifecycle_tool_capabilities() -> dict[str, str]:
    """Exact built-in Core contracts admitted by the authenticated node bridge."""
    return {contract.id: contract.required_capability for contract in [*_lifecycle_contracts(), *_release_link_contracts()]}


def _release_link_contracts() -> list[RootMcpToolContract]:
    from adaos.services.applications.lifecycle_contract import lifecycle_operation_schema

    text = {"type": "string"}
    webspace = {"type": "string", "minLength": 1, "maxLength": 160}
    link_id = {"type": "string", "pattern": "^[a-f0-9]{64}$"}
    release = {"release_digest": text, "version": text, "stage": {"enum": ["beta", "stable"]}}
    outputs = {
        "issue": ({**release, "link": text, "link_id": link_id, "recipient_ref": text, "zone": text,
                   "expires_at": {"type": "string", "format": "date-time"}}, "would_create_invitation"),
        "plan_install": ({**release, "title": text, "publisher_ref": text, "application_id": text,
                          "status": text, "operation": lifecycle_operation_schema()}, "would_prepare_installation"),
        "revoke": ({"ok": {"const": True}, "link_id": link_id}, "would_revoke_invitation"),
    }

    def output(suffix: str) -> dict[str, Any]:
        properties, simulation = outputs[suffix]
        envelope = deepcopy(ROOT_MCP_RESPONSE_SCHEMA)
        envelope["properties"]["result"] = {
            "type": "object", "properties": {**properties, simulation: {"const": True}},
            "anyOf": [{"required": [key for key in properties if key != "operation"]}, {"required": [simulation]}],
        }
        return envelope

    specs = [
        ("issue", "Create a private Beta or Stable invitation", {
            "application_id": {"type": "string", "minLength": 1}, "stage": {"enum": ["beta", "stable"]},
            "release_digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "expected_revision": {"type": "integer", "minimum": 1}, "webspace_id": webspace,
            "recipient_ref": {"type": "string", "pattern": "^subnet:[a-z0-9][a-z0-9_.-]{0,127}$"},
            "expires_at": {"type": "string", "format": "date-time"},
            "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 240},
        }, "applications.publish", {"sensitive_output_paths": ["result.link"],
                                      "webui_dialog_host_target": "applications.release_link.share"}),
        ("plan_install", "Review installation of a private release link", {
            "link": {"type": "string", "minLength": 1, "maxLength": 512}, "webspace_id": webspace,
        }, "applications.plan", {"sensitive_input_paths": ["link"],
                                 "webui_dialog_host_target": "applications.release_link.install"}),
        ("revoke", "Revoke a private release invitation", {"link_id": link_id}, "applications.publish", {}),
    ]
    return [RootMcpToolContract(id=f"applications.release_links.{suffix}", title=title,
        surface=RootMcpSurface.OPERATIONS, summary=title, side_effects="write", required_capability=capability,
        input_schema=schema_object(properties=properties, required=[key for key in properties if key != "webspace_id"]),
        output_schema=output(suffix),
        metadata={"published_by": "plane:applications", "adapter": "adaos.sdk.applications",
                  "handler": f"applications_release_links_{suffix}", **metadata})
        for suffix, title, properties, capability, metadata in specs]


def contracts() -> list[RootMcpToolContract]:
    from adaos.services.applications.lifecycle_contract import lifecycle_operation_schema, lifecycle_operation_result_schema
    from adaos.services.applications.release_contract import release_list_result_schema
    home_pin_responses = _home_pin_response_schemas()
    def response() -> dict[str, Any]:
        return deepcopy(ROOT_MCP_RESPONSE_SCHEMA)

    published = {
        "published_by": "plane:applications",
        "adapter": "adaos.sdk.applications",
    }
    review_decisions = {"type": "array", "minItems": 1, "maxItems": 50, "items": schema_object(properties={
        "report_id": {"type": "string", "minLength": 1},
        "expected_revision": {"type": "integer", "minimum": 1},
        "decision": {"enum": ["accept", "declined", "duplicate"]},
        "reason_code": {"type": ["string", "null"], "maxLength": 128},
    }, required=["report_id", "expected_revision", "decision"])}
    row_outcome = {
        "ok": {"type": "boolean"}, "report_id": {"type": "string"},
        "status": {"enum": ["accepted", "declined", "duplicate"]}, "revision": {"type": "integer", "minimum": 1},
        "ticket_refs": {"type": "array", "items": {"type": "string"}, "description": "Publisher Dev Ticket IDs accepted for this report."},
        "code": {"const": "revision_conflict"}, "current_revision": {"type": "integer", "minimum": 1},
        "reason": {"type": "string"}, "status_delivery": schema_object(properties={
            "status": {"type": "string"}, "retryable": {"type": "boolean"}, "error_type": {"type": "string"},
        }, required=["status", "retryable"]),
    }
    application_identity = schema_object(
        properties={
            "application_id": {"type": "string", "minLength": 1},
            "kind": {"enum": ["application", "project"]},
            "owner_application_id": {"type": ["string", "null"]},
            "revision": {"type": "integer", "minimum": 0},
            "display": {"type": "object"},
            "publisher": {"type": "object"},
            "protection": {"type": "object"},
            "visibility": {"type": "string"},
            "lifecycle": {"type": "string"},
            "aggregate_backed": {"type": "boolean"},
        },
        required=["application_id"],
        additional_properties=True,
    )
    revisioned_application_state = {
        "oneOf": [
            {"type": "null"},
            schema_object(
                properties={
                    "application_id": {"type": "string", "minLength": 1},
                    "revision": {"type": "integer", "minimum": 0},
                    "status": {"type": "string"},
                    "update_track": {"type": "string"},
                    "update_policy": {"type": "string"},
                    "installed_release_digest": {"type": ["string", "null"]},
                    "updated_at": {"type": ["string", "null"]},
                },
                required=["revision"],
                additional_properties=True,
            ),
        ]
    }
    release_identity = {
        "oneOf": [
            {"type": "null"},
            schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "version": {"type": ["string", "null"]},
                    "release_digest": {"type": ["string", "null"]},
                    "lifecycle": {"type": "string"},
                    "published_at": {"type": ["string", "null"]},
                },
                additional_properties=True,
            ),
        ]
    }
    effective_release = {
        "oneOf": [
            {"type": "null"},
            schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "version": {"type": ["string", "null"]},
                    "release_digest": {"type": ["string", "null"]},
                    "update_track": {"type": ["string", "null"]},
                    "reason": {"type": "string"},
                    "release": release_identity,
                },
                additional_properties=True,
            ),
        ]
    }
    trial_navigation_target = schema_object(
        properties={
            "intent": {"const": "webspace.open"},
            "expected_scenario_id": {"type": "string", "minLength": 1},
            "webspace_id": {"type": "string", "minLength": 1},
            "space_kind": {"type": "string", "minLength": 1},
            "candidate_id": {"type": "string", "minLength": 1},
            "candidate_digest": {"type": ["string", "null"]},
        },
        required=[
            "intent",
            "expected_scenario_id",
            "webspace_id",
            "space_kind",
            "candidate_id",
            "candidate_digest",
        ],
        additional_properties=False,
    )
    installed_navigation_target = schema_object(
        properties={
            "intent": {"const": "webspace.open"},
            "expected_scenario_id": {"type": "string", "minLength": 1},
            "webspace_id": {"type": "string", "minLength": 1},
            "space_kind": {"const": "workspace"},
            "application_id": {"type": "string", "minLength": 1},
            "release_digest": {"type": ["string", "null"]},
        },
        required=[
            "intent",
            "expected_scenario_id",
            "webspace_id",
            "space_kind",
            "application_id",
            "release_digest",
        ],
        additional_properties=False,
    )
    installed_modal_navigation_target = schema_object(
        properties={
            "intent": {"const": "desktop.open_modal"},
            "modal_id": {"type": "string", "minLength": 1},
            "application_ref": {"type": "string", "minLength": 1},
            "webspace_id": {"type": "string", "minLength": 1},
            "application_id": {"type": "string", "minLength": 1},
            "release_digest": {"type": ["string", "null"]},
        },
        required=[
            "intent",
            "modal_id",
            "application_ref",
            "webspace_id",
            "application_id",
            "release_digest",
        ],
        additional_properties=False,
    )
    effective_navigation = schema_object(
        properties={
            "schema": {"const": "adaos.application.effective_navigation.v1"},
            "status": {"enum": ["ready", "unavailable"]},
            "reason": {
                "enum": [
                    "installed_scenario_entrypoint",
                    "installed_modal_entrypoint",
                    "webspace_not_selected",
                    "webspace_projection_unavailable",
                    "not_installed_in_webspace",
                    "scenario_entrypoint_unavailable",
                ]
            },
            "target": {
                "oneOf": [
                    {"type": "null"},
                    installed_navigation_target,
                    installed_modal_navigation_target,
                ]
            },
        },
        required=["schema", "status", "reason", "target"],
        additional_properties=False,
    )
    local_development = {
        "oneOf": [
            {"type": "null"},
            schema_object(
                properties={
                    "exists": {"type": "boolean"},
                    "phase": {"type": "string"},
                    "status": {"type": "string"},
                    "revision": {"type": ["string", "null"]},
                    "stable": {"type": "boolean"},
                    "accepted": {"type": "boolean"},
                    "publication_status": {"type": "string"},
                    "builder": {"type": "object"},
                    "prototype_evidence": {"type": ["object", "null"]},
                    "automation_evidence": {"type": "object"},
                    "trial": schema_object(
                        properties={
                            "status": {"type": "string"},
                            "candidate_id": {"type": ["string", "null"]},
                            "candidate_digest": {"type": ["string", "null"]},
                            "release_digest": {"type": ["string", "null"]},
                            "version": {"type": ["string", "null"]},
                            "accepted": {"type": "boolean"},
                            "decided_at": {"type": ["string", "null"]},
                            "navigation_target": {
                                "oneOf": [
                                    {"type": "null"},
                                    trial_navigation_target,
                                ]
                            },
                            "evidence_present": {"type": "boolean"},
                        },
                        required=[
                            "status",
                            "candidate_id",
                            "candidate_digest",
                            "release_digest",
                            "accepted",
                            "navigation_target",
                            "evidence_present",
                        ],
                        additional_properties=False,
                    ),
                    "publication": schema_object(
                        properties={
                            "status": {"type": "string"},
                            "version": {"type": ["string", "null"]},
                            "published_at": {"type": ["string", "null"]},
                            "evidence_present": {"type": "boolean"},
                        },
                        required=["status", "evidence_present"],
                        additional_properties=False,
                    ),
                },
                additional_properties=True,
            ),
        ]
    }
    from adaos.services.applications.dashboard_contract import dashboard_schema

    application_record = schema_object(
        properties={
            "application": application_identity,
            "readme": {"type": "string", "maxLength": 32768,
                       "description": "Optional Application Markdown documentation. Empty when not provided."},
            "view": {"enum": ["full", "dashboard", "summary"]},
            "installed": {"type": "boolean"},
            "available": {"type": "boolean"},
            "update_available": {"type": "boolean"},
            "installation": revisioned_application_state,
            "subscription": revisioned_application_state,
            "installed_release": release_identity,
            "active_release": release_identity,
            "marketplace_release": release_identity,
            "prerelease_release": release_identity,
            "effective_release": effective_release,
            "channels": {"type": "object"},
            "dashboard": dashboard_schema(),
            "lifecycle": schema_object(properties={
                "schema": {"const": "adaos.application.lifecycle.v1"},
                "revision": {"type": "string"}, "observed_at": {"type": "string"},
                "freshness": {"enum": ["observed", "unavailable"]},
                "runtime": {"type": "object"}, "candidate": {"type": "object"},
                "installation": {"type": "object"}, "actions": {"type": "object"},
                "retained_betas": {"type": "array", "items": {"type": "object"}},
            }, additional_properties=True),
            "local_development": local_development,
            "effective_navigation": effective_navigation,
            "installation_summary": {"type": "object"},
            "attention": schema_object(
                properties={
                    "status": {
                        "enum": [
                            "degraded",
                            "action_required",
                            "progressing",
                            "suspended",
                            "update_available",
                            "current",
                            "available",
                            "unknown",
                        ]
                    },
                    "reason": {"type": "string"},
                    "message": {"type": "string"},
                    "requires_action": {"type": "boolean"},
                },
                required=["status", "reason", "message", "requires_action"],
                additional_properties=True,
            ),
            "contract_evolution": schema_object(
                properties={
                    "schema": {"const": "adaos.application.contract_posture.v1"},
                    "application_ref": {"type": "string"},
                    "consumer_digest": {"type": ["string", "null"]},
                    "posture": {"enum": ["unknown", "aligned", "compatible_legacy", "verification_due",
                                          "migration_ready", "action_required", "blocked", "degraded"]},
                    "assessment_count": {"type": "integer", "minimum": 0},
                    "ticket_count": {"type": "integer", "minimum": 0},
                    "assessments": {"type": "array", "items": {"type": "object"}},
                    "tickets": {"type": "array", "items": {"type": "object"}},
                },
                required=["schema", "application_ref", "posture", "assessment_count", "ticket_count"],
                additional_properties=True,
            ),
        },
        required=[
            "application",
            "installed",
            "available",
            "update_available",
            "installation",
            "subscription",
            "effective_release",
            "channels",
            "local_development",
            "effective_navigation",
            "installation_summary",
            "attention",
        ],
        additional_properties=True,
    )
    application_read_binding = {
        "schema": "adaos.root_mcp.webui_data_binding.v1",
        "transport_envelope": "node_root_mcp_bridge.v1",
        "record": {
            "identity_path": "application.application_id",
            "application_revision_path": "application.revision",
            "installation_revision_path": "installation.revision",
            "subscription_revision_path": "subscription.revision",
            "effective_release_digest_path": "effective_release.release_digest",
            "accepted_trial_path": "local_development.trial",
            "trial_navigation_target_path": (
                "local_development.trial.navigation_target"
            ),
            "effective_navigation_path": "effective_navigation",
            "effective_navigation_target_path": "effective_navigation.target",
            "publication_evidence_path": "local_development.publication",
        },
        "unavailable_state": {
            "availability_path": "available",
            "attention_status_path": "attention.status",
            "reason_path": "attention.reason",
            "message_path": "attention.message",
            "nullable_paths": [
                "installation",
                "subscription",
                "installed_release",
                "active_release",
                "marketplace_release",
                "prerelease_release",
                "effective_release",
                "local_development",
            ],
        },
    }
    identity = {
        "application_id": {"type": "string"},
        "expected_revision": {"type": "integer", "minimum": 0},
        "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 240},
    }
    component_projection = schema_object(
        properties={
            "component_ref": {"type": "string"},
            "kind": {"type": "string"},
            "component_id": {"type": "string"},
            "ownership": {"type": "string"},
            "placement_mode": {"type": ["string", "null"]},
            "placement_status": {
                "enum": ["active", "desired", "disabled", "not_placed"]
            },
            "installed": {"type": "boolean"},
            "installable": {"type": "boolean"},
            "relocatable": {"type": "boolean"},
            "removable": {"type": "boolean"},
            "deployment_revision": {"type": ["integer", "null"], "minimum": 0},
            "desired_node_ids": {"type": "array", "items": {"type": "string"}},
            "observed_node_ids": {"type": "array", "items": {"type": "string"}},
            "runtime_status": {"type": "string"},
        },
        required=[
            "component_ref",
            "placement_status",
            "installed",
            "installable",
            "relocatable",
            "removable",
            "deployment_revision",
        ],
        additional_properties=True,
    )
    placement_projection = schema_object(
        properties={
            "placement_id": {"type": "string"},
            "component_ref": {"type": "string"},
            "node_id": {"type": ["string", "null"]},
            "desired": {"type": "boolean"},
            "desired_mode": {"type": "string"},
            "runtime_status": {"type": "string"},
            "sync_status": {"type": "string"},
            "deployment_revision": {"type": ["integer", "null"], "minimum": 0},
        },
        required=[
            "placement_id",
            "component_ref",
            "desired",
            "desired_mode",
            "runtime_status",
            "sync_status",
            "deployment_revision",
        ],
        additional_properties=True,
    )
    node_option = schema_object(
        properties={
            "node_id": {"type": "string"},
            "score": {"type": "integer"},
            "already_active": {"type": "boolean"},
            "architecture": {"type": "string"},
            "runtime_version": {"type": "string"},
            "labels": {"type": "object"},
            "headroom": {"type": "object"},
            "reasons": {"type": "array", "items": {"type": "string"}},
        },
        required=["node_id", "score", "already_active", "reasons"],
        additional_properties=False,
    )
    dynamic_form_field = schema_object(
        properties={
            "id": {"type": "string", "minLength": 1},
            "type": {
                "enum": [
                    "shortText",
                    "number",
                    "integer",
                    "email",
                    "url",
                    "date",
                    "time",
                    "dateTime",
                    "toggle",
                    "dropdown",
                    "tagInput",
                    "password",
                ]
            },
            "label": {"type": "string"},
            "helpText": {"type": "string"},
            "required": {"type": "boolean"},
            "options": {"type": "array", "items": {"type": "object"}},
        },
        required=["id", "type", "label", "required"],
        additional_properties=True,
    )
    setup_editor = schema_object(
        properties={
            "id": {"type": "string", "minLength": 1},
            "application_id": {"type": "string"},
            "release_digest": {
                "type": "string",
                "pattern": "^sha256:[0-9a-f]{64}$",
            },
            "component_ref": {"type": "string", "pattern": "^(?:(?:skill|scenario):|application:storage$)"},
            "slot": {"type": "string"},
            "expected_revision": {"type": "integer", "minimum": 0},
            "present": {"type": "boolean"},
            "required": {"type": "boolean"},
            "fields": {
                "type": "array",
                "items": dynamic_form_field,
                "maxItems": 200,
            },
            "values": {"type": "object"},
            "supported": {"type": "boolean"},
            "applies_to": {"const": "new_candidates"},
            "existing_data_relocated": {"type": "boolean"},
            "unsupported_fields": {
                "type": "array",
                "items": schema_object(
                    properties={
                        "field_id": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    required=["field_id", "reason"],
                ),
            },
        },
        required=[
            "id",
            "application_id",
            "release_digest",
            "component_ref",
            "expected_revision",
            "fields",
            "values",
        ],
        additional_properties=False,
    )
    provider_setup_editor = schema_object(
        properties={
            "id": {"type": "string", "minLength": 1},
            "application_id": {"type": "string"},
            "release_digest": {
                "type": "string",
                "pattern": "^sha256:[0-9a-f]{64}$",
            },
            "provider_id": {"type": "string", "minLength": 1},
            "expected_revision": {"type": "integer", "minimum": 0},
            "fields": {
                "type": "array",
                "items": dynamic_form_field,
                "maxItems": 32,
            },
            "values": {"type": "object"},
            "present_fields": {
                "type": "array",
                "items": {"type": "string"},
            },
            "missing_fields": {
                "type": "array",
                "items": {"type": "string"},
            },
            "supported": {"type": "boolean"},
        },
        required=[
            "id",
            "application_id",
            "release_digest",
            "provider_id",
            "expected_revision",
            "fields",
            "values",
            "present_fields",
            "missing_fields",
            "supported",
        ],
        additional_properties=False,
    )
    setup_surface = schema_object(
        properties={
            "schema": {"const": "adaos.application.setup_surface.v1"},
            "application_id": {"type": "string"},
            "release_digest": {
                "type": "string",
                "pattern": "^sha256:[0-9a-f]{64}$",
            },
            "available": {"type": "boolean"},
            "storage": {
                "type": ["object", "null"],
                "properties": {
                    "schema": {"const": "adaos.application.storage_settings.v1"},
                    "application_id": {"type": "string"},
                    "revision": {"type": "integer", "minimum": 0},
                    "values": {"type": "object"},
                    "configured": {"type": "boolean"},
                    "status": {"enum": ["mounted", "unavailable", "not_configured"]},
                    "available_volumes": {"type": "array", "maxItems": 64, "items": {
                        "type": "object", "properties": {"ref": {"type": "string"}, "label": {"type": "string"}},
                        "required": ["ref", "label"], "additionalProperties": False}},
                    "form_schema": {"type": "object"},
                    "applies_to": {"const": "new_candidates"},
                    "existing_data_relocated": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
            "reason": {"type": ["string", "null"]},
            "contract": {"type": ["object", "null"]},
            "state": {"type": ["object", "null"]},
            "configuration": {
                "type": "array",
                "items": {"type": "object"},
            },
            "provider_configuration": {
                "type": "array",
                "items": {"type": "object"},
            },
            "editors": schema_object(
                properties={
                    "settings": {
                        "type": "array",
                        "items": setup_editor,
                        "maxItems": 200,
                    },
                    "credentials": {
                        "type": "array",
                        "items": setup_editor,
                        "maxItems": 200,
                    },
                    "providers": {
                        "type": "array",
                        "items": provider_setup_editor,
                        "maxItems": 32,
                    },
                },
                required=["settings", "credentials", "providers"],
            ),
        },
        required=[
            "schema",
            "application_id",
            "release_digest",
            "available",
            "configuration",
            "provider_configuration",
            "editors",
        ],
    )
    access_subject = schema_object(
        properties={
            "subject_ref": {"type": "string", "minLength": 1},
            "kind": {"enum": ["user", "guest", "child"]},
            "display_label": {"type": "string", "minLength": 1},
            "display_label_source": {"enum": ["profile", "subject_ref"]},
            "initials": {"type": "string"},
            "membership_summary": {"type": "string"},
            "membership_count": {"type": "integer", "minimum": 0},
            "primary_role": {"type": "string"},
            "application_access_count": {"type": "integer", "minimum": 0},
            "eligible_for_application_access": {"type": "boolean"},
            "profile": {"type": "object"},
            "memberships": {"type": "array", "items": {"type": "object"}},
            "application_access": {
                "type": "array",
                "items": {"type": "object"},
            },
            "invite": {"type": "object"},
        },
        required=[
            "subject_ref",
            "kind",
            "display_label",
            "eligible_for_application_access",
        ],
        additional_properties=True,
    )
    users_access_surface = schema_object(
        properties={
            "schema": {"const": "adaos.users_access.surface.v1"},
            **{
                section: {
                    "type": "array",
                    "items": access_subject,
                    "maxItems": 1000,
                }
                for section in ("people", "guests", "children", "subjects")
            },
            **{
                section: {
                    "type": "array",
                    "items": {"type": "object"},
                    "maxItems": 1000,
                }
                for section in (
                    "devices",
                    "sessions",
                    "application_access",
                    "permissions",
                    "activity",
                )
            },
            "activity_page": schema_object(
                properties={
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                    "has_more": {"type": "boolean"},
                },
                required=["limit", "has_more"],
            ),
            "diagnostics": {"type": "object"},
        },
        required=[
            "schema",
            "people",
            "guests",
            "children",
            "subjects",
            "devices",
            "sessions",
            "application_access",
            "permissions",
            "activity",
            "activity_page",
            "diagnostics",
        ],
        additional_properties=False,
    )
    connected_account = schema_object(
        properties={
            "account_id": {"type": "string", "minLength": 1},
            "provider_id": {"type": "string", "minLength": 1},
            "subject_ref": {"type": "string", "minLength": 1},
            "mode": {"enum": ["delegated_user", "app_service"]},
            "scopes": {
                "type": "array",
                "items": {"type": "string"},
                "uniqueItems": True,
            },
            "status": {
                "enum": ["missing", "connected", "expired", "revoked", "denied"]
            },
            "token_expires_at": {"type": ["string", "number", "null"]},
            "scope_changed_at": {"type": ["string", "null"]},
            "revision": {"type": "integer", "minimum": 1},
            "created_at": {"type": "string"},
            "updated_at": {"type": "string"},
        },
        required=[
            "account_id",
            "provider_id",
            "subject_ref",
            "mode",
            "scopes",
            "status",
            "revision",
        ],
        additional_properties=False,
    )
    permission_declaration = schema_object(
        properties={
            "id": {"type": "string", "minLength": 1},
            "title": {"type": "string"},
            "purpose": {"type": "string"},
            "authorization_details": {"type": "object"},
            "approval_policy": {"type": "string"},
            "sensitive": {"type": "boolean"},
        },
        required=["id", "purpose", "approval_policy"],
        additional_properties=False,
    )
    role_declaration = schema_object(
        properties={
            "id": {"type": "string", "minLength": 1},
            "title": {"type": "string", "minLength": 1},
            "grants": {
                "type": "array",
                "items": {"type": "string"},
                "uniqueItems": True,
            },
            "assignable_to": {
                "type": "array",
                "items": {"type": "string"},
                "uniqueItems": True,
            },
            "default_for": {"type": "object"},
            "requires_permissions": {
                "type": "array",
                "items": {"type": "string"},
                "uniqueItems": True,
            },
            "sensitive": {"type": "boolean"},
        },
        required=[
            "id",
            "title",
            "grants",
            "assignable_to",
            "default_for",
            "requires_permissions",
        ],
        additional_properties=False,
    )
    access_grant = schema_object(
        properties={
            "schema": {"const": "adaos.application.access_grant.v1"},
            "grant_id": {"type": "string", "minLength": 1},
            "subject_ref": {"type": "string", "minLength": 1},
            "application_id": {"type": "string", "minLength": 1},
            "application_roles": {
                "type": "array",
                "items": {"type": "string"},
                "uniqueItems": True,
            },
            "permission_ceiling": {
                "type": "array",
                "items": {"type": "string"},
                "uniqueItems": True,
            },
            "explicit_denies": {
                "type": "array",
                "items": {"type": "string"},
                "uniqueItems": True,
            },
            "constraints": {"type": "object"},
            "issuer_ref": {"type": "string"},
            "reviewed_permission_profile_digest": {"type": "string"},
            "status": {"type": "string"},
            "expires_at": {"type": ["string", "null"]},
            "revision": {"type": "integer", "minimum": 1},
            "created_at": {"type": "string"},
            "updated_at": {"type": "string"},
        },
        required=[
            "schema",
            "grant_id",
            "subject_ref",
            "application_id",
            "application_roles",
            "permission_ceiling",
            "explicit_denies",
            "constraints",
            "issuer_ref",
            "reviewed_permission_profile_digest",
            "status",
            "expires_at",
            "revision",
            "created_at",
            "updated_at",
        ],
        additional_properties=False,
    )
    permission_profile = schema_object(
        properties={
            "schema": {"type": "string"},
            "required": {
                "type": "array",
                "items": permission_declaration,
            },
            "optional": {
                "type": "array",
                "items": permission_declaration,
            },
            "secrets": {"type": "array", "items": {"type": "object"}},
            "data_practices": {"type": "object"},
            "llm_model_use": {"type": "array", "items": {"type": "object"}},
            "notifications": {"type": "array", "items": {"type": "object"}},
            "background_actions": {
                "type": "array",
                "items": {"type": "object"},
            },
            "external_providers": {
                "type": "array",
                "items": {"type": "object"},
            },
            "privacy_labels": {"type": "object"},
        },
        required=["schema", "required", "optional"],
        additional_properties=True,
    )
    permission_section = schema_object(
        properties={
            "profile": permission_profile,
            "digest": {"type": ["string", "null"]},
            "privacy_report": {"type": ["object", "null"]},
            "badges": {"type": "array", "items": {"type": "object"}},
        },
        required=["profile", "digest", "privacy_report", "badges"],
        additional_properties=False,
    )
    access_surface = schema_object(
        properties={
            "schema": {"const": "adaos.application.access_surface.v1"},
            "application": {"type": "object"},
            "release": {"type": "object"},
            "installation": {"type": ["object", "null"]},
            "sections": schema_object(
                properties={
                    "permissions": permission_section,
                    "access": {
                        "type": "array",
                        "items": access_grant,
                        "maxItems": 5000,
                    },
                    "roles": {
                        "type": "array",
                        "items": role_declaration,
                        "maxItems": 500,
                    },
                    "connected_accounts": {
                        "type": "array",
                        "items": connected_account,
                        "maxItems": 1000,
                    },
                    "release_readiness": {"type": ["object", "null"]},
                    "activity": {"type": "array", "items": {"type": "object"}},
                    "activity_page": schema_object(
                        properties={
                            "limit": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 200,
                            },
                            "has_more": {"type": "boolean"},
                        },
                        required=["limit", "has_more"],
                    ),
                },
                required=[
                    "permissions",
                    "access",
                    "roles",
                    "connected_accounts",
                    "release_readiness",
                    "activity",
                    "activity_page",
                ],
                additional_properties=False,
            ),
        },
        required=["schema", "application", "release", "installation", "sections"],
        additional_properties=False,
    )
    string_list = {
        "oneOf": [
            {
                "type": "array",
                "items": {"type": "string"},
                "uniqueItems": True,
            },
            {"type": "string", "maxLength": 8_000},
        ]
    }
    evidence_item = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "kind": {"type": "string", "maxLength": 80},
            "mime_type": {"type": "string", "maxLength": 120},
            "size_bytes": {"type": "integer", "minimum": 0, "maximum": 10_000_000},
            "digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "artifact_ref": {"type": "string", "minLength": 1, "maxLength": 300},
            "url": {"type": "string", "maxLength": 2000},
            "archive": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "expanded_size_bytes": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 50_000_000,
                    },
                    "entries": {
                        "type": "array",
                        "items": {"type": "string", "maxLength": 500},
                        "maxItems": 1000,
                    },
                },
                "required": ["expanded_size_bytes", "entries"],
            },
        },
        "required": ["mime_type", "size_bytes", "digest", "artifact_ref"],
    }
    return [
        RootMcpToolContract(
            id="applications.list",
            title="List Applications",
            surface=RootMcpSurface.OPERATIONS,
            summary=(
                "List bounded installed and Catalog Application models. Explicit read constraints and "
                "current-summary cursor traversals use the verified indexed registry profile and return its "
                "current membership cut. Plain offset calls may omit the registry witness. Reuse the same "
                "filters and returned next_cursor to continue a traversal; changed or unsupported cuts fail explicitly."
            ),
            input_schema=schema_object(
                properties={
                    "installed_only": {"type": "boolean"},
                    "catalog_only": {"type": "boolean"},
                    "available_only": {"type": "boolean"},
                    "developed_only": {"type": "boolean"},
                    "include_projects": {
                        "type": "boolean",
                        "default": False,
                    },
                    "owner_application_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                    },
                    "view": {
                        "type": "string",
                        "enum": ["summary", "full"],
                        "default": "summary",
                    },
                    "query": {"type": "string", "maxLength": 200},
                    "offset": {"type": "integer", "minimum": 0, "maximum": 2**63 - 102, "default": 0},
                    "cursor": {"type": "string", "maxLength": MAX_REGISTRY_CURSOR_LENGTH,
                               "description": "Optional current-summary cursor. Empty string starts a traversal. Do not combine with nonzero offset or change filters/page size."},
                    "read": {**_registry_read_schema(),
                             "description": "Optional consistency constraint. at_least/exact require a cut from the same query. The response returns the current membership cut."},
                    "aggregate_only": {"type": "boolean", "default": False,
                                       "description": "Aggregate change snapshot. Use cursor and include_projects=true. installed_only can select installed Applications and locally selected Betas. Omit other filters and webspace_id."},
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_REGISTRY_PAGE_ITEMS,
                        "default": DEFAULT_REGISTRY_PAGE_ITEMS,
                    },
                    "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                }
            ),
            output_schema=result_response(
                schema_object(
                    properties={
                        "applications": {
                            "type": "array",
                            "items": application_record,
                            "maxItems": MAX_REGISTRY_PAGE_ITEMS,
                        },
                        "page": schema_object(
                            properties={
                                "offset": {"type": "integer", "minimum": 0, "maximum": 2**63 - 102},
                                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS},
                                "returned": {"type": "integer", "minimum": 0, "maximum": MAX_REGISTRY_PAGE_ITEMS},
                                "has_more": {"type": "boolean"},
                                "next_cursor": {"type": ["string", "null"], "maxLength": MAX_REGISTRY_CURSOR_LENGTH},
                                **_registry_read_witness_properties(),
                            },
                            required=["offset", "limit", "returned", "has_more"],
                        ),
                    },
                    required=["applications", "page"],
                ),
                error_schema=_registry_read_error_schema(),
            ),
            required_capability="applications.read",
            metadata={
                **published,
                "handler": "applications_list",
                "registry_provider": "applications",
                "read_profile": "application_catalog_page",
                "registry_read_profile": application_registry_read_profile(),
                "webui_data_binding": {
                    **application_read_binding,
                    "result_paths": {
                        "records": "response.result.applications",
                    },
                },
            },
        ),
        RootMcpToolContract(
            id="applications.changes", title="Observe committed Application changes",
            surface=RootMcpSurface.OPERATIONS, stability="experimental",
            summary=("Read ordered invalidations for the aggregate, installed, or public catalog identified by the cut from applications.list. "
                     "A filtered batch can return zero changes and advance its checkpoint. Continue with next_cut and has_more. "
                     "Re-read upserts with applications.show (view=summary). On resync, start a snapshot for the same catalog."),
            input_schema=schema_object(properties={
                "after": _registry_cut_schema(),
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_REGISTRY_CHANGE_BATCH_ITEMS, "default": DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS},
            }, required=["after"]),
            output_schema=result_response(_registry_change_batch_schema(
                cut_schema=_registry_cut_schema(),
                change_schema=_registry_change_schema(
                    revision_schema={"type": "integer", "minimum": 1},
                ),
            ), error_schema=_registry_read_error_schema()),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_changes", "registry_provider": "applications",
                      "read_profile": "aggregate_catalog_changes",
                      "registry_read_profile": application_registry_read_profile()},
        ),
        RootMcpToolContract(
            id="applications.show",
            title="Show Application",
            surface=RootMcpSurface.OPERATIONS,
            summary=(
                "Read one Application. The summary view uses addressed aggregate lookup, returns a registry cut "
                "and reports an absent Application as not_found. Optional at_least/exact constraints check a prior cut. "
                "Full and dashboard retain their existing detailed views."
            ),
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string", "minLength": 1, "maxLength": 128},
                    "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                    "read": {**_registry_read_schema(),
                             "description": "Optional consistency constraint for summary view. at_least/exact require a cut from this Application summary."},
                    "view": {"type": "string", "enum": ["full", "dashboard", "summary"], "default": "full",
                             "description": "summary reads the current local aggregate through verified Root ingress without an explicit webspace_id."},
                },
                required=["application_id"],
            ),
            output_schema=result_response(
                schema_object(
                    properties={"application": application_record,
                                "registry": schema_object(properties={
                                    **_registry_read_witness_properties(addressed=True),
                                }, required=["resource_ref", "resource_revision", *_registry_read_witness_fields])},
                    required=["application"],
                ),
                error_schema=_registry_read_error_schema(),
            ),
            required_capability="applications.read",
            metadata={
                **published,
                "handler": "applications_show",
                "registry_provider": "applications",
                "read_profile": "application_catalog_get",
                "registry_read_profile": application_registry_read_profile(),
                "webui_data_binding": {
                    **application_read_binding,
                    "result_paths": {
                        "record": "response.result.application",
                        "dashboard": "response.result.application.dashboard",
                        "dashboard_positions": "response.result.application.dashboard.positions",
                    },
                    "not_found": {
                        "transport_status": "error",
                        "error_type": "FileNotFoundError",
                    },
                },
            },
        ),
        _federated_release_tool(published),
        _node_availability_tool(published),
        _cbs_summary_tool(published),
        _release_tool_interface_tool(published),
        _cbs_requirements_tool(published),
        _cbs_requirement_contracts_tool(published),
        _development_cbs_tool(published),
        _package_impact_tool(published),
        _cbs_dependency_impact_tool(published),
        RootMcpToolContract(
            id="applications.assess_updates",
            title="Assess Application updates",
            surface=RootMcpSurface.OPERATIONS,
            summary="Assess installed Applications and return bounded update eligibility without mutation.",
            input_schema=schema_object(
                properties={
                    "application_ids": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1, "maxLength": 128},
                        "maxItems": 100,
                        "uniqueItems": True,
                    },
                    "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                }
            ),
            output_schema=response(),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_assess_updates"},
        ),
        RootMcpToolContract(
            id="applications.plan_updates",
            title="Plan available Application updates",
            surface=RootMcpSurface.OPERATIONS,
            summary="Persist an exact reviewable batch of eligible Application updates.",
            input_schema=schema_object(
                properties={
                    "application_ids": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1, "maxLength": 128},
                        "maxItems": 100,
                        "uniqueItems": True,
                    },
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 240,
                    },
                    "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                },
                required=["idempotency_key"],
            ),
            output_schema=response(),
            required_capability="applications.plan",
            side_effects="write",
            metadata={**published, "handler": "applications_plan_updates"},
        ),
        RootMcpToolContract(
            id="applications.get_update_batch",
            title="Get Application update batch",
            surface=RootMcpSurface.OPERATIONS,
            summary="Read one exact update batch with its review plan and durable outcomes.",
            input_schema=schema_object(
                properties={
                    "batch_id": {
                        "type": "string",
                        "pattern": "^appbatch\\.[0-9a-f]{32}$",
                    }
                },
                required=["batch_id"],
            ),
            output_schema=response(),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_get_update_batch"},
        ),
        RootMcpToolContract(
            id="applications.apply_updates",
            title="Apply reviewed Application updates",
            surface=RootMcpSurface.OPERATIONS,
            summary="Apply or resume one exact reviewed update batch and preserve partial outcomes.",
            input_schema=schema_object(
                properties={
                    "batch_id": {
                        "type": "string",
                        "pattern": "^appbatch\\.[0-9a-f]{32}$",
                    },
                    "plan_digest": {
                        "type": "string",
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 240,
                    },
                    "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                },
                required=["batch_id", "plan_digest", "idempotency_key"],
            ),
            output_schema=response(),
            required_capability="applications.apply",
            side_effects="write",
            metadata={**published, "handler": "applications_apply_updates"},
        ),
        RootMcpToolContract(
            id="applications.list_components",
            title="List Application components",
            surface=RootMcpSurface.OPERATIONS,
            summary=(
                "List the owned and dependency components of one Application "
                "with bounded desired and observed execution placement."
            ),
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                },
                required=["application_id"],
            ),
            output_schema=result_response(
                schema_object(
                    properties={
                        "application_id": {"type": "string"},
                        "deployment_revision": {
                            "type": ["integer", "null"],
                            "minimum": 0,
                        },
                        "components": {
                            "type": "array",
                            "items": component_projection,
                            "maxItems": 500,
                        },
                    },
                    required=["application_id", "deployment_revision", "components"],
                )
            ),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_list_components"},
        ),
        RootMcpToolContract(
            id="applications.list_placements",
            title="List Application execution placements",
            surface=RootMcpSurface.OPERATIONS,
            summary=(
                "Compare bounded desired and observed Application execution "
                "at component and node granularity."
            ),
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "component_ref": {"type": ["string", "null"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                },
                required=["application_id"],
            ),
            output_schema=result_response(
                schema_object(
                    properties={
                        "schema": {"const": "adaos.application.placement_options.v1"},
                        "application_id": {"type": "string"},
                        "deployment_id": {"type": ["string", "null"]},
                        "expected_revision": {"type": "integer", "minimum": 0},
                        "component_ref": {"type": ["string", "null"]},
                        "placements": {
                            "type": "array",
                            "items": placement_projection,
                            "maxItems": 500,
                        },
                        "eligible_nodes": {
                            "type": "array",
                            "items": node_option,
                            "maxItems": 100,
                        },
                        "rejected_nodes": {
                            "type": "array",
                            "items": schema_object(
                                properties={
                                    "node_id": {"type": "string"},
                                    "reason": {"type": "string"},
                                },
                                required=["node_id", "reason"],
                            ),
                            "maxItems": 100,
                        },
                        "truncated": {"type": "boolean"},
                    },
                    required=[
                        "schema",
                        "application_id",
                        "expected_revision",
                        "placements",
                        "eligible_nodes",
                        "rejected_nodes",
                        "truncated",
                    ],
                )
            ),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_list_placements"},
        ),
        RootMcpToolContract(
            id="applications.setup.show",
            title="Show Application setup",
            surface=RootMcpSurface.OPERATIONS,
            summary=(
                "Read the exact release-owned setup contract, secret-redacted "
                "readiness state and typed configuration revisions."
            ),
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "release_digest": {
                        "type": ["string", "null"],
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                },
                required=["application_id"],
            ),
            output_schema=result_response(
                schema_object(
                    properties={"setup": setup_surface},
                    required=["setup"],
                )
            ),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_setup_show"},
        ),
        RootMcpToolContract(
            id="applications.setup.configure",
            title="Configure Application component",
            surface=RootMcpSurface.OPERATIONS,
            summary=(
                "CAS-update typed non-secret values declared by the exact "
                "Application release setup contract, or the native enrolled-volume "
                "storage policy. Storage changes apply to new Candidates, not existing data."
            ),
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "release_digest": {
                        "type": "string",
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "component_ref": {
                        "type": "string",
                        "pattern": "^(?:(?:skill|scenario):|application:storage$)",
                    },
                    "values": {"type": "object"},
                    "expected_revision": {"type": "integer", "minimum": 0},
                    "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                },
                required=[
                    "application_id",
                    "release_digest",
                    "component_ref",
                    "values",
                    "expected_revision",
                ],
            ),
            output_schema=response(),
            required_capability="applications.apply",
            side_effects="write",
            metadata={**published, "handler": "applications_setup_configure"},
        ),
        RootMcpToolContract(
            id="applications.setup.credential",
            title="Bind Application credential",
            surface=RootMcpSurface.OPERATIONS,
            summary=(
                "Write or revoke one purpose-bound credential through the node "
                "vault; responses and durable setup state never contain its value."
            ),
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "release_digest": {
                        "type": "string",
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "component_ref": {
                        "type": "string",
                        "pattern": "^(skill|scenario):",
                    },
                    "slot": {"type": "string", "minLength": 1, "maxLength": 128},
                    "value": {"type": ["string", "null"], "maxLength": 65536},
                    "expected_revision": {"type": "integer", "minimum": 0},
                    "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                },
                required=[
                    "application_id",
                    "release_digest",
                    "component_ref",
                    "slot",
                    "value",
                    "expected_revision",
                ],
            ),
            output_schema=response(),
            required_capability="applications.apply",
            side_effects="write",
            metadata={
                **published,
                "handler": "applications_setup_credential",
                "sensitive_input_paths": ["value"],
            },
        ),
        RootMcpToolContract(
            id="applications.setup.provider",
            title="Configure external provider",
            surface=RootMcpSurface.OPERATIONS,
            summary=(
                "Configure one release-declared node provider. Secret values "
                "are written only to the node vault and are never returned."
            ),
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "release_digest": {
                        "type": "string",
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "provider_id": {"type": "string", "minLength": 1},
                    "values": {"type": "object"},
                    "expected_revision": {"type": "integer", "minimum": 0},
                    "webspace_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 160,
                    },
                },
                required=[
                    "application_id",
                    "release_digest",
                    "provider_id",
                    "values",
                    "expected_revision",
                ],
            ),
            output_schema=response(),
            required_capability="applications.apply",
            side_effects="write",
            metadata={
                **published,
                "handler": "applications_setup_provider",
                "sensitive_input_paths": ["values.client_secret"],
            },
        ),
        RootMcpToolContract(
            id="applications.list_home_targets",
            title="List Application Home targets",
            surface=RootMcpSurface.OPERATIONS,
            summary="List non-development desktops and the current Home pin state for one installed Application.",
            input_schema=schema_object(
                properties={"application_id": {"type": "string"}},
                required=["application_id"],
            ),
            output_schema=home_pin_responses["list"],
            required_capability="applications.read",
            metadata={**published, "handler": "applications_list_home_targets"},
        ),
        RootMcpToolContract(
            id="applications.set_home_pin",
            title="Set Application Home pin",
            surface=RootMcpSurface.OPERATIONS,
            summary="Pin or unpin one installed Application on the selected Home without changing installation state.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "pinned": {"type": "boolean"},
                    "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                },
                required=["application_id", "pinned"],
            ),
            output_schema=home_pin_responses["set"],
            required_capability="applications.apply",
            side_effects="write",
            metadata={**published, "handler": "applications_set_home_pin"},
        ),
        RootMcpToolContract(
            id="applications.set_home_pins",
            title="Set Application Home desktops",
            surface=RootMcpSurface.OPERATIONS,
            summary="Replace the bounded set of desktops where an installed Application is pinned to Home.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "webspace_ids": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1, "maxLength": 160},
                        "uniqueItems": True,
                        "maxItems": 100,
                    },
                },
                required=["application_id", "webspace_ids"],
            ),
            output_schema=home_pin_responses["set_many"],
            required_capability="applications.apply",
            side_effects="write",
            metadata={**published, "handler": "applications_set_home_pins"},
        ),
        RootMcpToolContract(
            id="applications.reorder_home",
            title="Reorder Application on Home",
            surface=RootMcpSurface.OPERATIONS,
            summary="Move one pinned Application while preserving the complete Home projection.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "to_index": {"type": "integer", "minimum": 0},
                    "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                },
                required=["application_id", "to_index"],
            ),
            output_schema=response(),
            required_capability="applications.apply",
            side_effects="write",
            metadata={**published, "handler": "applications_reorder_home"},
        ),
        RootMcpToolContract(
            id="applications.update_settings",
            title="Update Application settings",
            surface=RootMcpSurface.OPERATIONS,
            summary="Atomically update auto-update and public pre-release preferences without a separate review dialog.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "auto_update_enabled": {"type": "boolean"},
                    "use_prerelease": {"type": "boolean"},
                    "paused": {"type": "boolean"},
                    "expected_revision": {"type": "integer", "minimum": 0},
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 240,
                    },
                    "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                },
                required=[
                    "application_id",
                    "auto_update_enabled",
                    "use_prerelease",
                    "expected_revision",
                    "idempotency_key",
                ],
            ),
            output_schema=response(),
            required_capability="applications.apply",
            side_effects="write",
            metadata={**published, "handler": "applications_update_settings"},
        ),
        RootMcpToolContract(
            id="applications.access.show",
            title="Show Application access",
            surface=RootMcpSurface.OPERATIONS,
            summary="Read permissions, grants, roles, connected accounts, readiness and activity for one Application.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "release_digest": {"type": ["string", "null"]},
                    "activity_limit": {"type": "integer", "minimum": 1, "maximum": 200},
                },
                required=["application_id"],
            ),
            output_schema=result_response(
                schema_object(
                    properties={"access": access_surface},
                    required=["access"],
                )
            ),
            required_capability="applications.read",
            metadata={
                **published,
                "handler": "applications_access_show",
                "webui_data_binding": {
                    "schema": "adaos.root_mcp.webui_data_binding.v1",
                    "transport_envelope": "node_root_mcp_bridge.v1",
                    "result_paths": {
                        "sections": "response.result.access.sections",
                        "permissions": (
                            "response.result.access.sections.permissions"
                        ),
                        "grants": "response.result.access.sections.access",
                        "roles": "response.result.access.sections.roles",
                        "required_permissions": (
                            "response.result.access.sections.permissions.profile.required"
                        ),
                        "optional_permissions": (
                            "response.result.access.sections.permissions.profile.optional"
                        ),
                        "declared_permission_ids": (
                            "response.result.access.sections.permissions.privacy_report."
                            "declared.permissions"
                        ),
                        "connected_accounts": (
                            "response.result.access.sections.connected_accounts"
                        ),
                        "release_readiness": (
                            "response.result.access.sections.release_readiness"
                        ),
                        "activity": "response.result.access.sections.activity",
                    },
                    "grant_record": {
                        "identity_path": "grant_id",
                        "revision_path": "revision",
                        "create_expected_revision": 0,
                        "update_expected_revision_path": "revision",
                    },
                    "role_choice": {
                        "value_path": "id",
                        "label_paths": ["title", "id"],
                    },
                    "permission_choice": {
                        "value_path": "id",
                        "label_paths": ["title", "id"],
                    },
                    "connected_account_record": {
                        "identity_path": "account_id",
                        "revision_path": "revision",
                        "create_expected_revision": 0,
                        "update_expected_revision_path": "revision",
                    },
                    "examples": {
                        "connected_account": {
                            "account_id": "calendar-owner",
                            "provider_id": "calendar",
                            "subject_ref": "user:owner",
                            "mode": "delegated_user",
                            "scopes": ["calendar.read"],
                            "status": "connected",
                            "revision": 3,
                        }
                    },
                },
            },
        ),
        RootMcpToolContract(
            id="applications.access.users",
            title="Show Users and Access",
            surface=RootMcpSurface.OPERATIONS,
            summary="Read people, guests, children, devices, sessions, Application access and redacted activity.",
            input_schema=schema_object(
                properties={
                    "activity_limit": {"type": "integer", "minimum": 1, "maximum": 200},
                }
            ),
            output_schema=result_response(
                schema_object(
                    properties={"users_access": users_access_surface},
                    required=["users_access"],
                )
            ),
            required_capability="applications.read",
            metadata={
                **published,
                "handler": "applications_access_users",
                "webui_data_binding": {
                    "schema": "adaos.root_mcp.webui_data_binding.v1",
                    "transport_envelope": "node_root_mcp_bridge.v1",
                    "result_paths": {
                        "subjects": "response.result.users_access.subjects"
                    },
                    "subject_choice": {
                        "value_path": "subject_ref",
                        "label_paths": ["display_label"],
                        "eligibility_path": "eligible_for_application_access",
                    },
                },
            },
        ),
        RootMcpToolContract(
            id="applications.access.reviews",
            title="List Application access reviews",
            surface=RootMcpSurface.OPERATIONS,
            summary="Find long-lived guests, stale holders, unused grants and sensitive access due for review.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": ["string", "null"]},
                    "stale_days": {"type": "integer", "minimum": 1, "maximum": 3650},
                },
            ),
            output_schema=response(),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_access_reviews"},
        ),
        RootMcpToolContract(
            id="applications.access.privacy",
            title="Show Application privacy report",
            surface=RootMcpSurface.OPERATIONS,
            summary="Compare declared and observed data, models, network, secrets, notifications and background use.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "release_digest": {"type": "string"},
                },
                required=["application_id", "release_digest"],
            ),
            output_schema=response(),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_access_privacy"},
        ),
        RootMcpToolContract(
            id="applications.access.simulate",
            title="Simulate Application access",
            surface=RootMcpSurface.OPERATIONS,
            summary="Preview a grant or role decision without persisting policy state.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "release_digest": {"type": "string"},
                    "subject_ref": {"type": "string"},
                    "permission_id": {"type": "string"},
                    "app_capability": {"type": "string"},
                    "application_roles": {"type": "array", "items": {"type": "string"}},
                    "permission_ceiling": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "explicit_denies": {"type": "array", "items": {"type": "string"}},
                    "constraints": {"type": "object"},
                    "actor_chain": {"type": "object"},
                    "component_capabilities": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                required=[
                    "application_id",
                    "release_digest",
                    "subject_ref",
                    "permission_id",
                    "app_capability",
                    "application_roles",
                    "permission_ceiling",
                ],
            ),
            output_schema=response(),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_access_simulate"},
        ),
        RootMcpToolContract(
            id="applications.access.grant",
            title="Grant Application access",
            surface=RootMcpSurface.OPERATIONS,
            summary="Assign declared Application roles and a bounded permission ceiling to a subject.",
            input_schema=schema_object(
                properties={
                    **identity,
                    "release_digest": {"type": "string"},
                    "subject_ref": {"type": "string"},
                    "application_roles": deepcopy(string_list),
                    "permission_ceiling": {
                        "oneOf": [*deepcopy(string_list["oneOf"]), {"type": "null"}]
                    },
                    "explicit_denies": deepcopy(string_list),
                    "constraints": {"type": "object"},
                    "expires_at": {"type": ["string", "null"]},
                },
                required=[
                    "application_id",
                    "release_digest",
                    "subject_ref",
                    "application_roles",
                    "expected_revision",
                    "idempotency_key",
                ],
            ),
            output_schema=response(),
            required_capability="applications.apply",
            side_effects="write",
            metadata={**published, "handler": "applications_access_grant"},
        ),
        RootMcpToolContract(
            id="applications.access.change",
            title="Change Application access",
            surface=RootMcpSurface.OPERATIONS,
            summary="Change a declared Application role or permission ceiling with optimistic concurrency.",
            input_schema=schema_object(
                properties={
                    "grant_id": {"type": "string"},
                    "release_digest": {"type": "string"},
                    "application_roles": deepcopy(string_list),
                    "permission_ceiling": {
                        "oneOf": [*deepcopy(string_list["oneOf"]), {"type": "null"}]
                    },
                    "explicit_denies": {
                        "oneOf": [*deepcopy(string_list["oneOf"]), {"type": "null"}]
                    },
                    "constraints": {"type": ["object", "null"]},
                    "expires_at": {"type": ["string", "null"]},
                    "expected_revision": {"type": "integer", "minimum": 1},
                    "idempotency_key": {"type": "string"},
                },
                required=[
                    "grant_id",
                    "release_digest",
                    "application_roles",
                    "expected_revision",
                    "idempotency_key",
                ],
            ),
            output_schema=response(),
            required_capability="applications.apply",
            side_effects="write",
            metadata={**published, "handler": "applications_access_change"},
        ),
        RootMcpToolContract(
            id="applications.access.revoke",
            title="Revoke Application access",
            surface=RootMcpSurface.OPERATIONS,
            summary="Revoke a subject's live Application grant with optimistic concurrency.",
            input_schema=schema_object(
                properties={
                    "grant_id": {"type": "string"},
                    "expected_revision": {"type": "integer", "minimum": 1},
                    "idempotency_key": {"type": "string"},
                },
                required=["grant_id", "expected_revision", "idempotency_key"],
            ),
            output_schema=response(),
            required_capability="applications.apply",
            side_effects="write",
            metadata={**published, "handler": "applications_access_revoke"},
        ),
        RootMcpToolContract(
            id="applications.access.export",
            title="Export Application access snapshot",
            surface=RootMcpSurface.OPERATIONS,
            summary="Export a digest-bound, secret-free Application access policy snapshot.",
            input_schema=schema_object(
                properties={"application_id": {"type": "string"}},
                required=["application_id"],
            ),
            output_schema=response(),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_access_export"},
        ),
        RootMcpToolContract(
            id="applications.access.import",
            title="Import Application access snapshot",
            surface=RootMcpSurface.OPERATIONS,
            summary="Validate or apply a digest-bound Application access snapshot.",
            input_schema=schema_object(
                properties={
                    "snapshot": {"type": "object"},
                    "apply": {"type": "boolean"},
                    "idempotency_key": {"type": "string"},
                },
                required=["snapshot", "apply", "idempotency_key"],
            ),
            output_schema=response(),
            required_capability="applications.apply",
            side_effects="write",
            metadata={**published, "handler": "applications_access_import"},
        ),
        RootMcpToolContract(
            id="applications.access.connected_account",
            title="Update connected account state",
            surface=RootMcpSurface.OPERATIONS,
            summary="Record a redacted delegated-user or app-service provider state without accepting secret values.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "release_digest": {"type": "string"},
                    "account_id": {"type": "string"},
                    "provider_id": {"type": "string"},
                    "subject_ref": {"type": "string"},
                    "mode": {"enum": ["delegated_user", "app_service"]},
                    "scopes": {"type": "array", "items": {"type": "string"}},
                    "status": {
                        "enum": ["missing", "connected", "expired", "revoked", "denied"]
                    },
                    "token_expires_at": {"type": ["string", "null"]},
                    "scope_changed_at": {"type": ["string", "null"]},
                    "expected_revision": {"type": "integer", "minimum": 0},
                    "idempotency_key": {"type": "string"},
                },
                required=[
                    "application_id",
                    "release_digest",
                    "account_id",
                    "provider_id",
                    "subject_ref",
                    "mode",
                    "status",
                    "expected_revision",
                    "idempotency_key",
                ],
            ),
            output_schema=response(),
            required_capability="applications.apply",
            side_effects="write",
            metadata={**published, "handler": "applications_access_connected_account"},
        ),
        RootMcpToolContract(
            id="applications.access.update_review",
            title="Review Application access update",
            surface=RootMcpSurface.OPERATIONS,
            summary="Classify permission and role changes, affected subjects, and automatic-update eligibility.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "old_release_digest": {"type": "string"},
                    "new_release_digest": {"type": "string"},
                },
                required=["application_id", "old_release_digest", "new_release_digest"],
            ),
            output_schema=response(),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_access_update_review"},
        ),
        RootMcpToolContract(
            id="applications.access.profile",
            title="Profile Application permissions",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Compare declared, inferred and observed permissions plus child, guest and role compatibility.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "release_digest": {"type": "string"},
                    "observed_capabilities": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "inferred_capabilities": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "previous_release_digest": {"type": ["string", "null"]},
                },
                required=["application_id", "release_digest"],
            ),
            output_schema=response(),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_access_profile"},
        ),
        RootMcpToolContract(
            id="applications.access.verify_release",
            title="Verify Application release access",
            surface=RootMcpSurface.DEVELOPMENT,
            summary="Persist the release-bound Builder checklist and deterministic in-toto-compatible statement.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "release_digest": {"type": "string"},
                    "source_commit": {"type": "string"},
                    "observed_capabilities": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "inferred_capabilities": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "regression_evidence": deepcopy(string_list),
                    "access_matrix_evidence": deepcopy(string_list),
                    "pending_action_evidence": deepcopy(string_list),
                    "audit_evidence": deepcopy(string_list),
                    "disclosure_evidence": deepcopy(string_list),
                    "redaction_evidence": deepcopy(string_list),
                    "release_scope": {
                        "enum": ["dev", "candidate", "trial", "publication"]
                    },
                    "idempotency_key": {"type": "string"},
                },
                required=[
                    "application_id",
                    "release_digest",
                    "source_commit",
                    "release_scope",
                    "idempotency_key",
                ],
            ),
            output_schema=response(),
            required_capability="applications.plan",
            side_effects="write",
            metadata={**published, "handler": "applications_access_verify_release"},
        ),
        RootMcpToolContract(
            id="applications.list_releases",
            title="List Application releases",
            surface=RootMcpSurface.OPERATIONS,
            summary="List immutable releases and effective channel bindings for one Application.",
            input_schema=schema_object(
                properties={"application_id": {"type": "string"},
                            "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                            "view": {"type": "string", "enum": ["full", "summary"], "default": "full"}},
                required=["application_id"],
            ),
            output_schema=result_response(release_list_result_schema()),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_list_releases"},
        ),
        RootMcpToolContract(
            id="applications.list_operations",
            title="List Application operations",
            surface=RootMcpSurface.OPERATIONS,
            summary="Poll durable Application operations after reconnect.",
            input_schema=schema_object(
                properties={"application_id": {"type": "string"}}
            ),
            output_schema=result_response(schema_object(properties={
                'operations': {'type': 'array', 'items': lifecycle_operation_schema()}}, required=['operations'])),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_list_operations"},
        ),
        RootMcpToolContract(
            id="applications.poll_operation_events",
            title="Poll Application operation events",
            surface=RootMcpSurface.OPERATIONS,
            summary="Resume the durable Application operation event stream from an opaque cursor.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": ["string", "null"]},
                    "cursor": {"type": ["string", "null"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                    "tail": {"type": "boolean", "description": "Start with the latest page without a cursor; resume with ordinary polling."},
                }
            ),
            output_schema=response(),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_poll_operation_events"},
        ),
        RootMcpToolContract(
            id="applications.get_operation",
            title="Get Application operation",
            surface=RootMcpSurface.OPERATIONS,
            summary="Read one durable operation and structured recovery reason.",
            input_schema=schema_object(
                properties={"operation_id": {"type": "string"}},
                required=["operation_id"],
            ),
            output_schema=result_response(schema_object(properties={'operation': lifecycle_operation_schema()}, required=['operation'])),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_get_operation"},
        ),
        RootMcpToolContract(
            id="applications.list_trial_access",
            title="List Trial access grants",
            surface=RootMcpSurface.OPERATIONS,
            summary="List bounded Trial grant metadata without capability bearer tokens.",
            input_schema=schema_object(
                properties={"application_id": {"type": "string"}}
            ),
            output_schema=response(),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_list_trial_access"},
        ),
        RootMcpToolContract(
            id="applications.get_prerelease_rollout",
            title="Get prerelease rollout",
            surface=RootMcpSurface.OPERATIONS,
            summary="Read the one current prerelease staged-rollout policy and aggregate health.",
            input_schema=schema_object(
                properties={"application_id": {"type": "string"}},
                required=["application_id"],
            ),
            output_schema=response(),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_get_prerelease_rollout"},
        ),
        RootMcpToolContract(
            id="applications.list_development_reports",
            title="List Development Reports",
            surface=RootMcpSurface.OPERATIONS,
            summary="List bounded local Development Reports and their public state.",
            input_schema=schema_object(),
            output_schema=response(),
            required_capability="applications.report",
            metadata={**published, "handler": "applications_list_development_reports"},
        ),
        RootMcpToolContract(
            id="applications.get_development_report_status",
            title="Get Development Report status",
            surface=RootMcpSurface.OPERATIONS,
            summary="Read the public publisher status of one local Development Report.",
            input_schema=schema_object(
                properties={"report_id": {"type": "string"}}, required=["report_id"]
            ),
            output_schema=response(),
            required_capability="applications.report",
            metadata={
                **published,
                "handler": "applications_get_development_report_status",
            },
        ),
        RootMcpToolContract(
            id="applications.list_development_report_intakes",
            title="List publisher Development Report intakes",
            surface=RootMcpSurface.OPERATIONS,
            summary="List publisher intake metadata. With an application_id, also recover the current actor's reviewed batches, frozen requests and per-report outcomes after reconnect.",
            input_schema=schema_object(properties={"application_id": {"type": "string", "minLength": 1},
                                                   "before_batch_id": {"type": "string", "minLength": 1}}),
            output_schema=result_response(schema_object(properties={
                "intakes": {"type": "array", "items": {"type": "object"}},
                "next_batch_cursor": {"type": ["string", "null"]},
                "review_batches": {"type": "array", "maxItems": 10, "items": schema_object(properties={
                    "batch_id": {"type": "string"}, "application_id": {"type": "string"}, "created_at": {"type": "string"},
                    "idempotency_key": {"type": "string"}, "decisions": review_decisions, "complete": {"type": "boolean"},
                    "results": {"type": "array", "minItems": 1, "maxItems": 50, "items": schema_object(properties={
                        **row_outcome, "code": {"enum": ["revision_conflict", "awaiting_result"]},
                    }, required=["ok", "report_id"])},
                }, required=["batch_id", "application_id", "created_at", "idempotency_key", "decisions", "results", "complete"])},
            }, required=["intakes"])),
            required_capability="applications.publisher.read",
            metadata={
                **published,
                "handler": "applications_list_development_report_intakes",
            },
        ),
        RootMcpToolContract(
            id="applications.list_development_report_appeals",
            title="List Development Report appeals",
            surface=RootMcpSurface.OPERATIONS,
            summary="List appeal state for reports created by the local subnet.",
            input_schema=schema_object(
                properties={"report_id": {"type": ["string", "null"]}}
            ),
            output_schema=response(),
            required_capability="applications.report",
            metadata={
                **published,
                "handler": "applications_list_development_report_appeals",
            },
        ),
        RootMcpToolContract(
            id="applications.list_publisher_development_report_appeals",
            title="List publisher Development Report appeals",
            surface=RootMcpSurface.OPERATIONS,
            summary="List encrypted appeals received for publisher-local report intakes.",
            input_schema=schema_object(
                properties={"report_id": {"type": ["string", "null"]}}
            ),
            output_schema=response(),
            required_capability="applications.publisher.read",
            metadata={
                **published,
                "handler": "applications_list_publisher_development_report_appeals",
            },
        ),
        RootMcpToolContract(
            id="applications.get_development_report_triage",
            title="Explain Development Report triage",
            surface=RootMcpSurface.OPERATIONS,
            summary="Return publisher-local duplicate evidence, factual reporter history, and privacy policy.",
            input_schema=schema_object(
                properties={
                    "report_id": {"type": "string"},
                    "threshold": {"type": "number", "minimum": 0.5, "maximum": 1.0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 25},
                },
                required=["report_id"],
            ),
            output_schema=response(),
            required_capability="applications.publisher.read",
            metadata={
                **published,
                "handler": "applications_get_development_report_triage",
            },
        ),
        RootMcpToolContract(
            id="applications.submit_development_report",
            title="Submit Development Report",
            surface=RootMcpSurface.OPERATIONS,
            summary="Validate, encrypt, and durably queue a report for the Application publisher.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "summary": {"type": "string", "minLength": 1, "maxLength": 500},
                    "details": {"type": "string", "minLength": 1, "maxLength": 16000},
                    "evidence": {
                        "type": "array",
                        "items": evidence_item,
                        "maxItems": 20,
                    },
                    "installed_release_digest": {
                        "type": ["string", "null"],
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 180,
                    },
                },
                required=["application_id", "summary", "details", "idempotency_key"],
            ),
            output_schema=response(),
            required_capability="applications.report",
            side_effects="write",
            metadata={**published, "handler": "applications_submit_development_report"},
        ),
        RootMcpToolContract(
            id="applications.sync_development_reports",
            title="Synchronize Development Reports",
            surface=RootMcpSurface.OPERATIONS,
            summary="Consume bounded encrypted inbox work and retry the durable report outbox.",
            input_schema=schema_object(
                properties={
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 180,
                    },
                },
                required=["idempotency_key"],
            ),
            output_schema=response(),
            required_capability="applications.report",
            side_effects="write",
            metadata={**published, "handler": "applications_sync_development_reports"},
        ),
        RootMcpToolContract(
            id="applications.triage_development_report",
            title="Triage Development Report",
            surface=RootMcpSurface.OPERATIONS,
            summary="Record an explicit publisher decision without automatically creating a Dev Ticket.",
            input_schema=schema_object(
                properties={
                    "report_id": {"type": "string"},
                    "outcome": {"enum": ["triaged", "declined", "duplicate"]},
                    "reason_code": {"type": ["string", "null"]},
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 180,
                    },
                },
                required=["report_id", "outcome", "idempotency_key"],
            ),
            output_schema=response(),
            required_capability="applications.publisher.triage",
            side_effects="write",
            metadata={**published, "handler": "applications_triage_development_report"},
        ),
        RootMcpToolContract(
            id="applications.accept_development_report",
            title="Accept Development Report",
            surface=RootMcpSurface.OPERATIONS,
            summary="Accept a quarantined report and create its publisher-local Dev Ticket exactly once.",
            input_schema=schema_object(
                properties={
                    "report_id": {"type": "string"},
                    "policy_ref": {"type": ["string", "null"]},
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 180,
                    },
                },
                required=["report_id", "idempotency_key"],
            ),
            output_schema=response(),
            required_capability="applications.publisher.triage",
            side_effects="write",
            metadata={**published, "handler": "applications_accept_development_report"},
        ),
        RootMcpToolContract(
            id="applications.review_development_reports",
            title="Review incoming Development Reports",
            surface=RootMcpSurface.OPERATIONS,
            summary="Review up to 50 reports. Retry the same decisions with the same key to recover committed receipts. Review a changed row before sending revised decisions with a new key.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string", "minLength": 1},
                    "decisions": review_decisions,
                    "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 180},
                }, required=["application_id", "decisions", "idempotency_key"],
            ),
            output_schema=result_response({"oneOf": [
                schema_object(properties={
                    "batch_id": {"type": "string"}, "complete": {"type": "boolean"},
                    "results": {"type": "array", "minItems": 1, "maxItems": 50,
                                "items": schema_object(properties=row_outcome, required=["ok", "report_id"])},
                }, required=["batch_id", "complete", "results"]),
                schema_object(properties={
                    "would_review_reports": {"type": "integer", "minimum": 1, "maximum": 50},
                    "application_id": {"type": "string"},
                }, required=["would_review_reports", "application_id"]),
            ]}),
            required_capability="applications.publisher.triage",
            side_effects="write",
            metadata={**published, "handler": "applications_review_development_reports",
                      "prerequisite_reads": ["applications.list_development_report_intakes"]},
        ),
        RootMcpToolContract(
            id="applications.set_development_report_status",
            title="Set Development Report work status",
            surface=RootMcpSurface.OPERATIONS,
            summary="Publish a validated work or exact addressed-release status to the reporter.",
            input_schema=schema_object(
                properties={
                    "report_id": {"type": "string"},
                    "status": {"enum": ["planned", "deferred", "prerelease_available", "released"]},
                    "reason_code": {"type": ["string", "null"]},
                    "release_digest": {
                        "type": ["string", "null"],
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 180,
                    },
                },
                required=["report_id", "status", "idempotency_key"],
            ),
            output_schema=response(),
            required_capability="applications.publisher.triage",
            side_effects="write",
            metadata={
                **published,
                "handler": "applications_set_development_report_status",
            },
        ),
        RootMcpToolContract(
            id="applications.submit_development_report_appeal",
            title="Appeal Development Report decision",
            surface=RootMcpSurface.OPERATIONS,
            summary="Redact, encrypt, and submit an appeal of a declined or duplicate report.",
            input_schema=schema_object(
                properties={
                    "report_id": {"type": "string"},
                    "statement": {"type": "string", "minLength": 1, "maxLength": 4000},
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 180,
                    },
                },
                required=["report_id", "statement", "idempotency_key"],
            ),
            output_schema=response(),
            required_capability="applications.report",
            side_effects="write",
            metadata={
                **published,
                "handler": "applications_submit_development_report_appeal",
            },
        ),
        RootMcpToolContract(
            id="applications.resolve_development_report_appeal",
            title="Resolve Development Report appeal",
            surface=RootMcpSurface.OPERATIONS,
            summary="Return a visible encrypted resolution and optionally reopen publisher triage.",
            input_schema=schema_object(
                properties={
                    "appeal_id": {"type": "string"},
                    "resolution": {"enum": ["reopened", "corrected", "upheld"]},
                    "rationale": {"type": "string", "minLength": 1, "maxLength": 4000},
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 180,
                    },
                },
                required=["appeal_id", "resolution", "rationale", "idempotency_key"],
            ),
            output_schema=response(),
            required_capability="applications.publisher.triage",
            side_effects="write",
            metadata={
                **published,
                "handler": "applications_resolve_development_report_appeal",
            },
        ),
        RootMcpToolContract(
            id="applications.verify_development_report_release",
            title="Verify Development Report release",
            surface=RootMcpSurface.OPERATIONS,
            summary="Verify whether the exact installed addressed release resolves the report.",
            input_schema=schema_object(
                properties={
                    "report_id": {"type": "string"},
                    "outcome": {"enum": ["verified", "still_reproduces"]},
                    "release_digest": {
                        "type": "string",
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 180,
                    },
                },
                required=["report_id", "outcome", "release_digest", "idempotency_key"],
            ),
            output_schema=response(),
            required_capability="applications.report",
            side_effects="write",
            metadata={
                **published,
                "handler": "applications_verify_development_report_release",
            },
        ),
        RootMcpToolContract(
            id="applications.request_development_report_resync",
            title="Request Development Report resync",
            surface=RootMcpSurface.OPERATIONS,
            summary="Request a bounded replay of signed report status events after a local cursor.",
            input_schema=schema_object(
                properties={
                    "report_id": {"type": "string"},
                    "after_revision": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 180,
                    },
                },
                required=["report_id", "after_revision", "idempotency_key"],
            ),
            output_schema=response(),
            required_capability="applications.report",
            side_effects="write",
            metadata={
                **published,
                "handler": "applications_request_development_report_resync",
            },
        ),
        RootMcpToolContract(
            id="applications.plan",
            title="Plan Application mutation",
            surface=RootMcpSurface.OPERATIONS,
            summary=(
                "Persist a reviewable lifecycle, component relocation, or component "
                "uninstall plan without applying it."
            ),
            input_schema=schema_object(
                properties={
                    **identity,
                    "kind": {
                        "enum": [
                            "install",
                            "update",
                            "remove",
                            "select_track",
                            "relocate_component",
                            "install_component",
                            "remove_component",
                        ]
                    },
                    "component_ref": {"type": ["string", "null"]},
                    "target_node_id": {"type": ["string", "null"]},
                    "release_digest": {"type": ["string", "null"]},
                    "data_policy": {
                        "enum": ["retain", "delete", "snapshot_then_delete"]
                    },
                    "update_track": {"enum": ["stable", "prerelease"]},
                    "update_policy": {"enum": ["notify", "auto_compatible", "pinned"]},
                    "paused": {"type": "boolean"},
                    "pinned_release_digest": {"type": ["string", "null"]},
                    "access_redemption_id": {"type": ["string", "null"]},
                },
                required=[
                    "application_id",
                    "kind",
                    "expected_revision",
                    "idempotency_key",
                ],
            ),
            output_schema=result_response(lifecycle_operation_result_schema()),
            required_capability="applications.plan",
            side_effects="write",
            metadata={**published, "handler": "applications_plan"},
        ),
        RootMcpToolContract(
            id="applications.apply",
            title="Apply reviewed Application plan",
            surface=RootMcpSurface.OPERATIONS,
            summary="Apply one exact reviewed plan and return its durable operation receipt.",
            input_schema=schema_object(
                properties={
                    "operation_id": {"type": "string"},
                    "plan_digest": {
                        "type": "string",
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 240,
                    },
                    "webspace_id": {"type": "string", "minLength": 1, "maxLength": 160},
                },
                required=["operation_id", "plan_digest", "idempotency_key"],
            ),
            output_schema=result_response(lifecycle_operation_result_schema()),
            required_capability="applications.apply",
            side_effects="write",
            metadata={**published, "handler": "applications_apply"},
        ),
        RootMcpToolContract(
            id="applications.explain_plan",
            title="Explain Application plan",
            surface=RootMcpSurface.OPERATIONS,
            summary="Explain exact release, compatibility, snapshot, removal, and conflict decisions.",
            input_schema=schema_object(
                properties={"operation_id": {"type": "string"}},
                required=["operation_id"],
            ),
            output_schema=response(),
            required_capability="applications.read",
            metadata={**published, "handler": "applications_explain_plan"},
        ),
        RootMcpToolContract(
            id="applications.issue_trial_access",
            title="Issue Trial access",
            surface=RootMcpSurface.OPERATIONS,
            summary="Issue one targeted, expiring, bounded Trial capability link.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "recipient_subnet_ref": {"type": "string", "pattern": "^subnet:"},
                    "recipient_key_ref": {"type": "string"},
                    "scope": {"enum": ["exact_release", "follow_prerelease"]},
                    "release_digest": {"type": ["string", "null"]},
                    "expires_at": {"type": "string", "format": "date-time"},
                    "allowed_zones": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 16,
                    },
                    "max_uses": {"type": "integer", "minimum": 1, "maximum": 100},
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 240,
                    },
                },
                required=[
                    "application_id",
                    "recipient_subnet_ref",
                    "recipient_key_ref",
                    "scope",
                    "expires_at",
                    "allowed_zones",
                    "idempotency_key",
                ],
            ),
            output_schema=response(),
            required_capability="applications.apply",
            side_effects="write",
            metadata={
                **published,
                "handler": "applications_issue_trial_access",
                "sensitive_output_paths": ["result.link"],
            },
        ),
        RootMcpToolContract(
            id="applications.revoke_trial_access",
            title="Revoke Trial access",
            surface=RootMcpSurface.OPERATIONS,
            summary="Revoke one Trial capability using optimistic revision control.",
            input_schema=schema_object(
                properties={
                    "grant_id": {"type": "string"},
                    "expected_revision": {"type": "integer", "minimum": 1},
                },
                required=["grant_id", "expected_revision"],
            ),
            output_schema=response(),
            required_capability="applications.apply",
            side_effects="write",
            metadata={**published, "handler": "applications_revoke_trial_access"},
        ),
        RootMcpToolContract(
            id="applications.resolve_trial_link",
            title="Resolve Trial link",
            surface=RootMcpSurface.OPERATIONS,
            summary="Redeem a capability link for the authenticated subnet, key, and zone.",
            input_schema=schema_object(
                properties={
                    "link": {
                        "type": "string",
                        "pattern": "^adaos://applications/trial/",
                    },
                    "recipient_key_ref": {"type": "string"},
                    "redemption_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 240,
                    },
                },
                required=["link", "recipient_key_ref", "redemption_id"],
            ),
            output_schema=response(),
            required_capability="applications.trial.redeem",
            side_effects="write",
            metadata={
                **published,
                "handler": "applications_resolve_trial_link",
                "sensitive_input_paths": ["link"],
            },
        ),
        RootMcpToolContract(
            id="applications.plan_trial_link_install",
            title="Plan Trial link installation",
            surface=RootMcpSurface.OPERATIONS,
            summary="Redeem a Trial link and persist an exact reviewed installation plan.",
            input_schema=schema_object(
                properties={
                    "link": {
                        "type": "string",
                        "pattern": "^adaos://applications/trial/",
                    },
                    "recipient_key_ref": {"type": "string"},
                    "redemption_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 240,
                    },
                    "expected_revision": {"type": "integer", "minimum": 0},
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 240,
                    },
                    "data_policy": {
                        "enum": ["retain", "delete", "snapshot_then_delete"]
                    },
                },
                required=[
                    "link",
                    "recipient_key_ref",
                    "redemption_id",
                    "expected_revision",
                    "idempotency_key",
                ],
            ),
            output_schema=response(),
            required_capability="applications.trial.install",
            side_effects="write",
            metadata={
                **published,
                "handler": "applications_plan_trial_link_install",
                "sensitive_input_paths": ["link"],
            },
        ),
        RootMcpToolContract(
            id="applications.set_prerelease_rollout",
            title="Set prerelease rollout",
            surface=RootMcpSurface.OPERATIONS,
            summary="Set, pause, or explicitly resume one sticky prerelease rollout.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "release_digest": {
                        "type": "string",
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "percentage": {"type": "integer", "minimum": 0, "maximum": 100},
                    "paused": {"type": "boolean"},
                    "minimum_health_subnets": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10000,
                    },
                    "failure_threshold": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "maximum": 1,
                    },
                    "expected_revision": {"type": "integer", "minimum": 0},
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 240,
                    },
                    "resume_after_halt": {"type": "boolean"},
                },
                required=[
                    "application_id",
                    "release_digest",
                    "percentage",
                    "paused",
                    "minimum_health_subnets",
                    "failure_threshold",
                    "expected_revision",
                    "idempotency_key",
                ],
            ),
            output_schema=response(),
            required_capability="applications.publish",
            side_effects="write",
            metadata={**published, "handler": "applications_set_prerelease_rollout"},
        ),
        RootMcpToolContract(
            id="applications.record_prerelease_health",
            title="Record prerelease health",
            surface=RootMcpSurface.OPERATIONS,
            summary="Record one evidence-bound subscriber health outcome for rollout halt policy.",
            input_schema=schema_object(
                properties={
                    "application_id": {"type": "string"},
                    "release_digest": {
                        "type": "string",
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "outcome": {"enum": ["healthy", "failed"]},
                    "installation_revision": {"type": "integer", "minimum": 1},
                    "evidence_digest": {
                        "type": "string",
                        "pattern": "^sha256:[0-9a-f]{64}$",
                    },
                    "observed_at": {"type": "string", "format": "date-time"},
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 240,
                    },
                },
                required=[
                    "application_id",
                    "release_digest",
                    "outcome",
                    "installation_revision",
                    "evidence_digest",
                    "observed_at",
                    "idempotency_key",
                ],
            ),
            output_schema=response(),
            required_capability="applications.apply",
            side_effects="write",
            metadata={**published, "handler": "applications_record_prerelease_health"},
        ),
        *_builder_contracts(),
        *_lifecycle_contracts(),
        *_release_link_contracts(),
    ]


def _context(arguments: Mapping[str, Any]) -> tuple[str, str]:
    raw = arguments.get("_mcp_context")
    context = dict(raw) if isinstance(raw, Mapping) else {}
    scope = context.get("scope") if isinstance(context.get("scope"), Mapping) else {}
    auth = (
        context.get("auth_context")
        if isinstance(context.get("auth_context"), Mapping)
        else {}
    )
    actor = str(context.get("actor") or auth.get("actor") or "").strip()
    subnet_id = str(scope.get("subnet_id") or auth.get("subnet_id") or "").strip()
    if not actor:
        raise ValueError("MCP actor context is required")
    if not subnet_id:
        raise ValueError("MCP subnet context is required")
    subnet_ref = subnet_id if subnet_id.startswith("subnet:") else f"subnet:{subnet_id}"
    return actor, subnet_ref


def _webspace_id(arguments: Mapping[str, Any]) -> str:
    explicit = str(arguments.get("webspace_id") or "").strip()
    if explicit:
        return explicit
    raw = arguments.get("_mcp_context")
    context = dict(raw) if isinstance(raw, Mapping) else {}
    scope = context.get("scope") if isinstance(context.get("scope"), Mapping) else {}
    return str(scope.get("webspace_id") or "desktop").strip() or "desktop"


def _application_id(arguments: Mapping[str, Any]) -> str:
    value = str(arguments.get("application_id") or "").strip()
    if not value:
        raise ValueError("application_id is required")
    return value


def _string_list(value: Any) -> tuple[str, ...]:
    """Normalize declarative form text and native array inputs identically."""

    if value is None:
        return ()
    if isinstance(value, str):
        values = value.replace("\r", "\n").replace(",", "\n").splitlines()
    elif isinstance(value, (list, tuple, set)):
        values = value
    else:
        raise ValueError("expected a string or list of strings")
    return tuple(
        dict.fromkeys(str(item).strip() for item in values if str(item).strip())
    )


def _mcp_mutation_context(
    arguments: Mapping[str, Any], capability: str
) -> dict[str, str]:
    actor_ref, subnet_ref = _context(arguments)
    idempotency_key = str(arguments.get("idempotency_key") or "").strip()
    if not idempotency_key:
        raise ValueError("idempotency_key is required")
    return {
        "actor_ref": actor_ref,
        "subnet_ref": subnet_ref,
        "capability": capability,
        "idempotency_key": idempotency_key,
    }


def _read_application_registry(read: Callable[[], Any]) -> Any:
    """Retain the existing MCP policy and expose a caller-safe read condition."""
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    try:
        return read()
    except NavigationProjectionUnavailable as exc:
        raise RootMcpToolError(
            "application_registry_unavailable",
            "Current Application registry data is unavailable. Refresh after Core reconciliation; do not interpret this as absence.",
            details={
                "reason_code": exc.reason_code,
                "retryable": exc.reason_code in {
                    "addressed_projection_pending", "catalog_projection_pending",
                    "catalog_changed_during_read", "registry_rebuilding",
                    "registry_profile_unprepared", "publisher_catalog_projection_pending",
                    "publisher_definition_page_changed",
                    "registry_read_failed", "desktop_catalog_projection_pending",
                    "desktop_pin_basis_preparing", "desktop_pin_basis_changed",
                    "operation_profile_unprepared", "operation_membership_changed",
                    "authoring_operation_profile_unprepared", "authoring_operation_membership_changed",
                    "distribution_operation_profile_unprepared", "distribution_operation_membership_changed",
                    "authoring_operation_projection_read_failed", "distribution_operation_projection_read_failed",
                },
            },
        ) from exc


def _registry_cut_payload(cut) -> dict[str, str]:
    return {"authority_ref": cut.authority_ref, "collection_ref": cut.collection_ref, "token": cut.token}


def _registry_read_constraint(raw: Any):
    try:
        from adaos.ports.resource_registry import RegistryReadConstraint

        return RegistryReadConstraint.from_mapping(raw)
    except (TypeError, ValueError) as exc:
        raise RootMcpToolError("invalid_request", "Invalid Application registry read constraint.") from exc


def _registry_read_error(status: str, reason: str | None) -> RootMcpToolError:
    code = {
        "denied": "forbidden",
        "not_found": "not_found",
        "resync_required": "registry_resync_required",
        "unsupported": "registry_read_unsupported",
        "invalid": "invalid_request",
    }.get(status, "application_registry_unavailable")
    return RootMcpToolError(code, "Application registry read is not available for this request.",
                            details={"reason_code": reason, "read_status": status,
                                     "retryable": status == "unavailable" and reason in {
                                         "catalog_projection_pending", "catalog_changed_during_read",
                                         "registry_rebuilding", "registry_read_failed", "registry_profile_unprepared",
                                         "federated_catalog_projection_pending", "federated_catalog_changed_during_read",
                                         "federated_release_read_failed",
                                         "cbs_summary_changed_during_read", "cbs_summary_read_failed",
                                         "cbs_requirements_changed_during_read", "cbs_requirements_read_failed",
                                         "cbs_workspace_lock_changed_during_read", "addressed_projection_pending",
                                         "application_edition_changing", "application_availability_member_unavailable",
                                         "application_availability_reply_stale", "application_node_fact_unavailable",
                                     }})


def _handle_list(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    view = str(arguments.get("view") or "summary")
    read_requested = "read" in arguments
    read_constraint = _registry_read_constraint(arguments["read"]) if read_requested else None
    cursor_mode = "cursor" in arguments
    if read_requested or cursor_mode:
        from .registry_read import registry_page_limit

        limit = registry_page_limit(arguments)
    else:
        requested_limit = int(arguments.get("limit") or DEFAULT_REGISTRY_PAGE_ITEMS)
        limit = max(1, min(requested_limit, 20 if view == "full" else MAX_REGISTRY_PAGE_ITEMS))
    offset = max(0, int(arguments.get("offset") or 0))
    aggregate_only = bool(arguments.get("aggregate_only", False))
    if read_requested and (view != "summary" or arguments.get("developed_only", False)):
        raise RootMcpToolError("registry_read_unsupported", "Read constraints require the indexed summary catalog view.")
    if aggregate_only and (not cursor_mode or arguments.get("webspace_id")):
        raise RootMcpToolError("registry_read_unsupported", "Aggregate change traversal requires a current cursor and no webspace-specific view.")
    if cursor_mode and (view != "summary" or arguments.get("developed_only", False)):
        raise RootMcpToolError("registry_read_unsupported", "Current cursor traversal supports the summary catalog view only.")
    if cursor_mode and offset:
        raise RootMcpToolError("invalid_request", "A current cursor cannot be combined with a nonzero offset.")
    if view == "summary" and not arguments.get("developed_only", False):
        from adaos.ports.resource_registry import RegistryReadConstraint
        from .registry_read import current_application_registry_reader

        binding = current_application_registry_reader()
        if binding is not None:
            request = {
                "installed_only": bool(arguments.get("installed_only", False)),
                "catalog_only": bool(arguments.get("catalog_only", False)),
                "available_only": bool(arguments.get("available_only", False)),
                "include_projects": bool(arguments.get("include_projects", False)),
                "owner_application_id": str(arguments.get("owner_application_id") or "").strip() or None,
                "query": str(arguments.get("query") or "").strip() or None,
                "webspace_id": None if aggregate_only else _webspace_id(arguments), "limit": limit, "offset": offset,
                "aggregate_only": aggregate_only,
            }
            if cursor_mode:
                request["cursor"] = arguments.get("cursor")
            page = binding.provider.query(
                request,
                actor=binding.actor,
                scope=binding.scope,
                read=read_constraint or RegistryReadConstraint(),
            )
            if page.status == "ready":
                page_payload = {"offset": page.position if page.position is not None else offset,
                                "limit": limit, "returned": len(page.records), "has_more": page.next_cursor is not None}
                if cursor_mode or read_requested:
                    page_payload.update(
                        consistency="current",
                        read_mode=(read_constraint or RegistryReadConstraint()).mode,
                        next_cursor=page.next_cursor,
                        cut=_registry_cut_payload(page.cut),
                    )
                return {"applications": [record.value for record in page.records], "page": page_payload}
            # A verified local current read never falls through to the old
            # wider finder because its profile or policy is unavailable.
            raise _registry_read_error(page.status, page.reason_code)
    if read_requested:
        raise RootMcpToolError("registry_read_unsupported", "A read constraint requires a verified local RegistryReadPort authority.")
    if cursor_mode:
        raise RootMcpToolError("registry_read_unsupported", "A current traversal requires a verified local RegistryReadPort authority.")
    applications = _read_application_registry(lambda: _sdk().list_applications(
        installed_only=bool(arguments.get("installed_only", False)),
        catalog_only=bool(arguments.get("catalog_only", False)),
        available_only=bool(arguments.get("available_only", False)),
        developed_only=bool(arguments.get("developed_only", False)),
        include_projects=bool(arguments.get("include_projects", False)),
        owner_application_id=str(
            arguments.get("owner_application_id") or ""
        ).strip()
        or None,
        webspace_id=_webspace_id(arguments),
        view=view,
        query=str(arguments.get("query") or "").strip() or None,
        offset=offset,
        limit=limit + 1,
    ))
    has_more = len(applications) > limit
    applications = applications[:limit]
    return {
        "applications": applications,
        "page": {
            "offset": offset,
            "limit": limit,
            "returned": len(applications),
            "has_more": has_more,
        },
    }


def _handle_registry_changes(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    from adaos.ports.resource_registry import RegistryCut
    from .registry_read import current_application_registry_reader, registry_change_batch_limit

    binding = current_application_registry_reader()
    if binding is None:
        raise RootMcpToolError("registry_read_unsupported", "Application changes require a verified local registry authority.")
    raw = arguments.get("after")
    if not isinstance(raw, Mapping):
        raise RootMcpToolError("invalid_request", "A collection checkpoint is required.")
    try:
        after = RegistryCut.from_mapping(raw)
    except (KeyError, TypeError, ValueError) as exc:
        raise RootMcpToolError("invalid_request", "Invalid collection checkpoint.") from exc
    batch = binding.provider.changes(
        after=after,
        actor=binding.actor,
        scope=binding.scope,
        limit=registry_change_batch_limit(arguments),
    )
    if batch.status != "ready":
        raise _registry_read_error(batch.status, batch.reason_code)
    return {"after": _registry_cut_payload(batch.after), "next_cut": _registry_cut_payload(batch.next_cut),
            "changes": [{"event_ref": item.event_ref, "resource_ref": item.resource_ref,
                         "kind": item.kind, "revision": item.revision} for item in batch.changes],
            "has_more": batch.has_more}


def _handle_show(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if arguments.get("view") == "summary":
        from adaos.ports.resource_registry import RegistryReadConstraint
        from .registry_read import current_application_registry_reader

        if arguments.get("webspace_id"):
            raise RootMcpToolError("registry_read_unsupported", "Current aggregate get has no webspace-specific view.")
        binding = current_application_registry_reader()
        if binding is None:
            raise RootMcpToolError("registry_read_unsupported", "Current aggregate get requires a verified local registry authority.")
        read_constraint = (
            _registry_read_constraint(arguments["read"])
            if "read" in arguments
            else RegistryReadConstraint()
        )
        identity = _application_id(arguments)
        page = binding.provider.get(f"application:{identity}", actor=binding.actor,
                                    scope=binding.scope, read=read_constraint)
        if page.status != "ready":
            raise _registry_read_error(page.status, page.reason_code)
        record = page.records[0]
        return {"application": {**record.value, "view": "summary"},
                "registry": {"resource_ref": record.resource_ref, "resource_revision": record.revision,
                             "consistency": "current", "read_mode": read_constraint.mode,
                             "cut": _registry_cut_payload(page.cut)}}
    if "read" in arguments:
        raise RootMcpToolError("registry_read_unsupported", "Read constraints require the summary Application view.")
    options = {"view": str(arguments["view"])} if "view" in arguments else {}
    return {
        "application": _read_application_registry(lambda: _sdk().get_application(
            _application_id(arguments), webspace_id=_webspace_id(arguments), **options
        ))
    }


def _handle_observe_cbs(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    from .registry_read import current_application_registry_reader

    binding = current_application_registry_reader()
    if binding is None:
        raise _registry_read_error("unsupported", "verified_registry_ingress_required")
    identity = _application_id(arguments)
    read = _registry_read_constraint(arguments.get("read", {"mode": "current"}))
    page = binding.provider.get(f"application:{identity}", actor=binding.actor, scope=binding.scope, read=read, view="cbs")
    if page.status != "ready":
        raise _registry_read_error(page.status, page.reason_code)
    record = page.records[0]
    return {"application_id": identity, "summary": record.value,
            "registry": {"resource_ref": record.resource_ref, "resource_revision": record.revision,
                         "consistency": "current", "read_mode": read.mode, "cut": _registry_cut_payload(page.cut)}}


def _handle_observe_tool_interface(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    from .registry_read import current_application_registry_reader

    binding = current_application_registry_reader()
    if binding is None:
        raise _registry_read_error("unsupported", "verified_registry_ingress_required")
    try:
        address = ReleaseToolInterfaceAddress(
            arguments["application_id"], arguments["release_digest"], arguments["component_ref"], arguments["tool_name"],
        )
    except ValueError as exc:
        raise _registry_read_error("invalid", "invalid_release_tool_address") from exc
    read = _registry_read_constraint(arguments.get("read", {"mode": "current"}))
    page = binding.provider.get(address.resource_ref, actor=binding.actor, scope=binding.scope, read=read)
    if page.status != "ready":
        raise _registry_read_error(page.status, page.reason_code)
    record = page.records[0]
    return {"observation": record.value,
            "registry": {"resource_ref": record.resource_ref, "resource_revision": record.revision,
                         "consistency": "current", "read_mode": read.mode, "cut": _registry_cut_payload(page.cut)}}


def _handle_list_cbs_requirements(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    from .registry_read import current_application_registry_reader, registry_page_limit

    binding = current_application_registry_reader()
    if binding is None:
        raise _registry_read_error("unsupported", "verified_registry_ingress_required")
    limit = registry_page_limit(arguments)
    read = _registry_read_constraint(arguments.get("read", {"mode": "current"}))
    request = {"application_id": _application_id(arguments), "release_digest": arguments["release_digest"],
               "limit": limit, "cursor": arguments.get("cursor"), "view": "cbs_requirements"}
    page = binding.provider.query(request, actor=binding.actor, scope=binding.scope, read=read)
    if page.status != "ready":
        raise _registry_read_error(page.status, page.reason_code)
    return {"release_digest": request["release_digest"], "requirements": [item.value for item in page.records],
            "page": {"offset": page.position, "limit": limit, "returned": len(page.records), "has_more": bool(page.next_cursor),
                     "next_cursor": page.next_cursor, "consistency": "current", "read_mode": read.mode,
                     "cut": _registry_cut_payload(page.cut)}}


def _handle_list_package_impact(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return _list_addressed_application_page(arguments, "installed_package_impact", ("component_ref", "package_digest"))


def _handle_list_cbs_requirement_contracts(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return _list_addressed_application_page(
        arguments, "cbs_requirement_contracts", ("application_id", "release_digest", "requirement_digest"),
        result_field="contracts",
    )


def _handle_development_cbs(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    fields = tuple(field for field in ("project_id", "capability_ref", "source_digest") if field in arguments)
    return _list_addressed_application_page(arguments, "development_cbs", fields, result_field="requirements")


def _handle_list_cbs_dependency_impact(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    fields = ("dependency_kind", "dependency_digest")
    if "assessment_ref" in arguments:
        fields += ("assessment_ref",)
    return _list_addressed_application_page(arguments, "installed_cbs_dependency_impact", fields)


def _list_addressed_application_page(
    arguments: Mapping[str, Any], view: str, lookup_fields: tuple[str, ...], *, result_field: str = "applications",
) -> dict[str, Any]:
    from .registry_read import current_application_registry_reader, registry_page_limit

    binding = current_application_registry_reader()
    if binding is None:
        raise _registry_read_error("unsupported", "verified_registry_ingress_required")
    limit = registry_page_limit(arguments)
    read = _registry_read_constraint(arguments.get("read", {"mode": "current"}))
    query = {key: arguments[key] for key in lookup_fields}
    page = binding.provider.query({**query, "limit": limit, "cursor": arguments.get("cursor"),
                                   "view": view}, actor=binding.actor, scope=binding.scope, read=read)
    if page.status != "ready":
        raise _registry_read_error(page.status, page.reason_code)
    return {**query, result_field: [record.value for record in page.records],
            "page": {"offset": page.position, "limit": limit, "returned": len(page.records), "has_more": bool(page.next_cursor),
                     "next_cursor": page.next_cursor, "consistency": "current", "read_mode": read.mode,
                     "cut": _registry_cut_payload(page.cut)}}


def _handle_observe_federated_release(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    from .registry_read import current_application_registry_reader

    binding = current_application_registry_reader()
    if binding is None:
        raise _registry_read_error("unsupported", "verified_registry_ingress_required")
    try:
        address = FederatedReleaseAddress(
            arguments.get("metadata_root_key_id"), arguments.get("application_id"), arguments.get("release_digest"),
        )
    except ValueError as exc:
        raise _registry_read_error("invalid", "invalid_federated_release_address") from exc
    read = _registry_read_constraint(arguments.get("read", {"mode": "current"}))
    page = binding.provider.get(address.resource_ref, actor=binding.actor, scope=binding.scope, read=read)
    if page.status != "ready":
        raise _registry_read_error(page.status, page.reason_code)
    record = page.records[0]
    return {
        "observation": record.value,
        "registry": {"resource_ref": record.resource_ref, "resource_revision": record.revision,
                     "consistency": "current", "read_mode": read.mode, "cut": _registry_cut_payload(page.cut)},
    }


def _handle_observe_node_availability(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    from .registry_read import current_application_registry_reader

    binding = current_application_registry_reader()
    if binding is None:
        raise _registry_read_error("unsupported", "verified_registry_ingress_required")
    try:
        address = NodeAvailabilityAddress(application_id=arguments.get("application_id"), node_id=arguments.get("node_id"),
                                          metadata_root_key_id=arguments.get("metadata_root_key_id"))
    except ValueError as exc:
        raise _registry_read_error("invalid", "invalid_application_node_address") from exc
    read = _registry_read_constraint(arguments.get("read", {"mode": "current"}))
    page = binding.provider.get(address.resource_ref, actor=binding.actor, scope=binding.scope, read=read)
    if page.status != "ready":
        raise _registry_read_error(page.status, page.reason_code)
    record = page.records[0]
    return {
        "observation": record.value,
        "registry": {"resource_ref": record.resource_ref, "resource_revision": record.revision,
                     "consistency": "current", "read_mode": read.mode, "cut": _registry_cut_payload(page.cut)},
    }


def _handle_assess_updates(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return {
        "assessment": _read_application_registry(lambda: _sdk().assess_updates(
            application_ids=tuple(arguments.get("application_ids") or ()) or None,
            webspace_id=_webspace_id(arguments),
        )),
    }


def _handle_plan_updates(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_plan_updates": True, "request": request}
    actor_ref, subnet_ref = _context(arguments)
    return {
        "batch": _read_application_registry(lambda: _sdk().plan_available_updates(
            application_ids=tuple(arguments.get("application_ids") or ()) or None,
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            capability="applications.plan",
            idempotency_key=str(arguments.get("idempotency_key") or ""),
            webspace_id=_webspace_id(arguments),
        )),
    }


def _handle_get_update_batch(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return {"batch": _sdk().get_update_batch(str(arguments.get("batch_id") or ""))}


def _handle_apply_updates(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_apply_updates": True, "request": request}
    actor_ref, subnet_ref = _context(arguments)
    return {
        "batch": _sdk().apply_update_batch(
            str(arguments.get("batch_id") or ""),
            plan_digest=str(arguments.get("plan_digest") or ""),
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            capability="applications.apply",
            idempotency_key=str(arguments.get("idempotency_key") or ""),
            webspace_id=_webspace_id(arguments),
        )
    }


def _handle_list_components(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    application_id = _application_id(arguments)
    components = _sdk().list_application_components(
        application_id, webspace_id=_webspace_id(arguments)
    )
    deployment_revision = next(
        (
            item.get("deployment_revision")
            for item in components
            if item.get("deployment_revision") is not None
        ),
        None,
    )
    return {
        "application_id": application_id,
        "deployment_revision": deployment_revision,
        "components": components,
    }


def _handle_list_placements(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return _sdk().get_application_placement_options(
        _application_id(arguments),
        component_ref=str(arguments.get("component_ref") or "").strip() or None,
        webspace_id=_webspace_id(arguments),
        limit=max(1, min(int(arguments.get("limit") or 100), 100)),
    )


def _handle_setup_show(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return {
        "setup": _sdk().get_application_setup(
            _application_id(arguments),
            release_digest=str(arguments.get("release_digest") or "").strip() or None,
            webspace_id=_webspace_id(arguments),
        )
    }


def _handle_setup_configure(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {
            "would_configure": True,
            "application_id": _application_id(arguments),
            "component_ref": str(arguments.get("component_ref") or ""),
            "release_digest": str(arguments.get("release_digest") or ""),
            "expected_revision": int(arguments.get("expected_revision") or 0),
            "field_names": sorted(str(key) for key in (arguments.get("values") or {})),
        }
    actor_ref, subnet_ref = _context(arguments)
    return _sdk().update_application_configuration(
        _application_id(arguments),
        str(arguments.get("component_ref") or ""),
        dict(arguments.get("values") or {}),
        release_digest=str(arguments.get("release_digest") or ""),
        expected_revision=int(arguments.get("expected_revision") or 0),
        actor_ref=actor_ref,
        subnet_ref=subnet_ref,
        capability="applications.apply",
        webspace_id=_webspace_id(arguments),
    )


def _handle_setup_credential(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {
            "would_update_credential": True,
            "application_id": _application_id(arguments),
            "component_ref": str(arguments.get("component_ref") or ""),
            "slot": str(arguments.get("slot") or ""),
            "present": arguments.get("value") is not None,
            "expected_revision": int(arguments.get("expected_revision") or 0),
        }
    actor_ref, subnet_ref = _context(arguments)
    return _sdk().update_application_credential(
        _application_id(arguments),
        str(arguments.get("component_ref") or ""),
        str(arguments.get("slot") or ""),
        arguments.get("value"),
        release_digest=str(arguments.get("release_digest") or ""),
        expected_revision=int(arguments.get("expected_revision") or 0),
        actor_ref=actor_ref,
        subnet_ref=subnet_ref,
        capability="applications.apply",
        webspace_id=_webspace_id(arguments),
    )


def _handle_setup_provider(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {
            "would_configure_provider": True,
            "application_id": _application_id(arguments),
            "provider_id": str(arguments.get("provider_id") or ""),
            "field_names": sorted(
                str(key) for key in (arguments.get("values") or {})
            ),
            "expected_revision": int(arguments.get("expected_revision") or 0),
        }
    actor_ref, subnet_ref = _context(arguments)
    return _sdk().update_provider_configuration(
        _application_id(arguments),
        str(arguments.get("provider_id") or ""),
        dict(arguments.get("values") or {}),
        release_digest=str(arguments.get("release_digest") or ""),
        expected_revision=int(arguments.get("expected_revision") or 0),
        actor_ref=actor_ref,
        subnet_ref=subnet_ref,
        capability="applications.apply",
        webspace_id=_webspace_id(arguments),
    )


def _apply_home_pin(effect: Callable[[], Any]) -> Any:
    from adaos.services.desktop_applications import DesktopPinChoicesUnavailable
    from adaos.services.policy.caller import CallerAccessDenied

    try:
        return _read_application_registry(effect)
    except DesktopPinChoicesUnavailable as exc:
        raise RootMcpToolError(
            "desktop_pin_choices_unavailable", "Current Home pin choices are unavailable. Refresh the Application before retrying.",
            details={"reason_code": exc.reason_code, "retryable": True},
        ) from exc
    except CallerAccessDenied as exc:
        raise RootMcpToolError(
            "desktop_application_unavailable", "The current Application is unavailable for Home pinning on this Desktop.",
            details={"reason_code": "desktop_application_unavailable", "retryable": False},
        ) from exc


def _handle_set_home_pin(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {
            "would_set_home_pin": True,
            "application_id": _application_id(arguments),
            "pinned": bool(arguments.get("pinned")),
            "webspace_id": _webspace_id(arguments),
        }
    return {
        "home": _apply_home_pin(lambda: _sdk().set_home_pinned(
            _application_id(arguments),
            pinned=bool(arguments.get("pinned")),
            webspace_id=_webspace_id(arguments),
        ))
    }


def _handle_list_home_targets(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    del dry_run
    return {"home_targets": _read_application_registry(lambda: _sdk().list_home_targets(_application_id(arguments)))}


def _handle_set_home_pins(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    webspace_ids = [str(item) for item in (arguments.get("webspace_ids") or [])]
    if dry_run:
        return {
            "would_set_home_pins": True,
            "application_id": _application_id(arguments),
            "webspace_ids": webspace_ids,
        }
    return {
        "home_targets": _apply_home_pin(lambda: _sdk().set_home_pinned_many(
            _application_id(arguments), webspace_ids=webspace_ids
        ))
    }


def _handle_reorder_home(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {
            "would_reorder_home": True,
            "application_id": _application_id(arguments),
            "to_index": int(arguments.get("to_index") or 0),
            "webspace_id": _webspace_id(arguments),
        }
    return {
        "home": _sdk().reorder_home_application(
            _application_id(arguments),
            to_index=int(arguments.get("to_index") or 0),
            webspace_id=_webspace_id(arguments),
        )
    }


def _handle_update_settings(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_update_settings": True, "request": request}
    actor_ref, subnet_ref = _context(arguments)
    idempotency_key = str(arguments.get("idempotency_key") or "").strip()
    application_id = _application_id(arguments)
    sdk = _sdk()
    planned = sdk.plan_update_track(
        application_id,
        update_track="prerelease"
        if bool(arguments.get("use_prerelease"))
        else "stable",
        update_policy=(
            "auto_compatible"
            if bool(arguments.get("auto_update_enabled"))
            else "notify"
        ),
        paused=bool(arguments.get("paused", False)),
        expected_revision=int(arguments.get("expected_revision") or 0),
        actor_ref=actor_ref,
        subnet_ref=subnet_ref,
        capability="applications.plan",
        idempotency_key=idempotency_key,
    )
    applied = sdk.apply_operation(
        str(planned.get("operation_id") or ""),
        plan_digest=str(planned.get("plan_digest") or ""),
        actor_ref=actor_ref,
        subnet_ref=subnet_ref,
        capability="applications.apply",
        idempotency_key=idempotency_key,
        webspace_id=_webspace_id(arguments),
    )
    return {
        "operation": applied,
        "settings": {
            "auto_update_enabled": bool(arguments.get("auto_update_enabled")),
            "use_prerelease": bool(arguments.get("use_prerelease")),
            "paused": bool(arguments.get("paused", False)),
        },
    }


def _handle_access_show(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return {
        "access": _sdk().get_application_access_surface(
            _application_id(arguments),
            release_digest=str(arguments.get("release_digest") or "").strip() or None,
            activity_limit=int(arguments.get("activity_limit") or 50),
        )
    }


def _handle_access_users(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return {
        "users_access": _sdk().get_users_access_surface(
            activity_limit=int(arguments.get("activity_limit") or 50)
        )
    }


def _handle_access_reviews(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return {
        "findings": _sdk().list_application_access_reviews(
            str(arguments.get("application_id") or "").strip() or None,
            stale_days=int(arguments.get("stale_days") or 90),
        )
    }


def _handle_access_privacy(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return _sdk().get_application_privacy_report(
        _application_id(arguments),
        release_digest=str(arguments.get("release_digest") or ""),
    )


def _handle_access_simulate(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return _sdk().simulate_application_access(
        _application_id(arguments),
        release_digest=str(arguments.get("release_digest") or ""),
        subject_ref=str(arguments.get("subject_ref") or ""),
        permission_id=str(arguments.get("permission_id") or ""),
        app_capability=str(arguments.get("app_capability") or ""),
        application_roles=_string_list(arguments.get("application_roles")),
        permission_ceiling=_string_list(arguments.get("permission_ceiling")),
        explicit_denies=_string_list(arguments.get("explicit_denies")),
        constraints=dict(arguments.get("constraints") or {}),
        actor_chain=dict(arguments.get("actor_chain") or {}),
        component_capabilities=_string_list(arguments.get("component_capabilities")),
    )


def _handle_access_grant(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"would_grant": True, "application_id": _application_id(arguments)}
    mutation = _mcp_mutation_context(arguments, "applications.apply")
    ceiling = _string_list(arguments.get("permission_ceiling"))
    return {
        "grant": _sdk().grant_application_access(
            _application_id(arguments),
            release_digest=str(arguments.get("release_digest") or ""),
            subject_ref=str(arguments.get("subject_ref") or ""),
            application_roles=_string_list(arguments.get("application_roles")),
            issuer_ref=mutation["actor_ref"],
            permission_ceiling=ceiling or None,
            explicit_denies=_string_list(arguments.get("explicit_denies")),
            constraints=dict(arguments.get("constraints") or {}),
            expires_at=str(arguments.get("expires_at") or "").strip() or None,
            **mutation,
        )
    }


def _handle_access_change(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {"would_change": True, "grant_id": arguments.get("grant_id")}
    mutation = _mcp_mutation_context(arguments, "applications.apply")
    ceiling = arguments.get("permission_ceiling")
    denies = arguments.get("explicit_denies")
    constraints = arguments.get("constraints")
    return {
        "grant": _sdk().change_application_access(
            str(arguments.get("grant_id") or ""),
            release_digest=str(arguments.get("release_digest") or ""),
            application_roles=_string_list(arguments.get("application_roles")),
            expected_revision=int(arguments.get("expected_revision") or 0),
            permission_ceiling=(_string_list(ceiling) or None)
            if ceiling is not None
            else None,
            explicit_denies=_string_list(denies) if denies is not None else None,
            constraints=dict(constraints) if isinstance(constraints, Mapping) else None,
            expires_at=str(arguments.get("expires_at") or "").strip() or None,
            issuer_ref=mutation["actor_ref"],
            **mutation,
        )
    }


def _handle_access_revoke(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {"would_revoke": True, "grant_id": arguments.get("grant_id")}
    mutation = _mcp_mutation_context(arguments, "applications.apply")
    mutation.pop("idempotency_key")
    return {
        "grant": _sdk().revoke_application_access(
            str(arguments.get("grant_id") or ""),
            expected_revision=int(arguments.get("expected_revision") or 0),
            issuer_ref=mutation["actor_ref"],
            **mutation,
        )
    }


def _handle_access_export(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return {
        "snapshot": _sdk().export_application_access_snapshot(
            _application_id(arguments)
        )
    }


def _handle_access_import(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    mutation = _mcp_mutation_context(arguments, "applications.apply")
    return _sdk().import_application_access_snapshot(
        dict(arguments.get("snapshot") or {}),
        apply=bool(arguments.get("apply", False)) and not dry_run,
        **mutation,
    )


def _handle_access_connected_account(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {
            "would_update": True,
            "application_id": _application_id(arguments),
            "account_id": arguments.get("account_id"),
        }
    mutation = _mcp_mutation_context(arguments, "applications.apply")
    account = {
        key: arguments.get(key)
        for key in (
            "release_digest",
            "account_id",
            "provider_id",
            "subject_ref",
            "mode",
            "scopes",
            "status",
            "token_expires_at",
            "scope_changed_at",
        )
    }
    account["scopes"] = _string_list(account.get("scopes"))
    return {
        "connected_account": _sdk().put_application_connected_account(
            _application_id(arguments),
            account,
            expected_revision=int(arguments.get("expected_revision") or 0),
            **mutation,
        )
    }


def _handle_access_update_review(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return _sdk().get_application_update_review(
        _application_id(arguments),
        old_release_digest=str(arguments.get("old_release_digest") or ""),
        new_release_digest=str(arguments.get("new_release_digest") or ""),
    )


def _handle_access_profile(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return _sdk().profile_application_permissions(
        _application_id(arguments),
        release_digest=str(arguments.get("release_digest") or ""),
        observed_capabilities=_string_list(arguments.get("observed_capabilities")),
        inferred_capabilities=_string_list(arguments.get("inferred_capabilities")),
        previous_release_digest=(
            str(arguments.get("previous_release_digest") or "").strip() or None
        ),
    )


def _handle_access_verify_release(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {
            "would_verify": True,
            "application_id": _application_id(arguments),
            "release_digest": arguments.get("release_digest"),
        }
    mutation = _mcp_mutation_context(arguments, "applications.plan")
    return _sdk().verify_application_release(
        _application_id(arguments),
        release_digest=str(arguments.get("release_digest") or ""),
        source_commit=str(arguments.get("source_commit") or ""),
        observed_capabilities=_string_list(arguments.get("observed_capabilities")),
        inferred_capabilities=_string_list(arguments.get("inferred_capabilities")),
        regression_evidence=_string_list(arguments.get("regression_evidence")),
        access_matrix_evidence=_string_list(arguments.get("access_matrix_evidence")),
        pending_action_evidence=_string_list(arguments.get("pending_action_evidence")),
        audit_evidence=_string_list(arguments.get("audit_evidence")),
        disclosure_evidence=_string_list(arguments.get("disclosure_evidence")),
        redaction_evidence=_string_list(arguments.get("redaction_evidence")),
        release_scope=str(arguments.get("release_scope") or "candidate"),
        **mutation,
    )


def _handle_releases(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    from adaos.services.applications.release_contract import with_public_release_options
    application_id = _application_id(arguments)
    sdk = _sdk()
    light = arguments.get("view") == "summary"
    model = _read_application_registry(lambda: sdk.get_application(application_id,
        webspace_id=_webspace_id(arguments), **({"view": "dashboard"} if light else {})))
    releases = _read_application_registry(lambda: sdk.list_releases(application_id,
        **({"view": "summary"} if light else {})))
    return {"releases": with_public_release_options(releases, model)}


def _handle_operations(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    application_id = str(arguments.get("application_id") or "").strip() or None
    return {"operations": _sdk().list_operations(application_id)}


def _handle_operation_events(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return _sdk().poll_operation_events(
        application_id=str(arguments.get("application_id") or "").strip() or None,
        cursor=str(arguments.get("cursor") or "").strip() or None,
        limit=int(arguments.get("limit") or 50),
        **({'tail': True} if arguments.get('tail') is True else {}),
    )


def _handle_get_operation(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    operation_id = str(arguments.get("operation_id") or "").strip()
    if not operation_id:
        raise ValueError("operation_id is required")
    return {"operation": _sdk().get_operation(operation_id)}


def _handle_list_trial_access(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    application_id = str(arguments.get("application_id") or "").strip() or None
    return {"grants": _sdk().list_trial_access(application_id)}


def _handle_get_prerelease_rollout(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return {"rollout": _sdk().get_prerelease_rollout(_application_id(arguments))}


def _handle_list_development_reports(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    actor, _ = _context(arguments)
    return {"reports": _sdk().list_development_reports(actor_ref=actor)}


def _handle_publication_reports(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return {"reports": _builder_sdk().list_publication_reports(arguments["application_id"])}


def _handle_development_report_status(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    report_id = str(arguments.get("report_id") or "").strip()
    if not report_id:
        raise ValueError("report_id is required")
    return {
        "report": _sdk().get_development_report(report_id),
        "status": _sdk().get_development_report_status(report_id),
    }


def _handle_development_report_intakes(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if arguments.get("application_id"):
        actor, subnet = _context(arguments)
        return _sdk().publisher_report_inbox(arguments["application_id"], actor_ref=actor, subnet_ref=subnet,
                                             before_batch_id=arguments.get("before_batch_id"))
    if arguments.get("before_batch_id"):
        raise ValueError("Choose the publisher Application before loading more reviews")
    return {"intakes": _sdk().list_development_report_intakes()}


def _handle_development_report_appeals(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    report_id = str(arguments.get("report_id") or "").strip() or None
    return {"appeals": _sdk().list_development_report_appeals(report_id)}


def _handle_publisher_development_report_appeals(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    report_id = str(arguments.get("report_id") or "").strip() or None
    return {"appeals": _sdk().list_publisher_development_report_appeals(report_id)}


def _handle_development_report_triage(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    report_id = str(arguments.get("report_id") or "").strip()
    if not report_id:
        raise ValueError("report_id is required")
    return _sdk().get_development_report_triage(
        report_id,
        threshold=float(arguments.get("threshold", 0.65)),
        limit=int(arguments.get("limit", 10)),
    )


def _handle_submit_development_report(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_submit_report": True, "request": request}
    return _sdk().submit_development_report(
        _application_id(arguments),
        summary=str(arguments.get("summary") or ""),
        details=str(arguments.get("details") or ""),
        evidence=tuple(arguments.get("evidence") or ()),
        installed_release_digest=(
            str(arguments.get("installed_release_digest") or "").strip() or None
        ),
        **_mcp_mutation_context(arguments, "applications.report"),
    )


def _handle_sync_development_reports(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {"would_sync_reports": True, "limit": int(arguments.get("limit", 20))}
    return _sdk().sync_development_reports(
        limit=int(arguments.get("limit", 20)),
        **_mcp_mutation_context(arguments, "applications.report"),
    )


def _handle_triage_development_report(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_triage_report": True, "request": request}
    return _sdk().triage_development_report(
        str(arguments.get("report_id") or ""),
        outcome=str(arguments.get("outcome") or ""),
        reason_code=str(arguments.get("reason_code") or "").strip() or None,
        **_mcp_mutation_context(arguments, "applications.publisher.triage"),
    )


def _handle_accept_development_report(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_accept_report": True, "request": request}
    return _sdk().accept_development_report(
        str(arguments.get("report_id") or ""),
        policy_ref=str(arguments.get("policy_ref") or "").strip() or None,
        **_mcp_mutation_context(arguments, "applications.publisher.triage"),
    )


def _handle_review_development_reports(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"would_review_reports": len(arguments["decisions"]), "application_id": arguments["application_id"]}
    return _sdk().review_development_reports(
        arguments["application_id"], arguments["decisions"],
        **_mcp_mutation_context(arguments, "applications.publisher.triage"),
    )


def _handle_set_development_report_status(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_set_report_status": True, "request": request}
    return _sdk().set_development_report_status(
        str(arguments.get("report_id") or ""),
        status=str(arguments.get("status") or ""),
        reason_code=str(arguments.get("reason_code") or "").strip() or None,
        release_digest=str(arguments.get("release_digest") or "").strip() or None,
        **_mcp_mutation_context(arguments, "applications.publisher.triage"),
    )


def _handle_submit_development_report_appeal(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_submit_appeal": True, "request": request}
    return _sdk().submit_development_report_appeal(
        str(arguments.get("report_id") or ""),
        statement=str(arguments.get("statement") or ""),
        **_mcp_mutation_context(arguments, "applications.report"),
    )


def _handle_resolve_development_report_appeal(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_resolve_appeal": True, "request": request}
    return _sdk().resolve_development_report_appeal(
        str(arguments.get("appeal_id") or ""),
        resolution=str(arguments.get("resolution") or ""),
        rationale=str(arguments.get("rationale") or ""),
        **_mcp_mutation_context(arguments, "applications.publisher.triage"),
    )


def _handle_verify_development_report_release(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_verify_report_release": True, "request": request}
    return _sdk().verify_development_report_release(
        str(arguments.get("report_id") or ""),
        outcome=str(arguments.get("outcome") or ""),
        release_digest=str(arguments.get("release_digest") or ""),
        **_mcp_mutation_context(arguments, "applications.report"),
    )


def _handle_request_development_report_resync(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_request_report_resync": True, "request": request}
    return _sdk().request_development_report_resync(
        str(arguments.get("report_id") or ""),
        after_revision=int(arguments.get("after_revision", 0)),
        limit=int(arguments.get("limit", 100)),
        **_mcp_mutation_context(arguments, "applications.report"),
    )


def _builder_request(arguments: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in arguments.items() if key != "_mcp_context"}


def _handle_work_plan(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return _builder_sdk().get_work_plan(arguments["application_id"])


def _handle_conversation_context(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return _builder_sdk().get_conversation_context(arguments["application_id"], arguments.get("locale", "en"))


def _handle_planning_applications(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return _read_application_registry(lambda: _builder_sdk().list_planning_applications(**_builder_request(arguments)))


def _handle_compare_editions(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return _builder_sdk().compare_editions(**_builder_request(arguments))


def _handle_edition_facts(arguments, *, dry_run):
    return _sdk().get_edition_facts(**_builder_request(arguments))


def _handle_plan_source_alignment(arguments, *, dry_run):
    return _sdk().plan_source_alignment(**_builder_request(arguments))


def _handle_apply_source_alignment(arguments, *, dry_run):
    if dry_run:
        return {"would_apply": arguments["plan_digest"]}
    return _sdk().apply_source_alignment(**_builder_request(arguments))


def _handle_read_edition_source(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return _builder_sdk().read_edition_source(**_builder_request(arguments))


def _handle_change_work_plan(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"would_apply": arguments["action"], "track": arguments["track"], "expected_revision": arguments["expected_revision"]}
    return _builder_sdk().change_work_plan(
        arguments["application_id"], arguments["track"], action=arguments["action"],
        data=arguments["data"], expected_revision=arguments["expected_revision"],
        **_mcp_mutation_context(arguments, "applications.develop"),
    )


def _handle_development_list_operations(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    application_id = str(arguments.get("application_id") or "").strip() or None
    return {"operations": _read_application_registry(
        lambda: _builder_sdk().list_development_operations(application_id))}


def _handle_development_get_operation(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    operation_id = str(arguments.get("operation_id") or "").strip()
    return {"operation": _builder_sdk().get_development_operation(
        operation_id or None, application_id=arguments.get("application_id"),
        idempotency_key=arguments.get("idempotency_key"))}


def _handle_development_reconcile_operation(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    operation_id = str(arguments.get("operation_id") or "").strip()
    if not operation_id:
        raise ValueError("operation_id is required")
    if dry_run:
        return {"would_reconcile_operation": True, "operation_id": operation_id}
    actor_ref, subnet_ref = _context(arguments)
    return {
        "operation": _builder_sdk().reconcile_development_operation(
            operation_id,
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            capability="applications.recover",
            **({"queue": True} if arguments.get("background") else {}),
        )
    }


def _handle_development_create(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {
            "would_create_application": True,
            "request": _builder_request(arguments),
        }
    return _builder_sdk().create_application(
        _application_id(arguments),
        title=str(arguments.get("title") or ""),
        summary=str(arguments.get("summary") or ""),
        template=str(arguments.get("template") or "empty"),
        visibility=str(arguments.get("visibility") or "private"),
        kind=str(arguments.get("kind") or "application"),
        owner_application_id=str(
            arguments.get("owner_application_id") or ""
        ).strip()
        or None,
        protection=(
            dict(arguments["protection"])
            if isinstance(arguments.get("protection"), Mapping)
            else None
        ),
        expected_revision=int(arguments.get("expected_revision") or 0),
        **_mcp_mutation_context(arguments, "applications.develop"),
    )


def _handle_development_materialize(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {
            "would_materialize_application": True,
            "request": _builder_request(arguments),
        }
    return _builder_sdk().materialize_application(
        _application_id(arguments),
        revision=str(arguments.get("revision") or ""),
        source_webspace_id=str(arguments.get("source_webspace_id") or "desktop"),
        expected_revision=int(arguments.get("expected_revision") or 0),
        **_mcp_mutation_context(arguments, "applications.develop"),
    )


def _handle_development_update_metadata(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {
            "would_update_application_metadata": True,
            "request": _builder_request(arguments),
        }
    return _builder_sdk().update_application_metadata(
        _application_id(arguments),
        title=str(arguments.get("title") or ""),
        summary=str(arguments.get("summary") or ""),
        categories=tuple(arguments.get("categories") or ()),
        expected_revision=int(arguments.get("expected_revision") or 0),
        **_mcp_mutation_context(arguments, "applications.develop"),
    )


def _handle_development_delete(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {
            "would_delete_application_development": True,
            "request": _builder_request(arguments),
        }
    return _builder_sdk().delete_application_development(
        _application_id(arguments),
        expected_manifest_digest=str(arguments.get("expected_manifest_digest") or ""),
        expected_primary_ref=str(arguments.get("expected_primary_ref") or ""),
        confirmed=arguments.get("confirmed") is True,
        expected_revision=int(arguments.get("expected_revision") or 0),
        **_mcp_mutation_context(arguments, "applications.develop"),
    )


def _handle_development_preview(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {
            "would_preview_application": True,
            "request": _builder_request(arguments),
        }
    return _builder_sdk().preview_development(
        _application_id(arguments),
        source_webspace_id=str(arguments.get("source_webspace_id") or "desktop"),
        expected_revision=int(arguments.get("expected_revision") or 0),
        **_mcp_mutation_context(arguments, "applications.develop"),
    )


def _handle_development_create_trial(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {"would_create_trial": True, "request": _builder_request(arguments)}
    permission_decision: dict[str, Any] | None = None
    if isinstance(arguments.get("permission_decision"), bool):
        actor_ref, _ = _context(arguments)
        approved = arguments["permission_decision"] is True
        permission_decision = {
            "approved": approved,
            "actor": actor_ref,
            "actor_type": "user" if actor_ref.startswith("user:") else "service",
            "approval_id": (
                "application-trial:"
                f"{_application_id(arguments)}:"
                f"{str(arguments.get('idempotency_key') or '').strip()}"
            ),
            "reason": (
                "explicit_trial_permission_approval"
                if approved
                else "explicit_trial_permission_rejection"
            ),
        }
    return _builder_sdk().create_trial(
        _application_id(arguments),
        source_webspace_id=str(arguments.get("source_webspace_id") or "desktop"),
        expected_revision=int(arguments.get("expected_revision") or 0),
        permission_decision=permission_decision,
        **_mcp_mutation_context(arguments, "applications.develop"),
    )


def _handle_development_decide_trial(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {"would_decide_trial": True, "request": _builder_request(arguments)}
    return _builder_sdk().decide_trial(
        _application_id(arguments),
        accepted=bool(arguments.get("accepted")),
        expected_revision=int(arguments.get("expected_revision") or 0),
        **_mcp_mutation_context(arguments, "applications.develop"),
    )


def _handle_development_publish_link_trial(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {
            "would_publish_link_trial": True,
            "request": _builder_request(arguments),
        }
    return _builder_sdk().publish_link_trial(
        _application_id(arguments),
        str(arguments.get("candidate_id") or ""),
        addresses_report_ids=tuple(arguments.get("addresses_report_ids") or ()),
        expected_revision=int(arguments.get("expected_revision") or 0),
        **_mcp_mutation_context(arguments, "applications.publish"),
    )


def _handle_development_publish_prerelease(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {
            "would_publish_prerelease": True,
            "request": _builder_request(arguments),
        }
    return _builder_sdk().publish_prerelease(
        _application_id(arguments),
        str(arguments.get("candidate_id") or ""),
        expected_prerelease_digest=(
            str(arguments.get("expected_prerelease_digest") or "").strip() or None
        ),
        addresses_report_ids=tuple(arguments.get("addresses_report_ids") or ()),
        expected_revision=int(arguments.get("expected_revision") or 0),
        **({"queue": True, "source_webspace_id": str(arguments.get("source_webspace_id") or "desktop")}
           if arguments.get("background") else {}),
        **_mcp_mutation_context(arguments, "applications.publish"),
    )


def _handle_development_promote_stable(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {"would_promote_stable": True, "request": _builder_request(arguments)}
    return _builder_sdk().promote_stable(
        _application_id(arguments),
        str(arguments.get("candidate_id") or ""),
        expected_stable_digest=(
            str(arguments.get("expected_stable_digest") or "").strip() or None
        ),
        expected_revision=int(arguments.get("expected_revision") or 0),
        **_mcp_mutation_context(arguments, "applications.publish"),
    )


def _handle_development_publish_stable_source(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {
            "would_publish_stable_source": True,
            "request": _builder_request(arguments),
        }
    return _builder_sdk().publish_stable_source(
        _application_id(arguments),
        str(arguments.get("release_digest") or ""),
        release_notes=str(arguments.get("release_notes") or ""),
        expected_revision=int(arguments.get("expected_revision") or 0),
        **_mcp_mutation_context(arguments, "applications.publish"),
    )


def _handle_development_publish_to_registry(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    if dry_run:
        return {
            "would_publish_to_registry": True,
            "request": _builder_request(arguments),
        }
    return _builder_sdk().publish_to_registry(
        _application_id(arguments),
        str(arguments.get("release_digest") or ""),
        queue=True,
        release_notes=str(arguments.get("release_notes") or ""),
        expected_revision=int(arguments.get("expected_revision") or 0),
        **_mcp_mutation_context(arguments, "applications.publish"),
    )


def _handle_plan(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_plan": True, "request": request}
    actor_ref, subnet_ref = _context(arguments)
    application_id = _application_id(arguments)
    kind = str(arguments.get("kind") or "").strip()
    common = {
        "expected_revision": int(arguments.get("expected_revision") or 0),
        "actor_ref": actor_ref,
        "subnet_ref": subnet_ref,
        "capability": "applications.plan",
        "idempotency_key": str(arguments.get("idempotency_key") or "").strip(),
    }
    sdk = _sdk()
    if kind == "install":
        operation = sdk.plan_install(
            application_id,
            webspace_id=_webspace_id(arguments),
            release_digest=str(arguments.get("release_digest") or "").strip() or None,
            data_policy=str(arguments.get("data_policy") or "retain"),
            access_redemption_id=str(
                arguments.get("access_redemption_id") or ""
            ).strip()
            or None,
            **common,
        )
    elif kind == "update":
        operation = sdk.plan_update(
            application_id,
            webspace_id=_webspace_id(arguments),
            release_digest=str(arguments.get("release_digest") or "").strip() or None,
            access_redemption_id=str(
                arguments.get("access_redemption_id") or ""
            ).strip()
            or None,
            **common,
        )
    elif kind == "remove":
        operation = sdk.plan_remove(
            application_id,
            data_policy=str(arguments.get("data_policy") or "retain"),
            **common,
        )
    elif kind == "select_track":
        operation = sdk.plan_update_track(
            application_id,
            update_track=str(arguments.get("update_track") or "stable"),
            update_policy=str(arguments.get("update_policy") or "auto_compatible"),
            paused=bool(arguments.get("paused", False)),
            pinned_release_digest=str(
                arguments.get("pinned_release_digest") or ""
            ).strip()
            or None,
            **common,
        )
    elif kind == "relocate_component":
        component_ref = str(arguments.get("component_ref") or "").strip()
        target_node_id = str(arguments.get("target_node_id") or "").strip()
        if not component_ref or not target_node_id:
            raise ValueError(
                "relocate_component requires component_ref and target_node_id"
            )
        operation = sdk.plan_relocate_component(
            application_id,
            component_ref=component_ref,
            target_node_id=target_node_id,
            **common,
        )
    elif kind == "install_component":
        component_ref = str(arguments.get("component_ref") or "").strip()
        target_node_id = str(arguments.get("target_node_id") or "").strip()
        if not component_ref or not target_node_id:
            raise ValueError(
                "install_component requires component_ref and target_node_id"
            )
        operation = sdk.plan_install_component(
            application_id,
            component_ref=component_ref,
            target_node_id=target_node_id,
            **common,
        )
    elif kind == "remove_component":
        component_ref = str(arguments.get("component_ref") or "").strip()
        if not component_ref:
            raise ValueError("remove_component requires component_ref")
        operation = sdk.plan_remove_component(
            application_id,
            component_ref=component_ref,
            **common,
        )
    else:
        raise ValueError(
            "kind must be install, update, remove, select_track, "
            "relocate_component, install_component, or remove_component"
        )
    return _operation_result(operation)


def _handle_apply(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_apply": True, "request": request}
    actor_ref, subnet_ref = _context(arguments)
    return _operation_result(
        _sdk().apply_operation(
            str(arguments.get("operation_id") or ""),
            plan_digest=str(arguments.get("plan_digest") or ""),
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            capability="applications.apply",
            idempotency_key=str(arguments.get("idempotency_key") or ""),
            webspace_id=_webspace_id(arguments),
        )
    )


def _handle_explain(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    operation_id = str(arguments.get("operation_id") or "").strip()
    if not operation_id:
        raise ValueError("operation_id is required")
    return {"explanation": _sdk().explain_plan(operation_id)}


def _call_release_link_tool(handler, *args, **kwargs) -> dict[str, Any]:
    from adaos.services.root.client import RootHttpError

    try:
        return handler(*args, **kwargs)
    except RootHttpError as exc:
        remedies = {
            "release_link_recipient_unavailable": "Choose a registered recipient Hub in the same zone.",
            "release_link_hub_zone_required": "Check this Hub's registration with Root and retry.",
            "release_link_inactive": "Ask the publisher for a fresh invitation.",
            "release_link_unavailable": "Check the recipient Hub and ask the publisher for a fresh invitation.",
            "release_link_used": "Ask the publisher for another invitation.",
            "release_link_conflict": "Open the release again to review a fresh invitation.",
            "archive_too_large": "Ask the publisher for a smaller Application package.",
        }
        code = exc.error_code if exc.error_code in remedies else "release_link_service_unavailable"
        raise RootMcpToolError(code, remedies.get(code, "Check the Hub connection to Root and retry.")) from exc


def _handle_issue_release_link(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"would_create_invitation": True}
    actor, subnet = _context(arguments)
    return _call_release_link_tool(_sdk().issue_release_link, _application_id(arguments), stage=arguments["stage"],
        release_digest=arguments["release_digest"], expected_revision=arguments["expected_revision"],
        recipient_ref=arguments["recipient_ref"], expires_at=arguments["expires_at"],
        actor_ref=actor, subnet_ref=subnet, capability="applications.publish",
        idempotency_key=arguments["idempotency_key"], webspace_id=_webspace_id(arguments))


def _handle_plan_release_link_install(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"would_prepare_installation": True}
    actor, subnet = _context(arguments)
    return _call_release_link_tool(_sdk().plan_release_link_install, arguments["link"], actor_ref=actor, subnet_ref=subnet,
        capability="applications.plan", webspace_id=_webspace_id(arguments))


def _handle_revoke_release_link(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"would_revoke_invitation": True}
    actor, subnet = _context(arguments)
    return _call_release_link_tool(_sdk().revoke_release_link, arguments["link_id"], actor_ref=actor, subnet_ref=subnet,
        capability="applications.publish")


def _handle_issue_trial_access(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_issue": True, "request": request}
    actor_ref, subnet_ref = _context(arguments)
    return {
        "trial_access": _sdk().issue_trial_access(
            _application_id(arguments),
            publisher_ref=subnet_ref,
            recipient_subnet_ref=str(arguments.get("recipient_subnet_ref") or ""),
            recipient_key_ref=str(arguments.get("recipient_key_ref") or ""),
            scope=str(arguments.get("scope") or ""),
            release_digest=str(arguments.get("release_digest") or "").strip() or None,
            expires_at=str(arguments.get("expires_at") or ""),
            allowed_zones=tuple(arguments.get("allowed_zones") or ()),
            max_uses=int(arguments.get("max_uses") or 1),
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            capability="applications.apply",
            idempotency_key=str(arguments.get("idempotency_key") or ""),
        )
    }


def _handle_revoke_trial_access(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_revoke": True, "request": request}
    actor_ref, subnet_ref = _context(arguments)
    return {
        "grant": _sdk().revoke_trial_access(
            str(arguments.get("grant_id") or ""),
            publisher_ref=subnet_ref,
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            capability="applications.apply",
            expected_revision=int(arguments.get("expected_revision") or 0),
        )
    }


def _handle_resolve_trial_link(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {
        key: value
        for key, value in arguments.items()
        if key not in {"_mcp_context", "link"}
    }
    if dry_run:
        return {"would_redeem": True, "request": request}
    raw = arguments.get("_mcp_context")
    context = dict(raw) if isinstance(raw, Mapping) else {}
    scope = context.get("scope") if isinstance(context.get("scope"), Mapping) else {}
    actor_ref, subnet_ref = _context(arguments)
    zone = str(scope.get("zone") or "").strip()
    if not zone:
        raise ValueError("MCP zone context is required")
    return {
        "redemption": _sdk().resolve_trial_link(
            str(arguments.get("link") or ""),
            recipient_subnet_ref=subnet_ref,
            recipient_key_ref=str(arguments.get("recipient_key_ref") or ""),
            zone=zone,
            actor_ref=actor_ref,
            capability="applications.trial.redeem",
            redemption_id=str(arguments.get("redemption_id") or ""),
        )
    }


def _handle_plan_trial_link_install(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {
        key: value
        for key, value in arguments.items()
        if key not in {"_mcp_context", "link"}
    }
    if dry_run:
        return {"would_plan_trial_install": True, "request": request}
    raw = arguments.get("_mcp_context")
    context = dict(raw) if isinstance(raw, Mapping) else {}
    scope = context.get("scope") if isinstance(context.get("scope"), Mapping) else {}
    actor_ref, subnet_ref = _context(arguments)
    zone = str(scope.get("zone") or "").strip()
    if not zone:
        raise ValueError("MCP zone context is required")
    return _sdk().plan_trial_link_install(
        str(arguments.get("link") or ""),
        recipient_key_ref=str(arguments.get("recipient_key_ref") or ""),
        zone=zone,
        redemption_id=str(arguments.get("redemption_id") or ""),
        expected_revision=int(arguments.get("expected_revision") or 0),
        actor_ref=actor_ref,
        subnet_ref=subnet_ref,
        capability="applications.trial.install",
        idempotency_key=str(arguments.get("idempotency_key") or ""),
        data_policy=str(arguments.get("data_policy") or "retain"),
    )


def _handle_set_prerelease_rollout(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_set_rollout": True, "request": request}
    actor_ref, subnet_ref = _context(arguments)
    return {
        "rollout": _sdk().set_prerelease_rollout(
            _application_id(arguments),
            release_digest=str(arguments.get("release_digest") or ""),
            percentage=int(arguments.get("percentage") or 0),
            paused=bool(arguments.get("paused", False)),
            minimum_health_subnets=int(arguments.get("minimum_health_subnets") or 0),
            failure_threshold=float(arguments.get("failure_threshold") or 0.0),
            expected_revision=int(arguments.get("expected_revision") or 0),
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            capability="applications.publish",
            idempotency_key=str(arguments.get("idempotency_key") or ""),
            resume_after_halt=bool(arguments.get("resume_after_halt", False)),
        )
    }


def _handle_record_prerelease_health(
    arguments: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    request = {key: value for key, value in arguments.items() if key != "_mcp_context"}
    if dry_run:
        return {"would_record_health": True, "request": request}
    actor_ref, subnet_ref = _context(arguments)
    return _sdk().record_prerelease_health(
        _application_id(arguments),
        str(arguments.get("release_digest") or ""),
        outcome=str(arguments.get("outcome") or ""),
        installation_revision=int(arguments.get("installation_revision") or 0),
        evidence_digest=str(arguments.get("evidence_digest") or ""),
        observed_at=str(arguments.get("observed_at") or ""),
        actor_ref=actor_ref,
        subnet_ref=subnet_ref,
        capability="applications.apply",
        idempotency_key=str(arguments.get("idempotency_key") or ""),
    )


def _handle_lifecycle_show(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return {"lifecycle": _sdk().get_lifecycle(_application_id(arguments), webspace_id=_webspace_id(arguments))}


def _handle_lifecycle_source(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return {"lifecycle": _sdk().get_lifecycle_for_source(str(arguments.get("source_kind") or ""),
        str(arguments.get("source_id") or ""), webspace_id=_webspace_id(arguments))}


def _handle_lifecycle_operations(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return _read_application_registry(lambda: _sdk().list_lifecycle_operations(
        _application_id(arguments), limit=int(arguments.get("limit") or 50)))


def _handle_lifecycle_trials(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return _sdk().list_trials(_application_id(arguments), limit=int(arguments.get("limit") or 50),
        offset=int(arguments.get("offset") or 0), include_storage=bool(arguments.get("include_storage")))


def _handle_lifecycle_events(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return _sdk().poll_lifecycle_events(application_id=arguments.get("application_id"),
        cursor=arguments.get("cursor"), limit=int(arguments.get("limit") or 50))


def _handle_lifecycle_prepare(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"would_prepare": True, "application_id": _application_id(arguments)}
    return _sdk().prepare_local_trial(_application_id(arguments), str(arguments.get("candidate_id") or ""),
        webspace_id=_webspace_id(arguments),
        beta_data_source=str(arguments.get("beta_data_source") or "continue_beta"),
        acknowledge_beta_data_reset=bool(arguments.get("acknowledge_beta_data_reset")),
        **_mcp_mutation_context(arguments, "applications.develop"))


def _handle_lifecycle_decide(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"would_decide": True, "application_id": _application_id(arguments)}
    return _sdk().decide_local_candidate(_application_id(arguments), str(arguments.get("candidate_id") or ""),
        accepted=bool(arguments.get("accepted")), expected_candidate_digest=str(arguments.get("expected_candidate_digest") or ""),
        acknowledge_write_loss=bool(arguments.get("acknowledge_write_loss")),
        **_mcp_mutation_context(arguments, "applications.develop"))


def _handle_lifecycle_plan(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"would_plan": True, "action": arguments.get("action"),
                "application_id": _application_id(arguments)}
    return _operation_result(_sdk().plan_lifecycle(_application_id(arguments), str(arguments.get("action") or ""),
        expected_revision=str(arguments.get("expected_revision") or ""), webspace_id=_webspace_id(arguments),
        candidate_id=arguments.get("candidate_id"), acknowledge_write_loss=bool(arguments.get("acknowledge_write_loss")),
        target_position_id=arguments.get("target_position_id"), release_digest=arguments.get("release_digest"),
        **_mcp_mutation_context(arguments, "applications.plan")))


def _lifecycle_apply(arguments: dict[str, Any], *, dry_run: bool, recover: bool) -> dict[str, Any]:
    if dry_run:
        return {"would_recover" if recover else "would_apply": True, "operation_id": arguments.get("operation_id")}
    return _operation_result(_sdk().apply_lifecycle_operation(str(arguments.get("operation_id") or ""),
        plan_digest=str(arguments.get("plan_digest") or ""), recover=recover,
        **_mcp_mutation_context(arguments, "applications.recover" if recover else "applications.apply")))


def _handle_lifecycle_apply(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return _lifecycle_apply(arguments, dry_run=dry_run, recover=False)


def _handle_lifecycle_publish(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"would_publish": True, "operation_id": arguments.get("operation_id")}
    return _operation_result(_sdk().apply_lifecycle_operation(str(arguments.get("operation_id") or ""),
        plan_digest=str(arguments.get("plan_digest") or ""), publish=True, recover=bool(arguments.get("recover")),
        **_mcp_mutation_context(arguments, "applications.publish")))


def _handle_lifecycle_finalize(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"would_publish": True, "application_id": _application_id(arguments)}
    return _operation_result(_sdk().finalize_local_beta(_application_id(arguments),
        candidate_id=str(arguments.get("candidate_id") or ""),
        release_digest=str(arguments.get("release_digest") or ""),
        expected_revision=str(arguments.get("expected_revision") or ""), webspace_id=_webspace_id(arguments),
        **_mcp_mutation_context(arguments, "applications.publish")))


def _handle_lifecycle_recover(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"would_recover": True, "operation_id": arguments.get("operation_id")}
    recovered = _read_application_registry(lambda: _sdk().recover_core_operation(
        str(arguments.get("operation_id") or ""),
        plan_digest=str(arguments.get("plan_digest") or ""),
        **_mcp_mutation_context(arguments, "applications.recover"),
    ))
    return _operation_result(recovered)


def _handle_cancel_operation(arguments: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"would_cancel": True, "operation_id": arguments.get("operation_id")}
    return _operation_result(_sdk().cancel_operation(str(arguments.get("operation_id") or ""),
        plan_digest=str(arguments.get("plan_digest") or ""),
        **_mcp_mutation_context(arguments, "applications.plan")))


def handlers() -> dict[str, Callable[..., dict[str, Any]]]:
    return {
        "applications.list": _handle_list,
        "applications.changes": _handle_registry_changes,
        "applications.show": _handle_show,
        "applications.observe_federated_release": _handle_observe_federated_release,
        NODE_AVAILABILITY_TOOL: _handle_observe_node_availability,
        "applications.observe_cbs": _handle_observe_cbs,
        "applications.observe_tool_interface": _handle_observe_tool_interface,
        "applications.list_cbs_requirements": _handle_list_cbs_requirements,
        "applications.list_cbs_requirement_contracts": _handle_list_cbs_requirement_contracts,
        DEVELOPMENT_CBS_TOOL: _handle_development_cbs,
        "applications.list_package_impact": _handle_list_package_impact,
        "applications.list_cbs_dependency_impact": _handle_list_cbs_dependency_impact,
        "applications.lifecycle.show": _handle_lifecycle_show,
        "applications.lifecycle.source": _handle_lifecycle_source,
        "applications.lifecycle.operations": _handle_lifecycle_operations,
        "applications.lifecycle.trials": _handle_lifecycle_trials,
        "applications.lifecycle.events": _handle_lifecycle_events,
        "applications.lifecycle.prepare": _handle_lifecycle_prepare,
        "applications.lifecycle.decide": _handle_lifecycle_decide,
        "applications.lifecycle.plan": _handle_lifecycle_plan,
        "applications.lifecycle.apply": _handle_lifecycle_apply,
        "applications.lifecycle.publish": _handle_lifecycle_publish,
        "applications.lifecycle.finalize": _handle_lifecycle_finalize,
        "applications.lifecycle.recover": _handle_lifecycle_recover,
        "applications.cancel_operation": _handle_cancel_operation,
        "applications.assess_updates": _handle_assess_updates,
        "applications.plan_updates": _handle_plan_updates,
        "applications.get_update_batch": _handle_get_update_batch,
        "applications.apply_updates": _handle_apply_updates,
        "applications.list_components": _handle_list_components,
        "applications.list_placements": _handle_list_placements,
        "applications.setup.show": _handle_setup_show,
        "applications.setup.configure": _handle_setup_configure,
        "applications.setup.credential": _handle_setup_credential,
        "applications.setup.provider": _handle_setup_provider,
        "applications.list_home_targets": _handle_list_home_targets,
        "applications.set_home_pin": _handle_set_home_pin,
        "applications.set_home_pins": _handle_set_home_pins,
        "applications.reorder_home": _handle_reorder_home,
        "applications.update_settings": _handle_update_settings,
        "applications.access.show": _handle_access_show,
        "applications.access.users": _handle_access_users,
        "applications.access.reviews": _handle_access_reviews,
        "applications.access.privacy": _handle_access_privacy,
        "applications.access.simulate": _handle_access_simulate,
        "applications.access.grant": _handle_access_grant,
        "applications.access.change": _handle_access_change,
        "applications.access.revoke": _handle_access_revoke,
        "applications.access.export": _handle_access_export,
        "applications.access.import": _handle_access_import,
        "applications.access.connected_account": _handle_access_connected_account,
        "applications.access.update_review": _handle_access_update_review,
        "applications.access.profile": _handle_access_profile,
        "applications.access.verify_release": _handle_access_verify_release,
        "applications.list_releases": _handle_releases,
        "applications.list_operations": _handle_operations,
        "applications.poll_operation_events": _handle_operation_events,
        "applications.get_operation": _handle_get_operation,
        "applications.list_trial_access": _handle_list_trial_access,
        "applications.get_prerelease_rollout": _handle_get_prerelease_rollout,
        "applications.list_development_reports": _handle_list_development_reports,
        "applications.development.publication_reports": _handle_publication_reports,
        "applications.get_development_report_status": _handle_development_report_status,
        "applications.list_development_report_intakes": _handle_development_report_intakes,
        "applications.list_development_report_appeals": _handle_development_report_appeals,
        "applications.list_publisher_development_report_appeals": _handle_publisher_development_report_appeals,
        "applications.get_development_report_triage": _handle_development_report_triage,
        "applications.submit_development_report": _handle_submit_development_report,
        "applications.sync_development_reports": _handle_sync_development_reports,
        "applications.triage_development_report": _handle_triage_development_report,
        "applications.accept_development_report": _handle_accept_development_report,
        "applications.review_development_reports": _handle_review_development_reports,
        "applications.set_development_report_status": _handle_set_development_report_status,
        "applications.submit_development_report_appeal": _handle_submit_development_report_appeal,
        "applications.resolve_development_report_appeal": _handle_resolve_development_report_appeal,
        "applications.verify_development_report_release": _handle_verify_development_report_release,
        "applications.request_development_report_resync": _handle_request_development_report_resync,
        "applications.plan": _handle_plan,
        "applications.apply": _handle_apply,
        "applications.explain_plan": _handle_explain,
        "applications.release_links.issue": _handle_issue_release_link,
        "applications.release_links.plan_install": _handle_plan_release_link_install,
        "applications.release_links.revoke": _handle_revoke_release_link,
        "applications.issue_trial_access": _handle_issue_trial_access,
        "applications.revoke_trial_access": _handle_revoke_trial_access,
        "applications.resolve_trial_link": _handle_resolve_trial_link,
        "applications.plan_trial_link_install": _handle_plan_trial_link_install,
        "applications.set_prerelease_rollout": _handle_set_prerelease_rollout,
        "applications.record_prerelease_health": _handle_record_prerelease_health,
        "applications.development.list_operations": _handle_development_list_operations,
        "applications.development.work_plan": _handle_work_plan,
        "applications.development.conversation_context": _handle_conversation_context,
        "applications.development.list_planning_applications": _handle_planning_applications,
        "applications.development.compare_editions": _handle_compare_editions,
        "applications.development.get_edition_facts": _handle_edition_facts,
        "applications.development.plan_source_alignment": _handle_plan_source_alignment,
        "applications.development.apply_source_alignment": _handle_apply_source_alignment,
        "applications.development.read_edition_source": _handle_read_edition_source,
        "applications.development.change_work_plan": _handle_change_work_plan,
        "applications.development.get_operation": _handle_development_get_operation,
        "applications.development.reconcile_operation": _handle_development_reconcile_operation,
        "applications.development.create": _handle_development_create,
        "applications.development.update_metadata": _handle_development_update_metadata,
        "applications.development.delete": _handle_development_delete,
        "applications.development.materialize": _handle_development_materialize,
        "applications.development.preview": _handle_development_preview,
        "applications.development.create_trial": _handle_development_create_trial,
        "applications.development.decide_trial": _handle_development_decide_trial,
        "applications.development.publish_link_trial": _handle_development_publish_link_trial,
        "applications.development.publish_prerelease": _handle_development_publish_prerelease,
        "applications.development.promote_stable": _handle_development_promote_stable,
        "applications.development.publish_to_registry": _handle_development_publish_to_registry,
        "applications.development.publish_stable_source": _handle_development_publish_stable_source,
    }


__all__ = ["contracts", "handlers"]
