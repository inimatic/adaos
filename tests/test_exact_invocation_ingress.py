"""Joined local vertical slice: real owner stores, slot, handler, HTTP and SDK."""
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
import json
from pathlib import Path
import sys
import time
import threading
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from adaos.apps.api import tool_bridge
from adaos.apps.api.auth import require_tool_caller
from adaos.apps.api.invocation_context import CONTEXT_HEADER, WEBSPACE_HEADER
from adaos.domain.application import ApplicationRelease
from adaos.domain.artifact_release import (
    DependencyBinding, ResolvedDependency, WorkspaceLock, WorkspaceSlot, sha256_digest,
)
from adaos.domain.personalization_access import SubjectRef
from adaos.services.agent_context import get_ctx
from adaos.services.applications import ApplicationAccessService, ApplicationService
from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
from adaos.services.artifact_pipeline import ContentAddressedPackageStore
from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.desktop_access import DesktopPrincipal
from adaos.services.scenario.webspace_runtime import canonical_materialization_identity
from adaos.services.skill.manager import SkillManager
from adaos.services.skill.runtime_env import SkillRuntimeEnvironment
from adaos.services.yjs import projection_convergence as convergence
from test_application_registry_navigation import application, installation, release, selection
from test_desktop_access_ingress import authority as desktop_authority, credential
from test_invocation_context import (
    world, isolated_projection, issue_modal, operation_profile, operation_roles, principal,
)


def prepare_worker_slot(manager, package, state):
    env = SkillRuntimeEnvironment(skills_root=manager.ctx.paths.skills_dir(), skill_name="worker")
    env.prepare_version(package.version, activate_slot="A")
    slot = env.build_slot_paths(package.version, "A")
    source = slot.src_dir / "skills" / "worker"
    ContentAddressedPackageStore(state / "artifact_pipeline/packages").materialize(package.digest, source)
    manifest = manager._load_manifest(source)
    resolved = manager._enrich_manifest(
        manifest=manifest, slot=slot, interpreter=Path(sys.executable), python_paths=[],
        defaults=manager._policy_defaults(), policy_overrides=manager._policy_overrides(), skill_dir=source,
    )
    manager._write_resolved_manifest(slot, resolved)
    metadata = env.read_version_metadata(package.version)
    metadata.setdefault("slots", {})["A"] = {
        "version": package.version, "resolved_manifest": str(slot.resolved_manifest),
        "package_digest": package.digest, "package_manifest_digest": package.manifest_digest,
        "source_manifest_digest": sha256_digest((source / "skill.yaml").read_bytes()),
    }
    env.write_version_metadata(package.version, metadata)
    env.active_version_marker().write_text(package.version, encoding="utf-8")
    env.set_active_slot(package.version, "A")
    assert manager.runtime_status("worker")["package_digest"] == package.digest
    return env, slot, resolved


@pytest.fixture
def executor(world, desktop_authority, monkeypatch):
    from adaos.services.scenario import webspace_runtime
    from adaos.services.workspaces import index

    ctx = get_ctx()
    ctx.authority_state_dir = world.state
    ctx.config = SimpleNamespace(node_id="local", role="hub")
    monkeypatch.setattr(index, "get_workspace_kind", lambda _webspace: "workspace")
    monkeypatch.setattr(tool_bridge, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge, "invocation_context_service", lambda _ctx: world.service)
    monkeypatch.setattr(tool_bridge, "_TOOL_CALL_IDEMPOTENCY_CACHE", {})
    manager = SkillManager(git=ctx.git, paths=ctx.paths, caps=ctx.caps, settings=ctx.settings, bus=ctx.bus)
    package = world.release.project_release.components[0]
    env, slot, resolved = prepare_worker_slot(manager, package, world.state)

    async def actual_manager(_ctx):
        return manager
    monkeypatch.setattr(tool_bridge, "_skill_manager_for_context", actual_manager)
    # Reset only this test's addressed task record, not the global runtime.
    tasks = webspace_runtime._RUNTIME.tasks
    group = tasks.WEBSPACE_REBUILD_STATUS
    previous = tasks.pop_record(group, "desktop", None)
    tasks.put_record(group, "desktop", {"status": "ready", "pending": False})
    access = ApplicationAccessService(ApplicationService(world.store))
    grant = access.grant_access(
        world.app.application_id, release_digest=world.release.release_digest, subject_ref="user:owner",
        application_roles=tuple(role.role_id for role in world.release.application_roles),
        issuer_ref="user:owner", idempotency_key="owner-operation",
        constraints={"platform_role": "owner"},
    )
    app = FastAPI()
    app.dependency_overrides[get_ctx] = lambda: ctx
    from adaos.apps.api.application_access import permissions_router
    from adaos.apps.api.attachment_playback import router as attachment_playback_router

    app.include_router(permissions_router, prefix="/api/node")
    app.include_router(attachment_playback_router, prefix="/api")
    app.add_api_route("/api/tools/call", tool_bridge.call_tool, methods=["POST"],
                      dependencies=[Depends(require_tool_caller)])
    app.add_api_route("/api/tools/invoke-capability", tool_bridge._http_invoke_capability, methods=["POST"],
                      dependencies=[Depends(require_tool_caller)])
    app.add_api_route("/api/tools/{skill_name}/{upload_tool}/attachments",
                      tool_bridge.upload_tool_attachment, methods=["PUT"], dependencies=[Depends(require_tool_caller)])
    app.add_api_route("/api/tools/{skill_name}/{read_tool}/attachments/{logical_name}/{digest}/{filename}",
                      tool_bridge.download_tool_attachment, methods=["GET"], dependencies=[Depends(require_tool_caller)])
    from adaos.apps.api.desktop_access import require_desktop_caller
    from adaos.apps.api.node_api import (
        node_yjs_webspace_invocation_observe, node_yjs_webspace_invocation_cancel,
        node_yjs_webspace_invocation_reconcile,
    )
    app.add_api_route("/api/node/yjs/webspaces/{webspace_id}/invocations/observe",
                      node_yjs_webspace_invocation_observe, methods=["POST"], dependencies=[Depends(require_desktop_caller)])
    app.add_api_route("/api/node/yjs/webspaces/{webspace_id}/invocations/cancel",
                      node_yjs_webspace_invocation_cancel, methods=["POST"], dependencies=[Depends(require_desktop_caller)])
    app.add_api_route("/api/node/yjs/webspaces/{webspace_id}/invocations/reconcile",
                      node_yjs_webspace_invocation_reconcile, methods=["POST"], dependencies=[Depends(require_desktop_caller)])
    with TestClient(app) as client:
        yield SimpleNamespace(
            world=world, ctx=ctx, manager=manager, env=env, slot=slot, resolved=resolved,
            access=access, grant=grant, client=client, desktop_authority=desktop_authority,
        )
    if previous is None:
        tasks.pop_record(group, "desktop", None)
    else:
        tasks.put_record(group, "desktop", previous)


def owner_headers():
    return {"X-AdaOS-Token": "owner-node-secret"}


def call(executor, ref, *, tool="read", args=None, request_id=None, timeout=30, headers=None, context=None):
    return executor.client.post("/api/tools/call", headers=headers or owner_headers(), json={
        "tool": f"worker:{tool}", "arguments": args or {}, "invocation_context_ref": ref,
        "context": {"webspace_id": "desktop", **(context or {})},
        "request_id": request_id, "idempotency_key": request_id, "timeout": timeout,
        "intent": "read" if tool in {"read", "read_attachment"} else "mutation",
    })


def no_discovery(*args, **kwargs):
    pytest.fail("exact launch must not reconstruct authority through legacy discovery")


def test_actual_json_handler_observes_same_application_and_envelope(executor, monkeypatch):
    from adaos.services.applications import runtime_selection
    from adaos.services.applications.access_management import ApplicationAccessManagementService
    from adaos.services.policy import invocation as invocation_policy

    monkeypatch.setattr(invocation_policy, "_COMPATIBILITY_COUNTS", {})
    ref = issue_modal(executor.world).ref
    monkeypatch.setattr(runtime_selection, "selected_trial", no_discovery)
    monkeypatch.setattr(ApplicationAccessManagementService, "resolve_runtime_context", no_discovery)
    result = call(executor, ref, args={"value": 5})
    assert result.status_code == 200, result.text
    value = result.json()
    assert value["result"]["value"] == 5
    assert value["result"]["application"] == "modal-app"
    assert value["result"]["provider"] == "modal-app"
    assert value["result"]["invocation_id"] == value["invocation"]["invocation_id"]
    assert value["result"]["modal_ref"] == executor.world.surface.modal_id
    assert value["attempt"]["accepted"] and value["attempt"]["outcome"] == "completed"
    assert result.headers["X-AdaOS-Release-Digest"] == executor.world.release.release_digest
    assert call(executor, "invalid-reference").status_code == 409
    assert call(executor, ref, context={"application_id": "desktop-host"}).status_code == 403
    assert invocation_policy.tool_compatibility_snapshot()["counts"] == []


def test_exact_read_prepares_keyed_reservation_in_one_response_worker(executor, monkeypatch):
    from adaos.apps.api import response_work

    batch = ContextVar("observed_response_work_batch", default=None)
    observed = []
    run_response_work = response_work.run_response_work
    fingerprint = tool_bridge._exact_idempotency_fingerprint
    reserve = tool_bridge._tool_call_idempotency_begin

    async def observe_batch(function, *args, **kwargs):
        token = batch.set(object())
        try:
            return await run_response_work(function, *args, **kwargs)
        finally:
            batch.reset(token)

    def observe_fingerprint(*args, **kwargs):
        observed.append(("fingerprint", batch.get()))
        return fingerprint(*args, **kwargs)

    def observe_reservation(*args, **kwargs):
        observed.append(("reserve", batch.get()))
        return reserve(*args, **kwargs)

    monkeypatch.setattr(response_work, "run_response_work", observe_batch)
    monkeypatch.setattr(tool_bridge, "_exact_idempotency_fingerprint", observe_fingerprint)
    monkeypatch.setattr(tool_bridge, "_tool_call_idempotency_begin", observe_reservation)

    ref = issue_modal(executor.world).ref
    unkeyed = call(executor, ref, args={"value": 5})
    assert unkeyed.status_code == 200 and unkeyed.json()["attempt"]["accepted"]
    assert not observed

    keyed = call(executor, ref, args={"value": 5}, request_id="read-response-worker")
    assert keyed.status_code == 200 and keyed.json()["result"]["value"] == 5
    assert keyed.headers["X-AdaOS-Idempotency-Key"] == "read-response-worker"
    assert [operation for operation, _ in observed] == ["fingerprint", "reserve"]
    assert observed[0][1] is not None and observed[0][1] is observed[1][1]
    timings = {name: float(value) for name, value in
               (part.split(";dur=", 1) for part in keyed.headers["Server-Timing"].split(", "))}
    assert timings["invocation-setup"] >= 0
    assert all(timings[stage] >= 0 for stage in ("dispatch-queue", "local-execution", "result-settlement"))
    assert sum(timings[stage] for stage in ("dispatch-queue", "local-execution", "result-settlement")) == pytest.approx(
        timings["skill-dispatch"], abs=0.2,
    )


def test_exact_production_read_reuses_workspace_classification_at_ingress(executor, monkeypatch):
    from adaos.services.workspaces import index

    ref = issue_modal(executor.world).ref
    reads = {"kind": 0, "exists": 0, "preview": 0}
    workspace_kind = "workspace"
    workspace_exists = index.workspace_exists
    preview_binding = tool_bridge._verified_preview_data_binding

    def observe_kind(webspace_id):
        assert webspace_id == "desktop"
        reads["kind"] += 1
        return workspace_kind

    def observe_exists(webspace_id):
        reads["exists"] += 1
        return workspace_exists(webspace_id)

    def observe_preview(**kwargs):
        reads["preview"] += 1
        return preview_binding(**kwargs)

    monkeypatch.setattr(index, "get_workspace_kind", observe_kind)
    monkeypatch.setattr(index, "workspace_exists", observe_exists)
    monkeypatch.setattr(tool_bridge, "_verified_preview_data_binding", observe_preview)

    result = call(executor, ref, args={"value": 5})
    assert result.status_code == 200, result.text
    assert result.json()["result"]["value"] == 5
    # The worker independently checks current attachment before dispatch.
    assert reads == {"kind": 1, "exists": 1, "preview": 0}

    for workspace_kind in (None, "dev"):
        refused = call(executor, ref)
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"]["reason"] == "launch_cannot_execute_dev"


def test_actual_toolcall_adapter_consumes_the_normalized_request_contract(executor, monkeypatch):
    from adaos.domain.invocation import InvocationRequest
    from adaos.domain.artifact_release import canonical_payload_digest

    actual = InvocationRequest.bind
    requests = []

    def observed(_cls, **values):
        normalized = actual(**values)
        requests.append(normalized)
        return normalized

    monkeypatch.setattr(InvocationRequest, "bind", classmethod(observed))
    ref = issue_modal(executor.world).ref
    result = call(executor, ref, args={"value": "Тест"}, request_id="req:local-contract")
    assert result.status_code == 200, result.text
    assert len(requests) == 1
    contract = requests[0]
    assert contract.operation_ref == "tool:worker:read"
    assert contract.webspace_id == "desktop"
    assert contract.input_digest == canonical_payload_digest({"value": "Тест"})
    assert contract.request_id == "req:local-contract"
    assert ref not in repr(contract)
    assert call(executor, ref, context={"projection_generation": 7}).status_code == 403


def test_unverified_browser_identity_is_rejected_before_argument_canonicalization(executor, monkeypatch):
    from adaos.domain.invocation import InvocationRequest

    def forbidden_bind(*_args, **_kwargs):
        pytest.fail("unverified caller reached bounded argument canonicalization")

    monkeypatch.setattr(InvocationRequest, "bind", classmethod(forbidden_bind))
    ref = issue_modal(executor.world).ref
    result = call(
        executor, ref, args={"value": "must-not-be-hashed"},
        headers={"X-AdaOS-Desktop-Credential": "invalid-credential"},
    )
    assert result.status_code in {401, 403}, result.text


def test_sdk_does_not_expand_admitted_read_to_ambient_write(executor):
    ref = issue_modal(executor.world).ref
    # The fixture grant contains both permissions. This operation was
    # admitted only for read, so a downstream permission check must not
    # substitute the owner-wide write authority.
    refused = call(executor, ref, args={"require_other": True})
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "not_authorized"
    assert not (executor.ctx.paths.state_dir() / "fixture-write-count.txt").exists()


def test_shared_provider_placement_does_not_replace_caller_authority(executor, monkeypatch):
    world = executor.world
    # Provider is no longer placed on the invoking Desktop; its one current
    # edition still supplies the exact package required by this Application.
    ApplicationRuntimeChannel(world.state, world.app.application_id).retire()
    world.store.save_runtime_selection(selection(world.release, room="provider-room", trial=False),
                                       expected_revision=0)
    package = world.release.project_release.components[0]
    profile = operation_profile()
    app = application("consumer", "consumer-page")
    candidate = release(app, "consumer-page", dependencies=(
        ResolvedDependency("skill", "worker", package.version, package.digest),
    ))
    project = replace(candidate.project_release, permissions=profile.flat_permissions, release_digest=None).seal()
    value = replace(candidate, project_release=project, permission_profile=profile,
                    application_roles=operation_roles(profile))
    world.store.save_application(app, expected_revision=0)
    world.store.put_release(value)
    world.store.save_installation(installation(value), expected_revision=0)
    world.store.save_runtime_selection(selection(value, trial=False), expected_revision=0)
    executor.access.grant_access(
        app.application_id, release_digest=value.release_digest, subject_ref="user:owner",
        application_roles=("operator",), issuer_ref="user:owner", idempotency_key="consumer-operation",
        constraints={"platform_role": "owner"},
    )
    # Only the consumer's grant is relevant. A provider-owner grant does not
    # become the invoking Application's permission ceiling.
    executor.access.revoke_access(executor.grant.grant_id, expected_revision=executor.grant.revision,
                                  issuer_ref="user:owner")
    identity = canonical_materialization_identity(
        webspace_id="desktop", scenario_id="consumer-page", user_id="guest",
        application_id=app.application_id, application_release_digest=value.release_digest,
    )
    convergence.publish("desktop", {
        "scenario_id": "consumer-page", "generation": "consumer-generation",
        "payload_hash": "consumer-payload", "complete": True, "identity": identity,
    }, launch_surfaces=[])
    ref = world.service.issue(principal(), webspace_id="desktop", generation="consumer-generation",
                              scenario_id="consumer-page").ref
    result = call(executor, ref)
    assert result.status_code == 200, result.text
    assert result.json()["result"]["application"] == "consumer"
    assert result.json()["result"]["provider"] == "modal-app"
    assert result.headers["X-AdaOS-Release-Digest"] == value.release_digest
    assert result.headers["X-AdaOS-Provider-Release-Digest"] == world.release.release_digest


def closure_consumer(executor, *, trial=False):
    """Actual selected host and committed physical package binding."""
    world = executor.world
    package = world.release.project_release.components[0]
    profile = operation_profile()
    app = application("closure-consumer", "closure-page")
    candidate = release(app, "closure-page", dependencies=(
        ResolvedDependency("skill", "worker", package.version, package.digest),
    ))
    project = replace(candidate.project_release, permissions=profile.flat_permissions, release_digest=None).seal()
    value = replace(candidate, project_release=project, permission_profile=profile,
                    application_roles=operation_roles(profile))
    world.store.save_application(app, expected_revision=0)
    world.store.put_release(value)
    if not trial:
        world.store.save_installation(installation(value), expected_revision=0)
    lock = WorkspaceLock(
        lock_revision=1, updated_at="2026-12-08T00:00:00Z",
        slots=(WorkspaceSlot("closure-consumer", project.project_id, project.version, project.release_digest),),
        components=(*project.components, package),
        bindings=(DependencyBinding("scenario:closure-page", package.key, package.digest),),
    )
    root = Path(executor.ctx.paths.workspace_dir())
    if trial:
        from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore, trial_workspace_root

        root = trial_workspace_root(root, value.accepted_candidate_id)
        atomic_write_json(root / ".adaos/releases" / (project.release_digest.split(":")[1] + ".json"), project.to_dict())
        TrialActivationStore(world.state / "artifact_pipeline/trial-activations").save({
            "schema": "adaos.trial.activation.v1", "status": "active", "data_mode": "empty",
            "candidate_ref": {"candidate_id": value.accepted_candidate_id, "release_digest": value.release_digest},
            "runtime_binding": {"authority": "immutable_candidate", "kind": "isolated_trial_workspace",
                                "path": str(root), "workspace_lock_digest": lock.to_dict()["lock_digest"]},
            "package_refs": [p.to_dict() for p in lock.components],
        })
    atomic_write_json(root / ".adaos/workspace.lock.json", lock.to_dict())
    world.store.save_runtime_selection(selection(value, trial=trial), expected_revision=0)
    executor.access.grant_access(
        app.application_id, release_digest=value.release_digest, subject_ref="user:owner",
        application_roles=("operator",), issuer_ref="user:owner", idempotency_key="closure-operation",
        constraints={"platform_role": "owner", "runtime_root_ref": f"trial:{value.accepted_candidate_id}" if trial else "workspace"},
    )
    identity = canonical_materialization_identity(
        webspace_id="desktop", scenario_id="closure-page", user_id="guest",
        application_id=app.application_id, application_release_digest=value.release_digest,
    )
    convergence.publish("desktop", {
        "scenario_id": "closure-page", "generation": "closure-generation",
        "payload_hash": "closure-payload", "complete": True, "identity": identity,
    }, launch_surfaces=[])
    ref = world.service.issue(principal(), webspace_id="desktop", generation="closure-generation",
                              scenario_id="closure-page").ref
    return value, package, lock, root, ref


def test_unplaced_committed_dependency_executes_without_a_provider_application(executor, monkeypatch):
    world = executor.world
    ApplicationRuntimeChannel(world.state, world.app.application_id).retire()
    value, package, lock, root, ref = closure_consumer(executor)
    monkeypatch.setattr(world.service.authority.navigation, "component_candidates", no_discovery)
    reached = call(executor, ref, tool="read", args={"value": "closure"})
    assert reached.status_code == 200, reached.text
    assert reached.json()["result"]["application"] == value.application_id
    assert reached.json()["result"]["provider"] is None
    assert reached.headers["X-AdaOS-Provider-Kind"] == "runtime_closure"
    assert reached.headers["X-AdaOS-Package-Digest"] == package.digest
    assert "X-AdaOS-Provider-Release-Digest" not in reached.headers
    # An unchanged package in a slot is insufficient after its actual
    # dependency relation was removed, even with a still-valid launch ref.
    atomic_write_json(root / ".adaos/workspace.lock.json", replace(
        lock, lock_revision=2, previous_lock_revision=1, bindings=(),
    ).to_dict())
    denied = call(executor, ref, tool="write", request_id="unbound")
    assert denied.status_code == 503, denied.text
    assert denied.json()["detail"]["reason"] == "runtime_closure_dependency_unbound"
    assert not (executor.ctx.paths.state_dir() / "fixture-write-count.txt").exists()


def test_trial_dependency_executes_its_own_isolated_copy_not_selected_workspace_provider(executor, monkeypatch):
    from adaos.adapters.fs.path_provider import PathProvider
    from adaos.services.applications.trial_runtime import NativeTrialRuntime
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

    # The real native executor uses the owner's state and canonical paths.
    # The fixture owner separates its private Application records only;
    # align that state for the actual Candidate resolver.
    state = executor.world.state

    class OwnerPaths(PathProvider):
        def state_dir(self):
            return state

    executor.ctx.paths = OwnerPaths(executor.ctx.settings)
    executor.ctx.paths.ctx = executor.ctx
    value, package, lock, root, ref = closure_consumer(executor, trial=True)
    runtime = NativeTrialRuntime.resolve(executor.ctx, value.accepted_candidate_id, value.release_digest)
    manager = runtime.manager()
    prepare_worker_slot(manager, package, state)
    monkeypatch.setattr(tool_bridge, "_skill_manager_for_context", no_discovery)
    monkeypatch.setattr(executor.world.service.authority.navigation, "component_candidates", no_discovery)
    answer = call(executor, ref, tool="write", args={"value": "trial"}, request_id="trial-bound")
    assert answer.status_code == 200, answer.text
    assert answer.headers["X-AdaOS-Runtime-Source"] == "trial"
    assert answer.headers["X-AdaOS-Provider-Kind"] == "runtime_closure"
    assert answer.headers["X-AdaOS-Package-Digest"] == package.digest
    assert (manager.ctx.paths.state_dir() / "fixture-write-count.txt").read_text() == "1"
    assert not (state / "fixture-write-count.txt").exists()
    # A still-selected Stable provider cannot rescue an expired isolated Trial.
    TrialActivationStore(state / "artifact_pipeline/trial-activations").update(
        value.accepted_candidate_id, expires_at="2000-01-01T00:00:00Z",
    )
    denied = call(executor, ref, tool="write", request_id="after-expiry")
    assert denied.status_code in {403, 409}, denied.text
    assert (manager.ctx.paths.state_dir() / "fixture-write-count.txt").read_text() == "1"


def test_idempotent_result_cannot_bypass_current_revoked_grant(executor):
    ref = issue_modal(executor.world).ref
    first = call(executor, ref, tool="write", args={"value": "one"}, request_id="write-once")
    assert first.status_code == 200, first.text
    renewed = issue_modal(executor.world).ref
    repeated = call(executor, renewed, tool="write", args={"value": "one"}, request_id="write-once")
    assert repeated.status_code == 200, repeated.text
    assert repeated.headers["X-AdaOS-Idempotency-Replay"] == "1"
    assert repeated.json()["invocation"] == first.json()["invocation"]
    assert repeated.json()["result"]["count"] == 1
    conflict = call(executor, renewed, tool="write", args={"value": "different"}, request_id="write-once")
    assert conflict.status_code == 409 and conflict.json()["detail"]["code"] == "idempotency_conflict"
    executor.access.revoke_access(executor.grant.grant_id, expected_revision=executor.grant.revision,
                                  issuer_ref="user:owner")
    denied = call(executor, renewed, tool="write", args={"value": "one"}, request_id="write-once")
    assert denied.status_code == 403
    assert (executor.ctx.paths.state_dir() / "fixture-write-count.txt").read_text() == "1"


@pytest.mark.parametrize("world", [True], indirect=True)
@pytest.mark.parametrize("revoke", [False, True])
def test_exact_continuation_reconciles_without_browser_and_rechecks_grant(executor, monkeypatch, revoke):
    import anyio
    from adaos.services import tool_continuations
    from adaos.services.invocation_journal import InvocationJournal
    from adaos.services.scenario import webspace_runtime

    initial = call(executor, issue_modal(executor.world).ref, tool="recover",
                   args={"value": "immutable"}, request_id="resume-fixture")
    assert initial.status_code == 200, initial.text
    result = initial.json()
    continuation_id = result["result"]["id"]
    path = tool_continuations._database(executor.ctx)
    with tool_continuations._connect(path) as db:
        row = db.execute("SELECT id,binding,status FROM continuations WHERE id=?", (continuation_id,)).fetchone()
        assert row["status"] == "waiting"
        binding = json.loads(row["binding"])
        assert binding["parent"]["invocation_id"] == result["invocation"]["invocation_id"]
        assert binding["body"]["tool"] == "worker:recover"
        assert binding["body"]["arguments"]["value"] == "immutable"
        assert set(binding["body"]) == {"tool", "arguments"}
        assert "invocation_context_ref" not in binding["body"]["arguments"]["_meta"]
        db.execute("UPDATE continuations SET due=0 WHERE id=?", (continuation_id,))
    monkeypatch.setattr(webspace_runtime, "observe_invocation_materialization", no_discovery)
    if revoke:
        executor.access.revoke_access(executor.grant.grant_id, expected_revision=executor.grant.revision,
                                      issuer_ref="user:owner")

    assert anyio.run(tool_continuations.run_once, executor.ctx)
    with tool_continuations._connect(path) as db:
        row = db.execute("SELECT status,error FROM continuations WHERE id=?", (continuation_id,)).fetchone()
    output = executor.ctx.paths.state_dir() / "fixture-resumed.json"
    if revoke:
        assert row["status"] == "blocked" and "application_grant_set_changed" in row["error"]
        assert not output.exists()
    else:
        assert row["status"] == "completed", row["error"]
        evidence = json.loads(output.read_text(encoding="utf-8"))
        identity = evidence["identity"]
        assert evidence["value"] == "immutable"
        assert identity["parent_invocation_id"] == result["invocation"]["invocation_id"]
        assert identity["idempotency_key"] == "resume-fixture"
        observed = InvocationJournal(executor.world.state).current(identity["invocation_id"])
        assert observed.attempt.outcome == "completed"
    assert not anyio.run(tool_continuations.run_once, executor.ctx)


def test_durable_completion_and_redacted_status_survive_response_buffer_loss(executor, monkeypatch):
    from adaos.domain.personalization_access import ScopeRef
    from adaos.sdk.web import webspace_invocation_observe
    from adaos.services import invocation_journal, node_config
    from adaos.services.personalization_runtime import current_subnet_id
    from adaos.services.policy.caller import CallerAccessDenied, verified_caller

    ref = issue_modal(executor.world).ref
    first = call(executor, ref, tool="write", args={"value": "private fixture value"}, request_id="durable-write")
    assert first.status_code == 200, first.text
    identity = first.json()["invocation"]["invocation_id"]
    # A restart loses only the bounded response delivery buffer, not the
    # authoritative intent reservation/acceptance/result digest.
    monkeypatch.setattr(invocation_journal, "invocation_responses", invocation_journal.InvocationResponseBuffer())
    monkeypatch.setattr(tool_bridge, "_TOOL_CALL_IDEMPOTENCY_CACHE", {})
    refreshed = issue_modal(executor.world).ref
    repeated = call(executor, refreshed, tool="write", args={"value": "private fixture value"}, request_id="durable-write")
    assert repeated.status_code == 409, repeated.text
    detail = repeated.json()["detail"]
    assert detail["code"] == "result_unavailable"
    assert detail["invocation_id"] == identity
    assert detail["observation"]["status"] == "completed"
    assert detail["observation"]["result_digest"] == first.json()["attempt"]["result_digest"]
    assert (executor.ctx.paths.state_dir() / "fixture-write-count.txt").read_text() == "1"
    path = "/api/node/yjs/webspaces/desktop/invocations/observe"
    status = executor.client.post(path, headers=owner_headers(), json={"idempotency_key": "durable-write"})
    assert status.status_code == 200, status.text
    assert status.headers["Cache-Control"] == "private, no-store"
    observation = status.json()
    assert observation["invocation"]["invocation_id"] == identity
    assert observation["status"] == "completed" and observation["result_payload_retained"] is False
    assert "private fixture value" not in status.text and "grant_ref" not in status.text and "principal" not in status.text
    # A different attached user cannot observe this person's receipt.
    guest = SubjectRef("user", "other-receipt-user")
    executor.desktop_authority.share(DesktopPrincipal(SubjectRef("user", "owner")), "desktop", guest)
    other_headers = {"X-AdaOS-Desktop-Credential": credential(executor.desktop_authority, guest)}
    hidden = executor.client.post(path, headers=other_headers, json={"invocation_id": identity})
    assert hidden.status_code == 404, hidden.text
    # A verified human can inspect their own redacted operation from a
    # renewed Desktop session; the current grant is still required to replay.
    owner = SubjectRef("user", "owner")
    session_headers = {"X-AdaOS-Desktop-Credential": credential(executor.desktop_authority, owner)}
    renewed = executor.client.post(path, headers=session_headers, json={"invocation_id": identity})
    assert renewed.status_code == 200, renewed.text
    assert renewed.json()["status"] == "completed"
    session_ref = issue_modal(executor.world, principal("owner", "session-owner")).ref
    same_human = call(executor, session_ref, tool="write", args={"value": "private fixture value"},
                      request_id="durable-write", headers=session_headers)
    assert same_human.status_code == 409, same_human.text
    assert same_human.json()["detail"]["code"] == "result_unavailable"
    assert same_human.json()["detail"]["invocation_id"] == identity
    assert (executor.ctx.paths.state_dir() / "fixture-write-count.txt").read_text() == "1"

    monkeypatch.setattr(node_config, "load_config", lambda: executor.ctx.config)
    scope = ScopeRef("subnet", current_subnet_id(executor.ctx))
    with verified_caller(owner, scope):
        assert webspace_invocation_observe("desktop", idempotency_key="durable-write") == observation
        assert webspace_invocation_observe("desktop", invocation_id=identity) == observation
        with pytest.raises(ValueError, match="invalid_invocation_address"):
            webspace_invocation_observe("desktop", invocation_id=identity, idempotency_key="durable-write")
    with verified_caller(guest, scope):
        with pytest.raises(LookupError, match="invocation_not_found"):
            webspace_invocation_observe("desktop", invocation_id=identity)
    with verified_caller(owner, ScopeRef("webspace", "desktop")):
        with pytest.raises(CallerAccessDenied):
            webspace_invocation_observe("desktop", invocation_id=identity)
    session = SubjectRef("session", "session-owner")
    with verified_caller(session, scope):
        assert webspace_invocation_observe("desktop", invocation_id=identity) == renewed.json()
        executor.desktop_authority.access.store.update_session(session.id, {"expires_at": time.time() - 1})
        with pytest.raises(CallerAccessDenied):
            webspace_invocation_observe("desktop", invocation_id=identity)


def test_concurrent_exact_mutation_delivery_reuses_one_durable_acceptance(executor):
    ref = issue_modal(executor.world).ref
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: call(executor, ref, tool="write",
                            args={"delay": 0.3}, request_id="concurrent-write"), range(2)))
    assert all(item.status_code == 200 for item in results), [item.text for item in results]
    assert results[0].json()["invocation"] == results[1].json()["invocation"]
    assert all(item.json()["result"]["count"] == 1 for item in results)
    assert (executor.ctx.paths.state_dir() / "fixture-write-count.txt").read_text() == "1"


@pytest.mark.parametrize(("period", "reason"), [
    ("$form.period", "input_schema_invalid:period:type"),
    ({"start": None, "end": "2026-12-16"}, "input_schema_invalid:period.start:type"),
    ({"start": "2026-12-10"}, "input_schema_invalid:period.end:required"),
    ({"start": "2026-02-30", "end": "2026-12-16"}, "input_schema_invalid:period.start:format"),
])
def test_invalid_form_payload_is_rejected_before_durable_acceptance(executor, period, reason):
    ref = issue_modal(executor.world).ref
    rejected = call(executor, ref, tool="write", args={"period": period}, request_id="period-write")
    assert rejected.status_code == 422, rejected.text
    detail = rejected.json()["detail"]
    assert detail["code"] == "invalid_input" and detail["reason"] == reason
    assert detail["attempt"]["accepted"] is False
    assert detail["attempt"]["outcome"] == "failed"
    assert not (executor.ctx.paths.state_dir() / "fixture-write-count.txt").exists()
    # The owner can explicitly correct a pre-acceptance rejection. A closed
    # schema still permits the client's legacy routing/context envelope.
    valid_period = {"start": "2026-12-10", "end": "2026-12-16"}
    accepted = call(executor, ref, tool="write", args={
        "period": valid_period, "webspace_id": "desktop", "scenario_id": "web_desktop",
        "_meta": {"action_source": "operator_ui"},
    }, request_id="period-write-corrected")
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["result"]["period"] == valid_period
    assert accepted.json()["attempt"]["accepted"] is True
    assert (executor.ctx.paths.state_dir() / "fixture-write-count.txt").read_text() == "1"


def test_cancel_a_durable_reservation_before_worker_acceptance(executor, monkeypatch):
    ref = issue_modal(executor.world).ref
    actual = executor.manager.run_tool
    entered, resume = threading.Event(), threading.Event()

    def hold_before_accept(*args, **kwargs):
        entered.set()
        assert resume.wait(8), "fixture did not release queued worker"
        return actual(*args, **kwargs)

    monkeypatch.setattr(executor.manager, "run_tool", hold_before_accept)
    base = "/api/node/yjs/webspaces/desktop/invocations"
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(call, executor, ref, tool="write", request_id="queued-mutation")
        try:
            assert entered.wait(8)
            observed = executor.client.post(base + "/observe", headers=owner_headers(), json={"idempotency_key": "queued-mutation"})
            assert observed.status_code == 200, observed.text
            before = observed.json()
            assert before["status"] == "in_progress" and before["attempt"]["accepted"] is False
            identity = before["invocation"]["invocation_id"]
            cancelled = executor.client.post(base + "/cancel", headers=owner_headers(), json={"invocation_id": identity})
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["cancel_applied"] is True
        finally:
            resume.set()
        blocked = future.result(12)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"]["attempt"]["accepted"] is False
    assert not (executor.ctx.paths.state_dir() / "fixture-write-count.txt").exists()
    monkeypatch.setattr(executor.manager, "run_tool", actual)
    retry = call(executor, ref, tool="write", request_id="queued-mutation")
    assert retry.status_code == 200, retry.text
    current = executor.client.post(base + "/observe", headers=owner_headers(), json={"idempotency_key": "queued-mutation"})
    assert current.json()["supersedes_invocation_id"] == identity
    assert current.json()["status"] == "completed"


def test_revocation_between_gate_and_actual_worker_prevents_acceptance(executor, monkeypatch):
    ref = issue_modal(executor.world).ref
    actual = executor.manager.run_tool

    def revoke_before_worker(*args, **kwargs):
        executor.access.revoke_access(executor.grant.grant_id, expected_revision=executor.grant.revision,
                                      issuer_ref="user:owner")
        return actual(*args, **kwargs)

    monkeypatch.setattr(executor.manager, "run_tool", revoke_before_worker)
    result = call(executor, ref, tool="write", request_id="before-revoke")
    assert result.status_code == 403, result.text
    detail = result.json()["detail"]
    assert detail["reason"] == "application_grant_set_changed"
    assert detail["attempt"]["accepted"] is False
    assert not (executor.ctx.paths.state_dir() / "fixture-write-count.txt").exists()
    assert not tool_bridge._TOOL_CALL_IDEMPOTENCY_CACHE


def test_current_grant_is_rechecked_after_durable_acceptance_before_effect(executor, monkeypatch):
    from adaos.services.invocation_journal import InvocationJournal

    ref = issue_modal(executor.world).ref
    actual = InvocationJournal.accept

    def accept_then_revoke(journal, *args, **kwargs):
        actual(journal, *args, **kwargs)
        executor.access.revoke_access(executor.grant.grant_id, expected_revision=executor.grant.revision,
                                      issuer_ref="user:owner")

    monkeypatch.setattr(InvocationJournal, "accept", accept_then_revoke)
    result = call(executor, ref, tool="write", request_id="accepted-then-revoked")
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["code"] == "outcome_unknown"
    assert result.json()["detail"]["attempt"]["accepted"] is True
    assert not (executor.ctx.paths.state_dir() / "fixture-write-count.txt").exists()


@pytest.mark.parametrize("tool", ["write", "read"])
def test_changed_actual_slot_contract_fails_before_handler(executor, monkeypatch, tool):
    ref = issue_modal(executor.world).ref
    actual = executor.manager.run_tool

    def change_before_worker(*args, **kwargs):
        changed = json.loads(executor.slot.resolved_manifest.read_text(encoding="utf-8"))
        changed["tools"][tool]["side_effects"] = "read_only" if tool == "write" else "local_write"
        executor.manager._write_resolved_manifest(executor.slot, changed)
        return actual(*args, **kwargs)

    monkeypatch.setattr(executor.manager, "run_tool", change_before_worker)
    result = call(executor, ref, tool=tool, request_id="before-slot-change")
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["code"] == "binding_mismatch"
    assert result.json()["detail"]["attempt"]["accepted"] is False
    assert not (executor.ctx.paths.state_dir() / "fixture-write-count.txt").exists()


def test_exact_invocation_resolves_slot_path_aliases_and_rejects_a_different_source(executor):
    ref = issue_modal(executor.world).ref
    manifest = json.loads(executor.slot.resolved_manifest.read_text(encoding="utf-8"))
    manifest["source"] = str(executor.slot.src_dir / "skills" / ".." / "skills" / "worker")
    executor.manager._write_resolved_manifest(executor.slot, manifest)
    accepted = call(executor, ref, args={"value": "same-slot"})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["result"]["value"] == "same-slot"

    manifest["source"] = str(executor.slot.src_dir / "skills" / "another-source")
    executor.manager._write_resolved_manifest(executor.slot, manifest)
    refused = call(executor, ref, args={"value": "different-slot"})
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["reason"] == "active_slot_source_mismatch"


def test_exact_read_runs_handler_in_existing_dispatch_worker(executor, monkeypatch):
    from adaos.services.skill import manager as manager_module

    ref = issue_modal(executor.world).ref
    dispatch_threads, handler_threads, slot_observations = [], [], []
    run_tool = executor.manager.run_tool
    execute_tool = manager_module.execute_tool
    observe_runtime = executor.manager.observe_active_runtime

    def observe_dispatch(*args, **kwargs):
        dispatch_threads.append(threading.get_ident())
        return run_tool(*args, **kwargs)

    def observe_handler(*args, **kwargs):
        handler_threads.append(threading.get_ident())
        return execute_tool(*args, **kwargs)

    def observe_slot(*args, **kwargs):
        slot_observations.append(threading.get_ident())
        return observe_runtime(*args, **kwargs)

    monkeypatch.setattr(executor.manager, "run_tool", observe_dispatch)
    monkeypatch.setattr(executor.manager, "observe_active_runtime", observe_slot)
    monkeypatch.setattr(manager_module, "execute_tool", observe_handler)
    result = call(executor, ref, args={"value": 5})

    assert result.status_code == 200, result.text
    assert result.json()["attempt"]["accepted"] is True
    assert len(dispatch_threads) == 1
    assert handler_threads == dispatch_threads
    assert len(slot_observations) == 2
    assert slot_observations[-1] == handler_threads[0]
    phases = {
        label.removeprefix("worker-"): float(duration)
        for field in result.headers["server-timing"].split(",")
        for label, _, duration in (field.strip().partition(";dur="),)
        if label.startswith("worker-")
    }
    assert phases.keys() == {
        "runtime", "release-authority", "slot-verification", "access-verification",
        "access-desktop", "access-grant-set",
        "acceptance", "provider-call", "result-resolution",
    }
    assert all(duration >= 0 for duration in phases.values())


@pytest.mark.parametrize("request_timeout,tool_timeout", [(2, None), (30, 2)])
def test_exact_read_reports_deadline_while_accepted_worker_drains(executor, monkeypatch, request_timeout, tool_timeout):
    from adaos.services.skill import manager as manager_module

    if tool_timeout is not None:
        executor.resolved["tools"]["read"]["timeout_seconds"] = tool_timeout
        executor.manager._write_resolved_manifest(executor.slot, executor.resolved)
    ref = issue_modal(executor.world).ref
    started, release, completed = threading.Event(), threading.Event(), threading.Event()
    execute_tool = manager_module.execute_tool

    def held_handler(*args, **kwargs):
        started.set()
        try:
            if not release.wait(timeout=8):
                raise RuntimeError("test read handler was never released")
            return execute_tool(*args, **kwargs)
        finally:
            completed.set()

    monkeypatch.setattr(manager_module, "execute_tool", held_handler)
    try:
        result = call(executor, ref, args={"value": 5}, request_id="read-deadline", timeout=request_timeout)
        assert result.status_code == 408, result.text
        detail = result.json()["detail"]
        assert detail["code"] == "deadline_exceeded"
        assert detail["attempt"]["accepted"] is True
        assert started.is_set() and not completed.is_set()
    finally:
        release.set()
        assert not started.is_set() or completed.wait(timeout=8)


def test_accepted_timeout_does_not_repeat_mutation(executor):
    ref = issue_modal(executor.world).ref
    first = call(executor, ref, tool="write", args={"delay": 3}, request_id="timeout-write", timeout=2)
    assert first.status_code == 409, first.text
    detail = first.json()["detail"]
    assert detail["code"] == "outcome_unknown" and detail["attempt"]["accepted"] is True
    repeated = call(executor, ref, tool="write", args={"delay": 3}, request_id="timeout-write")
    assert repeated.status_code == 409 and repeated.json()["detail"]["code"] == "outcome_unknown"
    assert repeated.headers["X-AdaOS-Idempotency-Replay"] == "1"
    # Let the actual accepted worker finish before the fixture tears down.
    time.sleep(1.5)
    assert (executor.ctx.paths.state_dir() / "fixture-write-count.txt").read_text() == "1"


def test_real_binary_ingress_egress_use_same_application_authority(executor, monkeypatch):
    world = executor.world
    guest = SubjectRef("user", "attachment-user")
    executor.desktop_authority.share(DesktopPrincipal(SubjectRef("user", "owner")), "desktop", guest)
    token = credential(executor.desktop_authority, guest)
    grant = executor.access.grant_access(
        world.app.application_id, release_digest=world.release.release_digest, subject_ref=guest.ref(),
        application_roles=("operator",), issuer_ref="user:owner", idempotency_key="attachment-access",
    )
    ref = issue_modal(world, principal(guest.id, "session-" + guest.id)).ref
    headers = {
        "X-AdaOS-Desktop-Credential": token, CONTEXT_HEADER: ref, WEBSPACE_HEADER: "desktop",
        "Idempotency-Key": "attachment-upload", "Content-Type": "application/octet-stream",
    }
    content = b"synthetic attachment fixture"
    upload = executor.client.put(
        "/api/tools/worker/upload/attachments", params={
            "field_id": "attachment", "filename": "fixture.bin", "read_tool": "read_attachment",
            "webspace_id": "desktop",
        }, content=content, headers=headers,
    )
    assert upload.status_code == 200, upload.text
    receipt = upload.json()
    assert receipt["invocation"]["application_id"] == "modal-app"
    assert receipt["attempt"]["accepted"] is True
    assert "invocation_context_ref" not in receipt["ref"] and ref not in receipt["ref"]
    from adaos.services.applications import runtime_selection
    monkeypatch.setattr(runtime_selection, "selected_trial", no_discovery)
    headers.pop("Idempotency-Key")
    data = executor.client.get(receipt["ref"], headers=headers)
    assert data.status_code == 200, data.text
    assert data.content == content
    assert data.headers["cache-control"] == "private, no-store"
    assert data.headers["X-AdaOS-Release-Digest"] == world.release.release_digest
    browser = executor.client.get(receipt["ref"], params={"playback": "range", "download": "1"}, headers=headers)
    assert browser.status_code == 200, browser.text
    address = browser.json()["url"]
    download = executor.client.get(address)
    assert download.status_code == 200, download.text
    assert download.content == content
    assert download.headers["content-disposition"] == 'attachment; filename="fixture.bin"'
    executor.access.revoke_access(grant.grant_id, expected_revision=grant.revision, issuer_ref="user:owner")
    assert executor.client.get(receipt["ref"], headers=headers).status_code == 403
    assert executor.client.get(address).status_code == 404
