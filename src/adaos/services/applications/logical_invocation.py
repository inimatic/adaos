"""The CBS/IIA adapter over the existing service and resource owners.

The browser supplies only a logical address and a Core launch reference. A
semantic delivery does not imply a current actor grant, and an eligible
ServiceInstance does not imply executable authority. The ordinary local IIA
admission/execution fence remains responsible for both.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, Mapping

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.invocation import (
    ApplicationExecutionIdentity, ComponentBinding, InvocationAdmissionError,
    InvocationEnvelope, LogicalInvocationTarget, LogicalOperationAddress,
)
from adaos.domain.node_identity import node_identity_token
from adaos.services.distributed_runtime.logical_service import (
    LogicalServiceRouteObservation, LogicalServiceRouteUnavailable, _observe_logical_service_owner,
)
from adaos.services.distributed_runtime.runtime import get_distributed_runtime
from adaos.services.skill.tool_contract import side_effects_are_read_only
from .cbs_activation import ActiveApplicationBindingObservation, CurrentCBSBindingUnavailable


def _runtime(ctx: Any, application: ApplicationExecutionIdentity):
    if application.runtime_source not in {"stable_installation", "local_trial", "prerelease_trial"}:
        raise InvocationAdmissionError("binding_unavailable", "logical_runtime_not_admitted")
    authority = getattr(ctx, "authority_context", None) or ctx
    state = Path(getattr(ctx, "authority_state_dir", None) or authority.paths.state_dir()).resolve()
    node = node_identity_token(getattr(getattr(authority, "config", None), "node_id", None))
    try:
        runtime = get_distributed_runtime()
    except RuntimeError as exc:
        raise InvocationAdmissionError("binding_unavailable", "logical_service_unavailable") from exc
    if (
        runtime.store.state_dir != state
        or runtime.deployment_store.state_dir != state
        or not node or node_identity_token(runtime.local_node_id) != node
        or runtime.logical_binding_observer is None
    ):
        raise InvocationAdmissionError("binding_unavailable", "logical_service_authority_unavailable")
    return runtime


def _binding_address(application: ApplicationExecutionIdentity, address: LogicalOperationAddress) -> dict:
    return {
        "application_ref": f"application:{application.application_id}",
        "project_release_digest": application.release_digest,
        "capability_ref": address.capability_ref,
        "operation_id": address.operation_id,
        "requirement_ref": address.requirement_ref,
        **({"runtime_root_ref": application.runtime_root_ref} if application.runtime_root_ref != "workspace" else {}),
    }


def _require_operation(binding: ActiveApplicationBindingObservation) -> None:
    if binding.package.kind != "skill" or binding.operation_tool is None or binding.requirement is None:
        raise InvocationAdmissionError("binding_unavailable", "logical_operation_delivery_unavailable")
    policy = binding.requirement.to_dict()["policy_constraints"]
    if (
        binding.instance.to_dict().get("tenant_ref") is not None
        or policy.get("privacy", "application-declared") != "application-declared"
        or policy.get("locality") not in {"local", "remote_allowed"}
    ):
        raise InvocationAdmissionError("binding_unavailable", "logical_scope_profile_not_qualified")


def prepare_logical_operation(
    ctx: Any, application: ApplicationExecutionIdentity, address: LogicalOperationAddress,
    *, arguments: Mapping[str, Any],
) -> ActiveApplicationBindingObservation:
    """Resolve the immutable semantic operation after a verified launch.

    This does not read group/instance topology or grant the user a tool. The
    existing IIA gate still evaluates the exact component tool and actor.
    """
    runtime = _runtime(ctx, application)
    if application.runtime_root_ref != "workspace" and address.partition_id is None:
        raise InvocationAdmissionError("binding_unavailable", "logical_trial_partition_read_required")
    try:
        binding = runtime.logical_binding_observer(**_binding_address(application, address))
    except (CurrentCBSBindingUnavailable, OSError, ValueError) as exc:
        raise InvocationAdmissionError("binding_unavailable", "logical_operation_unavailable") from exc
    _require_operation(binding)
    if address.resource_ref is not None:
        policy = binding.operation_policy.runtime_contract() if binding.operation_policy is not None else {}
        access = policy.get("application_access") or {}
        argument = access.get("resource_argument")
        if not side_effects_are_read_only(policy.get("side_effects")) or not argument:
            raise InvocationAdmissionError("binding_unavailable", "logical_partition_read_contract_required")
        if arguments.get(argument) != address.resource_ref:
            raise InvocationAdmissionError("not_authorized", "logical_partition_argument_mismatch")
    return binding


def observe_logical_execution_target(
    ctx: Any, application: ApplicationExecutionIdentity, address: LogicalOperationAddress,
    binding: ComponentBinding | ActiveApplicationBindingObservation, *, expected_binding_digest: str,
) -> tuple[LogicalInvocationTarget, LogicalServiceRouteObservation]:
    return _observe_logical_target(ctx, application, address, binding,
                                   expected_binding_digest=expected_binding_digest, transport=None)


def _observe_logical_target(
    ctx: Any, application: ApplicationExecutionIdentity, address: LogicalOperationAddress,
    binding: ComponentBinding | ActiveApplicationBindingObservation, *, expected_binding_digest: str,
    transport: Literal["local", "member"] | None,
) -> tuple[LogicalInvocationTarget, LogicalServiceRouteObservation]:
    runtime = _runtime(ctx, application)
    for can_refresh in (True, False):
        try:
            observation = _observe_logical_service_owner(
                runtime, group_id=address.group_id, partition_id=address.partition_id,
                **_binding_address(application, address),
            )
            break
        except LogicalServiceRouteUnavailable as exc:
            reason = str(exc)
            # A source update can cross the two owner observations. Start a
            # fresh observation once. Acceptance still compares its entire
            # route to the reserved target, and no tool invocation is replayed.
            if can_refresh and address.partition_id is not None and reason in {
                "logical_partition_observation_changed", "logical_membership_observation_changed",
                "logical_route_owner_changed",
            }:
                continue
            if reason not in {"logical_group_ambiguous", "logical_group_selection_unavailable",
                              "logical_group_selection_changed", "logical_group_unavailable",
                              "logical_partition_unavailable", "logical_partition_scope_mismatch",
                              "logical_partition_observation_incomplete", "logical_partition_observation_changed"}:
                reason = "logical_service_unavailable"
            raise InvocationAdmissionError("binding_unavailable", reason) from exc
    current = observation.active_binding
    _require_operation(current)
    candidate = observation.selected
    selected_transport = transport or (candidate.transport if candidate else None)
    if isinstance(binding, ComponentBinding):
        matches = (
            current.package.key == binding.component_ref
            and current.package.digest == binding.package_digest
            and current.package.version == binding.package_version
            and current.package.manifest_digest == binding.package_manifest_digest
            and current.operation_entry_point == binding.entry_point
            and binding.provider.runtime_root_ref == application.runtime_root_ref
        )
        if selected_transport == "member":
            matches = (matches and current.operation_policy is not None
                       and canonical_payload_digest(current.operation_policy.runtime_contract()) == binding.contract_digest)
    else:
        # Pre-routing semantics must still match the active native binding.
        # This is not a physical slot or an alternate source of authority.
        matches = (
            current.package == binding.package
            and current.operation_entry_point == binding.operation_entry_point
            and binding.operation_policy is not None
            and current.operation_policy is not None
            and current.operation_policy.digest == binding.operation_policy.digest
        )
    if observation.binding_digest != expected_binding_digest or not matches:
        raise InvocationAdmissionError("binding_mismatch", "logical_operation_binding_changed")
    if candidate is None:
        reason = "logical_partition_unavailable" if address.partition_id is not None else "logical_service_unavailable"
        if any(block_reason == "node_trial_partition_read_protocol_unavailable" for _, block_reason in observation.blocked):
            reason = "logical_trial_member_protocol_unavailable"
        raise InvocationAdmissionError("binding_unavailable", reason)
    selected_locally = candidate.node_id == runtime.local_node_id
    if (selected_transport not in {"local", "member"} or candidate.transport != selected_transport
            or selected_locally != (selected_transport == "local")):
        reason = "logical_remote_invocation_not_qualified" if transport == "local" else "logical_member_route_changed"
        raise InvocationAdmissionError("binding_unavailable", reason)
    exact_address = LogicalOperationAddress(
        observation.group_id, address.capability_ref, address.operation_id,
        observation.requirement_ref, address.partition_id,
    )
    candidate_facts = candidate.to_dict()
    if address.partition_id is not None:
        # A renewal of the same live membership is independent of the
        # admitted address. Replacement memberships have a distinct lease ID.
        del candidate_facts["instance_revision"], candidate_facts["lease_valid_until"]
    route_digest = canonical_payload_digest({
        "schema": f"adaos.invocation.{selected_transport}_logical_route.v1",
        "address": exact_address.to_dict(),
        "binding_digest": observation.binding_digest,
        "group_revision": observation.group_revision,
        "topology_generation": observation.topology_generation,
        "candidate": candidate_facts,
        **({"partition_digest": observation.partition_digest} if observation.partition_digest is not None else {}),
        **({"executor_binding_digest": observation.executor_binding.binding_digest} if observation.executor_binding is not None else {}),
    })
    target = LogicalInvocationTarget(
        exact_address, observation.binding_digest, route_digest, "node:" + node_identity_token(candidate.node_id),
        candidate.instance_id, candidate.activation_id, observation.group_revision,
        observation.topology_generation, candidate.runtime_generation,
        group_resolution="unique_binding" if address.group_id is None else None,
    )
    return target, observation


def verify_current_logical_invocation(ctx: Any, envelope: InvocationEnvelope) -> None:
    """Recheck at the current executor/replay access fence, never re-dispatch."""
    if envelope.logical_target is not None:
        _verify_current_logical_target(ctx, envelope, transport="local")


def verify_current_member_logical_invocation(ctx: Any, envelope: InvocationEnvelope) -> LogicalServiceRouteObservation:
    if envelope.logical_target is None or envelope.executor_node_ref == envelope.admitted_by:
        raise InvocationAdmissionError("binding_unavailable", "member_execution_required")
    return _verify_current_logical_target(ctx, envelope, transport="member")


def _verify_current_logical_target(ctx: Any, envelope: InvocationEnvelope, *,
                                   transport: Literal["local", "member"]) -> LogicalServiceRouteObservation:
    target = envelope.logical_target
    if target is None:
        raise InvocationAdmissionError("authority_invalid", "logical_operation_witness_missing")
    current, observation = _observe_logical_target(
        ctx, envelope.application,
        replace(target.address, group_id=None) if target.group_resolution == "unique_binding" else target.address,
        envelope.binding,
        expected_binding_digest=target.binding_digest,
        transport=transport,
    )
    if current != target:
        raise InvocationAdmissionError("binding_mismatch", "logical_route_changed_before_acceptance")
    return observation
