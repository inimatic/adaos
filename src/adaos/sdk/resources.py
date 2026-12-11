"""Public typed access to the current skill's Resource Workbench records."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal, TypedDict

from adaos.domain.personalization_access import SubjectRef
from adaos.sdk.core import SdkRuntimeNotInitialized
from adaos.sdk.core.contracts import public_contract
from adaos.sdk.data.context import get_current_skill
from adaos.services.resources.read_authority import ResourceReadAuthority
from adaos.services.resources.workbench import ResourceWorkbenchService


def _identity() -> tuple[str, dict[str, str]]:
    current = get_current_skill()
    skill_name = str(getattr(current, "name", "") or "").strip()
    if not skill_name:
        raise SdkRuntimeNotInitialized("sdk.resources", "current skill is not set")
    return skill_name, {"id": f"skill:{skill_name}", "role": "member"}


def _owned_type(resource_type: str) -> tuple[str, dict[str, str]]:
    skill_name, actor = _identity()
    token = str(resource_type or "").strip()
    if not token.startswith(f"skill.{skill_name}."):
        raise PermissionError(f"resource_type is not owned by current skill: {token}")
    return token, actor


def _read_authority(actor: Mapping[str, str]) -> ResourceReadAuthority:
    from adaos.sdk import access
    from adaos.services.policy.caller import current_caller
    from adaos.services.policy.invocation import current_envelope, current_accepted_executor_facts
    from adaos.services.policy.lifecycle import current_lifecycle_authority

    skill_name = actor["id"].removeprefix("skill:")
    caller = current_caller()
    lifecycle = current_lifecycle_authority()
    if lifecycle is not None:
        service = SubjectRef("service", "skill_lifecycle")
        return ResourceReadAuthority.scoped_skill(skill_name, service, access.require, recheck=access._recheck_current)
    envelope = current_envelope()
    if envelope is not None:
        if caller is None or caller != envelope.principal.actor:
            raise PermissionError("resource_caller_required")
        # A legacy resource without explicit read capabilities may be used
        # inside the already admitted exact owner invocation. This is not a
        # standalone caller grant for all tools or a different component.
        # Explicit resource requirements still narrow that permission ceiling.
        facts = current_accepted_executor_facts()
        return ResourceReadAuthority.scoped_skill(
            skill_name, caller, access.require, subject=envelope.principal.subject,
            default_capability=envelope.permission_id,
            recheck=access._recheck_current,
            declaration_binding=facts.resource_declaration_binding if facts is not None else None,
        )
    if caller is None:
        return ResourceReadAuthority.internal_skill(skill_name)
    return ResourceReadAuthority.scoped_skill(skill_name, caller, access.require, recheck=access._recheck_current)


_RESOURCE_READ_ERRORS = ("resource_capability_denied", "resource_caller_required", "resource_owner_scope_mismatch",
                         "resource_scoped_policy_unavailable", "resource_read_policy_invalid",
                         "resource_read_policy_unavailable", "resource_collection_read_not_declared",
                         "resource_owner_changed_during_observation", "resource_declaration_not_bound",
                         "resource_owner_declaration_changed")

# The existing versioned Resource ABI owns the declaration. Do not generate
# another field/command schema in the SDK; discovery names that contract and
# returns the actual provider's effective declaration.
ResourceDefinition = Annotated[dict[str, Any], {"x-adaos-contract": "adaos.resource.definition.v1"}]


@public_contract(
    effects=(), errors=_RESOURCE_READ_ERRORS,
    boundedness={"kind": "addressed_current_definition", "maximum_items": 1},
    stability="experimental",
    runtime_support={"provider": "current_skill_local_crud", "definition_schema": "adaos.resource.definition.v1",
                     "read_modes": ["current"], "caller": "verified_skill_scope_or_qualified_internal",
                     "declaration_binding": "exact_prepared_package_or_legacy_owner_profile",
                     "scoped_field_row_policy": "unsupported", "execution_or_mutation_authority": False},
)
def definition(resource_type: str) -> ResourceDefinition | None:
    """Observe one owned declaration under the current read authority."""

    token, actor = _owned_type(resource_type)
    return ResourceWorkbenchService().definition(token, read_authority=_read_authority(actor))


class ResourceQueryResult(TypedDict):
    ok: Literal[True]
    resource_type: str
    definition: ResourceDefinition
    items: Annotated[list[dict[str, Any]], {"maxItems": 1000}]
    count: Annotated[int, {"minimum": 0, "maximum": 1000}]
    cursor: None
    unsupported_filters: Annotated[list[str], {"maxItems": 0}]
    trace: dict[str, Any]


@public_contract(
    effects=(), errors=(*_RESOURCE_READ_ERRORS, "unsupported resource query filters", "unsupported resource query sort fields",
                        "Scoped search requires unique declared record fields"),
    boundedness={"kind": "current_query_result", "default_limit": 200, "maximum_items": 1000, "zero_limit": "metadata_only",
                 "native_shared_document_parse_bounded_by_result": False},
    pagination={"cursor": False, "retained_snapshot": False},
    stability="experimental",
    runtime_support={"provider": "current_skill_local_crud", "query_schema": "adaos.resource.query.v1",
                     "definition_schema": "adaos.resource.definition.v1", "read_modes": ["current"],
                     "declaration_binding": "exact_prepared_package_or_legacy_owner_profile",
                     "filters": "declared_only", "sort": "declared_only", "search_fields": "declared_record_fields_maximum_24",
                     "scoped_field_row_policy": "unsupported", "relation_filters": "unsupported", "include": "unsupported",
                     "journal": "existing_bounded_query_trace", "execution_or_mutation_authority": False},
)
def query(
    resource_type: str,
    *,
    filters: Mapping[str, Any] | None = None,
    search: str = "",
    sort: Sequence[str | Mapping[str, Any]] | None = None,
    limit: Annotated[int, {"minimum": 0, "maximum": 1000}] | None = None,
    search_fields: Annotated[Sequence[str], {"minItems": 1, "maxItems": 24, "uniqueItems": True}] | None = None,
) -> ResourceQueryResult:
    """Query one owned resource with current declared read admission.

    The Core-bound actor and subject are not supplied by the caller. Legacy
    internal skill reads have no user-grant claim; declared caller capabilities
    require verified authority. Scoped row/field policies are not supported.
    The optional search field scope uses the actual declaration. The result is
    bounded, not a retained page or a bound on the legacy owner-document parse.
    """

    token, actor = _owned_type(resource_type)
    request: dict[str, Any] = {
        "schema": "adaos.resource.query.v1",
        "resource_type": token,
        "filters": dict(filters or {}),
        "search": str(search or ""),
        "sort": list(sort or []),
        "actor": actor,
    }
    if limit is not None:
        request["limit"] = int(limit)
    if search_fields is not None:
        request["search_fields"] = list(search_fields)
    return ResourceWorkbenchService().query(request, read_authority=_read_authority(actor))


class LocalResourceOperationValue(TypedDict):
    record: dict[str, Any] | None
    records: list[dict[str, Any]] | None
    record_id: str
    deleted: bool
    generation: int
    owner_ref: str


class _ResourceOperationOutcome(TypedDict):
    ok: Literal[True]
    resource_type: str
    operation_id: str
    result: LocalResourceOperationValue


class ResourceOperationCompleted(_ResourceOperationOutcome):
    trace: dict[str, Any]
    event: dict[str, Any]


class ResourceOperationReplayed(_ResourceOperationOutcome):
    replayed: Literal[True]


def _owned_operation_request(resource_type: str, operation_id: str, *, record_id: str, payload: Mapping[str, Any] | None,
                             expected_revision: int | str | None, idempotency_key: str | None
                             ) -> tuple[dict[str, Any], ResourceReadAuthority]:
    token, actor = _owned_type(resource_type)
    request: dict[str, Any] = {
        "schema": "adaos.resource.operation.v1",
        "resource_type": token,
        "operation_id": str(operation_id or "").strip(),
        "record_id": str(record_id or "").strip(),
        "payload": dict(payload or {}),
        "actor": actor,
    }
    if expected_revision is not None:
        request["expected_revision"] = expected_revision
    if idempotency_key:
        request["idempotency_key"] = str(idempotency_key)
    return request, _read_authority(actor)


@public_contract(
    effects=("resource_owned_operation",),
    errors=("resource_capability_denied", "resource_caller_required", "resource_owner_scope_mismatch",
            "resource_scoped_policy_unavailable", "resource_operation_policy_invalid",
            "resource_operation_policy_unavailable", "resource_operation_profile_unavailable",
            "resource_delegation_profile_unavailable", "resource_owner_declaration_changed", "resource_declaration_not_bound",
            "resource_legacy_receipt_requires_resolution"),
    boundedness={"kind": "one_declared_operation", "mutation_maximum_records": 1, "legacy_list_unbounded": True},
    stability="experimental",
    runtime_support={"provider": "current_skill_local_crud", "qualified_caller": "verified_skill_scope",
                     "declaration_binding": "exact_prepared_package_or_legacy_owner_profile",
                     "callerless_profile": "skill_internal_without_declared_caller_capability",
                     "mutation_default_permission": "workspace.write",
                     "declared_operation_capabilities": "current_policy_required",
                     "scoped_field_row_policy": "unsupported", "delegation_mapping": "unsupported",
                     "receipt": "existing_owner_bounded_retention", "legacy_receipt": "conflict_without_replay"},
)
def operate(
    resource_type: str,
    operation_id: str,
    *,
    record_id: str = "",
    payload: Mapping[str, Any] | None = None,
    expected_revision: int | str | None = None,
    idempotency_key: str | None = None,
) -> ResourceOperationCompleted | ResourceOperationReplayed:
    """Invoke one declared current-skill operation under the actual caller law.

    An admitted read is not a mutation grant. Current command admission and
    the native declaration are rechecked at the owner boundary; existing
    exact receipts are observed without a second effect.
    """

    request, authority = _owned_operation_request(resource_type, operation_id, record_id=record_id, payload=payload,
        expected_revision=expected_revision, idempotency_key=idempotency_key)
    return ResourceWorkbenchService().operate(request, operation_authority=authority)


class ResourceOperationObserved(TypedDict):
    ok: Literal[True]
    status: Literal["completed"]
    resource_type: str
    operation_id: str
    effect_generation: Annotated[int, {"minimum": 1}]


class ResourceOperationUnobserved(TypedDict):
    ok: Literal[False]
    status: Literal["unknown"]


@public_contract(
    effects=(),
    errors=("resource_operation_identity_required", "resource_capability_denied", "resource_caller_required",
            "resource_owner_scope_mismatch", "resource_scoped_policy_unavailable", "resource_read_policy_unavailable",
            "resource_read_policy_invalid", "resource_collection_read_not_declared", "resource_delegation_profile_unavailable",
            "resource_operation_policy_unavailable", "resource_operation_policy_invalid",
            "resource_owner_changed_during_observation", "resource_legacy_receipt_requires_resolution",
            "resource_owner_declaration_changed", "resource_declaration_not_bound",
            "resource_receipt_observation_invalid", "resource operation identity names a different intent"),
    boundedness={"kind": "one_exact_retained_owner_receipt", "maximum_items": 1, "owner_retention": 128},
    stability="experimental",
    runtime_support={"provider": "current_skill_local_crud", "read": "current_collection_and_command_admission",
                     "declaration_binding": "exact_prepared_package_or_legacy_owner_profile",
                     "mode": "passive_status_only", "historical_business_payload": "not_disclosed",
                     "effect": "never_execute_or_replay", "unknown": "no_proof_never_retry_authority",
                     "scoped_field_row_policy": "unsupported", "delegation_mapping": "unsupported"},
)
def observe_operation(
    resource_type: str,
    operation_id: str,
    *,
    idempotency_key: Annotated[str, {"minLength": 1}],
    record_id: str = "",
    payload: Mapping[str, Any] | None = None,
    expected_revision: int | str | None = None,
) -> ResourceOperationObserved | ResourceOperationUnobserved:
    """Observe completion of one original exact mutation intent without executing it.

    Supply the same operation, key, record, payload and expected revision as
    the original call. Current collection and command policy are required.
    An unknown outcome does not mean the effect did not happen; never use it
    as retry authority. Historical results are not returned on this profile.
    """
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise ValueError("resource_operation_identity_required")
    request, authority = _owned_operation_request(resource_type, operation_id, record_id=record_id, payload=payload,
        expected_revision=expected_revision, idempotency_key=idempotency_key)
    return ResourceWorkbenchService().observe_operation(request, operation_authority=authority)


__all__ = ["definition", "operate", "observe_operation", "query"]
