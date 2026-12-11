"""Joined local logical address -> actual native CBS -> IIA -> real handler.

The test topology has two independently registered eligible placements. Only
the local worker is an executor in this profile; member invocation is never
simulated by the legacy physical adapter.
"""
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from adaos.apps.api import tool_bridge
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.capability_binding_state import ApplicationRequirement
from adaos.domain.distributed_runtime import ServiceDefinition, ServiceGroup, ServiceInstance
from adaos.domain.invocation import InvocationEnvelope
from adaos.domain.personalization_access import SubjectRef
from adaos.domain.project_deployment import ComponentActivation, ComponentPlacementPolicy, ProjectDeployment
from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionService
from adaos.services.applications.cbs_activation import NativeApplicationCBSActivationService
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
from adaos.services.artifact_pipeline.releases import ReleasePlan
from adaos.services.desktop_access import DesktopPrincipal
from adaos.services.distributed_runtime import runtime as runtime_module
from adaos.services.distributed_runtime.logical_service import logical_service_binding
from adaos.services.distributed_runtime.relation_observation import ServiceInstanceObservationIndex
from adaos.services.distributed_runtime.runtime import DistributedRuntime
from adaos.services.distributed_runtime.store import DistributedRuntimeStore
from adaos.services.invocation_journal import InvocationJournal
from adaos.services.policy.invocation import current_envelope
from adaos.services.project_deployment.activation_observation import ActivationObservationIndex
from adaos.services.project_deployment.inventory import SnapshotNodeInventoryProvider
from adaos.services.project_deployment.store import ProjectDeploymentStore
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
    return build_invocation_world(tmp_path, logical_operations=True,
                                  invalid_logical_output=getattr(request, "param", False))


@pytest.fixture
def logical_executor(executor, monkeypatch):
    state = executor.world.state
    project = executor.world.release.project_release
    plan = ReleasePlan(project, project.components, (), {})
    target = {"profile_ref": "profile:local/default", "allowed_modes": ["production"]}
    requirement = ApplicationRequirement.create(
        requirement_ref=REQ, capability_ref=CAP, contract_range="^1.0.0",
        environment_target=target,
        policy_constraints={"locality": "remote_allowed", "privacy": "application-declared", "required_authorities": []},
        evidence_threshold={"required_claim_kinds": ["capability_conformance"], "allow_stale": False},
    ).to_dict()
    compilation = {
        "application_ref": "application:" + executor.world.app.application_id,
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
        release_plan=plan, package_store=packages, workspace_ref="workspace:home",
    )
    owner = NativeApplicationCBSActivationService(state, executor.ctx.paths.workspace_dir(), packages, now=clock)
    activation = owner.activate(
        admission=admission, release_plan=plan, application_id=executor.world.app.application_id,
        idempotency_key="fixture-logical-activation", actor_ref="user:owner",
    )
    active = owner.observe_current_binding(
        application_ref=compilation["application_ref"], project_release_digest=project.release_digest,
        capability_ref=CAP, operation_id="value.read",
    )
    assert active.operation_entry_point == "worker.read"
    assert activation.activation.status == "completed"
    link = logical_service_binding(active)
    deployments = ProjectDeploymentStore(state_dir=state)
    desired = ProjectDeployment(
        deployment_id="fixture-worker-deployment", project_ref="project:" + project.project_id,
        release_digest=project.release_digest, subnet_id="home", revision=1,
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
    local = replace(_node("local"), observed_at=clock().isoformat())
    remote = {"node_id": "member", "connected": True,
        "node_snapshot": {"node_id": "member", "subnet_id": "home", "ready": True,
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
        compatible_components=(active.package.key,), provided_contracts=(CAP,),
        topology_mode="multi_instance", protocol_version="1", required_capabilities=("project.activate",),
    ), principal=_principal())
    runtime.define_group(ServiceGroup(
        group_id=GROUP, definition_id=definition.definition_id, definition_version=definition.version,
        desired_generation=1, desired_instances=2, authority_policy="none",
        placement={"max_instances_per_node": 1}, linked_datasets=(),
        route_policy={"logical_binding": link.to_dict()}, desired_revision=1,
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
    monkeypatch.setattr(runtime_module, "_runtime", runtime)

    def forbid(*args, **kwargs):
        pytest.fail("logical call must not scan owner inventory or use the legacy instance executor")
    monkeypatch.setattr(DistributedRuntime, "invoke_instance", forbid)
    monkeypatch.setattr(runtime.store, "iter_authoritative_instances", forbid)
    monkeypatch.setattr(deployments, "iter_authoritative_activations", forbid)
    monkeypatch.setattr(inventory, "snapshot_provider", forbid)
    executor.runtime = runtime
    executor.owner = owner
    executor.active = active
    executor.admission = admission
    executor.admission_service = admission_service
    executor.plan = plan
    return executor


def logical_body(ref, *, operation="value.read", args=None, key=None, group=GROUP, context=None):
    return {
        "schema": "adaos.invocation.capability_call.v1", "group_id": group,
        "capability_ref": CAP, "operation_id": operation, "invocation_context_ref": ref,
        "context": {"webspace_id": "desktop", **(context or {})},
        "arguments": args or {}, "request_id": key, "idempotency_key": key,
        "intent": "mutation" if operation == "value.write" else "read", "timeout": 30,
    }


def logical_call(executor, ref, *, headers=None, **kwargs):
    return executor.client.post("/api/tools/invoke-capability", headers=headers or owner_headers(),
                                json=logical_body(ref, **kwargs))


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
    monkeypatch.setattr(f.runtime.store, "get_group", lambda *_: pytest.fail("denied actor consulted topology"))
    denied = logical_call(f, ref, operation="value.write", key="denied-logical")
    assert denied.status_code == 403, denied.text
    assert not count_path(f).exists()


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
    remote_only = logical_call(f, ref, operation="value.write", key="remote-only")
    assert remote_only.status_code == 503
    assert remote_only.json()["detail"]["reason"] == "logical_remote_invocation_not_qualified"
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
