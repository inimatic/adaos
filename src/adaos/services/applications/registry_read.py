"""The first Application implementation of the internal RegistryReadPort.

This adapter serves the existing summary model and its current membership
cut. It requires a trusted ingress policy delegate; it does not translate
an asserted ActorContext into authority, grant access, or retain snapshots.
Operation/placement/Home observations inside the summary have their own
owners and are not frozen by the membership checkpoint.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import re
import sqlite3
from typing import Any, Literal

from adaos.domain.application_access import canonical_payload_digest
from adaos.domain.personalization_access import ActorContext, ScopeRef
from adaos.ports.resource_registry import (
    MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_CURSOR_LENGTH,
    MAX_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_RESOURCE_REF_LENGTH,
    DEFAULT_REGISTRY_PAGE_ITEMS,
    RegistryChange, RegistryChangeBatch, RegistryCursorCodec, RegistryCut, RegistryPage,
    RegistryPolicyObservation, RegistryReadConstraint, RegistryRecord,
    describe_current_registry_profile,
)

from .node_availability import (
    NODE_AVAILABILITY_CAPABILITY, NODE_AVAILABILITY_RESOURCE_KIND,
    NodeAvailabilityFact, NodeAvailabilityUnavailable,
)
from .presentation import browser_application_card
from .registry_catalog import CatalogSummaryPage
from .registry_cbs_dependencies import CBS_ASSESSMENT_REF_PATTERN, CBS_IMPACT_KINDS
from .registry_changes import CatalogChangeSlice
from .registry_federation import (
    FEDERATED_RELEASE_COLLECTION, FEDERATED_RELEASE_RESOURCE_KIND, FederatedReleaseAddress,
)
from .registry_navigation import NavigationProjectionUnavailable
from .release_tool_interfaces import RELEASE_TOOL_INTERFACE_KIND, ReleaseToolInterfaceAddress


_COLLECTION = "applications:catalog"
_AGGREGATE_COLLECTION = "applications:aggregate_catalog"
_INSTALLED_AGGREGATE_COLLECTION = "applications:installed_aggregate_catalog"
_PUBLIC_AGGREGATE_COLLECTION = "applications:public_aggregate_catalog"
INSTALLED_BROWSER_OBSERVATION_COLLECTION = "applications:installed_catalog_observation"
MARKETPLACE_BROWSER_OBSERVATION_COLLECTION = "applications:marketplace_catalog_observation"
BROWSER_CATALOG_OBSERVATION_COLLECTIONS = {
    INSTALLED_BROWSER_OBSERVATION_COLLECTION: _INSTALLED_AGGREGATE_COLLECTION,
    MARKETPLACE_BROWSER_OBSERVATION_COLLECTION: _PUBLIC_AGGREGATE_COLLECTION,
}
_FILTERED_AGGREGATE_COLLECTIONS = {
    _INSTALLED_AGGREGATE_COLLECTION: "installed_only",
    _PUBLIC_AGGREGATE_COLLECTION: "catalog_only",
}
_CBS_COLLECTION = "applications:cbs_lifecycle"
_TOOL_INTERFACE_COLLECTION = "applications:release_tool_interface"
_TOOL_INTERFACE_NAMESPACE = "application.registry.release-tool-interface.v1"
_NODE_AVAILABILITY_COLLECTION = "applications:node_availability"
_NODE_AVAILABILITY_NAMESPACE = "application.registry.node-availability.v1"
_CBS_REQUIREMENTS_COLLECTION = "applications:cbs_requirements"
_CBS_REQUIREMENTS_NAMESPACE = "application.registry.cbs-requirements.v1"
_CBS_REQUIREMENT_CONTRACTS_COLLECTION = "applications:cbs_requirement_contracts"
_CBS_REQUIREMENT_CONTRACTS_NAMESPACE = "application.registry.cbs-requirement-contracts.v1"
_PACKAGE_IMPACT_COLLECTION = "applications:installed_package_impact"
_PACKAGE_IMPACT_NAMESPACE = "application.registry.installed-package-impact.v1"
_CBS_IMPACT_COLLECTION = "applications:installed_cbs_dependency_impact"
_CBS_IMPACT_NAMESPACE = "application.registry.installed-cbs-dependency-impact.v1"
_DASHBOARD_COLLECTION = "applications:desktop_dashboard"
_DASHBOARD_NAMESPACE = "application.registry.desktop-dashboard.v1"
_DEVELOPMENTS_COLLECTION = "applications:developments"
_DEVELOPMENTS_NAMESPACE = "application.registry.developments.v1"
_DEVELOPMENT_CBS_COLLECTION = "applications:development_cbs"
_DEVELOPMENT_CBS_NAMESPACE = "application.registry.development-cbs.v1"
DEVELOPMENT_CBS_TOOL = "applications.development.list_cbs_requirements"
DEVELOPMENT_CBS_CAPABILITY = "applications.develop"
OWNER_DEVELOPMENT_CBS = "local_development_cbs"
_INSTALLED_ATTENTION_COLLECTION = "applications:installed_attention"
_INSTALLED_ATTENTION_NAMESPACE = "application.registry.installed-attention.v1"
OWNER_APPLICATION_BROWSER = "owner_application_browser"
OWNER_DESKTOP_DASHBOARD_CONTROLS = "node_owner_application_dashboard_controls"
_CURRENT_CUT_NAMESPACE = "application.registry.membership-cut.v1"
_CHANGE_NAMESPACE = "application.registry.change-cut.v1"
_CURRENT_CUT_FIELD_MASK = "application-membership.v1"
_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
PACKAGE_IMPACT_COMPONENT_PATTERN = r"^(skill|scenario):[a-z0-9][a-z0-9_.-]*$"
_PACKAGE_COMPONENT = re.compile(PACKAGE_IMPACT_COMPONENT_PATTERN)
_FILTERS = ("installed_only", "catalog_only", "available_only", "include_projects")
_REQUEST_FIELDS = frozenset((*_FILTERS, "owner_application_id", "query", "webspace_id", "offset", "limit", "cursor", "view", "aggregate_only"))
_BROWSER_CATALOG_FIELDS = frozenset({"view", "webspace_id", "limit", "cursor", "title", "sort"})
_MARKETPLACE_FIELDS = _BROWSER_CATALOG_FIELDS | {"installed"}
_BROWSER_ATTENTION_FILTERS = ("all", "current", "action_required", "progressing", "degraded")


def application_registry_read_profile() -> dict[str, Any]:
    """One description shared by the actual provider, Root and SDK discovery."""
    profile = describe_current_registry_profile(
        provider="applications", resource_kind="application", capability="applications.read",
        collection=_COLLECTION, change_collection=_AGGREGATE_COLLECTION,
        snapshot_query={"view": "summary", "aggregate_only": True, "include_projects": True,
                        "offset": 0, "cursor": ""},
        explicit_subnet_scope=False,
        cut_binding="same_authority_collection_query_actor_visibility",
        covers=("catalog_membership", "committed_application_aggregate_revisions"),
        excludes=("legacy_project_only_alias_changes", "independently_hydrated_operation_state",
                  "independently_hydrated_placement_state", "independently_hydrated_home_state",
                  "execution_and_data_readiness"),
    )
    changes = profile["changes"]
    return {
        **profile,
        "installed_changes": {
            **changes, "collection_ref": _INSTALLED_AGGREGATE_COLLECTION, "filtered": True,
            "snapshot_query": {**changes["snapshot_query"], "installed_only": True},
        },
        "public_catalog_changes": {
            **changes, "collection_ref": _PUBLIC_AGGREGATE_COLLECTION, "filtered": True,
            "snapshot_query": {**changes["snapshot_query"], "catalog_only": True},
        },
    }


def federated_release_read_profile() -> dict[str, Any]:
    return describe_current_registry_profile(
        provider="applications", resource_kind=FEDERATED_RELEASE_RESOURCE_KIND, capability="applications.read",
        collection=FEDERATED_RELEASE_COLLECTION, change_collection=None, snapshot_query=None,
        explicit_subnet_scope=False, cut_binding="same_receiving_authority_release_actor_visibility_and_bundle",
        covers=("signed_public_release", "signed_availability", "declared_channels"),
        excludes=("selected_channels", "installation", "placement", "entitlement"),
        supports_at_least=False, supports_query=False,
    )


def node_availability_read_profile() -> dict[str, Any]:
    return describe_current_registry_profile(
        provider="applications", resource_kind=NODE_AVAILABILITY_RESOURCE_KIND, capability=NODE_AVAILABILITY_CAPABILITY,
        collection=_NODE_AVAILABILITY_COLLECTION, change_collection=None, snapshot_query=None,
        explicit_subnet_scope=True, cut_binding="same_application_node_actor_visibility_and_availability",
        covers=("current_node_installation", "selected_edition", "runtime_admission", "declared_delivery_counts",
                "signed_federated_node_availability"),
        excludes=("execution_authority", "workspace_placement", "member_credentials", "live_skill_health"),
        supports_at_least=False, supports_query=False,
    )


def cbs_summary_read_profile() -> dict[str, Any]:
    return describe_current_registry_profile(
        provider="applications", resource_kind="application", capability="applications.read",
        collection=_CBS_COLLECTION, change_collection=None, snapshot_query=None,
        explicit_subnet_scope=False, cut_binding="same_application_authority_actor_visibility_and_summary",
        covers=("selected_release", "cbs_stage_summary", "retained_evidence_summary", "committed_binding_provider_observation_summary"),
        excludes=("requirement_payloads", "binding_provenance", "live_provider_readiness", "execution_authority"),
        supports_at_least=False, supports_query=False,
    )


def release_tool_interface_read_profile() -> dict[str, Any]:
    return describe_current_registry_profile(
        provider="applications", resource_kind=RELEASE_TOOL_INTERFACE_KIND, capability="applications.read",
        collection=_TOOL_INTERFACE_COLLECTION, change_collection=None, snapshot_query=None,
        explicit_subnet_scope=False, cut_binding="same_application_release_skill_tool_and_actor_visibility",
        covers=("immutable_package_identity", "input_output_schema_digests", "declared_tool_policy_digest",
                "authored_logical_operation_and_contract_identities"),
        excludes=("protected_policy_payload", "runtime_slot_selection", "live_binding", "execution_authority"),
        supports_at_least=False, supports_query=False,
    )


def cbs_requirements_read_profile() -> dict[str, Any]:
    return describe_current_registry_profile(
        provider="applications", resource_kind="application_requirement", capability="applications.read",
        collection=_CBS_REQUIREMENTS_COLLECTION, change_collection=None, snapshot_query=None,
        explicit_subnet_scope=False, cut_binding="same_application_release_actor_visibility_and_requirement_source",
        covers=("selected_release_requirement_membership", "authored_requirement_ref_and_contract_range",
                "selected_capability_contract_identity",
                "retained_resolution_and_binding_digests"),
        excludes=("protected_binding_fields", "private_evidence_payloads", "live_readiness", "execution_authority"),
        supports_at_least=False,
    )


def cbs_requirement_contracts_read_profile() -> dict[str, Any]:
    return describe_current_registry_profile(
        provider="applications", resource_kind="application_requirement_contract", capability="applications.read",
        collection=_CBS_REQUIREMENT_CONTRACTS_COLLECTION, change_collection=None, snapshot_query=None,
        explicit_subnet_scope=False, cut_binding="same_application_release_requirement_admission_and_actor_visibility",
        covers=("primary_and_supporting_capability_contracts", "state_contracts", "binding_definition",
                "selected_resolution_and_reverse_impact_addresses"),
        excludes=("protected_binding_fields", "private_evidence_payloads", "live_readiness", "execution_authority"),
        supports_at_least=False,
    )


def development_cbs_read_profile() -> dict[str, Any]:
    return describe_current_registry_profile(
        provider="applications", resource_kind="project_requirement", capability=DEVELOPMENT_CBS_CAPABILITY,
        collection=_DEVELOPMENT_CBS_COLLECTION, change_collection=None, snapshot_query=None,
        explicit_subnet_scope=True, cut_binding="same_project_source_or_capability_relation_and_actor_visibility",
        covers=("accepted_development_source_digest", "authored_requirement_ref_and_contract_range",
                "generated_portable_requirements", "committed_development_capability_impact"),
        excludes=("selected_release", "provider_selection", "binding_or_state_authority", "execution_authority"),
        supports_at_least=False,
    )


def package_impact_read_profile() -> dict[str, Any]:
    return describe_current_registry_profile(
        provider="applications", resource_kind="application", capability="applications.read",
        collection=_PACKAGE_IMPACT_COLLECTION, change_collection=None, snapshot_query=None,
        explicit_subnet_scope=False, cut_binding="same_component_package_actor_visibility_and_installation_cut",
        covers=("installed_release", "declared_component", "resolved_package_dependency"),
        excludes=("selected_trial", "live_provider_readiness", "execution_authority"),
        supports_at_least=False,
    )


def cbs_dependency_impact_read_profile() -> dict[str, Any]:
    return describe_current_registry_profile(
        provider="applications", resource_kind="application", capability="applications.read",
        collection=_CBS_IMPACT_COLLECTION, change_collection=None, snapshot_query=None,
        explicit_subnet_scope=False, cut_binding="same_workspace_lock_actor_visibility_and_installation_cut",
        covers=("committed_native_cbs_members", "application_resolutions", "capability_contracts", "state_contracts", "binding_definitions",
                "binding_instance_revisions", "state_space_revisions", "evidence_assessments", "evidence_assessment_refs",
                "provider_observations_of_committed_binding_instances"),
        excludes=("candidate_admissions", "legacy_cbs_members", "live_dependency_readiness"),
        supports_at_least=False,
    )


def _read_current_page(**options) -> CatalogSummaryPage | None:
    from adaos.sdk.applications import _indexed_summary_page

    return _indexed_summary_page(**options)


def _read_catalog_changes(**options) -> CatalogChangeSlice | None:
    from adaos.sdk.applications import _current_catalog_changes

    return _current_catalog_changes(**options)


def _read_federated_release(address: FederatedReleaseAddress) -> dict[str, Any]:
    from adaos.sdk.applications import _state_dir
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    return ApplicationRegistryProjection(_state_dir()).federation.observe_release(
        address.metadata_root_key_id, address.application_id, address.release_digest,
    )


@dataclass(frozen=True, slots=True)
class _AddressedPage:
    source_revision: str
    records: tuple[RegistryRecord[dict[str, Any]], ...]
    has_more: bool
    # A progressively evaluated view proves the prefix used by the incoming
    # cursor separately from the rows it has just evaluated.
    resume_revision: str | None = None


class ApplicationRegistryReadProvider:
    """Bounded current summary reads behind the verified authority boundary.

    Authorization is checked before source access and again before any result
    is returned. The delegate must belong to trusted ingress; no default
    authorization exists. The current cursor binds the query, actor, scope,
    policy visibility and epoch/generation. An ``exact`` request succeeds only
    while its supplied cut is still current; a superseded cut requires resync.
    This provider does not retain historical exact payloads. The first change
    profile is the unfiltered aggregate collection, not a filtered visibility
    stream or a snapshot of independent placement/operation observations.
    """

    def __init__(
        self, *, authority_ref: str,
        authorize: Callable[[ActorContext, ScopeRef], RegistryPolicyObservation],
        cursor_codec: RegistryCursorCodec | None = None,
        read_page: Callable[..., CatalogSummaryPage | None] = _read_current_page,
        read_changes: Callable[..., CatalogChangeSlice | None] = _read_catalog_changes,
        read_node_availability: Callable[[str], tuple[NodeAvailabilityFact, str | None]] | None = None,
    ) -> None:
        if not authority_ref.strip() or not callable(authorize):
            raise ValueError("registry authority and policy delegate are required")
        self.authority_ref = authority_ref
        self.authorize = authorize
        self.cursor_codec = cursor_codec
        self.read_page = read_page
        self.read_changes = read_changes
        self.read_node_availability = read_node_availability

    @staticmethod
    def _failure(status, reason: str) -> RegistryPage:
        return RegistryPage(status=status, reason_code=reason)

    def _policy(self, actor: ActorContext, scope: ScopeRef) -> RegistryPolicyObservation:
        try:
            decision = self.authorize(actor, scope)
        except (OSError, RuntimeError, ValueError):
            return RegistryPolicyObservation(False)
        if not isinstance(decision, RegistryPolicyObservation) or not decision.allowed or not decision.visibility_ref:
            return RegistryPolicyObservation(False)
        return decision

    def _visibility_failure(
        self, actor: ActorContext, scope: ScopeRef, policy: RegistryPolicyObservation,
    ) -> tuple[Literal["denied", "resync_required"], str] | None:
        current = self._policy(actor, scope)
        if not current.allowed:
            return "denied", "registry_access_denied"
        if current.visibility_ref != policy.visibility_ref:
            return "resync_required", "registry_visibility_changed"
        return None

    @staticmethod
    def _normalize(request: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(request, Mapping) or set(request) - _REQUEST_FIELDS:
            raise ValueError("unsupported_registry_query_field")
        options: dict[str, Any] = {}
        for field in _FILTERS:
            value = request.get(field, False)
            if type(value) is not bool:
                raise ValueError("invalid_registry_filter")
            options[field] = value
        for field, maximum in (("owner_application_id", 128), ("query", 200), ("webspace_id", 160)):
            value = request.get(field)
            if value is not None and (not isinstance(value, str) or len(value) > maximum):
                raise ValueError("invalid_registry_filter")
            options[field] = str(value or "").strip() or None
        if options["owner_application_id"] is not None:
            options["owner_application_id"] = options["owner_application_id"].lower()
            if not _ID.fullmatch(options["owner_application_id"]):
                raise ValueError("invalid_registry_filter")
        if options["query"] is not None:
            options["query"] = options["query"].casefold()
        offset, limit = request.get("offset", 0), request.get("limit", DEFAULT_REGISTRY_PAGE_ITEMS)
        if (
            type(offset) is not int
            or not 0 <= offset < 2**63 - MAX_REGISTRY_PAGE_ITEMS - 1
            or type(limit) is not int
            or not 1 <= limit <= MAX_REGISTRY_PAGE_ITEMS
        ):
            raise ValueError("invalid_registry_page")
        cursor = request.get("cursor")
        if cursor is not None and (not isinstance(cursor, str) or len(cursor) > MAX_REGISTRY_CURSOR_LENGTH):
            raise ValueError("invalid_registry_cursor")
        if cursor and offset:
            raise ValueError("registry_cursor_offset_conflict")
        if request.get("view", "summary") != "summary":
            raise ValueError("unsupported_registry_view")
        aggregate_only = request.get("aggregate_only", False)
        if type(aggregate_only) is not bool:
            raise ValueError("invalid_registry_filter")
        if aggregate_only and (
            not options["include_projects"] or (options["installed_only"] and options["catalog_only"])
            or any(options[field] for field in ("available_only", "owner_application_id", "query", "webspace_id"))
        ):
            # Each journal cut corresponds to one complete aggregate membership profile.
            raise ValueError("unsupported_registry_change_profile")
        if aggregate_only and offset:
            raise ValueError("aggregate_registry_requires_cursor")
        return {**options, "offset": offset, "limit": limit, "cursor": cursor or None, "aggregate_only": aggregate_only}

    @classmethod
    def _normalize_browser_catalog(cls, request: Mapping[str, Any]) -> dict[str, Any]:
        marketplace = request["view"] == "marketplace"
        if set(request) - (_MARKETPLACE_FIELDS if marketplace else _BROWSER_CATALOG_FIELDS | {"attention"}):
            raise ValueError("unsupported_registry_query_field")
        title, installed = request.get("title", ""), request.get("installed")
        order = request.get("sort", "updated")
        attention = request.get("attention", "all")
        if (not isinstance(title, str) or len(title) > 200
                or (installed is not None and type(installed) is not bool)
                or order not in ("application", "updated") or attention not in _BROWSER_ATTENTION_FILTERS):
            raise ValueError("invalid_marketplace_filter" if marketplace else "invalid_installed_catalog_filter")
        membership = {"catalog_only": True} if marketplace else {"installed_only": True}
        options = cls._normalize({**membership, **{
            field: request[field] for field in ("webspace_id", "limit", "cursor") if field in request
        }})
        presentation = {"title": title.casefold(), "sort": order}
        if marketplace:
            return {**options, "marketplace": {**presentation, "installed": installed}}
        if attention != "all":
            options["attention"] = attention
        return {**options, "installed_presentation": presentation}

    def _change_binding(self, actor: ActorContext, scope: ScopeRef, visibility: str, collection: str) -> dict[str, Any]:
        return {"profile": collection, "actor": actor.to_dict(), "scope": scope.to_dict(),
                "visibility": visibility, "authority": self.authority_ref}

    def _change_cut(self, *, sequence: int, epoch: str, binding: Mapping[str, Any]) -> RegistryCut:
        token = self.cursor_codec.encode(namespace=_CHANGE_NAMESPACE, offset=sequence, query=binding,
                                         field_mask="aggregate-membership", content_digest=epoch)
        return RegistryCut(self.authority_ref, str(binding["profile"]), token)

    @staticmethod
    def _card_catalog_epoch(epoch: str) -> str:
        return canonical_payload_digest({"journal": epoch, "projection": "desktop_catalog_cards"})

    @staticmethod
    def _browser_observation_epoch(epoch: str, workspace_projects: int | None, home_pins: str) -> str:
        return canonical_payload_digest({"journal": epoch, "workspace_projects": workspace_projects, "home_pins": home_pins})

    def _filtered_continuation_cut(
        self, prior_token: str, current: RegistryCut, *, sequence: int, epoch: str,
        binding: Mapping[str, Any], actor: ActorContext, scope: ScopeRef, catalog_cards_only: bool,
        title: str,
    ) -> RegistryCut | RegistryPage[dict[str, Any]]:
        if not prior_token or prior_token == current.token:
            return current
        try:
            previous = RegistryCut(current.authority_ref, current.collection_ref, prior_token)
            start = self.cursor_codec.decode(prior_token, namespace=_CHANGE_NAMESPACE, query=binding,
                                             field_mask="aggregate-membership", content_digest=epoch)
        except (ValueError, TypeError):
            return self._failure("resync_required", "registry_cut_changed")
        except (OSError, RuntimeError):
            return self._failure("unavailable", "registry_cursor_unavailable")
        if start >= sequence:
            return self._failure("resync_required", "registry_cut_changed")
        # One matching event invalidates the page. A scope with no matching
        # events can prove continuity over the complete retained interval.
        batch = self._changes(after=previous, actor=actor, scope=scope, limit=1,
                              catalog_cards_only=catalog_cards_only, continuation_title=title)
        if batch.status != "ready":
            return self._failure(batch.status, batch.reason_code)
        if batch.changes or batch.next_cut != current:
            return self._failure("resync_required", "registry_cut_changed")
        return previous

    def _current_cut(
        self, *, generation: int, epoch: str, binding: Mapping[str, Any],
    ) -> RegistryCut:
        if self.cursor_codec is None:
            token = canonical_payload_digest({
                "schema": "adaos.application.registry_membership_cut.v1",
                "binding": binding,
                "epoch": epoch,
                "generation": generation,
            })
        else:
            token = self.cursor_codec.encode(
                namespace=_CURRENT_CUT_NAMESPACE,
                offset=generation,
                query=binding,
                field_mask=_CURRENT_CUT_FIELD_MASK,
                content_digest=epoch,
            )
        return RegistryCut(self.authority_ref, _COLLECTION, token)

    @staticmethod
    def _record(model: dict[str, Any]) -> RegistryRecord[dict[str, Any]]:
        application = model.get("application") or {}
        identity = str(application.get("application_id") or "")
        if not _ID.fullmatch(identity):
            raise ValueError("invalid_catalog_record_identity")
        if application.get("aggregate_backed") is False:
            # The compatibility row is a Project observation, not another
            # Application aggregate. Retain its authoritative manifest ref.
            project = model.get("workspace_project") or {}
            return RegistryRecord(f"project:{identity}", str(project.get("manifest_digest") or "legacy-unversioned"), model)
        revision = application.get("revision")
        if type(revision) is not int or revision < 1:
            raise ValueError("invalid_catalog_record_revision")
        return RegistryRecord(f"application:{identity}", revision, model)

    def _read(
        self, options: dict[str, Any], *, actor: ActorContext, scope: ScopeRef,
        read: RegistryReadConstraint, policy: RegistryPolicyObservation,
        exact_application_id: str | None = None,
        exact_project_id: str | None = None,
        exact_resource_ref: str | None = None,
        observe_changes: bool = False,
        observe_home_pins: bool = False,
    ) -> RegistryPage[dict[str, Any]]:
        if read.mode == "last_known":
            return self._failure("unsupported", "registry_retained_snapshot_unavailable")
        options = dict(options)
        aggregate_only = options.pop("aggregate_only")
        browser_continuation = (
            not aggregate_only and exact_resource_ref is None
            and read.mode == "current" and policy.visibility_ref == OWNER_APPLICATION_BROWSER
            and self.cursor_codec is not None and self.cursor_codec.decode_position is not None
        )
        installed_continuation = browser_continuation and options["installed_only"]
        collection = _COLLECTION
        if aggregate_only:
            collection = next((name for name, flag in _FILTERED_AGGREGATE_COLLECTIONS.items() if options[flag]),
                              _AGGREGATE_COLLECTION)
        if read.cut is not None and (read.cut.authority_ref, read.cut.collection_ref) != (self.authority_ref, collection):
            return self._failure("resync_required", "registry_cut_mismatch")
        if aggregate_only and (self.cursor_codec is None or self.cursor_codec.decode_position is None):
            return self._failure("unsupported", "registry_cursor_unavailable")
        cursor = options.pop("cursor")
        offset = options.pop("offset")
        limit = options.pop("limit")
        query_identity = {"view": "summary", "filters": options, "limit": limit,
                          "exact": exact_resource_ref or exact_application_id,
                          "aggregate_only": aggregate_only}
        binding = {"query": query_identity, "actor": actor.to_dict(), "scope": scope.to_dict(),
                   "visibility": policy.visibility_ref, "authority": self.authority_ref}
        namespace = "application.registry.aggregate.current.v1" if aggregate_only else "application.registry.current.v1"
        change_collection = collection if aggregate_only else None
        if installed_continuation:
            namespace = "application.registry.installed.current.v1"
            change_collection = _INSTALLED_AGGREGATE_COLLECTION
        elif browser_continuation and "marketplace" in options:
            namespace = "application.registry.marketplace.current.v1"
            change_collection = _PUBLIC_AGGREGATE_COLLECTION
        anchor = None
        prior_content = ""
        if cursor:
            if self.cursor_codec is None:
                return self._failure("unsupported", "registry_cursor_unavailable")
            try:
                if change_collection is not None:
                    position = self.cursor_codec.decode_position(cursor, namespace=namespace, query=binding,
                                                                 field_mask="summary", content_digest=None)
                    anchor, offset = position.anchor, position.offset
                    prior_content = position.content_digest
                    if not isinstance(anchor, str) or not _ID.fullmatch(anchor):
                        raise ValueError("invalid registry anchor")
                else:
                    offset = self.cursor_codec.decode(cursor, namespace=namespace, query=binding,
                                                      field_mask="summary", content_digest=None)
            except (ValueError, TypeError):
                return self._failure("resync_required", "registry_cursor_mismatch")
            except (OSError, RuntimeError):
                return self._failure("unavailable", "registry_cursor_unavailable")
            if not 0 <= offset < 2**63 - 101:
                return self._failure("resync_required", "registry_cursor_mismatch")
        unavailable_reason = "registry_profile_unprepared"
        summary_options = {}
        if policy.visibility_ref == OWNER_APPLICATION_BROWSER and exact_resource_ref is None:
            summary_options["catalog_headers_only" if aggregate_only else "catalog_cards_only"] = True
        browser_collection = None
        if observe_changes and browser_continuation and scope.kind == "webspace":
            if installed_continuation:
                browser_collection = INSTALLED_BROWSER_OBSERVATION_COLLECTION
            elif observe_home_pins and change_collection == _PUBLIC_AGGREGATE_COLLECTION:
                browser_collection = MARKETPLACE_BROWSER_OBSERVATION_COLLECTION
        if browser_collection is not None:
            summary_options["include_home_pin_digest"] = True
        try:
            page = self.read_page(**options, offset=0 if aggregate_only else offset, limit=limit + 1,
                                  exact_application_id=exact_application_id,
                                  exact_project_id=exact_project_id,
                                  after_application_id=anchor if aggregate_only else None,
                                  include_workspace_compatibility=(
                                      not aggregate_only
                                      and (exact_resource_ref is None or exact_project_id is not None)
                                  ), **summary_options)
        except NavigationProjectionUnavailable as exc:
            page, unavailable_reason = None, exc.reason_code
        except (OSError, RuntimeError, ValueError):
            page, unavailable_reason = None, "registry_summary_unavailable"
        if failure := self._visibility_failure(actor, scope, policy):
            return self._failure(*failure)
        if page is None or not page.epoch_id:
            return self._failure("unavailable", unavailable_reason)
        workspace_prefix = ""
        if installed_continuation:
            # The installed journal covers Application aggregates. The same WAL
            # read supplies the generation of the merged Workspace Project rows.
            if page.workspace_project_generation is None:
                return self._failure("unavailable", "workspace_project_catalog_unprepared")
            workspace_prefix = f"{page.workspace_project_generation}:"
            if cursor:
                if not prior_content.startswith(workspace_prefix):
                    return self._failure("resync_required", "registry_workspace_project_cut_changed")
                prior_content = prior_content.removeprefix(workspace_prefix)
        change_cut = None
        observation_cut = None
        if change_collection is not None:
            if not page.change_epoch_id:
                return self._failure("unavailable", "registry_change_profile_unprepared")
            card_continuation = browser_continuation and scope.kind == "webspace"
            sequence = page.card_change_sequence if card_continuation else page.change_sequence
            epoch = self._card_catalog_epoch(page.change_epoch_id) if card_continuation else page.change_epoch_id
            change_binding = self._change_binding(actor, scope, policy.visibility_ref, change_collection)
            try:
                change_cut = self._change_cut(sequence=sequence, epoch=epoch, binding=change_binding)
                if observe_changes and browser_continuation:
                    if browser_collection is not None:
                        if page.home_pin_digest is None:
                            return self._failure("unavailable", "workspace_home_pins_unavailable")
                        project_journal = page.workspace_project_journal_generation
                        if installed_continuation and project_journal is None:
                            return self._failure("unavailable", "workspace_project_catalog_unprepared")
                        observation_binding = self._change_binding(actor, scope, policy.visibility_ref, browser_collection)
                        observation_epoch = self._browser_observation_epoch(epoch,
                            project_journal if installed_continuation else None, page.home_pin_digest)
                        observation_cut = self._change_cut(sequence=sequence, epoch=observation_epoch, binding=observation_binding)
                    else:
                        # The public membership feed remains available to
                        # consumers that did not opt into Workspace cards.
                        observation_cut = self._change_cut(sequence=page.change_sequence, epoch=page.change_epoch_id,
                                                            binding=change_binding)
                if aggregate_only and read.cut is not None:
                    prior = self.cursor_codec.decode(read.cut.token, namespace=_CHANGE_NAMESPACE, query=change_binding,
                        field_mask="aggregate-membership", content_digest=page.change_epoch_id)
                    if read.mode == "exact" and prior != page.change_sequence:
                        return self._failure("resync_required", "registry_cut_changed")
                    if prior > page.change_sequence:
                        return self._failure("resync_required", "registry_cut_changed")
            except (OSError, RuntimeError, ValueError, TypeError):
                return self._failure("resync_required", "registry_cut_mismatch")
            if cursor and read.mode == "current" and change_collection in _FILTERED_AGGREGATE_COLLECTIONS:
                presentation = options.get("installed_presentation") or options.get("marketplace") or {}
                continuation = self._filtered_continuation_cut(
                    prior_content, change_cut, sequence=sequence, epoch=epoch,
                    binding=change_binding, actor=actor, scope=scope, catalog_cards_only=card_continuation,
                    title=presentation.get("title", "") if card_continuation else "",
                )
                if isinstance(continuation, RegistryPage):
                    return continuation
                change_cut = continuation
        if aggregate_only and change_cut is not None:
            cut = change_cut
        else:
            try:
                cut = self._current_cut(
                    generation=page.generation,
                    epoch=page.epoch_id,
                    binding=binding,
                )
                if read.cut is not None:
                    if self.cursor_codec is None:
                        if read.cut != cut:
                            return self._failure("resync_required", "registry_cut_changed")
                    else:
                        prior_generation = self.cursor_codec.decode(
                            read.cut.token,
                            namespace=_CURRENT_CUT_NAMESPACE,
                            query=binding,
                            field_mask=_CURRENT_CUT_FIELD_MASK,
                            content_digest=page.epoch_id,
                        )
                        if prior_generation < 0:
                            return self._failure("resync_required", "registry_cut_mismatch")
                        if read.mode == "exact" and prior_generation != page.generation:
                            return self._failure("resync_required", "registry_cut_changed")
                        if read.mode == "at_least" and prior_generation > page.generation:
                            return self._failure("resync_required", "registry_cut_changed")
            except (TypeError, ValueError):
                return self._failure("resync_required", "registry_cut_mismatch")
            except (OSError, RuntimeError):
                return self._failure("unavailable", "registry_cursor_unavailable")
        position_content = workspace_prefix + (change_cut or cut).token
        if cursor:
            try:
                if change_collection is not None:
                    position = self.cursor_codec.decode_position(cursor, namespace=namespace, query=binding,
                                                                 field_mask="summary", content_digest=position_content)
                    if position.anchor != anchor or position.offset != offset:
                        raise ValueError("registry position changed")
                else:
                    self.cursor_codec.decode(cursor, namespace=namespace, query=binding,
                                             field_mask="summary", content_digest=cut.token)
            except (ValueError, TypeError):
                return self._failure("resync_required", "registry_cut_changed")
            except (OSError, RuntimeError):
                return self._failure("unavailable", "registry_cursor_unavailable")
        try:
            records = tuple(self._record(model) for model in page.models[:limit])
        except (TypeError, ValueError, KeyError):
            return self._failure("invalid", "registry_record_invalid")
        if exact_resource_ref is not None and (
            len(records) != 1 or records[0].resource_ref != exact_resource_ref
        ):
            kind = exact_resource_ref.partition(":")[0]
            return self._failure("not_found", f"{kind}_not_found")
        next_cursor = None
        if len(page.models) > limit:
            if self.cursor_codec is None:
                return self._failure("unsupported", "registry_cursor_unavailable")
            try:
                position_options = ({"anchor": records[-1].resource_ref.partition(":")[2]}
                                    if change_collection is not None else {})
                next_cursor = self.cursor_codec.encode(namespace=namespace, offset=offset + limit, query=binding,
                                                       field_mask="summary", content_digest=position_content, **position_options)
                if len(next_cursor) > MAX_REGISTRY_CURSOR_LENGTH:
                    return self._failure("unavailable", "registry_cursor_unavailable")
            except (OSError, RuntimeError, ValueError):
                return self._failure("unavailable", "registry_cursor_unavailable")
        return RegistryPage("ready", cut=cut, records=records, next_cursor=next_cursor, position=offset,
                            observation_cut=observation_cut)

    def query(self, request: Mapping[str, Any], *, actor: ActorContext, scope: ScopeRef,
              read: RegistryReadConstraint, observe_changes: bool = False,
              observe_home_pins: bool = False) -> RegistryPage[dict[str, Any]]:
        policy = self._policy(actor, scope)
        if not policy.allowed:
            return self._failure("denied", "registry_access_denied")
        if isinstance(request, Mapping) and request.get("view") in ("cbs_requirements", "cbs_requirement_contracts"):
            return self._query_cbs_requirements(request, actor=actor, scope=scope, read=read, policy=policy)
        if isinstance(request, Mapping) and request.get("view") == "development_cbs":
            return self._query_development_cbs(request, actor=actor, scope=scope, read=read, policy=policy)
        if isinstance(request, Mapping) and request.get("view") == "installed_package_impact":
            return self._query_package_impact(request, actor=actor, scope=scope, read=read, policy=policy)
        if isinstance(request, Mapping) and request.get("view") == "installed_cbs_dependency_impact":
            return self._query_cbs_dependency_impact(request, actor=actor, scope=scope, read=read, policy=policy)
        if isinstance(request, Mapping) and request.get("view") == "developments":
            return self._query_developments(request, actor=actor, scope=scope, read=read, policy=policy)
        try:
            options = (self._normalize_browser_catalog(request)
                       if isinstance(request, Mapping) and request.get("view") in ("marketplace", "installed")
                       else self._normalize(request))
        except ValueError as exc:
            code = str(exc)
            return self._failure("unsupported" if code.startswith("unsupported_") else "invalid", code)
        if "attention" in options:
            return self._query_installed_attention(options, actor=actor, scope=scope, read=read, policy=policy)
        return self._read(options, actor=actor, scope=scope, read=read, policy=policy,
                          observe_changes=observe_changes, observe_home_pins=observe_home_pins)

    def _query_installed_attention(
        self, options: dict[str, Any], *, actor: ActorContext, scope: ScopeRef,
        read: RegistryReadConstraint, policy: RegistryPolicyObservation,
    ) -> RegistryPage[dict[str, Any]]:
        if (scope.kind != "webspace" or options["webspace_id"] != scope.id
                or policy.visibility_ref != OWNER_APPLICATION_BROWSER):
            return self._failure("denied", "registry_access_denied")
        title_order = options["installed_presentation"]
        attention, limit = options["attention"], options["limit"]
        catalog_filters = {key: value for key, value in options.items()
                           if key not in {"aggregate_only", "attention", "offset", "limit", "cursor"}}

        def observe(offset: int) -> _AddressedPage | RegistryPage:
            catalog_cut = None
            records = []
            revisions = []
            scanned = 0
            batch_size = min(MAX_REGISTRY_PAGE_ITEMS, max(16, limit + 1))
            has_more = False
            while True:
                # The native catalog applies installation membership, title
                # and order first. Only the explicit attention view evaluates
                # current conditions until it fills the page and finds a successor.
                page = self.read_page(**catalog_filters, offset=scanned, limit=batch_size)
                if page is None or not page.epoch_id:
                    return self._failure("unavailable", "registry_profile_unprepared")
                current = (page.epoch_id, page.generation)
                if catalog_cut is not None and catalog_cut != current:
                    return self._failure("resync_required", "registry_cut_changed")
                catalog_cut = current
                for model in page.models:
                    if (model.get("attention") or {}).get("status") != attention:
                        continue
                    if len(revisions) == offset + limit:
                        has_more = True
                        break
                    record = self._browser_card_record(model)
                    if len(revisions) >= offset:
                        records.append(record)
                    revisions.append(record.revision)
                if has_more or len(page.models) < batch_size:
                    break
                scanned += len(page.models)
            # Attention also depends on live owners outside the catalog
            # generation. Check the matching prefix already served before
            # issuing the next page from the current suffix.
            revision = canonical_payload_digest({"epoch": page.epoch_id, "records": revisions, "has_more": has_more})
            resume = canonical_payload_digest({
                "epoch": page.epoch_id, "records": revisions[:offset], "has_more": True,
            }) if offset else None
            return _AddressedPage(revision, tuple(records), has_more, resume_revision=resume)

        return self._read_addressed_page(
            observe, identity={**title_order, "attention": attention, "limit": limit},
            actor=actor, scope=scope, read=read, policy=policy, cursor=options["cursor"],
            collection=_INSTALLED_ATTENTION_COLLECTION, namespace=_INSTALLED_ATTENTION_NAMESPACE,
            field_mask="cards", profile="installed_attention",
        )

    def _browser_card_record(self, model: dict[str, Any], *, include_development: bool = False) -> RegistryRecord[dict[str, Any]]:
        resource = self._record(model)
        card = browser_application_card(model, include_development=include_development)
        revision = canonical_payload_digest({
            "resource": resource.resource_ref, "card": card,
            "selected": (model.get("active_release") or {}).get("release_digest"),
        })
        return RegistryRecord(resource.resource_ref, revision, card)

    def _query_developments(
        self, request: Mapping[str, Any], *, actor: ActorContext, scope: ScopeRef,
        read: RegistryReadConstraint, policy: RegistryPolicyObservation,
    ) -> RegistryPage[dict[str, Any]]:
        from adaos.sdk.applications import list_applications

        if scope.kind != "webspace" or policy.visibility_ref != OWNER_APPLICATION_BROWSER:
            return self._failure("denied", "registry_access_denied")
        if set(request) - (_BROWSER_CATALOG_FIELDS | {"attention"}):
            return self._failure("invalid", "invalid_development_catalog_query")
        title, order = request.get("title", ""), request.get("sort", "updated")
        attention = request.get("attention", "all")
        if (not isinstance(title, str) or len(title) > 200 or order not in ("application", "updated")
                or attention not in _BROWSER_ATTENTION_FILTERS):
            return self._failure("invalid", "invalid_development_catalog_query")
        try:
            options = self._normalize({name: request[name] for name in ("webspace_id", "limit", "cursor") if name in request})
        except ValueError as exc:
            return self._failure("invalid", str(exc))
        if options["webspace_id"] != scope.id:
            return self._failure("denied", "registry_access_denied")
        title = title.casefold()
        limit = options["limit"]

        def display_title(model: Mapping[str, Any]) -> str:
            return str((model["application"].get("display") or {}).get("title") or "").casefold()

        def observe(offset: int) -> _AddressedPage:
            models = list_applications(developed_only=True, view="summary", webspace_id=scope.id, query=title)
            models = [model for model in models if title in display_title(model)
                      and (attention == "all" or (model.get("attention") or {}).get("status") == attention)]
            if order == "application":
                models.sort(key=lambda model: (display_title(model), model["application"]["application_id"]))
            # The SDK already orders the unsorted view by current Development
            # operation. The cut binds the ordered cards and the exact selected
            # release, including a selection of another digest at the same version.
            records = [self._browser_card_record(model, include_development=True) for model in models]
            revision = canonical_payload_digest([record.revision for record in records])
            return _AddressedPage(revision, tuple(records[offset : offset + limit]), len(records) > offset + limit)

        return self._read_addressed_page(
            observe, identity={"title": title, "attention": attention, "order": order, "limit": limit},
            actor=actor, scope=scope, read=read, policy=policy, cursor=options["cursor"],
            collection=_DEVELOPMENTS_COLLECTION, namespace=_DEVELOPMENTS_NAMESPACE,
            field_mask="cards", profile="development_catalog",
        )

    def _query_package_impact(
        self, request: Mapping[str, Any], *, actor: ActorContext, scope: ScopeRef,
        read: RegistryReadConstraint, policy: RegistryPolicyObservation,
    ) -> RegistryPage[dict[str, Any]]:
        from adaos.sdk.applications import _state_dir
        from adaos.services.application_registry_projection import ApplicationRegistryProjection

        component_ref, package_digest = request.get("component_ref"), request.get("package_digest")
        limit, cursor = request.get("limit", DEFAULT_REGISTRY_PAGE_ITEMS), request.get("cursor")
        if (set(request) - {"view", "component_ref", "package_digest", "limit", "cursor"}
                or not isinstance(component_ref, str) or len(component_ref) > MAX_REGISTRY_RESOURCE_REF_LENGTH
                or not _PACKAGE_COMPONENT.fullmatch(component_ref)
                or not isinstance(package_digest, str) or not _DIGEST.fullmatch(package_digest)
                or type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_PAGE_ITEMS
                or (cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= MAX_REGISTRY_CURSOR_LENGTH))):
            return self._failure("invalid", "invalid_package_impact_query")

        def observe(offset: int) -> _AddressedPage | RegistryPage:
            page = ApplicationRegistryProjection(_state_dir()).navigation.installed_package_impact(
                component_ref, package_digest, offset=offset, limit=limit + 1,
            )
            if page is None or not page.epoch_id:
                return self._failure("unavailable", "registry_profile_unprepared")
            revision = canonical_payload_digest({"epoch_id": page.epoch_id, "generation": page.generation})
            records = tuple(RegistryRecord(f"application:{row['application_id']}", row["installation_revision"], row)
                            for row in page.applications[:limit])
            return _AddressedPage(revision, records, len(page.applications) > limit)

        return self._read_addressed_page(
            observe, identity={"component_ref": component_ref, "package_digest": package_digest, "limit": limit},
            actor=actor, scope=scope, read=read, policy=policy, cursor=cursor, collection=_PACKAGE_IMPACT_COLLECTION,
            namespace=_PACKAGE_IMPACT_NAMESPACE, field_mask="applications", profile="package_impact",
        )

    def _query_cbs_dependency_impact(
        self, request: Mapping[str, Any], *, actor: ActorContext, scope: ScopeRef,
        read: RegistryReadConstraint, policy: RegistryPolicyObservation,
    ) -> RegistryPage[dict[str, Any]]:
        from adaos.sdk.applications import _get_application_cbs_dependency_impact_page

        kind, digest = request.get("dependency_kind"), request.get("dependency_digest")
        assessment_ref = request.get("assessment_ref")
        limit, cursor = request.get("limit", DEFAULT_REGISTRY_PAGE_ITEMS), request.get("cursor")
        invalid_assessment_ref = assessment_ref is not None and (
            kind != "evidence_assessment" or not isinstance(assessment_ref, str)
            or len(assessment_ref) > MAX_REGISTRY_RESOURCE_REF_LENGTH or not re.match(CBS_ASSESSMENT_REF_PATTERN, assessment_ref)
        )
        if (set(request) - {"view", "dependency_kind", "dependency_digest", "assessment_ref", "limit", "cursor"}
                or kind not in CBS_IMPACT_KINDS or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
                or invalid_assessment_ref
                or type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_PAGE_ITEMS
                or (cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= MAX_REGISTRY_CURSOR_LENGTH))):
            return self._failure("invalid", "invalid_cbs_dependency_impact_query")

        address = {"assessment_ref": assessment_ref} if assessment_ref is not None else {}

        def observe(offset: int) -> _AddressedPage | RegistryPage:
            lock_digest, page = _get_application_cbs_dependency_impact_page(kind, digest, offset=offset, limit=limit + 1, **address)
            if page is None or not page.epoch_id:
                return self._failure("unavailable", "registry_profile_unprepared")
            revision = canonical_payload_digest({"workspace_lock": lock_digest, "epoch_id": page.epoch_id,
                                                 "generation": page.generation})
            records = tuple(RegistryRecord(f"application:{row['application_id']}", row["installation_revision"], row)
                            for row in page.applications[:limit])
            return _AddressedPage(revision, records, len(page.applications) > limit)

        return self._read_addressed_page(
            observe, identity={"dependency_kind": kind, "dependency_digest": digest, "limit": limit, **address},
            actor=actor, scope=scope, read=read, policy=policy, cursor=cursor, collection=_CBS_IMPACT_COLLECTION,
            namespace=_CBS_IMPACT_NAMESPACE, field_mask="applications", profile="cbs_dependency_impact",
        )

    def _query_cbs_requirements(
        self, request: Mapping[str, Any], *, actor: ActorContext, scope: ScopeRef,
        read: RegistryReadConstraint, policy: RegistryPolicyObservation,
    ) -> RegistryPage[dict[str, Any]]:
        from adaos.sdk.applications import _get_application_cbs_requirement_contract_page, _get_application_cbs_requirement_page

        contracts = request["view"] == "cbs_requirement_contracts"
        keys = {"view", "application_id", "release_digest", "limit", "cursor"}
        if contracts:
            keys.add("requirement_digest")
        if set(request) - keys:
            return self._failure("invalid", "invalid_cbs_requirements_query")
        application_id, expected = request.get("application_id"), request.get("release_digest")
        requirement = request.get("requirement_digest")
        limit, cursor = request.get("limit", DEFAULT_REGISTRY_PAGE_ITEMS), request.get("cursor")
        if (not isinstance(application_id, str) or not _ID.fullmatch(application_id)
                or not isinstance(expected, str) or not _DIGEST.fullmatch(expected)
                or (contracts and (not isinstance(requirement, str) or not _DIGEST.fullmatch(requirement)))
                or type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_PAGE_ITEMS
                or (cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= MAX_REGISTRY_CURSOR_LENGTH))):
            return self._failure("invalid", "invalid_cbs_requirements_query")
        application_ref = f"application:{application_id}"
        identity = {"resource_ref": application_ref, "release_digest": expected}
        if contracts:
            identity["requirement_digest"] = requirement

        def observe(offset: int) -> _AddressedPage | RegistryPage:
            try:
                if contracts:
                    page = _get_application_cbs_requirement_contract_page(
                        application_id, release_digest=expected, requirement_digest=requirement, offset=offset, limit=limit,
                    )
                else:
                    page = _get_application_cbs_requirement_page(application_id, release_digest=expected, offset=offset, limit=limit)
            except FileNotFoundError:
                return self._failure("not_found", "application_not_found")
            state = page["state"]
            if state == "not_found":
                return self._failure("not_found", "application_not_found")
            if state == "requirement_not_found":
                return self._failure("not_found", "cbs_requirement_not_found")
            if state == "selection_changed":
                return self._failure("resync_required", "cbs_selected_release_changed")
            if state != "observed":
                reason = "cbs_requirements_changed_during_read" if state == "changing" else "cbs_requirements_read_failed"
                return self._failure("unavailable", reason)
            if contracts:
                records = tuple(
                    RegistryRecord(f"{application_ref}/requirement:{requirement}/{row['kind']}:{row['digest']}",
                                   page["revision"], row) for row in page["contracts"]
                )
            else:
                records = tuple(RegistryRecord(f"{application_ref}/requirement:{row['requirement_digest']}",
                                               page["revision"], row) for row in page["requirements"])
            return _AddressedPage(page["revision"], records, page["has_more"])

        return self._read_addressed_page(
            observe, identity=identity, actor=actor, scope=scope, read=read, policy=policy, cursor=cursor,
            collection=_CBS_REQUIREMENT_CONTRACTS_COLLECTION if contracts else _CBS_REQUIREMENTS_COLLECTION,
            namespace=_CBS_REQUIREMENT_CONTRACTS_NAMESPACE if contracts else _CBS_REQUIREMENTS_NAMESPACE,
            field_mask="contracts" if contracts else "requirements", profile="cbs_requirements",
        )

    def _query_development_cbs(
        self, request: Mapping[str, Any], *, actor: ActorContext, scope: ScopeRef,
        read: RegistryReadConstraint, policy: RegistryPolicyObservation,
    ) -> RegistryPage[dict[str, Any]]:
        from adaos.sdk.developer.compositions import _registry_projection, _root_parent
        from .registry_development_cbs import valid_development_capability_ref

        if scope.kind != "subnet" or not str(policy.visibility_ref).startswith(f"{OWNER_DEVELOPMENT_CBS}:"):
            return self._failure("denied", "registry_access_denied")
        project_id, capability_ref = request.get("project_id"), request.get("capability_ref")
        source_digest = request.get("source_digest")
        limit, cursor = request.get("limit", DEFAULT_REGISTRY_PAGE_ITEMS), request.get("cursor")
        if (set(request) - {"view", "project_id", "capability_ref", "source_digest", "limit", "cursor"}
                or (project_id is None) == (capability_ref is None)
                or (project_id is not None and (not isinstance(project_id, str) or not _ID.fullmatch(project_id)))
                or (capability_ref is not None and not valid_development_capability_ref(capability_ref))
                or (source_digest is not None and (project_id is None or not isinstance(source_digest, str)
                                                   or not _DIGEST.fullmatch(source_digest)))
                or type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_PAGE_ITEMS
                or (cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= MAX_REGISTRY_CURSOR_LENGTH))):
            return self._failure("invalid", "invalid_development_cbs_query")

        def observe(offset: int) -> _AddressedPage | RegistryPage:
            page = _registry_projection().observe_development_cbs_page(
                _root_parent(), project_id=project_id, capability_ref=capability_ref, source_digest=source_digest,
                offset=offset, limit=limit,
            )
            reasons = {"not_found": "development_project_not_found", "resync_required": "development_project_source_changed",
                       "invalid": "development_project_requirements_invalid", "unavailable": "development_cbs_unprepared"}
            if page.status != "ready":
                return self._failure(page.status, reasons[page.status])
            records = tuple(
                RegistryRecord(f"project:{row['project_id']}/requirement:{row['requirement_digest']}",
                               row["source_digest"], row) for row in page.requirements
            )
            return _AddressedPage(page.revision, records, page.has_more)

        return self._read_addressed_page(
            observe, identity={"project_id": project_id, "capability_ref": capability_ref, "source_digest": source_digest},
            actor=actor, scope=scope, read=read, policy=policy, cursor=cursor, collection=_DEVELOPMENT_CBS_COLLECTION,
            namespace=_DEVELOPMENT_CBS_NAMESPACE, field_mask="requirements", profile="development_cbs",
        )

    def _read_addressed_page(
        self, observe: Callable[[int], _AddressedPage | RegistryPage], *, identity: dict[str, Any],
        actor: ActorContext, scope: ScopeRef, read: RegistryReadConstraint, policy: RegistryPolicyObservation,
        cursor: str | None, collection: str, namespace: str, field_mask: str, profile: str,
    ) -> RegistryPage[dict[str, Any]]:
        if read.mode not in {"current", "exact"}:
            return self._failure("unsupported", f"{profile}_read_mode_unsupported")
        if read.cut is not None and (read.cut.authority_ref, read.cut.collection_ref) != (self.authority_ref, collection):
            return self._failure("resync_required", "registry_cut_mismatch")
        codec = self.cursor_codec
        if codec is None:
            return self._failure("unsupported", "registry_cursor_unavailable")
        binding = {**identity, "authority_ref": self.authority_ref, "scope": scope.to_dict(), "actor": actor.to_dict(),
                   "visibility": policy.visibility_ref}
        try:
            offset = codec.decode(cursor, namespace=namespace, query=binding,
                                  field_mask=field_mask, content_digest=None) if cursor else 0
            if not 0 <= offset < 2**63 - MAX_REGISTRY_PAGE_ITEMS:
                raise ValueError("invalid registry offset")
        except (TypeError, ValueError):
            return self._failure("resync_required", "registry_cursor_mismatch")
        except (OSError, RuntimeError):
            return self._failure("unavailable", "registry_cursor_unavailable")
        try:
            page = observe(offset)
        except NavigationProjectionUnavailable as exc:
            page = self._failure("unavailable", exc.reason_code)
        except (OSError, sqlite3.Error, RuntimeError, ValueError, KeyError, TypeError):
            page = self._failure("unavailable", f"{profile}_read_failed")
        if failure := self._visibility_failure(actor, scope, policy):
            return self._failure(*failure)
        if isinstance(page, RegistryPage):
            return page
        def source_token(revision: str) -> str:
            return codec.encode(namespace=namespace, offset=0, query=binding, field_mask="source", content_digest=revision)

        try:
            cut = RegistryCut(self.authority_ref, collection, source_token(page.source_revision))
            if read.cut is not None and read.cut != cut:
                return self._failure("resync_required", "registry_cut_changed")
            if cursor:
                resume = source_token(page.resume_revision) if page.resume_revision is not None else cut.token
                codec.decode(cursor, namespace=namespace, query=binding, field_mask=field_mask, content_digest=resume)
            next_cursor = (codec.encode(namespace=namespace, offset=offset + len(page.records), query=binding,
                                        field_mask=field_mask, content_digest=cut.token) if page.has_more else None)
            if next_cursor and len(next_cursor) > MAX_REGISTRY_CURSOR_LENGTH:
                return self._failure("unavailable", "registry_cursor_unavailable")
        except (TypeError, ValueError, KeyError):
            return self._failure("resync_required" if cursor else "unavailable",
                                 "registry_cut_changed" if cursor else f"{profile}_read_failed")
        except (OSError, RuntimeError):
            return self._failure("unavailable", "registry_cursor_unavailable")
        return RegistryPage("ready", cut=cut, records=page.records, next_cursor=next_cursor, position=offset)

    def get(self, resource_ref: str, *, actor: ActorContext, scope: ScopeRef,
            read: RegistryReadConstraint, view: str = "summary") -> RegistryPage[dict[str, Any]]:
        policy = self._policy(actor, scope)
        if not policy.allowed:
            return self._failure("denied", "registry_access_denied")
        prefix, separator, identity = str(resource_ref).partition(":")
        if view == "desktop_dashboard" and prefix == "application" and separator and _ID.fullmatch(identity):
            return self._get_desktop_dashboard(identity, actor=actor, scope=scope, read=read, policy=policy)
        if view == "cbs" and prefix == "application" and separator and _ID.fullmatch(identity):
            return self._get_cbs_summary(identity, actor=actor, scope=scope, read=read, policy=policy)
        if view != "summary":
            return self._failure("unsupported", "unsupported_registry_view")
        if prefix == FEDERATED_RELEASE_RESOURCE_KIND:
            return self._get_federated_release(resource_ref, actor=actor, scope=scope, read=read, policy=policy)
        if prefix == NODE_AVAILABILITY_RESOURCE_KIND:
            return self._get_node_availability(resource_ref, actor=actor, scope=scope, read=read, policy=policy)
        if prefix == RELEASE_TOOL_INTERFACE_KIND:
            return self._get_release_tool_interface(resource_ref, actor=actor, scope=scope, read=read, policy=policy)
        if prefix not in {"application", "project"} or not separator or not _ID.fullmatch(identity):
            return self._failure("unsupported", "unsupported_registry_resource")
        options = self._normalize({"include_projects": True, "limit": 1})
        return self._read(
            options, actor=actor, scope=scope, read=read, policy=policy,
            exact_application_id=identity if prefix == "application" else None,
            exact_project_id=identity if prefix == "project" else None,
            exact_resource_ref=f"{prefix}:{identity}",
        )

    def _get_release_tool_interface(
        self, resource_ref: str, *, actor: ActorContext, scope: ScopeRef,
        read: RegistryReadConstraint, policy: RegistryPolicyObservation,
    ) -> RegistryPage[dict[str, Any]]:
        from adaos.sdk.applications import _get_application_tool_interface
        from adaos.services.skill.tool_contract import side_effects_are_read_only

        if scope.kind != "subnet":
            return self._failure("unsupported", "tool_interface_subnet_scope_required")
        try:
            address = ReleaseToolInterfaceAddress.from_resource_ref(resource_ref)
        except ValueError:
            return self._failure("invalid", "invalid_release_tool_address")

        def observe(_offset: int) -> _AddressedPage | RegistryPage:
            try:
                tool = _get_application_tool_interface(address)
            except FileNotFoundError:
                return self._failure("not_found", "release_tool_not_found")
            policy_fields = tool["policy"]
            value = {key: tool[key] for key in (
                "application_id", "release_digest", "component_ref", "tool_name", "package_digest",
                "package_manifest_digest", "package_interface_digest", "tool_interface_digest",
            )}
            value.update(
                input_schema_digest=canonical_payload_digest(tool["input_schema"]),
                output_schema_digest=canonical_payload_digest(tool["output_schema"]),
                policy_digest=canonical_payload_digest(policy_fields),
                read_only=side_effects_are_read_only(policy_fields["side_effects"]),
                permission_count=len(policy_fields["permissions"]),
            )
            if "logical_operation" in tool:
                value["logical_operation"] = tool["logical_operation"]
            revision = canonical_payload_digest(value)
            return _AddressedPage(revision, (RegistryRecord(resource_ref, revision, value),), False)

        return self._read_addressed_page(
            observe, identity={"resource_ref": resource_ref}, actor=actor, scope=scope, read=read,
            policy=policy, cursor=None, collection=_TOOL_INTERFACE_COLLECTION, namespace=_TOOL_INTERFACE_NAMESPACE,
            field_mask="tool-interface", profile="release_tool_interface",
        )

    def _get_node_availability(
        self, resource_ref: str, *, actor: ActorContext, scope: ScopeRef,
        read: RegistryReadConstraint, policy: RegistryPolicyObservation,
    ) -> RegistryPage[dict[str, Any]]:
        observe_fact = self.read_node_availability
        if observe_fact is None or scope.kind != "subnet":
            return self._failure("unsupported", "node_availability_ingress_required")
        def observe(_offset: int) -> _AddressedPage | RegistryPage:
            try:
                fact, metadata_root_revision = observe_fact(resource_ref)
            except FileNotFoundError:
                return self._failure("not_found", "signed_node_availability_not_observed")
            except NodeAvailabilityUnavailable as exc:
                reason = str(exc)
                status = {"application_availability_member_unsupported": "unsupported", "signed_node_availability_stale": "stale",
                          "application_availability_scope_mismatch": "denied"}.get(reason, "unavailable")
                return self._failure(status, reason)
            value = fact.model_dump(by_alias=True)
            content = {key: value[key] for key in value if key not in {"observed_at", "expires_at"}}
            revision = canonical_payload_digest(content if metadata_root_revision is None else {
                "fact": content, "metadata_root_revision": metadata_root_revision,
            })
            return _AddressedPage(revision, (RegistryRecord(resource_ref, revision, value),), False)

        return self._read_addressed_page(
            observe, identity={"resource_ref": resource_ref}, actor=actor, scope=scope, read=read,
            policy=policy, cursor=None, collection=_NODE_AVAILABILITY_COLLECTION, namespace=_NODE_AVAILABILITY_NAMESPACE,
            field_mask="node-availability", profile="node_availability",
        )

    def _get_desktop_dashboard(
        self, application_id: str, *, actor: ActorContext, scope: ScopeRef,
        read: RegistryReadConstraint, policy: RegistryPolicyObservation,
    ) -> RegistryPage[dict[str, Any]]:
        from adaos.sdk.applications import get_application
        from .dashboard_browser import browser_application_dashboard

        if scope.kind != "webspace":
            return self._failure("unsupported", "desktop_dashboard_requires_webspace")
        resource_ref = f"application:{application_id}"
        administrative_controls = (policy.visibility_ref == OWNER_DESKTOP_DASHBOARD_CONTROLS
                                   and actor.actor.kind == "user" and actor.session is None)

        def observe(_offset: int) -> _AddressedPage | RegistryPage:
            try:
                model = get_application(application_id, webspace_id=scope.id, view="dashboard")
            except FileNotFoundError:
                return self._failure("not_found", "application_not_found")
            value = browser_application_dashboard(model, administrative_controls=administrative_controls)
            revision = canonical_payload_digest(value)
            return _AddressedPage(revision, (RegistryRecord(resource_ref, revision, value),), False)

        return self._read_addressed_page(
            observe, identity={"resource_ref": resource_ref}, actor=actor, scope=scope, read=read,
            policy=policy, cursor=None, collection=_DASHBOARD_COLLECTION, namespace=_DASHBOARD_NAMESPACE,
            field_mask="dashboard", profile="desktop_dashboard",
        )

    def _get_cbs_summary(
        self, application_id: str, *, actor: ActorContext, scope: ScopeRef,
        read: RegistryReadConstraint, policy: RegistryPolicyObservation,
    ) -> RegistryPage[dict[str, Any]]:
        from adaos.sdk.applications import _get_application_cbs_summary

        if read.mode not in {"current", "exact"}:
            return self._failure("unsupported", "cbs_summary_read_mode_unsupported")
        if read.cut is not None and (read.cut.authority_ref, read.cut.collection_ref) != (self.authority_ref, _CBS_COLLECTION):
            return self._failure("resync_required", "registry_cut_mismatch")
        unavailable_reason = None
        try:
            summary = _get_application_cbs_summary(application_id)
        except FileNotFoundError:
            summary = None
        except NavigationProjectionUnavailable as exc:
            summary, unavailable_reason = None, exc.reason_code
        except (OSError, sqlite3.Error, RuntimeError, ValueError, KeyError, TypeError):
            summary, unavailable_reason = None, "cbs_summary_read_failed"
        if failure := self._visibility_failure(actor, scope, policy):
            return self._failure(*failure)
        if unavailable_reason is not None:
            return self._failure("unavailable", unavailable_reason)
        if summary is None:
            return self._failure("not_found", "application_not_found")
        if summary["state"] != "observed":
            reason = "cbs_summary_changed_during_read" if summary["state"] == "changing" else "cbs_summary_read_failed"
            return self._failure("unavailable", reason)
        resource_ref = f"application:{application_id}"
        revision = canonical_payload_digest(summary)
        binding = {"resource_ref": resource_ref, "actor": actor.to_dict(), "scope": scope.to_dict(),
                   "authority_ref": self.authority_ref, "visibility": policy.visibility_ref}
        try:
            token = (self.cursor_codec.encode(namespace="application.registry.cbs-summary.v1", offset=0,
                                              query=binding, field_mask="stage-summary", content_digest=revision)
                     if self.cursor_codec is not None else canonical_payload_digest({
                         "collection": _CBS_COLLECTION, "binding": binding, "summary": revision,
                     }))
            cut = RegistryCut(self.authority_ref, _CBS_COLLECTION, token)
        except (OSError, RuntimeError, ValueError):
            return self._failure("unavailable", "registry_cursor_unavailable")
        if read.cut is not None and read.cut != cut:
            return self._failure("resync_required", "registry_cut_changed")
        return RegistryPage("ready", cut=cut, records=(RegistryRecord(resource_ref, revision, summary),))

    def _get_federated_release(
        self, resource_ref: str, *, actor: ActorContext, scope: ScopeRef,
        read: RegistryReadConstraint, policy: RegistryPolicyObservation,
    ) -> RegistryPage[dict[str, Any]]:
        if read.mode not in {"current", "exact"}:
            return self._failure("unsupported", "federated_release_read_mode_unsupported")
        try:
            address = FederatedReleaseAddress.from_resource_ref(resource_ref)
        except ValueError:
            return self._failure("invalid", "invalid_federated_release_address")
        collection = FEDERATED_RELEASE_COLLECTION
        if read.cut is not None and (read.cut.authority_ref, read.cut.collection_ref) != (self.authority_ref, collection):
            return self._failure("resync_required", "registry_cut_mismatch")
        try:
            observation = _read_federated_release(address)
        except (OSError, sqlite3.Error, RuntimeError, ValueError, KeyError, TypeError):
            observation = None
        if failure := self._visibility_failure(actor, scope, policy):
            return self._failure(*failure)
        if observation is None:
            return self._failure("unavailable", "federated_release_read_failed")
        state = observation["state"]
        if state == "changing":
            return self._failure("unavailable", "federated_catalog_changed_during_read")
        if state == "pending":
            return self._failure("unavailable", "federated_catalog_projection_pending")
        if state == "stale":
            return self._failure("stale", observation.get("reason_code", "federated_release_expired"))
        if state != "current":
            return self._failure("not_found", "federated_release_not_observed")

        revision = observation["bundle_digest"]
        binding = {"resource_ref": address.resource_ref, "actor": actor.to_dict(), "scope": scope.to_dict(),
                   "authority_ref": self.authority_ref, "visibility": policy.visibility_ref}
        try:
            token = (self.cursor_codec.encode(
                namespace="application.registry.federated-release.v1", offset=0, query=binding,
                field_mask="public-release", content_digest=revision,
            ) if self.cursor_codec is not None else canonical_payload_digest({
                "schema": "adaos.application.federated_release_cut.v1", "binding": binding, "bundle": revision,
            }))
            cut = RegistryCut(self.authority_ref, collection, token)
        except (OSError, RuntimeError, ValueError):
            return self._failure("unavailable", "registry_cursor_unavailable")
        if read.cut is not None and read.cut != cut:
            return self._failure("resync_required", "registry_cut_changed")
        return RegistryPage("ready", cut=cut, records=(RegistryRecord(address.resource_ref, revision, observation),))

    def changes(self, *, after: RegistryCut, actor: ActorContext, scope: ScopeRef,
                limit: int) -> RegistryChangeBatch:
        return self._changes(after=after, actor=actor, scope=scope, limit=limit)

    def _changes(self, *, after: RegistryCut, actor: ActorContext, scope: ScopeRef, limit: int,
                 catalog_cards_only: bool = False, continuation_title: str = "") -> RegistryChangeBatch:
        policy = self._policy(actor, scope)
        if not policy.allowed:
            return RegistryChangeBatch("denied", after=after, reason_code="registry_access_denied")
        observed_membership = BROWSER_CATALOG_OBSERVATION_COLLECTIONS.get(after.collection_ref)
        includes_workspace = after.collection_ref == INSTALLED_BROWSER_OBSERVATION_COLLECTION
        catalog_cards_only = catalog_cards_only or observed_membership is not None
        if catalog_cards_only and (policy.visibility_ref != OWNER_APPLICATION_BROWSER or scope.kind != "webspace"):
            return RegistryChangeBatch("denied", after=after, reason_code="registry_access_denied")
        if after.authority_ref != self.authority_ref or (not observed_membership and after.collection_ref not in {
            _AGGREGATE_COLLECTION, *_FILTERED_AGGREGATE_COLLECTIONS,
        }):
            return RegistryChangeBatch("unsupported", after=after, reason_code="registry_change_profile_unsupported")
        if self.cursor_codec is None or type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_CHANGE_BATCH_ITEMS:
            return RegistryChangeBatch("unsupported", after=after, reason_code="registry_change_request_unsupported")
        binding = self._change_binding(actor, scope, policy.visibility_ref, after.collection_ref)
        membership_collection = observed_membership or after.collection_ref
        membership_filter = _FILTERED_AGGREGATE_COLLECTIONS.get(membership_collection)
        try:
            sequence = self.cursor_codec.decode(after.token, namespace=_CHANGE_NAMESPACE, query=binding,
                                                field_mask="aggregate-membership", content_digest=None)
        except (ValueError, TypeError):
            return RegistryChangeBatch("resync_required", after=after, reason_code="registry_cut_mismatch")
        except (OSError, RuntimeError):
            return RegistryChangeBatch("unavailable", after=after, reason_code="registry_cursor_unavailable")
        unavailable_reason = "registry_change_profile_unprepared"
        home_pin_digest = None
        try:
            filters = {membership_filter: True} if membership_filter is not None else {}
            if includes_workspace:
                filters["include_workspace_projects"] = True
            if catalog_cards_only:
                filters["catalog_cards_only"] = True
                if continuation_title:
                    filters["continuation_title"] = continuation_title
            batch = self.read_changes(after=sequence, limit=limit, **filters)
        except NavigationProjectionUnavailable as exc:
            batch, unavailable_reason = None, exc.reason_code
        except (OSError, RuntimeError, ValueError):
            batch, unavailable_reason = None, "registry_change_read_failed"
        if batch is not None and observed_membership:
            from adaos.services.workspaces.index import observe_workspace_application_pin_digest

            try:
                home_pin_digest = observe_workspace_application_pin_digest(scope.id)
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                batch, unavailable_reason = None, "workspace_home_pins_unavailable"
        if failure := self._visibility_failure(actor, scope, policy):
            status, reason = failure
            return RegistryChangeBatch(status, after=after, reason_code=reason)
        if batch is None:
            return RegistryChangeBatch("unavailable", after=after, reason_code=unavailable_reason)
        journal_epoch = self._card_catalog_epoch(batch.epoch_id) if catalog_cards_only else batch.epoch_id
        epoch = journal_epoch
        if includes_workspace and batch.workspace_project_journal_generation is None:
            return RegistryChangeBatch("unavailable", after=after, reason_code="workspace_project_catalog_unprepared")
        if home_pin_digest is not None:
            epoch = self._browser_observation_epoch(epoch,
                batch.workspace_project_journal_generation if includes_workspace else None, home_pin_digest)
        try:
            self.cursor_codec.decode(after.token, namespace=_CHANGE_NAMESPACE, query=binding,
                                     field_mask="aggregate-membership", content_digest=epoch)
        except (ValueError, TypeError):
            return RegistryChangeBatch("resync_required", after=after, reason_code="registry_change_epoch_changed")
        except (OSError, RuntimeError):
            return RegistryChangeBatch("unavailable", after=after, reason_code="registry_cursor_unavailable")
        if batch.resync_required:
            return RegistryChangeBatch("resync_required", after=after, reason_code="registry_change_gap")
        try:
            next_cut = self._change_cut(sequence=batch.next_sequence, epoch=epoch, binding=binding)
        except (OSError, RuntimeError, ValueError):
            return RegistryChangeBatch("unavailable", after=after, reason_code="registry_cursor_unavailable")
        event_profile = {"collection": membership_collection} if membership_filter is not None else {}
        changes = tuple(RegistryChange(
            event_ref=canonical_payload_digest({"epoch": journal_epoch, "sequence": item.sequence, **event_profile}),
            resource_ref=f"{item.resource_kind}:{item.application_id}", kind=item.kind, revision=item.revision,
        ) for item in batch.changes)
        return RegistryChangeBatch("ready", after=after, next_cut=next_cut, changes=changes, has_more=batch.has_more)
