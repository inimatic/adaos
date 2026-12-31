"""Joined local logical address -> actual native CBS -> IIA -> real handler.

The topology has two independently registered eligible placements. The file
provider test uses a receiver with its own installed slot and folder across an
in-process MemberLink transport.
"""
import base64
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
import json
from pathlib import Path
import time

import pytest
from jsonschema import Draft202012Validator

from adaos.apps.api import tool_bridge
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.capability_binding_state import ApplicationRequirement
from adaos.domain.distributed_runtime import (
    PARTITION_READ_PROTOCOL, PARTITION_READ_PROTOCOL_VERSION,
    TRIAL_PARTITION_READ_PROTOCOL, TRIAL_PARTITION_READ_PROTOCOL_VERSION,
    Dataset, Partition, Replica, ServiceDefinition, ServiceGroup, ServiceInstance,
)
from adaos.domain.invocation import ComponentBinding, InvocationEnvelope
from adaos.domain.personalization_access import SubjectRef
from adaos.domain.project_deployment import ComponentActivation, ComponentPlacementPolicy, ProjectDeployment
from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionService
from adaos.services.applications.cbs_activation import CurrentCBSBindingUnavailable, NativeApplicationCBSActivationService
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
from adaos.services.artifact_pipeline.releases import ReleasePlan
from adaos.services.desktop_access import DesktopPrincipal
from adaos.services.distributed_runtime import runtime as runtime_module
from adaos.services.distributed_runtime.logical_service import logical_service_binding
from adaos.services.distributed_runtime.relation_observation import (
    GroupBindingObservationIndex, ReplicaObservationIndex, ServiceInstanceObservationIndex,
)
from adaos.services.distributed_runtime.runtime import DistributedRuntime
from adaos.services.distributed_runtime.store import DistributedRuntimeStore
from adaos.services.invocation_journal import InvocationJournal
from adaos.services.policy.invocation import current_envelope
from adaos.services.project_deployment.activation_observation import ActivationObservationIndex
from adaos.services.project_deployment.inventory import SnapshotNodeInventoryProvider
from adaos.services.project_deployment.store import ProjectDeploymentStore
from adaos.services.storage.file_mounts import FILES_CAPABILITY, connect_local_mount
from test_desktop_access_ingress import authority as desktop_authority, credential
from test_distributed_runtime_service import Clock, _node, _principal
from test_exact_invocation_ingress import executor, owner_headers, call
from test_invocation_context import build_invocation_world, isolated_projection, issue_modal, principal


CAP = "capability:fixture.worker.operations"
REQ = "requirement:fixture.worker.operations"
GROUP = "fixture-worker-service"
LOCAL = "fixture-worker-local"
ABI = Path(__file__).resolve().parents[1] / "src/adaos/abi"


@pytest.fixture
def world(tmp_path, request):
    mode = getattr(request, "param", False)
    file_mount_tools = mode in {"file_mount", "file_mount_consent", "file_mount_optional"}
    value = build_invocation_world(tmp_path, logical_operations=True,
                                   invalid_logical_output=mode is True, partition_reads=mode == "partition",
                                   file_mount_tools=file_mount_tools, roleless=mode == "file_mount_consent",
                                   optional_mount_read=mode == "file_mount_optional")
    value.partition_reads = mode == "partition" or file_mount_tools
    value.file_mount_tools = file_mount_tools
    return value


@pytest.fixture
def logical_executor(executor, monkeypatch, request, tmp_path):
    profile = getattr(request, "param", "home")
    subnet_id, shared = profile if isinstance(profile, tuple) else (profile, False)
    state = executor.world.state
    logical_release = executor.world.release
    plan = ReleasePlan(logical_release.project_release, logical_release.project_release.components, (), {})
    executor.issue_logical_ref = lambda: issue_modal(executor.world).ref
    if shared:
        logical_release, plan = prepare_shared_consumer(executor, tmp_path)
    project = plan.release
    capability = FILES_CAPABILITY if executor.world.file_mount_tools else CAP
    executor.ctx.config.subnet_id_value = subnet_id
    target = {"profile_ref": "profile:local/default", "allowed_modes": ["production"]}
    requirement = ApplicationRequirement.create(
        requirement_ref=REQ, capability_ref=capability, contract_range="^1.0.0",
        environment_target=target,
        policy_constraints={"locality": "remote_allowed", "privacy": "application-declared", "required_authorities": []},
        evidence_threshold={"required_claim_kinds": ["capability_conformance"], "allow_stale": False},
    ).to_dict()
    compilation = {
        "application_ref": "application:" + logical_release.application_id,
        "semantic_revision_digest": canonical_payload_digest([requirement]),
        "requirements": [requirement], "environment_target": target,
    }
    compilation["compilation_digest"] = canonical_payload_digest(compilation)
    packages = ContentAddressedPackageStore(state / "artifact_pipeline/packages")
    clock = Clock()
    clock.value = datetime.now(timezone.utc)
    admission_service = NativeApplicationCBSAdmissionService(state, now=clock)
    admission = admission_service.admit(
        application_ref=compilation["application_ref"], compilation=compilation,
        release_plan=plan, package_store=packages, workspace_ref=f"workspace:{subnet_id}",
    )
    owner = NativeApplicationCBSActivationService(state, executor.ctx.paths.workspace_dir(), packages, now=clock)
    activation = owner.activate(
        admission=admission, release_plan=plan, application_id=logical_release.application_id,
        idempotency_key="fixture-logical-activation", actor_ref="user:owner",
    )
    active = owner.observe_current_binding(
        application_ref=compilation["application_ref"], project_release_digest=project.release_digest,
        capability_ref=capability, operation_id="directory.list" if executor.world.file_mount_tools else "value.read",
    )
    assert active.operation_entry_point == ("worker.mount_list" if executor.world.file_mount_tools else "worker.read")
    assert activation.activation.status == "completed"
    link = logical_service_binding(active)
    deployments = ProjectDeploymentStore(state_dir=state)
    desired = ProjectDeployment(
        deployment_id="fixture-worker-deployment", project_ref="project:" + project.project_id,
        release_digest=project.release_digest, subnet_id=subnet_id, revision=1,
        placements=(ComponentPlacementPolicy(component_ref=active.package.key, mode="selected_nodes",
            selected_node_ids=("local", "member")),), status="active",
        created_at=clock().isoformat(), updated_at=clock().isoformat(),
    )
    deployments.save_deployment(desired, expected_revision=0, actor_ref="user:owner", reason="fixture")
    for node_id in ("local", "member"):
        deployments.put_activation(ComponentActivation(
            activation_id=f"fixture-worker-activation-{node_id}", deployment_id=desired.deployment_id,
            component_ref=active.package.key, node_id=node_id, release_digest=project.release_digest,
            package_digest=active.package.digest, generation=1, status="active",
            created_at=clock().isoformat(), updated_at=clock().isoformat(),
        ))
    local = replace(_node("local"), subnet_id=subnet_id, observed_at=clock().isoformat())
    if executor.world.partition_reads:
        local = replace(local, protocols={**local.protocols, PARTITION_READ_PROTOCOL: PARTITION_READ_PROTOCOL_VERSION,
                                         TRIAL_PARTITION_READ_PROTOCOL: TRIAL_PARTITION_READ_PROTOCOL_VERSION})
    remote = {"node_id": "member", "connected": True,
        "node_snapshot": {"node_id": "member", "subnet_id": subnet_id, "ready": True,
            "captured_at": clock().timestamp(),
            "deployment": {"architecture": local.architecture, "runtime_version": local.runtime_version,
                "capabilities": list(local.capabilities), "protocols": dict(local.protocols),
                "capacity": dict(local.capacity), "labels": {"failure_domain": "member"}}}}
    inventory = SnapshotNodeInventoryProvider(lambda: {"members": [remote]},
        local_records=lambda: (local,), local_node_id="local",
        member_provider=lambda node_id: remote if node_id == "member" else None)
    runtime = DistributedRuntime(store=DistributedRuntimeStore(state_dir=state), deployment_store=deployments,
        releases=SimpleNamespace(get_release=lambda project_id, digest: plan),
        inventory=inventory, clock=clock, local_node_id="local",
        logical_binding_observer=owner.observe_current_binding)
    definition = runtime.define_service(ServiceDefinition(
        definition_id="fixture-worker", version="1", release_digest=project.release_digest,
        compatible_components=(active.package.key,), provided_contracts=(capability,),
        topology_mode="multi_instance", protocol_version="1", required_capabilities=("project.activate",),
    ), principal=_principal())
    linked_datasets = ()
    route_policy = {"logical_binding": link.to_dict()}
    if executor.world.partition_reads:
        dataset = runtime.define_dataset(Dataset(
            dataset_id="fixture-storage", owner_ref="application:modal-app", contract=capability,
            consistency_profile="external_authority", partition_scheme={"kind": "mounted_root"},
            retention={"on_remove": "retain"}, data_class="external", desired_revision=1, status="ready",
        ), expected_revision=0, principal=_principal())
        linked_datasets = (dataset.dataset_id,)
        route_policy["resource_profile"] = "external_partition_read"
    runtime.define_group(ServiceGroup(
        group_id=GROUP, definition_id=definition.definition_id, definition_version=definition.version,
        desired_generation=1, desired_instances=2, authority_policy="none",
        placement={"max_instances_per_node": 1}, linked_datasets=linked_datasets,
        route_policy=route_policy, desired_revision=1,
    ), expected_revision=0, principal=_principal())
    for node_id in ("local", "member"):
        runtime.register_instance(ServiceInstance(
            instance_id=f"fixture-worker-{node_id}", group_id=GROUP, node_id=node_id,
            activation_id=f"fixture-worker-activation-{node_id}", release_digest=project.release_digest,
            component_ref=active.package.key, runtime_generation=1, protocol_version="1",
            topology_generation=1, lease_id="registration", status="ready", readiness=True,
            health={}, pressure={}, capabilities=(), endpoints=(), observed_at=clock().isoformat(),
        ), expected_revision=0, principal=_principal())
    ServiceInstanceObservationIndex(runtime.store).rebuild()
    ActivationObservationIndex(deployments).rebuild()
    GroupBindingObservationIndex(runtime.store).rebuild()
    if executor.world.partition_reads:
        ReplicaObservationIndex(runtime.store).rebuild()
    monkeypatch.setattr(runtime_module, "_runtime", runtime)

    def forbid(*args, **kwargs):
        pytest.fail("logical call must not scan owner inventory or use the legacy instance executor")
    monkeypatch.setattr(DistributedRuntime, "invoke_instance", forbid)
    monkeypatch.setattr(runtime.store, "iter_authoritative_instances", forbid)
    monkeypatch.setattr(runtime.store, "iter_authoritative_groups", forbid)
    monkeypatch.setattr(deployments, "iter_authoritative_activations", forbid)
    monkeypatch.setattr(inventory, "snapshot_provider", forbid)
    executor.runtime = runtime
    executor.owner = owner
    executor.active = active
    executor.admission = admission
    executor.admission_service = admission_service
    executor.plan = plan
    executor.logical_release = logical_release
    return executor


def prepare_shared_consumer(executor, tmp_path):
    from adaos.domain.artifact_release import DependencyBinding, ResolvedDependency
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.scenario.webspace_runtime import canonical_materialization_identity
    from adaos.services.yjs import projection_convergence
    from test_application_cbs_admission import _scenario_named
    from test_application_registry_navigation import application, installation, release, selection
    from test_invocation_context import operation_profile, operation_roles

    world = executor.world
    worker = world.release.project_release.components[0]
    scenario = _scenario_named(tmp_path / "consumer-source", "consumer_page")
    ContentAddressedPackageStore(world.state / "artifact_pipeline/packages").put(scenario.archive_bytes)
    consumer = application("logical-consumer", "consumer_page")
    profile = operation_profile()
    draft = release(consumer, "consumer_page", dependencies=(
        ResolvedDependency("skill", worker.artifact_id, worker.version, worker.digest),
    ))
    declared = draft.project_release.composition_lock
    lock = replace(declared, members=(replace(declared.members[0], package_digest=scenario.ref.digest),))
    project = replace(draft.project_release, components=(scenario.ref,), composition_lock=lock, release_digest=None,
                      permissions=profile.flat_permissions).seal()
    selected = replace(draft, project_release=project, provenance_refs=(project.release_digest,),
                       permission_profile=profile, application_roles=operation_roles(profile))
    world.store.save_application(consumer, expected_revision=0)
    world.store.put_release(selected)
    world.store.save_installation(installation(selected), expected_revision=0)
    world.store.save_runtime_selection(selection(selected, trial=False), expected_revision=0)
    ApplicationRuntimeChannel(world.state, world.app.application_id).retire()
    executor.access.revoke_access(executor.grant.grant_id, expected_revision=executor.grant.revision, issuer_ref="user:owner")
    executor.grant = executor.access.grant_access(
        consumer.application_id, release_digest=selected.release_digest, subject_ref="user:owner",
        application_roles=("operator",), issuer_ref="user:owner", idempotency_key="consumer-logical-operation",
        constraints={"platform_role": "owner"},
    )
    generation = "consumer-generation"
    identity = canonical_materialization_identity(
        webspace_id="desktop", scenario_id="consumer_page", user_id="guest",
        application_id=consumer.application_id, application_release_digest=selected.release_digest,
    )
    projection_convergence.publish("desktop", {
        "scenario_id": "consumer_page", "generation": generation, "payload_hash": generation,
        "complete": True, "identity": identity,
    }, launch_surfaces=[])
    executor.issue_logical_ref = lambda: world.service.issue(
        principal(), webspace_id="desktop", generation=generation, scenario_id="consumer_page",
    ).ref
    edge = DependencyBinding(scenario.ref.key, worker.key, worker.digest)
    return selected, ReleasePlan(project, (scenario.ref, worker), (edge,), {worker.key: (scenario.ref.key,)})


def logical_body(ref, *, operation="value.read", args=None, key=None, group=GROUP, context=None,
                 partition_id=None, capability=CAP):
    return {
        "schema": "adaos.invocation.capability_call.v1", "group_id": group,
        "capability_ref": capability, "operation_id": operation, "invocation_context_ref": ref,
        "context": {"webspace_id": "desktop", **(context or {})},
        "arguments": args or {}, "request_id": key, "idempotency_key": key,
        "intent": "mutation" if operation == "value.write" else "read", "timeout": 30,
        **({"partition_id": partition_id} if partition_id is not None else {}),
    }


def logical_call(executor, ref, *, headers=None, **kwargs):
    return executor.client.post("/api/tools/invoke-capability", headers=headers or owner_headers(),
                                json=logical_body(ref, **kwargs))


def publish_partition(fixture, partition_id, node_id):
    runtime = fixture.runtime
    instance_id = f"fixture-worker-{node_id}"
    runtime.put_partition(Partition(
        partition_id=partition_id, dataset_id="fixture-storage", selector={"kind": "mounted_root"},
        desired_replicas=1, topology_generation=1, authority_lease_id=None, authority_epoch=0,
        checkpoint=None, status="pending",
    ), expected_revision=0, principal=_principal())
    lease = runtime.handoff_authority(
        partition_id, instance_id, expected_partition_revision=1, expected_epoch=0,
        operation_id="connect-" + partition_id, principal=_principal(),
    )
    runtime.observe_replica(Replica(
        replica_id=f"{partition_id}-{node_id}", partition_id=partition_id, instance_id=instance_id, node_id=node_id,
        role="authority", lifecycle="ready", content_state="non_empty", authority_epoch=lease.epoch,
        checkpoint=None, source_ref=f"partition:{partition_id}", freshness_seconds=None, item_count=None,
        byte_count=None, observed_at=runtime.clock().isoformat(),
    ), expected_revision=0, principal=_principal())
    partition = runtime.store.get_partition(partition_id)
    runtime.put_partition(replace(partition, status="ready", revision=partition.revision + 1),
                          expected_revision=partition.revision, principal=_principal())


def scope_grant(fixture, *resource_refs):
    grant = fixture.grant
    fixture.grant = fixture.world.store.save_application_access_grant(
        replace(grant, revision=grant.revision + 1, constraints={**grant.constraints, "partition_scope": list(resource_refs)}),
        expected_revision=grant.revision,
    )


@pytest.mark.parametrize("world", ["partition"], indirect=True)
def test_partition_read_requires_an_exact_scoped_grant_and_current_owner(logical_executor, monkeypatch):
    f = logical_executor
    publish_partition(f, "folder-a", "local")
    publish_partition(f, "folder-b", "member")
    group = f.runtime.store.get_group(GROUP)
    f.runtime.define_group(replace(group, group_id="fixture-second-file-provider"),
                           expected_revision=0, principal=_principal())
    ref = issue_modal(f.world).ref
    request = {"partition_id": "folder-a", "args": {"resource_ref": "partition:folder-a", "value": "file"}}
    denied = logical_call(f, ref, **request)
    assert denied.status_code == 403, denied.text
    assert "resource_scope_required" in denied.text, denied.text

    scope_grant(f, "partition:folder-a")
    assert call(f, ref, args={"value": "ordinary"}).status_code == 200
    mismatch = logical_call(f, ref, partition_id="folder-b", args=request["args"])
    assert mismatch.status_code == 403, mismatch.text
    denied = logical_call(f, ref, partition_id="folder-b", args={"resource_ref": "partition:folder-b"})
    assert denied.status_code == 403, denied.text

    invocations = []
    actual = f.manager.run_tool

    def observe(*args, **kwargs):
        invocations.append(current_envelope())
        return actual(*args, **kwargs)

    monkeypatch.setattr(f.manager, "run_tool", observe)
    accepted = logical_call(f, ref, **request)
    assert accepted.status_code == 200, accepted.text
    envelope, = invocations
    assert envelope.logical_target.address.resource_ref == "partition:folder-a"
    assert envelope.logical_target.instance_id == LOCAL
    assert InvocationEnvelope.from_mapping(envelope.to_dict()) == envelope
    for name, record in (("envelope", envelope.to_dict()), ("context_projection", envelope.projection())):
        Draft202012Validator(json.loads((ABI / f"invocation.{name}.v1.schema.json").read_text())).validate(record)

    scope_grant(f, "partition:folder-a", "partition:folder-b")
    from adaos.services.distributed_runtime.logical_service import _observe_logical_service_owner
    route = _observe_logical_service_owner(
        f.runtime, application_ref=f.active.application_ref, project_release_digest=f.active.project_release_digest,
        capability_ref=CAP, operation_id="value.read", partition_id="folder-b",
    )
    assert route.group_id == GROUP
    assert route.selected.node_id == "member"
    assert [item.node_id for item in route.candidates] == ["member"]
    replica = f.runtime.store.get_replica("folder-b-member")
    f.runtime.observe_replica(
        replace(replica, lifecycle="unavailable", content_state="unavailable", revision=replica.revision + 1),
        expected_revision=replica.revision, principal=_principal(),
    )
    unavailable = logical_call(f, ref, partition_id="folder-b", args={"resource_ref": "partition:folder-b"})
    assert unavailable.status_code == 503, unavailable.text
    assert unavailable.json()["detail"]["reason"] == "logical_partition_unavailable"
    assert invocations == [envelope]


@pytest.mark.parametrize("world", ["file_mount"], indirect=True)
def test_packaged_provider_reads_the_admitted_folder(logical_executor, tmp_path):
    fixture = logical_executor
    root = tmp_path / "mounted-folder"
    root.mkdir()
    (root / "note.txt").write_bytes(b"first mounted file")
    connect_local_mount(fixture.world.state, "files-a", root, node_id="local", subnet_id="home")
    publish_partition(fixture, "files-a", "local")
    scope_grant(fixture, "partition:files-a")
    ref = issue_modal(fixture.world).ref
    args = {"resource_ref": "partition:files-a", "relative": ""}
    response = logical_call(fixture, ref, capability=FILES_CAPABILITY, operation="directory.list",
                            args=args, partition_id="files-a")
    assert response.status_code == 200, response.text
    assert [entry["relative"] for entry in response.json()["result"]["items"]] == ["note.txt"]
    assert str(root.name) not in response.text
    response = logical_call(fixture, ref, capability=FILES_CAPABILITY, operation="file.read",
                            args={**args, "relative": "note.txt"}, partition_id="files-a")
    assert response.status_code == 200, response.text
    assert base64.b64decode(response.json()["result"]["data_base64"]) == b"first mounted file"
    physical = call(fixture, ref, tool="mount_list", args=args)
    assert physical.status_code == 403, physical.text


@pytest.mark.parametrize("world", ["file_mount_consent", "file_mount", "file_mount_optional"], indirect=True)
def test_folder_consent_applies_to_one_protected_intent(logical_executor, tmp_path, monkeypatch):
    from adaos.services.applications.access_management import ApplicationAccessManagementService
    from adaos.services.pending_action_inventory import validate_legacy_publication

    fixture = logical_executor
    management = ApplicationAccessManagementService(fixture.access.applications)
    params = {"webspace_id": "desktop", "subject_ref": "user:owner"}
    app_id = fixture.world.app.application_id
    original_grant = fixture.grant
    if fixture.world.release.permission_profile.optional:
        original_grant = fixture.access.change_access(
            original_grant.grant_id, release_digest=fixture.world.release.release_digest,
            application_roles=original_grant.application_roles, issuer_ref="user:owner",
            expected_revision=original_grant.revision,
            permission_ceiling=tuple(item for item in original_grant.permission_ceiling if item != "workspace.read"),
        )
    root = tmp_path / "consented-folder"
    root.mkdir()
    (root / "note.txt").write_bytes(b"first mounted file")
    connect_local_mount(fixture.world.state, "files-a", root, node_id="local", subnet_id="home")
    publish_partition(fixture, "files-a", "local")
    pending = {}

    async def publish(**kwargs):
        validate_legacy_publication(
            kind=kwargs["kind"], response_topic=kwargs["response_route"]["topic"],
            choices=[choice["id"] for choice in kwargs["allowed_actions"]], domain_ref=kwargs["domain_ref"],
        )
        domain_ref = dict(kwargs["domain_ref"])
        if "consent_grant_revision" in domain_ref:
            domain_ref["consent_grant_revision"] = float(domain_ref["consent_grant_revision"])
        action = {"id": kwargs["action_id"], "status": "pending", "domain_ref": domain_ref}
        pending[action["id"]] = action
        return action

    async def list_actions(**kwargs):
        return {"by_id": pending}

    monkeypatch.setattr(tool_bridge, "publish_pending_action_async", publish)
    monkeypatch.setattr(tool_bridge, "list_pending_actions_async", list_actions)
    ref = issue_modal(fixture.world).ref
    call_args = dict(capability=FILES_CAPABILITY, operation="directory.list", partition_id="files-a",
                     args={"resource_ref": "partition:files-a", "relative": ""})
    if fixture.world.release.permission_profile.optional:
        settings = management.permission_settings(app_id, **params)
        read = next(item for item in settings["permissions"] if item["id"] == "workspace.read")
        assert read["entries"][0]["decision"] == "default"
        assert read["entries"][0]["choices"] == ["default", "ask", "deny"]
        grant_args = {**params, "grant_id": original_grant.grant_id, "permission": "workspace.read"}
        with pytest.raises(PermissionError, match="selected folder"):
            management.set_permission_choice(app_id, expected_revision=original_grant.revision, choice="allow", **grant_args)
        denied = management.set_permission_choice(app_id, expected_revision=original_grant.revision, choice="deny", **grant_args)
        blocked = logical_call(fixture, ref, key="open-before-consent", **call_args)
        assert blocked.status_code == 403 and blocked.json()["detail"]["reason"] == "explicit_deny", blocked.text
        assert not pending
        management.set_permission_choice(app_id, expected_revision=denied["revision"], choice="default", **grant_args)
        original_grant = fixture.access.store.get_application_access_grant(original_grant.grant_id)
    waiting = logical_call(fixture, ref, key="open-folder-once", **call_args)
    assert waiting.status_code == 403, waiting.text
    detail = waiting.json()["detail"]
    assert detail["error"] == "application_approval_required", detail
    action = pending[detail["pending_action_id"]]
    action.update(status="responded", response={
        "response_action_id": "approve", "responded_at": time.time(),
        "responder": {"type": "transport", "verified": True, "actor": "user:owner"},
    })
    accepted = logical_call(fixture, ref, key="open-folder-once", **call_args)
    assert accepted.status_code == 200, accepted.text
    assert [entry["relative"] for entry in accepted.json()["result"]["items"]] == ["note.txt"]
    other_intent = logical_call(fixture, ref, key="open-folder-again", **call_args)
    assert other_intent.status_code == 403, other_intent.text
    other_action = pending[other_intent.json()["detail"]["pending_action_id"]]
    assert other_action["id"] != action["id"]
    other_action.update(status="responded", response={**action["response"], "response_action_id": "approve_resource"})
    assert logical_call(fixture, ref, key="open-folder-again", **call_args).status_code == 200
    assert logical_call(fixture, ref, key="open-allowed-folder", **call_args).status_code == 200

    if not fixture.world.release.application_roles:
        grant_args = {**params, "grant_id": original_grant.grant_id, "permission": "workspace.read"}
        always_ask = management.set_permission_choice(app_id, expected_revision=original_grant.revision, choice="ask", **grant_args)
        waiting_again = logical_call(fixture, ref, key="open-with-always-ask", **call_args)
        assert waiting_again.status_code == 403, waiting_again.text
        again = pending[waiting_again.json()["detail"]["pending_action_id"]]
        again.update(status="responded", response=action["response"])
        assert logical_call(fixture, ref, key="open-with-always-ask", **call_args).status_code == 200
        assert logical_call(fixture, ref, key="another-use-with-always-ask", **call_args).status_code == 403
        management.set_permission_choice(app_id, expected_revision=always_ask["revision"], choice="allow", **grant_args)

    settings = management.permission_settings(app_id, **params)
    read = next(item for item in settings["permissions"] if item["id"] == "workspace.read")
    folder_grant = next(item for item in read["entries"] if item["resources"] == ["partition:files-a"] and item["editable"])
    management.set_permission_choice(app_id, permission="workspace.read", choice="deny",
                                     grant_id=folder_grant["grant_id"], expected_revision=folder_grant["revision"], **params)
    denied = logical_call(fixture, ref, key="open-after-denial", **call_args)
    assert denied.status_code == 403 and denied.json()["detail"]["reason"] == "explicit_deny", denied.text

    if fixture.world.release.application_roles:
        management.set_permission_choice(app_id, permission="workspace.read", choice="allow",
                                         grant_id=folder_grant["grant_id"], expected_revision=folder_grant["revision"] + 1, **params)
        assert logical_call(fixture, ref, key="open-allowed-before-revocation", **call_args).status_code == 200
        management.access.revoke_access(original_grant.grant_id, issuer_ref="user:owner",
                                        expected_revision=original_grant.revision)
        revoked = logical_call(fixture, ref, key="open-after-role-revocation", **call_args)
        assert revoked.status_code == 403 and revoked.json()["detail"]["reason"] == "grant_revoked", revoked.text


def test_permission_settings_bind_the_transport_subject_and_active_webspace(logical_executor):
    fixture = logical_executor
    desktop = fixture.desktop_authority
    owner = desktop.access.owner
    member = SubjectRef("user", "reader")
    member_headers = {"X-AdaOS-Desktop-Credential": credential(desktop, member)}
    owner_session_headers = {"X-AdaOS-Desktop-Credential": credential(desktop, owner)}
    app_id = fixture.world.app.application_id
    path = f"/api/node/yjs/webspaces/desktop/applications/{app_id}/permissions"
    assert fixture.client.get(path, headers=member_headers).status_code == 403
    desktop.share(DesktopPrincipal(owner), "desktop", member)
    member_grant = fixture.access.grant_access(
        app_id, release_digest=fixture.world.release.release_digest, subject_ref=member.ref(),
        application_roles=("operator",), issuer_ref=owner.ref(), idempotency_key="shared-reader",
        permission_ceiling=("workspace.read",), explicit_denies=("workspace.write",),
    )
    own_settings = fixture.client.get(path, headers=member_headers)
    assert own_settings.status_code == 200, own_settings.text
    entries = next(item["entries"] for item in own_settings.json()["permissions"] if item["id"] == "workspace.read")
    assert [entry["grant_id"] for entry in entries] == [member_grant.grant_id]
    assert entries[0]["editable"] is False
    response = fixture.client.patch(path + "/workspace.write", headers=member_headers,
                                    json={"grant_id": member_grant.grant_id, "expected_revision": 1, "choice": "allow"})
    assert response.status_code == 403, response.text
    response = fixture.client.patch(path + "/workspace.read", headers=owner_session_headers,
                                    json={"grant_id": fixture.grant.grant_id, "expected_revision": 1, "choice": "deny"})
    assert response.status_code == 200 and response.json()["decision"] == "deny", response.text


@pytest.mark.parametrize("world", ["file_mount"], indirect=True)
@pytest.mark.parametrize("edition", ["workspace", "active", "completed"], ids=["workspace", "trial", "accepted-beta"])
def test_packaged_provider_reads_on_its_member_and_checks_the_receipt(logical_executor, tmp_path, monkeypatch, edition):
    import asyncio
    from contextvars import Context
    from datetime import UTC, datetime, timedelta

    from adaos.adapters.fs.path_provider import PathProvider
    from adaos.services.agent_context import use_ctx
    from adaos.services.applications import logical_invocation
    from adaos.services.applications.member_invocation import (
        MEMBER_EXECUTION_AUTHORIZATION_METHOD, MEMBER_EXECUTION_METHOD, MEMBER_EXECUTION_VERSION,
        MemberAuthorizationRequest, authorize_member_dispatch,
    )
    from adaos.services.distributed_runtime import service_invocation
    from adaos.services.distributed_runtime.executor_observation import EXECUTOR_OBSERVATION_METHOD, observe_local_executor
    from adaos.services.skill.manager import SkillManager
    from adaos.services.subnet import link_client, link_manager
    from test_exact_invocation_ingress import prepare_worker_slot

    fixture = logical_executor
    trial = edition != "workspace"
    paths = PathProvider(tmp_path / "member-runtime")
    state = paths.state_dir()
    receiver = replace(fixture.ctx, paths=paths, authority_state_dir=state)
    receiver.config = SimpleNamespace(role="member", node_id="member", subnet_id_value="home")
    package = fixture.active.package
    hub_packages = ContentAddressedPackageStore(fixture.world.state / "artifact_pipeline/packages")
    member_packages = ContentAddressedPackageStore(state / "artifact_pipeline/packages")
    member_packages.put(hub_packages.read(package.digest), expected_digest=package.digest)
    with use_ctx(receiver):
        member_manager = SkillManager(git=receiver.git, paths=paths, caps=receiver.caps, settings=receiver.settings,
                                      bus=receiver.bus)
        prepare_worker_slot(member_manager, package, state)

    activation = fixture.runtime.deployment_store.get_activation("fixture-worker-activation-member")
    receiver_store = ProjectDeploymentStore(state_dir=state)
    receiver_store.put_activation(activation)
    ActivationObservationIndex(receiver_store).rebuild()
    root = tmp_path / "remote-folder"
    root.mkdir()
    (root / "note.txt").write_bytes(b"present only on the member")
    connect_local_mount(state, "files-b", root, node_id="member", subnet_id="home")
    publish_partition(fixture, "files-b", "member")
    scope_grant(fixture, "partition:files-b")

    def observe_receiver(probe, issuer):
        with use_ctx(receiver):
            return observe_local_executor(probe, local_node_id="member", authenticated_issuer_node_id=issuer,
                                          store=receiver_store, manager=member_manager)

    monkeypatch.setattr(service_invocation, "_receiver_node_id", "member")
    monkeypatch.setattr(service_invocation, "_receiver_observer", observe_receiver)
    member = link_client.MemberLinkClient()
    member._application_execution_version = MEMBER_EXECUTION_VERSION
    member._hub_node_id = "local"
    member._hello_ack_at = member._connected_at = time.time()
    member._hello_ack_ok = True
    member._connected.set()
    monkeypatch.setattr(member, "_skill_manager", lambda: member_manager)
    witness = ("local", member._hello_ack_at, member._connected_at)
    socket = object()
    link_ref = "member-link:" + "a" * 32
    phases = []
    receipts = []
    wrong_scope = False

    async def send(ws, message, *, lane):
        assert ws is socket and lane == "rpc_authorization"
        assert message["method"] == MEMBER_EXECUTION_AUTHORIZATION_METHOD
        params = message["params"]
        phases.append(params["phase"])
        verification = authorize_member_dispatch(
            fixture.ctx, MemberAuthorizationRequest.from_mapping(params["authorization"]),
            authenticated_member_id="member", member_link_ref=link_ref, request_id=message["id"],
            execution_phase=params["phase"],
        )
        if wrong_scope:
            verification["grant"]["constraints"]["partition_scope"] = ["partition:other"]
        member._receive_application_authorization(ws, {"id": message["id"], "ok": True, "result": verification})

    def rpc(node_id, *, method, params, timeout, end_to_end_timeout, expected_link_ref, record_dispatch=None):
        assert node_id == "member" and timeout > 0 and end_to_end_timeout and expected_link_ref == link_ref
        params = json.loads(json.dumps(params))
        if method == EXECUTOR_OBSERVATION_METHOD:
            return service_invocation.observe_registered_service_executor(params, authenticated_issuer_node_id="local")
        assert method == MEMBER_EXECUTION_METHOD and record_dispatch is not None
        record_dispatch()

        def receive():
            with use_ctx(receiver):
                return asyncio.run(member._execute_application_dispatch(socket, params, witness))

        receipt = Context().run(receive)
        receipts.append(receipt)
        return receipt

    monkeypatch.setattr(member, "_send_ws_message", send)
    check_dispatch = member._check_application_dispatch
    authorization_deadlines = []

    async def check_with_deadline(*args, deadline_at=None, **kwargs):
        authorization_deadlines.append(deadline_at)
        return await check_dispatch(*args, deadline_at=deadline_at, **kwargs)

    monkeypatch.setattr(member, "_check_application_dispatch", check_with_deadline)
    monkeypatch.setattr(link_manager, "get_hub_link_manager", lambda: SimpleNamespace(
        application_execution_link_ref=lambda node_id, *, require_protocol: link_ref if node_id == "member" else None,
        rpc_call_sync=rpc,
    ))
    if trial:
        from adaos.domain.artifact_release import WorkspaceLock, WorkspaceSlot
        from adaos.services.artifact_pipeline.storage import atomic_write_json
        from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore, trial_workspace_root
        from test_invocation_context import selection

        project = replace(fixture.logical_release.project_release, version="1.2.3", release_digest=None).seal()
        trial_release = replace(fixture.logical_release, project_release=project,
                                accepted_candidate_id="files-trial-candidate", lifecycle="trial")
        trial_scope = f"trial:{trial_release.accepted_candidate_id}"
        fixture.world.store.put_release(trial_release)
        trial_root = trial_workspace_root(fixture.ctx.paths.workspace_dir(), trial_release.accepted_candidate_id)
        lock = WorkspaceLock(
            lock_revision=1, updated_at="2026-12-29T00:00:00Z", components=project.components,
            slots=(WorkspaceSlot(trial_release.application_id, project.project_id, project.version, project.release_digest),),
        )
        atomic_write_json(trial_root / ".adaos/workspace.lock.json", lock.to_dict())
        atomic_write_json(trial_root / ".adaos/releases" / (project.release_digest.split(":")[1] + ".json"), project.to_dict())
        trial_activations = TrialActivationStore(fixture.world.state / "artifact_pipeline/trial-activations")
        trial_activations.save({
            "schema": "adaos.trial.activation.v1", "status": edition, "data_mode": "empty",
            "candidate_ref": {"candidate_id": trial_release.accepted_candidate_id, "release_digest": project.release_digest},
            "runtime_binding": {"authority": "immutable_candidate", "kind": "isolated_trial_workspace",
                                "path": str(trial_root), "workspace_lock_digest": lock.to_dict()["lock_digest"]},
            "package_refs": [component.to_dict() for component in project.components],
        })
        fixture.world.store.save_runtime_selection(replace(selection(trial_release, trial=True), revision=2), expected_revision=1)
        compilation = {
            "application_ref": f"application:{trial_release.application_id}",
            "semantic_revision_digest": fixture.admission["semantic_revision_digest"],
            "requirements": fixture.admission["requirements"],
            "environment_target": {"profile_ref": "profile:local/default", "allowed_modes": ["production"]},
        }
        compilation["compilation_digest"] = canonical_payload_digest(compilation)
        trial_plan = ReleasePlan(project, project.components, (), {})
        fixture.admission_service.admit(
            application_ref=compilation["application_ref"], compilation=compilation, release_plan=trial_plan,
            package_store=hub_packages, workspace_ref=trial_scope,
        )
        assert fixture.owner.observe_current_binding(
            application_ref=compilation["application_ref"], project_release_digest=fixture.plan.release.release_digest,
            capability_ref=FILES_CAPABILITY, operation_id="directory.list",
        ).binding_digest == fixture.active.binding_digest
        fixture.access.grant_access(
            trial_release.application_id, release_digest=trial_release.release_digest, subject_ref="user:owner",
            application_roles=("operator",), issuer_ref="user:owner", idempotency_key="read-trial-folder",
            permission_ceiling=("workspace.read",),
            constraints={"platform_role": "owner", "runtime_root_ref": trial_scope, "partition_scope": ["partition:files-b"]},
        )
        ref = issue_modal(fixture.world).ref
    else:
        ref = issue_modal(fixture.world).ref
    request = {
        "capability": FILES_CAPABILITY, "operation": "file.read", "partition_id": "files-b",
        "args": {"resource_ref": "partition:files-b", "relative": "note.txt"},
    }
    actual_observe = logical_invocation._observe_logical_service_owner
    observations = 0

    def observe_during_source_update(*args, **kwargs):
        nonlocal observations
        observations += 1
        if observations == 2:
            raise logical_invocation.LogicalServiceRouteUnavailable("logical_partition_observation_changed")
        if observations == 3:
            partition = fixture.runtime.store.get_partition("files-b")
            lease = fixture.runtime.store.get_lease(partition.authority_lease_id)
            instance = fixture.runtime.store.get_instance(lease.owner_instance_id)
            fixture.runtime.renew_instance(instance.instance_id, expected_revision=instance.revision,
                readiness=True, status="ready", health=instance.health, pressure=instance.pressure,
                lease_seconds=180, principal=_principal())
            valid_until = (datetime.fromisoformat(lease.valid_until).astimezone(UTC) + timedelta(seconds=30)).isoformat()
            fixture.runtime.store.put_lease(replace(lease, valid_until=valid_until))
        return actual_observe(*args, **kwargs)

    with monkeypatch.context() as source_update:
        source_update.setattr(logical_invocation, "_observe_logical_service_owner", observe_during_source_update)
        response = logical_call(fixture, ref, **request)
    assert response.status_code == 200, response.text
    assert base64.b64decode(response.json()["result"]["data_base64"]) == b"present only on the member"
    assert observations > 2 and len(receipts) == 1
    member_attempt = receipts[0]["attempt"]
    assert member_attempt["node_ref"] == "node:member"
    local_outcome = InvocationJournal(state).current(member_attempt["invocation_id"])
    assert local_outcome.attempt.outcome == "completed"
    assert "accept" in phases
    assert authorization_deadlines and all(deadline == local_outcome.deadline_at
                                           for deadline in authorization_deadlines)

    original_get_node = fixture.runtime.inventory.get_node

    def legacy_member(subnet_id, node_id):
        node = original_get_node(subnet_id, node_id)
        if node is not None and node_id == "member":
            protocols = {key: value for key, value in node.protocols.items() if key != TRIAL_PARTITION_READ_PROTOCOL}
            return replace(node, protocols=protocols)
        return node

    with monkeypatch.context() as legacy:
        legacy.setattr(fixture.runtime.inventory, "get_node", legacy_member)
        response = logical_call(fixture, ref, key="read-with-older-member", **request)
        if trial:
            assert response.status_code == 503, response.text
            assert response.json()["detail"]["reason"] == "logical_trial_member_protocol_unavailable"
            assert len(receipts) == 1
        else:
            assert response.status_code == 200 and len(receipts) == 2, response.text

    wrong_scope = True
    response = logical_call(fixture, ref, **request)
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["reason"] == "resource_scope_mismatch"
    assert response.json()["detail"]["attempt"]["accepted"] is False

    if edition == "completed":
        trial_activations.update(trial_release.accepted_candidate_id, expires_at="2000-01-01T00:00:00Z")
        with pytest.raises(CurrentCBSBindingUnavailable, match="trial_cbs_scope_changed"):
            fixture.owner.observe_current_binding(
                application_ref=compilation["application_ref"], project_release_digest=project.release_digest,
                capability_ref=FILES_CAPABILITY, operation_id="directory.list", runtime_root_ref=trial_scope,
            )


def drain(executor):
    instance = executor.runtime.store.get_instance(LOCAL)
    return executor.runtime.drain_instance(LOCAL, expected_revision=instance.revision, principal=_principal())


def restore(executor):
    instance = executor.runtime.store.get_instance(LOCAL)
    return executor.runtime.renew_instance(LOCAL, expected_revision=instance.revision, readiness=True,
        status="ready", health={}, pressure={}, principal=_principal())


def count_path(executor):
    return executor.ctx.paths.state_dir() / "fixture-write-count.txt"


def test_actual_logical_alias_executes_same_local_iia_and_durable_outcome(logical_executor, monkeypatch):
    f = logical_executor
    envelopes = []
    actual = f.manager.run_tool

    def capture(*args, **kwargs):
        envelopes.append(current_envelope())
        return actual(*args, **kwargs)
    monkeypatch.setattr(f.manager, "run_tool", capture)
    ref = issue_modal(f.world).ref
    physical = call(f, ref, args={"value": 7})
    response = logical_call(f, ref, args={"value": 7})
    assert physical.status_code == response.status_code == 200, response.text
    value = response.json()
    assert value["result"]["value"] == physical.json()["result"]["value"] == 7
    assert value["result"]["application"] == physical.json()["result"]["application"] == "modal-app"
    target = value["invocation"]["logical_target"]
    assert target == value["result"]["logical_target"]
    assert target["operation_id"] == "value.read" and target["requirement_ref"] == REQ
    assert target["binding_digest"] == f.active.binding_digest
    assert "node_ref" not in target and "route_digest" not in target
    assert envelopes[0].logical_target is None
    envelope = envelopes[1]
    assert envelope.logical_target.instance_id == LOCAL
    assert envelope.binding.entry_point == "worker.read"
    assert f.active.operation_policy is not None
    assert envelope.binding.contract_digest == f.active.operation_policy.digest
    assert InvocationEnvelope.from_mapping(envelope.to_dict()) == envelope
    for name, record in (("envelope", envelope.to_dict()), ("context_projection", envelope.projection())):
        Draft202012Validator(json.loads((ABI / f"invocation.{name}.v1.schema.json").read_text())).validate(record)
    first = logical_call(f, ref, operation="value.write", args={"value": "fixture"}, key="logical-write")
    assert first.status_code == 200, first.text
    repeated = logical_call(f, issue_modal(f.world).ref, operation="value.write",
                            args={"value": "fixture"}, key="logical-write")
    assert repeated.status_code == 200, repeated.text
    assert repeated.headers["X-AdaOS-Idempotency-Replay"] == "1"
    assert repeated.json()["invocation"] == first.json()["invocation"]
    assert count_path(f).read_text() == "1"
    observation = InvocationJournal(f.world.state).current(first.json()["invocation"]["invocation_id"])
    assert observation.attempt.outcome == "completed"
    assert observation.projection()["invocation"]["logical_target"]["operation_id"] == "value.write"
    # The old physical endpoint cannot reinterpret the same logical intent.
    conflict = call(f, ref, tool="write", args={"value": "fixture"}, request_id="logical-write")
    assert conflict.status_code == 409 and conflict.json()["detail"]["code"] == "idempotency_conflict"
    assert count_path(f).read_text() == "1"


def test_prepared_operation_contract_observation_does_not_require_a_local_executor(logical_executor, monkeypatch, tmp_path):
    from adaos.sdk import distributed as sdk
    from adaos.sdk.core.exporter import _public_facade_symbols
    from adaos.services.skill.tool_contract import tool_contract_from_manifest

    f = logical_executor
    status = f.manager.runtime_status("worker")
    manifest = json.loads(Path(status["resolved_manifest"]).read_text("utf-8"))
    expected_policy = tool_contract_from_manifest(manifest, "read")
    assert f.active.operation_policy.runtime_contract() == expected_policy
    assert canonical_payload_digest(expected_policy) == f.active.operation_policy.digest
    operator = tmp_path / "logical-operator"
    operator.mkdir()
    (operator / "skill.yaml").write_text("name: operator\ncapabilities: [distributed.topology.inspect]\n", "utf-8")
    operator_context = SimpleNamespace(skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="operator", path=operator)),
                                       paths=SimpleNamespace(state_dir=lambda: f.runtime.store.state_dir))
    monkeypatch.setattr(sdk, "require_ctx", lambda *_: operator_context)
    monkeypatch.setattr(sdk, "get_distributed_runtime", lambda: f.runtime)
    address = dict(application_ref=f.active.application_ref, project_release_digest=f.active.project_release_digest,
                   capability_ref=CAP, operation_id="value.read", requirement_ref=REQ)
    first = sdk.observe_logical_service(**address, include_operation_contract=True)
    assert first["selected_instance_id"] == LOCAL
    contract = first["execution_contract"]
    assert contract["state"] == "prepared" and contract["execution_authority"] is False
    assert contract["entry_point"] == "worker.read" and contract["contract_digest"] == f.active.operation_policy.digest
    assert contract["input_schema"] == f.active.operation_contract["input_schema"]
    assert contract["output_schema"] == f.active.operation_contract["output_schema"]
    assert not {"runtime_slot_ref", "resolved_manifest_digest", "node_id", "grant_ref"} & set(contract)
    assert "execution_contract" not in sdk.observe_logical_service(**address)
    # Only the member remains eligible. The same package-semantic witness
    # is observable without any local worker, package bytes or source read.
    drain(f)
    monkeypatch.setattr(f.manager, "runtime_status", lambda *_: pytest.fail("observation required local slot"))
    monkeypatch.setattr(f.manager, "observe_active_runtime", lambda *_: pytest.fail("observation required local slot"))
    monkeypatch.setattr(ContentAddressedPackageStore, "read_verified", lambda *_: pytest.fail("observation reopened package"))
    monkeypatch.setattr(ContentAddressedPackageStore, "read", lambda *_: pytest.fail("observation reopened archive"))
    member = sdk.observe_logical_service(**address, include_operation_contract=True)
    assert member["selected_instance_id"] != LOCAL and member["execution_contract"] == contract
    symbol = next(item for item in _public_facade_symbols("compact")
                  if item["name"] == "adaos.sdk.distributed.observe_logical_service")
    Draft202012Validator(symbol["output_schema"]).validate(first)
    Draft202012Validator(symbol["output_schema"]).validate(member)
    Draft202012Validator(symbol["input_schema"]).validate({**address, "include_operation_contract": True})
    assert not count_path(f).exists()


def test_prepared_and_actual_executor_policy_must_match_before_logical_effect(logical_executor, monkeypatch):
    from adaos.services.applications import invocation_execution

    f = logical_executor
    actual = invocation_execution.tool_contract_from_manifest
    def changed_contract(manifest, tool):
        value = actual(manifest, tool)
        if tool == "write":
            value["approval_scope"] = {"kind": "updated-fixture-scope"}
        return value
    monkeypatch.setattr(invocation_execution, "tool_contract_from_manifest", changed_contract)
    response = logical_call(f, issue_modal(f.world).ref, operation="value.write", key="conflicting-operation-policy")
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["reason"] == "logical_operation_policy_changed"
    assert not count_path(f).exists()


def _duplicate_desired_group(fixture):
    active = fixture.runtime.store.get_group(GROUP)
    return fixture.runtime.define_group(replace(active, group_id="fixture-worker-independent-group",
        desired_revision=1, observed_revision=0, status="unavailable"), expected_revision=0, principal=_principal())


def _remove_desired_group(fixture, group):
    return fixture.runtime.define_group(replace(group, desired_revision=group.desired_revision + 1,
        status="removed"), expected_revision=group.desired_revision, principal=_principal())


def test_unique_current_binding_resolves_actual_group_and_retains_selection(logical_executor, monkeypatch):
    f = logical_executor
    observed = []
    original = f.manager.run_tool
    def capture(*args, **kwargs):
        observed.append(current_envelope())
        return original(*args, **kwargs)
    monkeypatch.setattr(f.manager, "run_tool", capture)
    ref = issue_modal(f.world).ref
    body = logical_body(ref, args={"value": 17})
    body.pop("group_id")
    validator = Draft202012Validator(json.loads((ABI / "invocation.capability_call.v1.schema.json").read_text()))
    validator.validate(body)
    assert tool_bridge.LogicalCapabilityCall.model_validate(body).group_id is None
    response = f.client.post("/api/tools/invoke-capability", headers=owner_headers(), json=body)
    assert response.status_code == 200, response.text
    value = response.json()
    target = value["invocation"]["logical_target"]
    assert target == value["result"]["logical_target"]
    assert target["group_id"] == GROUP and target["group_resolution"] == "unique_binding"
    assert value["result"]["value"] == 17
    envelope = observed[0]
    assert envelope.logical_target.address.group_id == GROUP
    assert envelope.logical_target.group_resolution == "unique_binding"
    assert InvocationEnvelope.from_mapping(envelope.to_dict()) == envelope
    for name, record in (("envelope", envelope.to_dict()), ("context_projection", envelope.projection())):
        Draft202012Validator(json.loads((ABI / f"invocation.{name}.v1.schema.json").read_text())).validate(record)
    # No new group selection can turn the same semantic key into another
    # effect. The optional resolution profile is part of the exact intent.
    first = logical_call(f, ref, operation="value.write", group=None, key="resolved-group-write", args={"value": 17})
    assert first.status_code == 200, first.text
    replay = logical_call(f, issue_modal(f.world).ref, operation="value.write", group=None,
                          key="resolved-group-write", args={"value": 17})
    assert replay.status_code == 200 and replay.headers["X-AdaOS-Idempotency-Replay"] == "1"
    explicit = logical_call(f, ref, operation="value.write", key="resolved-group-write", args={"value": 17})
    assert explicit.status_code == 409 and explicit.json()["detail"]["code"] == "idempotency_conflict"
    assert count_path(f).read_text() == "1"


def test_group_resolution_never_chooses_by_physical_eligibility(logical_executor):
    f = logical_executor
    ref = issue_modal(f.world).ref
    duplicate = _duplicate_desired_group(f)
    # The second desired group has no eligible candidate. That cannot make
    # the ready local placement the unique logical identity.
    ambiguous = logical_call(f, ref, operation="value.write", group=None, key="ambiguous-group")
    assert ambiguous.status_code == 503, ambiguous.text
    assert ambiguous.json()["detail"]["reason"] == "logical_group_ambiguous"
    assert not count_path(f).exists()
    explicit = logical_call(f, ref, args={"value": 3})
    assert explicit.status_code == 200
    assert "group_resolution" not in explicit.json()["invocation"]["logical_target"]
    _remove_desired_group(f, duplicate)
    resolved = logical_call(f, ref, group=None, args={"value": 4})
    assert resolved.status_code == 200 and resolved.json()["invocation"]["logical_target"]["group_id"] == GROUP


def test_unprepared_group_selection_never_uses_legacy_inventory(logical_executor, monkeypatch):
    f = logical_executor
    ref = issue_modal(f.world).ref
    monkeypatch.setattr(GroupBindingObservationIndex, "read", lambda *_a, **_kw: None)
    unavailable = logical_call(f, ref, group=None, operation="value.write", key="unprepared-group")
    assert unavailable.status_code == 503
    assert unavailable.json()["detail"]["reason"] == "logical_group_selection_unavailable"
    assert not count_path(f).exists()
    # An explicitly addressed current group does not require the new reverse
    # profile; old clients and prepared explicit group intents remain valid.
    assert logical_call(f, ref).status_code == 200


def test_unique_group_change_before_actual_acceptance_refuses_effect(logical_executor, monkeypatch):
    f = logical_executor
    ref = issue_modal(f.world).ref
    actual = f.manager.run_tool
    def change_before_worker(*args, **kwargs):
        _duplicate_desired_group(f)
        return actual(*args, **kwargs)
    monkeypatch.setattr(f.manager, "run_tool", change_before_worker)
    response = logical_call(f, ref, group=None, operation="value.write", key="group-before-acceptance")
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["reason"] == "logical_group_ambiguous"
    assert response.json()["detail"]["attempt"]["accepted"] is False
    assert not count_path(f).exists()


def test_unique_group_change_after_acceptance_is_unknown_without_replay(logical_executor, monkeypatch):
    f = logical_executor
    ref = issue_modal(f.world).ref
    actual = InvocationJournal.accept
    duplicate = []
    def accept_then_change(journal, *args, **kwargs):
        actual(journal, *args, **kwargs)
        duplicate.append(_duplicate_desired_group(f))
    monkeypatch.setattr(InvocationJournal, "accept", accept_then_change)
    response = logical_call(f, ref, operation="value.write", group=None, key="group-after-acceptance")
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "outcome_unknown" and detail["attempt"]["accepted"] is True
    assert not count_path(f).exists()
    _remove_desired_group(f, duplicate[0])
    repeated = logical_call(f, ref, operation="value.write", group=None, key="group-after-acceptance")
    assert repeated.status_code == 409 and repeated.json()["detail"]["code"] == "outcome_unknown"
    assert repeated.headers["X-AdaOS-Idempotency-Replay"] == "1"
    assert len(duplicate) == 1 and not count_path(f).exists()


def test_strict_logical_request_and_current_grant_precede_group_observation(logical_executor, monkeypatch):
    f = logical_executor
    ref = issue_modal(f.world).ref
    body = logical_body(ref)
    Draft202012Validator(json.loads((ABI / "invocation.capability_call.v1.schema.json").read_text())).validate(body)
    assert tool_bridge.LogicalCapabilityCall.model_validate(body).group_id == GROUP
    for extra in ({"tool": "worker:write"}, {"dev": True}, {"context": {"webspace_id": "desktop", "target_node_id": "member"}}):
        response = f.client.post("/api/tools/invoke-capability", headers=owner_headers(), json=body | extra)
        assert response.status_code == 422
    assert logical_call(f, ref, args={"_meta": {"node_target_id": "member"}}).status_code == 403
    assert logical_call(f, ref, operation="read").status_code == 503  # not an authored operation id
    assert logical_call(f, ref, context={"application_id": "desktop-host"}).status_code == 403
    assert logical_call(f, ref, group="unrelated-group").status_code == 503
    f.access.revoke_access(f.grant.grant_id, expected_revision=f.grant.revision, issuer_ref="user:owner")
    async def no_local_manager(_):
        pytest.fail("denied actor opened a local executor")
    monkeypatch.setattr(tool_bridge, "_skill_manager_for_context", no_local_manager)
    monkeypatch.setattr(f.runtime.store, "get_group", lambda *_: pytest.fail("denied actor consulted topology"))
    monkeypatch.setattr(f.runtime.store, "observe_logical_groups", lambda *_a, **_kw: pytest.fail("denied actor consulted group relation"))
    denied = logical_call(f, ref, operation="value.write", key="denied-logical")
    assert denied.status_code == 403, denied.text
    assert logical_call(f, ref, operation="value.write", group=None, key="denied-auto-group").status_code == 403
    assert not count_path(f).exists()


def test_prepared_logical_input_effect_and_idempotency_precede_topology(logical_executor, monkeypatch):
    f = logical_executor
    ref = issue_modal(f.world).ref
    def forbidden(*args, **kwargs):
        pytest.fail("invalid operation resolved an executor or reserved an attempt")
    async def no_local_manager(_):
        forbidden()
    monkeypatch.setattr(tool_bridge, "_skill_manager_for_context", no_local_manager)
    monkeypatch.setattr(f.runtime.store, "get_group", forbidden)
    monkeypatch.setattr(InvocationJournal, "reserve", forbidden)

    invalid = logical_call(f, ref, operation="value.write", args={"delay": "not-a-number"}, key="bad-input")
    assert invalid.status_code == 422, invalid.text
    assert invalid.json()["detail"]["reason"] == "input_schema_invalid:delay:type"
    mismatch = f.client.post("/api/tools/invoke-capability", headers=owner_headers(),
                             json=logical_body(ref, operation="value.write", key="wrong-effect") | {"intent": "read"})
    assert mismatch.status_code == 409, mismatch.text
    assert mismatch.json()["detail"]["error"] == "tool_intent_mismatch"
    assert mismatch.json()["detail"]["runtime_status"] == "semantic_prepared"
    assert mismatch.json()["detail"]["runtime_slot"] is None
    no_intent = logical_call(f, ref, operation="value.write")
    assert no_intent.status_code == 403, no_intent.text
    assert no_intent.json()["detail"]["reason"] == "mutation_idempotency_required"
    assert not count_path(f).exists()


@pytest.mark.parametrize("logical_executor", ["home", ("home", True)], indirect=True, ids=["owned", "shared"])
def test_prepared_actor_effect_then_route_then_physical_slot_and_worker(logical_executor, monkeypatch):
    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.domain.capability_binding_state import BindingInstance
    from adaos.services.applications import logical_invocation

    f = logical_executor
    write_binding = f.owner.observe_current_binding(
        application_ref=f.admission["application_ref"], project_release_digest=f.plan.release.release_digest,
        capability_ref=CAP, operation_id="value.write",
    )
    release = f.logical_release
    expectation = ApplicationReleaseExpectation(release.application_id, release.release_digest)
    interface = f.world.store.get_release_tool_interface(expectation, component_ref="skill:worker", tool_name="write")
    assert interface["package_digest"] == write_binding.package.digest
    assert canonical_payload_digest(interface["policy"]) == write_binding.operation_policy.digest
    assert interface["output_schema"] == write_binding.operation_contract["output_schema"]
    assert interface["logical_operation"] == {
        "operation_id": write_binding.operation_id,
        "capability_ref": write_binding.capability.capability_ref,
        "capability_version": write_binding.capability.version,
        "capability_contract_digest": write_binding.capability.digest,
        "binding_definition_ref": write_binding.definition.binding_definition_ref,
        "binding_definition_version": write_binding.definition.to_dict()["version"],
        "binding_definition_digest": write_binding.definition.digest,
        "binding_delivery_digest": write_binding.delivery.digest,
    }
    phases = []
    actual_gate = tool_bridge._enforce_runtime_action_gate
    actual_select = logical_invocation.observe_logical_execution_target
    actual_manager = tool_bridge._skill_manager_for_context
    actual_run = f.manager.run_tool

    async def action_gate(**kwargs):
        admitted = await actual_gate(**kwargs)
        assert admitted["approval"]["source"] == "application_grant"
        phases.append("actor-and-effect")
        return admitted

    def select(ctx, application, address, binding, **kwargs):
        if not isinstance(binding, ComponentBinding):
            assert phases == ["actor-and-effect"]
            phases.append("semantic-route")
        return actual_select(ctx, application, address, binding, **kwargs)

    async def local_manager(ctx):
        assert phases == ["actor-and-effect", "semantic-route"]
        phases.append("local-slot")
        return await actual_manager(ctx)

    def run(*args, **kwargs):
        invocation = current_envelope()
        assert invocation.application.application_id == release.application_id
        assert isinstance(invocation.binding, ComponentBinding)
        phases.append("worker")
        return actual_run(*args, **kwargs)

    monkeypatch.setattr(tool_bridge, "_enforce_runtime_action_gate", action_gate)
    monkeypatch.setattr(logical_invocation, "observe_logical_execution_target", select)
    monkeypatch.setattr(tool_bridge, "_skill_manager_for_context", local_manager)
    monkeypatch.setattr(f.manager, "run_tool", run)
    ref = f.issue_logical_ref()
    response = logical_call(f, ref, operation="value.write", key="semantic-then-local")
    assert response.status_code == 200, response.text
    assert phases == ["actor-and-effect", "semantic-route", "local-slot", "worker"]
    assert count_path(f).read_text() == "1"
    if release is not f.world.release:
        assert response.headers["X-AdaOS-Provider-Kind"] == "runtime_closure"
        assert response.headers["X-AdaOS-Release-Digest"] == release.release_digest

    revised = write_binding.instance.to_dict()
    revised.pop("schema")
    revised.pop("revision_digest")
    revised.update(revision=write_binding.instance.revision + 1, predecessor_digest=write_binding.instance.digest,
                   authority_epoch=write_binding.instance.authority_epoch + 1)
    revised.setdefault("tenant_ref", None)
    f.owner.identity_store.append(BindingInstance.create(**revised))
    with pytest.raises(CurrentCBSBindingUnavailable, match="binding_instance_changed"):
        f.owner.observe_current_binding(
            application_ref=f.admission["application_ref"], project_release_digest=f.plan.release.release_digest,
            capability_ref=CAP, operation_id="value.write",
        )
    stale = logical_call(f, ref, operation="value.write", key="after-native-binding-changed")
    assert stale.status_code == 503, stale.text
    assert stale.json()["detail"] == {"code": "binding_unavailable", "reason": "logical_operation_unavailable"}
    assert count_path(f).read_text() == "1"
    assert f.world.store.get_release_tool_interface(expectation, component_ref="skill:worker", tool_name="write") == interface


def test_actual_delegated_logical_call_preserves_actor_and_subject(logical_executor):
    f = logical_executor
    user = SubjectRef("user", "logical-guest")
    f.desktop_authority.share(DesktopPrincipal(SubjectRef("user", "owner")), "desktop", user)
    headers = {"X-AdaOS-Desktop-Credential": credential(f.desktop_authority, user)}
    grant = f.access.grant_access(f.world.app.application_id, release_digest=f.world.release.release_digest,
        subject_ref=user.ref(), application_roles=("operator",), issuer_ref="user:owner",
        idempotency_key="logical-delegated", constraints={"platform_role": "member"})
    ref = issue_modal(f.world, principal(user.id, "session-" + user.id)).ref
    response = logical_call(f, ref, headers=headers, args={"value": "delegated"})
    assert response.status_code == 200, response.text
    assert response.json()["result"]["value"] == "delegated"
    assert response.json()["result"]["caller"] == {"kind": "session", "id": "session-" + user.id}
    assert response.json()["invocation"]["application_id"] == f.world.app.application_id
    f.access.revoke_access(grant.grant_id, expected_revision=grant.revision, issuer_ref="user:owner")
    denied = logical_call(f, ref, headers=headers, args={"value": "revoked"})
    assert denied.status_code == 403, denied.text


def test_revocation_during_current_route_read_is_not_a_reusable_grant(logical_executor, monkeypatch):
    from adaos.services.applications import logical_invocation

    f = logical_executor
    ref = issue_modal(f.world).ref
    actual = logical_invocation.verify_current_logical_invocation

    def route_then_revoke(ctx, envelope):
        actual(ctx, envelope)
        f.access.revoke_access(f.grant.grant_id, expected_revision=f.grant.revision, issuer_ref="user:owner")
    monkeypatch.setattr(logical_invocation, "verify_current_logical_invocation", route_then_revoke)
    response = logical_call(f, ref, operation="value.write", key="revoke-during-route")
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["reason"] == "application_grant_set_changed"
    assert response.json()["detail"]["attempt"]["accepted"] is False
    assert not count_path(f).exists()


def test_member_authorization_binds_live_grant_route_and_connection(logical_executor, monkeypatch, tmp_path):
    import asyncio
    from uuid import uuid4

    from adaos.domain.invocation import InvocationAdmissionError, InvocationAttempt
    from adaos.services.applications.logical_invocation import observe_logical_execution_target
    from adaos.services.applications.member_invocation import (
        MEMBER_AUTHORIZATION_METHOD, MemberAuthorizationRequest, authorize_member_dispatch,
    )
    from adaos.services.distributed_runtime import service_invocation
    from adaos.services.distributed_runtime.executor_observation import observe_local_executor
    from adaos.services.policy.invocation import current_envelope
    from adaos.services.subnet import link_client

    f = logical_executor
    original = f.manager.run_tool
    observed = []

    def observe(*args, **kwargs):
        observed.append(current_envelope())
        return original(*args, **kwargs)

    monkeypatch.setattr(f.manager, "run_tool", observe)
    ref = issue_modal(f.world).ref
    admitted = logical_call(f, ref)
    assert admitted.status_code == 200, admitted.text
    source, = observed
    assert source.logical_target.node_ref == source.admitted_by
    drain(f)
    member_target, route = observe_logical_execution_target(f.ctx, source.application, source.logical_target.address,
        source.binding, expected_binding_digest=source.logical_target.binding_digest)
    assert route.selected is not None and route.selected.transport == "member"
    invocation_id = "inv:" + uuid4().hex
    envelope = replace(source, invocation_id=invocation_id, root_invocation_id=invocation_id,
        logical_target=member_target, created_at=time.time(), control=replace(source.control,
            idempotency_key="dispatched-member-authority", deadline_at=time.time() + 40))
    attempt = InvocationAttempt("attempt:" + uuid4().hex, invocation_id, 1, "node:member", "workspace", time.time())
    journal = InvocationJournal(f.world.state)
    assert journal.reserve(envelope, attempt, envelope.digest).owner
    link_ref = "member-link:" + "a" * 32
    request = MemberAuthorizationRequest(invocation_id, attempt.attempt_id, envelope.digest)
    assert MemberAuthorizationRequest.from_mapping(request.to_dict()) == request

    def authorize(node="member", link=link_ref):
        return authorize_member_dispatch(f.ctx, request, authenticated_member_id=node,
            member_link_ref=link, request_id="rpc_" + "a" * 32)

    with pytest.raises(InvocationAdmissionError, match="current_member_dispatch_required"):
        authorize()
    journal.record_member_dispatch(envelope, attempt.attempt_id, member_link_ref=link_ref)
    current = authorize()
    assert current["envelope_digest"] == envelope.digest
    assert (current["admitted_by"], current["executor_node_ref"]) == ("node:local", "node:member")
    assert journal.current(invocation_id).attempt.accepted_at is None

    receiver_state = tmp_path / "member-state"
    receiver_store = ProjectDeploymentStore(state_dir=receiver_state)
    activation = f.runtime.deployment_store.get_activation(member_target.activation_id)
    receiver_store.put_activation(activation)
    ActivationObservationIndex(receiver_store).rebuild()
    receiver = SimpleNamespace(config=SimpleNamespace(role="member", node_id="member"))
    monkeypatch.setattr(link_client, "get_ctx", lambda: receiver)

    def observe_receiver(probe, issuer):
        return observe_local_executor(probe, local_node_id="member", authenticated_issuer_node_id=issuer,
                                      store=receiver_store, manager=f.manager)

    monkeypatch.setattr(service_invocation, "_receiver_node_id", "member")
    monkeypatch.setattr(service_invocation, "_receiver_observer", observe_receiver)
    member = link_client.MemberLinkClient()
    member._hub_node_id = "local"
    member._hello_ack_at = member._connected_at = time.time()
    member._hello_ack_ok = True
    member._connected.set()
    witness = ("local", member._hello_ack_at, member._connected_at)
    socket = object()
    invalid_receipt = False
    replace_connection = False

    async def send(ws, message, *, lane):
        assert ws is socket and lane == "rpc_authorization"
        assert message["method"] == MEMBER_AUTHORIZATION_METHOD and message["params"] == request.to_dict()
        request_id = message["id"]
        result = authorize_member_dispatch(f.ctx, request, authenticated_member_id="member",
                                           member_link_ref=link_ref, request_id=request_id)
        replay = {**result, "request_id": "rpc_" + "f" * 32}
        member._receive_application_authorization(object(), {"id": request_id, "ok": True, "result": replay})
        assert not member._application_authorizations[request_id][1].done()
        if replace_connection:
            member._connected_at += 1
        member._receive_application_authorization(ws, {
            "id": request_id, "ok": True, "result": replay if invalid_receipt else result,
        })

    monkeypatch.setattr(member, "_send_ws_message", send)
    def check_dispatch():
        try:
            return asyncio.run(member._check_application_dispatch(socket, request.to_dict(), witness))
        finally:
            assert not member._application_authorizations

    checked = check_dispatch()
    assert checked["envelope_digest"] == envelope.digest and checked["execution_authority"] is False
    assert journal.current(invocation_id).attempt.accepted_at is None
    invalid_receipt = True
    with pytest.raises(InvocationAdmissionError, match="member_authorization_mismatch"):
        check_dispatch()
    invalid_receipt = False
    receiver_store.put_activation(replace(activation, status="draining"))
    with pytest.raises(InvocationAdmissionError, match="executor_activation_changed"):
        check_dispatch()
    receiver_store.put_activation(activation)
    replace_connection = True
    with pytest.raises(InvocationAdmissionError, match="member_dispatch_link_changed"):
        check_dispatch()

    with pytest.raises(InvocationAdmissionError, match="current_member_dispatch_required"):
        authorize(node="other")
    with pytest.raises(InvocationAdmissionError, match="current_member_dispatch_required"):
        authorize(link="member-link:" + "b" * 32)
    with monkeypatch.context() as member_context:
        member_context.setattr(f.ctx.config, "role", "member")
        with pytest.raises(InvocationAdmissionError, match="current_member_dispatch_required"):
            authorize()

    restore(f)
    with pytest.raises(InvocationAdmissionError, match="logical_member_route_changed"):
        authorize()
    f.access.revoke_access(f.grant.grant_id, expected_revision=f.grant.revision, issuer_ref="user:owner")
    with pytest.raises(InvocationAdmissionError, match="application_grant_set_changed"):
        authorize()
    assert len(observed) == 1
    assert not count_path(f).exists()


def test_old_admission_is_observable_but_not_an_operation_delivery(logical_executor, monkeypatch):
    f = logical_executor
    legacy = {k: v for k, v in f.admission.items() if k not in {"admission_digest", "skill_operation_deliveries"}}
    legacy["admission_digest"] = canonical_payload_digest(legacy)
    f.admission_service._put(legacy)
    f.owner.activate(admission=legacy, release_plan=f.plan, application_id=f.world.app.application_id,
        idempotency_key="fixture-legacy-operation-delivery", actor_ref="user:owner")
    active = f.owner.observe_current_binding(
        application_ref="application:" + f.world.app.application_id,
        project_release_digest=f.plan.release.release_digest, capability_ref=CAP, operation_id="value.read",
    )
    assert active.operation_entry_point is None
    ref = issue_modal(f.world).ref
    monkeypatch.setattr(f.runtime.store, "get_group", lambda *_: pytest.fail("old admission inferred a route"))
    response = logical_call(f, ref)
    assert response.status_code == 503 and response.json()["detail"]["reason"] == "logical_operation_delivery_unavailable"


def test_old_authored_delivery_without_prepared_policy_still_requires_exact_local_slot(logical_executor, monkeypatch):
    f = logical_executor
    legacy = {key: value for key, value in f.admission.items() if key != "admission_digest"}
    legacy["skill_operation_deliveries"] = [
        {key: value for key, value in item.items() if key != "policy_contracts"}
        for item in legacy["skill_operation_deliveries"]
    ]
    legacy["admission_digest"] = canonical_payload_digest(legacy)
    f.admission_service._put(legacy)
    f.owner.activate(admission=legacy, release_plan=f.plan, application_id=f.world.app.application_id,
        idempotency_key="fixture-legacy-map-without-policy", actor_ref="user:owner")
    active = f.owner.observe_current_binding(
        application_ref=f.active.application_ref, project_release_digest=f.plan.release.release_digest,
        capability_ref=CAP, operation_id="value.read",
    )
    assert active.operation_tool == "read" and active.operation_policy is None
    ref = issue_modal(f.world).ref
    response = logical_call(f, ref, args={"value": 4})
    assert response.status_code == 200, response.text
    assert response.json()["result"]["value"] == 4
    monkeypatch.setattr(f.manager, "observe_active_runtime", lambda *_: ({}, {}))
    unavailable = logical_call(f, ref)
    assert unavailable.status_code == 503, unavailable.text
    assert unavailable.json()["detail"]["reason"] == "resolved_manifest_unavailable"


def test_remote_only_and_route_change_before_actual_acceptance_never_execute(logical_executor, monkeypatch):
    f = logical_executor
    ref = issue_modal(f.world).ref
    actual = f.manager.run_tool

    def drain_before_worker(*args, **kwargs):
        drain(f)
        return actual(*args, **kwargs)
    monkeypatch.setattr(f.manager, "run_tool", drain_before_worker)
    response = logical_call(f, ref, operation="value.write", key="route-before-acceptance")
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["reason"] == "logical_remote_invocation_not_qualified"
    assert response.json()["detail"]["attempt"]["accepted"] is False
    assert not count_path(f).exists()
    async def no_local_manager(_):
        pytest.fail("remote-only placement opened a local executor")
    monkeypatch.setattr(tool_bridge, "_skill_manager_for_context", no_local_manager)
    monkeypatch.setattr(InvocationJournal, "reserve", lambda *_: pytest.fail("remote-only placement reserved an attempt"))
    remote_only = logical_call(f, ref, operation="value.write", key="remote-only")
    assert remote_only.status_code == 503
    assert remote_only.json()["detail"]["reason"] == "logical_remote_invocation_not_qualified"
    assert "attempt" not in remote_only.json()["detail"]
    resolved_remote = logical_call(f, ref, operation="value.write", group=None, key="resolved-remote-only")
    assert resolved_remote.status_code == 503
    assert resolved_remote.json()["detail"]["reason"] == "logical_remote_invocation_not_qualified"
    assert not count_path(f).exists()


def test_incompatible_member_execution_protocol_is_reported_before_dispatch(logical_executor, monkeypatch):
    from adaos.services.subnet import link_manager

    f = logical_executor
    drain(f)
    monkeypatch.setattr(link_manager, "_HUB_MANAGER", None)
    manager = link_manager.get_hub_link_manager()
    manager._links["member"] = SimpleNamespace(application_execution_version=None, identity_verifier=None)
    monkeypatch.setattr(manager, "rpc_call_sync", lambda *_, **__: pytest.fail("incompatible Member received an RPC"))
    monkeypatch.setattr(InvocationJournal, "reserve", lambda *_: pytest.fail("incompatible route reserved an attempt"))

    response = logical_call(f, issue_modal(f.world).ref, operation="value.write", key="legacy-member")
    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "binding_unavailable"
    assert detail["reason"] == "member_execution_protocol_unavailable"
    assert "attempt" not in detail
    assert not count_path(f).exists()


def test_route_change_after_durable_acceptance_is_unknown_and_never_replayed(logical_executor, monkeypatch):
    f = logical_executor
    ref = issue_modal(f.world).ref
    actual = InvocationJournal.accept

    def accept_then_drain(journal, *args, **kwargs):
        actual(journal, *args, **kwargs)
        drain(f)
    monkeypatch.setattr(InvocationJournal, "accept", accept_then_drain)
    response = logical_call(f, ref, operation="value.write", key="route-after-acceptance")
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "outcome_unknown" and detail["attempt"]["accepted"] is True
    assert not count_path(f).exists()
    status = f.client.post("/api/node/yjs/webspaces/desktop/invocations/observe", headers=owner_headers(),
                           json={"idempotency_key": "route-after-acceptance"})
    assert status.status_code == 200, status.text
    assert status.json()["status"] == "outcome_unknown"
    assert status.json()["invocation"]["logical_target"]["operation_id"] == "value.write"
    restore(f)
    repeated = logical_call(f, ref, operation="value.write", key="route-after-acceptance")
    assert repeated.status_code == 409, repeated.text
    assert repeated.json()["detail"]["code"] == "outcome_unknown"
    assert repeated.json()["detail"]["invocation_id"] == detail["invocation_id"]
    assert not count_path(f).exists()


@pytest.mark.parametrize("world", [True], indirect=True)
def test_invalid_logical_output_after_real_effect_is_not_retried(logical_executor):
    f = logical_executor
    ref = issue_modal(f.world).ref
    response = logical_call(f, ref, operation="value.write", args={"value": "fixture"}, key="bad-output")
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "outcome_unknown"
    assert response.json()["detail"]["attempt"]["accepted"] is True
    assert count_path(f).read_text() == "1"
    repeated = logical_call(f, ref, operation="value.write", args={"value": "fixture"}, key="bad-output")
    assert repeated.status_code == 409 and repeated.json()["detail"]["code"] == "outcome_unknown"
    assert count_path(f).read_text() == "1"
