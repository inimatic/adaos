from collections import OrderedDict
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.services.scenario import webspace_runtime as runtime
from adaos.services.scenario.application_switch_observation import observe_application_switches
from adaos.services.scenario.webspace_components.cache import WebspaceCacheState
from adaos.services.skill import service_supervisor
from adaos.services.yjs import projection_convergence as convergence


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
        application_roles=_roles(profile), provenance_refs=(project.release_digest,), lifecycle="trial"))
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
    policy.share(owner, room, visitor.actor)
    monkeypatch.setattr(personalization_runtime, "personalization_access_service", lambda *_: policy.access)
    access = ApplicationAccessService(service)
    grant = access.grant_access(beta.application_id, release_digest=beta.release_digest,
        subject_ref=visitor.actor.ref(), application_roles=("viewer",),
        permission_ceiling=("workspace.read",), issuer_ref=owner.actor.ref(), idempotency_key="launcher-grant")
    nav = ApplicationRegistryProjection(state).navigation
    nav.rebuild(store)
    return SimpleNamespace(ctx=ctx, store=store, nav=nav, room=room, owner=owner, visitor=visitor,
        policy=policy, beta=beta, stable=stable, grant=grant, access=access, activation=activation, fact=fact,
        expectation=ApplicationReleaseExpectation(beta.application_id, beta.release_digest))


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
    path = f"/api/node/yjs/webspaces/{r.room}/application-launchers/family_tasks"
    expected = {"application_id": r.beta.application_id, "release_digest": r.beta.release_digest}
    native_before = r.store.read_application_runtime_channel(r.beta.application_id)

    def same_observation(a, b):
        assert {k: v for k, v in a.items() if k != "observed_at"} == {k: v for k, v in b.items() if k != "observed_at"}

    with TestClient(app) as client:
        http = client.get(path, params=expected, headers=headers)
        assert http.status_code == 200 and http.json()["placement_state"] == "logical"
        with verified_caller(principal.actor, scope):
            sdk = webspace_application_launcher_observe(r.room, "family_tasks", **expected)
            same_observation(sdk, http.json())
        wrong = {**expected, "release_digest": "sha256:" + "f" * 64}
        with verified_caller(r.owner.actor, scope):
            unavailable = webspace_application_launcher_observe(r.room, "family_tasks", **wrong)
            assert unavailable["state"] == "changing" and "runtime_authority_digest" not in unavailable
            same_observation(unavailable, client.get(path, params=wrong, headers=owner_token).json())
        r.access.revoke_access(r.grant.grant_id, expected_revision=r.grant.revision, issuer_ref=r.owner.actor.ref())
        assert client.get(path, params=expected, headers=headers).status_code == 403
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
        return SimpleNamespace(records=tuple(SimpleNamespace(component_ref=ref) for ref in refs))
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

    def unavailable(*args, **kwargs):
        raise OSError("private owner diagnostic")

    def resolve_during_change(**kwargs):
        nonlocal changed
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
            projected = convergence.snapshot(fixture.webspace)
            monkeypatch.setattr(convergence, "snapshot", lambda _: {**projected, "generation": "new"})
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
