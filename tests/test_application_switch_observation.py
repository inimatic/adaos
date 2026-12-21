from collections import OrderedDict
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.services.scenario import webspace_runtime as runtime
from adaos.services.scenario.application_switch_observation import observe_application_switches
from adaos.services.scenario.webspace_components.cache import WebspaceCacheState
from adaos.services.skill import service_supervisor
from adaos.services.yjs import projection_convergence as convergence


@pytest.mark.parametrize("cancel_first_queued_read", [False, True])
def test_owner_switch_reads_share_only_the_next_observation_for_the_same_workspace(monkeypatch, cancel_first_queued_read):
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services import runtime_executor
    from adaos.services.desktop_access import DesktopPrincipal
    from adaos.services.scenario.application_switch_observation import OwnerApplicationSwitchReads

    async def verify():
        begun = asyncio.Event()
        finish = asyncio.Event()
        queue = OwnerApplicationSwitchReads()
        principal = DesktopPrincipal(SubjectRef("user", "owner"))
        calls = []

        async def dispatch(observe, *, shared_owner_read):
            calls.append((observe.__name__, shared_owner_read))
            result = observe()
            if observe is first:
                begun.set()
                await finish.wait()
            return result

        def first():
            return "original observation"

        def next_read():
            return "fresh observation"

        def separate():
            return "other workspace"

        def unexpectedly_called():
            pytest.fail("a concurrent duplicate performed another owner observation")

        monkeypatch.setattr(runtime_executor, "run_runtime_interactive_observation", dispatch)
        old = asyncio.create_task(queue.run("desktop", principal, first))
        await begun.wait()
        fresh = asyncio.create_task(queue.run("desktop", principal, next_read))
        equivalent = asyncio.create_task(queue.run("desktop", principal, unexpectedly_called))
        assert await queue.run("another-desktop", principal, separate) == ("other workspace", False)
        await asyncio.sleep(0)
        assert not fresh.done() and not equivalent.done()
        if cancel_first_queued_read:
            fresh.cancel()
            with pytest.raises(asyncio.CancelledError):
                await fresh
        finish.set()
        assert await old == ("original observation", False)
        if not cancel_first_queued_read:
            assert await fresh == ("fresh observation", False)
        assert await equivalent == ("fresh observation", True)
        assert await queue.run("desktop", principal, next_read) == ("fresh observation", False)
        assert calls == [("first", False), ("separate", False), ("next_read", True), ("next_read", False)]

    asyncio.run(asyncio.wait_for(verify(), timeout=5))


@pytest.fixture
def native_launcher(monkeypatch, tmp_path):
    from adaos.domain.application import ApplicationReleaseExpectation, RuntimeSelection
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services import personalization_runtime
    from adaos.services.agent_context import get_ctx
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications import ApplicationAccessService, ApplicationService, ApplicationStore
    from adaos.services.artifact_pipeline.trial_activation import TRIAL_ACTIVATION_SCHEMA, TrialActivationStore
    from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
    from adaos.services.personalization_access import PersonalizationAccessService, PersonalizationAccessStore
    from adaos.services.workspaces import index
    from test_application_access_service import _application, _profile, _roles
    from test_application_registry_navigation import application, installation, release

    ctx = get_ctx()
    state = Path(ctx.paths.state_dir())
    store = ApplicationStore(state)
    service = ApplicationService(store)
    app = service.register(_application())
    profile = _profile()
    base = release(app, "family_tasks", declared=False)
    project = replace(base.project_release, permissions=profile.flat_permissions, release_digest=None).seal()
    beta = service.register_release(replace(base, project_release=project,
        accepted_candidate_id="candidate-launcher-family", permission_profile=profile,
        application_roles=_roles(profile), provenance_refs=(project.release_digest,), lifecycle="trial",
        acceptance_evidence=({"status": "passed", "source_path": "fixture-private-launcher-source-path",
                              "details": {"validation": "fixture-private-launcher-validation",
                                          "credential": "fixture-private-launcher-credential"}},)))
    first = store.save_runtime_selection(RuntimeSelection(
        webspace_id="former-room", application_id=beta.application_id, source="local_trial",
        release_digest=beta.release_digest, runtime_root_ref="trial:" + beta.accepted_candidate_id, revision=1,
    ), expected_revision=0)
    assert store.detach_runtime_placement(first) == "detached"
    activation = TrialActivationStore(state / "artifact_pipeline/trial-activations")
    fact = activation.save({"schema": TRIAL_ACTIVATION_SCHEMA, "status": "active",
        "candidate_ref": {"candidate_id": beta.accepted_candidate_id, "release_digest": beta.release_digest},
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()})

    stable_app = application("stable_launcher", "stable_screen")
    stable = release(stable_app, "stable_screen")
    store.save_application(stable_app, expected_revision=0)
    store.put_release(stable)
    store.save_installation(installation(stable), expected_revision=0)
    room = "launcher-observation-room"
    index.ensure_workspace(room)
    policy = DesktopAccessService(PersonalizationAccessService(PersonalizationAccessStore(tmp_path / "launcher-access.json"),
        owner=SubjectRef("user", "launcher-owner")))
    owner = DesktopPrincipal(policy.access.owner)
    visitor = DesktopPrincipal(SubjectRef("user", "launcher-visitor"))
    desktop_grant = policy.share(owner, room, visitor.actor)
    monkeypatch.setattr(personalization_runtime, "personalization_access_service", lambda *_: policy.access)
    access = ApplicationAccessService(service)
    grant = access.grant_access(beta.application_id, release_digest=beta.release_digest,
        subject_ref=visitor.actor.ref(), application_roles=("viewer",),
        permission_ceiling=("workspace.read",), issuer_ref=owner.actor.ref(), idempotency_key="launcher-grant")
    nav = ApplicationRegistryProjection(state).navigation
    nav.rebuild(store)
    return SimpleNamespace(ctx=ctx, store=store, nav=nav, room=room, owner=owner, visitor=visitor,
        policy=policy, beta=beta, stable=stable, grant=grant, desktop_grant=desktop_grant,
        access=access, activation=activation, fact=fact,
        expectation=ApplicationReleaseExpectation(beta.application_id, beta.release_digest))


@pytest.mark.parametrize("changed", ["application", "desktop", "session", "credential_expiry", "subject"])
def test_navigation_access_is_an_original_subject_binding_not_a_retained_allow(native_launcher, changed):
    import time
    from adaos.domain.personalization_access import SessionKey, SubjectRef
    from adaos.services.desktop_access import DesktopPrincipal
    from adaos.services.desktop_applications import require_desktop_navigation_access
    from adaos.services.policy.caller import CallerAccessDenied

    r = native_launcher
    session_id = "navigation-current-session"
    r.policy.access.put_session(SessionKey(session_id=session_id, key_id="navigation-fixture",
        subject=r.visitor.actor, expires_at=time.time() + 3600))
    session = DesktopPrincipal(SubjectRef("session", session_id), session_id)
    principal = r.policy.authenticate(r.policy.issue_credential(session)["access_token"])
    options = {"application_id": r.beta.application_id, "release_digest": r.beta.release_digest}
    before = r.store.read_application_runtime_channel(r.beta.application_id)
    binding = require_desktop_navigation_access(r.room, principal, **options)
    assert binding.subjects == (session.actor, r.visitor.actor)
    assert require_desktop_navigation_access(r.room, principal, bound=binding, **options) == binding
    with pytest.raises(CallerAccessDenied):
        require_desktop_navigation_access(r.room, principal, administer=True, **options)

    if changed == "application":
        r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision, issuer_ref=r.owner.actor.ref())
    elif changed == "desktop":
        r.policy.revoke(r.owner, r.room, r.desktop_grant["grant_id"])
    elif changed == "session":
        r.policy.access.revoke_session(session_id, actor=r.owner.actor)
    elif changed == "credential_expiry":
        # Re-observe the admitted credential's own deadline, not another
        # subject or a renewed credential with different authority.
        from adaos.services import desktop_access
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(desktop_access.time, "time", lambda: principal.expires_at + 1)
            with pytest.raises(CallerAccessDenied):
                require_desktop_navigation_access(r.room, principal, bound=binding, **options)
        assert r.store.read_application_runtime_channel(r.beta.application_id) == before
        return
    else:
        other = SubjectRef("user", "different-navigation-subject")
        r.policy.share(r.owner, r.room, other)
        r.access.grant_access(r.beta.application_id, release_digest=r.beta.release_digest,
            subject_ref=other.ref(), application_roles=("viewer",), permission_ceiling=("workspace.read",),
            issuer_ref=r.owner.actor.ref(), idempotency_key="different-navigation-subject-grant")
        r.policy.access.store.update_session(session_id, {"subject": {"kind": other.kind, "id": other.id}})
        # New authorization can be independently valid, but cannot retarget
        # the already accepted actor/subject binding.
        assert require_desktop_navigation_access(r.room, principal, **options).subjects[-1] == other
    with pytest.raises(CallerAccessDenied):
        require_desktop_navigation_access(r.room, principal, bound=binding, **options)
    assert r.store.read_application_runtime_channel(r.beta.application_id) == before


def test_current_application_access_is_required_at_actual_native_first_placement(native_launcher):
    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.services.applications.runtime_placement import attach_scenario_runtime
    from adaos.services.applications.runtime_selection import addressed_scenario_release_observation
    from adaos.services.desktop_applications import require_desktop_navigation_access
    from adaos.services.policy.caller import CallerAccessDenied

    r = native_launcher
    before = r.store.read_application_runtime_channel(r.beta.application_id)
    bound = require_desktop_navigation_access(r.room, r.visitor,
        application_id=r.beta.application_id, release_digest=r.beta.release_digest)
    observed = addressed_scenario_release_observation(r.ctx, r.room, "family_tasks", observe_admission=True)
    expected = ApplicationReleaseExpectation(r.beta.application_id, r.beta.release_digest, observed.digest)
    r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision, issuer_ref=r.owner.actor.ref())
    with pytest.raises(CallerAccessDenied, match="desktop_application_unavailable"):
        attach_scenario_runtime(r.ctx, r.room, "family_tasks", release_expectation=expected,
            open_observation=observed, desktop_access=bound)
    assert r.store.read_application_runtime_channel(r.beta.application_id) == before
    owner = require_desktop_navigation_access(r.room, r.owner,
        application_id=r.beta.application_id, release_digest=r.beta.release_digest)
    assert attach_scenario_runtime(r.ctx, r.room, "family_tasks", release_expectation=expected,
        open_observation=observed, desktop_access=owner)
    assert r.store.read_application_runtime_channel(r.beta.application_id).placement(r.room) is not None


@pytest.mark.parametrize("bound_cut", [False, True])
def test_current_navigation_fence_uses_one_workspace_observation(native_launcher, monkeypatch, bound_cut):
    from adaos.domain.application import ApplicationReleaseChanged, ApplicationReleaseExpectation
    from adaos.services.applications.runtime_placement import attach_scenario_runtime
    from adaos.services.applications.runtime_selection import addressed_scenario_release_observation
    from adaos.services.desktop_applications import require_desktop_navigation_access
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.workspaces import index

    r = native_launcher
    scenario = "family_tasks"
    bound = require_desktop_navigation_access(r.room, r.visitor,
        application_id=r.beta.application_id, release_digest=r.beta.release_digest)
    observed = addressed_scenario_release_observation(r.ctx, r.room, scenario, observe_admission=True)
    assert attach_scenario_runtime(r.ctx, r.room, scenario,
        release_expectation=ApplicationReleaseExpectation(r.beta.application_id, r.beta.release_digest, observed.digest),
        open_observation=observed, desktop_access=bound)
    placed = addressed_scenario_release_observation(r.ctx, r.room, scenario, observe_admission=True)
    assert placed.component_cut is not None
    for name in ("_navigations", "_navigation_requests", "_selector_commits"):
        monkeypatch.setattr(convergence, name, OrderedDict())
    request_id = "nav:shared-current-workspace-observation"
    assert convergence.claim_navigation(r.room, request_id, target=convergence.NavigationTarget(
        scenario, release_expectation=r.expectation, desktop_access=bound,
    ))
    convergence.bind_navigation_runtime_authority(r.room, request_id, scenario, placed.digest,
        component_cut=placed.component_cut if bound_cut else None)
    identity = {"schema": "adaos.materialization.identity.v1", "webspace_id": r.room, "scenario_id": scenario,
        "application_id": r.beta.application_id, "application_release_digest": r.beta.release_digest,
        "runtime_authority_digest": placed.digest}
    original_kind, original_exists = index.get_workspace_kind, index.workspace_exists
    reads = []

    def observe_kind(webspace):
        reads.append(("kind", webspace))
        return original_kind(webspace)

    def observe_presence(webspace):
        reads.append(("exists", webspace))
        return original_exists(webspace)

    monkeypatch.setattr(index, "get_workspace_kind", observe_kind)
    monkeypatch.setattr(index, "workspace_exists", observe_presence)
    check = runtime._prepare_current_navigation_release_check(r.room, request_id, scenario, identity)
    assert check is not None
    check()
    check()
    assert reads == [("kind", r.room), ("kind", r.room)]

    monkeypatch.setattr(index, "get_workspace_kind", lambda _webspace: index.KIND_DEV)
    with pytest.raises(ApplicationReleaseChanged):
        check()
    r.policy.revoke(r.owner, r.room, r.desktop_grant["grant_id"])
    with pytest.raises(CallerAccessDenied, match="desktop_access_denied"):
        check()


def test_native_placement_writer_rechecks_desktop_after_preflight(native_launcher, monkeypatch):
    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.applications.runtime_placement import attach_scenario_runtime
    from adaos.services.applications.runtime_selection import addressed_scenario_release_observation
    from adaos.services.desktop_applications import require_desktop_navigation_access
    from adaos.services.policy.caller import CallerAccessDenied

    r = native_launcher
    before = r.store.read_application_runtime_channel(r.beta.application_id)
    bound = require_desktop_navigation_access(r.room, r.visitor,
        application_id=r.beta.application_id, release_digest=r.beta.release_digest)
    observed = addressed_scenario_release_observation(r.ctx, r.room, "family_tasks", observe_admission=True)
    expected = ApplicationReleaseExpectation(r.beta.application_id, r.beta.release_digest, observed.digest)
    select = ApplicationRuntimeChannel.select
    checks = []
    def delayed(self, *args, **kwargs):
        assert kwargs.get("authorize") is not None
        checks.append(True)
        r.policy.revoke(r.owner, r.room, r.desktop_grant["grant_id"])
        return select(self, *args, **kwargs)

    monkeypatch.setattr(ApplicationRuntimeChannel, "select", delayed)
    with pytest.raises(CallerAccessDenied, match="desktop_access_denied"):
        attach_scenario_runtime(r.ctx, r.room, "family_tasks", release_expectation=expected,
            open_observation=observed, desktop_access=bound)
    assert checks == [True]
    assert r.store.read_application_runtime_channel(r.beta.application_id) == before


@pytest.mark.parametrize("transport", ["http", "events"])
def test_verified_navigation_ingress_rechecks_current_application_grant(native_launcher, monkeypatch, transport):
    import asyncio
    import time
    import uuid
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import node_api
    from adaos.apps.api.desktop_access import require_desktop_caller
    from adaos.domain.personalization_access import SessionKey, SubjectRef
    from adaos.services.desktop_access import DesktopPrincipal
    from adaos.services.scenario.application_switch_observation import observe_application_launcher
    from adaos.services.yjs.gateway_ws import process_events_command

    r = native_launcher
    session_id = "navigation-ingress-" + transport
    r.policy.access.put_session(SessionKey(session_id=session_id, key_id="ingress-fixture", subject=r.visitor.actor,
        expires_at=time.time() + 3600))
    session = DesktopPrincipal(SubjectRef("session", session_id), session_id)
    token = r.policy.issue_credential(session)["access_token"]
    principal = r.policy.authenticate(token)
    launcher = observe_application_launcher(r.room, "family_tasks", r.expectation, principal)
    assert launcher["state"] == "ready" and launcher["placement_state"] == "logical"
    before = r.store.read_application_runtime_channel(r.beta.application_id)
    fence_before = convergence.current_navigation_fence(r.room)
    r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision, issuer_ref=r.owner.actor.ref())
    payload = {"scenario_id": "family_tasks", "navigation_id": "nav:ingress-policy-" + uuid.uuid4().hex,
        "expected_application_id": r.beta.application_id, "expected_release_digest": r.beta.release_digest,
        "expected_runtime_authority_digest": launcher["runtime_authority_digest"], "wait_for_rebuild": False}
    if transport == "http":
        monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
        app = FastAPI()
        app.add_api_route("/api/node/yjs/webspaces/{webspace_id}/scenario", node_api.node_yjs_switch_scenario,
            methods=["POST"], dependencies=[Depends(require_desktop_caller)])
        with TestClient(app) as client:
            response = client.post(f"/api/node/yjs/webspaces/{r.room}/scenario", json=payload,
                headers={"X-AdaOS-Desktop-Credential": token})
        assert response.status_code == 403 and response.json()["detail"] == "desktop_application_unavailable"
    else:
        replies = []
        async def reply(message):
            replies.append(message)
        asyncio.run(process_events_command("desktop.scenario.set", "fixture-command", payload,
            "fixture-device", r.room, reply, desktop_principal=principal))
        assert replies[-1]["ok"] is False and replies[-1]["error"] == "desktop_application_unavailable"
    assert r.store.read_application_runtime_channel(r.beta.application_id) == before
    assert convergence.current_navigation_fence(r.room) == fence_before


def _placed_navigation_access(r, request_id):
    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.services.applications.runtime_placement import attach_scenario_runtime
    from adaos.services.applications.runtime_selection import addressed_scenario_release_observation
    from adaos.services.desktop_applications import require_desktop_navigation_access

    binding = require_desktop_navigation_access(r.room, r.visitor,
        application_id=r.beta.application_id, release_digest=r.beta.release_digest)
    before = addressed_scenario_release_observation(r.ctx, r.room, "family_tasks", observe_admission=True)
    expectation = ApplicationReleaseExpectation(r.beta.application_id, r.beta.release_digest, before.digest)
    receipts = []
    assert attach_scenario_runtime(r.ctx, r.room, "family_tasks", release_expectation=expectation,
        open_observation=before, desktop_access=binding, placement_receipts=receipts)
    placed = addressed_scenario_release_observation(r.ctx, r.room, "family_tasks", observe_admission=True)
    receipt, = receipts
    assert before.matches_attachment(placed, receipt)
    assert convergence.claim_navigation(r.room, request_id, target=convergence.NavigationTarget(
        "family_tasks", release_expectation=expectation, desktop_access=binding))
    convergence.bind_navigation_runtime_authority(r.room, request_id, "family_tasks", placed.digest,
        component_cut=placed.component_cut)
    identity = runtime.canonical_materialization_identity(webspace_id=r.room, scenario_id="family_tasks",
        application_id=r.beta.application_id, application_release_digest=r.beta.release_digest,
        runtime_authority_digest=placed.digest)
    return binding, identity


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked_at", ["before_owner_apply", "after_owner_apply", "after_publication"])
async def test_navigation_rechecks_actual_origin_before_effect_and_publication_not_transport(native_launcher, revoked_at):
    import uuid
    import y_py as Y
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.workspaces import index

    r = native_launcher
    request_id = "nav:origin-access-" + uuid.uuid4().hex
    binding, identity = _placed_navigation_access(r, request_id)
    desktop = {"pageSchema": {"id": "family_tasks", "widgets": []}}
    payload = runtime._resolved_outputs_to_materialized_payload(runtime.WebspaceResolverOutputs(
        webspace_id=r.room, scenario_id="family_tasks", source_mode="workspace",
        application={"desktop": desktop}, desktop=desktop,
        scenario_ydoc_defaults={"data/family_fixture_value": 7},
    ), inputs=runtime.WebspaceResolverInputs(webspace_id=r.room, scenario_id="family_tasks", source_mode="workspace",
        metadata={"application": {"id": r.beta.application_id, "release_digest": r.beta.release_digest},
                  "materialization": {"identity": identity}}))
    doc = Y.YDoc()
    runtime_instance = runtime.WebspaceScenarioRuntime(r.ctx)
    before = Y.encode_state_vector(doc)
    manifest = index.observe_workspace_manifest(r.room)
    def revoke():
        r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision, issuer_ref=r.owner.actor.ref())

    if revoked_at == "before_owner_apply":
        revoke()
        with pytest.raises(CallerAccessDenied):
            await runtime.require_current_navigation_release(r.room, request_id, "family_tasks", identity)
        assert Y.encode_state_vector(doc) == before
        del doc  # Release the native document on the owner loop before the worker traceback is retired.
        assert not convergence.current_navigation_projection(r.room)["ready"]
        assert index.observe_workspace_manifest(r.room) == manifest
        return

    await runtime.require_current_navigation_release(r.room, request_id, "family_tasks", identity)
    runtime_instance.apply_materialized_payload_to_doc(doc, r.room, payload, expected_request_id=request_id,
        materialization_identity=identity, defer_publication=True)
    publication = runtime_instance._last_projection_publication
    assert doc.get_map("data").get("family_fixture_value") == 7
    committed_vector = Y.encode_state_vector(doc)
    if revoked_at == "after_owner_apply":
        revoke()
        with pytest.raises(CallerAccessDenied):
            await runtime.commit_materialization_publication(r.room, publication, request_id=request_id, scenario_id="family_tasks")
        assert not convergence.current_navigation_projection(r.room)["ready"]
        assert index.observe_workspace_manifest(r.room) == manifest
        assert Y.encode_state_vector(doc) == committed_vector
        del doc
        return

    await runtime.commit_materialization_publication(r.room, publication, request_id=request_id, scenario_id="family_tasks")
    assert convergence.current_navigation_projection(r.room)["ready"]
    revoke()
    with pytest.raises(CallerAccessDenied):
        await runtime.require_current_navigation_release(r.room, request_id, "family_tasks", identity)
    # A separately admitted transport-only repair is not another navigation
    # effect by the historical navigator. It still verifies current release.
    await runtime.require_current_navigation_release(r.room, request_id, "family_tasks", identity, transport_only=True)
    assert Y.encode_state_vector(doc) == committed_vector
    del doc


async def _native_navigation_publication(r, request_id):
    import y_py as Y

    _, identity = _placed_navigation_access(r, request_id)
    await runtime.require_current_navigation_release(r.room, request_id, "family_tasks", identity)
    desktop = {"pageSchema": {"id": "family_tasks", "widgets": []}}
    payload = runtime._resolved_outputs_to_materialized_payload(runtime.WebspaceResolverOutputs(
        webspace_id=r.room, scenario_id="family_tasks", source_mode="workspace",
        application={"desktop": desktop}, desktop=desktop,
        scenario_ydoc_defaults={"data/family_fixture_value": 7}, launch_surfaces=[],
    ), inputs=runtime.WebspaceResolverInputs(webspace_id=r.room, scenario_id="family_tasks", source_mode="workspace",
        metadata={"application": {"id": r.beta.application_id, "release_digest": r.beta.release_digest},
                  "materialization": {"identity": identity}}))
    doc = Y.YDoc()
    owner = runtime.WebspaceScenarioRuntime(r.ctx)
    owner.apply_materialized_payload_to_doc(doc, r.room, payload, expected_request_id=request_id,
        materialization_identity=identity, defer_publication=True)
    assert doc.get_map("data").get("family_fixture_value") == 7
    return doc, owner._last_projection_publication


@pytest.mark.asyncio
async def test_actual_resolver_generation_waits_for_confirmed_owner_publication(native_launcher):
    import uuid
    from adaos.domain.invocation import InvocationAdmissionError

    r = native_launcher
    request_id = "nav:" + uuid.uuid4().hex
    doc, publication = await _native_navigation_publication(r, request_id)
    del doc  # y_py doc lifetime must stay with this test's owner thread.
    generation = publication.contract["generation"]
    assert not convergence.current_navigation_projection(r.room)["ready"]
    with pytest.raises(InvocationAdmissionError, match="materialization_rebuilding"):
        runtime.observe_invocation_materialization(r.room, generation, "family_tasks")
    convergence.publish(r.room, publication.contract)
    assert not convergence.current_navigation_projection(r.room)["ready"]
    with pytest.raises(InvocationAdmissionError, match="materialization_rebuilding"):
        runtime.observe_invocation_materialization(r.room, generation, "family_tasks")
    await runtime.commit_materialization_publication(
        r.room, publication, request_id=request_id, scenario_id="family_tasks",
    )
    observed = runtime.observe_invocation_materialization(r.room, generation, "family_tasks")
    assert observed.generation == generation and observed.application_release_digest == r.beta.release_digest


@pytest.mark.asyncio
async def test_core_lifecycle_reuses_committed_open_before_browser_ack(native_launcher, monkeypatch):
    import uuid

    from adaos.services.applications import materialization
    from adaos.services.component_updates import ComponentUpdateService

    r = native_launcher
    request_id = "nav:" + uuid.uuid4().hex
    doc, publication = await _native_navigation_publication(r, request_id)
    del doc
    application_id = r.beta.application_id
    assert materialization.request_materialization(r.ctx, application_id, webspace_ids=(r.room,))["pending"]
    await runtime.commit_materialization_publication(
        r.room, publication, request_id=request_id, scenario_id="family_tasks",
    )
    assert convergence.navigation_selector_persistence(r.room, request_id)["state"] == "ready"
    retained = convergence.retained_projection_contract(r.room, "family_tasks")
    assert convergence.snapshot(r.room)["state"] != "applied"

    def observe_current_identity(**kwargs):
        assert kwargs["require_addressed"] is True
        return retained["identity"]

    def unexpected_rebuild(*_args, **_kwargs):
        pytest.fail("Lifecycle rebuilt an exact generation already committed by Open")

    monkeypatch.setattr(ComponentUpdateService, "reconcile_local_trials", lambda *a, **k: 0)
    monkeypatch.setattr(runtime, "_scenario_switch_materialization_identity", observe_current_identity)
    monkeypatch.setattr(runtime, "rebuild_webspace_from_sources", unexpected_rebuild)
    result = await materialization.reconcile_materializations(r.ctx, application_ids={application_id})
    assert result == [{"application_id": application_id, "status": "completed"}]
    path = materialization.request_path(Path(r.ctx.paths.state_dir()), application_id)
    receipt = json.loads(path.read_text(encoding="utf-8"))
    assert receipt["observations"] == [{"webspace_id": r.room, "ok": True,
                                         "retained_generation": retained["generation"]}]
    assert convergence.snapshot(r.room)["state"] != "applied"


@pytest.mark.asyncio
async def test_confirmed_owner_append_uses_one_interactive_settlement_handoff(native_launcher, monkeypatch):
    import uuid
    import y_py as Y
    from adaos.services.workspaces import index

    r = native_launcher
    request_id = "nav:" + uuid.uuid4().hex
    doc, publication = await _native_navigation_publication(r, request_id)
    vector = Y.encode_state_vector(doc)
    before = index.observe_workspace_manifest(r.room)
    actual = runtime.run_runtime_interactive
    dispatched = []
    writer_phases = {}
    write = index._write_navigation_selector

    async def counted(func, *args, **kwargs):
        dispatched.append(func.__name__)
        return await actual(func, *args, **kwargs)

    def observe_writer(receipt, *, timing_sink, **kwargs):
        result = write(receipt, timing_sink=timing_sink, **kwargs)
        writer_phases.update(timing_sink)
        return result

    monkeypatch.setattr(runtime, "run_runtime_interactive", counted)
    monkeypatch.setattr(index, "_write_navigation_selector", observe_writer)
    timings = {}
    overlay = await runtime.commit_materialization_publication(r.room, publication,
        request_id=request_id, scenario_id="family_tasks", phase_timings_ms=timings)
    assert dispatched == ["settle_confirmed_owner_append"]
    assert overlay["state"] == "ready"
    assert index.observe_workspace_manifest(r.room).current_scenario_overlay == "family_tasks"
    assert index.observe_workspace_manifest(r.room).desktop_overlay == before.desktop_overlay
    assert convergence.current_navigation_projection(r.room)["ready"]
    assert Y.encode_state_vector(doc) == vector
    assert set(timings) >= {"post_append_release_check", "navigation_selector_receipt",
        "selector_worker_queue_wait", "selector_worker_execution", "selector_worker_dispatch_wall"}
    assert set(writer_phases) >= {"desktop_access.authority_context", "desktop_access.committed_facts",
        "desktop_access.desktop_grant", "desktop_access.release_record", "desktop_access.application_grant"}


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["cancelled", "superseded"])
async def test_detached_post_append_check_cannot_mint_a_selector(native_launcher, monkeypatch, interruption):
    import asyncio
    import threading
    import uuid
    import y_py as Y
    from adaos.services.workspaces import index

    r = native_launcher
    request_id = "nav:" + uuid.uuid4().hex
    doc, publication = await _native_navigation_publication(r, request_id)
    before = index.observe_workspace_manifest(r.room)
    vector = Y.encode_state_vector(doc)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    actual_prepare = runtime._prepare_current_navigation_release_check
    actual_dispatch = runtime.run_runtime_interactive

    def delayed_prepare(*args, **kwargs):
        check = actual_prepare(*args, **kwargs)

        def held():
            # Finish the real current native/actor observation first, then
            # hold before the worker may claim the confirmed selector.
            value = check()
            entered.set()
            assert release.wait(10)
            return value
        return held

    async def tracked(func, *args, **kwargs):
        def wrapper():
            try:
                return func(*args, **kwargs)
            finally:
                finished.set()
        return await actual_dispatch(wrapper)

    monkeypatch.setattr(runtime, "_prepare_current_navigation_release_check", delayed_prepare)
    monkeypatch.setattr(runtime, "run_runtime_interactive", tracked)
    task = asyncio.create_task(runtime.commit_materialization_publication(r.room, publication,
        request_id=request_id, scenario_id="family_tasks"))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        if interruption == "cancelled":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert convergence.claim_navigation(r.room, "nav:" + uuid.uuid4().hex,
                target=convergence.NavigationTarget("stable_screen"))
            release.set()
            with pytest.raises((convergence.NavigationSuperseded, runtime._StaleRebuildRequestError)):
                await task
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 10)
    assert convergence.navigation_selector_persistence(r.room, request_id) is None
    assert not convergence.current_navigation_projection(r.room)["ready"]
    assert index.observe_workspace_manifest(r.room) == before
    assert Y.encode_state_vector(doc) == vector


def test_locked_selector_retry_rechecks_current_application_access(native_launcher, monkeypatch):
    import time
    import uuid
    from adaos.services.workspaces import index
    from adaos.services.workspaces.selection_recovery import read_deferred_selection

    r = native_launcher
    request_id = "nav:selector-current-access-" + uuid.uuid4().hex
    _, identity = _placed_navigation_access(r, request_id)
    receipt = convergence.confirm_navigation_selection(r.room, request_id, "family_tasks", identity=identity)
    before = index.observe_workspace_manifest(r.room)
    actual_enqueue = index._enqueue_current_scenario_overlay
    queued = []
    def capture(room, pending):
        queued.append((room, pending))
        return {"accepted": True, "pending": True}

    monkeypatch.setenv("ADAOS_SCENARIO_OVERLAY_BUSY_TIMEOUT_MS", "25")
    with monkeypatch.context() as mp:
        mp.setattr(index, "_enqueue_current_scenario_overlay", capture)
        with r.ctx.sql.connect() as locker:
            locker.execute("BEGIN IMMEDIATE")
            try:
                result = index.apply_navigation_selector_receipt(receipt)
                assert result["state"] == "deferred" and result["reason"] == "sqlite_locked"
            finally:
                locker.rollback()
    assert len(queued) == 1 and queued[0][0] == r.room
    deferred = queued[0][1].deferred_selection
    assert deferred is not None and deferred.receipt == receipt
    assert deferred.expected_revision == before.selection_revision
    durable = read_deferred_selection(r.room)
    assert durable is not None and durable.expected_revision == deferred.expected_revision
    assert durable.receipt.request_id == receipt.request_id
    assert durable.receipt.target.desktop_access == receipt.target.desktop_access
    assert durable.receipt.runtime_authority_digest == receipt.runtime_authority_digest
    r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision, issuer_ref=r.owner.actor.ref())
    actual_enqueue(*queued[0])
    end = time.monotonic() + 5
    while time.monotonic() < end:
        observed = convergence.navigation_selector_persistence(r.room, request_id)
        with index._WORKSPACE_SCHEMA_LOCK:
            worker_done = index._CURRENT_SCENARIO_OVERLAY_WORKER is None
        if observed["state"] == "failed" and worker_done:
            break
        time.sleep(.02)
    assert observed["state"] == "failed" and observed["reason"] == "desktop_access_denied"
    assert worker_done
    assert index.observe_workspace_manifest(r.room) == before
    assert read_deferred_selection(r.room) is None


def test_navigation_policy_reuses_application_authority_from_an_execution_context(native_launcher, tmp_path):
    from adaos.services.agent_context import use_ctx
    from adaos.services.desktop_applications import require_desktop_navigation_policy
    from adaos.services.policy.caller import CallerAccessDenied

    r = native_launcher
    execution = SimpleNamespace(authority_context=r.ctx, authority_state_dir=r.store.state_dir,
                                paths=SimpleNamespace(state_dir=lambda: tmp_path / "isolated-runtime-state"))
    expected = require_desktop_navigation_policy(r.room, r.visitor,
        application_id=r.beta.application_id, release_digest=r.beta.release_digest)
    with use_ctx(execution):
        assert require_desktop_navigation_policy(r.room, r.visitor, bound=expected,
            application_id=r.beta.application_id, release_digest=r.beta.release_digest) == expected
        r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision, issuer_ref=r.owner.actor.ref())
        with pytest.raises(CallerAccessDenied, match="desktop_application_unavailable"):
            require_desktop_navigation_policy(r.room, r.visitor, bound=expected,
                application_id=r.beta.application_id, release_digest=r.beta.release_digest)


def test_selector_rechecks_after_actual_writer_admission(native_launcher, monkeypatch):
    import threading
    import uuid
    from adaos.services.workspaces import index

    r = native_launcher
    request_id = "nav:selector-after-writer-" + uuid.uuid4().hex
    _, identity = _placed_navigation_access(r, request_id)
    receipt = convergence.confirm_navigation_selection(r.room, request_id, "family_tasks", identity=identity)
    before = index.observe_workspace_manifest(r.room)
    started = threading.Event()
    results = []
    errors = []
    def apply():
        started.set()
        try:
            results.append(index.apply_navigation_selector_receipt(receipt))
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setenv("ADAOS_SCENARIO_OVERLAY_BUSY_TIMEOUT_MS", "1000")
    with r.ctx.sql.connect() as locker:
        locker.execute("BEGIN IMMEDIATE")
        worker = threading.Thread(target=apply)
        worker.start()
        try:
            assert started.wait(2)
            r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision, issuer_ref=r.owner.actor.ref())
        finally:
            locker.rollback()
    worker.join(timeout=5)
    assert not worker.is_alive() and not errors
    assert results[0]["state"] == "failed" and results[0]["reason"] == "desktop_access_denied"
    assert index.observe_workspace_manifest(r.room) == before


def test_addressed_launcher_observes_logical_and_placed_owner_without_effect(native_launcher):
    from adaos.services.applications.runtime_selection import addressed_scenario_release_observation
    from adaos.services.scenario.application_switch_observation import observe_application_launcher
    r = native_launcher
    channel = r.store.read_application_runtime_channel(r.beta.application_id)
    assert channel.placements == ()
    native = addressed_scenario_release_observation(r.ctx, r.room, "family_tasks", workspace_is_dev=False)
    before_fence = convergence.current_navigation_fence(r.room)
    result = observe_application_launcher(r.room, "family_tasks", r.expectation, r.owner)
    assert result["state"] == "ready" and result["placement_state"] == "logical"
    assert result["runtime_authority_digest"] == native.digest
    assert r.store.read_application_runtime_channel(r.beta.application_id) == channel
    assert convergence.current_navigation_fence(r.room) == before_fence
    # An actual independent owner placement changes the observation; the
    # passive launcher read still neither creates nor changes that placement.
    placement = r.store.save_runtime_selection(channel.selected_edition.place(r.room, revision=1),
        expected_revision=0, join_existing=True, expected_edition_revision=channel.edition_revision)
    addressed = r.store.read_application_runtime_channel(r.beta.application_id)
    native_after = addressed_scenario_release_observation(r.ctx, r.room, "family_tasks", workspace_is_dev=False)
    placed = observe_application_launcher(r.room, "family_tasks", r.expectation, r.owner)
    assert placed["state"] == "ready" and placed["placement_state"] == "placed"
    assert placed["runtime_authority_digest"] == native_after.digest != result["runtime_authority_digest"]
    assert addressed.placement(r.room) == placement and r.store.read_application_runtime_channel(r.beta.application_id) == addressed
    # Actual room membership elsewhere cannot make this prepared tile stale.
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    other = r.store.save_runtime_selection(addressed.selected_edition.place("independent-room"),
        expected_revision=0, join_existing=True, expected_edition_revision=addressed.edition_revision)
    joined = r.store.read_application_runtime_channel(r.beta.application_id)
    assert joined.placements_revision == addressed.placements_revision + 1
    assert joined.placement_generation(r.room) == addressed.placement_generation(r.room)
    unchanged = observe_application_launcher(r.room, "family_tasks", r.expectation, r.owner)
    assert unchanged["state"] == "ready" and unchanged["runtime_authority_digest"] == placed["runtime_authority_digest"]
    owner_channel = ApplicationRuntimeChannel(r.store.state_dir, r.beta.application_id)
    owner_channel.detach_placement(other, expected_channel=joined.review_payload())
    current = observe_application_launcher(r.room, "family_tasks", r.expectation, r.owner)
    assert current["runtime_authority_digest"] == placed["runtime_authority_digest"]
    assert convergence.current_navigation_fence(r.room) == before_fence


def test_addressed_launcher_does_not_substitute_release_or_fabricate_installed_placement(native_launcher):
    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.services.applications.runtime_selection import addressed_scenario_release_observation
    from adaos.services.scenario.application_switch_observation import observe_application_launcher
    r = native_launcher
    wrong = ApplicationReleaseExpectation(r.beta.application_id, "sha256:" + "f"*64)
    result = observe_application_launcher(r.room, "family_tasks", wrong, r.owner)
    assert result["state"] == "changing" and "runtime_authority_digest" not in result and "release_digest" not in result
    expectation = ApplicationReleaseExpectation(r.stable.application_id, r.stable.release_digest)
    native = addressed_scenario_release_observation(r.ctx, r.room, "stable_screen", workspace_is_dev=False)
    before = r.store.read_application_runtime_channel(r.stable.application_id)
    stable = observe_application_launcher(r.room, "stable_screen", expectation, r.owner)
    assert stable["state"] == "ready" and stable["placement_state"] == "installed"
    assert stable["runtime_authority_digest"] == native.digest
    assert r.store.read_application_runtime_channel(r.stable.application_id) == before


def test_addressed_launcher_current_delegated_policy_precedes_native_discovery(native_launcher, monkeypatch):
    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.services.applications import runtime_selection
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.scenario.application_switch_observation import observe_application_launcher
    r = native_launcher
    assert observe_application_launcher(r.room, "family_tasks", r.expectation, r.visitor)["state"] == "ready"
    r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision, issuer_ref=r.owner.actor.ref())
    monkeypatch.setattr(runtime_selection, "addressed_scenario_release_observation",
                        lambda *_a, **_k: pytest.fail("denied subject reached native channel discovery"))
    with pytest.raises(CallerAccessDenied, match="desktop_application_unavailable"):
        observe_application_launcher(r.room, "family_tasks", r.expectation, r.visitor)
    with pytest.raises(CallerAccessDenied, match="desktop_application_unavailable"):
        observe_application_launcher(r.room, "family_tasks",
            ApplicationReleaseExpectation(r.beta.application_id, "sha256:"+"f"*64), r.visitor)


@pytest.mark.parametrize("changed", ["grant", "cut", "expiry"])
def test_addressed_launcher_rechecks_current_authority_and_policy_before_disclosure(native_launcher, monkeypatch, changed):
    from adaos.services.applications import runtime_selection
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.scenario.application_switch_observation import observe_application_launcher
    r = native_launcher
    original = runtime_selection.addressed_scenario_release_observation
    def observe_and_change(*a, **kw):
        result = original(*a, **kw)
        if changed == "grant":
            r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision, issuer_ref=r.owner.actor.ref())
        elif changed == "cut":
            app = r.store.get_application(r.beta.application_id)
            r.store.save_application(replace(app, revision=app.revision+1, display={"title": "changed"}),
                                     expected_revision=app.revision)
        else:
            r.activation.save({**r.fact, "expires_at": (datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()})
        return result
    monkeypatch.setattr(runtime_selection, "addressed_scenario_release_observation", observe_and_change)
    if changed == "grant":
        with pytest.raises(CallerAccessDenied, match="desktop_application_unavailable"):
            observe_application_launcher(r.room, "family_tasks", r.expectation, r.visitor)
    else:
        result = observe_application_launcher(r.room, "family_tasks", r.expectation, r.owner)
        assert result["state"] == ("changing" if changed == "cut" else "unavailable")
        assert "runtime_authority_digest" not in result
    assert r.store.read_application_runtime_channel(r.beta.application_id).placements == ()


def test_delegated_application_group_reuses_one_actor_chain_and_observes_revoked_grants(native_launcher, monkeypatch):
    import time

    from adaos.domain.personalization_access import SessionKey, SubjectRef
    from adaos.services.desktop_access import DesktopPrincipal
    from adaos.services.desktop_applications import observe_desktop_navigation_applications
    from test_application_registry_navigation import application, release

    fixture = native_launcher
    session_id = "launcher-group-session"
    fixture.policy.access.put_session(SessionKey(session_id=session_id, key_id="launcher-group-fixture",
                                                subject=fixture.visitor.actor, expires_at=time.time() + 3600))
    principal = DesktopPrincipal(SubjectRef("session", session_id), session_id)
    allowed = (fixture.beta.application_id, fixture.beta.release_digest)
    addresses = [allowed]
    for index in range(8):
        value = fixture.store.save_application(application(f"other-launcher-{index}"), expected_revision=0)
        record = fixture.store.put_release(release(value))
        addresses.append((record.application_id, record.release_digest))

    get_session = fixture.policy.access.store.get_session
    lookups = []

    def observe_session(key):
        lookups.append(key)
        return get_session(key)

    monkeypatch.setattr(fixture.policy.access.store, "get_session", observe_session)
    binding, seen = observe_desktop_navigation_applications(fixture.room, principal, addresses)
    assert seen == frozenset({allowed})
    assert lookups == [session_id] * 4
    fixture.access.revoke_access(fixture.grant.grant_id, expected_revision=fixture.grant.revision,
                                 issuer_ref=fixture.owner.actor.ref())
    _, current = observe_desktop_navigation_applications(fixture.room, principal, addresses, bound=binding)
    assert current == frozenset()


def test_local_sdk_and_http_observe_same_current_native_launcher_and_delegated_policy(native_launcher, monkeypatch):
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import node_api
    from adaos.apps.api.desktop_access import require_desktop_caller
    from adaos.domain.personalization_access import ScopeRef, SessionKey, SubjectRef
    from adaos.sdk.web import webspace_application_launcher_observe
    from adaos.services import node_config, personalization_runtime
    from adaos.services.desktop_access import DesktopPrincipal
    from adaos.services.policy.caller import CallerAccessDenied, verified_caller
    import time

    r = native_launcher
    scope = ScopeRef("subnet", "launcher-sdk-fixture-subnet")
    monkeypatch.setattr(personalization_runtime, "current_subnet_id", lambda *_: scope.id)
    monkeypatch.setattr(personalization_runtime, "current_user_id", lambda *_: r.owner.actor.id)
    monkeypatch.setattr(node_config, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setenv("ADAOS_TOKEN", "fixture-launcher-owner-token")
    session_id = "launcher-sdk-fixture-session"
    r.policy.access.put_session(SessionKey(session_id=session_id, key_id="fixture", subject=r.visitor.actor,
                                          expires_at=time.time() + 3600))
    principal = DesktopPrincipal(SubjectRef("session", session_id), session_id)
    headers = {"X-AdaOS-Desktop-Credential": r.policy.issue_credential(principal)["access_token"]}
    owner_token = {"X-AdaOS-Token": "fixture-launcher-owner-token"}
    app = FastAPI()
    app.add_api_route("/api/node/yjs/webspaces/{webspace_id}/application-launchers/{scenario_id}",
                      node_api.node_yjs_application_launcher_observation,
                      dependencies=[Depends(require_desktop_caller)])
    app.add_api_route("/api/node/yjs/webspaces/{webspace_id}/catalog/{kind}", node_api.node_yjs_catalog_state,
                      dependencies=[Depends(require_desktop_caller)], response_model=None)
    path = f"/api/node/yjs/webspaces/{r.room}/application-launchers/family_tasks"
    catalog_path = f"/api/node/yjs/webspaces/{r.room}/catalog/apps?view=application_launchers"
    expected = {"application_id": r.beta.application_id, "release_digest": r.beta.release_digest}
    native_before = r.store.read_application_runtime_channel(r.beta.application_id)
    evidence = native_launcher.store.get_release(r.beta.application_id, r.beta.release_digest).acceptance_evidence[0]
    assert evidence["details"]["credential"] == "fixture-private-launcher-credential"

    def same_observation(a, b):
        assert {k: v for k, v in a.items() if k != "observed_at"} == {k: v for k, v in b.items() if k != "observed_at"}

    with TestClient(app) as client:
        http = client.get(path, params=expected, headers=headers)
        assert http.status_code == 200 and http.json()["placement_state"] == "logical"
        for credential in (headers, owner_token):
            exported = client.get(catalog_path, headers=credential)
            assert exported.status_code == 200 and exported.headers["Cache-Control"] == "no-store"
            entry = next(item for item in exported.json()["items"] if item["application_id"] == r.beta.application_id)
            assert set(entry) == {"id", "scenario_id", "application_id", "application_release_digest",
                                  "title", "icon", "version", "release_stage", "installed", "pinned"}
            assert entry["application_release_digest"] == r.beta.release_digest
            assert "fixture-private-launcher-" not in exported.text

        navigation = r.store._navigation_projection()
        read_cut = type(navigation).desktop_catalog_cut
        reads = []

        def change_during_catalog_read(projection, **kwargs):
            if not reads:
                app = r.store.get_application(r.beta.application_id)
                r.store.save_application(replace(app, revision=app.revision + 1), expected_revision=app.revision)
            reads.append(kwargs["webspace_id"])
            return read_cut(projection, **kwargs)

        with monkeypatch.context() as concurrent_writer:
            concurrent_writer.setattr(type(navigation), "desktop_catalog_cut", change_during_catalog_read)
            refreshed = client.get(catalog_path, headers=headers)
        assert len(reads) >= 2 and set(reads) == {r.room}
        assert refreshed.status_code == 200 and refreshed.headers["Cache-Control"] == "no-store"
        assert [(item["application_id"], item["application_release_digest"]) for item in refreshed.json()["items"]] == [
            (r.beta.application_id, r.beta.release_digest),
        ]

        with verified_caller(principal.actor, scope):
            sdk = webspace_application_launcher_observe(r.room, "family_tasks", **expected)
            same_observation(sdk, http.json())
            assert "fixture-private-launcher-" not in json.dumps(sdk)
        wrong = {**expected, "release_digest": "sha256:" + "f" * 64}
        with verified_caller(r.owner.actor, scope):
            unavailable = webspace_application_launcher_observe(r.room, "family_tasks", **wrong)
            assert unavailable["state"] == "changing" and "runtime_authority_digest" not in unavailable
            same_observation(unavailable, client.get(path, params=wrong, headers=owner_token).json())
        r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision, issuer_ref=r.owner.actor.ref())
        assert client.get(path, params=expected, headers=headers).status_code == 403
        revoked = client.get(catalog_path, headers=headers)
        assert revoked.status_code == 200 and r.beta.release_digest not in revoked.text
        with verified_caller(principal.actor, scope):
            with pytest.raises(CallerAccessDenied, match="desktop_application_unavailable"):
                webspace_application_launcher_observe(r.room, "family_tasks", **expected)
        r.policy.access.store.update_session(session_id, {"expires_at": time.time() - 1})
        with verified_caller(principal.actor, scope):
            with pytest.raises(CallerAccessDenied):
                webspace_application_launcher_observe(r.room, "family_tasks", **expected)
        assert client.get(path, params=expected, headers=headers).status_code == 403
    assert r.store.read_application_runtime_channel(r.beta.application_id) == native_before


def test_launcher_sdk_does_not_map_unqualified_subject_scope_or_invocation(native_launcher, monkeypatch):
    from adaos.domain.personalization_access import ScopeRef, SubjectRef
    from adaos.sdk.web import application_launcher as sdk
    from adaos.services import node_config, personalization_runtime
    from adaos.services.policy import invocation
    from adaos.services.policy.caller import CallerAccessDenied, verified_caller

    r = native_launcher
    scope = ScopeRef("subnet", "launcher-sdk-fixture-subnet")
    monkeypatch.setattr(personalization_runtime, "current_subnet_id", lambda *_: scope.id)
    monkeypatch.setattr(node_config, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(sdk, "observe_application_launcher", lambda *_: pytest.fail("unqualified scope reached native launcher"))
    def observe():
        return sdk.webspace_application_launcher_observe(r.room, "family_tasks",
            application_id=r.beta.application_id, release_digest=r.beta.release_digest)

    with pytest.raises(CallerAccessDenied, match="launcher_scope_denied"):
        observe()
    for actor, actual_scope in ((r.owner.actor, None), (r.owner.actor, ScopeRef("webspace", r.room)),
                                (r.owner.actor, ScopeRef("subnet", "another-subnet")),
                                (SubjectRef("external", "root-mcp.fixture"), scope),
                                (SubjectRef("service", "fixture-service"), scope)):
        with verified_caller(actor, actual_scope):
            with pytest.raises(CallerAccessDenied, match="launcher_scope_denied"):
                observe()
    with verified_caller(r.owner.actor, scope):
        with monkeypatch.context() as guard:
            guard.setattr(node_config, "load_config", lambda: SimpleNamespace(role="member"))
            result = observe()
            assert result["state"] == "unavailable" and result["reason"] == "launcher_local_hub_required"
            assert "runtime_authority_digest" not in result
        with monkeypatch.context() as guard:
            guard.setattr(invocation, "current_envelope", lambda: object())
            with pytest.raises(CallerAccessDenied, match="launcher_scope_denied"):
                observe()
        with pytest.raises(ValueError, match="invalid_application_launcher"):
            sdk.webspace_application_launcher_observe(" ", "family_tasks",
                application_id=r.beta.application_id, release_digest=r.beta.release_digest)


def test_launcher_sdk_discovery_describes_exact_ready_and_nonready_contract(native_launcher, monkeypatch):
    from jsonschema import Draft202012Validator
    from adaos.domain.personalization_access import ScopeRef
    from adaos.sdk.core.exporter import _public_facade_symbols
    from adaos.sdk.web import webspace_application_launcher_observe
    from adaos.services import node_config, personalization_runtime
    from adaos.services.policy.caller import verified_caller

    r = native_launcher
    scope = ScopeRef("subnet", "launcher-sdk-fixture-subnet")
    monkeypatch.setattr(personalization_runtime, "current_subnet_id", lambda *_: scope.id)
    monkeypatch.setattr(node_config, "load_config", lambda: SimpleNamespace(role="hub"))
    symbol = next(s for s in _public_facade_symbols("compact")
                  if s["name"] == "adaos.sdk.web.webspace_application_launcher_observe")
    assert symbol["meta"]["boundedness"] == {"kind": "addressed_read", "maximum_items": 1}
    support = symbol["meta"]["runtime_support"]
    assert support["sdk_ingress"] == "verified_local_desktop_subnet"
    assert support["application_invocation_mapping"] == support["root_mcp_personalization_mapping"] == "unsupported"
    assert support["read_modes"] == ["current"] and support["execution_or_mutation_authority"] is False
    validator = Draft202012Validator(symbol["output_schema"])
    with verified_caller(r.owner.actor, scope):
        ready = webspace_application_launcher_observe(r.room, "family_tasks",
            application_id=r.beta.application_id, release_digest=r.beta.release_digest)
        changed = webspace_application_launcher_observe(r.room, "family_tasks",
            application_id=r.beta.application_id, release_digest="sha256:" + "f"*64)
    assert ready["state"] == "ready" and changed["state"] == "changing"
    assert validator.is_valid(ready) and validator.is_valid(changed)
    assert not validator.is_valid({**ready, "runtime_authority_digest": "invalid"})
    assert not validator.is_valid({**changed, "runtime_authority_digest": ready["runtime_authority_digest"]})


@pytest.mark.parametrize("observation", ["ready", "revoked", "changing"])
def test_paired_member_switch_menu_requires_current_exact_application_access(
    native_launcher, monkeypatch, observation,
):
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import node_api
    from adaos.apps.api.desktop_access import require_desktop_caller
    from adaos.domain.personalization_access import SessionKey, SubjectRef
    from adaos.services.desktop_access import DesktopPrincipal
    from adaos.services.scenario import application_switch_observation as switches

    r = native_launcher
    session = SubjectRef("session", "delegated-warm-room")
    r.policy.access.put_session(SessionKey(session_id=session.id, key_id="paired", subject=r.visitor.actor))
    credential = r.policy.issue_credential(DesktopPrincipal(session, session.id))
    monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
    beta = ("family_tasks", r.beta.application_id, r.beta.release_digest)
    private = ("stable_screen", r.stable.application_id, r.stable.release_digest)

    def identity(item):
        scenario, application_id, release_digest = item
        return runtime.canonical_materialization_identity(webspace_id=r.room, scenario_id=scenario,
            user_id="guest", application_id=application_id, application_release_digest=release_digest)

    monkeypatch.setattr(convergence, "snapshot", lambda _: {"complete": True, "identity": identity(beta)})
    resident = (SimpleNamespace(identity=identity(beta)), SimpleNamespace(identity=identity(private)))
    monkeypatch.setattr(runtime._RUNTIME.cache, "resident_payload_identities", lambda *_args, **_kwargs: resident)
    observed = []

    def result(webspace_id, *, timing_sink, workspace_row, eligible_placements):
        assert webspace_id == workspace_row.workspace_id == r.room
        observed.append(eligible_placements)
        if observation == "revoked":
            r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision, issuer_ref=r.owner.actor.ref())
        if observation == "changing":
            return switches.unavailable_application_switches(
                webspace_id, "observation_changed", state="changing", condition="rebuild_changed",
            )
        return {"state": "ready", "entries": [{"scenario_id": beta[0], "application_id": beta[1],
                "release_digest": beta[2], "runtime_authority_digest": "sha256:" + "1" * 64,
                "title": "Family", "view_state": "warm_view", "execution_state": "unknown",
                "observed_service_count": 0, "recent": True, "selectable": True}]}

    monkeypatch.setattr(switches, "observe_application_switches", result)
    app = FastAPI()
    app.add_api_route("/api/node/yjs/webspaces/{webspace_id}/application-switches",
                      node_api.node_yjs_application_switches, dependencies=[Depends(require_desktop_caller)])
    before = r.store.read_application_runtime_channel(r.beta.application_id)
    with TestClient(app) as client:
        response = client.get(f"/api/node/yjs/webspaces/{r.room}/application-switches",
            headers={"X-AdaOS-Desktop-Credential": credential["access_token"]})
    assert response.status_code == 200 and observed == [frozenset({beta})]
    payload = response.json()
    assert private[1] not in response.text and private[2] not in response.text
    if observation == "revoked":
        assert not payload["entries"] and payload["reason"] == "visibility_profile_unqualified"
    elif observation == "changing":
        assert payload["state"] == "changing" and payload["reason"] == "observation_changed"
        assert payload["entries"] == [] and "condition" not in payload and beta[2] not in response.text
    else:
        assert payload["entries"][0]["view_state"] == "warm_view"
        assert payload["entries"][0]["release_digest"] == beta[2]
        assert payload["runtime_authority_precondition"] == "application_runtime_authority.v1"
    assert r.store.read_application_runtime_channel(r.beta.application_id) == before


@pytest.fixture
def observation_fixture(monkeypatch, tmp_path):
    from adaos.services import application_registry_projection as registry_module
    from adaos.services.workspaces import index

    webspace = "owner-observation"
    for name in ("_projections", "_navigations", "_navigation_requests", "_selector_commits", "_browser_navigation_sequences"):
        monkeypatch.setattr(convergence, name, OrderedDict())
    cache = WebspaceCacheState()
    monkeypatch.setattr(runtime, "_RUNTIME", replace(runtime._RUNTIME, cache=cache))
    monkeypatch.setattr(runtime, "get_ctx", lambda: SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path)))
    row = SimpleNamespace(is_dev=False, effective_source_mode="workspace")
    workspace_reads = []
    def get_workspace(target):
        assert target == webspace
        workspace_reads.append(target)
        return row
    monkeypatch.setattr(index, "observe_workspace_manifest", get_workspace)
    monkeypatch.setattr(index, "get_workspace", lambda *_: pytest.fail("passive read entered Workspace mutation owner"))
    monkeypatch.setattr(index, "ensure_workspace", lambda *_: pytest.fail("passive observation created a Workspace"))
    names = ("active", "warm", "recent", "preparing", "background", "stale", "private", "foreign")
    rows = tuple((name, name.title(), "apps-outline", "", f"app-{name}") for name in names)
    from adaos.services.applications.registry_navigation import MaterializationReadCut
    basis = runtime.ScenarioSwitchIdentityBasis(
        webspace, "workspace", MaterializationReadCut(7, "epoch", "desktop-cut"), "skills", rows, {},
    )
    def prepare(*_, workspace_row, timing_sink=None):
        assert workspace_row is row
        return basis
    def overlay(_, *, workspace_row):
        assert workspace_row is row
        return {}
    monkeypatch.setattr(runtime, "prepare_scenario_switch_identity_basis", prepare)
    monkeypatch.setattr(runtime, "_scenario_identity_desktop_overlay", overlay)
    cut = {"current": True}
    def batch(refs, *, webspace_id, expected_cut):
        assert webspace_id == webspace and expected_cut == basis.registry_cut
        return SimpleNamespace(records=tuple(SimpleNamespace(component_ref=ref, selections=(SimpleNamespace(
            webspace_id=webspace, application_id=f"app-{ref[9:]}", release_digest=f"sha256:{ref[9:]}",
        ),)) for ref in refs))
    monkeypatch.setattr(registry_module, "ApplicationRegistryProjection", lambda _:
                        SimpleNamespace(navigation=SimpleNamespace(
                            materialization_cut_current=lambda observed, **_: observed == basis.registry_cut and cut["current"],
                            scenario_open_candidates=batch)))

    def identity(name, *, release=None, user=None, room=None):
        return runtime.canonical_materialization_identity(
            webspace_id=room or webspace, scenario_id=name, source_fingerprint="source",
            application_id=f"app-{name}", application_release_digest=release or f"sha256:{name}", user_id=user,
        )

    def selected(**kwargs):
        assert kwargs["basis"] is basis and kwargs["require_addressed"] is True
        name = kwargs["scenario_id"]
        kwargs["authority_sink"]["runtime_root_ref"] = "workspace"
        kwargs["authority_sink"]["selected_placement"] = True
        return identity(name)

    monkeypatch.setattr(runtime, "_scenario_switch_materialization_identity", selected)
    status = {"status": "ready", "pending": False, "request_id": "nav:active", "scenario_id": "active"}
    monkeypatch.setattr(runtime, "describe_webspace_rebuild_state", lambda _: dict(status))
    services = (
        service_supervisor.ApplicationServiceExecutionObservation("app-warm", "sha256:warm", "workspace", "one", "running"),
        service_supervisor.ApplicationServiceExecutionObservation("app-background", "sha256:background", "workspace", "two", "listener_ready"),
        # A healthy process of a different release cannot warm the current view.
        service_supervisor.ApplicationServiceExecutionObservation("app-stale", "sha256:old", "workspace", "three", "running"),
    )
    monkeypatch.setattr(service_supervisor, "observe_application_service_execution", lambda *_: (services, False))

    def publish(name):
        request = f"nav:{name}"
        assert convergence.claim_navigation(webspace, request, target=convergence.NavigationTarget(name))
        convergence.publish(webspace, {
            "generation": name, "scenario_id": name, "payload_hash": name, "navigation_id": request,
            "complete": True, "identity": identity(name),
        })

    for name in ("recent", "warm", "active"):
        publish(name)
    for value in (identity("warm"), identity("stale", release="sha256:old"),
                  identity("private", user="different"), identity("foreign", room="other")):
        key = runtime._materialized_webspace_cache_key(value, cache_mode="payload_only")
        cache.put_materialized_webspace(key, {
            "identity": value, "cache_mode": "payload_only", "materialized_payload": {
                "webspace_id": value["webspace_id"], "scenario_id": value["scenario_id"], "metadata": {
                    "materialization": {"identity": value},
                    "application": {"id": value["application_id"], "release_digest": value["application_release_digest"]},
                },
            },
            "_cache_size_bytes": 100, "created_at": 1.0,
        }, max_entries=16, max_bytes=10240)
    return SimpleNamespace(webspace=webspace, cache=cache, basis=basis, identity=identity, status=status, cut=cut, row=row,
                           workspace_reads=workspace_reads, batch=batch)


def test_switch_observation_distinguishes_residency_history_execution_and_preparation(observation_fixture):
    fixture = observation_fixture
    lru = tuple(fixture.cache._materialized_webspaces)
    result = observe_application_switches(fixture.webspace)
    assert result["state"] == "ready"
    assert fixture.workspace_reads == [fixture.webspace, fixture.webspace]
    assert result["open_precondition"] == "application_release.v1"
    entries = {item["scenario_id"]: item for item in result["entries"]}
    assert set(entries) == {"active", "warm", "recent", "background"}
    assert entries["active"]["view_state"] == "foreground"
    assert entries["warm"]["view_state"] == "warm_view"
    assert entries["warm"]["execution_state"] == "running"
    assert entries["recent"]["view_state"] == "cold"
    assert entries["recent"]["execution_state"] == "unknown"
    assert entries["background"]["view_state"] == "cold"
    assert entries["background"]["execution_state"] == "listener_ready"
    assert tuple(fixture.cache._materialized_webspaces) == lru  # no LRU touch

    key = runtime._materialized_webspace_cache_key(fixture.identity("warm"), cache_mode="payload_only")
    fixture.cache.discard_materialized_webspace(key)
    assert convergence.claim_navigation(fixture.webspace, "nav:preparing", target=convergence.NavigationTarget("preparing"))
    fixture.status.update(status="running", pending=True, request_id="nav:preparing", scenario_id="preparing")
    changed = {item["scenario_id"]: item for item in observe_application_switches(fixture.webspace)["entries"]}
    assert changed["active"]["view_state"] == "retained"
    assert changed["preparing"]["view_state"] == "preparing"
    assert changed["preparing"]["selectable"] is False
    assert changed["warm"]["view_state"] == "cold"
    assert changed["warm"]["execution_state"] == "running"


@pytest.mark.parametrize("release,expanded", [("sha256:warm", ["warm"]), ("sha256:replaced", [])])
def test_delegated_switch_candidates_require_an_exact_open_witness(observation_fixture, monkeypatch, release, expanded):
    fixture = observation_fixture
    tested = []
    original = runtime._scenario_switch_materialization_identity

    def observe(**kwargs):
        tested.append(kwargs["scenario_id"])
        return original(**kwargs)

    monkeypatch.setattr(runtime, "_scenario_switch_materialization_identity", observe)
    monkeypatch.setattr(service_supervisor, "observe_application_service_execution",
                        lambda *_: pytest.fail("delegated view read must not enumerate service owners"))
    result = observe_application_switches(fixture.webspace,
        eligible_placements=frozenset({("warm", "app-warm", release)}))
    assert tested == expanded
    assert result["state"] == "ready" and result["entries"] == []


def test_changed_authority_cut_never_returns_obsolete_warm_entries(observation_fixture):
    fixture = observation_fixture
    fixture.cut["current"] = False
    result = observe_application_switches(fixture.webspace)
    assert result["state"] == "changing"
    assert result["reason"] == "observation_changed"
    assert result["condition"] == "registry_cut_changed"
    assert result["entries"] == []


@pytest.mark.parametrize("condition", [
    "workspace_scope_changed", "desktop_overlay_changed", "navigation_fence_changed",
    "projection_changed", "rebuild_changed", "owner_observation_unavailable",
])
def test_observes_first_changed_owner_condition_without_stale_entries(observation_fixture, monkeypatch, condition):
    from adaos.services.workspaces import index

    fixture = observation_fixture
    resolve = runtime._scenario_switch_materialization_identity
    changed = False
    resolved = []

    def unavailable(*args, **kwargs):
        raise OSError("private owner diagnostic")

    def resolve_during_change(**kwargs):
        nonlocal changed
        resolved.append(kwargs["scenario_id"])
        result = resolve(**kwargs)
        if changed:
            return result
        changed = True
        if condition == "workspace_scope_changed":
            monkeypatch.setattr(index, "observe_workspace_manifest", lambda _: None)
            monkeypatch.setattr(runtime, "_scenario_identity_desktop_overlay",
                                lambda *_, **__: pytest.fail("read after changed workspace scope"))
        elif condition == "desktop_overlay_changed":
            monkeypatch.setattr(runtime, "_scenario_identity_desktop_overlay", lambda *_, **__: {"changed": True})
        elif condition == "navigation_fence_changed":
            monkeypatch.setattr(convergence, "current_navigation_fence", lambda _: "nav:new")
        elif condition == "projection_changed":
            projected = convergence._projections[fixture.webspace]
            monkeypatch.setitem(convergence._projections, fixture.webspace, {**projected, "generation": "new"})
        elif condition == "rebuild_changed":
            fixture.status.update(status="running", pending=True)
        else:
            monkeypatch.setattr(index, "observe_workspace_manifest", unavailable)
        return result

    monkeypatch.setattr(runtime, "_scenario_switch_materialization_identity", resolve_during_change)
    result = observe_application_switches(fixture.webspace)
    assert result["state"] == "changing"
    assert result["reason"] == "observation_changed"
    assert result["condition"] == condition
    assert result["entries"] == []
    assert "private owner diagnostic" not in repr(result)
    if condition in {"navigation_fence_changed", "projection_changed", "rebuild_changed"}:
        assert resolved == ["active"]
        assert fixture.workspace_reads == [fixture.webspace]


def test_candidate_cut_unavailable_is_diagnosed_without_expansion(observation_fixture, monkeypatch):
    from adaos.services import application_registry_projection as registry_module

    fixture = observation_fixture
    def candidates(*_, **__):
        raise RuntimeError("candidate cut replaced")
    monkeypatch.setattr(registry_module, "ApplicationRegistryProjection", lambda _:
        SimpleNamespace(navigation=SimpleNamespace(scenario_open_candidates=candidates)))
    monkeypatch.setattr(runtime, "_scenario_switch_materialization_identity",
                        lambda **_: pytest.fail("failed cut expanded candidate"))
    result = observe_application_switches(fixture.webspace)
    assert result["state"] == "changing" and result["entries"] == []
    assert result["condition"] == "candidate_cut_unavailable"


def test_switch_observation_discards_superseded_candidates_before_materialization_reads(observation_fixture, monkeypatch):
    from adaos.services import application_registry_projection as registry_module

    fixture = observation_fixture

    def candidates(*args, **kwargs):
        result = fixture.batch(*args, **kwargs)
        assert convergence.claim_navigation(fixture.webspace, "nav:replacement",
                                            target=convergence.NavigationTarget("warm"))
        return result

    monkeypatch.setattr(registry_module, "ApplicationRegistryProjection", lambda _:
        SimpleNamespace(navigation=SimpleNamespace(scenario_open_candidates=candidates)))
    monkeypatch.setattr(runtime, "_scenario_switch_materialization_identity",
                        lambda **_: pytest.fail("a superseded switch observation resolved a candidate"))
    result = observe_application_switches(fixture.webspace)
    assert result["state"] == "changing" and result["entries"] == []
    assert result["condition"] == "navigation_fence_changed"


def test_current_cache_envelope_cannot_certify_a_different_release_payload(observation_fixture):
    fixture = observation_fixture
    identity = fixture.identity("warm")
    key = runtime._materialized_webspace_cache_key(identity, cache_mode="payload_only")
    # A stale reconstruction or older disk hydration must not acquire a
    # warm label merely from the identity on its cache envelope.
    fixture.cache._materialized_webspaces[key]["materialized_payload"]["metadata"]["application"]["release_digest"] = "sha256:old"
    assert not fixture.cache.resident_payload_matches(key, identity)
    assert fixture.cache.get_materialized_webspace(key, identity=identity, cache_mode="payload_only") is None
    entry = next(item for item in observe_application_switches(fixture.webspace)["entries"] if item["scenario_id"] == "warm")
    assert entry["view_state"] == "cold"
    assert entry["execution_state"] == "running"


@pytest.mark.parametrize("actual_digest,expected_digest,match", [
    ("sha256:" + "a" * 64, "sha256:" + "a" * 64, True),
    ("sha256:" + "b" * 64, "sha256:" + "a" * 64, False),
    (None, "sha256:" + "a" * 64, False),
    ("sha256:" + "a" * 64, None, False),
    (None, None, True),
])
def test_same_release_payload_must_carry_its_actual_runtime_witness(
    observation_fixture, actual_digest, expected_digest, match,
):
    fixture = observation_fixture
    identity = runtime.canonical_materialization_identity(
        webspace_id=fixture.webspace, scenario_id="warm", source_fingerprint="source",
        application_id="app-warm", application_release_digest="sha256:warm",
        runtime_authority_digest=expected_digest,
    )
    actual = {**identity}
    if actual_digest:
        actual["runtime_authority_digest"] = actual_digest
    else:
        actual.pop("runtime_authority_digest", None)
    key = runtime._materialized_webspace_cache_key(identity, cache_mode="payload_only")
    record = {
        "identity": identity, "cache_mode": "payload_only", "materialized_payload": {
            "webspace_id": identity["webspace_id"], "scenario_id": identity["scenario_id"],
            "metadata": {"materialization": {"identity": actual},
                "application": {"id": identity["application_id"], "release_digest": identity["application_release_digest"]}},
        }, "_cache_size_bytes": 100, "created_at": 1.0,
    }
    fixture.cache.put_materialized_webspace(key, record, max_entries=16, max_bytes=10240)
    assert fixture.cache.resident_payload_matches(key, identity) is match
    assert bool(fixture.cache.get_materialized_webspace(key, identity=identity, cache_mode="payload_only")) is match
    assert any(item.cache_key == key for item in fixture.cache.resident_payload_identities(fixture.webspace)) is match


def test_unprepared_profile_does_not_load_resident_payload_or_service_owners(observation_fixture, monkeypatch):
    monkeypatch.setattr(runtime, "prepare_scenario_switch_identity_basis", lambda *_, **__: None)
    monkeypatch.setattr(service_supervisor, "observe_application_service_execution",
                        lambda *_: pytest.fail("unprepared read must not enumerate service owners"))
    result = observe_application_switches(observation_fixture.webspace)
    assert result["state"] == "unavailable" and result["entries"] == []


@pytest.mark.parametrize("cuts,state,service_reads", [
    (("cut", "cut"), "ready", 1),
    ((None,), "unavailable", 0),
    (("cut", "changed"), "changing", 1),
])
def test_empty_switcher_qualifies_owner_cut_without_shared_content_expansion(
    tmp_path, monkeypatch, cuts, state, service_reads,
):
    from adaos.services import application_registry_projection as registry_module
    from adaos.services.workspaces import index

    room = "empty-observation"
    for name in ("_projections", "_navigations", "_navigation_requests", "_selector_commits", "_browser_navigation_sequences"):
        monkeypatch.setattr(convergence, name, OrderedDict())
    monkeypatch.setattr(runtime, "_RUNTIME", replace(runtime._RUNTIME, cache=WebspaceCacheState()))
    monkeypatch.setattr(runtime, "get_ctx", lambda: SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path)))
    row = SimpleNamespace(is_dev=False, effective_source_mode="workspace")
    monkeypatch.setattr(index, "observe_workspace_manifest", lambda _: row)
    monkeypatch.setattr(runtime, "describe_webspace_rebuild_state", lambda _: {})
    monkeypatch.setattr(runtime, "prepare_scenario_switch_identity_basis",
                        lambda *a, **k: pytest.fail("empty candidate set expanded shared content"))
    cut_iterator = iter(cuts)
    monkeypatch.setattr(registry_module, "ApplicationRegistryProjection", lambda _:
        SimpleNamespace(navigation=SimpleNamespace(desktop_catalog_cut=lambda **_: next(cut_iterator))))
    observed = []
    monkeypatch.setattr(service_supervisor, "observe_application_service_execution",
                        lambda _: (observed.append(True) or (), False))
    timings = {}
    result = observe_application_switches(room, timing_sink=timings)
    assert result["state"] == state and result["entries"] == []
    assert len(observed) == service_reads
    if state == "ready":
        assert timings["shared_basis"] == 0.0 and result["truncated"] is False
    if state == "changing":
        assert result["condition"] == "registry_cut_changed"


def test_running_service_without_resident_view_still_uses_exact_basis(observation_fixture, monkeypatch):
    from adaos.services import application_registry_projection as registry_module
    fixture = observation_fixture
    for name in ("_projections", "_navigations", "_navigation_requests", "_selector_commits", "_browser_navigation_sequences"):
        monkeypatch.setattr(convergence, name, OrderedDict())
    fixture.cache.clear_materialized_webspaces()
    monkeypatch.setattr(registry_module, "ApplicationRegistryProjection", lambda _:
        SimpleNamespace(navigation=SimpleNamespace(desktop_catalog_cut=lambda **_: "current",
            materialization_cut_current=lambda observed, **_: observed == fixture.basis.registry_cut,
            scenario_open_candidates=fixture.batch)))
    result = observe_application_switches(fixture.webspace)
    assert result["state"] == "ready"
    assert any(item["scenario_id"] == "background" and item["view_state"] == "cold"
               and item["execution_state"] == "listener_ready" for item in result["entries"])


def test_switch_observation_consumes_initial_attachment_row_but_rechecks_current_workspace(observation_fixture):
    fixture = observation_fixture
    fixture.row.workspace_id = fixture.webspace
    result = observe_application_switches(fixture.webspace, workspace_row=fixture.row)
    assert result["state"] == "ready"
    assert fixture.workspace_reads == [fixture.webspace]
    fixture.row.workspace_id = "other"
    rejected = observe_application_switches(fixture.webspace, workspace_row=fixture.row)
    assert rejected["state"] == "unavailable" and rejected["entries"] == []
    assert fixture.workspace_reads == [fixture.webspace]
