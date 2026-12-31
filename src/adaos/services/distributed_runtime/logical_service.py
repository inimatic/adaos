"""Current logical service observation over the existing owners.

No invocation, bearer route, member assertion, or data/authority handoff is
issued here. The local IIA adapter uses the same private owner observation
after its own admission; an eligible placement is not access authority.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime
import re
from typing import Any, TYPE_CHECKING

from adaos.domain.artifact_release import canonical_json_bytes, canonical_payload_digest
from adaos.domain.distributed_runtime import (
    PARTITION_READ_ID_PATTERN, PARTITION_READ_PROTOCOL, PARTITION_READ_PROTOCOL_VERSION,
    TRIAL_PARTITION_READ_PROTOCOL, TRIAL_PARTITION_READ_PROTOCOL_VERSION,
    LogicalServiceBinding, ServiceDefinition, ServiceGroup, ServiceInstance, TopologyLease,
)
from adaos.domain.project_deployment import ComponentActivation, NodeInventoryRecord
from adaos.services.applications.cbs_activation import ActiveApplicationBindingObservation, CurrentCBSBindingUnavailable
from adaos.services.project_deployment.activation_observation import ActivationObservationIndex, ActivationObservationUnavailable
from adaos.services.project_deployment.inventory import NodeInventoryObservationUnavailable
from adaos.services.project_deployment.planner import ProjectDeploymentPlanner
from adaos.services.project_deployment.store import ProjectDeploymentStoreError

from .authorization import DistributedPrincipal
from .relation_observation import (
    DistributedObservationUnavailable, GroupBindingObservationIndex, ReplicaObservationIndex, ServiceInstanceObservationIndex,
    logical_group_binding_key,
)
from .runtime import DistributedRuntimeError, StaleAuthorityEpochError
from .store import DistributedStoreError

if TYPE_CHECKING:
    from .runtime import DistributedRuntime


class LogicalServiceRouteUnavailable(DistributedRuntimeError):
    pass


def logical_service_binding(binding: ActiveApplicationBindingObservation) -> LogicalServiceBinding:
    """Project the exact logical relation the existing group owner may declare."""
    instance = binding.instance.to_dict()
    if binding.package.kind != "skill" or instance.get("tenant_ref") is not None:
        raise LogicalServiceRouteUnavailable("stateless_workspace_service_profile_required")
    return LogicalServiceBinding(
        application_ref=binding.application_ref,
        project_release_digest=binding.project_release_digest,
        workspace_ref=instance["workspace_ref"],
        capability_ref=binding.capability.capability_ref,
        capability_version=binding.capability.version,
        capability_digest=binding.capability.digest,
        binding_definition_ref=binding.definition.binding_definition_ref,
        binding_definition_digest=binding.definition.digest,
        binding_instance_ref=binding.instance.stable_ref,
        binding_instance_revision_digest=binding.instance.digest,
        delivery_digest=binding.delivery.digest,
        component_ref=binding.package.key,
        package_digest=binding.package.digest,
    )


@dataclass(frozen=True, slots=True)
class LogicalRouteCandidate:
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
    transport: str

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


@dataclass(frozen=True, slots=True)
class LogicalServiceRouteObservation:
    binding: LogicalServiceBinding
    binding_digest: str
    requirement_ref: str
    operation_id: str
    group_id: str
    group_revision: int
    topology_generation: int
    locality: str
    candidates: tuple[LogicalRouteCandidate, ...]
    blocked: tuple[tuple[str, str], ...]
    # Core-private exact semantic witness; not part of operator projections
    # or comparison on an unrelated WorkspaceLock member's revision.
    active_binding: ActiveApplicationBindingObservation = field(repr=False, compare=False)
    executor_observation: dict[str, Any] | None = field(default=None, repr=False, compare=False)
    partition_digest: str | None = field(default=None, repr=False)
    partition_id: str | None = None
    executor_binding: ActiveApplicationBindingObservation | None = field(default=None, repr=False, compare=False)

    @property
    def selected(self) -> LogicalRouteCandidate | None:
        return self.candidates[0] if self.candidates else None

    def to_dict(self, *, include_operation_contract: bool = False) -> dict[str, Any]:
        result = {
            "schema": "adaos.distributed.logical_service_observation.v1",
            "state": "ready" if self.candidates else "unavailable",
            "binding": self.binding.to_dict(),
            "binding_digest": self.binding_digest,
            "requirement_ref": self.requirement_ref,
            "operation_id": self.operation_id,
            "group_id": self.group_id,
            "group_revision": self.group_revision,
            "topology_generation": self.topology_generation,
            "locality": self.locality,
            "candidates": [item.to_dict() for item in self.candidates],
            "blocked": [{"instance_id": identity, "reason": reason} for identity, reason in self.blocked],
            "selected_instance_id": self.selected.instance_id if self.selected else None,
            "execution_authority": False,
        }
        if include_operation_contract:
            result["execution_contract"] = self._operation_contract_projection()
        if self.partition_id is not None:
            result["partition_id"] = self.partition_id
        if self.executor_observation is not None:
            result["executor_observation"] = dict(self.executor_observation)
        return result

    def _operation_contract_projection(self) -> dict[str, Any]:
        # Progressive detail from the same exact current admitted operation
        # owner. No local slot/package fetch, execution grant or route token.
        active = self.active_binding
        common = {
            "schema": "adaos.distributed.logical_operation_contract.v1",
            "operation_id": self.operation_id,
            "entry_point": active.operation_entry_point,
            "component_ref": active.package.key,
            "package_digest": active.package.digest,
            "package_version": active.package.version,
            "package_manifest_digest": active.package.manifest_digest,
            "execution_authority": False,
        }
        policy = active.operation_policy
        if policy is None or active.operation_entry_point is None:
            return {**common, "state": "unprepared", "reason_code": "prepared_operation_policy_unavailable"}
        policy_value = policy.to_dict()
        if not policy_value["side_effects"]:
            return {**common, "state": "unavailable", "reason_code": "operation_effect_undeclared"}
        operation = active.operation_contract
        detail = {**common, "state": "prepared", "contract_digest": policy.digest,
                  "policy_contract": policy_value, "input_schema": operation["input_schema"],
                  "output_schema": operation["output_schema"], "errors": operation["errors"]}
        if len(canonical_json_bytes(detail)) > 256 * 1024:
            return {**common, "state": "unavailable", "reason_code": "operation_contract_too_large"}
        return detail


def _node_facts(node: NodeInventoryRecord) -> str:
    # Re-observe actual current trust/readiness/capacity, not a heartbeat
    # timestamp or another node's inventory generation.
    return canonical_payload_digest({
        key: value for key, value in node.to_dict().items() if key not in {"observed_at", "revision"}
    })


def _locality(binding: ActiveApplicationBindingObservation, group: ServiceGroup) -> str:
    if binding.requirement is None:
        raise LogicalServiceRouteUnavailable("logical_requirement_policy_unavailable")
    policy = binding.requirement.to_dict()["policy_constraints"]
    if policy.get("privacy", "application-declared") != "application-declared":
        raise LogicalServiceRouteUnavailable("logical_privacy_policy_unsupported")
    # Explicit remote eligibility is an intersection, never an allow from
    # a physical registration, missing policy or owner inspection right.
    return ("remote_allowed" if policy.get("locality") == "remote_allowed"
            and group.route_policy.get("locality", "remote_allowed") == "remote_allowed" else "local")


def _current_group(runtime: DistributedRuntime, group_id: str,
                   link: LogicalServiceBinding, *, observed: ServiceGroup | None = None
                   ) -> tuple[ServiceGroup, ServiceDefinition]:
    group = observed if observed is not None else runtime.store.get_group(group_id)
    if group.group_id != group_id or group.logical_binding != link or group.authority_policy != "none":
        raise LogicalServiceRouteUnavailable("logical_group_binding_mismatch")
    if group.status in {"removed", "unavailable", "reconciling"}:
        raise LogicalServiceRouteUnavailable("logical_group_unavailable")
    definition = runtime.store.get_definition(group.definition_id, group.definition_version)
    if ((definition.definition_id, definition.version) != (group.definition_id, group.definition_version)
            or not link.matches_definition(definition)):
        raise LogicalServiceRouteUnavailable("logical_service_definition_mismatch")
    return group, definition


def _partition_owner(runtime: DistributedRuntime, group: ServiceGroup, partition_id: str) -> tuple[str, str, str]:
    """Observe the single current owner without granting a route or reading data."""
    try:
        dataset = runtime.store.get_dataset(group.linked_datasets[0])
        partition = runtime.store.get_partition(partition_id)
        if (dataset.consistency_profile != "external_authority"
                or dataset.contract != group.logical_binding.capability_ref
                or dataset.status not in {"ready", "degraded"}
                or partition.dataset_id != dataset.dataset_id or partition.status != "ready"
                or partition.desired_replicas != 1 or partition.authority_lease_id is None):
            raise LogicalServiceRouteUnavailable("logical_partition_unavailable")
        lease = runtime.store.get_lease(partition.authority_lease_id)
        if (lease.kind != "authority" or lease.scope_ref != f"partition:{partition_id}"
                or lease.epoch != partition.authority_epoch
                or lease.topology_generation != partition.topology_generation
                or lease.status != "active"
                or datetime.fromisoformat(lease.valid_until.replace("Z", "+00:00")) <= runtime.clock()):
            raise LogicalServiceRouteUnavailable("logical_partition_unavailable")
        observed = runtime.store.observe_replicas((partition_id,), limit_per_partition=100, require_addressed=True)
        if observed.partial or observed.unavailable or observed.cut is None:
            raise LogicalServiceRouteUnavailable("logical_partition_observation_incomplete")
        owners = [replica for replica in observed.records[partition_id]
                  if (replica.role == "authority" and replica.lifecycle == "ready"
                      and replica.authority_epoch == partition.authority_epoch
                      and replica.content_state in {"empty", "non_empty"}
                      and replica.source_ref)]
        if len(owners) != 1 or owners[0].instance_id != lease.owner_instance_id:
            raise LogicalServiceRouteUnavailable("logical_partition_unavailable")
        owner = owners[0]
        runtime.assert_authority(scope_ref=lease.scope_ref, instance_id=owner.instance_id, epoch=lease.epoch)
        if not ReplicaObservationIndex(runtime.store).cut_current(observed.cut):
            raise LogicalServiceRouteUnavailable("logical_partition_observation_changed")
    except (FileNotFoundError, StaleAuthorityEpochError) as exc:
        raise LogicalServiceRouteUnavailable("logical_partition_unavailable") from exc
    digest = canonical_payload_digest({
        "dataset": dataset.to_dict(), "partition": partition.to_dict(),
        # Renewal updates the validity window of the same fenced authority.
        # Each observation still checks expiry, owner, epoch and generation.
        "lease": {key: value for key, value in lease.to_dict().items() if key not in {"renew_by", "valid_until"}},
        "replica": owner.to_dict(),
    })
    return owner.instance_id, owner.node_id, digest


def _partition_group(runtime: DistributedRuntime, partition_id: str) -> ServiceGroup:
    """Resolve a group's address before independently validating the authority."""
    try:
        partition = runtime.store.get_partition(partition_id)
        if not partition.authority_lease_id:
            raise LogicalServiceRouteUnavailable("logical_partition_unavailable")
        lease = runtime.store.get_lease(partition.authority_lease_id)
        instance = runtime.store.get_instance(lease.owner_instance_id)
        return runtime.store.get_group(instance.group_id)
    except FileNotFoundError as exc:
        raise LogicalServiceRouteUnavailable("logical_partition_unavailable") from exc


def _observe_trial_partition_provider(runtime, binding, partition_id, group_id):
    """Resolve a connected resource's stateless executor for the exact Trial contract."""
    group = _partition_group(runtime, partition_id)
    declared = group.logical_binding
    if (group_id is not None and group.group_id != group_id or declared is None
            or group.route_policy.get("resource_profile") != "external_partition_read"
            or declared.capability_digest != binding.capability.digest
            or declared.binding_definition_digest != binding.definition.digest
            or declared.delivery_digest != binding.delivery.digest or declared.package_digest != binding.package.digest):
        raise LogicalServiceRouteUnavailable("logical_partition_scope_mismatch")
    provider = runtime.logical_binding_observer(
        application_ref=declared.application_ref, project_release_digest=declared.project_release_digest,
        capability_ref=declared.capability_ref, operation_id=binding.operation_id, requirement_ref=None,
    )
    if (logical_service_binding(provider) != declared or provider.operation_policy is None or binding.operation_policy is None
            or provider.operation_policy.digest != binding.operation_policy.digest):
        raise LogicalServiceRouteUnavailable("logical_partition_scope_mismatch")
    return group, provider


def _unique_desired_group(runtime: DistributedRuntime, link: LogicalServiceBinding):
    """Resolve semantic identity before inspecting eligibility or placement."""
    key = logical_group_binding_key(link)
    try:
        observation = runtime.store.observe_logical_groups((key,), limit_per_binding=2)
    except DistributedObservationUnavailable as exc:
        raise LogicalServiceRouteUnavailable("logical_group_selection_unavailable") from exc
    groups = observation.records.get(key, ())
    if observation.partial or observation.unavailable or observation.cut is None:
        raise LogicalServiceRouteUnavailable("logical_group_selection_unavailable")
    if len(groups) > 1:
        # A second desired group is ambiguity even if currently unavailable
        # or on a different node. Never choose by physical eligibility.
        raise LogicalServiceRouteUnavailable("logical_group_ambiguous")
    if len(groups) != 1:
        raise LogicalServiceRouteUnavailable("logical_group_unavailable")
    return groups[0], observation.cut


def _collect(
    runtime: DistributedRuntime, group: ServiceGroup, definition: ServiceDefinition,
    link: LogicalServiceBinding, locality: str, members: tuple[ServiceInstance, ...],
    *, partition_owner: tuple[str, str] | None = None, trial_partition_read: bool = False,
) -> tuple[tuple[LogicalRouteCandidate, ...], tuple[tuple[str, str], ...]]:
    """One complete addressed candidate observation, with current native inputs."""
    blocked: dict[str, str] = {}
    selected: list[tuple[ServiceInstance, TopologyLease, ComponentActivation]] = []
    for instance in members:
        if partition_owner is not None and (instance.instance_id, instance.node_id) != partition_owner:
            continue
        if locality == "local" and instance.node_id != runtime.local_node_id:
            blocked[instance.instance_id] = "logical_locality_denied"
            continue
        if (instance.group_id != group.group_id or instance.release_digest != link.project_release_digest
                or instance.component_ref != link.component_ref
                or instance.protocol_version != definition.protocol_version
                or instance.topology_generation != group.desired_generation):
            blocked[instance.instance_id] = "instance_binding_or_generation_changed"
            continue
        if instance.status != "ready" or not instance.readiness:
            blocked[instance.instance_id] = "instance_not_ready"
            continue
        try:
            lease = runtime._require_active_membership(instance)
            if (lease.lease_id != instance.lease_id or lease.scope_ref != f"service_group:{group.group_id}"
                    or lease.topology_generation != group.desired_generation):
                raise DistributedRuntimeError("instance_membership_scope_changed")
        except (FileNotFoundError, DistributedRuntimeError):
            blocked[instance.instance_id] = "instance_membership_not_active"
            continue
        try:
            activation = runtime.deployment_store.get_activation(instance.activation_id)
        except FileNotFoundError:
            blocked[instance.instance_id] = "component_activation_missing"
            continue
        if (activation.status != "active" or activation.node_id != instance.node_id
                or activation.component_ref != link.component_ref
                or activation.release_digest != link.project_release_digest
                or activation.package_digest != link.package_digest
                or activation.generation != instance.runtime_generation):
            blocked[instance.instance_id] = "component_activation_changed"
            continue
        selected.append((instance, lease, activation))
    if not selected:
        return (), tuple(sorted(blocked.items()))

    deployments = tuple(sorted({item[2].deployment_id for item in selected}))
    activation_cut = runtime.deployment_store.observe_activations(
        deployments, limit_per_deployment=1000, require_addressed=True)
    if activation_cut.partial or activation_cut.unavailable or activation_cut.cut is None:
        raise LogicalServiceRouteUnavailable("logical_activation_observation_incomplete")
    get_node = getattr(runtime.inventory, "get_node", None)
    if not callable(get_node):
        raise LogicalServiceRouteUnavailable("addressed_node_inventory_unavailable")
    desired_records = {identity: runtime.deployment_store.get_deployment(identity) for identity in deployments}
    node_records: dict[tuple[str, str], NodeInventoryRecord | None] = {}
    candidates: list[LogicalRouteCandidate] = []
    anti_affinity_values: list[str] = []
    for instance, lease, activation in selected:
        # The explicit id is not sufficient if a newer actual component
        # activation in the same deployment now owns that node/slot.
        actual = [item for item in activation_cut.records[activation.deployment_id]
                  if (item.component_ref, item.node_id) == (activation.component_ref, activation.node_id)]
        latest = [item for item in actual if item.generation == max(
            (value.generation for value in actual), default=0)]
        if latest != [activation]:
            blocked[instance.instance_id] = "current_component_activation_changed"
            continue
        desired = desired_records[activation.deployment_id]
        if (desired.project_ref != "project:" + link.application_ref.removeprefix("application:")
                or desired.release_digest != link.project_release_digest
                or desired.status not in {"active", "degraded"}
                or link.workspace_ref != f"workspace:{desired.subnet_id}"):
            blocked[instance.instance_id] = "deployment_scope_or_release_changed"
            continue
        placement = next((item for item in desired.placements if item.component_ref == link.component_ref), None)
        if (placement is None or placement.mode not in {"selected_nodes", "all_matching"}
                or placement.mode == "selected_nodes" and instance.node_id not in placement.selected_node_ids):
            blocked[instance.instance_id] = "deployment_placement_not_qualified"
            continue
        key = (desired.subnet_id, instance.node_id)
        if key not in node_records:
            try:
                node_records[key] = get_node(*key)
            except NodeInventoryObservationUnavailable:
                node_records[key] = None
        node = node_records[key]
        if node is None or (node.subnet_id, node.node_id) != key:
            blocked[instance.instance_id] = "current_node_unavailable"
            continue
        rejection = ProjectDeploymentPlanner.node_rejection(desired, placement, node, reserved={})
        if (rejection is not None or not set(definition.required_capabilities).issubset(node.capabilities)
                or node.protocols.get("distributed_runtime") != definition.protocol_version):
            blocked[instance.instance_id] = "node_trust_or_compatibility_changed"
            continue
        if group.linked_datasets and node.protocols.get(PARTITION_READ_PROTOCOL) != PARTITION_READ_PROTOCOL_VERSION:
            blocked[instance.instance_id] = "node_partition_read_protocol_unavailable"
            continue
        if (trial_partition_read and instance.node_id != runtime.local_node_id
                and node.protocols.get(TRIAL_PARTITION_READ_PROTOCOL) != TRIAL_PARTITION_READ_PROTOCOL_VERSION):
            blocked[instance.instance_id] = "node_trial_partition_read_protocol_unavailable"
            continue
        if datetime.fromisoformat(lease.valid_until.replace("Z", "+00:00")) <= runtime.clock():
            blocked[instance.instance_id] = "instance_membership_not_active"
            continue
        label = str(group.placement.get("anti_affinity_label") or "")
        if label and node.labels.get(label):
            anti_affinity_values.append(node.labels[label])
        candidates.append(LogicalRouteCandidate(
            instance.instance_id, instance.node_id, activation.activation_id, desired.deployment_id,
            instance.release_digest, activation.package_digest, instance.runtime_generation, instance.topology_generation,
            instance.revision, desired.revision, lease.lease_id, lease.valid_until, _node_facts(node),
            "local" if instance.node_id == runtime.local_node_id else "member",
        ))
    if (len(candidates) > group.desired_instances
            or any(count > int(group.placement.get("max_instances_per_node", 1))
                   for count in Counter(item.node_id for item in candidates).values())
            or len(anti_affinity_values) != len(set(anti_affinity_values))):
        raise LogicalServiceRouteUnavailable("logical_group_capacity_inconsistent")
    if not ActivationObservationIndex(runtime.deployment_store).cut_current(activation_cut.cut):
        raise LogicalServiceRouteUnavailable("logical_activation_observation_changed")
    return tuple(sorted(candidates, key=lambda item: (item.transport != "local", item.instance_id))), tuple(sorted(blocked.items()))


def observe_logical_service(
    runtime: DistributedRuntime, *, group_id: str | None = None, application_ref: str, project_release_digest: str,
    capability_ref: str, operation_id: str, principal: DistributedPrincipal, requirement_ref: str | None = None,
    include_executor_observation: bool = False,
    partition_id: str | None = None,
) -> LogicalServiceRouteObservation:
    """Operator/current owner observation; no Application or caller grant is minted."""
    principal.require("distributed.topology.inspect")
    if type(include_executor_observation) is not bool:
        raise LogicalServiceRouteUnavailable("invalid_logical_service_address")
    address = dict(group_id=group_id, application_ref=application_ref,
        project_release_digest=project_release_digest, capability_ref=capability_ref,
        operation_id=operation_id, requirement_ref=requirement_ref, partition_id=partition_id,
    )
    observed = _observe_logical_service_owner(runtime, **address)
    if not include_executor_observation:
        return observed
    from .executor_observation import (
        build_executor_observation_request, unavailable_executor, validate_executor_observation,
    )
    from .operations import TopologyExecutionError

    candidate = observed.selected
    if candidate is None:
        return replace(observed, executor_observation=unavailable_executor(None, "executor_route_unavailable"))
    if runtime.logical_executor_observer is None:
        return replace(observed, executor_observation=unavailable_executor(None, "executor_observer_not_configured"))
    try:
        request = build_executor_observation_request(observed.active_binding, candidate,
                                                     issuer_node_id=str(runtime.local_node_id or ""))
    except TopologyExecutionError as exc:
        return replace(observed, executor_observation=unavailable_executor(None, str(exc)))
    try:
        witness = runtime.logical_executor_observer(request)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        witness = unavailable_executor(request, "executor_member_link_unavailable")
    # Actual link/slot observation is not a retained route or entitlement.
    # Recheck the same semantic/desired selection, including unique-group
    # resolution when requested, before disclosing the receiver witness.
    current = _observe_logical_service_owner(runtime, **address)
    if (current.binding_digest != observed.binding_digest or current.group_id != observed.group_id
            or current.group_revision != observed.group_revision or current.topology_generation != observed.topology_generation
            or current.partition_digest != observed.partition_digest
            or current.selected != candidate):
        return replace(current, executor_observation=unavailable_executor(None, "executor_route_changed"))
    return replace(current, executor_observation=validate_executor_observation(request, witness))


def _observe_logical_service_owner(
    runtime: DistributedRuntime, *, group_id: str | None = None, application_ref: str, project_release_digest: str,
    capability_ref: str, operation_id: str, requirement_ref: str | None = None, partition_id: str | None = None,
    runtime_root_ref: str = "workspace",
) -> LogicalServiceRouteObservation:
    """Private owner port. Caller must establish its own access before disclosure/effect."""
    if (group_id is not None and (not isinstance(group_id, str) or not 1 <= len(group_id) <= 500)
            or not isinstance(application_ref, str) or not 1 <= len(application_ref) <= 300
            or not isinstance(capability_ref, str) or not 1 <= len(capability_ref) <= 300
            or not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 200
            or partition_id is not None and (not isinstance(partition_id, str) or not re.fullmatch(PARTITION_READ_ID_PATTERN, partition_id))
            or requirement_ref is not None and (not isinstance(requirement_ref, str) or len(requirement_ref) > 300)):
        raise LogicalServiceRouteUnavailable("invalid_logical_service_address")
    if not runtime.local_node_id or runtime.logical_binding_observer is None:
        raise LogicalServiceRouteUnavailable("logical_service_observer_not_configured")
    address = dict(application_ref=application_ref, project_release_digest=project_release_digest,
                   capability_ref=capability_ref, operation_id=operation_id, requirement_ref=requirement_ref)
    scoped_trial = runtime_root_ref.startswith("trial:")
    if scoped_trial:
        if partition_id is None:
            raise LogicalServiceRouteUnavailable("logical_partition_scope_mismatch")
        address["runtime_root_ref"] = runtime_root_ref
    try:
        binding = runtime.logical_binding_observer(**address)
        provider_binding = None
        if scoped_trial:
            selected_group, provider_binding = _observe_trial_partition_provider(runtime, binding, partition_id, group_id)
            group_id = selected_group.group_id
            link = selected_group.logical_binding
        else:
            selected_group = None
            link = logical_service_binding(binding)
        group_cut = None
        if group_id is None:
            if partition_id is None:
                selected_group, group_cut = _unique_desired_group(runtime, link)
            else:
                selected_group = _partition_group(runtime, partition_id)
            group_id = selected_group.group_id
        group, definition = _current_group(runtime, group_id, link, observed=selected_group)
        partitioned = group.route_policy.get("resource_profile") == "external_partition_read"
        if partitioned != (partition_id is not None):
            raise LogicalServiceRouteUnavailable("logical_partition_scope_mismatch")
        owner = _partition_owner(runtime, group, partition_id) if partition_id is not None else None
        owner_identity = owner[:2] if owner is not None else None
        consumer_locality = _locality(binding, group)
        locality = "local" if provider_binding is not None and _locality(provider_binding, group) == "local" else consumer_locality
        members = runtime.store.observe_instances((group_id,), limit_per_group=1000, require_addressed=True)
        if members.partial or members.unavailable or members.cut is None:
            raise LogicalServiceRouteUnavailable("logical_membership_observation_incomplete")
        candidates, blocked = _collect(runtime, group, definition, link, locality, members.records[group_id],
                                       partition_owner=owner_identity, trial_partition_read=scoped_trial)

        # Current independently owned Application/binding, group, complete
        # room of members and actual candidate lease/node/activation facts
        # are re-observed, not carried as an allow into a later attempt.
        current_binding = runtime.logical_binding_observer(**address)
        if scoped_trial:
            _, current_provider = _observe_trial_partition_provider(runtime, current_binding, partition_id, group_id)
            if current_provider.binding_digest != provider_binding.binding_digest:
                raise LogicalServiceRouteUnavailable("logical_partition_observation_changed")
        current_group, current_definition = _current_group(runtime, group_id, link)
        if (current_binding.binding_digest != binding.binding_digest
                or current_group != group or current_definition != definition
                or _locality(current_binding, current_group) != consumer_locality):
            raise LogicalServiceRouteUnavailable("logical_binding_or_group_changed")
        current_members = runtime.store.observe_instances((group_id,), limit_per_group=1000, require_addressed=True)
        if (current_members.cut != members.cut or current_members.records != members.records
                or current_members.partial or current_members.unavailable):
            raise LogicalServiceRouteUnavailable("logical_membership_observation_changed")
        final_candidates, final_blocked = _collect(runtime, group, definition, link, locality,
                                                   current_members.records[group_id], partition_owner=owner_identity,
                                                   trial_partition_read=scoped_trial)
        if ((final_candidates, final_blocked) != (candidates, blocked)
                or not ServiceInstanceObservationIndex(runtime.store).cut_current(members.cut)):
            raise LogicalServiceRouteUnavailable("logical_route_owner_changed")
        if group_cut is not None and not GroupBindingObservationIndex(runtime.store).cut_current(group_cut):
            raise LogicalServiceRouteUnavailable("logical_group_selection_changed")
        if partition_id is not None and owner != _partition_owner(runtime, group, partition_id):
            raise LogicalServiceRouteUnavailable("logical_partition_observation_changed")
        return LogicalServiceRouteObservation(
            link, binding.binding_digest, binding.requirement.requirement_ref, operation_id, group.group_id,
            group.desired_revision, group.desired_generation, locality, candidates, blocked, current_binding,
            partition_digest=owner[2] if owner is not None else None, partition_id=partition_id,
            executor_binding=provider_binding,
        )
    except LogicalServiceRouteUnavailable:
        raise
    except (CurrentCBSBindingUnavailable, DistributedObservationUnavailable, ActivationObservationUnavailable,
            NodeInventoryObservationUnavailable, DistributedStoreError, ProjectDeploymentStoreError,
            OSError, ValueError, KeyError) as exc:
        raise LogicalServiceRouteUnavailable("logical_service_authority_unavailable") from exc
