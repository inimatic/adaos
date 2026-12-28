"""Public SDK for distributed service membership, topology, routes, and operations."""

from __future__ import annotations

from typing import Annotated, Any, Iterable, Literal, Mapping, NotRequired, TypedDict

from adaos.domain.distributed_operations import TopologyPlan, TopologyPlanStep
from adaos.domain.distributed_runtime import (
    PARTITION_READ_ID_PATTERN,
    Dataset,
    DistributedRoute,
    LogicalServiceBinding,
    Partition,
    Replica,
    ServiceDefinition,
    ServiceEndpoint,
    ServiceGroup,
    ServiceInstance,
    TopologyLease,
    TopologyOperation,
    TransferRecord,
)
from adaos.sdk.core._ctx import require_ctx
from adaos.sdk.core.contracts import public_contract
from adaos.services.distributed_runtime import (
    AuthenticatedTransferSink,
    AuthenticatedTransferSource,
    BoundedTransferController,
    DistributedInspection,
    DistributedPrincipal,
    RetryableTopologyPhaseError,
    TopologyAdapter,
    TopologyStepContext,
    UncertainTopologyPhaseError,
    get_distributed_runtime,
)
from adaos.services.policy.skill_capabilities import require_skill_capability


_APPROVAL_PERMISSIONS = {
    "authority_handoff": "distributed.authority.handoff",
    "replica_remove": "distributed.replica.remove",
    "replica_data_delete": "distributed.data.delete",
}


def _principal(
    required: Iterable[str],
    *,
    approvals: Iterable[str] = (),
    scopes: Iterable[str] = (),
) -> DistributedPrincipal:
    ctx = require_ctx("sdk.distributed")
    current = ctx.skill_ctx.get()
    skill_name = str(getattr(current, "name", "") or "").strip()
    if not skill_name:
        raise RuntimeError("distributed SDK requires an active skill context")
    permissions = {str(item) for item in required}
    approval_set = {str(item) for item in approvals}
    for permission in sorted(permissions):
        require_skill_capability(ctx, permission)
    for approval in sorted(approval_set):
        permission = _APPROVAL_PERMISSIONS.get(approval)
        if permission is None:
            raise ValueError(f"unsupported distributed approval: {approval}")
        require_skill_capability(ctx, permission)
        permissions.add(permission)
    for scope in sorted({str(item) for item in scopes}):
        require_skill_capability(ctx, scope)
        permissions.add(f"scope:{scope}")
    return DistributedPrincipal.create(
        actor_ref=f"skill:{skill_name}",
        permissions=permissions,
        approvals=approval_set,
    )


def define_service(definition: ServiceDefinition) -> ServiceDefinition:
    return get_distributed_runtime().define_service(
        definition, principal=_principal(("distributed.service.manage",))
    )


def define_group(group: ServiceGroup, *, expected_revision: int) -> ServiceGroup:
    return get_distributed_runtime().define_group(
        group,
        expected_revision=expected_revision,
        principal=_principal(("distributed.service.manage",)),
    )


def register(
    instance: ServiceInstance,
    *,
    expected_revision: int = 0,
    lease_seconds: int = 90,
) -> ServiceInstance:
    """Join a service through an exact active Project component activation."""

    return get_distributed_runtime().register_instance(
        instance,
        expected_revision=expected_revision,
        lease_seconds=lease_seconds,
        principal=_principal(("distributed.service.register",)),
    )


def renew(
    instance_id: str,
    *,
    expected_revision: int,
    readiness: bool,
    status: str,
    health: Mapping[str, object],
    pressure: Mapping[str, object],
    lease_seconds: int = 90,
) -> ServiceInstance:
    return get_distributed_runtime().renew_instance(
        instance_id,
        expected_revision=expected_revision,
        readiness=readiness,
        status=status,
        health=health,
        pressure=pressure,
        lease_seconds=lease_seconds,
        principal=_principal(("distributed.service.renew",)),
    )


def drain(instance_id: str, *, expected_revision: int) -> ServiceInstance:
    return get_distributed_runtime().drain_instance(
        instance_id,
        expected_revision=expected_revision,
        principal=_principal(("distributed.service.drain",)),
    )


def invoke(
    instance_id: str,
    operation_id: str,
    arguments: Mapping[str, object] | None = None,
    *,
    request_id: str,
    timeout_seconds: float = 30.0,
) -> object:
    """Invoke one public operation on an admitted distributed service instance."""

    return get_distributed_runtime().invoke_instance(
        instance_id,
        operation_id,
        arguments or {},
        request_id=request_id,
        timeout_seconds=timeout_seconds,
        principal=_principal(("distributed.service.invoke",)),
    )


def define_dataset(dataset: Dataset, *, expected_revision: int) -> Dataset:
    return get_distributed_runtime().define_dataset(
        dataset,
        expected_revision=expected_revision,
        principal=_principal(("distributed.topology.manage",)),
    )


def put_partition(partition: Partition, *, expected_revision: int) -> Partition:
    return get_distributed_runtime().put_partition(
        partition,
        expected_revision=expected_revision,
        principal=_principal(("distributed.topology.manage",)),
    )


def observe_replica(replica: Replica, *, expected_revision: int) -> Replica:
    return get_distributed_runtime().observe_replica(
        replica,
        expected_revision=expected_revision,
        principal=_principal(("distributed.replica.observe",)),
    )


def route(
    dataset_id: str,
    partition_ids: Iterable[str],
    *,
    auth_scope: str,
    max_staleness_seconds: float | None = None,
    allow_partial: bool = False,
    allow_stale_fallback: bool = False,
    ttl_seconds: int = 60,
) -> DistributedRoute:
    return get_distributed_runtime().resolve_route(
        dataset_id,
        partition_ids,
        auth_scope=auth_scope,
        max_staleness_seconds=max_staleness_seconds,
        allow_partial=allow_partial,
        allow_stale_fallback=allow_stale_fallback,
        ttl_seconds=ttl_seconds,
        principal=_principal(("distributed.route.grant",), scopes=(auth_scope,)),
    )


def plan_replica_change(
    partition_id: str,
    *,
    action: str,
    source_instance_id: str | None,
    target_instance_id: str | None,
    replica_role: str,
) -> TopologyPlan:
    return get_distributed_runtime().plan_replica_change(
        partition_id,
        action=action,
        source_instance_id=source_instance_id,
        target_instance_id=target_instance_id,
        replica_role=replica_role,
        principal=_principal(("distributed.topology.plan",)),
    )


def save_plan(plan: TopologyPlan) -> TopologyPlan:
    return get_distributed_runtime().save_topology_plan(
        plan, principal=_principal(("distributed.topology.plan",))
    )


def get_plan(plan_digest: str) -> TopologyPlan:
    """Read one immutable reviewed topology plan by content digest."""

    return get_distributed_runtime().get_topology_plan(
        plan_digest,
        principal=_principal(("distributed.topology.inspect",)),
    )


def get_service_definition(definition_id: str, version: str) -> ServiceDefinition:
    """Read one immutable versioned service definition through the public SDK."""

    return get_distributed_runtime().get_service_definition(
        definition_id,
        version,
        principal=_principal(("distributed.topology.inspect",)),
    )


def get_operation(operation_id: str) -> TopologyOperation:
    """Read one durable topology operation by its stable identifier."""

    return get_distributed_runtime().get_topology_operation(
        operation_id,
        principal=_principal(("distributed.topology.inspect",)),
    )


def plan_rebalance(
    dataset_id: str,
    *,
    max_steps: int = 16,
    max_parallel: int = 2,
    throughput_bytes_per_second: int = 25 * 1024 * 1024,
) -> dict[str, object]:
    """Create a bounded reviewed rebalance plan with explicit resource estimates."""

    return get_distributed_runtime().plan_rebalance(
        dataset_id,
        max_steps=max_steps,
        max_parallel=max_parallel,
        throughput_bytes_per_second=throughput_bytes_per_second,
        principal=_principal(("distributed.topology.plan",)),
    )


def apply_plan(
    plan_digest: str,
    *,
    idempotency_key: str,
    approvals: Iterable[str] = (),
) -> TopologyOperation:
    return get_distributed_runtime().apply_topology_plan(
        plan_digest,
        idempotency_key=idempotency_key,
        principal=_principal(("distributed.topology.apply",), approvals=approvals),
    )


def handoff_authority(
    partition_id: str,
    target_instance_id: str,
    *,
    expected_partition_revision: int,
    expected_epoch: int,
    operation_id: str,
    lease_seconds: int = 120,
) -> TopologyLease:
    return get_distributed_runtime().handoff_authority(
        partition_id,
        target_instance_id,
        expected_partition_revision=expected_partition_revision,
        expected_epoch=expected_epoch,
        operation_id=operation_id,
        lease_seconds=lease_seconds,
        principal=_principal(
            ("distributed.authority.handoff",), approvals=("authority_handoff",)
        ),
    )


def inspect(
    *, cursors: Mapping[str, str | None] | None = None, limit: int = 50
) -> DistributedInspection:
    return get_distributed_runtime().inspect(
        cursors=cursors,
        limit=limit,
        principal=_principal(("distributed.topology.inspect",)),
    )


def explain_route(dataset_id: str, partition_ids: Iterable[str]) -> dict:
    return get_distributed_runtime().explain_route(
        dataset_id,
        partition_ids,
        principal=_principal(("distributed.topology.inspect",)),
    )


class LogicalBindingObservation(TypedDict):
    schema: Literal["adaos.distributed.logical_binding.v1"]
    application_ref: str
    project_release_digest: str
    workspace_ref: str
    capability_ref: str
    capability_version: str
    capability_digest: str
    binding_definition_ref: str
    binding_definition_digest: str
    binding_instance_ref: str
    binding_instance_revision_digest: str
    delivery_digest: str
    component_ref: str
    package_digest: str
    scope_kind: Literal["stateless"]


class LogicalCandidateObservation(TypedDict):
    instance_id: str
    node_id: str
    activation_id: str
    deployment_id: str
    release_digest: str
    package_digest: str
    runtime_generation: int
    topology_generation: int
    instance_revision: int
    deployment_revision: int
    lease_id: str
    lease_valid_until: str
    node_facts_digest: str
    transport: Literal["local", "member"]


class LogicalBlockedObservation(TypedDict):
    instance_id: str
    reason: str


class LogicalOperationPolicyObservation(TypedDict):
    side_effects: str
    approval_scope: dict[str, Any]
    permissions: list[str]
    application_access: dict[str, str]
    permissions_source: Literal["resolved_manifest", "undeclared"]


class LogicalOperationContractObservation(TypedDict):
    schema: Literal["adaos.distributed.logical_operation_contract.v1"]
    state: Literal["prepared", "unprepared", "unavailable"]
    operation_id: str
    entry_point: str | None
    component_ref: str
    package_digest: str
    package_version: str
    package_manifest_digest: str
    execution_authority: Literal[False]
    reason_code: NotRequired[str]
    contract_digest: NotRequired[str]
    policy_contract: NotRequired[LogicalOperationPolicyObservation]
    input_schema: NotRequired[dict[str, Any]]
    output_schema: NotRequired[dict[str, Any]]
    errors: NotRequired[list[str]]


class LogicalExecutorReadyObservation(TypedDict):
    schema: Literal["adaos.distributed.executor_observation.v1"]
    state: Literal["ready"]
    execution_authority: Literal[False]
    request_digest: str
    node_id: str
    activation_id: str
    runtime_generation: Annotated[int, {"minimum": 1}]
    package_digest: str
    policy_digest: str
    input_schema_digest: str
    output_schema_digest: str
    runtime_slot_ref: str
    resolved_manifest_digest: str


class LogicalExecutorUnavailableObservation(TypedDict):
    schema: Literal["adaos.distributed.executor_observation.v1"]
    state: Literal["unavailable"]
    execution_authority: Literal[False]
    reason_code: str
    request_digest: NotRequired[str]
    node_id: NotRequired[str]


LogicalExecutorObservation = LogicalExecutorReadyObservation | LogicalExecutorUnavailableObservation


class LogicalServiceObservation(TypedDict):
    schema: Literal["adaos.distributed.logical_service_observation.v1"]
    state: Literal["ready", "unavailable"]
    binding: LogicalBindingObservation
    binding_digest: str
    requirement_ref: str
    operation_id: str
    group_id: str
    group_revision: int
    topology_generation: int
    locality: Literal["local", "remote_allowed"]
    candidates: Annotated[list[LogicalCandidateObservation], {"maxItems": 1000}]
    blocked: Annotated[list[LogicalBlockedObservation], {"maxItems": 1000}]
    selected_instance_id: str | None
    execution_authority: Literal[False]
    execution_contract: NotRequired[LogicalOperationContractObservation]
    executor_observation: NotRequired[LogicalExecutorObservation]
    partition_id: NotRequired[str]


@public_contract(
    capabilities=("distributed.topology.inspect",),
    effects=(),
    errors=("invalid_logical_service_address", "logical_service_observation_operator_only", "logical_service_observer_not_configured",
            "logical_service_authority_unavailable", "logical_group_binding_mismatch",
            "logical_group_unavailable", "logical_group_ambiguous", "logical_group_selection_unavailable",
            "logical_group_selection_changed", "logical_service_definition_mismatch",
            "logical_requirement_policy_unavailable", "logical_privacy_policy_unsupported",
            "logical_membership_observation_incomplete", "logical_membership_observation_changed",
            "logical_binding_or_group_changed", "logical_activation_observation_incomplete",
            "logical_activation_observation_changed", "logical_route_owner_changed",
            "logical_partition_scope_mismatch", "logical_partition_unavailable",
            "logical_partition_observation_incomplete", "logical_partition_observation_changed",
            "logical_group_capacity_inconsistent", "addressed_node_inventory_unavailable"),
    boundedness={"kind": "addressed_current_group", "maximum_items": 1000, "group_resolution_maximum": 2,
                 "operation_contract_max_bytes": 262144, "executor_observation_max_bytes": 16384,
                 "executor_probe_max_age_seconds": 15},
    stability="experimental",
    runtime_support={"authority": "existing_internal_skill_topology_inspection",
                     "required_capability": "distributed.topology.inspect",
                     "application_delegation": "unsupported",
                     "read_modes": ["current"], "state_space": "unsupported",
                     "group_selection": "explicit_group_or_unique_current_binding",
                     "operation_contract": "optional_exact_prepared_package_declaration",
                     "executor_observation": "optional_current_exact_selected_local_or_member_slot",
                     "route_grant": False, "execution_or_mutation_authority": False,
                     "remote_placement_observation": True, "remote_invocation": False},
)
def observe_logical_service(
    group_id: Annotated[str, {"minLength": 1, "maxLength": 500}] | None = None, *,
    application_ref: Annotated[str, {"pattern": "^application:", "maxLength": 300}],
    project_release_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}],
    capability_ref: Annotated[str, {"pattern": "^capability:", "maxLength": 300}],
    operation_id: Annotated[str, {"minLength": 1, "maxLength": 200}],
    requirement_ref: Annotated[str, {"pattern": "^requirement:", "maxLength": 300}] | None = None,
    include_operation_contract: bool = False,
    include_executor_observation: bool = False,
    partition_id: Annotated[str, {"pattern": PARTITION_READ_ID_PATTERN}] | None = None,
) -> LogicalServiceObservation:
    """Observe one current logical service group or its addressed partition owner.

    The group is a logical address, not an instance or node selector.
    If omitted, only one complete exact desired binding relation may resolve;
    ambiguous or unprepared groups are refused, never chosen by locality. The
    existing internal skill capability admits inspection only. No delegated
    Application caller may borrow that operator profile, and the result is
    never a route token or permission to invoke the selected member.
    Optional operation detail uses the existing immutable admitted package
    declaration, not the selected node's slot or an execution decision.
    Optional executor observation checks that selected node's actual current
    native activation/slot against this declaration, via the existing member
    link when remote. It is a bounded read, not remote invocation admission.
    """
    from adaos.services.policy.caller import current_caller
    from adaos.services.policy.invocation import current_envelope

    if current_caller() is not None or current_envelope() is not None:
        raise PermissionError("logical_service_observation_operator_only")
    if type(include_operation_contract) is not bool or type(include_executor_observation) is not bool:
        raise ValueError("invalid_logical_service_address")
    principal = _principal(("distributed.topology.inspect",))
    return get_distributed_runtime().observe_logical_service(
        group_id=group_id, application_ref=application_ref,
        project_release_digest=project_release_digest, capability_ref=capability_ref,
        operation_id=operation_id, principal=principal, requirement_ref=requirement_ref,
        include_executor_observation=include_executor_observation, partition_id=partition_id,
    ).to_dict(include_operation_contract=include_operation_contract)


OPERATOR_PROJECTION_SCHEMA = "adaos.distributed.operator_projection.v2"


__all__ = [
    "AuthenticatedTransferSink",
    "AuthenticatedTransferSource",
    "BoundedTransferController",
    "Dataset",
    "DistributedInspection",
    "DistributedRoute",
    "LogicalServiceBinding",
    "LogicalServiceObservation",
    "OPERATOR_PROJECTION_SCHEMA",
    "Partition",
    "Replica",
    "RetryableTopologyPhaseError",
    "ServiceDefinition",
    "ServiceEndpoint",
    "ServiceGroup",
    "ServiceInstance",
    "TopologyAdapter",
    "TopologyLease",
    "TopologyOperation",
    "TopologyPlan",
    "TopologyPlanStep",
    "TopologyStepContext",
    "TransferRecord",
    "UncertainTopologyPhaseError",
    "apply_plan",
    "define_dataset",
    "define_group",
    "define_service",
    "drain",
    "explain_route",
    "get_plan",
    "get_service_definition",
    "get_operation",
    "handoff_authority",
    "inspect",
    "invoke",
    "observe_replica",
    "observe_logical_service",
    "plan_replica_change",
    "plan_rebalance",
    "put_partition",
    "register",
    "renew",
    "route",
    "save_plan",
]
