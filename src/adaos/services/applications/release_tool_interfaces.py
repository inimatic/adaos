"""Prepared tool declarations from the verified Skill package in a release."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, TYPE_CHECKING

from adaos.domain.application import ApplicationReleaseExpectation
from adaos.domain.artifact_release import bounded_canonical_payload_digest, canonical_payload_digest
from adaos.ports.resource_registry import MAX_REGISTRY_RESOURCE_REF_LENGTH
from adaos.services.skill.runtime_slot_observation import MAX_RESOLVED_RUNTIME_MANIFEST_BYTES
from adaos.services.skill.tool_contract import prepare_authored_tool_policy

if TYPE_CHECKING:
    from adaos.services.artifact_pipeline.packages import VerifiedArtifactPackage


SKILL_PACKAGE_INTERFACE_SCHEMA = "adaos.application.skill_package_interface.v1"
RELEASE_TOOL_INTERFACE_KIND = "application-tool-interface"
RELEASE_TOOL_COMPONENT_PATTERN = r"^skill:[a-z0-9][a-z0-9_.-]*$"


@dataclass(frozen=True, slots=True)
class ReleaseToolInterfaceAddress:
    application_id: str
    release_digest: str
    component_ref: str
    tool_name: str

    def __post_init__(self) -> None:
        ApplicationReleaseExpectation(self.application_id, self.release_digest)
        if (not isinstance(self.component_ref, str) or not re.fullmatch(RELEASE_TOOL_COMPONENT_PATTERN, self.component_ref)
                or not isinstance(self.tool_name, str) or not self.tool_name.strip() or self.tool_name.strip() != self.tool_name
                or not self.tool_name.isprintable()
                or len(self.resource_ref) > MAX_REGISTRY_RESOURCE_REF_LENGTH):
            raise ValueError("invalid exact Application tool address")

    @property
    def resource_ref(self) -> str:
        return f"{RELEASE_TOOL_INTERFACE_KIND}:{self.application_id}:{self.release_digest}:{self.component_ref}:{self.tool_name}"

    @classmethod
    def from_resource_ref(cls, value: str) -> ReleaseToolInterfaceAddress:
        parts = value.split(":", 6)
        if len(parts) != 7 or parts[0] != RELEASE_TOOL_INTERFACE_KIND:
            raise ValueError("invalid exact Application tool address")
        return cls(parts[1], ":".join(parts[2:4]), ":".join(parts[4:6]), parts[6])


def prepare_skill_package_interface(verified: VerifiedArtifactPackage) -> dict[str, Any] | None:
    """Compile an immutable tool interface from the exact declared package."""
    package = verified.ref
    manifest = verified.skill_tool_manifest
    if package.kind != "skill" or manifest is None:
        return None
    try:
        declarations = manifest.get("tools", [])
        if not isinstance(declarations, list):
            return None
        bounded_canonical_payload_digest(
            {"tools": declarations, "permissions": manifest.get("permissions") or manifest.get("capabilities")},
            maximum_bytes=MAX_RESOLVED_RUNTIME_MANIFEST_BYTES,
        )
        tools: dict[str, dict[str, Any]] = {}
        for declaration in declarations:
            if not isinstance(declaration, Mapping):
                return None
            name = declaration.get("name")
            if not isinstance(name, str) or not name or name in tools:
                return None
            policy = prepare_authored_tool_policy(manifest, declaration)
            if policy is None:
                return None
            tools[name] = {
                "input_schema": declaration.get("input_schema"),
                "output_schema": declaration.get("output_schema"),
                "policy": policy.to_dict(),
            }
        default = manifest.get("default_tool")
        if not default and len(tools) == 1:
            default = next(iter(tools))
        payload = {
            "schema": SKILL_PACKAGE_INTERFACE_SCHEMA,
            "component_ref": package.key,
            "package_digest": package.digest,
            "package_version": package.version,
            "package_manifest_digest": package.manifest_digest,
            "default_tool": default if isinstance(default, str) else None,
            "tools": tools,
        }
        digest, _ = bounded_canonical_payload_digest(payload, maximum_bytes=MAX_RESOLVED_RUNTIME_MANIFEST_BYTES)
        logical_operations = {}
        if verified.cbs_provider_contracts and len(verified.binding_deliveries) == 1:
            capability, binding = verified.cbs_provider_contracts
            definition = binding.to_dict()
            if definition["entry_protocol"] == "adaos.skill.tools.v1":
                provenance = {
                    "capability_ref": capability.capability_ref,
                    "capability_version": capability.version,
                    "capability_contract_digest": capability.digest,
                    "binding_definition_ref": binding.binding_definition_ref,
                    "binding_definition_version": definition["version"],
                    "binding_definition_digest": binding.digest,
                    "binding_delivery_digest": verified.binding_deliveries[0].digest,
                }
                logical_operations = {
                    tool_name: {"operation_id": operation_id, **provenance}
                    for operation_id, tool_name in verified.cbs_operation_bindings
                }
        return {**payload, "interface_digest": digest, "logical_operations": logical_operations}
    except (TypeError, ValueError, UnicodeError, OverflowError, RecursionError):
        return None


def tool_interface_digest(package_interface_digest: str, tool_name: str, tool: Mapping[str, Any]) -> str:
    return canonical_payload_digest([package_interface_digest, tool_name, tool])


def read_tool_interface(encoded: str, package_interface_digest: str, tool_name: str, expected_digest: str) -> dict[str, Any] | None:
    """Verify one prepared declaration against its immutable package interface."""
    try:
        value = json.loads(encoded)
        if (isinstance(value, dict) and set(value) == {"input_schema", "output_schema", "policy"}
                and isinstance(value["policy"], dict)
                and tool_interface_digest(package_interface_digest, tool_name, value) == expected_digest):
            return value
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return None
    return None


def read_logical_tool_operation(encoded: str, tool_digest: str) -> dict[str, str] | None:
    """Verify the optional operation declaration against the prepared tool."""
    try:
        witness = json.loads(encoded)
        operation = witness["operation"]
        if (isinstance(operation, dict) and operation
                and all(isinstance(value, str) and value for value in operation.values())
                and canonical_payload_digest([tool_digest, operation]) == witness["digest"]):
            return operation
    except (TypeError, ValueError, UnicodeError, KeyError, RecursionError):
        pass
    return None
