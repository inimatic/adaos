"""Public product-level Application lifecycle facade.

The facade exposes typed records and reviewed operations only. It never accepts
filesystem paths, process commands, Git credentials, or raw registry writes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
import sqlite3
from typing import Annotated, Any, Iterable, Literal, NotRequired, Required, TypedDict
import uuid

from adaos.domain.application import ApplicationReleaseExpectation, RuntimeSelection, utc_now
from adaos.domain.application_access import PLATFORM_ROLE_PRESETS
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.ports.resource_registry import (
    DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS,
    DEFAULT_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_CURSOR_LENGTH,
    MAX_REGISTRY_EVENT_REF_LENGTH,
    MAX_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_RESOURCE_REF_LENGTH,
)
from adaos.sdk._registry_read import (
    DEFAULT_REGISTRY_READ as _DEFAULT_REGISTRY_READ,
    RegistryCutInput,
    RegistryReadError as ApplicationRegistryReadError,
    RegistryReadInput,
    call_skill_registry_tool,
    registry_cut_payload as _registry_cut_payload,
    registry_read_payload as _registry_read_payload,
)
from adaos.sdk.core._ctx import require_ctx
from adaos.sdk.core.contracts import public_contract
from adaos.sdk.core.errors import SdkRuntimeNotInitialized
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications import (
    ApplicationAccessManagementService,
    ApplicationAccessService,
    ApplicationDevelopmentCoordinator,
    ApplicationRolloutService,
    ApplicationSetupStateStore,
    DevelopmentReportTriageService,
    TrialAccessService,
    get_application_service,
    get_development_report_service,
    project_setup_state,
)
from adaos.services.applications.configuration import ApplicationConfigurationStore
from adaos.services.applications.cbs_contract_addresses import CBSContractAddress
from adaos.services.applications.conditions import application_condition_projection, enrich_application_conditions
from adaos.services.applications.federated_components import PUBLIC_COMPONENT_REF_PATTERN
from adaos.services.applications.node_availability import (
    NODE_AVAILABILITY_CAPABILITY, NODE_AVAILABILITY_TOOL, NodeAvailabilityAddress, node_availability_fact_schema,
)
from adaos.services.applications.read_observation import observe_read, read_phase
from adaos.services.applications.registry_cbs_dependencies import CBS_ASSESSMENT_REF_PATTERN, CBSDependencyKind
from adaos.services.applications.registry_federation import FEDERATED_RELEASE_STATUSES, FederatedReleaseAddress
from adaos.services.applications.registry_read import (
    DEVELOPMENT_CBS_CAPABILITY, DEVELOPMENT_CBS_TOOL, PACKAGE_IMPACT_COMPONENT_PATTERN,
    application_registry_read_profile, cbs_dependency_impact_read_profile, cbs_requirement_contracts_read_profile,
    cbs_requirements_read_profile,
    cbs_summary_read_profile, development_cbs_read_profile, federated_release_read_profile, node_availability_read_profile,
    package_impact_read_profile, release_tool_interface_read_profile,
)
from adaos.services.applications.presentation import catalog_icon as _catalog_icon
from adaos.services.applications.release_interface import release_home_presentation
from adaos.services.applications.release_tool_interfaces import (
    RELEASE_TOOL_COMPONENT_PATTERN, ReleaseToolInterfaceAddress,
)
from adaos.services.applications.runtime_credentials import (
    ApplicationRuntimeCredentials,
)
from adaos.services.applications.source_projection import (
    StableSourceProjectionError,
    StableSourceProjectionService,
    has_installable_distribution,
)
from adaos.services.applications.update_batches import (
    ApplicationUpdateBatchStore,
    update_batch_id,
)
from adaos.services.io_web.desktop import (
    WebDesktopInstalled,
    WebDesktopService,
    WebDesktopSnapshot,
)
from adaos.services.policy.skill_capabilities import require_skill_capability
from adaos.services.project_deployment import (
    ProjectDeploymentStore,
    ProjectDeploymentStoreError,
)
from adaos.services.providers.configuration import ProviderConfigurationService
from adaos.services.workspaces import index as workspace_index


class ApplicationCatalogEntryMetadata(TypedDict):
    resource_ref: Annotated[str, {"minLength": 1, "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH}]
    resource_revision: Annotated[int, {"minimum": 1}]
    consistency: Literal["current"]
    read_mode: Literal["current", "at_least", "exact"]
    cut: RegistryCutInput


class ApplicationCatalogPageMetadata(TypedDict):
    offset: Annotated[int, {"minimum": 0, "maximum": 2**63 - 102}]
    limit: Annotated[int, {"minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}]
    returned: Annotated[int, {"minimum": 0, "maximum": MAX_REGISTRY_PAGE_ITEMS}]
    has_more: bool
    consistency: Literal["current"]
    read_mode: Literal["current", "at_least", "exact"]
    next_cursor: Annotated[str, {"maxLength": MAX_REGISTRY_CURSOR_LENGTH}] | None
    cut: RegistryCutInput


class ApplicationCatalogPageResult(TypedDict):
    applications: Annotated[list[dict[str, Any]], {"maxItems": MAX_REGISTRY_PAGE_ITEMS}]
    page: ApplicationCatalogPageMetadata


class ApplicationCatalogEntryResult(TypedDict):
    application: dict[str, Any]
    registry: ApplicationCatalogEntryMetadata


class ApplicationCatalogChange(TypedDict):
    event_ref: Annotated[str, {"minLength": 1, "maxLength": MAX_REGISTRY_EVENT_REF_LENGTH}]
    resource_ref: Annotated[str, {"minLength": 1, "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH}]
    kind: Literal["upsert", "remove"]
    revision: Annotated[int, {"minimum": 1}]


class ApplicationCatalogChangesResult(TypedDict):
    after: RegistryCutInput
    next_cut: RegistryCutInput
    changes: Annotated[list[ApplicationCatalogChange], {"maxItems": MAX_REGISTRY_CHANGE_BATCH_ITEMS}]
    has_more: bool


class ApplicationCatalogPageEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: ApplicationCatalogPageResult
    error: ApplicationRegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


class ApplicationCatalogEntryEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: ApplicationCatalogEntryResult
    error: ApplicationRegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


class FederatedApplicationChannelPointer(TypedDict):
    channel: Literal["stable", "prerelease"]
    pointer_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
    published_at: Annotated[str, {"format": "date-time"}]


class FederatedDeclarationIds(TypedDict):
    ids: Annotated[list[Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}]],
                   {"maxItems": MAX_REGISTRY_PAGE_ITEMS, "uniqueItems": True}]
    count: Annotated[int, {"minimum": 0}]


class FederatedPublicPrivacyLabels(TypedDict):
    collected: bool
    linked_to_user: bool
    sent_off_device: bool
    tracking: bool


class FederatedPermissionProfileSummary(TypedDict):
    profile_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
    role_set_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
    required_permissions: FederatedDeclarationIds
    optional_permissions: FederatedDeclarationIds
    application_roles: FederatedDeclarationIds
    sensitive_role_count: Annotated[int, {"minimum": 0}]
    privacy_labels: FederatedPublicPrivacyLabels


class FederatedApplicationRoleImpact(TypedDict):
    role_id: Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}]
    assignable_to: Annotated[list[Annotated[str, {"enum": sorted(PLATFORM_ROLE_PRESETS)}]],
                             {"maxItems": len(PLATFORM_ROLE_PRESETS), "uniqueItems": True}]
    sensitive: bool
    grant_count: Annotated[int, {"minimum": 1}]
    required_permission_count: Annotated[int, {"minimum": 0}]
    optional_permission_count: Annotated[int, {"minimum": 0}]


class FederatedRoleImpactSummary(TypedDict):
    role_set_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
    items: Annotated[list[FederatedApplicationRoleImpact], {"maxItems": MAX_REGISTRY_PAGE_ITEMS, "uniqueItems": True}]
    count: Annotated[int, {"minimum": 0}]


class FederatedApplicationComponent(TypedDict):
    component_ref: Annotated[str, {"pattern": PUBLIC_COMPONENT_REF_PATTERN}]
    package_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
    exposure: Literal["application"]
    lifecycle: Literal["bound", "shared"]


class FederatedApplicationComponentSummary(TypedDict):
    items: Annotated[list[FederatedApplicationComponent], {"maxItems": MAX_REGISTRY_PAGE_ITEMS, "uniqueItems": True}]
    count: Annotated[int, {"minimum": 0}]


class FederatedApplicationRelease(TypedDict):
    application_id: str
    release_digest: str
    publisher_ref: str
    version: str
    declared_channels: Annotated[list[str], {"maxItems": 16}]
    channel_pointers: NotRequired[Annotated[list[FederatedApplicationChannelPointer], {"minItems": 1, "maxItems": 2}]]
    permission_profile_summary: NotRequired[FederatedPermissionProfileSummary]
    role_impact_summary: NotRequired[FederatedRoleImpactSummary]
    component_summary: NotRequired[FederatedApplicationComponentSummary]
    status: Annotated[str, {"enum": list(FEDERATED_RELEASE_STATUSES)}]


class FederatedApplicationReleaseObservation(TypedDict):
    state: Literal["current"]
    authority_ref: str
    origin_ref: str
    observed_at: str
    expires_at: str
    bundle_digest: str
    release: FederatedApplicationRelease


class ApplicationRegistryDigestMetadata(TypedDict):
    resource_ref: Annotated[str, {"minLength": 1, "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH}]
    resource_revision: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
    consistency: Literal["current"]
    read_mode: Literal["current", "exact"]
    cut: RegistryCutInput


class FederatedApplicationReleaseResult(TypedDict):
    observation: FederatedApplicationReleaseObservation
    registry: ApplicationRegistryDigestMetadata


class FederatedApplicationReleaseEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: FederatedApplicationReleaseResult
    error: ApplicationRegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


class NodeApplicationAvailabilityResult(TypedDict):
    observation: Annotated[dict[str, Any], node_availability_fact_schema()]
    registry: ApplicationRegistryDigestMetadata


class NodeApplicationAvailabilityEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: NodeApplicationAvailabilityResult
    error: ApplicationRegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


def _cbs_summary_schema() -> dict[str, Any]:
    from adaos.services.applications.cbs_browser import cbs_browser_summary_schema

    return cbs_browser_summary_schema()


def _cbs_requirement_schema() -> dict[str, Any]:
    from adaos.services.applications.cbs_browser import cbs_requirement_schema

    return cbs_requirement_schema()


def _cbs_requirement_contract_schema() -> dict[str, Any]:
    from adaos.services.applications.cbs_browser import cbs_requirement_contract_schema

    return cbs_requirement_contract_schema()


class ApplicationCBSReadResult(TypedDict):
    application_id: Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}]
    summary: Annotated[dict[str, Any], _cbs_summary_schema()]
    registry: ApplicationRegistryDigestMetadata


class ApplicationCBSReadEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: ApplicationCBSReadResult
    error: ApplicationRegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


_ToolInterfaceDigest = Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
_ToolInterfaceComponent = Annotated[str, {"pattern": RELEASE_TOOL_COMPONENT_PATTERN, "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH}]
_ToolInterfaceName = Annotated[str, {"minLength": 1, "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH}]


class ApplicationToolLogicalOperation(TypedDict):
    operation_id: str
    capability_ref: str
    capability_version: str
    capability_contract_digest: _ToolInterfaceDigest
    binding_definition_ref: str
    binding_definition_version: str
    binding_definition_digest: _ToolInterfaceDigest
    binding_delivery_digest: _ToolInterfaceDigest


class ApplicationToolInterfaceObservation(TypedDict):
    application_id: Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}]
    release_digest: _ToolInterfaceDigest
    component_ref: _ToolInterfaceComponent
    tool_name: _ToolInterfaceName
    package_digest: _ToolInterfaceDigest
    package_manifest_digest: _ToolInterfaceDigest
    package_interface_digest: _ToolInterfaceDigest
    tool_interface_digest: _ToolInterfaceDigest
    input_schema_digest: _ToolInterfaceDigest
    output_schema_digest: _ToolInterfaceDigest
    policy_digest: _ToolInterfaceDigest
    read_only: bool
    permission_count: Annotated[int, {"minimum": 0}]
    logical_operation: NotRequired[ApplicationToolLogicalOperation]


class ApplicationToolInterfaceResult(TypedDict):
    observation: ApplicationToolInterfaceObservation
    registry: ApplicationRegistryDigestMetadata


class ApplicationToolInterfaceEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: ApplicationToolInterfaceResult
    error: ApplicationRegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


class ApplicationCBSRequirementDeclaration(TypedDict):
    requirement_ref: str
    contract_range: str


class ApplicationCBSSelectedCapabilityContract(TypedDict):
    capability_ref: str
    version: str
    digest: str


class ApplicationCBSRequirementProvenance(TypedDict):
    resolution_digest: str | None
    plan_digest: str | None
    binding_definition_digest: str | None
    binding_instance_digest: str | None
    delivery_digest: str | None
    package_digest: str | None


class ApplicationCBSRequirement(TypedDict):
    requirement_digest: str
    capability_ref: str | None
    status: Literal["admitted", "candidate", "rejected", "unresolved"]
    basis: Literal["workspace_lock", "release_admission", "requirements_only"]
    reasons: list[str]
    provenance: ApplicationCBSRequirementProvenance
    declaration: NotRequired[ApplicationCBSRequirementDeclaration]
    selected_capability_contract: NotRequired[ApplicationCBSSelectedCapabilityContract]


class ApplicationCBSRequirementPageResult(TypedDict):
    release_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
    requirements: Annotated[
        list[Annotated[ApplicationCBSRequirement, _cbs_requirement_schema()]], {"maxItems": MAX_REGISTRY_PAGE_ITEMS},
    ]
    page: ApplicationCatalogPageMetadata


class ApplicationCBSRequirementPageEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: ApplicationCBSRequirementPageResult
    error: ApplicationRegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


class ApplicationCBSRequirementContract(CBSContractAddress):
    resolution_digest: str
    basis: Literal["workspace_lock", "release_admission"]


class ApplicationCBSRequirementContractPageResult(TypedDict):
    application_id: Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}]
    release_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
    requirement_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
    contracts: Annotated[
        list[Annotated[ApplicationCBSRequirementContract, _cbs_requirement_contract_schema()]],
        {"maxItems": MAX_REGISTRY_PAGE_ITEMS},
    ]
    page: ApplicationCatalogPageMetadata


class ApplicationCBSRequirementContractPageEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: ApplicationCBSRequirementContractPageResult
    error: ApplicationRegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


class DevelopmentCBSRequirement(TypedDict):
    project_id: str
    source_digest: str
    compilation_digest: str
    requirement_ref: str
    requirement_digest: str
    capability_ref: str
    contract_range: str


class DevelopmentCBSPageResult(TypedDict):
    project_id: NotRequired[str]
    source_digest: NotRequired[str]
    capability_ref: NotRequired[str]
    requirements: Annotated[list[DevelopmentCBSRequirement], {"maxItems": MAX_REGISTRY_PAGE_ITEMS}]
    page: ApplicationCatalogPageMetadata


class DevelopmentCBSPageEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: DevelopmentCBSPageResult
    error: ApplicationRegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


class ApplicationInstalledImpactRow(TypedDict):
    application_id: Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}]
    release_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
    installation_revision: Annotated[int, {"minimum": 1}]


class ApplicationPackageImpactRow(ApplicationInstalledImpactRow):
    relation: Literal["component", "dependency"]


class ApplicationPackageImpactResult(TypedDict):
    component_ref: Annotated[str, {"pattern": PACKAGE_IMPACT_COMPONENT_PATTERN, "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH}]
    package_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
    applications: Annotated[list[ApplicationPackageImpactRow], {"maxItems": MAX_REGISTRY_PAGE_ITEMS}]
    page: ApplicationCatalogPageMetadata


class ApplicationPackageImpactEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: ApplicationPackageImpactResult
    error: ApplicationRegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


CBSAssessmentRef = Annotated[str, {"pattern": CBS_ASSESSMENT_REF_PATTERN, "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH}]


class ApplicationCBSDependencyImpactRow(ApplicationInstalledImpactRow):
    admission_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]


class ApplicationCBSDependencyImpactResult(TypedDict):
    dependency_kind: CBSDependencyKind
    dependency_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
    assessment_ref: NotRequired[CBSAssessmentRef]
    applications: Annotated[list[ApplicationCBSDependencyImpactRow], {"maxItems": MAX_REGISTRY_PAGE_ITEMS}]
    page: ApplicationCatalogPageMetadata


class ApplicationCBSDependencyImpactEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: ApplicationCBSDependencyImpactResult
    error: ApplicationRegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


class ApplicationCatalogChangesEnvelope(TypedDict, total=False):
    ok: Required[bool]
    request_id: str
    trace_id: str
    tool_id: str
    surface: Literal["operations"]
    status: str
    dry_run: bool
    result: ApplicationCatalogChangesResult
    error: ApplicationRegistryReadError
    audit_event_id: str
    meta: dict[str, Any]


def _state_dir() -> Path:
    """Return the platform authority state, not an isolated Trial data store."""

    ctx = require_ctx("sdk.applications")
    raw = getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir()
    return Path(raw).expanduser().resolve()


def _service():
    return get_application_service(_state_dir())


def _access_management() -> ApplicationAccessManagementService:
    return ApplicationAccessManagementService(_service())


def _local_subnet_ref() -> str:
    config = require_ctx("sdk.applications").config
    if config is None:
        raise SdkRuntimeNotInitialized("sdk.applications", "AgentContext.config is not configured")
    subnet_id = str(
        config.subnet_id_value
        if hasattr(config, "subnet_id_value")
        else config.subnet_id
    ).strip()
    return subnet_id if subnet_id.startswith("subnet:") else f"subnet:{subnet_id}"


def _admit_active_skill_capability(required_capability: str) -> None:
    ctx = require_ctx("sdk.applications")
    current = ctx.skill_ctx.get()
    if str(getattr(current, "name", "") or "").strip():
        require_skill_capability(ctx, required_capability)


def _mutation_identity(
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    *,
    required_capability: str,
) -> tuple[str, str, str, str]:
    actor = str(actor_ref or "").strip()
    subnet = str(subnet_ref or "").strip()
    key = str(idempotency_key or "").strip()
    granted = str(capability or "").strip()
    if not actor:
        raise ValueError("actor_ref is required")
    if not subnet.startswith("subnet:"):
        raise ValueError("subnet_ref must use subnet:<id>")
    if not key:
        raise ValueError("idempotency_key is required")
    if granted != required_capability:
        raise ValueError(f"{required_capability} capability is required")
    if subnet.lower() != _local_subnet_ref().lower():
        raise ValueError("Application mutation subnet does not match local identity")
    _admit_active_skill_capability(required_capability)
    return actor, subnet, granted, key


def _report_identity(
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    *,
    required_capability: str,
) -> tuple[str, str, str, str]:
    identity = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability=required_capability,
    )
    if identity[1] != _local_subnet_ref():
        raise ValueError("Development Report subnet does not match local identity")
    return identity


def _release_read_model(value: Mapping[str, Any]) -> dict[str, Any]:
    raw = dict(value)
    project = raw.get("project_release")
    project = dict(project) if isinstance(project, Mapping) else {}
    components = []
    for item in project.get("components") or ():
        if not isinstance(item, Mapping):
            continue
        components.append(
            {
                key: deepcopy(item[key])
                for key in (
                    "kind",
                    "artifact_id",
                    "version",
                    "digest",
                    "manifest_digest",
                    "builder_id",
                    "build_policy_digest",
                    "schema_locks",
                    "conversational_lock",
                    "workflow_lock",
                    "workflow_validation_lock",
                    "workflow_adapter_locks",
                    "workflow_binding_digest",
                    "workflow_role_policy_digest",
                )
                if key in item
            }
        )
    dependencies = []
    for item in project.get("resolved_dependencies") or ():
        if not isinstance(item, Mapping):
            continue
        dependencies.append(
            {
                key: deepcopy(item[key])
                for key in (
                    "kind",
                    "artifact_id",
                    "version",
                    "package_digest",
                    "version_spec",
                    "optional",
                )
                if key in item
            }
        )
    composition = project.get("composition_lock")
    composition = dict(composition) if isinstance(composition, Mapping) else {}
    safe_composition = {
        key: deepcopy(composition[key])
        for key in (
            "schema",
            "project_definition_digest",
            "profiles",
            "members",
            "project_dependencies",
        )
        if key in composition
    }
    safe_composition["entrypoint_ids"] = [
        str(item.get("id") or "")
        for item in composition.get("entrypoints") or ()
        if isinstance(item, Mapping) and str(item.get("id") or "").strip()
    ]
    safe_project = {
        key: deepcopy(project[key])
        for key in (
            "schema",
            "project_id",
            "version",
            "permissions",
            "schema_locks",
            "migration_locks",
            "validation_evidence_refs",
            "release_digest",
            "catalog",
        )
        if key in project
    }
    safe_project.update(
        {
            "components": components,
            "resolved_dependencies": dependencies,
            "composition_lock": safe_composition or None,
            "migration": {
                "required": bool(project.get("migrations")),
                "count": len(project.get("migrations") or ()),
            },
            "validation_evidence_count": len(project.get("validation_evidence") or ()),
            "private_source": "redacted",
        }
    )
    return (
        {
            key: deepcopy(raw[key])
            for key in (
                "schema",
                "application_id",
                "publisher_ref",
                "legacy_project_id",
                "version",
                "release_digest",
                "accepted_candidate_id",
                "provenance_refs",
                "addresses_report_ids",
                "lifecycle",
                "published_at",
                "created_at",
                "channels",
                "release_notes",
                "notes_status",
            )
            if key in raw
        }
        | {
            "project_release": safe_project,
            "release_notes": raw.get("release_notes") or None,
            "notes_status": "available" if raw.get("release_notes") else "missing",
            "acceptance_evidence_count": len(raw.get("acceptance_evidence") or ()),
        }
        | (
            {
                "setup_contract": deepcopy(raw.get("setup_contract")),
                "setup_contract_digest": raw.get("setup_contract_digest"),
            }
            if raw.get("setup_contract") is not None
            else {}
        )
    )


def _workspace_project_components(project: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Project legacy ownership into the release component read model."""

    raw = project.get("components")
    groups = raw if isinstance(raw, Mapping) else {}
    components: list[dict[str, Any]] = []
    for ownership, group in (
        ("owned", groups.get("owned") or ()),
        ("dependency", groups.get("dependencies") or groups.get("required") or ()),
    ):
        for item in group:
            if not isinstance(item, Mapping):
                continue
            component_ref = str(item.get("ref") or "").strip()
            kind, separator, artifact_id = component_ref.partition(":")
            if not separator:
                kind = str(item.get("kind") or "component").strip()
                artifact_id = str(
                    item.get("artifact_id") or item.get("id") or component_ref
                ).strip()
                component_ref = f"{kind}:{artifact_id}" if artifact_id else kind
            components.append(
                {
                    "kind": kind,
                    "artifact_id": artifact_id,
                    "component_ref": component_ref,
                    "ownership": ownership,
                    **{
                        key: deepcopy(item[key])
                        for key in ("version", "digest", "optional", "role")
                        if key in item
                    },
                }
            )
    return components


def _home_release_read_model(value: Mapping[str, Any]) -> dict[str, Any]:
    model = _release_read_model(value)
    presentation = value.get("home_presentation")
    if isinstance(presentation, Mapping):
        model["home_presentation"] = deepcopy(presentation)
    elif isinstance(project := value.get("project_release"), Mapping):
        model["home_presentation"] = release_home_presentation(project)
    return model


def _application_read_model(value: Mapping[str, Any], *, publishers=None, observe_home: bool = False) -> dict[str, Any]:
    model = deepcopy(dict(value))
    application = model.get("application")
    if isinstance(application, dict):
        application.setdefault("aggregate_backed", True)
        try:
            from adaos.services.publisher_directory import PublisherDirectory
            directory = publishers if publishers is not None else PublisherDirectory(require_ctx('sdk.applications'))
            application['publisher'] = directory.resolve(
                application.get('publisher_ref', ''), application.get('publisher'))
        except SdkRuntimeNotInitialized:
            pass
    for field in (
        "installed_release",
        "local_beta_release",
        "active_release",
        "marketplace_release",
        "prerelease_release",
    ):
        if isinstance(model.get(field), Mapping):
            include_home = observe_home and field in {
                "installed_release", "local_beta_release", "active_release",
            }
            model[field] = (_home_release_read_model if include_home else _release_read_model)(model[field])
    local_beta_releases = model.get("local_beta_releases")
    if isinstance(local_beta_releases, list):
        read_release = _home_release_read_model if observe_home else _release_read_model
        model["local_beta_releases"] = [
            read_release(item)
            for item in local_beta_releases
            if isinstance(item, Mapping)
        ]
    effective = model.get("effective_release")
    if isinstance(effective, dict) and isinstance(effective.get("release"), Mapping):
        effective["release"] = _release_read_model(effective["release"])
    return model


def _installation_summary(
    model: Mapping[str, Any], *, webspace_id: str | None
) -> dict[str, Any]:
    """Project persisted installations and active Trial runtimes uniformly."""

    installation = (
        dict(model.get("installation") or {})
        if isinstance(model.get("installation"), Mapping)
        else {}
    )
    subscription = (
        dict(model.get("subscription") or {})
        if isinstance(model.get("subscription"), Mapping)
        else {}
    )
    installed_release = (
        dict(model.get("installed_release") or {})
        if isinstance(model.get("installed_release"), Mapping)
        else {}
    )
    selections = [
        dict(item)
        for item in model.get("runtime_selections") or ()
        if isinstance(item, Mapping)
    ]
    webspace = str(webspace_id or "").strip()
    placement_here = next((item for item in selections
                           if webspace and str(item.get("webspace_id") or "") == webspace), None)
    explicit_edition = "selected_edition" in model and "management_runtime_selection" not in model
    active_runtime = (dict(model.get("selected_edition") or {}) if explicit_edition
                      else placement_here or (selections[0] if selections else {}))
    local_trial = str(active_runtime.get("source") or "") == "local_trial"
    active_release = _active_release_for_webspace(
        model, webspace_id=webspace_id, active_runtime=active_runtime
    )
    installed = bool(model.get("installed"))
    if local_trial:
        status = "beta_active"
        source = "local_trial"
    elif installation:
        status = str(installation.get("status") or "active")
        source = "installation"
    else:
        status = "not_installed"
        source = None
    result = {
        "schema": "adaos.application.installation_summary.v1",
        "installed": installed,
        "status": status,
        "source": source,
        "version": active_release.get("version"),
        "release_digest": (
            active_runtime.get("release_digest")
            if local_trial or (explicit_edition and active_runtime)
            else installation.get("installed_release_digest")
            or installed_release.get("release_digest")
        ),
        "updated_at": (
            active_runtime.get("updated_at")
            if local_trial
            else installation.get("updated_at")
        ),
        "webspace_id": (placement_here.get("webspace_id") if placement_here else None) if explicit_edition
                       else active_runtime.get("webspace_id") if active_runtime else None,
        "runtime_root_ref": (
            active_runtime.get("runtime_root_ref") if active_runtime else None
        ),
        "update_track": subscription.get("update_track"),
        "update_policy": subscription.get("update_policy"),
        "auto_update_enabled": bool(model.get("auto_update_enabled")),
        "local_beta_active": bool(model.get("local_beta_active")),
    }
    if explicit_edition:
        result.update(edition_revision=model.get("edition_revision"),
                      placements_revision=model.get("placements_revision"), placed_here=placement_here is not None)
    return result


def _active_release_for_webspace(
    model: Mapping[str, Any],
    *,
    webspace_id: str | None,
    active_runtime: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve release metadata for the runtime selected in one Webspace."""

    selections = [
        dict(item)
        for item in model.get("runtime_selections") or ()
        if isinstance(item, Mapping)
    ]
    webspace = str(webspace_id or "").strip()
    if active_runtime is not None:
        selected = dict(active_runtime)
    elif "management_runtime_selection" in model:
        # Setup/placement detail deliberately observes the actual host.
        # Its separately exposed global edition is not a scoped grant.
        selected = dict(model.get("management_runtime_selection") or {})
    elif "selected_edition" in model:
        selected = dict(model.get("selected_edition") or {})
    else:
        selected = next(
            (
                item
                for item in selections
                if webspace and str(item.get("webspace_id") or "") == webspace
            ),
            selections[0] if selections else {},
        )
    selected_digest = str(selected.get("release_digest") or "").strip()
    if str(selected.get("source") or "") == "local_trial" and selected_digest:
        for release in model.get("local_beta_releases") or ():
            if (
                isinstance(release, Mapping)
                and str(release.get("release_digest") or "").strip() == selected_digest
            ):
                return dict(release)
    for field in ("active_release", "installed_release"):
        release = model.get(field)
        if isinstance(release, Mapping):
            if (selected_digest and ("selected_edition" in model or "management_runtime_selection" in model)
                    and release.get("release_digest") != selected_digest):
                continue
            return dict(release)
    return {}


def _application_home_aliases(model: Mapping[str, Any]) -> tuple[str, ...]:
    release = model.get("active_release") or {}
    presentation = release.get("home_presentation") or {}
    if presentation.get("status") in {"exact", "invalid"}:
        return tuple(presentation.get("aliases") or ())
    application = (
        dict(model.get("application") or {})
        if isinstance(model.get("application"), Mapping)
        else {}
    )
    aliases: list[str] = []
    for entrypoint in application.get("entrypoints") or ():
        if not isinstance(entrypoint, Mapping):
            continue
        presentation_ref = str(entrypoint.get("presentation_ref") or "").strip()
        if presentation_ref:
            aliases.append(presentation_ref)
    application_id = str(application.get("application_id") or "").strip()
    legacy_project_id = str(application.get("legacy_project_id") or "").strip()
    if application_id:
        aliases.append(application_id)
        aliases.append(f"scenario:{application_id}")
    if legacy_project_id:
        aliases.append(legacy_project_id)
        aliases.append(f"scenario:{legacy_project_id}")
    return tuple(dict.fromkeys(item for item in aliases if item))


@lru_cache(maxsize=128)
def _webui_apps_at_revision(
    path_value: str,
    modified_ns: int,
    size: int,
) -> tuple[dict[str, Any], ...]:
    """Read launcher declarations from one immutable/runtime WebUI revision."""

    del modified_ns, size
    try:
        payload = json.loads(Path(path_value).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return ()
    if not isinstance(payload, Mapping):
        return ()
    return tuple(
        dict(item)
        for item in payload.get("apps") or ()
        if isinstance(item, Mapping)
    )


def _application_launcher(
    model: Mapping[str, Any], presentation_ref: str
) -> dict[str, Any] | None:
    """Resolve a logical Application presentation against its active skill UI."""

    token = str(presentation_ref or "").strip()
    if not token or ":" in token:
        return None
    effective = (
        dict(model.get("effective_release") or {})
        if isinstance(model.get("effective_release"), Mapping)
        else {}
    )
    release = (
        dict(effective.get("release") or {})
        if isinstance(effective.get("release"), Mapping)
        else _active_release_for_webspace(model, webspace_id=None)
    )
    project_release = (
        dict(release.get("project_release") or {})
        if isinstance(release.get("project_release"), Mapping)
        else {}
    )
    skill_ids = [
        str(item.get("artifact_id") or "").strip()
        for item in project_release.get("components") or ()
        if isinstance(item, Mapping)
        and str(item.get("kind") or "").strip() == "skill"
        and str(item.get("artifact_id") or "").strip()
    ]
    if not skill_ids:
        return None
    ctx = require_ctx("sdk.applications")
    for skill_id in skill_ids:
        candidates: list[Path] = []
        try:
            from adaos.services.scenario.webspace_components.skill_catalog import (
                WebspaceSkillCatalogService,
            )

            runtime_source = WebspaceSkillCatalogService._active_runtime_source(
                ctx.paths, skill_id
            )
            if runtime_source is not None:
                candidates.append(Path(runtime_source["skill_dir"]) / "webui.json")
        except (OSError, RuntimeError, ValueError):
            pass
        candidates.append(Path(ctx.paths.skills_dir()) / skill_id / "webui.json")
        repo_root_value = getattr(ctx.paths, "repo_root", None)
        try:
            repo_root = (
                repo_root_value() if callable(repo_root_value) else repo_root_value
            )
        except (OSError, RuntimeError, ValueError):
            repo_root = None
        if repo_root:
            candidates.append(
                Path(repo_root)
                / ".adaos"
                / "workspace"
                / "skills"
                / skill_id
                / "webui.json"
            )
        seen: set[str] = set()
        for path in candidates:
            try:
                resolved = path.expanduser().resolve()
                key = str(resolved)
                if key in seen:
                    continue
                seen.add(key)
                stat = resolved.stat()
            except OSError:
                continue
            for item in _webui_apps_at_revision(key, stat.st_mtime_ns, stat.st_size):
                if str(item.get("id") or "").strip() == token:
                    return item
    return None


_HOME_SNAPSHOT_UNSET = object()


def _durable_home_snapshot(webspace_id: str) -> WebDesktopSnapshot:
    """Read only the durable Home fields needed by Application projections.

    Catalog rows and detail records need installed/pinned identity, not the
    complete live YDoc materialization. Reading the full desktop snapshot here
    made Applications contend with first sync and deserialize an unrelated
    document solely to obtain these two lists.
    """

    desktop = WebDesktopService()
    observe = getattr(desktop, "observe_application_home", None)
    if callable(observe):
        return observe(webspace_id)
    # Lightweight test doubles and third-party adapters predating durable
    # overlays may expose individual fields or the legacy aggregate read.
    if not hasattr(desktop, "get_installed") or not hasattr(
        desktop, "get_pinned_applications"
    ):
        return desktop.get_snapshot(webspace_id)
    return WebDesktopSnapshot(
        installed=desktop.get_installed(webspace_id),
        pinned_widgets=[],
        pinned_applications=desktop.get_pinned_applications(webspace_id),
        topbar=[],
        page_schema={},
    )


def _compact_release_projection(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    return {
        key: deepcopy(value[key])
        for key in (
            "schema",
            "application_id",
            "version",
            "release_digest",
            "lifecycle",
            "published_at",
        )
        if key in value
    }


def _compact_application_projection(
    application: Mapping[str, Any], *, icon: str
) -> dict[str, Any]:
    display = (
        dict(application.get("display") or {})
        if isinstance(application.get("display"), Mapping)
        else {}
    )
    publisher = (
        dict(application.get("publisher") or {})
        if isinstance(application.get("publisher"), Mapping)
        else {}
    )
    compact = {
        key: deepcopy(application[key])
        for key in (
            "schema",
            "application_id",
            "revision",
            "legacy_project_id",
            "kind",
            "owner_application_id",
            "publisher_ref",
            "visibility",
            "lifecycle",
            "aggregate_backed",
            "distribution",
            "marketplace_listing",
        )
        if key in application
    }
    compact["display"] = {
        key: deepcopy(display[key])
        for key in ("title", "summary", "icon", "categories")
        if key in display
    }
    compact["publisher"] = {
        "display_name": publisher.get("display_name"),
    }
    compact["icon"] = icon
    return compact


def _compact_catalog_output(model: Mapping[str, Any]) -> dict[str, Any]:
    """Drop detail-only closure data after summary conditions are derived."""

    compact = dict(model)
    icon = str(compact.get("icon") or "apps-outline")
    application = compact.get("application")
    compact["application"] = _compact_application_projection(
        application if isinstance(application, Mapping) else {},
        icon=icon,
    )
    for field in (
        "installed_release",
        "active_release",
        "marketplace_release",
        "prerelease_release",
    ):
        compact[field] = _compact_release_projection(compact.get(field))
    compact.pop("conditions", None)
    compact.pop("local_beta_release", None)
    compact.pop("local_beta_releases", None)
    compact.pop("runtime_selections", None)
    compact.pop("execution_placement", None)
    return compact


def _home_projection(
    model: Mapping[str, Any],
    webspace_id: str | None,
    *,
    snapshot: Any = _HOME_SNAPSHOT_UNSET,
) -> dict[str, Any]:
    webspace = str(webspace_id or "").strip()
    aliases = _application_home_aliases(model)
    if not webspace:
        return {
            "schema": "adaos.application.home_projection.v1",
            "webspace_id": None,
            "application_ref": aliases[0] if aliases else None,
            "installed": bool(model.get("installed")),
            "pinnable": bool(model.get("installed")),
            "pinned": False,
            "status": "webspace_not_selected",
        }
    if snapshot is _HOME_SNAPSHOT_UNSET:
        try:
            snapshot = WebDesktopService().get_snapshot(webspace)
        except (OSError, RuntimeError, ValueError):
            snapshot = None
    if snapshot is None:
        return {
            "schema": "adaos.application.home_projection.v1",
            "webspace_id": webspace,
            "application_ref": aliases[0] if aliases else None,
            "installed": bool(model.get("installed")),
            "pinnable": bool(model.get("installed")),
            "pinned": False,
            "status": "unavailable",
        }
    installed = set(snapshot.installed.apps)
    pinned = set(snapshot.pinned_applications)
    application_ref = next((item for item in aliases if item in installed), None)
    if application_ref is None:
        application_ref = next((item for item in aliases if item in pinned), None)
    if application_ref is None and aliases:
        application_ref = aliases[0]
    is_installed = bool(installed.intersection(aliases))
    return {
        "schema": "adaos.application.home_projection.v1",
        "webspace_id": webspace,
        "application_ref": application_ref,
        "installed": is_installed,
        "pinnable": bool(model.get("installed")) and is_installed,
        "pinned": bool(pinned.intersection(aliases)),
        "status": "ready",
    }


def _effective_navigation(
    model: Mapping[str, Any],
    *,
    webspace_id: str | None,
    home: Mapping[str, Any],
) -> dict[str, Any]:
    """Project one secret-free logical target for an installed Application."""

    webspace = str(webspace_id or "").strip()
    application = (
        dict(model.get("application") or {})
        if isinstance(model.get("application"), Mapping)
        else {}
    )
    application_id = str(application.get("application_id") or "").strip()
    release = _active_release_for_webspace(model, webspace_id=webspace_id) or (
        dict(model.get("effective_release") or {})
        if isinstance(model.get("effective_release"), Mapping)
        else {}
    )

    def unavailable(reason: str) -> dict[str, Any]:
        return {
            "schema": "adaos.application.effective_navigation.v1",
            "status": "unavailable",
            "reason": reason,
            "target": None,
        }

    if not webspace:
        return unavailable("webspace_not_selected")
    if str(home.get("status") or "") != "ready":
        return unavailable("webspace_projection_unavailable")
    if not bool(home.get("installed")):
        return unavailable("not_installed_in_webspace")

    scenario_entrypoints: list[tuple[str, str]] = []
    modal_entrypoints: list[tuple[str, str, str]] = []
    for entrypoint in application.get("entrypoints") or ():
        if not isinstance(entrypoint, Mapping):
            continue
        entrypoint_id = str(entrypoint.get("entrypoint_id") or "").strip()
        presentation_ref = str(entrypoint.get("presentation_ref") or "").strip()
        kind, separator, scenario_id = presentation_ref.partition(":")
        if separator and kind == "scenario" and scenario_id:
            scenario_entrypoints.append((entrypoint_id, scenario_id))
            continue
        launcher = _application_launcher(model, presentation_ref)
        launch_modal = str((launcher or {}).get("launchModal") or "").strip()
        if launch_modal:
            modal_entrypoints.append((entrypoint_id, presentation_ref, launch_modal))
    if not scenario_entrypoints and modal_entrypoints:
        _, presentation_ref, modal_id = next(
            (
                item
                for item in modal_entrypoints
                if item[0] in {"main", "default", "primary", "subscriptions"}
            ),
            modal_entrypoints[0],
        )
        return {
            "schema": "adaos.application.effective_navigation.v1",
            "status": "ready",
            "reason": "installed_modal_entrypoint",
            "target": {
                "intent": "desktop.open_modal",
                "modal_id": modal_id,
                "application_ref": presentation_ref,
                "webspace_id": webspace,
                "application_id": application_id,
                "release_digest": str(release.get("release_digest") or "").strip()
                or None,
            },
        }
    if not scenario_entrypoints:
        return unavailable("scenario_entrypoint_unavailable")
    _, scenario_id = next(
        (
            item
            for item in scenario_entrypoints
            if item[0] in {"main", "default", "primary"}
        ),
        scenario_entrypoints[0],
    )
    return {
        "schema": "adaos.application.effective_navigation.v1",
        "status": "ready",
        "reason": "installed_scenario_entrypoint",
        "target": {
            "intent": "webspace.open",
            "expected_scenario_id": scenario_id,
            "webspace_id": webspace,
            "space_kind": "workspace",
            "application_id": application_id,
            "release_digest": str(release.get("release_digest") or "").strip() or None,
        },
    }


def _empty_execution_placement(
    application_id: str, *, status: str, managed: bool, partial: bool
) -> dict[str, Any]:
    deployment_id = f"application-deployment:{application_id}"
    return {
        "schema": "adaos.application.execution_placement.v1",
        "installation_scope": "subnet",
        "deployment_id": deployment_id,
        "managed": managed,
        "status": status,
        "desired": [],
        "observed": [],
        "partial": partial,
    }


def _execution_placement_payload(
    desired: Any,
    activations: Sequence[Any],
    *,
    partial: bool,
) -> dict[str, Any]:
    required_placements = {
        item.component_ref: item
        for item in desired.placements
        if item.mode != "disabled" and int(item.min_instances or 0) > 0
    }
    active_instances_by_component: dict[str, int] = {}
    for activation in activations:
        placement = required_placements.get(activation.component_ref)
        if (placement is None or activation.status != "active"
                or (placement.selected_node_ids and activation.node_id not in placement.selected_node_ids)
                or (getattr(desired, "release_digest", None)
                    and getattr(activation, "release_digest", None) != desired.release_digest)):
            continue
        active_instances_by_component[activation.component_ref] = (
            active_instances_by_component.get(activation.component_ref, 0) + 1
        )
    ready_component_count = sum(
        1
        for placement in required_placements.values()
        if active_instances_by_component.get(placement.component_ref, 0)
        >= placement.min_instances
    )
    return {
        "schema": "adaos.application.execution_placement.v1",
        "installation_scope": "subnet",
        "deployment_id": desired.deployment_id,
        "project_ref": desired.project_ref,
        "release_digest": getattr(desired, "release_digest", None),
        "managed": True,
        "status": desired.status,
        "revision": desired.revision,
        "desired": [
            {
                "component_ref": item.component_ref,
                "mode": item.mode,
                "selected_node_ids": list(item.selected_node_ids),
                "min_instances": item.min_instances,
                "max_instances": item.max_instances,
            }
            for item in desired.placements
        ],
        "observed": [
            {
                "component_ref": item.component_ref,
                "node_id": item.node_id,
                "status": item.status,
                "generation": item.generation,
                "updated_at": item.updated_at,
                **({"activation_id": item.activation_id, "release_digest": item.release_digest,
                    "package_digest": item.package_digest} if hasattr(item, "activation_id") else {}),
            }
            for item in activations
        ],
        "declared_component_count": len(desired.placements),
        "desired_component_count": len(required_placements),
        "observed_ready_component_count": ready_component_count,
        "observed_instance_count": len(activations),
        "observed_active_count": sum(
            1 for item in activations if item.status == "active"
        ),
        "observed_node_ids": sorted({item.node_id for item in activations}),
        "partial": partial,
        "updated_at": desired.updated_at,
    }


def _unavailable_activation_observations(desired: Any) -> dict[str, Any]:
    # The desired revision was read exactly; a failed observation must not
    # erase it or present a fictitious deployment revision zero to operators.
    return {**_execution_placement_payload(desired, (), partial=True), "status": "unavailable"}


def _execution_placement_index(
    application_ids: Sequence[str],
) -> dict[str, dict[str, Any]]:
    requested = {
        f"application-deployment:{application_id}": application_id
        for application_id in application_ids
        if application_id
    }
    if not requested:
        return {}
    result: dict[str, dict[str, Any]] = {}
    deployments: dict[str, Any] = {}
    try:
        store = ProjectDeploymentStore(state_dir=_state_dir())
    except (OSError, RuntimeError, ValueError, ProjectDeploymentStoreError):
        return {
            application_id: _empty_execution_placement(
                application_id,
                status="unavailable",
                managed=True,
                partial=True,
            )
            for application_id in requested.values()
        }
    for deployment_id, application_id in requested.items():
        try:
            deployments[deployment_id] = store.get_deployment(deployment_id)
        except FileNotFoundError:
            result[application_id] = _empty_execution_placement(
                application_id, status="not_materialized", managed=False, partial=False,
            )
        except (OSError, RuntimeError, ValueError, ProjectDeploymentStoreError):
            result[application_id] = _empty_execution_placement(
                application_id, status="unavailable", managed=True, partial=True,
            )
    if not deployments:
        # Most catalog rows have no desired deployment. Do not consult the
        # activation inventory at all, even before its profile is prepared.
        return result
    try:
        observations = store.observe_activations(tuple(deployments), limit_per_deployment=200)
    except (OSError, RuntimeError, ValueError, ProjectDeploymentStoreError):
        observations = None
    for deployment_id, desired in deployments.items():
        application_id = requested[deployment_id]
        if observations is None or deployment_id in observations.unavailable:
            result[application_id] = _unavailable_activation_observations(desired)
            continue
        try:
            current = store.get_deployment(deployment_id)
        except (OSError, RuntimeError, ValueError, ProjectDeploymentStoreError):
            current = None
        if current != desired:
            result[application_id] = _unavailable_activation_observations(current or desired)
        else:
            result[application_id] = _execution_placement_payload(
                desired, observations.records[deployment_id],
                partial=deployment_id in observations.partial,
            )
    return result


def _workspace_project_read_models(
    existing: Sequence[Mapping[str, Any]],
    *,
    application_id: str | None = None,
    projects: Sequence[Mapping[str, Any]] | None = None,
    local_publisher: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Project manifests remain visible while their Application aggregate is migrated."""
    if projects is None:
        try:
            projection = ApplicationRegistryProjection(_state_dir())
            projects = (projection.list_workspace_projects(include_hidden=False) if application_id is None
                        else projection.workspace_projects_by_ids((application_id,), include_hidden=False))
        except (OSError, RuntimeError, ValueError):
            return []
    claimed = {
        token
        for item in existing
        for token in (
            str((item.get("application") or {}).get("application_id") or "").strip(),
            str((item.get("application") or {}).get("legacy_project_id") or "").strip(),
        )
        if token
    }
    local_ref = _local_subnet_ref()
    local_publisher = dict(local_publisher) if local_publisher is not None else next(
        (
            dict(application.get("publisher") or {})
            for item in existing
            if isinstance(item, Mapping)
            and isinstance((application := item.get("application")), Mapping)
            and str(application.get("publisher_ref") or "").lower() == local_ref.lower()
            and isinstance(application.get("publisher"), Mapping)
        ),
        {
            "publisher_ref": local_ref,
            "display_name": local_ref.removeprefix("subnet:"),
            "trust_relation": "local",
        },
    )
    models: list[dict[str, Any]] = []
    for project in projects:
        project_id = str(project.get("id") or "").strip()
        if application_id is not None and project_id != application_id:
            continue
        if not project_id or project_id in claimed:
            continue
        entrypoints = [
            {
                "entrypoint_id": str(item.get("id") or "main"),
                "presentation_ref": str(item.get("presentation") or ""),
            }
            for item in project.get("entrypoints") or ()
            if isinstance(item, Mapping) and str(item.get("presentation") or "").strip()
        ]
        version = str(project.get("version") or "").strip()
        project_components = _workspace_project_components(project)
        models.append(
            {
                "application": {
                    "schema": "adaos.application.workspace_project_projection.v1",
                    "application_id": project_id,
                    "legacy_project_id": project_id,
                    "publisher_ref": local_ref,
                    "slug": project_id,
                    "display": {
                        "title": str(project.get("title") or project_id),
                        "summary": str(project.get("description") or ""),
                        "categories": list(project.get("categories") or ()),
                    },
                    "kind": "application",
                    "metadata": {
                        "readme": str(project.get("readme") or ""),
                    },
                    "visibility": "private",
                    "catalog_visibility": str(project.get("visibility") or "unlisted"),
                    "entrypoints": entrypoints,
                    "publisher": deepcopy(local_publisher),
                    "protection": {
                        "system_application": False,
                        "bootstrap_capable": False,
                        "active_installation_removable": False,
                        "recovery_surfaces": ["cli"],
                    },
                    "lifecycle": "active",
                    "aggregate_backed": False,
                    "revision": 0,
                },
                "installed": True,
                "available": True,
                "update_available": False,
                "pinned": False,
                "prerelease_following": False,
                "use_prerelease": False,
                "local_beta_active": False,
                "runtime_selections": [],
                "auto_update_enabled": False,
                "retired": False,
                "channels": {},
                "installation": {
                    "schema": "adaos.application.workspace_project_installation.v1",
                    "application_id": project_id,
                    "status": "active",
                    "revision": 0,
                },
                "installed_release": {
                    "schema": "adaos.application.workspace_project_release.v1",
                    "application_id": project_id,
                    "version": version,
                    "project_release": {
                        "project_id": project_id,
                        "version": version,
                        "components": project_components,
                        "resolved_dependencies": [
                            item
                            for item in project_components
                            if item.get("ownership") == "dependency"
                        ],
                    },
                },
                "effective_release": {
                    "application_id": project_id,
                    "version": version,
                    "update_track": "stable",
                    "reason": "workspace_project_projection",
                },
                **_catalog_icon(str(project.get('title') or project_id),
                               project.get('icon') if project.get('icon_defined', True) else None),
                "workspace_project": {
                    key: deepcopy(project[key])
                    for key in (
                        "id",
                        "version",
                        "profiles",
                        "stage",
                        "visibility",
                        "primary_ref",
                        "manifest_digest",
                        "permission_profile",
                        "application_roles",
                        "components",
                    )
                    if key in project
                },
                "local_development": None,
            }
        )
    return models


def operation_activity_contract() -> dict[str, Any]:
    """Return the public Versions stream schema, collection binding and publication/recovery fixtures."""
    import json
    from importlib.resources import files
    return json.loads(files("adaos.abi").joinpath("applications.operation_activity.v1.json").read_text(encoding="utf-8"))


def list_development_projects(
    *,
    profile: str | None = None,
    query: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Read sanitized local development metadata from the authority projection.

    Immutable Trial runtimes may inspect this projection, but never receive DEV
    filesystem paths or direct access to mutable source trees.
    """

    _admit_active_skill_capability("workspace.read")
    rows = ApplicationRegistryProjection(_state_dir()).list_development_projects(
        profile=str(profile or "").strip() or None,
        query=str(query or "").strip() or None,
        limit=max(1, min(int(limit), 5000)),
    )
    public_fields = (
        "id",
        "title",
        "title_i18n",
        "description",
        "description_i18n",
        "version",
        "updated_at",
        "stage",
        "visibility",
        "primary_ref",
        "profiles",
        "categories",
        "tags",
        "source_kind",
        "validation_status",
    )
    return [
        {
            **{key: deepcopy(row[key]) for key in public_fields if key in row},
            "status": "development",
        }
        for row in rows
        if isinstance(row, Mapping) and str(row.get("id") or "").strip()
    ]


def get_current_builder_application(
    *,
    builder_webspace_id: str | None = None,
) -> dict[str, Any]:
    """Return the bounded current Builder selection and its Preview destination.

    Without an explicit ``builder_webspace_id`` the projection is current only
    when exactly one active Builder host exists. Multiple active Builder hosts
    are reported as ambiguous instead of guessing which work is current.
    Filesystem paths, mutable bindings, credentials and private workflow state
    are never returned.
    """
    from adaos.services.builder.workbench import BuilderWorkbenchService

    _admit_active_skill_capability("workspace.read")
    requested = str(builder_webspace_id or "").strip()
    service = BuilderWorkbenchService(state_dir=_state_dir())
    try:
        hosts = [
            dict(item)
            for item in service.list_builder_hosts()
            if isinstance(item, Mapping)
            and str(item.get("builder_webspace_id") or "").strip()
        ]
    except (OSError, RuntimeError, ValueError):
        return {
            "schema": "adaos.sdk.applications.current_builder_application.v1",
            "status": "unavailable",
            "reason": "builder_inventory_unavailable",
            "builder": None,
            "application": None,
            "preview": {"available": False, "reason": "builder_inventory_unavailable"},
            "candidates": [],
            "observed_at": utc_now(),
            "freshness": "unavailable",
        }

    candidates = [
        {
            "builder_webspace_id": str(item.get("builder_webspace_id") or ""),
            "title": str(item.get("builder_title") or ""),
            "status": str(item.get("status") or "unavailable"),
            "selectable": bool(item.get("selectable")),
        }
        for item in hosts[:20]
    ]
    selected = next(
        (
            item
            for item in hosts
            if requested
            and str(item.get("builder_webspace_id") or "") == requested
        ),
        None,
    )
    reason = ""
    if requested and selected is None:
        reason = "builder_host_not_found"
    elif not requested and len(hosts) == 1:
        selected = hosts[0]
    elif not requested and not hosts:
        reason = "builder_not_active"
    elif not requested:
        reason = "multiple_builder_hosts"

    if selected is None:
        return {
            "schema": "adaos.sdk.applications.current_builder_application.v1",
            "status": "ambiguous" if reason == "multiple_builder_hosts" else "unavailable",
            "reason": reason,
            "builder": None,
            "application": None,
            "preview": {"available": False, "reason": reason},
            "candidates": candidates,
            "observed_at": utc_now(),
            "freshness": "current",
        }

    source_id = str(selected.get("builder_webspace_id") or "").strip()
    try:
        binding = service.get_workspace_binding(source_id)
    except (OSError, RuntimeError, ValueError):
        binding = {}
    selection = (
        dict(binding.get("selection"))
        if isinstance(binding.get("selection"), Mapping)
        else {}
    )
    object_type = str(selection.get("object_type") or "").strip().lower()
    object_id = str(selection.get("object_id") or "").strip()
    workflow = (
        _development_workflow_summary(object_type, object_id)
        if object_type and object_id
        else None
    )
    workflow = dict(workflow) if isinstance(workflow, Mapping) else {}
    application = None
    if object_type and object_id:
        application = {
            "ref": str(selection.get("ref") or f"{object_type}:{object_id}"),
            "object_type": object_type,
            "object_id": object_id,
            "title": str(selection.get("title") or object_id),
            "description": str(selection.get("description") or ""),
            "phase": str(workflow.get("phase") or "unknown"),
            "status": str(workflow.get("status") or "unknown"),
            "revision": workflow.get("revision"),
            "updated_at": workflow.get("updated_at") or binding.get("updated_at"),
        }

    target = (
        dict(binding.get("preview_target"))
        if isinstance(binding.get("preview_target"), Mapping)
        else {}
    )
    preview_webspace_id = str(
        selected.get("preview_webspace_id")
        or binding.get("preview_webspace_id")
        or binding.get("dev_webspace_id")
        or ""
    ).strip()
    preview_available = bool(
        selected.get("selectable")
        and preview_webspace_id
        and target.get("object_type")
        and target.get("object_id")
    )
    preview = {
        "available": preview_available,
        "reason": None if preview_available else "preview_not_selected",
        "intent": "webspace.open" if preview_available else None,
        "source_webspace_id": source_id,
        "webspace_id": preview_webspace_id or None,
        "object_type": str(target.get("object_type") or "") or None,
        "object_id": str(target.get("object_id") or "") or None,
        "stage": str(target.get("stage") or "") or None,
        "revision": target.get("revision"),
        "follow_active": bool(target.get("follow_active")),
    }
    builder_ready = bool(selected.get("selectable"))
    return {
        "schema": "adaos.sdk.applications.current_builder_application.v1",
        "status": "ready" if application and builder_ready else "unavailable",
        "reason": None
        if application and builder_ready
        else str(selected.get("reason") or "builder_selection_unavailable"),
        "builder": {
            "available": builder_ready,
            "intent": "webspace.open" if builder_ready else None,
            "webspace_id": source_id,
            "title": str(selected.get("builder_title") or source_id),
            "status": str(selected.get("status") or "unavailable"),
        },
        "application": application,
        "preview": preview,
        "candidates": candidates,
        "observed_at": utc_now(),
        "freshness": "current",
    }


def _local_development_index(
    application_id: str | None = None, *, application_ids: tuple[str, ...] | None = None,
) -> dict[str, dict[str, Any]]:
    if application_id is not None:
        if application_ids is not None:
            raise ValueError("choose a single Application or a set of Applications")
        application_ids = (application_id,)
    if application_ids == ():
        return {}
    local_subnet = _local_subnet_ref().lower()
    from adaos.sdk.core.errors import SdkRuntimeNotInitialized
    try:
        ctx = require_ctx("sdk.applications")
        owner = getattr(ctx, "authority_context", None) or ctx
    except SdkRuntimeNotInitialized:
        owner = None
    state = _state_dir()
    current = ApplicationRegistryProjection(state).navigation.authoring_development_states(
        local_subnet, application_ids=application_ids,
    )
    if current is not None:
        return current
    operations = ApplicationDevelopmentCoordinator(state,
        require_addressed=bool(getattr(owner, "application_registry_profile_required", False))).summaries(
            subnet_ref=local_subnet, application_ids=application_ids)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for operation in operations:
        if str(operation.get("subnet_ref") or "").lower() != local_subnet:
            continue
        application_id = str(operation.get("application_id") or "").strip()
        if application_id:
            grouped.setdefault(application_id, []).append(operation)
    projections: dict[str, dict[str, Any]] = {}
    for application_id, values in grouped.items():
        latest = max(
            values,
            key=lambda item: (
                str(item.get("updated_at") or ""),
                str(item.get("operation_id") or ""),
            ),
        )
        if latest.get("action") == "delete" and latest.get("status") == "succeeded":
            continue
        source_webspace_id = next(
            (
                str((item.get("intent") or {}).get("source_webspace_id") or "").strip()
                for item in sorted(
                    values,
                    key=lambda item: (
                        str(item.get("updated_at") or ""),
                        str(item.get("operation_id") or ""),
                    ),
                    reverse=True,
                )
                if isinstance(item.get("intent"), Mapping)
                and str(
                    (item.get("intent") or {}).get("source_webspace_id") or ""
                ).strip()
            ),
            "",
        )
        projections[application_id] = {
            "exists": True,
            "status": str(latest.get("status") or "unknown"),
            "latest_action": str(latest.get("action") or "unknown"),
            "updated_at": str(latest.get("updated_at") or ""),
            "operation_count": len(values),
            "source_webspace_id": source_webspace_id or None,
        }
    return projections


def _development_workflow_summary(
    object_type: str,
    object_id: str,
) -> dict[str, Any] | None:
    from adaos.services.builder.workflow import BuilderWorkflowError, BuilderWorkflowService

    try:
        return BuilderWorkflowService.from_context().development_summary(
            object_type,
            object_id,
        )
    except (
        AttributeError,
        FileNotFoundError,
        BuilderWorkflowError,
        OSError,
        ValueError,
    ):
        return None


def _stable_source_projection_receipt(
    application_id: str, release_digest: str
) -> dict[str, Any] | None:
    if not application_id or not release_digest:
        return None
    try:
        return StableSourceProjectionService(
            _service(), publisher=lambda **_kwargs: {}
        ).inspect(application_id, release_digest)
    except (OSError, ValueError, StableSourceProjectionError):
        return None


def _application_models(
    *,
    installed_only: bool,
    application_id: str | None = None,
    summary: bool = False,
) -> list[dict[str, Any]]:
    service = _service()
    if application_id is None:
        profile = {"require_addressed": True} if _application_registry_profile_required() else {}
        values = service.list_models(
            installed_only=installed_only,
            subscriber_subnet_ref=_local_subnet_ref(),
            summary=summary,
            **profile,
        )
    else:
        try:
            read_options = {"subscriber_subnet_ref": _local_subnet_ref()}
            if summary:
                read_options["summary"] = True
            if _application_registry_profile_required():
                read_options["require_addressed"] = True
            value = service.get_model(application_id, **read_options)
        except FileNotFoundError:
            values = []
        else:
            values = [value] if not installed_only or value.get("installed") else []
    from adaos.services.publisher_directory import PublisherDirectory
    try:
        publishers = PublisherDirectory(require_ctx('sdk.applications'))
    except SdkRuntimeNotInitialized:
        publishers = None
    models = [_application_read_model(item, publishers=publishers, observe_home=True) for item in values]
    if application_id is None:
        models.extend(_workspace_project_read_models(models))
    elif not models:
        models.extend(
            _workspace_project_read_models(models, application_id=application_id)
        )
    return models


def _indexed_summary_page(
    *, installed_only: bool, catalog_only: bool, available_only: bool,
    include_projects: bool, owner_application_id: str | None, query: str | None,
    offset: int, limit: int, webspace_id: str | None = None,
    exact_application_id: str | None = None,
    exact_project_id: str | None = None,
    include_workspace_compatibility: bool = True,
    after_application_id: str | None = None,
    marketplace: Mapping[str, Any] | None = None,
    installed_presentation: Mapping[str, Any] | None = None,
    candidate_ids: tuple[str, ...] | None = None,
    enrich: bool = True,
    observe_home: bool = True,
    include_operations: bool = True,
    catalog_headers_only: bool = False,
    catalog_cards_only: bool = False,
    include_home_pin_digest: bool = False,
    full_models: bool = False,
    include_development: bool = False,
):
    """One current Application membership cut, reused by SDK and registry port."""
    from adaos.services.applications.registry_catalog import CatalogSummaryPage
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.publisher_directory import PublisherDirectory

    try:
        projection = ApplicationRegistryProjection(_state_dir()).navigation
        local_ref = _local_subnet_ref()
    except SdkRuntimeNotInitialized:
        return None
    address = exact_application_id if not include_workspace_compatibility else None
    card_cut = {"catalog_cards_only": True} if catalog_cards_only else {}
    require_addressed = _application_registry_profile_required()
    full_options = {"include_release_summaries": False, "include_runtime_sources": require_addressed} if full_models else {}
    for _attempt in range(2):
        page = projection.catalog_candidates(
            installed_only=installed_only, catalog_only=catalog_only,
            available_only=available_only, include_projects=include_projects,
            owner_application_id=str(owner_application_id or "").strip().lower(),
            query=str(query or "").strip().casefold(),
            offset=offset, limit=limit, local_publisher_ref=local_ref,
            exact_application_id=exact_application_id,
            exact_project_id=exact_project_id,
            include_workspace_compatibility=include_workspace_compatibility,
            after_application_id=after_application_id,
            marketplace=marketplace,
            installed_presentation=installed_presentation,
            candidate_ids=candidate_ids,
            **full_options,
            **card_cut,
        )
        if page is None:
            return None  # unprepared migration/standalone compatibility only
        try:
            service = _service()
            if full_models:
                values = service.list_catalog_models_for_ids(
                    page.application_ids, subscriber_subnet_ref=local_ref, summary=False,
                    include_operations=include_operations, require_addressed=require_addressed,
                    runtime_sources=page.runtime_sources,
                )
            else:
                values = service.list_summary_models_for_ids(
                    page.application_ids, subscriber_subnet_ref=local_ref,
                    release_summaries=page.release_summaries, include_operations=include_operations,
                    require_addressed=require_addressed,
                )
        except (FileNotFoundError, NavigationProjectionUnavailable) as exc:
            if not projection.catalog_cut_current(page.generation, epoch_id=page.epoch_id,
                                                  exact_application_id=address, **card_cut):
                continue
            if isinstance(exc, NavigationProjectionUnavailable):
                raise
            raise NavigationProjectionUnavailable("catalog_candidate_unavailable") from exc
        try:
            publishers = PublisherDirectory(require_ctx("sdk.applications"))
        except SdkRuntimeNotInitialized:
            publishers = None
        models = [_application_read_model(value, publishers=publishers, observe_home=observe_home) for value in values]
        if page.workspace_projects:
            local_publisher = None
            if page.local_publisher_definition is not None:
                definition = page.local_publisher_definition
                local_publisher = dict(definition.get("publisher") or {})
                if publishers is not None:
                    local_publisher = publishers.resolve(definition.get("publisher_ref", ""), local_publisher)
            models.extend(_workspace_project_read_models(
                models, projects=page.workspace_projects, local_publisher=local_publisher,
            ))
        if page.record_order:
            positions = {application_id: index for index, application_id in enumerate(page.record_order)}
            models.sort(key=lambda model: positions[model["application"]["application_id"]])
        home_options = {}
        pin_digest = None
        if include_home_pin_digest:
            if not webspace_id:
                raise NavigationProjectionUnavailable("workspace_home_pins_unavailable")
            try:
                home_snapshot = _durable_home_snapshot(webspace_id)
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                raise NavigationProjectionUnavailable("workspace_home_pins_unavailable") from exc
            home_options["home_snapshot"] = home_snapshot
            pin_digest = workspace_index.application_pin_digest(home_snapshot.pinned_applications)
        if models and catalog_headers_only:
            _enrich_application_catalog_icons(models)
            models = [_compact_catalog_output(model) for model in models]
        elif models and enrich:
            development = (_local_development_index(application_ids=tuple(
                model["application"]["application_id"] for model in models
            )) if include_development else {})
            models = _enrich_application_models(models, development=development, webspace_id=webspace_id,
                                                compact=not full_models, catalog_cards_only=catalog_cards_only, **home_options)
        if projection.catalog_cut_current(page.generation, epoch_id=page.epoch_id,
                                          exact_application_id=address, **card_cut):
            return CatalogSummaryPage(tuple(models), page.epoch_id, page.generation,
                                      page.change_epoch_id, page.change_sequence,
                                      workspace_project_generation=page.workspace_project_generation,
                                      home_pin_digest=pin_digest, card_change_sequence=page.card_change_sequence,
                                      workspace_project_journal_generation=page.workspace_project_journal_generation)
    raise NavigationProjectionUnavailable("catalog_changed_during_read")


def _current_catalog_changes(*, after: int, limit: int, installed_only: bool = False, catalog_only: bool = False,
                             include_workspace_projects: bool = False, catalog_cards_only: bool = False,
                             continuation_title: str = ""):
    """Private current catalog change read for the authorized registry port."""
    return ApplicationRegistryProjection(_state_dir()).navigation.catalog_changes(
        after=after, limit=limit, installed_only=installed_only, catalog_only=catalog_only,
        include_workspace_projects=include_workspace_projects, catalog_cards_only=catalog_cards_only,
        continuation_title=continuation_title,
    )


def _marketplace_listing(application: Mapping[str, Any]) -> dict[str, Any]:
    raw = str(application.get("catalog_visibility") or "").strip().lower()
    if not raw:
        raw = (
            "listed"
            if str(application.get("visibility") or "") == "public"
            else "unlisted"
        )
    status = "listed" if raw in {"listed", "public"} else "unlisted"
    return {
        "schema": "adaos.application.marketplace_listing.v1",
        "status": status,
        "listed": status == "listed",
    }


def _application_component_inventory(model: Mapping[str, Any]) -> list[dict[str, Any]]:
    release: Mapping[str, Any] = {}
    release_source = "unavailable"
    for field in ("active_release", "installed_release", "marketplace_release"):
        candidate = model.get(field)
        if isinstance(candidate, Mapping):
            project_release = candidate.get("project_release")
            if isinstance(project_release, Mapping) and project_release.get(
                "components"
            ):
                release = project_release
                release_source = field
                break

    placement = model.get("execution_placement") or {}
    observation_partial = bool(placement.get("partial")) or placement.get("status") == "unavailable"
    desired = {
        str(item.get("component_ref") or ""): dict(item)
        for item in (model.get("execution_placement") or {}).get("desired", ())
        if isinstance(item, Mapping) and str(item.get("component_ref") or "")
    }
    observed: dict[str, list[dict[str, Any]]] = {}
    for item in (model.get("execution_placement") or {}).get("observed", ()):
        if not isinstance(item, Mapping):
            continue
        component_ref = str(item.get("component_ref") or "")
        if component_ref:
            observed.setdefault(component_ref, []).append(dict(item))

    rows: list[dict[str, Any]] = []
    for raw in release.get("components") or ():
        if not isinstance(raw, Mapping):
            continue
        kind = str(raw.get("kind") or "component").strip()
        component_id = str(raw.get("artifact_id") or raw.get("id") or "").strip()
        component_ref = str(raw.get("component_ref") or "").strip()
        if not component_ref:
            component_ref = f"{kind}:{component_id}" if component_id else kind
        actual = observed.get(component_ref, [])
        matching = [item for item in actual if not placement.get("release_digest")
                    or item.get("release_digest") == placement["release_digest"]]
        active = any(str(item.get("status") or "") == "active" for item in matching)
        plan = desired.get(component_ref, {})
        placement_mode = str(plan.get("mode") or "").strip() or None
        rows.append(
            {
                "component_ref": component_ref,
                "kind": kind,
                "component_id": component_id,
                "ownership": str(raw.get("ownership") or "owned"),
                "version": raw.get("version"),
                "digest": raw.get("digest") or raw.get("package_digest"),
                "source": release_source,
                "placement_mode": placement_mode,
                "placement_status": (
                    "disabled"
                    if placement_mode == "disabled"
                    else "active"
                    if active
                    else "unknown"
                    if observation_partial
                    else "desired"
                    if plan
                    else "not_placed"
                ),
                "installed": placement_mode != "disabled",
                "installable": placement_mode == "disabled",
                "relocatable": bool(plan) and placement_mode != "disabled",
                "desired_node_ids": list(plan.get("selected_node_ids") or ()),
                "observed_node_ids": sorted(
                    {
                        str(item.get("node_id") or "")
                        for item in actual
                        if str(item.get("node_id") or "")
                    }
                ),
                "runtime_status": (
                    "active"
                    if active
                    else str(
                        (matching[0] if matching else {}).get("status")
                        or ("unknown" if observation_partial else "not_observed")
                    )
                ),
                "deployment_revision": (model.get("execution_placement") or {}).get(
                    "revision"
                ),
            }
        )
    active_count = sum(1 for item in rows if item["installed"])
    for item in rows:
        item["removable"] = bool(
            item["installed"] and item["relocatable"] and active_count > 1
        )
    return rows


def _enrich_application_catalog_icons(models: Sequence[dict[str, Any]]) -> None:
    try:
        project_icons = {
            str(item.get("id") or "").strip(): str(item.get("icon") or "").strip()
            for item in ApplicationRegistryProjection(
                _state_dir()
            ).workspace_projects_by_ids(
                [str((model.get("application") or {}).get("legacy_project_id") or "") for model in models],
                include_hidden=True,
            )
            if str(item.get("id") or "").strip() and item.get('icon_defined', True)
        }
    except (OSError, RuntimeError, ValueError, AttributeError):
        project_icons = {}
    for model in models:
        application = model.get("application") or {}
        application_id = str(application.get("application_id") or "")
        release_catalogs = [
            (
                ((model.get(field) or {}).get("project_release") or {}).get("catalog")
                or {}
            )
            for field in ("active_release", "marketplace_release", "installed_release")
        ]
        release_icon = next(
            (
                str(catalog.get("icon") or "").strip()
                for catalog in release_catalogs
                if isinstance(catalog, Mapping)
                and str(catalog.get("icon") or "").strip()
            ),
            "",
        )
        # Workspace compatibility rows already carry the exact projected
        # Project icon. Do not rediscover their manifest or overwrite it
        # with a synthetic default during enrichment.
        if application.get("aggregate_backed") is not False or not model.get("icon"):
            model.update(_catalog_icon(str((application.get('display') or {}).get('title') or application_id),
                release_icon, (application.get('display') or {}).get('icon'),
                project_icons.get(str(application.get('legacy_project_id') or '').strip(), '')))


def _enrich_application_models(
    models: Sequence[dict[str, Any]],
    *,
    development: Mapping[str, Mapping[str, Any]],
    webspace_id: str | None,
    compact: bool = False,
    catalog_cards_only: bool = False,
    home_snapshot: Any = _HOME_SNAPSHOT_UNSET,
) -> list[dict[str, Any]]:
    webspace = str(webspace_id or "").strip()
    if home_snapshot is _HOME_SNAPSHOT_UNSET:
        home_snapshot = None
        if webspace:
            # Application projections only need durable installed/pinned
            # identities.  Reading the complete live YDoc here can block an
            # otherwise local applications.show call behind materialization
            # ownership and makes the detail pane time out while the eventual
            # server response is still successful.
            try:
                home_snapshot = _durable_home_snapshot(webspace)
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                pass
    application_ids = [
        str((model.get("application") or {}).get("application_id") or "").strip()
        for model in models
    ]
    placements = _execution_placement_index(application_ids)
    _enrich_application_catalog_icons(models)
    from adaos.services.contract_evolution.service import ContractEvolutionService

    posture_addresses = []
    for application_id, model in zip(application_ids, models, strict=True):
        release = _active_release_for_webspace(model, webspace_id=webspace_id) or {}
        posture_addresses.append(("application:" + application_id, str(release.get("release_digest") or "")))
    postures = (
        ContractEvolutionService(_state_dir()).application_projections(posture_addresses, detail=not compact)
        if posture_addresses else []
    )
    enriched: list[dict[str, Any]] = []
    for model, posture in zip(models, postures, strict=True):
        application = model.get("application") or {}
        application_id = str(application.get("application_id") or "")
        model["contract_evolution"] = posture
        local_source = development.get(application_id)
        local = deepcopy(dict(local_source)) if local_source is not None else None
        if compact:
            if local is not None:
                entrypoints = application.get("entrypoints") or []
                presentation_ref = str(
                    (entrypoints[0] if entrypoints else {}).get("presentation_ref")
                    or ""
                )
                object_type, _, object_id = presentation_ref.partition(":")
                if object_type and object_id:
                    workflow = _development_workflow_summary(object_type, object_id)
                    if workflow is not None:
                        local.update(
                            {
                                "status": workflow["status"],
                                "phase": workflow["phase"],
                                "revision": workflow["revision"],
                                "stable": workflow["stable"],
                                "accepted": workflow["accepted"],
                                "publication_status": workflow["publication_status"],
                                "updated_at": workflow["updated_at"]
                                or local["updated_at"],
                            }
                        )
            model["local_development"] = local
            model["execution_placement"] = placements.get(
                application_id,
                _empty_execution_placement(
                    application_id,
                    status="not_materialized",
                    managed=False,
                    partial=False,
                ),
            )
            application["distribution"] = {
                "visibility": str(application.get("visibility") or "private")
            }
            application["marketplace_listing"] = _marketplace_listing(application)
            model["active_release"] = (
                _active_release_for_webspace(model, webspace_id=webspace_id) or None
            )
            home = _home_projection(model, webspace_id, snapshot=home_snapshot)
            model["home"] = home
            model["pinned"] = bool(home.get("pinned"))
            if catalog_cards_only:
                # The Desktop card uses the same conditions and selected release.
                # Its navigation and installation actions read the addressed Dashboard.
                conditions = application_condition_projection(model)
                model["attention"] = conditions["attention"]
                model["release_cycle"] = conditions["release_cycle"]
                enriched.append(_compact_catalog_output(model))
                continue
            model["effective_navigation"] = _effective_navigation(
                model, webspace_id=webspace_id, home=home
            )
            model["installation_summary"] = _installation_summary(
                model, webspace_id=webspace_id
            )
            enriched.append(
                _compact_catalog_output(enrich_application_conditions(model))
            )
            continue
        if local is not None:
            entrypoints = application.get("entrypoints") or []
            presentation_ref = str(
                (entrypoints[0] if entrypoints else {}).get("presentation_ref") or ""
            )
            object_type, _, object_id = presentation_ref.partition(":")
            source_webspace_id = str(
                local.pop("source_webspace_id", None) or ""
            ).strip()
            if not source_webspace_id and object_type and object_id:
                from adaos.services.builder.workbench import BuilderWorkbenchService

                source_webspace_id = str(
                    BuilderWorkbenchService(
                        state_dir=_state_dir()
                    ).find_existing_source_for_selection(
                        object_type=object_type,
                        object_id=object_id,
                    )
                    or ""
                ).strip()
            local["builder"] = {
                "selected_object_type": object_type,
                "selected_object_id": object_id,
                "source_webspace_id": source_webspace_id or None,
                "preview_webspace_id": (
                    source_webspace_id
                    if source_webspace_id.endswith("-dev")
                    else f"{source_webspace_id}-dev"
                )
                if source_webspace_id
                else None,
            }
            if object_type and object_id:
                workflow = _development_workflow_summary(object_type, object_id)
                if workflow is not None:
                    local["transport_status"] = local["status"]
                    local["status"] = workflow["status"]
                    local["phase"] = workflow["phase"]
                    local["revision"] = workflow["revision"]
                    local["stable"] = workflow["stable"]
                    local["accepted"] = workflow["accepted"]
                    local["publication_status"] = workflow["publication_status"]
                    local["prototype_evidence"] = deepcopy(
                        workflow.get("prototype_evidence")
                    )
                    local["automation_evidence"] = deepcopy(
                        workflow.get("automation_evidence")
                    )
                    local["trial"] = deepcopy(workflow.get("trial"))
                    local["publication"] = deepcopy(workflow.get("publication"))
                    local["updated_at"] = workflow["updated_at"] or local["updated_at"]
            stable_digest = str((model.get("channels") or {}).get("stable") or "")
            source_receipt = _stable_source_projection_receipt(
                application_id, stable_digest
            )
            if stable_digest:
                semantic_publication = deepcopy(
                    (source_receipt or {}).get("semantic_publication")
                )
                application_catalog_publication = deepcopy(
                    (source_receipt or {}).get("application_catalog_publication")
                )
                local["source_registry"] = {
                    "status": "published" if source_receipt else "not_published",
                    "release_digest": stable_digest,
                    "repository": (source_receipt or {}).get("repository"),
                    "commit": (source_receipt or {}).get("commit"),
                    "published_at": (source_receipt or {}).get("published_at"),
                    "semantic_publication": semantic_publication,
                    "application_catalog_publication": (
                        application_catalog_publication
                    ),
                    "installable_catalog_status": (
                        "published"
                        if isinstance(application_catalog_publication, Mapping)
                        else "not_published"
                    ),
                    "default_distribution": deepcopy((source_receipt or {}).get("default_distribution")),
                    "installable_distribution": has_installable_distribution(source_receipt or {},
                        application_id=application_id, project_id=str(application.get("legacy_project_id") or ""),
                        release_digest=stable_digest),
                    "evidence_present": bool(source_receipt),
                }
            project_id = str(application.get("legacy_project_id") or "").strip()
            if project_id:
                try:
                    development_project = ApplicationRegistryProjection(
                        _state_dir()
                    ).get_development_project(project_id)
                    readme = str((development_project or {}).get("readme") or "")
                    if readme:
                        local["readme"] = readme
                        metadata = (
                            dict(application.get("metadata") or {})
                            if isinstance(application.get("metadata"), Mapping)
                            else {}
                        )
                        metadata["readme"] = readme
                        application["metadata"] = metadata
                    from adaos.sdk.developer import compositions

                    project = compositions.get(project_id)
                    primary = next(
                        (
                            item
                            for item in project.get("components", {}).get("owned", ())
                            if item.get("role") == "primary"
                        ),
                        None,
                    )
                    local["deletion"] = {
                        "project_id": project_id,
                        "manifest_digest": str(project.get("manifest_digest") or ""),
                        "primary_ref": str((primary or {}).get("ref") or ""),
                        "allowed": not bool(
                            (application.get("protection") or {}).get(
                                "system_application"
                            )
                        )
                        and not bool(model.get("installed"))
                        and not bool(model.get("channels")),
                    }
                    if not local["deletion"]["allowed"]:
                        local["deletion"]["reason"] = "published_installed_or_protected"
                except (
                    FileNotFoundError,
                    ValueError,
                    OSError,
                    compositions.ProjectCompositionError,
                ):
                    local["exists"] = False
                    local["status"] = "source_unavailable"
                    local["deletion"] = {
                        "project_id": project_id,
                        "allowed": False,
                        "reason": "development_project_unavailable",
                    }
        model["local_development"] = local
        model["execution_placement"] = placements.get(
            application_id,
            _empty_execution_placement(
                application_id,
                status="not_materialized",
                managed=False,
                partial=False,
            ),
        )
        application["distribution"] = {
            "visibility": str(application.get("visibility") or "private")
        }
        application["marketplace_listing"] = _marketplace_listing(application)
        model["active_release"] = (
            _active_release_for_webspace(model, webspace_id=webspace_id) or None
        )
        model["component_inventory"] = _application_component_inventory(model)
        home = _home_projection(model, webspace_id, snapshot=home_snapshot)
        model["home"] = home
        model["pinned"] = bool(home.get("pinned"))
        model["effective_navigation"] = _effective_navigation(
            model,
            webspace_id=webspace_id,
            home=home,
        )
        model["installation_summary"] = _installation_summary(
            model, webspace_id=webspace_id
        )
        enriched.append(enrich_application_conditions(model))
    return enriched


_MAX_INDEXED_SUMMARY_BATCH = 5000


def _indexed_summary_items(*, offset: int, limit: int | None, **options) -> list[dict[str, Any]] | None:
    """Keep the SDK list on one prepared membership cut across internal pages."""
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    models: list[dict[str, Any]] = []
    cut = None
    while True:
        page_size = min(_MAX_INDEXED_SUMMARY_BATCH, limit - len(models)) if limit is not None else _MAX_INDEXED_SUMMARY_BATCH
        page = _indexed_summary_page(offset=offset + len(models), limit=page_size, **options)
        if page is None:
            if cut is None:
                return None
            raise NavigationProjectionUnavailable("catalog_changed_during_read")
        observed_cut = (page.epoch_id, page.generation)
        if cut is not None and observed_cut != cut:
            raise NavigationProjectionUnavailable("catalog_changed_during_read")
        models.extend(page.models)
        if len(page.models) < page_size or limit is not None and len(models) >= limit:
            return models
        cut = observed_cut


def list_applications(
    *,
    installed_only: bool = False,
    catalog_only: bool = False,
    available_only: bool = False,
    developed_only: bool = False,
    include_development: bool = True,
    include_projects: bool = False,
    owner_application_id: str | None = None,
    webspace_id: str | None = None,
    view: str = "full",
    query: str | None = None,
    offset: int = 0,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    normalized_view = str(view or "full").strip().lower()
    if normalized_view not in {"summary", "full"}:
        raise ValueError("view must be summary or full")
    compact = normalized_view == "summary"
    normalized_query = str(query or "").strip().casefold()
    owner_id = str(owner_application_id or "").strip().lower()
    development = _local_development_index() if include_development and developed_only else {}
    if not developed_only and (compact or limit is not None or normalized_query or owner_id or catalog_only or available_only):
        page_limit = max(1, int(limit)) if limit is not None else None
        page_offset = max(0, int(offset))
        if page_offset <= 2**63 - 1:
            indexed = _indexed_summary_items(
                installed_only=installed_only, catalog_only=catalog_only,
                available_only=available_only, include_projects=include_projects,
                owner_application_id=owner_application_id, query=query,
                offset=page_offset, limit=page_limit, webspace_id=webspace_id,
                full_models=not compact, include_development=include_development and not compact,
            )
            if indexed is not None:
                return indexed
            if _application_registry_profile_required():
                raise NavigationProjectionUnavailable("catalog_projection_unprepared")
    if developed_only and not development:
        return []
    development_page = None
    if developed_only:
        # Current Development operations identify the candidates before any
        # Application model is built. Keep the existing filters, update order
        # and page bounds after this addressed membership read.
        development_page = _indexed_summary_page(
            installed_only=installed_only, catalog_only=False, available_only=False,
            include_projects=True, owner_application_id=None, query=None, offset=0,
            limit=len(development), candidate_ids=tuple(development), enrich=False, full_models=not compact,
        )
        if development_page is None and _application_registry_profile_required():
            raise NavigationProjectionUnavailable("catalog_projection_unprepared")
    models = (list(development_page.models) if development_page is not None
              else _application_models(installed_only=installed_only, summary=compact))
    if owner_id:
        models = [
            item
            for item in models
            if str((item.get("application") or {}).get("kind") or "application")
            == "project"
            and str(
                (item.get("application") or {}).get("owner_application_id") or ""
            ).lower()
            == owner_id
        ]
    elif not include_projects:
        models = [
            item
            for item in models
            if str((item.get("application") or {}).get("kind") or "application")
            != "project"
        ]
    if available_only:
        models = [
            item
            for item in models
            if bool(item.get("installed"))
            or bool(item.get("local_beta_active"))
            or (
                item["application"]["visibility"] == "public"
                and bool(item.get("channels", {}).get("stable"))
            )
        ]
    if catalog_only:
        models = [
            item
            for item in models
            if str(item["application"].get("kind") or "application") == "application"
            and item["application"]["visibility"] == "public"
            and bool(item.get("channels", {}).get("stable"))
        ]
    if developed_only:
        models = [
            item
            for item in models
            if str(item.get("application", {}).get("application_id") or "")
            in development
        ]
        models.sort(
            key=lambda item: str(
                development.get(
                    str(item.get("application", {}).get("application_id") or ""),
                    {},
                ).get("updated_at")
                or ""
            ),
            reverse=True,
        )
    if normalized_query:

        def matches_query(model: Mapping[str, Any]) -> bool:
            application = model.get("application") or {}
            display = application.get("display") or {}
            metadata = application.get("metadata") or {}
            values = (
                application.get("application_id"),
                application.get("legacy_project_id"),
                display.get("title"),
                display.get("summary"),
                metadata.get("title"),
                metadata.get("summary"),
            )
            return any(
                normalized_query in str(value or "").casefold() for value in values
            )

        models = [item for item in models if matches_query(item)]
    normalized_offset = max(0, int(offset))
    if limit is not None:
        normalized_limit = max(1, int(limit))
        models = models[normalized_offset : normalized_offset + normalized_limit]
    elif normalized_offset:
        models = models[normalized_offset:]
    if include_development and not compact and not developed_only and models:
        development = _local_development_index(application_ids=tuple(
            model["application"]["application_id"] for model in models
        ))
    models = _enrich_application_models(
        models,
        development=development,
        webspace_id=webspace_id,
        compact=compact,
    )
    if developed_only:
        models = [
            item
            for item in models
            if bool((item.get("local_development") or {}).get("exists"))
        ]
    return models


def _call_application_registry_tool(
    tool_id: str, *, arguments: Mapping[str, Any]
) -> dict[str, Any]:
    return call_skill_registry_tool(
        tool_id,
        arguments=arguments,
        capability="applications.read",
        capability_profile="ApplicationsCatalogReader",
        context_name="sdk.applications",
        context_loader=require_ctx,
        capability_checker=require_skill_capability,
    )


@public_contract(
    capabilities=("applications.read",),
    effects=("root_control_plane_read",),
    errors=(
        "registry_resync_required",
        "registry_read_unsupported",
        "application_registry_unavailable",
        "invalid_request",
        "forbidden",
    ),
    boundedness={"kind": "bounded_page", "maximum_items": MAX_REGISTRY_PAGE_ITEMS},
    pagination={
        "supported": True,
        "arguments": ["limit", "offset", "cursor"],
        "cursor": "opaque",
    },
    stability="beta",
    since="1.5.0",
    runtime_support={"registry_read_profile": application_registry_read_profile(), "registry_operation": "query"},
)
def read_application_catalog_page(
    *,
    read: Annotated[
        RegistryReadInput,
        {
            "description": "Optional read guarantee; omission requests current data.",
            "default": {"mode": "current"},
        },
    ] = _DEFAULT_REGISTRY_READ,
    installed_only: bool = False,
    catalog_only: bool = False,
    available_only: bool = False,
    include_projects: bool = False,
    owner_application_id: Annotated[str, {"minLength": 1, "maxLength": 128}] | None = None,
    query: Annotated[str, {"maxLength": 200}] | None = None,
    limit: Annotated[int, {"minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}] = DEFAULT_REGISTRY_PAGE_ITEMS,
    offset: Annotated[int, {"minimum": 0, "maximum": 2**63 - 102}] = 0,
    cursor: Annotated[str, {"maxLength": MAX_REGISTRY_CURSOR_LENGTH}] | None = None,
) -> ApplicationCatalogPageEnvelope:
    """Read one Applications catalog page with its Root-issued cut envelope.

    The historical ``list_applications`` helper continues returning the
    locally hydrated model list. This explicit page API routes through Root
    MCP so actor, scope, consistency and resynchronization stay authoritative.
    """
    if type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_PAGE_ITEMS:
        raise ValueError(
            f"limit must be an integer from 1 through {MAX_REGISTRY_PAGE_ITEMS}"
        )
    if type(offset) is not int or not 0 <= offset < 2**63 - 101:
        raise ValueError("offset must be a bounded nonnegative integer")
    if any(type(value) is not bool for value in (
        installed_only, catalog_only, available_only, include_projects
    )):
        raise ValueError("Application catalog filters must be booleans")
    if owner_application_id is not None and (
        not isinstance(owner_application_id, str)
        or not owner_application_id.strip()
        or len(owner_application_id) > 128
    ):
        raise ValueError("owner_application_id must be a nonblank string of at most 128 characters")
    if query is not None and (not isinstance(query, str) or len(query) > 200):
        raise ValueError("query must be a string of at most 200 characters")
    if cursor is not None and (not isinstance(cursor, str) or len(cursor) > MAX_REGISTRY_CURSOR_LENGTH):
        raise ValueError(f"cursor must be an opaque string of at most {MAX_REGISTRY_CURSOR_LENGTH} characters")
    if cursor is not None and offset:
        raise ValueError("cursor traversal cannot be combined with a nonzero offset")
    arguments: dict[str, Any] = {
        "view": "summary",
        "read": _registry_read_payload(read),
        "installed_only": installed_only,
        "catalog_only": catalog_only,
        "available_only": available_only,
        "include_projects": include_projects,
        "limit": limit,
        "offset": offset,
    }
    if owner_application_id is not None:
        arguments["owner_application_id"] = owner_application_id
    if query is not None:
        arguments["query"] = query
    if cursor is not None:
        arguments["cursor"] = cursor
    return _call_application_registry_tool("applications.list", arguments=arguments)


@public_contract(
    capabilities=("applications.read",),
    effects=("root_control_plane_read",),
    errors=(
        "registry_resync_required",
        "registry_read_unsupported",
        "application_registry_unavailable",
        "invalid_request",
        "not_found",
        "forbidden",
    ),
    boundedness={"kind": "single_result"},
    pagination={"supported": False, "arguments": []},
    stability="beta",
    since="1.5.0",
    runtime_support={"registry_read_profile": application_registry_read_profile(), "registry_operation": "get"},
)
def read_application_catalog_entry(
    application_id: Annotated[str, {"minLength": 1, "maxLength": 128}],
    *,
    read: Annotated[
        RegistryReadInput,
        {
            "description": "Optional read guarantee; omission requests current data.",
            "default": {"mode": "current"},
        },
    ] = _DEFAULT_REGISTRY_READ,
) -> ApplicationCatalogEntryEnvelope:
    """Read one Application summary with its Root-issued membership cut."""
    if (
        not isinstance(application_id, str)
        or not application_id.strip()
        or len(application_id.strip()) > 128
    ):
        raise ValueError("application_id must be a nonblank string of at most 128 characters")
    return _call_application_registry_tool(
        "applications.show",
        arguments={
            "application_id": application_id.strip(),
            "view": "summary",
            "read": _registry_read_payload(read),
        },
    )


@public_contract(
    capabilities=("applications.read",), effects=("root_control_plane_read",),
    errors=("registry_resync_required", "registry_read_unsupported", "application_registry_unavailable",
            "invalid_request", "not_found", "forbidden"),
    boundedness={"kind": "single_result"}, pagination={"supported": False, "arguments": []},
    stability="experimental", since="1.5.0",
    runtime_support={"registry_read_profile": federated_release_read_profile(), "registry_operation": "get"},
)
def read_federated_application_release(
    application_id: Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}],
    release_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}],
    *,
    metadata_root_key_id: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}],
    read: RegistryReadInput = _DEFAULT_REGISTRY_READ,
) -> FederatedApplicationReleaseEnvelope:
    """Read one signed public release and its current cut from the receiving Core."""
    address = FederatedReleaseAddress(metadata_root_key_id, application_id, release_digest)
    return _call_application_registry_tool("applications.observe_federated_release", arguments={
        "application_id": address.application_id, "release_digest": address.release_digest,
        "metadata_root_key_id": address.metadata_root_key_id, "read": _registry_read_payload(read),
    })


@public_contract(
    capabilities=(NODE_AVAILABILITY_CAPABILITY,), effects=("root_control_plane_read",),
    errors=("registry_resync_required", "registry_read_unsupported", "application_registry_unavailable",
            "invalid_request", "forbidden"),
    boundedness={"kind": "single_result"}, pagination={"supported": False, "arguments": []},
    stability="experimental", since="1.5.0",
    runtime_support={"registry_read_profile": node_availability_read_profile(), "registry_operation": "get"},
)
def read_node_application_availability(
    application_id: Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}],
    node_id: Annotated[str, {"minLength": 1, "maxLength": 300, "pattern": "^[A-Za-z0-9_.:@-]+$"}],
    *, metadata_root_key_id: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}] | None = None,
    read: RegistryReadInput = _DEFAULT_REGISTRY_READ,
) -> NodeApplicationAvailabilityEnvelope:
    """Observe an exact node through its live local scope or an admitted signed statement."""
    address = NodeAvailabilityAddress(application_id=application_id, node_id=node_id,
                                      metadata_root_key_id=metadata_root_key_id)
    return call_skill_registry_tool(
        NODE_AVAILABILITY_TOOL, arguments={**address.model_dump(exclude_none=True), "read": _registry_read_payload(read)},
        capability=NODE_AVAILABILITY_CAPABILITY, capability_profile="ApplicationsAvailabilityObserver",
        context_name="sdk.applications", context_loader=require_ctx, capability_checker=require_skill_capability,
    )


@public_contract(
    capabilities=("applications.read",),
    effects=("root_control_plane_read",),
    errors=(
        "registry_resync_required",
        "registry_read_unsupported",
        "application_registry_unavailable",
        "invalid_request",
        "forbidden",
    ),
    boundedness={"kind": "bounded_page", "maximum_items": MAX_REGISTRY_PAGE_ITEMS},
    pagination={"supported": True, "arguments": ["limit", "cursor"], "cursor": "opaque"},
    stability="experimental",
    since="1.5.0",
    runtime_support={"registry_read_profile": application_registry_read_profile(), "registry_operation": "change_snapshot"},
)
def read_application_catalog_change_snapshot(
    *,
    read: Annotated[
        RegistryReadInput,
        {
            "description": "Use an exact cut when continuing a snapshot after its first page.",
            "default": {"mode": "current"},
        },
    ] = _DEFAULT_REGISTRY_READ,
    limit: Annotated[int, {"minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}] = DEFAULT_REGISTRY_PAGE_ITEMS,
    cursor: Annotated[str, {"maxLength": MAX_REGISTRY_CURSOR_LENGTH}] = "",
    installed_only: bool = False,
    catalog_only: bool = False,
) -> ApplicationCatalogPageEnvelope:
    """Start or continue the aggregate snapshot consumed by catalog changes.

    ``installed_only`` follows installed Applications and locally selected Betas.
    ``catalog_only`` follows public Applications with a Stable release.
    Choose one of these membership filters for a scoped change snapshot.
    Read all pages at the returned cut before applying the incremental change
    feed. An empty cursor starts the snapshot; after a page with ``has_more``,
    continue with its ``next_cursor`` and exact ``page.cut``.
    """
    if type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_PAGE_ITEMS:
        raise ValueError(
            f"limit must be an integer from 1 through {MAX_REGISTRY_PAGE_ITEMS}"
        )
    if not isinstance(cursor, str) or len(cursor) > MAX_REGISTRY_CURSOR_LENGTH:
        raise ValueError(f"cursor must be an opaque string of at most {MAX_REGISTRY_CURSOR_LENGTH} characters")
    if type(installed_only) is not bool:
        raise ValueError("installed_only must be a boolean")
    if type(catalog_only) is not bool:
        raise ValueError("catalog_only must be a boolean")
    if installed_only and catalog_only:
        raise ValueError("choose one catalog change membership filter")
    return _call_application_registry_tool(
        "applications.list",
        arguments={
            "view": "summary",
            "read": _registry_read_payload(read),
            "installed_only": installed_only,
            "catalog_only": catalog_only,
            "available_only": False,
            "include_projects": True,
            "limit": limit,
            "offset": 0,
            "cursor": cursor,
            "aggregate_only": True,
        },
    )


@public_contract(
    capabilities=("applications.read",),
    effects=("root_control_plane_read",),
    errors=(
        "registry_resync_required",
        "registry_read_unsupported",
        "application_registry_unavailable",
        "invalid_request",
        "forbidden",
    ),
    boundedness={"kind": "bounded_batch", "maximum_items": MAX_REGISTRY_CHANGE_BATCH_ITEMS},
    pagination={"supported": True, "arguments": ["after", "limit"], "cursor": "cut"},
    stability="experimental",
    since="1.5.0",
    runtime_support={"registry_read_profile": application_registry_read_profile(), "registry_operation": "changes"},
)
def read_application_catalog_changes(
    after: RegistryCutInput,
    *,
    limit: Annotated[int, {"minimum": 1, "maximum": MAX_REGISTRY_CHANGE_BATCH_ITEMS}] = DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS,
) -> ApplicationCatalogChangesEnvelope:
    """Read bounded catalog invalidations after a complete snapshot cut.

    A filtered catalog batch can advance ``next_cut`` while returning no
    changes. Continue with the returned cut and follow ``has_more``.
    """
    if type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_CHANGE_BATCH_ITEMS:
        raise ValueError(
            f"limit must be an integer from 1 through {MAX_REGISTRY_CHANGE_BATCH_ITEMS}"
        )
    return _call_application_registry_tool(
        "applications.changes",
        arguments={"after": _registry_cut_payload(after), "limit": limit},
    )


def list_system_application_summaries(
    *,
    webspace_id: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Return the bounded installed-Application facts needed by System.

    The general catalog projection deliberately enriches rows with Home,
    placement, Builder, marketplace and navigation state. System only renders
    the installed count and update state; expanding those unrelated closures
    made a cold System load scan the full catalog for tens of seconds.
    """

    maximum = max(1, min(int(limit), 200))
    page = _indexed_summary_page(
        installed_only=True, catalog_only=False, available_only=False, include_projects=True,
        owner_application_id=None, query=None, offset=0, limit=maximum,
        include_workspace_compatibility=False, enrich=False, observe_home=False, include_operations=False,
    )
    if page is None:
        if _application_registry_profile_required():
            from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

            raise NavigationProjectionUnavailable("catalog_projection_unprepared")
        legacy = _service().list_models(
            installed_only=True, subscriber_subnet_ref=_local_subnet_ref(), summary=True,
        )
        models = [_application_read_model(raw) for raw in legacy[:maximum]]
    else:
        models = page.models
    result: list[dict[str, Any]] = []
    for model in models:
        application = (
            dict(model.get("application") or {})
            if isinstance(model.get("application"), Mapping)
            else {}
        )
        application_id = str(application.get("application_id") or "").strip()
        if not application_id:
            continue
        installation = _installation_summary(model, webspace_id=webspace_id)
        effective = (
            dict(model.get("effective_release") or {})
            if isinstance(model.get("effective_release"), Mapping)
            else {}
        )
        result.append(
            {
                "application": application,
                "installed": bool(model.get("installed")),
                "installation_summary": installation,
                "effective_version": installation.get("version"),
                "effective_channel": (
                    "beta"
                    if installation.get("local_beta_active")
                    else effective.get("channel")
                    or installation.get("update_track")
                    or "stable"
                ),
                "update_state": (
                    "available" if model.get("update_available") else "current"
                ),
                "has_update": bool(model.get("update_available")),
            }
        )
    return result


def get_runtime_revisions(application_id: str, *, webspace_id: str = "desktop", deep: bool = False) -> dict[str, Any]:
    """Observe Alpha sources, selected Beta and Stable package composition.

    Observation does not prepare, switch, refresh, or repair runtime packages.
    Deep inspection additionally verifies packaged files; it is an explicit
    diagnostic, not work performed on every first-paint catalog request.
    """
    from adaos.services.applications.runtime_integrity import observe_application_revisions

    ctx = require_ctx("sdk.applications.runtime_revisions")
    owner = getattr(ctx, "authority_context", None) or ctx
    return observe_application_revisions(owner, application_id, webspace_id=webspace_id, deep=deep)


def get_lifecycle(application_id: str, *, webspace_id: str = "desktop",
                  runtime_revisions: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Read Core operational authority independently of Builder authoring state."""
    from adaos.services.applications.lifecycle import ApplicationLifecycleService

    return ApplicationLifecycleService(require_ctx("sdk.applications.lifecycle")).snapshot(
        application_id, webspace_id=webspace_id, runtime_revisions=runtime_revisions)


def get_lifecycle_for_source(source_kind: str, source_id: str, *, webspace_id: str = "desktop") -> dict[str, Any]:
    """Resolve a declared authoring source to its unique Core Application owner."""
    from adaos.services.applications.lifecycle import ApplicationLifecycleService
    return ApplicationLifecycleService(require_ctx("sdk.applications.lifecycle")).for_source(
        source_kind, source_id, webspace_id=webspace_id)


def list_lifecycle_operations(application_id: str, *, limit: int = 50) -> dict[str, Any]:
    """Read correlated operational, runtime, authoring and publication journals.

    On a serving Core, an unprepared addressed owner profile raises
    NavigationProjectionUnavailable rather than publishing a partial page.
    """
    from adaos.services.applications.lifecycle import ApplicationLifecycleService
    return ApplicationLifecycleService(require_ctx("sdk.applications.lifecycle")).operations(application_id, limit=limit)


def plan_lifecycle(application_id: str, action: str, *, expected_revision: str,
                   actor_ref: str, subnet_ref: str, capability: str, idempotency_key: str,
                   webspace_id: str = "desktop", candidate_id: str | None = None,
                   acknowledge_write_loss: bool = False, target_position_id: str | None = None,
                   release_digest: str | None = None) -> dict[str, Any]:
    """Review an exact Core local lifecycle transition; never publish implicitly."""
    from adaos.services.applications.lifecycle_operations import ApplicationLifecycleOperations

    actor, subnet, granted, key = _mutation_identity(actor_ref, subnet_ref, capability, idempotency_key,
                                                    required_capability="applications.plan")
    return ApplicationLifecycleOperations(require_ctx("sdk.applications.lifecycle")).plan(
        application_id, action, expected_revision=expected_revision, actor_ref=actor,
        subnet_ref=subnet, capability=granted, idempotency_key=key, webspace_id=webspace_id,
        candidate_id=candidate_id, acknowledge_write_loss=acknowledge_write_loss,
        target_position_id=target_position_id, release_digest=release_digest)


def finalize_local_beta(application_id: str, *, candidate_id: str, release_digest: str,
                        expected_revision: str, actor_ref: str, subnet_ref: str,
                        capability: str, idempotency_key: str, webspace_id: str = "desktop") -> dict[str, Any]:
    """Confirm once; Core completes the exact local Beta-to-Stable operation."""
    from adaos.services.applications.lifecycle_operations import ApplicationLifecycleOperations
    actor, subnet, granted, key = _mutation_identity(actor_ref, subnet_ref, capability, idempotency_key,
                                                    required_capability="applications.publish")
    return ApplicationLifecycleOperations(require_ctx("sdk.applications.lifecycle")).finalize(
        application_id, candidate_id=candidate_id, release_digest=release_digest,
        expected_revision=expected_revision, actor_ref=actor, subnet_ref=subnet,
        capability=granted, idempotency_key=key, webspace_id=webspace_id)


def apply_lifecycle_operation(operation_id: str, *, plan_digest: str, actor_ref: str,
                              subnet_ref: str, capability: str, idempotency_key: str,
                              recover: bool = False, publish: bool = False) -> dict[str, Any]:
    """Apply/resume the reviewed Core intent, not a Builder workflow transition."""
    from adaos.services.applications.lifecycle_operations import ApplicationLifecycleOperations

    actor, subnet, granted, _key = _mutation_identity(actor_ref, subnet_ref, capability, idempotency_key,
        required_capability="applications.publish" if publish else "applications.recover" if recover else "applications.apply")
    operations = ApplicationLifecycleOperations(require_ctx("sdk.applications.lifecycle"))
    try:
        return operations.apply(operation_id, plan_digest=plan_digest, actor_ref=actor,
                                subnet_ref=subnet, capability=granted, recover=recover)
    except PermissionError:
        raise
    except Exception:
        current = operations.store.get_operation(operation_id)
        if (current.status == "unknown" and current.actor_ref == actor and current.subnet_ref == subnet
                and current.plan_digest == plan_digest):
            # An admitted effect has a durable unknown outcome, not a missing
            # HTTP result. Consumers must refresh and offer exact recovery.
            return current.to_dict()
        raise


def cancel_operation(operation_id: str, *, plan_digest: str, actor_ref: str, subnet_ref: str,
                      capability: str, idempotency_key: str) -> dict[str, Any]:
    """Durably cancel an unstarted reviewed operation, including legacy plans."""
    from adaos.services.applications.lifecycle_operations import cancel_planned_operation

    actor, subnet, granted, _key = _mutation_identity(actor_ref, subnet_ref, capability, idempotency_key,
                                                    required_capability="applications.plan")
    return cancel_planned_operation(require_ctx("sdk.applications.lifecycle"), operation_id,
        plan_digest=plan_digest, actor_ref=actor, subnet_ref=subnet, capability=granted)


def recover_core_operation(operation_id: str, *, plan_digest: str, actor_ref: str, subnet_ref: str,
                           capability: str, idempotency_key: str) -> dict[str, Any]:
    """Recover a retained Core intent, including partial Candidate decisions."""
    from adaos.services.applications.operation_recovery import recover_core_operation as recover
    actor, subnet, granted, _key = _mutation_identity(actor_ref, subnet_ref, capability, idempotency_key,
                                                    required_capability="applications.recover")
    return recover(require_ctx("sdk.applications.lifecycle"), operation_id, plan_digest=plan_digest,
                   actor_ref=actor, subnet_ref=subnet, capability=granted)


def list_trials(application_id: str, *, limit: int = 50, offset: int = 0,
                include_storage: bool = False) -> dict[str, Any]:
    """Read Core Trial inventory without executing applications or querying providers."""
    from adaos.services.applications.lifecycle_operations import ApplicationLifecycleOperations
    return ApplicationLifecycleOperations(require_ctx("sdk.applications.lifecycle")).trials(
        application_id, limit=limit, offset=offset, include_storage=include_storage)


def poll_lifecycle_events(*, application_id: str | None = None, cursor: str | None = None,
                          limit: int = 50) -> dict[str, Any]:
    """Resume durable Core admission/expiration observations after reconnect."""
    from adaos.services.applications.lifecycle_events import LifecycleEvents
    ctx = require_ctx("sdk.applications.lifecycle")
    owner = getattr(ctx, "authority_context", None) or ctx
    return LifecycleEvents(Path(owner.paths.state_dir())).poll(application_id=application_id, cursor=cursor, limit=limit)


def prepare_local_trial(
    application_id: str,
    candidate_id: str,
    *,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    webspace_id: str = "desktop",
    beta_data_source: str = "continue_beta",
    acknowledge_beta_data_reset: bool = False,
) -> dict[str, Any]:
    """Prepare an existing immutable Candidate through Core, including skill-owned apps."""
    from adaos.services.applications.local_runtime import prepare_local_trial as prepare
    actor, subnet, granted, _key = _mutation_identity(actor_ref, subnet_ref, capability, idempotency_key,
                                                     required_capability="applications.develop")
    return prepare(require_ctx("sdk.applications.lifecycle"), application_id, candidate_id,
        actor_ref=actor, subnet_ref=subnet, capability=granted, webspace_id=webspace_id,
        beta_data_source=beta_data_source,
        acknowledge_beta_data_reset=acknowledge_beta_data_reset)


def decide_local_candidate(application_id: str, candidate_id: str, *, accepted: bool,
                            expected_candidate_digest: str, actor_ref: str, subnet_ref: str,
                            capability: str, idempotency_key: str,
                            acknowledge_write_loss: bool = False) -> dict[str, Any]:
    """Decide exact Core Candidate identity without consulting an authoring workflow."""
    from adaos.services.applications.candidate_decisions import decide_local_candidate as decide
    actor, subnet, granted, key = _mutation_identity(actor_ref, subnet_ref, capability, idempotency_key,
                                                    required_capability="applications.develop")
    return decide(require_ctx("sdk.applications.lifecycle"), application_id, candidate_id,
        accepted=accepted, expected_candidate_digest=expected_candidate_digest, actor_ref=actor,
        subnet_ref=subnet, capability=granted, idempotency_key=key, acknowledge_write_loss=acknowledge_write_loss)


def _with_application_runtime_facts(model: dict[str, Any], token: str, webspace_id: str | None) -> dict[str, Any]:
    from adaos.sdk.core.errors import SdkRuntimeNotInitialized
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    try:
        model["runtime_revisions"] = get_runtime_revisions(token, webspace_id=str(webspace_id or "desktop"))
    except SdkRuntimeNotInitialized:
        pass
    except (OSError, ValueError, RuntimeError) as exc:
        model["runtime_revisions"] = {"status": "unknown", "reason": type(exc).__name__,
            "summary": "Runtime composition could not be verified; refresh diagnostics."}
    try:
        model["lifecycle"] = get_lifecycle(token, webspace_id=str(webspace_id or "desktop"),
                                          runtime_revisions=model.get("runtime_revisions"))
    except SdkRuntimeNotInitialized:
        pass
    except (OSError, ValueError, RuntimeError) as exc:
        model["lifecycle"] = {"schema": "adaos.application.lifecycle.v1",
            "application_id": token, "freshness": "unavailable", "reason": type(exc).__name__,
            "summary": "Core lifecycle could not be observed; no action eligibility is asserted."}
        if isinstance(exc, NavigationProjectionUnavailable) and exc.reason_code == "operation_profile_unprepared":
            model["lifecycle"]["operation_observation"] = {"status": "preparing", "reason": exc.reason_code}
    if "runtime_revisions" in model:
        model = enrich_application_conditions(model)
    from adaos.services.applications.dashboard import project_application_dashboard

    local_subnet = _local_subnet_ref() if (model.get("application") or {}).get("publisher_ref") else ""
    public_channels = None
    if local_subnet and (model.get("application") or {}).get("publisher_ref") == local_subnet:
        public_channels = _publisher_channels(model["application"])
    model["dashboard"] = project_application_dashboard(
        model, local_subnet_ref=local_subnet, public_channels=public_channels)
    return model


def _publisher_registry():
    from adaos.services.root.service import RootDeveloperService

    ctx = require_ctx("sdk.applications")
    owner = getattr(ctx, "authority_context", None) or ctx
    return RootDeveloperService(ctx=owner).artifact_release_repository(role="hub")


def _publisher_channels(application, *, reuse_recent=True):
    from adaos.domain.application import allows_public_application_release
    from adaos.services.applications.public_editions import observe_public_channels, public_catalog_reader, read_public_stable

    if (application.get("visibility") != "public" or not allows_public_application_release(
            application["application_id"], application.get("legacy_project_id"))):
        return {key: {"state": "absent"} for key in ("stable", "prerelease")}
    try:
        registry = _publisher_registry()
        ctx = require_ctx("sdk.applications")
        owner = getattr(ctx, "authority_context", None) or ctx
    except (OSError, RuntimeError, ValueError):
        return {key: {"state": "unavailable"} for key in ("stable", "prerelease")}
    return observe_public_channels(application, registry,
        read_stable=lambda: read_public_stable(application, registry.source_branch,
            read_file=public_catalog_reader(owner, registry.source_branch)),
        scope=(_service().store.state_dir, _local_subnet_ref()), reuse_recent=reuse_recent)


def _publisher_application(application_id: str):
    _admit_active_skill_capability("applications.develop")
    store = _service().store
    app = store.get_application(application_id)
    if app.publisher_ref != _local_subnet_ref():
        raise ValueError("Only the Application publisher can read or change its development source")
    return store, app


def get_edition_facts(application_id: str, *, webspace_id: str = "desktop", history_offset: int = 0,
                      history_limit: int = 20, expected_revision: str | None = None) -> dict:
    """Read versioned edition identities, track membership and local selection."""
    from adaos.services.applications.edition_facts import edition_facts
    from adaos.services.applications.source_alignment import read_basis

    store, app = _publisher_application(application_id)
    lifecycle = get_lifecycle(app.application_id, webspace_id=webspace_id)
    positions = _publisher_edition_positions(app.application_id, lifecycle, require_public=True)
    return edition_facts(app.application_id, webspace_id, positions, lifecycle.get("runtime") or {},
                        basis=read_basis(store.state_dir, app), history_offset=history_offset,
                        history_limit=history_limit, expected_revision=expected_revision)


def _source_alignment(application_id):
    from functools import partial
    from adaos.domain.application import allows_public_application_release
    from adaos.sdk.developer import compositions
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.public_editions import public_catalog_reader, read_public_stable
    from adaos.services.applications.source_alignment import SourceAlignment
    from adaos.services.root.service import RootDeveloperService
    from adaos.services.source_policy import source_policy

    store, app = _publisher_application(application_id)
    ctx = require_ctx("sdk.applications")
    owner = getattr(ctx, "authority_context", None) or ctx
    root = RootDeveloperService(ctx=owner)
    branch = str(source_policy(owner.config)["branch"])

    def published_digest():
        if app.visibility != "public" or not allows_public_application_release(app.application_id, app.legacy_project_id):
            return None
        stable = read_public_stable(app.to_dict(), branch, read_file=public_catalog_reader(owner, branch))
        return stable["release_digest"] if stable else None

    refresh = partial(
        ApplicationRegistryProjection(store.state_dir).refresh_development_manifest,
        parser=compositions._parse_project,
        schema_bytes=compositions._schema_path().read_bytes(),
    )
    return SourceAlignment(
        store, app, root.project_source_sync(),
        published_digest,
        refresh_catalog=refresh,
    )


def plan_source_alignment(application_id: str, release_digest: str) -> dict:
    """Compare DEV with the exact published source and its accepted parent."""
    return _source_alignment(application_id).plan(release_digest)


def apply_source_alignment(application_id: str, release_digest: str, plan_digest: str) -> dict:
    """Resume or apply the reviewed source plan, without selecting or publishing a release."""
    return _source_alignment(application_id).apply(release_digest, plan_digest)


def _publisher_edition_positions(application_id: str, lifecycle: Mapping, *, require_public=False) -> dict:
    from adaos.services.applications.runtime_integrity import observe_development_alpha
    from adaos.services.applications.edition_source import published_parent, release_source_position
    from adaos.services.builder.work_plans import BuilderWorkPlans

    ctx = require_ctx("sdk.applications")
    owner = getattr(ctx, "authority_context", None) or ctx
    store = _service().store
    try:
        app = store.get_application(application_id)
    except FileNotFoundError:
        return {}
    if app.publisher_ref != _local_subnet_ref():
        return {}
    tracks, changes = BuilderWorkPlans(store.state_dir, app.publisher_ref).edition_tracks(application_id)
    positions = {"tracks": tracks, "private_betas": []}
    alpha = observe_development_alpha(owner, app.legacy_project_id)
    if alpha and alpha.get("status") == "mutable_source":
        positions["alpha"] = alpha.get("version")
    observed = _publisher_channels(app.to_dict(), reuse_recent=not require_public)
    if require_public and any(item["state"] == "unavailable" for item in observed.values()):
        raise ValueError("Public release channels could not be verified. Reconnect to the registry and refresh editions")
    stable = observed["stable"].get("release")
    if stable:
        digest = stable["release_digest"]
        positions.update(stable=stable["version"], digest=digest, parent=published_parent(store, app, digest),
                         stable_source={"source_commit": stable["source_commit"]})
        try:
            release = store.get_release(application_id, digest)
        except FileNotFoundError:
            pass
        else:
            if release.accepted_candidate_id:
                positions["stable_source"].update(release_source_position(store, app, digest, release.accepted_candidate_id, changes))
    beta = observed["prerelease"].get("release")
    if beta and beta["release_digest"] != positions.get("digest"):
        positions["public_beta"] = beta
    private = list(lifecycle.get("retained_betas") or [])
    runtime = lifecycle.get("runtime") or {}
    candidate = lifecycle.get("candidate") or {}
    if runtime.get("source") == "local_trial" and runtime.get("release_digest") == candidate.get("release_digest"):
        private.append({**candidate, "version": runtime.get("version"), "available_at": candidate.get("created_at")})
    private.sort(key=lambda beta: (str(beta.get("available_at") or ""), str(beta.get("candidate_id") or "")), reverse=True)
    seen = set()
    for beta in private:
        digest, identity = beta.get("release_digest"), beta.get("candidate_id")
        if not digest or not identity or not beta.get("version") or digest == positions.get("digest") or digest in seen:
            continue
        seen.add(digest)
        positions["private_betas"].append({"version": beta["version"], "release_digest": digest,
            "candidate_id": identity, "availability": beta.get("availability"),
            **release_source_position(store, app, digest, identity, changes)})
    return positions


@public_contract(
    capabilities=("applications.read",), effects=("root_control_plane_read",),
    errors=("registry_resync_required", "registry_read_unsupported", "application_registry_unavailable",
            "invalid_request", "not_found", "forbidden"),
    boundedness={"kind": "single_result"}, pagination={"supported": False, "arguments": []},
    stability="experimental", since="1.5.0",
    runtime_support={"registry_read_profile": cbs_summary_read_profile(), "registry_operation": "get"},
)
def read_application_cbs_summary(
    application_id: Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}],
    *, read: RegistryReadInput = _DEFAULT_REGISTRY_READ,
) -> ApplicationCBSReadEnvelope:
    """Read one current Application's five CBS stages and bounded evidence state."""
    return _call_application_registry_tool("applications.observe_cbs", arguments={
        "application_id": application_id, "read": _registry_read_payload(read),
    })


@public_contract(
    capabilities=("applications.read",), effects=("root_control_plane_read",),
    errors=("registry_resync_required", "registry_read_unsupported", "application_registry_unavailable",
            "invalid_request", "not_found", "forbidden"),
    boundedness={"kind": "single_result"}, pagination={"supported": False, "arguments": []},
    stability="experimental", since="1.5.0",
    runtime_support={"registry_read_profile": release_tool_interface_read_profile(), "registry_operation": "get"},
)
def read_application_tool_interface(
    application_id: Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}],
    release_digest: _ToolInterfaceDigest, component_ref: _ToolInterfaceComponent, tool_name: _ToolInterfaceName,
    *, read: RegistryReadInput = _DEFAULT_REGISTRY_READ,
) -> ApplicationToolInterfaceEnvelope:
    """Observe the schema and policy identities for one tool in an exact release."""
    return _call_application_registry_tool("applications.observe_tool_interface", arguments={
        "application_id": application_id, "release_digest": release_digest, "component_ref": component_ref,
        "tool_name": tool_name, "read": _registry_read_payload(read),
    })


@public_contract(
    capabilities=("applications.read",), effects=("root_control_plane_read",),
    errors=("registry_resync_required", "registry_read_unsupported", "application_registry_unavailable",
            "invalid_request", "not_found", "forbidden"),
    boundedness={"kind": "bounded_page", "maximum_items": MAX_REGISTRY_PAGE_ITEMS},
    pagination={"supported": True, "arguments": ["limit", "cursor"], "cursor": "opaque"},
    stability="experimental", since="1.5.0",
    runtime_support={"registry_read_profile": cbs_requirements_read_profile(), "registry_operation": "query"},
)
def list_application_cbs_requirements(
    application_id: Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}],
    release_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}],
    *, limit: Annotated[int, {"minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}] = DEFAULT_REGISTRY_PAGE_ITEMS,
    cursor: Annotated[str, {"minLength": 1, "maxLength": MAX_REGISTRY_CURSOR_LENGTH}] | None = None,
    read: RegistryReadInput = _DEFAULT_REGISTRY_READ,
) -> ApplicationCBSRequirementPageEnvelope:
    """Explain the exact selected release requirements and their selected capability contracts."""
    arguments = {"application_id": application_id, "release_digest": release_digest, "limit": limit,
                 "read": _registry_read_payload(read)}
    if cursor is not None:
        arguments["cursor"] = cursor
    return _call_application_registry_tool("applications.list_cbs_requirements", arguments=arguments)


@public_contract(
    capabilities=("applications.read",), effects=("root_control_plane_read",),
    errors=("registry_resync_required", "registry_read_unsupported", "application_registry_unavailable",
            "invalid_request", "not_found", "forbidden"),
    boundedness={"kind": "bounded_page", "maximum_items": MAX_REGISTRY_PAGE_ITEMS},
    pagination={"supported": True, "arguments": ["limit", "cursor"], "cursor": "opaque"},
    stability="experimental", since="1.5.0",
    runtime_support={"registry_read_profile": cbs_requirement_contracts_read_profile(), "registry_operation": "query"},
)
def list_application_cbs_requirement_contracts(
    application_id: Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}],
    release_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}],
    requirement_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}],
    *, limit: Annotated[int, {"minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}] = DEFAULT_REGISTRY_PAGE_ITEMS,
    cursor: Annotated[str, {"minLength": 1, "maxLength": MAX_REGISTRY_CURSOR_LENGTH}] | None = None,
    read: RegistryReadInput = _DEFAULT_REGISTRY_READ,
) -> ApplicationCBSRequirementContractPageEnvelope:
    """Read the exact portable contracts chosen for one selected release requirement."""
    arguments = {"application_id": application_id, "release_digest": release_digest,
                 "requirement_digest": requirement_digest, "limit": limit, "read": _registry_read_payload(read)}
    if cursor is not None:
        arguments["cursor"] = cursor
    return _call_application_registry_tool("applications.list_cbs_requirement_contracts", arguments=arguments)


@public_contract(
    capabilities=(DEVELOPMENT_CBS_CAPABILITY,), effects=("root_control_plane_read",),
    errors=("registry_resync_required", "registry_read_unsupported", "application_registry_unavailable",
            "invalid_request", "not_found", "forbidden"),
    boundedness={"kind": "bounded_page", "maximum_items": MAX_REGISTRY_PAGE_ITEMS},
    pagination={"supported": True, "arguments": ["limit", "cursor"], "cursor": "opaque"},
    stability="experimental", since="1.5.0",
    runtime_support={"registry_read_profile": development_cbs_read_profile(), "registry_operation": "query"},
)
def list_development_cbs_requirements(
    *,
    project_id: Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}] | None = None,
    capability_ref: Annotated[str, {"minLength": 12, "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH}] | None = None,
    source_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}] | None = None,
    limit: Annotated[int, {"minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}] = DEFAULT_REGISTRY_PAGE_ITEMS,
    cursor: Annotated[str, {"minLength": 1, "maxLength": MAX_REGISTRY_CURSOR_LENGTH}] | None = None,
    read: RegistryReadInput = _DEFAULT_REGISTRY_READ,
) -> DevelopmentCBSPageEnvelope:
    """Read portable local DEV requirements by Project or reverse capability reference."""
    arguments = {key: value for key, value in {
        "project_id": project_id, "capability_ref": capability_ref, "source_digest": source_digest, "cursor": cursor,
    }.items() if value is not None}
    return call_skill_registry_tool(
        DEVELOPMENT_CBS_TOOL, arguments={**arguments, "limit": limit, "read": _registry_read_payload(read)},
        capability=DEVELOPMENT_CBS_CAPABILITY, capability_profile="BuilderDeveloper", context_name="sdk.applications",
        context_loader=require_ctx, capability_checker=require_skill_capability,
    )


@public_contract(
    capabilities=("applications.read",), effects=("root_control_plane_read",),
    errors=("registry_resync_required", "registry_read_unsupported", "application_registry_unavailable",
            "invalid_request", "forbidden"),
    boundedness={"kind": "bounded_page", "maximum_items": MAX_REGISTRY_PAGE_ITEMS},
    pagination={"supported": True, "arguments": ["limit", "cursor"], "cursor": "opaque"},
    stability="experimental", since="1.5.0",
    runtime_support={"registry_read_profile": package_impact_read_profile(), "registry_operation": "query"},
)
def list_application_package_impact(
    component_ref: Annotated[str, {"pattern": PACKAGE_IMPACT_COMPONENT_PATTERN, "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH}],
    package_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}],
    *, limit: Annotated[int, {"minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}] = DEFAULT_REGISTRY_PAGE_ITEMS,
    cursor: Annotated[str, {"minLength": 1, "maxLength": MAX_REGISTRY_CURSOR_LENGTH}] | None = None,
    read: RegistryReadInput = _DEFAULT_REGISTRY_READ,
) -> ApplicationPackageImpactEnvelope:
    """List installed Applications that deliver or depend on the exact component package."""
    arguments = {"component_ref": component_ref, "package_digest": package_digest, "limit": limit,
                 "read": _registry_read_payload(read)}
    if cursor is not None:
        arguments["cursor"] = cursor
    return _call_application_registry_tool("applications.list_package_impact", arguments=arguments)


@public_contract(
    capabilities=("applications.read",), effects=("root_control_plane_read",),
    errors=("registry_resync_required", "registry_read_unsupported", "application_registry_unavailable",
            "invalid_request", "forbidden"),
    boundedness={"kind": "bounded_page", "maximum_items": MAX_REGISTRY_PAGE_ITEMS},
    pagination={"supported": True, "arguments": ["limit", "cursor"], "cursor": "opaque"},
    stability="experimental", since="1.5.0",
    runtime_support={"registry_read_profile": cbs_dependency_impact_read_profile(), "registry_operation": "query"},
)
def list_application_cbs_dependency_impact(
    dependency_kind: CBSDependencyKind,
    dependency_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}],
    *, assessment_ref: CBSAssessmentRef | None = None,
    limit: Annotated[int, {"minimum": 1, "maximum": MAX_REGISTRY_PAGE_ITEMS}] = DEFAULT_REGISTRY_PAGE_ITEMS,
    cursor: Annotated[str, {"minLength": 1, "maxLength": MAX_REGISTRY_CURSOR_LENGTH}] | None = None,
    read: RegistryReadInput = _DEFAULT_REGISTRY_READ,
) -> ApplicationCBSDependencyImpactEnvelope:
    """List installed releases referencing a committed CBS revision, with an optional stable assessment reference."""
    arguments = {"dependency_kind": dependency_kind, "dependency_digest": dependency_digest, "limit": limit,
                 "read": _registry_read_payload(read)}
    if assessment_ref is not None:
        arguments["assessment_ref"] = assessment_ref
    if cursor is not None:
        arguments["cursor"] = cursor
    return _call_application_registry_tool("applications.list_cbs_dependency_impact", arguments=arguments)


def _get_application_cbs_dependency_impact_page(
    kind: str, digest: str, *, offset: int, limit: int, assessment_ref: str | None = None,
):
    from adaos.services.applications.registry_cbs_dependencies import observe_installed_cbs_impact

    ctx = require_ctx("sdk.applications.cbs")
    owner = getattr(ctx, "authority_context", None) or ctx
    return observe_installed_cbs_impact(_state_dir(), Path(owner.paths.workspace_dir()), kind, digest,
                                        offset=offset, limit=limit, assessment_ref=assessment_ref, require_prepared=True)


def _get_application_cbs_summary(application_id: str) -> dict[str, Any]:
    """Addressed owner read after admission by the Application Registry provider."""
    from adaos.services.applications.cbs_browser import observe_cbs_browser_summary

    ctx = require_ctx("sdk.applications.cbs")
    owner = getattr(ctx, "authority_context", None) or ctx
    return observe_cbs_browser_summary(owner, _service().store, application_id)


def _get_application_cbs_requirement_page(application_id: str, *, release_digest: str, offset: int, limit: int) -> dict[str, Any]:
    from adaos.services.applications.cbs_browser import observe_cbs_browser_requirements

    ctx = require_ctx("sdk.applications.cbs")
    owner = getattr(ctx, "authority_context", None) or ctx
    return observe_cbs_browser_requirements(owner, _service().store, application_id,
                                            release_digest=release_digest, offset=offset, limit=limit)


def _get_application_cbs_requirement_contract_page(
    application_id: str, *, release_digest: str, requirement_digest: str, offset: int, limit: int,
) -> dict[str, Any]:
    from adaos.services.applications.cbs_browser import observe_cbs_requirement_contracts

    ctx = require_ctx("sdk.applications.cbs")
    owner = getattr(ctx, "authority_context", None) or ctx
    return observe_cbs_requirement_contracts(
        owner, _service().store, application_id, release_digest=release_digest, requirement_digest=requirement_digest,
        offset=offset, limit=limit,
    )


def get_application(
    application_id: str, *, webspace_id: str | None = None, view: str = "full"
) -> dict[str, Any]:
    token = str(application_id or "").strip()
    if view not in {"full", "dashboard", "summary"}:
        raise ValueError("view must be full, dashboard or summary")
    if view in {"summary", "dashboard"}:
        from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

        page = _indexed_summary_page(
            installed_only=False, catalog_only=False, available_only=False, include_projects=True,
            owner_application_id=None, query=None, offset=0, limit=1,
            webspace_id=webspace_id, exact_application_id=token,
            include_workspace_compatibility=False,
        )
        if view == "summary":
            if page is None:
                raise NavigationProjectionUnavailable("registry_profile_unprepared")
            if not page.models:
                raise FileNotFoundError(f"Application not found: {token}")
            return {**page.models[0], "view": "summary"}

        # Versions and the header do not need the complete development journal,
        # managed-project inventory, CBS history, access or setup diagnostics.
        if page is not None and page.models:
            model = page.models[0]
        else:
            # Older Workspace Projects keep their explicit compatibility view.
            # A ready Application address uses the prepared summary above.
            models = (_application_models(installed_only=False, application_id=token, summary=True) if page is None
                      else _workspace_project_read_models((), application_id=token))
            item = next((row for row in models if row["application"]["application_id"] == token), None)
            if item is None:
                raise FileNotFoundError(f"Application not found: {token}")
            model = _enrich_application_models([item], development={}, webspace_id=webspace_id, compact=True)[0]
        for field, release_digest in (
            ("installed_release", (model.get("installation") or {}).get("installed_release_digest")),
            ("prerelease_release", (model.get("channels") or {}).get("prerelease")),
        ):
            if release_digest and not model.get(field):
                model[field] = _service().store.get_release_summary(token, release_digest)
        model = _with_application_runtime_facts(model, token, webspace_id)
        alpha = (model.get("runtime_revisions") or {}).get("alpha") or {}
        metadata = (model.get("application") or {}).get("metadata") or {}
        publisher_ref = (model.get("application") or {}).get("publisher_ref")
        owns_alpha = bool(alpha and publisher_ref and publisher_ref == _local_subnet_ref())
        model["readme"] = str(metadata.get("readme") or (alpha.get("readme") if owns_alpha else "") or "")[:32768]
        if owns_alpha:
            kind, _, identifier = str(alpha.get("primary_ref") or "").partition(":")
            model["local_development"] = {
                "exists": True, "version": alpha.get("version"), "updated_at": alpha.get("updated_at"),
                "builder": {"selected_object_type": kind, "selected_object_id": identifier},
            }
        if page is not None and page.models and not ApplicationRegistryProjection(_state_dir()).navigation.catalog_cut_current(
            page.generation, epoch_id=page.epoch_id, exact_application_id=token,
        ):
            raise NavigationProjectionUnavailable("catalog_changed_during_read")
        model["view"] = "dashboard"
        return model
    for item in _application_models(
        installed_only=False,
        application_id=token,
    ):
        if item["application"]["application_id"] == token:
            model = _enrich_application_models(
                [item],
                development=_local_development_index(application_id=token),
                webspace_id=webspace_id,
            )[0]
            model = _with_application_runtime_facts(model, token, webspace_id)
            local = (
                dict(model.get("local_development"))
                if isinstance(model.get("local_development"), Mapping)
                else {}
            )
            builder = (
                dict(local.get("builder"))
                if isinstance(local.get("builder"), Mapping)
                else {}
            )
            object_type = str(builder.get("selected_object_type") or "").strip()
            object_id = str(builder.get("selected_object_id") or "").strip()
            compatibility_application_ref = (
                f"{object_type}:{object_id}"
                if object_type in {"scenario", "skill"} and object_id
                else f"application:{token}"
            )
            from adaos.sdk.core.errors import SdkRuntimeNotInitialized

            try:
                state_dir = _state_dir()
                # The full model already observes the Application-wide edition.
                # An unplaced Beta still owns that edition on a new Workspace.
                edition = model.get("selected_edition")
                selection_value = dict(edition) if isinstance(edition, Mapping) else None
                if "selected_edition" not in model:
                    try:
                        selection_value = _service().store.get_runtime_selection(
                            str(webspace_id or "desktop"), token,
                        ).to_dict()
                    except FileNotFoundError:
                        pass
                if selection_value is None:
                    installation = (
                        dict(model.get("installation") or {})
                        if isinstance(model.get("installation"), Mapping)
                        else {}
                    )
                    selection_value = (
                        {
                            "schema": "adaos.application.stable_installation_projection.v1",
                            "webspace_id": str(webspace_id or "desktop"),
                            "application_id": token,
                            "source": "stable_installation",
                            "release_digest": installation.get(
                                "installed_release_digest"
                            ),
                            "revision": installation.get("revision"),
                        }
                        if installation.get("status") == "active"
                        and installation.get("installed_release_digest")
                        else None
                    )
                from adaos.services.applications.cbs import ApplicationCBSService
                from adaos.services.artifact_pipeline.trial_activation import (
                    load_workspace_lock,
                )

                cbs = ApplicationCBSService(state_dir)
                workspace_lock = load_workspace_lock(
                    Path(require_ctx("sdk.applications").paths.workspace_dir())
                    / ".adaos"
                    / "workspace.lock.json"
                )
                lifecycle = model.get("lifecycle")
                runtime_admission = lifecycle.get("runtime") if isinstance(lifecycle, Mapping) else None
                if not isinstance(runtime_admission, Mapping):
                    runtime_admission = (
                        {"admission": "unavailable", "reason": "RuntimeObservationUnavailable"}
                        if isinstance(lifecycle, Mapping) and lifecycle.get("freshness") == "unavailable" else None
                    )
                model["cbs_lifecycle"] = cbs.lifecycle_projection(
                    f"application:{token}",
                    compatibility_application_ref=compatibility_application_ref,
                    runtime_selection=selection_value,
                    runtime_admission=runtime_admission,
                    local_development=local,
                    workspace_lock=workspace_lock,
                )
            except SdkRuntimeNotInitialized:
                # Lightweight SDK contract tests may deliberately replace the
                # Application store without bootstrapping an AgentContext.
                pass
            return model
    raise FileNotFoundError(f"Application not found: {token}")


@observe_read("application_components")
def list_application_components(
    application_id: str, *, webspace_id: str | None = None
) -> list[dict[str, Any]]:
    """Return the bounded component and placement projection for one Application."""

    token = str(application_id or "").strip()
    with read_phase("application_model"):
        try:
            (model,) = _service().list_catalog_models_for_ids(
                (token,), subscriber_subnet_ref=_local_subnet_ref(), summary=False, include_operations=False,
            )
        except FileNotFoundError:
            projects = _workspace_project_read_models((), application_id=token)
            if not projects:
                raise FileNotFoundError(f"Application not found: {token}") from None
            model = projects[0]
            model["active_release"] = _active_release_for_webspace(model, webspace_id=webspace_id) or None
        else:
            model["active_release"] = _active_release_for_webspace(model, webspace_id=webspace_id) or None
            for field in ("active_release", "installed_release", "marketplace_release"):
                if isinstance(release := model.get(field), Mapping):
                    model[field] = _release_read_model(release)
    with read_phase("deployment"):
        model["execution_placement"] = _execution_placement_index([token]).get(
            token, _empty_execution_placement(token, status="not_materialized", managed=False, partial=False),
        )
    return _application_component_inventory(model)


def _get_application_tool_interface(address: ReleaseToolInterfaceAddress) -> dict[str, Any]:
    return _service().store.get_release_tool_interface(
        ApplicationReleaseExpectation(address.application_id, address.release_digest),
        component_ref=address.component_ref, tool_name=address.tool_name,
    )


def get_component_application_owner_index(
    component_refs: Iterable[str],
) -> dict[str, list[dict[str, str]]]:
    """Find the current Application owners of the requested installed components."""

    requested = {
        str(component_ref or "").strip()
        for component_ref in component_refs
        if str(component_ref or "").strip()
    }
    if not requested:
        return {}
    service = _service()
    references = service.component_references(component_refs=requested).get("components") or {}
    applications: dict[str, dict[str, str] | None] = {}
    result: dict[str, list[dict[str, str]]] = {}
    for reference in requested:
        owners: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in references.get(reference) or ():
            if not isinstance(item, Mapping):
                continue
            application_id = str(item.get("application_id") or "").strip()
            if not application_id or application_id in seen:
                continue
            if application_id not in applications:
                try:
                    application = service.store.get_application(application_id)
                except FileNotFoundError:
                    applications[application_id] = None
                else:
                    display = dict(application.display or {})
                    applications[application_id] = {
                        "application_id": application.application_id,
                        "title": str(display.get("title") or application.application_id),
                    }
            owner = applications[application_id]
            if owner is not None:
                owners.append(dict(owner))
                seen.add(application_id)
        owners.sort(key=lambda value: (value["title"].casefold(), value["application_id"]))
        result[reference] = owners
    return result


def get_component_application_owners(component_ref: str) -> list[dict[str, str]]:
    """Project one installed component to its owning Applications cheaply."""

    reference = str(component_ref or "").strip()
    if not reference:
        return []
    return get_component_application_owner_index((reference,)).get(reference, [])


def _application_placement_target(application_id: str, *, webspace_id: str | None) -> dict[str, Any]:
    """Read release/placement authorities, not Home, Builder, CBS or lifecycle."""
    with read_phase("application_model"):
        try:
            model = _application_read_model(_service().get_management_target(
                application_id, webspace_id=str(webspace_id or "desktop"),
            ))
        except FileNotFoundError:
            # Preserve the legacy Workspace-only surface without expanding
            # unrelated management projections for an aggregate-backed app.
            models = _workspace_project_read_models((), application_id=application_id)
            if not models:
                raise
            model = models[0]
        model["active_release"] = _active_release_for_webspace(model, webspace_id=webspace_id)
    with read_phase("deployment"):
        model["execution_placement"] = _execution_placement_index([application_id]).get(
            application_id, _empty_execution_placement(application_id, status="not_materialized", managed=False, partial=False),
        )
    model["component_inventory"] = _application_component_inventory(model)
    return model


@observe_read("application_placements")
def list_application_placements(
    application_id: str, *, webspace_id: str | None = None
) -> list[dict[str, Any]]:
    """Return desired and observed execution as bounded node-level rows."""

    model = _application_placement_target(application_id, webspace_id=webspace_id)
    return _application_placement_rows(model)


def _application_placement_rows(model: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Project one already observed placement; do not re-enter full app detail."""
    placement = model.get("execution_placement") or {}
    observation_partial = bool(placement.get("partial")) or placement.get("status") == "unavailable"
    desired = {
        str(item.get("component_ref") or ""): dict(item)
        for item in placement.get("desired") or ()
        if isinstance(item, Mapping) and str(item.get("component_ref") or "")
    }
    observed_by_component: dict[str, list[dict[str, Any]]] = {}
    for item in placement.get("observed") or ():
        if not isinstance(item, Mapping):
            continue
        component_ref = str(item.get("component_ref") or "")
        if component_ref:
            observed_by_component.setdefault(component_ref, []).append(dict(item))

    rows: list[dict[str, Any]] = []
    component_refs = sorted({*desired, *observed_by_component})
    for component_ref in component_refs:
        plan = desired.get(component_ref, {})
        mode = str(plan.get("mode") or "unmanaged")
        if mode == "disabled":
            rows.append(
                {
                    "placement_id": f"{component_ref}@disabled",
                    "component_ref": component_ref,
                    "node_id": None,
                    "desired": False,
                    "desired_mode": mode,
                    "runtime_status": "disabled",
                    "sync_status": "disabled",
                    "status_icon": "remove-circle-outline",
                    "status_color": "medium",
                    "status_tooltip": "Component is explicitly uninstalled.",
                    "generation": None,
                    "updated_at": placement.get("updated_at"),
                    "deployment_id": placement.get("deployment_id"),
                    "deployment_revision": placement.get("revision"),
                }
            )
            continue
        selected_nodes = {
            str(value or "").strip()
            for value in plan.get("selected_node_ids") or ()
            if str(value or "").strip()
        }
        actual = observed_by_component.get(component_ref, [])
        observed_nodes: set[str] = set()
        for item in actual:
            node_id = str(item.get("node_id") or "").strip()
            if node_id:
                observed_nodes.add(node_id)
            desired_here = bool(plan) and (
                not selected_nodes or node_id in selected_nodes
            )
            runtime_status = str(item.get("status") or "unknown").strip().lower()
            release_matches = not placement.get("release_digest") or item.get("release_digest") == placement["release_digest"]
            if desired_here and runtime_status == "active" and release_matches:
                sync_status, icon, color = (
                    "synced",
                    "checkmark-circle-outline",
                    "success",
                )
            elif desired_here:
                sync_status, icon, color = (
                    "degraded",
                    "alert-circle-outline",
                    "danger",
                )
            else:
                sync_status, icon, color = (
                    "unmanaged",
                    "help-circle-outline",
                    "medium",
                )
            rows.append(
                {
                    "placement_id": f"{component_ref}@{node_id or 'unknown'}",
                    "component_ref": component_ref,
                    "node_id": node_id or None,
                    "desired": desired_here,
                    "desired_mode": mode,
                    "runtime_status": runtime_status,
                    "sync_status": sync_status,
                    "status_icon": icon,
                    "status_color": color,
                    "status_tooltip": (
                        f"Desired and observed state are synchronized on {node_id}."
                        if sync_status == "synced"
                        else (
                            (f"Observed instance on {node_id} uses a different release."
                             if not release_matches else f"Desired state is not ready on {node_id}.")
                            if desired_here
                            else f"Observed placement on {node_id} is not in desired state."
                        )
                    ),
                    "generation": item.get("generation"),
                    **({"activation_id": item["activation_id"], "release_digest": item.get("release_digest"),
                        "package_digest": item.get("package_digest")} if item.get("activation_id") else {}),
                    "updated_at": item.get("updated_at"),
                    "deployment_id": placement.get("deployment_id"),
                    "deployment_revision": placement.get("revision"),
                }
            )

        for node_id in sorted(selected_nodes - observed_nodes):
            rows.append(
                {
                    "placement_id": f"{component_ref}@{node_id}",
                    "component_ref": component_ref,
                    "node_id": node_id,
                    "desired": True,
                    "desired_mode": mode,
                    "runtime_status": "unknown" if observation_partial else "not_observed",
                    "sync_status": "unknown" if observation_partial else "missing",
                    "status_icon": "help-circle-outline" if observation_partial else "warning-outline",
                    "status_color": "medium" if observation_partial else "warning",
                    "status_tooltip": ("Placement observation is incomplete." if observation_partial
                                       else f"Desired placement on {node_id} is not observed."),
                    "generation": None,
                    "updated_at": None,
                    "deployment_id": placement.get("deployment_id"),
                    "deployment_revision": placement.get("revision"),
                }
            )

        if plan and not actual and not selected_nodes:
            rows.append(
                {
                    "placement_id": f"{component_ref}@unassigned",
                    "component_ref": component_ref,
                    "node_id": None,
                    "desired": True,
                    "desired_mode": mode,
                    "runtime_status": "unknown" if observation_partial else "not_observed",
                    "sync_status": "unknown" if observation_partial else "pending",
                    "status_icon": "help-circle-outline" if observation_partial else "time-outline",
                    "status_color": "medium" if observation_partial else "warning",
                    "status_tooltip": ("Placement observation is incomplete." if observation_partial
                                       else "Desired placement has no observed runtime instance."),
                    "generation": None,
                    "updated_at": None,
                    "deployment_id": placement.get("deployment_id"),
                    "deployment_revision": placement.get("revision"),
                }
            )

    rows.sort(
        key=lambda item: (
            str(item.get("component_ref") or "").casefold(),
            str(item.get("node_id") or ""),
        )
    )
    return rows[:500]


@observe_read("application_placement_options")
def get_application_placement_options(
    application_id: str,
    *,
    component_ref: str | None = None,
    webspace_id: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Return exact placement revision plus bounded eligible node choices."""

    model = _application_placement_target(application_id, webspace_id=webspace_id)
    placement = model.get("execution_placement") or {}
    selected_component = str(component_ref or "").strip() or None
    candidates: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    truncated = bool(placement.get("partial"))
    if selected_component:
        components = {
            str(item.get("component_ref") or ""): dict(item)
            for item in model.get("component_inventory") or ()
            if isinstance(item, Mapping)
        }
        if selected_component not in components:
            raise ValueError("component_ref is absent from the installed release")
        provider = getattr(_service().executor, "placement_options", None)
        if not callable(provider):
            raise RuntimeError("Application placement option provider is unavailable")
        recommendation = provider(
            application_id,
            selected_component,
            limit=max(1, min(int(limit), 100)),
        )
        candidates = [
            {
                "node_id": str(item.get("node_id") or ""),
                "score": int(item.get("score") or 0),
                "already_active": bool(item.get("already_active")),
                "architecture": str(item.get("architecture") or ""),
                "runtime_version": str(item.get("runtime_version") or ""),
                "labels": dict(item.get("labels") or {}),
                "headroom": dict(item.get("headroom") or {}),
                "reasons": [str(value) for value in item.get("reasons") or ()],
            }
            for item in recommendation.get("candidates") or ()
            if isinstance(item, Mapping) and str(item.get("node_id") or "").strip()
        ]
        rejected = [
            {
                "node_id": str(item.get("node_id") or ""),
                "reason": str(item.get("reason") or "ineligible"),
            }
            for item in recommendation.get("rejected") or ()
            if isinstance(item, Mapping) and str(item.get("node_id") or "").strip()
        ]
        truncated = truncated or bool(recommendation.get("truncated"))
    return {
        "schema": "adaos.application.placement_options.v1",
        "application_id": str(application_id),
        "deployment_id": placement.get("deployment_id"),
        "expected_revision": int(placement.get("revision") or 0),
        "component_ref": selected_component,
        "placements": _application_placement_rows(model),
        "eligible_nodes": candidates,
        "rejected_nodes": rejected,
        "truncated": truncated,
    }


def _application_setup_target(
    application_id: str,
    *,
    release_digest: str | None = None,
    webspace_id: str | None = None,
) -> tuple[dict[str, Any], Any, str]:
    # Setup needs the release, installation state, runtime selection and
    # placement only.  Reusing the full Applications detail projection here
    # also expands local development, Home and CBS lifecycle state.  During an
    # auto-update those unrelated authorities can be busy long enough for the
    # read-only setup panel to time out.
    model = _application_read_model(
        _service().get_management_target(
            application_id,
            webspace_id=str(webspace_id or "desktop"),
        )
    )
    model["execution_placement"] = _execution_placement_index(
        [application_id]
    ).get(
        application_id,
        _empty_execution_placement(
            application_id,
            status="not_materialized",
            managed=False,
            partial=False,
        ),
    )
    selection = (model.get("management_runtime_selection") if "management_runtime_selection" in model
                 else get_runtime_selection(str(webspace_id or "desktop"), application_id))
    model["_setup_runtime_selection"] = selection
    selected_digest = str(release_digest or "").strip()
    if not selected_digest and isinstance(selection, Mapping):
        selected_digest = str(selection.get("release_digest") or "").strip()
    if not selected_digest:
        for field in (
            "active_release",
            "installed_release",
            "marketplace_release",
        ):
            candidate = model.get(field)
            if (
                isinstance(candidate, Mapping)
                and str(candidate.get("release_digest") or "").strip()
            ):
                selected_digest = str(candidate["release_digest"]).strip()
                break
    if not selected_digest:
        raise FileNotFoundError(
            f"Application has no setup-capable release: {application_id}"
        )
    release = _service().store.get_release(application_id, selected_digest)
    channel = (
        "beta"
        if str((selection or {}).get("runtime_root_ref") or "").startswith("trial:")
        or str(release.lifecycle or "").lower() in {"candidate", "trial"}
        else "stable"
    )
    return model, release, channel


def _setup_configuration_rows(
    application_id: str,
    release: Any,
    *,
    channel: str,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, list[str]]]:
    contract = release.setup_contract
    if contract is None:
        return [], {}, {}
    rows: list[dict[str, Any]] = []
    values_by_component: dict[str, dict[str, Any]] = {}
    credential_presence: dict[str, list[str]] = {}
    for component in contract.payload.get("components") or ():
        component_ref = str(component.get("component_ref") or "")
        store = ApplicationConfigurationStore(
            _state_dir(), application_id, component_ref
        )
        record = store.read()
        selected = None
        if channel == "beta" and (record.get("beta") or {}).get("active"):
            selected = record.get("beta")
        elif channel == "stable":
            selected = record.get("stable")
        settings = component.get("settings") or {}
        defaults = deepcopy(dict(settings.get("defaults") or {}))
        values = deepcopy(dict((selected or {}).get("values") or defaults))
        credentials = dict((selected or {}).get("credentials") or {})
        values_by_component[component_ref] = values
        credential_presence[component_ref] = sorted(credentials)
        rows.append(
            {
                "component_ref": component_ref,
                "revision": int(record.get("revision") or 0),
                "channel": channel,
                "values": values,
                "credential_presence": [
                    {
                        "slot": str(item.get("slot") or ""),
                        "present": str(item.get("slot") or "") in credentials,
                    }
                    for item in component.get("credentials") or ()
                ],
            }
        )
    return rows, values_by_component, credential_presence


def _setup_form_field(
    field_id: str,
    declaration: Mapping[str, Any],
    *,
    required: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    """Project the supported JSON Schema subset into the public WebUI form ABI."""

    raw_types = declaration.get("type")
    if isinstance(raw_types, str):
        types = [raw_types]
    elif isinstance(raw_types, Sequence) and not isinstance(
        raw_types, (str, bytes, bytearray)
    ):
        types = [str(item) for item in raw_types if str(item) != "null"]
    else:
        types = []
    enum = list(declaration.get("enum") or ())
    field_type: str
    if enum:
        field_type = "dropdown"
    elif types == ["boolean"]:
        field_type = "toggle"
    elif types == ["integer"]:
        field_type = "integer"
    elif types == ["number"]:
        field_type = "number"
    elif (
        types == ["array"] and (declaration.get("items") or {}).get("type") == "string"
    ):
        field_type = "tagInput"
    elif not types or types == ["string"]:
        field_type = {
            "email": "email",
            "uri": "url",
            "url": "url",
            "date": "date",
            "time": "time",
            "date-time": "dateTime",
        }.get(str(declaration.get("format") or ""), "shortText")
    else:
        return None, f"unsupported_type:{','.join(types) or 'unspecified'}"
    field: dict[str, Any] = {
        "id": str(field_id),
        "type": field_type,
        "label": str(declaration.get("title") or field_id.replace("_", " ")).strip(),
        "required": bool(required),
    }
    description = str(declaration.get("description") or "").strip()
    if description:
        field["helpText"] = description
    if enum:
        enum_labels = declaration.get("x-enum-labels")
        enum_labels = (
            list(enum_labels)
            if isinstance(enum_labels, Sequence)
            and not isinstance(enum_labels, (str, bytes, bytearray))
            else []
        )
        field["options"] = [
            {
                "value": value,
                "label": str(enum_labels[index] if index < len(enum_labels) else value),
            }
            for index, value in enumerate(enum)
        ]
    for source, target in (
        ("minimum", "min"),
        ("maximum", "max"),
        ("minLength", "minLength"),
        ("maxLength", "maxLength"),
        ("pattern", "pattern"),
    ):
        if declaration.get(source) is not None:
            field[target] = declaration[source]
    if declaration.get("default") is not None:
        field["defaultValue"] = deepcopy(declaration["default"])
    return field, None


def _setup_form_editors(
    application_id: str,
    release_digest: str,
    contract: Any,
    configuration: Sequence[Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Build secret-free dynamic editors while keeping mutation actions UI-owned."""

    state_by_component = {
        str(item.get("component_ref") or ""): item for item in configuration
    }
    settings_editors: list[dict[str, Any]] = []
    credential_editors: list[dict[str, Any]] = []
    for component in contract.payload.get("components") or ():
        component_ref = str(component.get("component_ref") or "")
        current = state_by_component.get(component_ref, {})
        settings = dict(component.get("settings") or {})
        schema = dict(settings.get("schema") or {})
        required = {str(item) for item in schema.get("required") or ()}
        fields: list[dict[str, Any]] = []
        unsupported: list[dict[str, str]] = []
        for field_id, declaration in (schema.get("properties") or {}).items():
            if not isinstance(declaration, Mapping):
                unsupported.append(
                    {"field_id": str(field_id), "reason": "invalid_schema_property"}
                )
                continue
            field, reason = _setup_form_field(
                str(field_id),
                declaration,
                required=str(field_id) in required,
            )
            if field is None:
                unsupported.append(
                    {"field_id": str(field_id), "reason": str(reason or "unsupported")}
                )
            else:
                fields.append(field)
        revision = int(current.get("revision") or 0)
        settings_editors.append(
            {
                "id": component_ref,
                "application_id": application_id,
                "release_digest": release_digest,
                "component_ref": component_ref,
                "expected_revision": revision,
                "fields": fields,
                "values": deepcopy(dict(current.get("values") or {})),
                "supported": not unsupported,
                "unsupported_fields": unsupported,
            }
        )
        presence = {
            str(item.get("slot") or ""): bool(item.get("present"))
            for item in current.get("credential_presence") or ()
        }
        for credential in component.get("credentials") or ():
            slot = str(credential.get("slot") or "")
            credential_editors.append(
                {
                    "id": f"{component_ref}#{slot}",
                    "application_id": application_id,
                    "release_digest": release_digest,
                    "component_ref": component_ref,
                    "slot": slot,
                    "expected_revision": revision,
                    "present": bool(presence.get(slot)),
                    "required": bool(credential.get("required")),
                    "fields": [
                        {
                            "id": "value",
                            "type": "password",
                            "label": str(credential.get("title") or slot),
                            "helpText": str(credential.get("purpose") or ""),
                            "required": bool(credential.get("required")),
                        }
                    ],
                    "values": {},
                }
            )
    return {"settings": settings_editors, "credentials": credential_editors}


def _application_storage_editor(application_id: str, release_digest: str):
    from adaos.services.applications.storage_settings import ApplicationStorageSettings, COMPONENT_REF
    storage = ApplicationStorageSettings(_state_dir().parent, application_id).inspect()
    if not storage['configured'] and not storage['available_volumes']:
        return None, None
    schema = storage['form_schema']
    fields = []
    for name, declaration in schema['properties'].items():
        field, reason = _setup_form_field(name, declaration, required=name in schema['required'])
        if reason:
            raise ValueError('Native Application storage editor has an unsupported field')
        fields.append(field)
    return storage, {'id': COMPONENT_REF, 'component_ref': COMPONENT_REF,
        'application_id': application_id, 'release_digest': release_digest,
        'expected_revision': storage['revision'], 'fields': fields,
        'values': storage['values'], 'supported': True, 'unsupported_fields': [],
        'applies_to': 'new_candidates', 'existing_data_relocated': False}


@observe_read("application_setup")
def get_application_setup(
    application_id: str,
    *,
    release_digest: str | None = None,
    webspace_id: str | None = None,
) -> dict[str, Any]:
    """Return release-owned setup plus a secret-free, revisioned readiness view."""

    with read_phase("setup_target"):
        model, release, channel = _application_setup_target(
            application_id, release_digest=release_digest, webspace_id=webspace_id,
        )
    storage, storage_editor = _application_storage_editor(application_id, release.release_digest)
    contract = release.setup_contract
    if contract is None:
        return {
            "schema": "adaos.application.setup_surface.v1",
            "application_id": application_id,
            "release_digest": release.release_digest,
            "available": storage_editor is not None,
            "reason": None if storage_editor else "release_setup_contract_not_declared",
            "contract": None,
            "state": None,
            "configuration": [],
            "provider_configuration": [],
            "storage": storage,
            "editors": {"settings": [storage_editor] if storage_editor else [], "credentials": [], "providers": []},
        }
    with read_phase("configuration"):
        configuration, values, credential_presence = _setup_configuration_rows(
            application_id, release, channel=channel,
        )
    try:
        with read_phase("connected_accounts"):
            accounts = _access_management().connected_accounts(application_id)
    except (FileNotFoundError, RuntimeError, ValueError):
        accounts = []
    account_status = {
        str(item.get("account_id") or item.get("id") or item.get("provider") or ""): (
            "ready"
            if str(item.get("status") or "").lower() in {"active", "connected", "ready"}
            else str(item.get("status") or "missing").lower()
        )
        for item in accounts
        if isinstance(item, Mapping)
    }
    ctx = require_ctx("sdk.applications")
    vault = getattr(ctx, "credential_vault", None)
    provider_configuration: list[dict[str, Any]] = []
    provider_configuration_status: dict[str, str] = {}
    if vault is not None:
        provider_service = ProviderConfigurationService(_state_dir(), vault)
        for account in contract.payload.get("connected_accounts") or ():
            provider_id = str(account.get("id") or "").strip().lower()
            if not provider_id:
                continue
            provider_state = provider_service.inspect(provider_id)
            provider_configuration.append(provider_state)
            provider_configuration_status[provider_id] = str(
                provider_state.get("status") or "unknown"
            )
    permission_status = {
        str(item.get("id") or ""): (
            "ready" if bool(model.get("installed")) else "pending"
        )
        for item in contract.payload.get("permissions") or ()
        if str(item.get("id") or "")
    }
    placement = model.get("execution_placement") or {}
    placement_state = str(placement.get("status") or "unknown").lower()
    runtime_selection = model.get("_setup_runtime_selection") or {}
    runtime_selected = (
        isinstance(runtime_selection, Mapping)
        and str(runtime_selection.get("source") or "")
        in {"local_trial", "stable_installation"}
        and str(runtime_selection.get("release_digest") or "")
        == str(release.release_digest)
        and bool(str(runtime_selection.get("runtime_root_ref") or "").strip())
    )
    if not bool(contract.payload.get("placement", {}).get("required")):
        placement_status = "not_applicable"
    elif runtime_selected:
        placement_status = "ready"
    elif placement_state in {"active", "ready", "synced"} and not bool(
        placement.get("partial")
    ):
        placement_status = "ready"
    elif placement_state in {"failed", "unavailable", "degraded"}:
        placement_status = "failed"
    elif placement_state in {"not_materialized", "not_reported"}:
        placement_status = "missing"
    else:
        placement_status = "unknown"
    # The exact validated release already carries this evidence. Listing every
    # historical release to count its own evidence expands an unrelated catalog.
    evidence_ready = bool(release.acceptance_evidence)
    verification_status = {
        str(item.get("id") or ""): ("ready" if evidence_ready else "pending")
        for item in contract.payload.get("verification") or ()
        if str(item.get("id") or "")
    }
    projection = project_setup_state(
        contract,
        channel=channel,
        configuration=values,
        credential_presence=credential_presence,
        provider_configuration_status=provider_configuration_status,
        connected_account_status=account_status,
        permission_status=permission_status,
        placement_status=placement_status,
        verification_status=verification_status,
    )
    store = ApplicationSetupStateStore(_state_dir())
    with read_phase("setup_state"):
        current = store.read(application_id, channel)
        state = store.reconcile(
            projection, expected_revision=int((current or {}).get("revision") or 0),
        )
    editors = _setup_form_editors(
        application_id,
        str(release.release_digest or ""),
        contract,
        configuration,
    )
    if storage_editor:
        editors['settings'].append(storage_editor)
    editors["providers"] = [
        {
            "id": str(item["provider_id"]),
            "application_id": application_id,
            "release_digest": str(release.release_digest or ""),
            "provider_id": str(item["provider_id"]),
            "expected_revision": int(item.get("revision") or 0),
            "fields": deepcopy(list(item.get("fields") or [])),
            "values": {},
            "present_fields": list(item.get("present_fields") or []),
            "missing_fields": list(item.get("missing_fields") or []),
            "supported": bool(item.get("supported")),
        }
        for item in provider_configuration
        if bool(item.get("supported"))
    ]
    return {
        "schema": "adaos.application.setup_surface.v1",
        "application_id": application_id,
        "release_digest": release.release_digest,
        "available": True,
        "reason": None,
        "contract": contract.to_dict(),
        "state": state,
        "configuration": configuration,
        "storage": storage,
        "provider_configuration": provider_configuration,
        "editors": editors,
    }


def update_provider_configuration(
    application_id: str,
    provider_id: str,
    values: Mapping[str, Any],
    *,
    release_digest: str,
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    webspace_id: str | None = None,
) -> dict[str, Any]:
    """Configure a declared node provider without returning credential values."""

    _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        f"provider-configuration:{provider_id}:{expected_revision}",
        required_capability="applications.apply",
    )
    _, release, _channel = _application_setup_target(
        application_id,
        release_digest=release_digest,
        webspace_id=webspace_id,
    )
    contract = release.setup_contract
    declared = {
        str(item.get("id") or "").strip().lower()
        for item in (contract.payload.get("connected_accounts") if contract else ())
        or ()
    }
    normalized_provider = str(provider_id or "").strip().lower()
    if normalized_provider not in declared:
        raise ValueError("Provider is not declared by the exact Application release")
    ctx = require_ctx("sdk.applications")
    vault = getattr(ctx, "credential_vault", None)
    if vault is None:
        raise PermissionError("Node credential vault is unavailable")
    state = ProviderConfigurationService(_state_dir(), vault).configure(
        normalized_provider,
        values,
        expected_revision=expected_revision,
    )
    return {
        "provider_configuration": state,
        "setup": get_application_setup(
            application_id,
            release_digest=release.release_digest,
            webspace_id=webspace_id,
        ),
    }


def update_application_configuration(
    application_id: str,
    component_ref: str,
    values: Mapping[str, Any],
    *,
    release_digest: str,
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    webspace_id: str | None = None,
) -> dict[str, Any]:
    """CAS-update non-secret setup values for one owned component."""

    _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        f"application-setup:{application_id}:{component_ref}:{expected_revision}",
        required_capability="applications.apply",
    )
    _, release, channel = _application_setup_target(
        application_id,
        release_digest=release_digest,
        webspace_id=webspace_id,
    )
    from adaos.services.applications.storage_settings import ApplicationStorageSettings, COMPONENT_REF
    if component_ref == COMPONENT_REF:
        settings = ApplicationStorageSettings(_state_dir().parent, application_id)
        saved = settings.write(dict(values), expected_revision=expected_revision)
        return {'configuration': {'component_ref': component_ref, 'revision': saved['revision'],
                'values': saved['values']},
            'setup': get_application_setup(application_id, release_digest=release.release_digest,
                                           webspace_id=webspace_id)}
    contract = release.setup_contract
    if contract is None:
        raise ValueError("Application release does not declare a setup contract")
    component = next(
        (
            dict(item)
            for item in contract.payload.get("components") or ()
            if str(item.get("component_ref") or "") == component_ref
        ),
        None,
    )
    settings = (component or {}).get("settings")
    if not isinstance(settings, Mapping):
        raise ValueError("Application component does not declare typed settings")
    store = ApplicationConfigurationStore(_state_dir(), application_id, component_ref)
    record = store.read()
    if channel == "beta":
        beta = record.get("beta") or {}
        if not beta.get("active"):
            raise ValueError("Beta configuration has not been prepared")
        saved = store.update_beta(
            candidate_id=str(beta.get("candidate_id") or ""),
            schema=dict(settings["schema"]),
            values=dict(values),
            credentials=dict(beta.get("credentials") or {}),
            expected_revision=expected_revision,
        )
    else:
        stable = record.get("stable") or {}
        saved = store.set_stable(
            release_digest=release.release_digest,
            schema=dict(settings["schema"]),
            values=dict(values),
            credentials=dict(stable.get("credentials") or {}),
            expected_revision=expected_revision,
        )
    return {
        "configuration": {
            "component_ref": component_ref,
            "revision": int(saved.get("revision") or 0),
            "values": deepcopy(dict(values)),
        },
        "setup": get_application_setup(
            application_id,
            release_digest=release.release_digest,
            webspace_id=webspace_id,
        ),
    }


def update_application_credential(
    application_id: str,
    component_ref: str,
    slot: str,
    value: str | None,
    *,
    release_digest: str,
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    webspace_id: str | None = None,
) -> dict[str, Any]:
    """Bind or revoke one declared credential without returning its value/ref."""

    _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        f"application-credential:{application_id}:{component_ref}:{slot}:{expected_revision}",
        required_capability="applications.apply",
    )
    if value is not None and (
        not isinstance(value, str) or len(value.encode("utf-8")) > 65_536
    ):
        raise ValueError("Credential value must be a string of at most 64 KiB")
    _, release, channel = _application_setup_target(
        application_id,
        release_digest=release_digest,
        webspace_id=webspace_id,
    )
    contract = release.setup_contract
    if contract is None:
        raise ValueError("Application release does not declare a setup contract")
    component = next(
        (
            dict(item)
            for item in contract.payload.get("components") or ()
            if str(item.get("component_ref") or "") == component_ref
        ),
        None,
    )
    credential = next(
        (
            dict(item)
            for item in (component or {}).get("credentials") or ()
            if str(item.get("slot") or "") == slot
        ),
        None,
    )
    if credential is None:
        raise ValueError("Credential slot is not declared by the release")
    ctx = require_ctx("sdk.applications")
    vault = getattr(ctx, "credential_vault", None)
    if vault is None:
        raise PermissionError("Node credential vault is unavailable")
    from adaos.services.personalization_runtime import personalization_access_service

    owner_ref = personalization_access_service(ctx).owner.ref()
    identity = {
        "application_id": application_id,
        "component_ref": component_ref,
        "owner_ref": owner_ref,
        "slot": slot,
        "purpose": str(credential.get("purpose") or ""),
    }
    store = ApplicationConfigurationStore(_state_dir(), application_id, component_ref)
    record = store.read()
    if int(record.get("revision") or 0) != int(expected_revision):
        raise ValueError("Configuration changed; reopen setup before applying")
    if channel == "beta":
        selected = record.get("beta") or {}
        if not selected.get("active"):
            raise ValueError("Beta configuration has not been prepared")
    else:
        selected = record.get("stable") or {}
    settings = (component or {}).get("settings") or {}
    schema = dict(settings.get("schema") or {"type": "object"})
    values = deepcopy(dict(selected.get("values") or settings.get("defaults") or {}))
    credentials = dict(selected.get("credentials") or {})
    previous_ref = credentials.get(slot)
    new_ref = None
    if value is None:
        credentials.pop(slot, None)
    else:
        new_ref = "credential:" + uuid.uuid4().hex
        payload = json.dumps({"identity": identity, "value": value}, ensure_ascii=False)
        ApplicationRuntimeCredentials._vault_call(
            vault,
            "put",
            ApplicationRuntimeCredentials._key(identity, new_ref),
            payload,
        )
        credentials[slot] = new_ref
    try:
        if channel == "beta":
            saved = store.update_beta(
                candidate_id=str(selected.get("candidate_id") or ""),
                schema=schema,
                values=values,
                credentials=credentials,
                expected_revision=expected_revision,
            )
        else:
            saved = store.set_stable(
                release_digest=release.release_digest,
                schema=schema,
                values=values,
                credentials=credentials,
                expected_revision=expected_revision,
            )
    except Exception:
        if new_ref is not None:
            ApplicationRuntimeCredentials._vault_call(
                vault,
                "delete",
                ApplicationRuntimeCredentials._key(identity, new_ref),
            )
        raise
    if previous_ref and previous_ref != new_ref:
        ApplicationRuntimeCredentials._vault_call(
            vault,
            "delete",
            ApplicationRuntimeCredentials._key(identity, previous_ref),
        )
    return {
        "credential": {
            "component_ref": component_ref,
            "slot": slot,
            "present": value is not None,
            "revision": int(saved.get("revision") or 0),
        },
        "setup": get_application_setup(
            application_id,
            release_digest=release.release_digest,
            webspace_id=webspace_id,
        ),
    }


def _application_home_pin_facts(application_id: str, *, webspace_id: str | None = None) -> tuple[tuple[str, ...], bool]:
    """Resolve Home aliases from the exact selected edition."""
    from adaos.services.applications.presentation import effective_release_entrypoints
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    try:
        navigation = ApplicationRegistryProjection(_state_dir()).navigation
        basis = navigation.desktop_launcher_basis(application_id=application_id, webspace_id=webspace_id or "")
    except SdkRuntimeNotInitialized:
        basis = None
    if basis is None and _application_registry_profile_required():
        raise NavigationProjectionUnavailable("desktop_pin_basis_preparing")
    if basis is not None:
        store = _service().store
        try:
            app = store.get_application(application_id)
        except FileNotFoundError:
            pass  # The Workspace compatibility profile owns older Projects.
        else:
            installation = next((item for item in basis.installations
                                 if item.status in {"active", "updating", "degraded"}), None)
            trial = next((item for item in basis.selected_editions if item.source == "local_trial"), None)
            selected = next(iter(basis.selections), None) or trial
            digest = selected.release_digest if selected is not None else (
                installation.installed_release_digest if installation is not None else None
            )
            aliases = _application_home_aliases({"application": app.to_dict()})
            if digest is not None:
                try:
                    release = store.get_verified_release_projection(application_id, digest)
                except FileNotFoundError as exc:
                    raise NavigationProjectionUnavailable("desktop_pin_release_unavailable") from exc
                entries = effective_release_entrypoints(
                    app.entrypoints, status=release["entrypoint_status"], release_entrypoints=release["entrypoints"],
                )
                aliases = tuple(dict.fromkeys(entry["presentation_ref"] for entry in entries))
            if navigation.desktop_catalog_cut(
                space="workspace", application_id=application_id, webspace_id=webspace_id or "",
            ) != basis.cut:
                raise NavigationProjectionUnavailable("desktop_pin_basis_changed")
            return aliases, installation is not None or trial is not None

    model = get_application(application_id, webspace_id=webspace_id)
    return _application_home_aliases(model), bool(model.get("installed"))


def _application_registry_profile_required() -> bool:
    try:
        ctx = require_ctx("sdk.applications")
    except SdkRuntimeNotInitialized:
        return False
    owner = getattr(ctx, "authority_context", None) or ctx
    return bool(getattr(owner, "application_registry_profile_required", False))


def _uses_native_home_pins(application_id: str) -> bool:
    if not _application_registry_profile_required():
        return False
    try:
        return _service().store.get_application(application_id).kind == "application"
    except FileNotFoundError:
        return False


def _native_home_pin_result(application_id: str, webspace_id: str, choice: dict) -> dict[str, Any]:
    result = {"schema": "adaos.application.home_projection.v1", "application_id": application_id,
              "application_release_digest": choice["application_release_digest"],
              "application_ref": choice["application_ref"], "webspace_id": webspace_id,
              "installed": True, "pinnable": True, "pinned": choice["pinned"], "status": "ready"}
    if "projection_reconciled" in choice:
        result["projection_reconciled"] = choice["projection_reconciled"]
    return result


def set_home_pinned(
    application_id: str,
    *,
    pinned: bool,
    webspace_id: str = "desktop",
) -> dict[str, Any]:
    """Set the presentation overlay without changing subnet installation state."""

    webspace = str(webspace_id or "").strip()
    if not webspace:
        raise ValueError("webspace_id is required")
    token = str(application_id or "").strip()
    from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal, require_sdk_desktop
    from adaos.services.desktop_applications import set_desktop_application_pin
    from adaos.services.policy.caller import current_caller

    principal = None
    delegated = False
    if current_caller() is not None:
        principal = require_sdk_desktop(webspace, capability="desktop.applications.pin")
        delegated = not DesktopAccessService().allowed(principal, webspace, administer=True)
    if delegated or _uses_native_home_pins(token):
        principal = principal or DesktopPrincipal(DesktopAccessService().access.owner)
        choice = set_desktop_application_pin(webspace, token, pinned=pinned, principal=principal,
                                              update_icon_order=not delegated)
        return _native_home_pin_result(application_id, webspace, choice)
    service = WebDesktopService()
    snapshot = _durable_home_snapshot(webspace)
    try:
        aliases, installed_model = _application_home_pin_facts(token, webspace_id=webspace)
    except FileNotFoundError:
        known_refs = {
            *snapshot.installed.apps,
            *snapshot.pinned_applications,
        }
        if token not in known_refs:
            raise
        aliases = (token,)
        installed_model = token in set(snapshot.installed.apps)
    if not installed_model:
        raise ValueError("Only installed Applications can be pinned to Home")
    if not aliases:
        raise ValueError("Application has no Home presentation entrypoint")
    installed = set(snapshot.installed.apps)
    pinned_refs = set(snapshot.pinned_applications)
    application_ref = next((item for item in aliases if item in installed), None)
    if application_ref is None:
        application_ref = next((item for item in aliases if item in pinned_refs), None)
    application_ref = application_ref or aliases[0]
    alias_set = set(aliases)
    projection_reconciled = False
    if pinned and not installed.intersection(alias_set):
        # Installation is subnet-scoped.  The legacy desktop-installed list is
        # only a presentation projection, so materialize it on first pin
        # instead of requiring a second, contradictory installation record.
        service.toggle_install_with_live_room("app", application_ref, webspace)
        projection_reconciled = True
    else:
        next_pinned = [
            item for item in snapshot.pinned_applications if item not in alias_set
        ]
        if pinned:
            next_pinned.append(application_ref)
        service.set_pinned_applications_with_live_room(next_pinned, webspace)
    if hasattr(service, "set_icon_order_with_live_room"):
        current_order = (
            service.get_icon_order(webspace)
            if hasattr(service, "get_icon_order")
            else list(getattr(snapshot, "icon_order", ()) or ())
        )
        next_order = [
            item
            for item in current_order
            if item not in alias_set
        ]
        if pinned:
            # A newly pinned Application must be visible immediately even on a
            # busy multi-node desktop whose explicit order is already long.
            next_order.insert(0, application_ref)
        service.set_icon_order_with_live_room(next_order, webspace)
    return {
        "schema": "adaos.application.home_projection.v1",
        "application_id": application_id,
        "application_ref": application_ref,
        "webspace_id": webspace,
        "installed": True,
        "pinnable": True,
        "pinned": bool(pinned),
        "projection_reconciled": projection_reconciled,
        "status": "ready",
    }


def list_home_targets(application_id: str) -> dict[str, Any]:
    """Observe the current Home pin choices for one Application."""
    from adaos.services.desktop_access import DesktopPrincipal
    from adaos.services.desktop_applications import observe_delegated_home_pin_targets
    from adaos.services.policy.caller import current_caller

    token = str(application_id or "").strip()
    if not token:
        raise ValueError("application_id is required")
    actor = current_caller()
    scoped = None
    if actor is not None:
        principal = DesktopPrincipal(actor, actor.id if actor.kind == "session" else None)
        scoped = observe_delegated_home_pin_targets(token, principal)
    targets = (_owner_home_targets(token) if scoped is None else
               [_home_target(row, installed=True, pinned=pinned) for row, pinned in scoped])
    return {
        "schema": "adaos.application.home_targets.v1",
        "application_id": token,
        "targets": targets,
        "pinned_webspace_ids": [item["webspace_id"] for item in targets if item["pinned"]],
    }


def _home_target(row: workspace_index.WebspaceManifest, *, installed: bool, pinned: bool) -> dict[str, Any]:
    webspace_id = str(row.workspace_id or "").strip()
    return {"id": webspace_id, "webspace_id": webspace_id, "title": str(row.title or webspace_id),
            "kind": str(row.effective_kind or "desktop"), "installed": installed, "pinned": pinned}


def _owner_home_targets(token: str) -> list[dict[str, Any]]:
    try:
        aliases, installed_model = _application_home_pin_facts(token)
    except FileNotFoundError:
        aliases = (token,)
        installed_model = None
    alias_set = set(aliases)
    manifests = (workspace_index.observe_catalog_manifests() if _application_registry_profile_required()
                 else workspace_index.list_workspaces())
    targets: list[dict[str, Any]] = []
    for row in manifests:
        if bool(getattr(row, "is_dev", False)):
            continue
        webspace_id = str(row.workspace_id or "").strip()
        if not workspace_index._is_concrete_workspace_id(webspace_id):
            continue
        installed_overlay = (
            getattr(row, "installed_overlay", {}) or {}
            if bool(getattr(row, "has_installed_overlay", False))
            else {}
        )
        installed_refs = {
            str(item or "").strip()
            for item in installed_overlay.get("apps") or ()
            if str(item or "").strip()
        }
        if bool(getattr(row, "has_pinned_applications_overlay", False)):
            pinned_refs = {
                str(item or "").strip()
                for item in (getattr(row, "pinned_applications_overlay", []) or ())
                if str(item or "").strip()
            }
        else:
            pinned_refs = set(installed_refs)
        installed = (
            bool(installed_model)
            if installed_model is not None
            else token in installed_refs
        )
        targets.append(_home_target(row, installed=installed, pinned=bool(alias_set.intersection(pinned_refs))))
    return targets


def set_home_pinned_many(
    application_id: str,
    *,
    webspace_ids: Sequence[str],
) -> dict[str, Any]:
    """Replace an Application's Home desktop selection as one bounded operation."""

    requested = list(dict.fromkeys(str(item or "").strip() for item in webspace_ids))
    requested = [item for item in requested if item]
    if len(requested) > 100:
        raise ValueError("webspace_ids exceeds the maximum of 100")
    available = list_home_targets(application_id)
    targets = list(available["targets"])
    known = {str(item["webspace_id"]): item for item in targets}
    unknown = [item for item in requested if item not in known]
    if unknown:
        raise ValueError("Unknown desktop targets: " + ", ".join(unknown))
    unavailable = [item for item in requested if not bool(known[item].get("installed"))]
    if unavailable:
        raise ValueError(
            "Application is not installed for desktops: " + ", ".join(unavailable)
        )

    desired = set(requested)
    changes = {workspace_id: workspace_id in desired for workspace_id, item in known.items()
               if bool(item.get("pinned")) != (workspace_id in desired)}
    changed = _apply_home_pin_changes(application_id, changes) if changes else []
    return {
        "schema": "adaos.application.home_targets.v1",
        "application_id": str(application_id or "").strip(),
        "pinned_webspace_ids": requested,
        "changed": changed,
        "targets": list_home_targets(application_id)["targets"] if changed else targets,
        "status": "ready",
    }


def _apply_home_pin_changes(application_id: str, changes: dict[str, bool]) -> list[dict[str, Any]]:
    from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal, require_sdk_desktop
    from adaos.services.desktop_applications import set_desktop_application_pin_states
    from adaos.services.policy.caller import current_caller

    token = str(application_id or "").strip()
    principal = None
    layout_targets = frozenset(changes)
    if current_caller() is not None:
        principal = require_sdk_desktop(next(iter(changes)), capability="desktop.applications.pin")
        policy = DesktopAccessService()
        layout_targets = frozenset(room for room in changes if policy.allowed(principal, room, administer=True))
    if len(layout_targets) < len(changes) or _uses_native_home_pins(token):
        principal = principal or DesktopPrincipal(DesktopAccessService().access.owner)
        choices = set_desktop_application_pin_states(token, changes, principal, layout_targets=layout_targets)
        return [_native_home_pin_result(application_id, room, choice) for room, choice in choices.items()]

    # Standalone Projects can still carry legacy scenario aliases without an
    # Application release. Retain the compatibility writer for those targets.
    before = {workspace_id: _durable_home_snapshot(workspace_id) for workspace_id in changes}
    changed: list[dict[str, Any]] = []
    attempted: list[str] = []
    try:
        for webspace_id, pinned in changes.items():
            attempted.append(webspace_id)
            changed.append(set_home_pinned(application_id, pinned=pinned, webspace_id=webspace_id))
    except Exception:
        service = WebDesktopService()
        for webspace_id in reversed(attempted):
            snapshot = before[webspace_id]
            service.set_installed_with_live_room(snapshot.installed, webspace_id)
            service.set_pinned_applications_with_live_room(
                list(snapshot.pinned_applications), webspace_id
            )
        raise
    return changed


def reorder_home_application(
    application_id: str,
    *,
    to_index: int,
    webspace_id: str = "desktop",
) -> dict[str, Any]:
    """Move one pinned Application without changing subnet installation state."""

    webspace = str(webspace_id or "").strip()
    if not webspace:
        raise ValueError("webspace_id is required")
    service = WebDesktopService()
    snapshot = service.get_snapshot(webspace)
    pinned_applications = list(snapshot.pinned_applications)
    current = list(snapshot.icon_order)
    token = str(application_id or "").strip()
    try:
        model = get_application(token, webspace_id=webspace)
    except FileNotFoundError:
        if token not in pinned_applications:
            raise
        aliases = (token,)
    else:
        if not bool(model.get("installed")):
            raise ValueError("Only installed Applications can be reordered on Home")
        aliases = _application_home_aliases(model)
        if not aliases:
            raise ValueError("Application has no Home presentation entrypoint")
    alias_set = set(aliases)
    application_ref = next(
        (item for item in pinned_applications if item in alias_set), None
    )
    if application_ref is None:
        raise ValueError("Application is not pinned to Home")

    remaining = [item for item in current if item not in alias_set]
    bounded_index = max(0, min(int(to_index), len(remaining)))
    reordered = [
        *remaining[:bounded_index],
        application_ref,
        *remaining[bounded_index:],
    ]
    service.set_icon_order_with_live_room(reordered, webspace)
    return {
        "schema": "adaos.application.home_projection.v1",
        "application_id": application_id,
        "application_ref": application_ref,
        "webspace_id": webspace,
        "pinned": True,
        "home_order": bounded_index,
        "pinned_applications": pinned_applications,
        "icon_order": reordered,
        "status": "ready",
    }


def _sync_home_installation(
    application_id: str,
    *,
    installed: bool,
    webspace_id: str,
) -> dict[str, Any]:
    model = get_application(application_id, webspace_id=webspace_id)
    aliases = _application_home_aliases(model)
    if not aliases:
        raise ValueError("Application has no Home presentation entrypoint")
    service = WebDesktopService()
    snapshot = service.get_snapshot(webspace_id)
    current_apps = list(snapshot.installed.apps)
    removed_apps = list(snapshot.installed.removed_apps)
    alias_set = set(aliases)
    existing_ref = next((item for item in current_apps if item in alias_set), None)
    application_ref = existing_ref or aliases[0]
    if installed:
        next_apps = [item for item in current_apps if item not in alias_set]
        next_apps.append(application_ref)
        next_removed = [item for item in removed_apps if item not in alias_set]
    else:
        next_apps = [item for item in current_apps if item not in alias_set]
        next_removed = [item for item in removed_apps if item not in alias_set]
        next_removed.append(application_ref)
    projection_warnings: list[dict[str, str]] = []

    def apply_projection(name: str, callback: Any, *args: Any) -> None:
        try:
            callback(*args)
        except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
            # Each desktop writer persists its authoritative overlay before it
            # attempts the best-effort live-room broadcast.  A transient YRoom
            # failure must not prevent the remaining Home invariants from being
            # committed (installed, pinned and ordered are one logical result).
            projection_warnings.append(
                {"projection": name, "error": type(exc).__name__}
            )

    apply_projection(
        "installed",
        service.set_installed_with_live_room,
        WebDesktopInstalled(
            apps=next_apps,
            widgets=list(snapshot.installed.widgets),
            removed_apps=next_removed,
            removed_widgets=list(snapshot.installed.removed_widgets),
        ),
        webspace_id,
    )
    next_pinned = [
        item for item in snapshot.pinned_applications if item not in alias_set
    ]
    if installed:
        next_pinned.append(application_ref)
    apply_projection(
        "pinned_applications",
        service.set_pinned_applications_with_live_room,
        next_pinned,
        webspace_id,
    )
    if hasattr(service, "set_icon_order_with_live_room"):
        current_order = (
            service.get_icon_order(webspace_id)
            if hasattr(service, "get_icon_order")
            else list(getattr(snapshot, "icon_order", ()) or ())
        )
        next_order = [
            item
            for item in current_order
            if item not in alias_set
        ]
        if installed:
            next_order.insert(0, application_ref)
        apply_projection(
            "icon_order",
            service.set_icon_order_with_live_room,
            next_order,
            webspace_id,
        )
    return {
        "schema": "adaos.application.home_projection.v1",
        "application_id": application_id,
        "application_ref": application_ref,
        "webspace_id": webspace_id,
        "installed": installed,
        "pinnable": installed,
        "pinned": installed,
        "status": "ready" if not projection_warnings else "ready_live_sync_degraded",
        "warnings": projection_warnings,
    }


def get_identity(application_id: str) -> dict[str, Any]:
    """Read registered identity without catalog/runtime scans or creating a record."""
    application = _service().store.get_application(application_id)
    return {
        "application_id": application.application_id,
        "publisher_ref": application.publisher_ref,
        "display_name": str(
            application.publisher.get("display_name") or application.publisher_ref
        ),
        "source": "application_registry",
    }


def list_catalog() -> list[dict[str, Any]]:
    return list_applications(catalog_only=True)


def list_releases(application_id: str, *, view: str = "full") -> list[dict[str, Any]]:
    if view not in {"full", "summary"}:
        raise ValueError("view must be full or summary")
    token = str(application_id or "").strip()
    from adaos.sdk.core.errors import SdkRuntimeNotInitialized
    try:
        ctx = require_ctx("sdk.applications")
        owner = getattr(ctx, "authority_context", None) or ctx
    except SdkRuntimeNotInitialized:
        owner = None
    address = {"require_addressed": True} if getattr(owner, "application_registry_profile_required", False) else {}
    try:
        releases = _service().list_releases(token, **address)
    except FileNotFoundError:
        projections = _workspace_project_read_models((), application_id=token)
        if not projections:
            raise
        projection = projections[0]
        release = deepcopy(dict(projection.get("installed_release") or {}))
        workspace_project = dict(projection.get("workspace_project") or {})
        manifest_digest = str(workspace_project.get("manifest_digest") or "").strip()
        if not release or not manifest_digest:
            raise FileNotFoundError(f"Application release not found: {token}")
        release.update(
            {
                "release_digest": manifest_digest,
                "lifecycle": "stable",
                "channels": ["stable"],
            }
        )
        project_release = dict(release.get("project_release") or {})
        project_release.setdefault(
            "schema", "adaos.artifact.workspace_project_release.v1"
        )
        project_release["release_digest"] = manifest_digest
        release["project_release"] = project_release
        releases = [release]
    result = [_release_read_model(item) for item in releases]
    if view == "summary":
        from packaging.version import Version, InvalidVersion
        def order(row):
            from datetime import datetime
            timestamp = str(row.get("published_at") or row.get("created_at") or "")
            try:
                date = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()
            except (ValueError, OSError):
                date = 0.0
            try:
                return (date, 1, Version(str(row.get("version") or "")))
            except InvalidVersion:
                return (date, 0, str(row.get("version") or ""))
        fields = {"schema", "application_id", "publisher_ref", "version", "release_digest", "lifecycle",
                  "channels", "published_at", "created_at", "release_notes", "notes_status", "accepted_candidate_id"}
        result = [{key:value for key,value in row.items() if key in fields}
                  for row in sorted(result, key=order, reverse=True)]
    return result


def get_subscription(application_id: str) -> dict[str, Any] | None:
    try:
        return _service().store.get_subscription(application_id).to_dict()
    except FileNotFoundError:
        return None


def get_runtime_selection(
    webspace_id: str, application_id: str
) -> dict[str, Any] | None:
    try:
        return (
            _service()
            .store.get_runtime_selection(webspace_id, application_id)
            .to_dict()
        )
    except FileNotFoundError:
        return None


def get_placed_release(webspace_id: str, application_id: str) -> dict[str, Any] | None:
    """Display the immutable edition selected in one desktop."""
    store = _service().store
    try:
        selection = store.get_runtime_selection(webspace_id, application_id)
    except FileNotFoundError:
        return None
    release = store.get_verified_release_projection(application_id, selection.release_digest)
    return {"webspace_id": selection.webspace_id, "application_id": selection.application_id,
            "channel": "stable" if selection.source == "stable_installation" else "beta",
            "version": release["version"], "release_digest": selection.release_digest}


def list_operations(application_id: str | None = None) -> list[dict[str, Any]]:
    return [item.to_dict() for item in _service().store.list_operations(application_id)]


def poll_operation_events(
    *,
    application_id: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
    tail: bool = False,
) -> dict[str, Any]:
    """Poll progress, or start with the latest bounded page before resuming its cursor."""
    events, checkpoint = _service().store.list_operation_events(
        application_id=application_id,
        cursor=cursor,
        limit=limit,
        tail=tail,
    )
    return {
        "schema": "adaos.application.operation_event_page.v1",
        "events": [dict(item) for item in events],
        "cursor": checkpoint,
    }


def list_development_reports(*, actor_ref: str | None = None) -> list[dict[str, Any]]:
    from adaos.services.policy.caller import current_caller

    principal = current_caller()
    return get_development_report_service().reporter_reviews(actor_ref or (principal.ref() if principal else None))


def list_publication_reports(application_id: str) -> list[dict[str, Any]]:
    _admit_active_skill_capability("applications.publish")
    return get_development_report_service().publication_reports(application_id)


def get_development_report(report_id: str) -> dict[str, Any]:
    report = get_development_report_service().get_report(report_id)
    if report is None:
        raise FileNotFoundError(f"DevelopmentReport not found: {report_id}")
    return dict(report)


def get_development_report_status(report_id: str) -> dict[str, Any] | None:
    status = get_development_report_service().public_status(report_id)
    return dict(status) if status is not None else None


def list_development_report_intakes() -> list[dict[str, Any]]:
    return get_development_report_service().list_publisher_intakes()


def publisher_report_inbox(application_id: str, *, actor_ref: str, subnet_ref: str, before_batch_id: str | None = None) -> dict[str, Any]:
    if subnet_ref != _local_subnet_ref():
        raise ValueError("Development Report subnet does not match local identity")
    return get_development_report_service().publisher_inbox(application_id, actor=actor_ref, before_batch_id=before_batch_id)


def list_development_report_appeals(
    report_id: str | None = None,
) -> list[dict[str, Any]]:
    return get_development_report_service().list_local_appeals(report_id)


def list_publisher_development_report_appeals(
    report_id: str | None = None,
) -> list[dict[str, Any]]:
    return get_development_report_service().list_publisher_appeals(report_id)


def get_development_report_triage(
    report_id: str,
    *,
    threshold: float = 0.65,
    limit: int = 10,
) -> dict[str, Any]:
    triage = DevelopmentReportTriageService(get_development_report_service())
    return {
        "policy": triage.privacy_policy(),
        "duplicates": triage.duplicate_candidates(
            report_id, threshold=threshold, limit=limit
        ),
        "reporter_history": triage.reporter_history(report_id),
    }


def submit_development_report(
    application_id: str,
    *,
    summary: str,
    details: str,
    evidence: Sequence[Mapping[str, Any]] = (),
    installed_release_digest: str | None = None,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    actor, _, _, _ = _report_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.report",
    )
    return get_development_report_service().create_report(
        application_id=application_id,
        summary=summary,
        details=details,
        evidence=evidence,
        installed_release_digest=installed_release_digest,
        idempotency_key=idempotency_key,
        reporter_ref=actor if actor.startswith("user:") else None,
    )


def sync_development_reports(
    *,
    limit: int = 20,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    _report_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.report",
    )
    service = get_development_report_service()
    return {
        "received": service.receive(limit=max(1, min(int(limit), 100))),
        "outbox": service.flush_outbox(limit=max(1, min(int(limit), 100))),
    }


def triage_development_report(
    report_id: str,
    *,
    outcome: str,
    reason_code: str | None,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    _report_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.publisher.triage",
    )
    return get_development_report_service().triage(
        report_id, outcome=outcome, reason_code=reason_code
    )


def accept_development_report(
    report_id: str,
    *,
    policy_ref: str | None,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    _report_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.publisher.triage",
    )
    return get_development_report_service().accept(
        report_id, actor=actor_ref, policy_ref=policy_ref
    )


def review_development_reports(
    application_id: str, decisions: Sequence[Mapping[str, Any]], *, actor_ref: str,
    subnet_ref: str, capability: str, idempotency_key: str,
) -> dict[str, Any]:
    _report_identity(actor_ref, subnet_ref, capability, idempotency_key, required_capability="applications.publisher.triage")
    return get_development_report_service().review_batch(application_id, decisions, actor=actor_ref, idempotency_key=idempotency_key)


def set_development_report_status(
    report_id: str,
    *,
    status: str,
    reason_code: str | None,
    release_digest: str | None,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    _report_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.publisher.triage",
    )
    return get_development_report_service().set_public_status(
        report_id,
        status=status,
        reason_code=reason_code,
        release_digest=release_digest,
    )


def submit_development_report_appeal(
    report_id: str,
    *,
    statement: str,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    _report_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.report",
    )
    return get_development_report_service().submit_appeal(
        report_id, statement=statement, idempotency_key=idempotency_key
    )


def resolve_development_report_appeal(
    appeal_id: str,
    *,
    resolution: str,
    rationale: str,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    _report_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.publisher.triage",
    )
    return get_development_report_service().resolve_appeal(
        appeal_id, resolution=resolution, rationale=rationale
    )


def verify_development_report_release(
    report_id: str,
    *,
    outcome: str,
    release_digest: str,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    actor, _, _, _ = _report_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.report",
    )
    return get_development_report_service().verify_release(
        report_id, outcome=outcome, release_digest=release_digest, reporter_ref=actor
    )


def request_development_report_resync(
    report_id: str,
    *,
    after_revision: int,
    limit: int = 100,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    _report_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.report",
    )
    return get_development_report_service().request_resync(
        report_id, after_revision=after_revision, limit=limit
    )


def get_operation(operation_id: str) -> dict[str, Any]:
    from datetime import datetime, timezone
    from adaos.services.applications.transition_observation import (
        observed_finalization_task, operation_task, operation_task_action_fields,
    )

    service = _service()
    operation = service.store.get_operation(operation_id)
    result = operation.to_dict()
    if operation.plan.get('action') == 'promote_stable':
        result['task'] = observed_finalization_task(operation, service.store.state_dir)
    else:
        result['task'] = operation_task(result)
    result.update(operation_task_action_fields(result))
    result['observed_at'] = datetime.now(timezone.utc).isoformat()
    return result


def list_trial_access(application_id: str | None = None) -> list[dict[str, Any]]:
    return [item.to_dict() for item in _service().store.list_grants(application_id)]


def list_application_access(
    application_id: str | None = None,
    *,
    subject_ref: str | None = None,
) -> list[dict[str, Any]]:
    return [
        item.to_dict()
        for item in _service().store.list_application_access_grants(
            application_id,
            subject_ref=subject_ref,
        )
    ]


def grant_application_access(
    application_id: str,
    *,
    release_digest: str,
    subject_ref: str,
    application_roles: tuple[str, ...],
    issuer_ref: str,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    permission_ceiling: tuple[str, ...] | None = None,
    explicit_denies: tuple[str, ...] = (),
    constraints: Mapping[str, Any] | None = None,
    expires_at: str | None = None,
) -> dict[str, Any]:
    actor, _, _, key = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.apply",
    )
    return (
        ApplicationAccessService(_service())
        .grant_access(
            application_id,
            release_digest=release_digest,
            subject_ref=subject_ref,
            application_roles=application_roles,
            permission_ceiling=permission_ceiling,
            explicit_denies=explicit_denies,
            constraints=constraints,
            expires_at=expires_at,
            issuer_ref=issuer_ref or actor,
            idempotency_key=key,
        )
        .to_dict()
    )


def revoke_application_access(
    grant_id: str,
    *,
    issuer_ref: str,
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
) -> dict[str, Any]:
    actor, _, _, _ = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        f"revoke-application-access:{grant_id}:{expected_revision}",
        required_capability="applications.apply",
    )
    return (
        ApplicationAccessService(_service())
        .revoke_access(
            grant_id,
            issuer_ref=issuer_ref or actor,
            expected_revision=expected_revision,
        )
        .to_dict()
    )


def change_application_access(
    grant_id: str,
    *,
    release_digest: str,
    application_roles: tuple[str, ...],
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    issuer_ref: str = "",
    permission_ceiling: tuple[str, ...] | None = None,
    explicit_denies: tuple[str, ...] | None = None,
    constraints: Mapping[str, Any] | None = None,
    expires_at: str | None = None,
) -> dict[str, Any]:
    actor, _, _, _ = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.apply",
    )
    return (
        ApplicationAccessService(_service())
        .change_access(
            grant_id,
            release_digest=release_digest,
            application_roles=application_roles,
            expected_revision=expected_revision,
            issuer_ref=issuer_ref or actor,
            permission_ceiling=permission_ceiling,
            explicit_denies=explicit_denies,
            constraints=constraints,
            expires_at=expires_at,
        )
        .to_dict()
    )


def get_application_access_surface(
    application_id: str,
    *,
    release_digest: str | None = None,
    activity_limit: int = 50,
) -> dict[str, Any]:
    try:
        return _access_management().application_detail(
            application_id,
            release_digest=release_digest,
            activity_limit=activity_limit,
        )
    except FileNotFoundError:
        projected = get_application(application_id)
        project = dict(projected.get("workspace_project") or {})
        if not project:
            raise
        profile = dict(project.get("permission_profile") or {})
        roles = [
            dict(item)
            for item in project.get("application_roles") or ()
            if isinstance(item, Mapping)
        ]
        return {
            "schema": "adaos.application.access_surface.v1",
            "application": deepcopy(projected["application"]),
            "release": deepcopy(projected.get("installed_release")),
            "installation": deepcopy(projected.get("installation")),
            "managed": False,
            "reason": "workspace_project_not_migrated_to_application_aggregate",
            "sections": {
                "permissions": {
                    "profile": profile,
                    "digest": project.get("manifest_digest"),
                    "privacy_report": None,
                    "badges": [],
                },
                "access": [],
                "roles": roles,
                "connected_accounts": [],
                "release_readiness": None,
                "activity": [],
                "activity_page": {
                    "limit": max(1, min(int(activity_limit), 200)),
                    "has_more": False,
                },
            },
        }


def get_users_access_surface(
    personalization: Mapping[str, Any] | None = None,
    *,
    activity_limit: int = 50,
    sections: Iterable[str] | None = None,
) -> dict[str, Any]:
    return _access_management().users_access(
        personalization,
        activity_limit=activity_limit,
        sections=sections,
    )


def simulate_application_access(application_id: str, **request: Any) -> dict[str, Any]:
    return _access_management().simulate(application_id, **request)


def list_application_access_reviews(
    application_id: str | None = None,
    *,
    stale_days: int = 90,
) -> list[dict[str, Any]]:
    return _access_management().access_reviews(
        application_id=application_id,
        stale_days=stale_days,
    )


def get_application_privacy_report(
    application_id: str,
    *,
    release_digest: str,
) -> dict[str, Any]:
    service = _access_management()
    return {
        "privacy_report": service.privacy_report(
            application_id, release_digest=release_digest
        ),
        "anomalies": service.anomalies(application_id, release_digest=release_digest),
        "badges": service.privacy_badges(application_id, release_digest=release_digest),
    }


def get_application_update_review(
    application_id: str,
    *,
    old_release_digest: str,
    new_release_digest: str,
) -> dict[str, Any]:
    return _access_management().update_review(
        application_id,
        old_release_digest=old_release_digest,
        new_release_digest=new_release_digest,
    )


def profile_application_permissions(
    application_id: str,
    *,
    release_digest: str,
    observed_capabilities: tuple[str, ...] = (),
    inferred_capabilities: tuple[str, ...] = (),
    previous_release_digest: str | None = None,
) -> dict[str, Any]:
    return _access_management().permission_profiler(
        application_id,
        release_digest=release_digest,
        observed_capabilities=observed_capabilities,
        inferred_capabilities=inferred_capabilities,
        previous_release_digest=previous_release_digest,
    )


def put_application_connected_account(
    application_id: str,
    account: Mapping[str, Any],
    *,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    expected_revision: int,
) -> dict[str, Any]:
    _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.apply",
    )
    return _access_management().put_connected_account(
        application_id,
        account,
        expected_revision=expected_revision,
    )


def export_application_access_snapshot(application_id: str) -> dict[str, Any]:
    return _access_management().export_snapshot(application_id)


def import_application_access_snapshot(
    snapshot: Mapping[str, Any],
    *,
    apply: bool,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    actor, _, _, _ = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.apply",
    )
    return _access_management().import_snapshot(snapshot, issuer_ref=actor, apply=apply)


def verify_application_release(
    application_id: str,
    *,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    **request: Any,
) -> dict[str, Any]:
    actor, _, _, _ = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.plan",
    )
    return _access_management().final_verification(
        application_id,
        actor_ref=actor,
        **request,
    )


def decide_application_access(
    application_id: str,
    *,
    release_digest: str,
    subject_ref: str,
    permission_id: str,
    app_capability: str,
    actor_chain: Mapping[str, Any],
    component_capabilities: tuple[str, ...] = (),
    approval_id: str | None = None,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    actor, subnet, granted, _ = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.plan",
    )
    return (
        ApplicationAccessService(_service())
        .decide(
            application_id,
            release_digest=release_digest,
            subject_ref=subject_ref,
            permission_id=permission_id,
            app_capability=app_capability,
            component_capabilities=component_capabilities,
            approval_id=approval_id,
            actor_chain={
                "actor_ref": actor,
                "subnet_ref": subnet,
                "capability": granted,
                **dict(actor_chain or {}),
            },
        )
        .to_dict()
    )


def list_application_access_audit(
    application_id: str | None = None,
    *,
    subject_ref: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    return [
        dict(item)
        for item in _service().store.list_application_access_audit(
            application_id,
            subject_ref=subject_ref,
            limit=limit,
        )
    ]


def get_prerelease_rollout(application_id: str) -> dict[str, Any] | None:
    service = _service()
    policy = ApplicationRolloutService(service).get_policy(application_id)
    if policy is None:
        return None
    return {
        "policy": policy,
        "health": ApplicationRolloutService(service).health_summary(
            application_id, str(policy["release_digest"])
        ),
    }


def set_prerelease_rollout(
    application_id: str,
    *,
    release_digest: str,
    percentage: int,
    paused: bool,
    minimum_health_subnets: int,
    failure_threshold: float,
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    resume_after_halt: bool = False,
) -> dict[str, Any]:
    _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.publish",
    )
    return ApplicationRolloutService(_service()).set_policy(
        application_id,
        release_digest=release_digest,
        publisher_ref=subnet_ref,
        percentage=percentage,
        paused=paused,
        minimum_health_subnets=minimum_health_subnets,
        failure_threshold=failure_threshold,
        expected_revision=expected_revision,
        idempotency_key=idempotency_key,
        resume_after_halt=resume_after_halt,
    )


def record_prerelease_health(
    application_id: str,
    release_digest: str,
    *,
    outcome: str,
    installation_revision: int,
    evidence_digest: str,
    observed_at: str,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.apply",
    )
    return ApplicationRolloutService(_service()).record_health(
        application_id,
        release_digest,
        subscriber_subnet_ref=subnet_ref,
        outcome=outcome,
        installation_revision=installation_revision,
        evidence_digest=evidence_digest,
        observed_at=observed_at,
        idempotency_key=idempotency_key,
    )


def _release_links():
    from adaos.services.applications.release_links import ApplicationReleaseLinks
    from adaos.services.project_deployment import get_project_deployment_runtime
    from adaos.services.root.service import RootDeveloperService
    from adaos.services.source_policy import source_policy

    ctx = require_ctx("sdk.applications")
    owner = getattr(ctx, "authority_context", None) or ctx
    remote = RootDeveloperService(ctx=owner).artifact_release_repository(role="hub")
    return ApplicationReleaseLinks(
        _service(), state_dir=_state_dir(), release_provider=get_project_deployment_runtime().releases,
        root=remote, source_branch=str(source_policy(owner.config)["branch"]),
    )


def issue_release_link(application_id: str, *, stage: str, release_digest: str, expected_revision: int,
                       recipient_ref: str, expires_at: str, actor_ref: str, subnet_ref: str,
                       capability: str, idempotency_key: str, webspace_id: str = "desktop") -> dict[str, Any]:
    from adaos.services.applications.lifecycle import ApplicationLifecycleService
    from adaos.services.applications.test_acceptance import require_candidate_test_acceptance
    from adaos.services.artifact_pipeline.candidates import CandidateStore

    _, subnet, _, key = _mutation_identity(actor_ref, subnet_ref, capability, idempotency_key,
                                           required_capability="applications.publish")
    ctx = require_ctx("sdk.applications")
    owner = getattr(ctx, "authority_context", None) or ctx
    lifecycle = ApplicationLifecycleService(owner, store=_service().store).snapshot(application_id, webspace_id=webspace_id)

    def verify_beta(candidate_id: str):
        candidate = CandidateStore(_state_dir() / "artifact_pipeline" / "candidates").load(candidate_id)
        require_candidate_test_acceptance(owner, candidate)

    return _release_links().issue(application_id, stage=stage, release_digest=release_digest,
        expected_revision=expected_revision, publisher_ref=subnet, recipient_ref=recipient_ref, expires_at=expires_at,
        idempotency_key=key, lifecycle=lifecycle, verify_beta=verify_beta)


def plan_release_link_install(link: str, *, actor_ref: str, subnet_ref: str, capability: str,
                              webspace_id: str = "desktop") -> dict[str, Any]:
    from adaos.services.applications.release_links import parse_release_link

    _, link_id, _ = parse_release_link(link)
    actor, subnet, _, _ = _mutation_identity(actor_ref, subnet_ref, capability, link_id,
                                              required_capability="applications.plan")
    return _release_links().plan_install(link, actor_ref=actor, subnet_ref=subnet, webspace_id=webspace_id)


def revoke_release_link(link_id: str, *, actor_ref: str, subnet_ref: str, capability: str) -> dict[str, Any]:
    _mutation_identity(actor_ref, subnet_ref, capability, link_id, required_capability="applications.publish")
    return _release_links().revoke(link_id)


def issue_trial_access(
    application_id: str,
    *,
    publisher_ref: str,
    recipient_subnet_ref: str,
    recipient_key_ref: str,
    scope: str,
    expires_at: str,
    allowed_zones: tuple[str, ...],
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    release_digest: str | None = None,
    max_uses: int = 1,
) -> dict[str, Any]:
    _, subnet, _, _ = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.apply",
    )
    if publisher_ref != subnet:
        raise ValueError("publisher_ref must match the authorized subnet")
    return TrialAccessService(_service()).issue(
        application_id,
        publisher_ref=publisher_ref,
        recipient_subnet_ref=recipient_subnet_ref,
        recipient_key_ref=recipient_key_ref,
        scope=scope,
        expires_at=expires_at,
        allowed_zones=allowed_zones,
        idempotency_key=idempotency_key,
        release_digest=release_digest,
        max_uses=max_uses,
    )


def resolve_trial_link(
    link: str,
    *,
    recipient_subnet_ref: str,
    recipient_key_ref: str,
    zone: str,
    actor_ref: str,
    capability: str,
    redemption_id: str,
) -> dict[str, Any]:
    """Resolve a prerelease Trial link before a reviewed Application install."""
    _mutation_identity(
        actor_ref,
        recipient_subnet_ref,
        capability,
        redemption_id,
        required_capability="applications.trial.redeem",
    )
    return TrialAccessService(_service()).resolve(
        link,
        recipient_subnet_ref=recipient_subnet_ref,
        recipient_key_ref=recipient_key_ref,
        zone=zone,
        redemption_id=redemption_id,
    )


def plan_trial_link_install(
    link: str,
    *,
    recipient_key_ref: str,
    zone: str,
    redemption_id: str,
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    data_policy: str = "retain",
) -> dict[str, Any]:
    actor, subnet, granted, key = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.trial.install",
    )
    service = _service()
    redemption = TrialAccessService(service).resolve(
        link,
        recipient_subnet_ref=subnet,
        recipient_key_ref=recipient_key_ref,
        zone=zone,
        redemption_id=redemption_id,
    )
    operation = service.plan_operation(
        str(redemption["application_id"]),
        "install",
        release_digest=str(redemption["release_digest"]),
        expected_revision=expected_revision,
        actor_ref=actor,
        subnet_ref=subnet,
        capability=granted,
        idempotency_key=key,
        data_policy=data_policy,
        access_redemption_id=str(redemption["redemption_id"]),
    )
    return {"redemption": dict(redemption), "operation": operation.to_dict()}


def revoke_trial_access(
    grant_id: str,
    *,
    publisher_ref: str,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    expected_revision: int,
) -> dict[str, Any]:
    _, subnet, _, _ = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        f"revoke:{grant_id}:{expected_revision}",
        required_capability="applications.apply",
    )
    if publisher_ref != subnet:
        raise ValueError("publisher_ref must match the authorized subnet")
    return (
        TrialAccessService(_service())
        .revoke(
            grant_id,
            publisher_ref=publisher_ref,
            expected_revision=expected_revision,
        )
        .to_dict()
    )


def plan_install(
    application_id: str,
    *,
    release_digest: str | None,
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    data_policy: str = "retain",
    access_redemption_id: str | None = None,
    webspace_id: str = "desktop",
) -> dict[str, Any]:
    actor, subnet, granted, key = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.plan",
    )
    return (
        _service()
        .plan_operation(
            application_id,
            "install",
            release_digest=release_digest,
            expected_revision=expected_revision,
            actor_ref=actor,
            subnet_ref=subnet,
            capability=granted,
            idempotency_key=key,
            data_policy=data_policy,
            access_redemption_id=access_redemption_id,
            webspace_id=webspace_id,
        )
        .to_dict()
    )


def plan_update(
    application_id: str,
    *,
    release_digest: str | None,
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    access_redemption_id: str | None = None,
    webspace_id: str = "desktop",
) -> dict[str, Any]:
    actor, subnet, granted, key = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.plan",
    )
    return (
        _service()
        .plan_operation(
            application_id,
            "update",
            release_digest=release_digest,
            expected_revision=expected_revision,
            actor_ref=actor,
            subnet_ref=subnet,
            capability=granted,
            idempotency_key=key,
            access_redemption_id=access_redemption_id,
            webspace_id=webspace_id,
        )
        .to_dict()
    )


def assess_updates(
    *,
    application_ids: Sequence[str] | None = None,
    webspace_id: str = "desktop",
) -> dict[str, Any]:
    """Return a bounded, side-effect-free Application update assessment."""
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    max_items = 100
    requested = {
        str(value or "").strip()
        for value in (application_ids or ())
        if str(value or "").strip()
    }
    if len(requested) > max_items:
        raise ValueError(f"application_ids cannot contain more than {max_items} items")
    page = None
    if requested:
        page = _indexed_summary_page(
            installed_only=True, catalog_only=False, available_only=False, include_projects=False,
            owner_application_id=None, query=None, offset=0, limit=len(requested), webspace_id=webspace_id,
            candidate_ids=tuple(sorted(requested)),
        )
        if page is None and _application_registry_profile_required():
            raise NavigationProjectionUnavailable("registry_profile_unprepared")
    if page is not None:
        models = page.models
    else:
        models = list_applications(installed_only=True, include_development=False,
                                   webspace_id=webspace_id, view="summary", limit=None if requested else max_items + 1)
        if requested:
            models = [model for model in models
                      if str((model.get("application") or {}).get("application_id") or "") in requested]
    if len(models) > max_items:
        raise ValueError(
            f"update assessment is limited to {max_items} Applications; "
            "provide application_ids to narrow the scope"
        )
    items = []
    for model in models:
        application = model.get("application") or {}
        installation = model.get("installation") or {}
        active_release = model.get("active_release") or {}
        effective = model.get("update_offer") or model.get("effective_release") or {}
        target_digest = effective.get("release_digest")
        target_release = effective.get("release") or {}
        if target_digest:
            target_release = next((release for key in ("prerelease_release", "marketplace_release", "installed_release")
                                   if (release := model.get(key)) and release.get("release_digest") == target_digest),
                                  target_release)
        item = {
            "application_id": str(application.get("application_id") or ""),
            "title": str(
                (application.get("display") or {}).get("title")
                or application.get("application_id")
                or ""
            ),
            "installed_version": active_release.get("version"),
            "available_version": target_release.get("version"),
            "target_release_digest": target_digest,
            "installation_revision": installation.get("revision"),
            "update_available": bool(model.get("update_available")),
            "eligible": bool(
                model.get("update_available")
                and installation
                and application.get("aggregate_backed", True)
            ),
            "attention": deepcopy(model.get("attention") or {}),
        }
        if model.get("update_available") and not item["eligible"]:
            item["blocked_reason"] = (
                "stable_installation_required"
                if not installation
                else "aggregate_lifecycle_required"
            )
        items.append(item)
    items.sort(
        key=lambda item: (
            not item["eligible"],
            item["title"].casefold(),
            item["application_id"],
        )
    )
    return {
        "schema": "adaos.application.update_assessment.v1",
        "assessed_count": len(items),
        "update_count": sum(1 for item in items if item["update_available"]),
        "eligible_count": sum(1 for item in items if item["eligible"]),
        "blocked_count": sum(1 for item in items if item.get("blocked_reason")),
        "items": items,
    }


def plan_available_updates(
    *,
    application_ids: Sequence[str] | None,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    webspace_id: str = "desktop",
) -> dict[str, Any]:
    """Create one durable review record containing exact per-Application plans."""

    actor, subnet, _, key = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.plan",
    )
    store = ApplicationUpdateBatchStore(_state_dir())
    batch_id = update_batch_id(subnet, key)
    try:
        return store.get(batch_id)
    except FileNotFoundError:
        pass

    assessment = assess_updates(
        application_ids=application_ids,
        webspace_id=webspace_id,
    )
    operations = []
    skipped = []
    for item in assessment["items"]:
        if not item["eligible"]:
            if item["update_available"]:
                skipped.append(
                    {
                        "application_id": item["application_id"],
                        "reason": item.get("blocked_reason") or "not_eligible",
                    }
                )
            continue
        child_key = (
            "batch-update:"
            + canonical_payload_digest(
                {"batch_id": batch_id, "application_id": item["application_id"]}
            ).split(":", 1)[1]
        )
        operation = plan_update(
            item["application_id"],
            release_digest=item["target_release_digest"],
            expected_revision=int(item["installation_revision"] or 0),
            actor_ref=actor,
            subnet_ref=subnet,
            capability="applications.plan",
            idempotency_key=child_key,
        )
        operations.append(
            {
                "application_id": item["application_id"],
                "title": item["title"],
                "installed_version": item["installed_version"],
                "available_version": item["available_version"],
                "target_release_digest": item["target_release_digest"],
                "expected_revision": int(item["installation_revision"] or 0),
                "operation_id": operation["operation_id"],
                "operation_plan_digest": operation["plan_digest"],
                "apply_idempotency_key": child_key,
                "status": "planned",
            }
        )
    created_at = utc_now()
    digest_payload = {
        "schema": "adaos.application.update_batch_plan.v1",
        "batch_id": batch_id,
        "subnet_ref": subnet,
        "webspace_id": str(webspace_id or "desktop").strip() or "desktop",
        "operations": [
            {
                key: item[key]
                for key in (
                    "application_id",
                    "operation_id",
                    "operation_plan_digest",
                )
            }
            for item in operations
        ],
    }
    batch = {
        "schema": "adaos.application.update_batch.v1",
        "batch_id": batch_id,
        "status": "planned",
        "actor_ref": actor,
        "subnet_ref": subnet,
        "idempotency_key": key,
        "webspace_id": digest_payload["webspace_id"],
        "plan_digest": canonical_payload_digest(digest_payload),
        "assessment": assessment,
        "operations": operations,
        "skipped": skipped,
        "created_at": created_at,
        "updated_at": created_at,
    }
    return store.save(batch)


def get_update_batch(batch_id: str) -> dict[str, Any]:
    return ApplicationUpdateBatchStore(_state_dir()).get(batch_id)


def apply_update_batch(
    batch_id: str,
    *,
    plan_digest: str,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    webspace_id: str = "desktop",
) -> dict[str, Any]:
    """Apply or resume an exact reviewed update batch with durable partial results."""

    actor, subnet, _, key = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.apply",
    )
    store = ApplicationUpdateBatchStore(_state_dir())
    batch = store.get(batch_id)
    if batch.get("subnet_ref") != subnet:
        raise ValueError("Application update batch belongs to another subnet")
    if batch.get("plan_digest") != str(plan_digest or "").strip():
        raise ValueError("Application update batch plan digest does not match")
    if batch.get("status") == "succeeded":
        return batch
    known_apply_key = str(batch.get("apply_idempotency_key") or "")
    if known_apply_key and known_apply_key != key:
        raise ValueError("Application update batch apply identity does not match")
    batch["apply_idempotency_key"] = key
    batch["status"] = "applying"
    batch["updated_at"] = utc_now()
    store.save(batch)

    outcomes = list(batch.get("operations") or [])
    for index, item in enumerate(outcomes):
        if item.get("status") == "succeeded":
            continue
        try:
            # A preceding update may have atomically rebound this Application's
            # shared CBS runtime.  That advances only its installation revision;
            # the reviewed target release is unchanged.  Derive and persist an
            # exact continuation plan from that signed local receipt instead of
            # failing the remainder of the reviewed batch on a stale revision.
            rebound = next(
                (
                    value
                    for previous in outcomes[:index]
                    if previous.get("status") == "succeeded"
                    for value in (
                        ((previous.get("receipt") or {}).get("result") or {}).get(
                            "shared_dependency_rebindings"
                        )
                        or ()
                    )
                    if isinstance(value, Mapping)
                    and str(value.get("application_id") or "")
                    == str(item.get("application_id") or "")
                ),
                None,
            )
            if rebound is not None:
                rebound_revision = int(rebound.get("revision") or 0)
                if rebound_revision <= int(item.get("expected_revision") or 0):
                    raise ValueError(
                        "shared dependency continuation revision is invalid"
                    )
                original_operation_id = str(item.get("operation_id") or "")
                continuation_key = (
                    "batch-continuation:"
                    + canonical_payload_digest(
                        {
                            "batch_id": batch_id,
                            "application_id": item.get("application_id"),
                            "target_release_digest": item.get(
                                "target_release_digest"
                            ),
                            "rebound_revision": rebound_revision,
                            "original_operation_id": original_operation_id,
                        }
                    ).split(":", 1)[1]
                )
                continuation = plan_update(
                    str(item.get("application_id") or ""),
                    release_digest=str(item.get("target_release_digest") or ""),
                    expected_revision=rebound_revision,
                    actor_ref=actor,
                    subnet_ref=subnet,
                    capability="applications.plan",
                    idempotency_key=continuation_key,
                )
                item["superseded_operation_id"] = original_operation_id
                item["operation_id"] = continuation["operation_id"]
                item["operation_plan_digest"] = continuation["plan_digest"]
                item["apply_idempotency_key"] = continuation_key
                item["expected_revision"] = rebound_revision
                item["continuation"] = {
                    "reason": "shared_dependency_rebinding",
                    "authority_digest": canonical_payload_digest(
                        {
                            "batch_plan_digest": batch.get("plan_digest"),
                            "target_release_digest": item.get(
                                "target_release_digest"
                            ),
                            "rebound_installation": dict(rebound),
                        }
                    ),
                }
                batch["operations"] = outcomes
                batch["updated_at"] = utc_now()
                store.save(batch)
            receipt = apply_operation(
                str(item.get("operation_id") or ""),
                plan_digest=str(item.get("operation_plan_digest") or ""),
                actor_ref=actor,
                subnet_ref=subnet,
                capability="applications.apply",
                idempotency_key=str(item.get("apply_idempotency_key") or ""),
                webspace_id=str(webspace_id or batch.get("webspace_id") or "desktop"),
            )
            item["status"] = str(receipt.get("status") or "unknown")
            item["receipt"] = receipt
        except Exception as exc:  # Preserve each independent result for recovery.
            item["status"] = "failed"
            item["error"] = {
                "type": type(exc).__name__,
                "message": str(exc)[:500],
            }
        outcomes[index] = item
        batch["operations"] = outcomes
        batch["updated_at"] = utc_now()
        store.save(batch)

    succeeded = sum(1 for item in outcomes if item.get("status") == "succeeded")
    failed = len(outcomes) - succeeded
    batch["status"] = (
        "succeeded" if failed == 0 else ("failed" if succeeded == 0 else "partial")
    )
    batch["summary"] = {
        "total": len(outcomes),
        "succeeded": succeeded,
        "failed": failed,
        "skipped": len(batch.get("skipped") or []),
    }
    batch["updated_at"] = utc_now()
    return store.save(batch)


def plan_remove(
    application_id: str,
    *,
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    data_policy: str = "retain",
) -> dict[str, Any]:
    actor, subnet, granted, key = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.plan",
    )
    # Beta-only is a real operational installation, not an absent Stable
    # installation. Keep the legacy reviewed remove signature and bind the
    # resulting Core plan to fresh exact runtime revisions.
    service = _service()
    try:
        installation = service.store.get_installation(application_id)
    except FileNotFoundError:
        installation = None
    if installation is None or installation.status == "removed":
        edition = service.store.read_application_runtime_channel(application_id).selected_edition
        if edition is not None and edition.source == "local_trial":
            if data_policy != "retain":
                raise ValueError("Beta-only uninstall retains isolated data; destructive purge requires a separate reviewed adapter")
            lifecycle = get_lifecycle(application_id)
            return plan_lifecycle(application_id, "uninstall_beta", expected_revision=lifecycle["revision"],
                actor_ref=actor, subnet_ref=subnet, capability=granted, idempotency_key=key)
    return (
        _service()
        .plan_operation(
            application_id,
            "remove",
            expected_revision=expected_revision,
            actor_ref=actor,
            subnet_ref=subnet,
            capability=granted,
            idempotency_key=key,
            data_policy=data_policy,
        )
        .to_dict()
    )


def plan_relocate_component(
    application_id: str,
    *,
    component_ref: str,
    target_node_id: str,
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    """Plan an exact CAS-guarded change to one component placement."""

    actor, subnet, granted, key = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.plan",
    )
    return (
        _service()
        .plan_operation(
            application_id,
            "relocate_component",
            component_ref=component_ref,
            target_node_id=target_node_id,
            expected_revision=expected_revision,
            actor_ref=actor,
            subnet_ref=subnet,
            capability=granted,
            idempotency_key=key,
        )
        .to_dict()
    )


def plan_install_component(
    application_id: str,
    *,
    component_ref: str,
    target_node_id: str,
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    """Plan re-enabling one release component on an exact target node."""

    actor, subnet, granted, key = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.plan",
    )
    return (
        _service()
        .plan_operation(
            application_id,
            "install_component",
            component_ref=component_ref,
            target_node_id=target_node_id,
            expected_revision=expected_revision,
            actor_ref=actor,
            subnet_ref=subnet,
            capability=granted,
            idempotency_key=key,
        )
        .to_dict()
    )


def plan_remove_component(
    application_id: str,
    *,
    component_ref: str,
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
) -> dict[str, Any]:
    """Plan selective component uninstall without removing the Application."""

    actor, subnet, granted, key = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.plan",
    )
    return (
        _service()
        .plan_operation(
            application_id,
            "remove_component",
            component_ref=component_ref,
            expected_revision=expected_revision,
            actor_ref=actor,
            subnet_ref=subnet,
            capability=granted,
            idempotency_key=key,
        )
        .to_dict()
    )


def plan_update_track(
    application_id: str,
    *,
    update_track: str,
    update_policy: str,
    paused: bool,
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    pinned_release_digest: str | None = None,
) -> dict[str, Any]:
    """Plan stable or prerelease Application install/update track selection."""
    actor, subnet, granted, key = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.plan",
    )
    return (
        _service()
        .plan_operation(
            application_id,
            "select_track",
            expected_revision=expected_revision,
            actor_ref=actor,
            subnet_ref=subnet,
            capability=granted,
            idempotency_key=key,
            update_track=update_track,
            update_policy=update_policy,
            paused=paused,
            pinned_release_digest=pinned_release_digest,
        )
        .to_dict()
    )


def apply_operation(
    operation_id: str,
    *,
    plan_digest: str,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    idempotency_key: str,
    webspace_id: str = "desktop",
) -> dict[str, Any]:
    if not str(plan_digest or "").startswith("sha256:"):
        raise ValueError("plan_digest is required")
    if not str(idempotency_key or "").strip():
        raise ValueError("idempotency_key is required")
    actor, subnet, granted, key = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        idempotency_key,
        required_capability="applications.apply",
    )
    if operation_id.startswith("applifecycle."):
        result = apply_lifecycle_operation(operation_id, plan_digest=plan_digest, actor_ref=actor,
            subnet_ref=subnet, capability=granted, idempotency_key=key)
    else:
        result = (
            _service()
            .apply_operation(
                operation_id,
                plan_digest=plan_digest,
                idempotency_key=key,
                actor_ref=actor,
                subnet_ref=subnet,
                capability=granted,
            )
            .to_dict()
        )
    kind = str(result.get("kind") or "").strip()
    application_id = str(result.get("application_id") or "").strip()
    if (
        str(result.get("status") or "").strip() == "succeeded"
        and application_id
        and kind in {"install", "remove"}
    ):
        try:
            result["home"] = _sync_home_installation(
                application_id,
                installed=kind == "install",
                webspace_id=str(webspace_id or "desktop").strip() or "desktop",
            )
        except (FileNotFoundError, OSError, RuntimeError, ValueError) as exc:
            result["home"] = {
                "schema": "adaos.application.home_projection.v1",
                "application_id": application_id,
                "webspace_id": str(webspace_id or "desktop").strip() or "desktop",
                "status": "sync_failed",
                "error": type(exc).__name__,
            }
    return result


def select_runtime(
    *,
    webspace_id: str,
    application_id: str,
    source: str,
    release_digest: str,
    runtime_root_ref: str,
    expected_revision: int,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
) -> dict[str, Any]:
    actor, subnet, granted, _ = _mutation_identity(
        actor_ref,
        subnet_ref,
        capability,
        f"runtime-selection:{webspace_id}:{application_id}:{expected_revision}",
        required_capability="applications.apply",
    )
    selection: RuntimeSelection = _service().select_runtime(
        webspace_id=webspace_id,
        application_id=application_id,
        source=source,
        release_digest=release_digest,
        runtime_root_ref=runtime_root_ref,
        expected_revision=expected_revision,
        actor_ref=actor,
        subnet_ref=subnet,
        capability=granted,
    )
    return selection.to_dict()


def simulate_removal(
    application_id: str, *, data_policy: str = "retain"
) -> dict[str, Any]:
    return _service().simulate_removal(application_id, data_policy=data_policy)


def explain_plan(operation_id: str) -> dict[str, Any]:
    from adaos.services.applications.execution_outcome import execution_error

    operation = _service().store.get_operation(operation_id)
    error = execution_error(operation.result)
    return {
        "operation_id": operation.operation_id,
        "plan_digest": operation.plan_digest,
        "plan": dict(operation.plan),
        "conflicts": list(operation.plan.get("conflicts") or []),
        "requires_snapshot": bool(
            (operation.plan.get("snapshot") or {}).get("required")
        ),
        **({"current_blocker": error} if error and error["phase"] == "review" else {}),
    }


__all__ = [
    "accept_development_report",
    "review_development_reports",
    "apply_operation",
    "apply_update_batch",
    "assess_updates",
    "change_application_access",
    "decide_application_access",
    "explain_plan",
    "export_application_access_snapshot",
    "get_application",
    "get_current_builder_application",
    "get_component_application_owners",
    "get_component_application_owner_index",
    "get_application_access_surface",
    "get_application_setup",
    "get_application_privacy_report",
    "get_application_placement_options",
    "get_application_update_review",
    "get_development_report",
    "get_development_report_status",
    "get_development_report_triage",
    "get_identity",
    "get_operation",
    "get_prerelease_rollout",
    "get_runtime_selection",
    "get_placed_release",
    "get_runtime_revisions",
    "get_lifecycle",
    "get_lifecycle_for_source",
    "get_edition_facts",
    "plan_source_alignment",
    "apply_source_alignment",
    "list_lifecycle_operations",
    "plan_lifecycle",
    "apply_lifecycle_operation",
    "finalize_local_beta",
    "cancel_operation",
    "recover_core_operation",
    "list_trials",
    "poll_lifecycle_events",
    "prepare_local_trial",
    "decide_local_candidate",
    "get_subscription",
    "read_application_tool_interface",
    "get_update_batch",
    "get_users_access_surface",
    "grant_application_access",
    "import_application_access_snapshot",
    "issue_trial_access",
    "list_application_access",
    "list_application_access_audit",
    "list_application_access_reviews",
    "list_application_components",
    "list_application_placements",
    "list_applications",
    "read_application_catalog_change_snapshot",
    "read_application_catalog_changes",
    "read_application_catalog_entry",
    "read_application_catalog_page",
    "read_federated_application_release",
    "read_node_application_availability",
    "read_application_cbs_summary",
    "list_application_cbs_requirements",
    "list_application_cbs_requirement_contracts",
    "list_application_cbs_dependency_impact",
    "list_application_package_impact",
    "list_system_application_summaries",
    "list_catalog",
    "list_development_projects",
    "operation_activity_contract",
    "list_development_report_appeals",
    "list_development_report_intakes",
    "list_development_reports",
    "list_home_targets",
    "list_operations",
    "list_publisher_development_report_appeals",
    "list_releases",
    "list_trial_access",
    "plan_install",
    "plan_install_component",
    "plan_relocate_component",
    "plan_remove",
    "plan_remove_component",
    "issue_release_link",
    "plan_release_link_install",
    "revoke_release_link",
    "plan_trial_link_install",
    "plan_update",
    "plan_available_updates",
    "plan_update_track",
    "poll_operation_events",
    "profile_application_permissions",
    "put_application_connected_account",
    "record_prerelease_health",
    "reorder_home_application",
    "request_development_report_resync",
    "resolve_development_report_appeal",
    "resolve_trial_link",
    "revoke_application_access",
    "revoke_trial_access",
    "select_runtime",
    "set_home_pinned",
    "set_home_pinned_many",
    "set_development_report_status",
    "set_prerelease_rollout",
    "simulate_application_access",
    "simulate_removal",
    "submit_development_report",
    "list_publication_reports",
    "submit_development_report_appeal",
    "sync_development_reports",
    "triage_development_report",
    "update_application_configuration",
    "update_application_credential",
    "update_provider_configuration",
    "verify_application_release",
    "verify_development_report_release",
]
