"""Actual native CBS and distributed owner fixtures; observation is not execution."""
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.capability_binding_state import ApplicationRequirement
from adaos.domain.distributed_runtime import (
    DistributedContractError, LogicalServiceBinding, ServiceDefinition, ServiceGroup, ServiceInstance,
)
from adaos.domain.project_deployment import ComponentActivation, ComponentPlacementPolicy, ProjectDeployment
from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionService
from adaos.services.applications.cbs_activation import NativeApplicationCBSActivationService
from adaos.services.distributed_runtime.authorization import DistributedAuthorizationError, DistributedPrincipal
from adaos.services.distributed_runtime.logical_service import LogicalServiceRouteUnavailable, logical_service_binding
from adaos.services.distributed_runtime.relation_observation import (
    DistributedObservationUnavailable, GroupBindingObservationIndex, ServiceInstanceObservationIndex,
    logical_group_binding_key,
)
from adaos.services.distributed_runtime.runtime import DistributedRuntime, DistributedRuntimeError
from adaos.services.distributed_runtime.store import DistributedRuntimeStore
from adaos.services.project_deployment.activation_observation import ActivationObservationIndex
from adaos.services.project_deployment.inventory import SnapshotNodeInventoryProvider
from adaos.services.project_deployment.store import ProjectDeploymentStore
from test_application_cbs_admission import FIXED_NOW, _compilation, _release
from test_distributed_runtime_service import Clock, _node, _principal


APP = "application:mail_client"
CAP = "capability:mail.messages.manage"
GROUP = "mail-service-home"


def no_scan(*_args, **_kwargs):
    pytest.fail("logical observation must not scan unrelated inventory/history")


def _locality_compilation(locality):
    result = _compilation()
    result["application_ref"] = APP
    requirements = []
    for raw in result["requirements"]:
        value = dict(raw)
        value.pop("schema")
        value.pop("requirement_digest")
        if value["capability_ref"] == CAP:
            value["policy_constraints"] = {**value["policy_constraints"], "locality": locality}
        requirements.append(ApplicationRequirement.create(**value).to_dict())
    result["requirements"] = requirements
    result["semantic_revision_digest"] = canonical_payload_digest(requirements)
    result["compilation_digest"] = canonical_payload_digest(
        {key: value for key, value in result.items() if key != "compilation_digest"})
    return result


def fixture(tmp_path, *, locality="remote_allowed", prepare=True, group_locality=None):
    plan, packages = _release(tmp_path)
    state = tmp_path / "state"
    admission = NativeApplicationCBSAdmissionService(state, now=lambda: FIXED_NOW).admit(
        application_ref=APP, compilation=_locality_compilation(locality), release_plan=plan,
        package_store=packages, workspace_ref="workspace:home")
    owner = NativeApplicationCBSActivationService(state, tmp_path / "workspace", packages, now=lambda: FIXED_NOW)
    owner.activate(admission=admission, release_plan=plan, application_id="mail_client",
                   idempotency_key="logical-fixture", actor_ref="user:owner")
    address = dict(application_ref=APP, project_release_digest=plan.release.release_digest,
                   capability_ref=CAP, operation_id="list_messages")
    active = owner.observe_current_binding(**address)
    link = logical_service_binding(active)
    deployments = ProjectDeploymentStore(state_dir=state)
    desired = ProjectDeployment(
        deployment_id="mail-deployment-home", project_ref="project:mail_client", release_digest=plan.release.release_digest,
        subnet_id="home", revision=1, placements=(ComponentPlacementPolicy(
            component_ref=active.package.key, mode="selected_nodes", selected_node_ids=("node-a", "node-b")),),
        status="active", created_at=FIXED_NOW.isoformat(), updated_at=FIXED_NOW.isoformat())
    deployments.save_deployment(desired, expected_revision=0, actor_ref="user:owner", reason="fixture")
    for node_id in ("node-a", "node-b"):
        deployments.put_activation(ComponentActivation(
            activation_id=f"mail-activation-{node_id}", deployment_id=desired.deployment_id,
            component_ref=active.package.key, node_id=node_id, release_digest=plan.release.release_digest,
            package_digest=active.package.digest, generation=1, status="active",
            created_at=FIXED_NOW.isoformat(), updated_at=FIXED_NOW.isoformat()))
    local = _node("node-a")
    remote = {
        "node_id": "node-b", "connected": True,
        "node_snapshot": {"node_id": "node-b", "subnet_id": "home", "ready": True,
            "captured_at": FIXED_NOW.timestamp(),
            "deployment": {"architecture": local.architecture, "runtime_version": local.runtime_version,
                           "capabilities": list(local.capabilities), "protocols": dict(local.protocols),
                           "capacity": dict(local.capacity), "labels": {"failure_domain": "node-b"}}},
    }
    inventory = SnapshotNodeInventoryProvider(lambda: {"members": [remote]},
        local_records=lambda: (local,), local_node_id="node-a",
        member_provider=lambda node_id: remote if node_id == "node-b" else None)
    clock = Clock()
    runtime = DistributedRuntime(
        store=DistributedRuntimeStore(state_dir=state), deployment_store=deployments,
        releases=SimpleNamespace(get_release=lambda project, digest: plan), inventory=inventory, clock=clock,
        local_node_id="node-a", logical_binding_observer=owner.observe_current_binding)
    definition = runtime.define_service(ServiceDefinition(
        definition_id="mail-service", version="1", release_digest=plan.release.release_digest,
        compatible_components=(active.package.key,), provided_contracts=(CAP,),
        topology_mode="multi_instance", protocol_version="1", required_capabilities=("project.activate",)),
        principal=_principal())
    policy = {"logical_binding": link.to_dict()}
    if group_locality is not None:
        policy["locality"] = group_locality
    group = runtime.define_group(ServiceGroup(
        group_id=GROUP, definition_id=definition.definition_id, definition_version=definition.version,
        desired_generation=1, desired_instances=2, authority_policy="none",
        placement={"max_instances_per_node": 1, "anti_affinity_label": "failure_domain"},
        linked_datasets=(), route_policy=policy, desired_revision=1),
        expected_revision=0, principal=_principal())
    for node_id in ("node-a", "node-b"):
        runtime.register_instance(ServiceInstance(
            instance_id=f"mail-instance-{node_id}", group_id=GROUP, node_id=node_id,
            activation_id=f"mail-activation-{node_id}", release_digest=plan.release.release_digest,
            component_ref=active.package.key, runtime_generation=1, protocol_version="1",
            topology_generation=1, lease_id="registration", status="ready", readiness=True,
            health={}, pressure={}, capabilities=(), endpoints=(), observed_at=FIXED_NOW.isoformat()),
            expected_revision=0, principal=_principal())
    if prepare:
        ServiceInstanceObservationIndex(runtime.store).rebuild()
        ActivationObservationIndex(deployments).rebuild()
        GroupBindingObservationIndex(runtime.store).rebuild()
    return SimpleNamespace(runtime=runtime, owner=owner, active=active, link=link, address=address,
                           plan=plan, group=group, clock=clock, remote=remote, local=local,
                           packages=packages, admission=admission)


def observe(value, **options):
    return value.runtime.observe_logical_service(
        **({"group_id": GROUP, "principal": _principal(), **value.address} | options))


def test_current_logical_route_survives_replica_placement_without_invocation(tmp_path, monkeypatch):
    f = fixture(tmp_path)
    runtime = f.runtime
    monkeypatch.setattr(runtime.inventory, "snapshot_provider", no_scan)
    monkeypatch.setattr(runtime.store, "iter_authoritative_instances", no_scan)
    monkeypatch.setattr(runtime.store, "iter_authoritative_groups", no_scan)
    monkeypatch.setattr(runtime.deployment_store, "iter_authoritative_activations", no_scan)
    monkeypatch.setattr(NativeApplicationCBSAdmissionService, "find_by_project_release", no_scan)
    runtime.service_invoker = SimpleNamespace(invoke=no_scan)
    audit = (runtime.store.root / "audit.jsonl").read_bytes()
    first = observe(f)
    assert first.binding == f.link and first.binding_digest == f.active.binding_digest
    assert [x.transport for x in first.candidates] == ["local", "member"]
    assert first.selected.node_id == "node-a"
    assert {x.package_digest for x in first.candidates} == {f.active.package.digest}
    assert first.to_dict()["execution_authority"] is False
    assert observe(f, group_id=None).to_dict() == first.to_dict()
    assert runtime.store.list_routes()[0] == ()
    assert (runtime.store.root / "audit.jsonl").read_bytes() == audit

    # A real native drain makes the other physical instance eligible under
    # the same logical binding. Nothing implicitly invokes that member.
    current = runtime.store.get_instance("mail-instance-node-a")
    runtime.drain_instance(current.instance_id, expected_revision=current.revision, principal=_principal())
    next_route = observe(f)
    assert next_route.binding_digest == first.binding_digest
    assert observe(f, group_id=None).to_dict() == next_route.to_dict()
    assert next_route.selected.node_id == "node-b" and next_route.selected.transport == "member"
    assert next_route.blocked == (("mail-instance-node-a", "instance_not_ready"),)
    assert runtime.store.list_routes()[0] == ()
    # Current trust loss cannot be covered by the previously observed route.
    f.remote["connected"] = False
    unavailable = observe(f)
    assert unavailable.selected is None and unavailable.to_dict()["state"] == "unavailable"
    assert ("mail-instance-node-b", "node_trust_or_compatibility_changed") in unavailable.blocked


@pytest.mark.parametrize("locality,group_locality", [("local", None), ("remote_allowed", "local")])
def test_logical_group_cannot_broaden_requirement_locality(tmp_path, locality, group_locality):
    f = fixture(tmp_path, locality=locality, group_locality=group_locality)
    result = observe(f)
    assert result.locality == "local" and result.selected.node_id == "node-a"
    assert result.blocked == (("mail-instance-node-b", "logical_locality_denied"),)
    current = f.runtime.store.get_instance("mail-instance-node-a")
    f.runtime.drain_instance(current.instance_id, expected_revision=current.revision, principal=_principal())
    assert observe(f).selected is None


def test_logical_route_rejects_newer_activation_and_expired_membership(tmp_path):
    f = fixture(tmp_path)
    runtime = f.runtime
    previous = runtime.deployment_store.get_activation("mail-activation-node-b")
    updated = runtime.deployment_store.put_activation(replace(previous, activation_id="new-activation-node-b",
                                                               generation=2))
    before = observe(f)
    assert [c.node_id for c in before.candidates] == ["node-a"]
    assert ("mail-instance-node-b", "current_component_activation_changed") in before.blocked
    old_instance = runtime.store.get_instance("mail-instance-node-b")
    runtime.register_instance(replace(old_instance, activation_id=updated.activation_id, runtime_generation=2),
        expected_revision=old_instance.revision, principal=_principal())
    current = observe(f)
    assert [c.runtime_generation for c in current.candidates] == [1, 2]
    assert current.binding_digest == before.binding_digest
    f.clock.advance(100)
    expired = observe(f)
    assert expired.selected is None
    assert {reason for _, reason in expired.blocked} == {"instance_membership_not_active"}


def test_logical_route_requires_current_prepared_relations_and_inspection(tmp_path, monkeypatch):
    f = fixture(tmp_path, prepare=False)
    with monkeypatch.context() as guard:
        guard.setattr(f.runtime.store, "iter_authoritative_instances", no_scan)
        with pytest.raises(LogicalServiceRouteUnavailable, match="logical_service_authority_unavailable"):
            observe(f)
    ServiceInstanceObservationIndex(f.runtime.store).rebuild()
    with monkeypatch.context() as guard:
        guard.setattr(f.runtime.deployment_store, "iter_authoritative_activations", no_scan)
        with pytest.raises(LogicalServiceRouteUnavailable, match="logical_service_authority_unavailable"):
            observe(f)
    ActivationObservationIndex(f.runtime.deployment_store).rebuild()
    with monkeypatch.context() as guard:
        guard.setattr(f.runtime.store, "iter_authoritative_groups", no_scan)
        assert observe(f).selected is not None
        with pytest.raises(LogicalServiceRouteUnavailable, match="logical_group_selection_unavailable"):
            observe(f, group_id=None)
    assert GroupBindingObservationIndex(f.runtime.store).rebuild()["group_refs"] == 1
    assert observe(f, group_id=None).selected is not None
    monkeypatch.setattr(f.runtime, "logical_binding_observer", no_scan)
    denied = DistributedPrincipal.create(actor_ref="skill:unrelated", permissions=())
    with pytest.raises(DistributedAuthorizationError, match="distributed.topology.inspect"):
        observe(f, principal=denied)


def test_native_group_binding_scope_move_fences_both_sides_and_preserves_other_cut(tmp_path, monkeypatch):
    from adaos.services.distributed_runtime import store as store_module
    f = fixture(tmp_path)
    store = f.runtime.store
    index = GroupBindingObservationIndex(store)
    before = logical_group_binding_key(f.link)
    changed = replace(f.link, binding_instance_revision_digest="sha256:" + "1" * 64)
    after = logical_group_binding_key(changed)
    unrelated = "sha256:" + "2" * 64
    initial = store.observe_logical_groups((before,))
    absent = store.observe_logical_groups((after,))
    other_cut = store.observe_logical_groups((unrelated,)).cut
    assert initial.records[before] == (f.group,) and absent.records[after] == ()
    assert initial.cut and absent.cut and other_cut
    assert index.cut_current(initial.cut) and index.cut_current(absent.cut)
    monkeypatch.setattr(store, "iter_authoritative_groups", no_scan)
    original_write = store_module.atomic_write_json
    entered = []

    def observe_during_native_write(path, payload):
        if path == store._path("groups", GROUP):
            entered.append(True)
            for scope in (before, after):
                with pytest.raises(DistributedObservationUnavailable, match="pending"):
                    store.observe_logical_groups((scope,))
            assert not index.cut_current(initial.cut) and not index.cut_current(absent.cut)
            assert index.cut_current(other_cut)
            original_write(path, payload)
            assert not index.cut_current(other_cut)  # the actual source update is still pending
            for scope in (before, after):
                with pytest.raises(DistributedObservationUnavailable, match="pending"):
                    store.observe_logical_groups((scope,))
        else:
            original_write(path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "atomic_write_json", observe_during_native_write)
        current = f.runtime.define_group(replace(f.group, desired_revision=2, desired_generation=2,
            route_policy={"logical_binding": changed.to_dict()}), expected_revision=1, principal=_principal())
    assert entered == [True]
    observed = store.observe_logical_groups((before, after))
    assert observed.records == {before: (), after: (current,)} and observed.cut
    assert index.cut_current(other_cut)
    assert not index.cut_current(initial.cut) and not index.cut_current(absent.cut)
    # Removing a desired logical group makes its former exact relation empty;
    # it is not selected just because the retained record still has a binding.
    f.runtime.define_group(replace(current, desired_revision=3, status="removed"),
                           expected_revision=2, principal=_principal())
    assert store.observe_logical_groups((after,)).records[after] == ()


def test_native_group_binding_move_retains_interrupted_repair_obligation(tmp_path, monkeypatch):
    f = fixture(tmp_path)
    store = f.runtime.store
    index = GroupBindingObservationIndex(store)
    before = logical_group_binding_key(f.link)
    changed = replace(f.link, binding_instance_revision_digest="sha256:" + "3" * 64)
    after = logical_group_binding_key(changed)
    with monkeypatch.context() as patch:
        patch.setattr(GroupBindingObservationIndex, "finish", lambda *_a, **_kw: None)
        updated = f.runtime.define_group(replace(f.group, desired_revision=2, desired_generation=2,
            route_policy={"logical_binding": changed.to_dict()}), expected_revision=1, principal=_principal())
    assert store.get_group(GROUP) == updated
    assert index.diagnostics()["pending"] is True
    for scope in (before, after):
        with pytest.raises(DistributedObservationUnavailable, match="pending"):
            store.observe_logical_groups((scope,))
    assert index.rebuild()["group_refs"] == 1
    assert store.observe_logical_groups((before, after)).records == {before: (), after: (updated,)}


def test_logical_route_refuses_same_package_different_binding_and_generation(tmp_path):
    f = fixture(tmp_path)
    runtime = f.runtime
    # Same package/definition/capability does not identify the selected
    # logical copy. Only the exact declared binding/Workspace can join.
    other = replace(f.link, binding_instance_revision_digest="sha256:" + "a"*64)
    alternate = replace(f.group, group_id="independent-copy", route_policy={"logical_binding": other.to_dict()})
    runtime.define_group(alternate, expected_revision=0, principal=_principal())
    assert observe(f, group_id=None).group_id == GROUP
    with pytest.raises(LogicalServiceRouteUnavailable, match="logical_group_binding_mismatch"):
        observe(f, group_id=alternate.group_id)
    with pytest.raises(DistributedRuntimeError, match="logical_service_binding_change_requires_new_generation"):
        runtime.define_group(replace(f.group, desired_revision=2,
            route_policy={"logical_binding": f.link.to_dict(), "locality": "local"}),
            expected_revision=1, principal=_principal())
    changed = runtime.define_group(replace(f.group, desired_revision=2, desired_generation=2,
        route_policy={"logical_binding": f.link.to_dict(), "locality": "local"}),
        expected_revision=1, principal=_principal())
    assert changed.desired_generation == 2 and observe(f).selected is None


def test_two_actual_application_bindings_share_code_not_logical_group(tmp_path):
    from adaos.services.artifact_pipeline import PackageCatalog, build_project_release
    from test_application_cbs_admission import _scenario_named, _source

    f = fixture(tmp_path)
    runtime = f.runtime
    scenario = _scenario_named(tmp_path / "second-source", "mail_reader")
    f.packages.put(scenario.archive_bytes, expected_digest=scenario.ref.digest)
    release = build_project_release(project_id="mail_reader", version="1.0.0",
        source_ref=_source("projects/mail_reader/"), components=(scenario.ref, f.active.package),
        catalog=PackageCatalog(), permissions=("providers.google.gmail",),
        validation_evidence=({"validator": "pytest", "status": "passed"},))
    ref = "application:mail_reader"
    compilation = _locality_compilation("remote_allowed")
    compilation["application_ref"] = ref
    requirements = []
    for raw in compilation["requirements"]:
        value = {key: item for key, item in raw.items() if key not in {"schema", "requirement_digest"}}
        value["requirement_ref"] = value["requirement_ref"].replace("mail_client", "mail_reader")
        requirements.append(ApplicationRequirement.create(**value).to_dict())
    compilation["requirements"] = requirements
    compilation["semantic_revision_digest"] = canonical_payload_digest(requirements)
    compilation["compilation_digest"] = canonical_payload_digest(
        {key: value for key, value in compilation.items() if key != "compilation_digest"})
    admission = NativeApplicationCBSAdmissionService(runtime.store.state_dir, now=lambda: FIXED_NOW).admit(
        application_ref=ref, compilation=compilation, release_plan=release, package_store=f.packages,
        workspace_ref="workspace:home")
    f.owner.activate(admission=admission, release_plan=release, application_id="mail_reader",
                     idempotency_key="second-logical-binding", actor_ref="user:owner")
    address = {**f.address, "application_ref": ref, "project_release_digest": release.release.release_digest}
    active = f.owner.observe_current_binding(**address)
    assert active.package.digest == f.active.package.digest
    assert active.instance.stable_ref != f.active.instance.stable_ref
    link = logical_service_binding(active)
    desired = ProjectDeployment(
        deployment_id="reader-deployment", project_ref="project:mail_reader", release_digest=release.release.release_digest,
        subnet_id="home", revision=1, placements=(ComponentPlacementPolicy(
            component_ref=active.package.key, mode="selected_nodes", selected_node_ids=("node-b",)),),
        status="active", created_at=FIXED_NOW.isoformat(), updated_at=FIXED_NOW.isoformat())
    runtime.deployment_store.save_deployment(desired, expected_revision=0, actor_ref="user:owner", reason="fixture")
    activation = runtime.deployment_store.put_activation(ComponentActivation(
        activation_id="reader-activation", deployment_id=desired.deployment_id,
        component_ref=active.package.key, node_id="node-b", release_digest=release.release.release_digest,
        package_digest=active.package.digest, generation=1, status="active",
        created_at=FIXED_NOW.isoformat(), updated_at=FIXED_NOW.isoformat()))
    runtime.releases = SimpleNamespace(get_release=lambda project, digest: release if project == "mail_reader" else f.plan)
    definition = runtime.define_service(ServiceDefinition(
        definition_id="reader-service", version="1", release_digest=release.release.release_digest,
        compatible_components=(active.package.key,), provided_contracts=(CAP,),
        topology_mode="multi_instance", protocol_version="1"), principal=_principal())
    group = runtime.define_group(ServiceGroup(
        group_id="reader-group", definition_id=definition.definition_id, definition_version=definition.version,
        desired_generation=1, desired_instances=1, authority_policy="none",
        placement={}, linked_datasets=(), route_policy={"logical_binding": link.to_dict()}, desired_revision=1),
        expected_revision=0, principal=_principal())
    runtime.register_instance(ServiceInstance(
        instance_id="reader-instance", group_id=group.group_id, node_id="node-b", activation_id=activation.activation_id,
        release_digest=release.release.release_digest, component_ref=active.package.key,
        runtime_generation=1, protocol_version="1", topology_generation=1, lease_id="registration",
        status="ready", readiness=True, health={}, pressure={}, capabilities=(), endpoints=(),
        observed_at=FIXED_NOW.isoformat()), expected_revision=0, principal=_principal())
    first = observe(f)
    second = runtime.observe_logical_service(group_id=group.group_id, principal=_principal(), **address)
    assert observe(f, group_id=None).to_dict() == first.to_dict()
    assert runtime.observe_logical_service(principal=_principal(), **address).to_dict() == second.to_dict()
    assert first.binding_digest == f.active.binding_digest
    assert second.binding_digest != first.binding_digest
    assert second.selected.instance_id == "reader-instance"
    assert {item.instance_id for item in first.candidates} == {"mail-instance-node-a", "mail-instance-node-b"}
    with pytest.raises(LogicalServiceRouteUnavailable, match="logical_group_binding_mismatch"):
        observe(f, group_id=group.group_id)
    with pytest.raises(LogicalServiceRouteUnavailable, match="logical_group_binding_mismatch"):
        runtime.observe_logical_service(group_id=GROUP, principal=_principal(), **address)


def test_logical_route_observes_current_owner_change_without_replaying_effect(tmp_path, monkeypatch):
    f = fixture(tmp_path)
    runtime = f.runtime
    original = runtime.inventory.member_provider
    changed = False
    def member(node_id):
        nonlocal changed
        if not changed:
            changed = True
            current = runtime.store.get_instance("mail-instance-node-a")
            runtime.drain_instance(current.instance_id, expected_revision=current.revision, principal=_principal())
        return original(node_id)
    monkeypatch.setattr(runtime.inventory, "member_provider", member)
    with pytest.raises(LogicalServiceRouteUnavailable, match="logical_membership_observation_changed"):
        observe(f)
    current = observe(f)
    assert current.selected.node_id == "node-b"
    assert runtime.store.list_routes()[0] == ()


def test_unique_group_selection_rechecks_its_owner_cut_after_candidate_resolution(tmp_path, monkeypatch):
    f = fixture(tmp_path)
    runtime = f.runtime
    original = runtime.inventory.member_provider
    duplicate = []
    def member(node_id):
        if not duplicate:
            duplicate.append(runtime.define_group(replace(f.group, group_id="second-desired-group",
                status="unavailable"), expected_revision=0, principal=_principal()))
        return original(node_id)
    monkeypatch.setattr(runtime.inventory, "member_provider", member)
    with pytest.raises(LogicalServiceRouteUnavailable, match="logical_group_selection_changed"):
        observe(f, group_id=None)
    with pytest.raises(LogicalServiceRouteUnavailable, match="logical_group_ambiguous"):
        observe(f, group_id=None)
    assert observe(f).selected is not None  # explicit identity is unchanged
    assert runtime.store.list_routes()[0] == ()


def test_logical_binding_group_abi_is_strict_and_not_a_stateful_route(tmp_path):
    f = fixture(tmp_path)
    schema_path = Path(__file__).resolve().parents[1] / "src/adaos/abi/distributed.service-group.v1.schema.json"
    validator = Draft202012Validator(json.loads(schema_path.read_text("utf8")))
    assert validator.is_valid(f.group.to_dict())
    assert ServiceGroup.from_mapping(f.group.to_dict()).logical_binding == f.link
    assert LogicalServiceBinding.from_mapping(f.link.to_dict()) == f.link
    with pytest.raises(DistributedContractError):
        LogicalServiceBinding.from_mapping({**f.link.to_dict(), "node_id": "node-a"})
    with pytest.raises(DistributedContractError):
        replace(f.group, linked_datasets=("unrelated-state",))
    with pytest.raises(DistributedContractError):
        replace(f.group, authority_policy="singleton_fenced")
    assert not validator.is_valid(f.group.to_dict() | {"linked_datasets": ["unrelated-state"]})
    assert not validator.is_valid(f.group.to_dict() | {"authority_policy": "singleton_fenced"})


def test_sdk_discovery_exposes_same_current_operator_observation_without_delegation(tmp_path, monkeypatch):
    from adaos.sdk import distributed as sdk
    from adaos.domain.personalization_access import SubjectRef, ScopeRef
    from adaos.services.policy.caller import verified_caller
    from adaos.sdk.core.exporter import _public_facade_symbols

    f = fixture(tmp_path)
    skill = tmp_path / "operator-skill"
    skill.mkdir()
    (skill / "skill.yaml").write_text("name: operator\ncapabilities: [distributed.topology.inspect]\n", "utf8")
    ctx = SimpleNamespace(skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="operator", path=skill)),
                          paths=SimpleNamespace(state_dir=lambda: f.runtime.store.state_dir))
    monkeypatch.setattr(sdk, "require_ctx", lambda *_: ctx)
    monkeypatch.setattr(sdk, "get_distributed_runtime", lambda: f.runtime)
    result = sdk.observe_logical_service(GROUP, **f.address)
    assert result == observe(f).to_dict()
    assert sdk.observe_logical_service(**f.address) == result
    with verified_caller(SubjectRef("user", "delegate"), ScopeRef("skill", "operator")):
        with pytest.raises(PermissionError, match="logical_service_observation_operator_only"):
            sdk.observe_logical_service(GROUP, **f.address)
        with pytest.raises(PermissionError, match="logical_service_observation_operator_only"):
            sdk.observe_logical_service(**f.address)
    (skill / "skill.yaml").write_text("name: operator\ncapabilities: []\n", "utf8")
    with pytest.raises(PermissionError, match="distributed.topology.inspect"):
        sdk.observe_logical_service(GROUP, **f.address)
    symbol = next(item for item in _public_facade_symbols("compact")
                  if item["name"] == "adaos.sdk.distributed.observe_logical_service")
    assert symbol["meta"]["runtime_support"]["remote_invocation"] is False
    assert symbol["meta"]["runtime_support"]["application_delegation"] == "unsupported"
    assert symbol["meta"]["runtime_support"]["group_selection"] == "explicit_group_or_unique_current_binding"
    validator = Draft202012Validator(symbol["output_schema"])
    assert validator.is_valid(result)
    assert not validator.is_valid(result | {"execution_authority": True})
    assert Draft202012Validator(symbol["input_schema"]).is_valid({"group_id": GROUP, **f.address})
    assert Draft202012Validator(symbol["input_schema"]).is_valid(f.address)
