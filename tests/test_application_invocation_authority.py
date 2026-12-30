"""Exact selected-release invocation authority, using actual owner stores."""
from dataclasses import FrozenInstanceError, replace
import json
from pathlib import Path
import time

import pytest

from adaos.domain.application import ApplicationRelease
from adaos.domain.artifact_release import DependencyBinding, ResolvedDependency, WorkspaceLock, WorkspaceSlot
from adaos.domain import Event, normalize_event_envelope
from adaos.domain.event_envelope import InvocationRef
from adaos.domain.invocation import (
    ApplicationEditionExecutionIdentity, ComponentBinding, InvocationAdmissionError, InvocationContractError,
    InvocationControl, InvocationEnvelope, InvocationLaunch, InvocationOrigin,
    InvocationPrincipal, RuntimeClosureProviderIdentity,
)
from adaos.domain.personalization_access import ScopeRef, SubjectRef
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications.invocation_authority import ApplicationInvocationAuthority
from adaos.services.applications.read_observation import collect_read_timings
from adaos.services.applications.store import ApplicationStore
from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.policy.application import bind_application, clear_application, current_application
from adaos.services.policy.caller import CallerAccessDenied, current_caller_scope, verified_caller
from adaos.services.policy.invocation import (
    admitted_invocation, current_envelope, current_invocation, current_invocation_ref, verified_invocation,
)
from test_application_registry_navigation import application, digest, installation, release, selection


def add_selected(store, app_id, *, presentation, supporting=(), dependencies=(),
                 room="desktop", version="1.0.0", declared=True):
    app = application(app_id, presentation)
    value = release(app, presentation, supporting=supporting, dependencies=dependencies,
                    version=version, declared=declared)
    store.save_application(app, expected_revision=0)
    store.put_release(value)
    store.save_installation(installation(value), expected_revision=0)
    store.save_runtime_selection(selection(value, room=room, trial=False), expected_revision=0)
    return app, value


@pytest.fixture
def graph(tmp_path):
    store = ApplicationStore(tmp_path)
    provider, provider_release = add_selected(
        store, "shared", presentation="provider", supporting=("skill:worker",), room="provider-room",
    )
    app, value = add_selected(
        store, "host", presentation="page", supporting=("skill:local",),
        dependencies=(ResolvedDependency("skill", "worker", "1.0.0", digest("skill:worker:1.0.0")),),
    )
    ApplicationRegistryProjection(tmp_path).navigation.rebuild(store)
    return store, ApplicationInvocationAuthority(tmp_path, store=store), app, value, provider, provider_release


def prohibit_scan(*args, **kwargs):
    pytest.fail("an addressed invocation must not enumerate unrelated owner records")


def test_exact_launch_and_shared_binding_are_different_identities(graph, monkeypatch):
    store, authority, app, value, provider, provider_release = graph
    for name in ("list_applications", "list_installations", "list_runtime_selections",
                 "runtime_selection_snapshot", "runtime_channel_catalog_snapshot", "list_releases"):
        monkeypatch.setattr(store, name, prohibit_scan)
    host = authority.presentation("desktop", "scenario:page")
    assert host.identity.application_id == app.application_id
    assert host.identity.release_digest == value.release_digest
    assert authority.recheck(host.identity).identity == host.identity
    local = authority.component(host, "skill:local")
    assert local.provider.identity == host.identity
    shared = authority.component(host, "skill:worker")
    assert shared.provider.identity.application_id == provider.application_id
    assert shared.provider.identity.release_digest == provider_release.release_digest
    assert isinstance(shared.provider.identity, ApplicationEditionExecutionIdentity)
    assert not hasattr(shared.provider.identity, "webspace_id")
    assert shared.provider.identity.edition_revision == store.read_application_runtime_channel(provider.application_id).edition_revision
    assert shared.package_digest == digest("skill:worker:1.0.0")
    with pytest.raises(InvocationAdmissionError, match="component_outside_release") as denied:
        authority.component(host, "skill:unrelated")
    assert denied.value.code == "not_authorized"


def test_frozen_presentation_not_mutable_dev(graph):
    store, authority, app, value, *_ = graph
    store.save_application(replace(app, revision=2, entrypoints=(
        {"entrypoint_id": "main", "presentation_ref": "scenario:other"},
    )), expected_revision=1)
    assert authority.presentation("desktop", "scenario:page").identity.release_digest == value.release_digest
    with pytest.raises(InvocationAdmissionError, match="presentation_not_declared"):
        authority.presentation(
            "desktop", "scenario:other", materialized_application_id=app.application_id,
            materialized_release_digest=value.release_digest,
        )


def test_addressed_recheck_refuses_changed_installation(graph):
    store, authority, app, value, *_ = graph
    identity = authority.selected("desktop", app.application_id).identity
    store.save_installation(installation(value, revision=2), expected_revision=1)
    with pytest.raises(InvocationAdmissionError, match="application_runtime_changed"):
        authority.recheck(identity)


def test_workspace_invocation_checks_definition_and_release_once_per_observation(graph, monkeypatch):
    store, authority, app, value, *_ = graph
    store.set_channel(app.application_id, "stable", value.release_digest, expected_release_digest=None)
    application_records = store.root
    addressed_paths = {
        store._current_path("definitions", app.application_id),
        store._current_path("installations", app.application_id),
        store._channel_path(app.application_id),
    }
    is_file = Path.is_file
    mkdir = Path.mkdir

    def reject_metadata_probe(path):
        if path in addressed_paths:
            pytest.fail("a current owner read must open the record directly")
        return is_file(path)

    def reject_record_directory_preparation(path, *args, **kwargs):
        if path == application_records:
            pytest.fail("an addressed owner read must not prepare the Application record directory")
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", reject_metadata_probe)
    monkeypatch.setattr(Path, "mkdir", reject_record_directory_preparation)
    counts = {"definition": 0, "release": 0}
    get_application = store.get_application
    get_release = store._release_record_bytes

    def observe_application(application_id):
        counts["definition"] += 1
        return get_application(application_id)

    def observe_release(application_id, release_digest):
        counts["release"] += 1
        return get_release(application_id, release_digest)

    monkeypatch.setattr(store, "get_application", observe_application)
    monkeypatch.setattr(store, "_release_record_bytes", observe_release)
    monkeypatch.setattr(store, "get_channels", prohibit_scan)
    monkeypatch.setattr(store, "get_release_link_stage", prohibit_scan)

    selected = authority.selected("desktop", app.application_id)
    assert selected.identity.release_digest == value.release_digest
    assert counts == {"definition": 1, "release": 1}
    timings = {}
    with collect_read_timings(timings, prefix="invocation"):
        assert authority.recheck(selected.identity).identity == selected.identity
    assert counts == {"definition": 2, "release": 2}
    prefix = "invocation.application.invocation_release_authority."
    assert timings[prefix + "total"] >= timings[prefix + "release_interface"] >= 0
    assert timings[prefix + "thread_cpu.runtime_admission"] >= 0
    assert timings[prefix + "workspace_application_definition"] >= 0

    store._current_path("definitions", app.application_id).unlink()
    with pytest.raises(InvocationAdmissionError, match="owner_read_unavailable"):
        authority.recheck(selected.identity)


def test_invocation_reuses_normalized_identity_only_for_the_verified_release_bytes(graph, monkeypatch):
    store, authority, app, value, *_ = graph
    first = authority.selected("desktop", app.application_id)
    normalized = ApplicationRelease.to_dict
    transformations = []

    def observe_normalization(release):
        transformations.append(release.release_digest)
        return normalized(release)

    monkeypatch.setattr(ApplicationRelease, "to_dict", observe_normalization)
    assert authority.recheck(first.identity) == first
    assert transformations == []

    stamp = authority.navigation._source_stamp(app.application_id, value.release_digest)
    monkeypatch.setattr(authority.navigation, "_source_stamp", lambda *_: stamp)
    path = store._release_path(app.application_id, value.release_digest)
    payload = json.loads(path.read_bytes())
    payload["accepted_candidate_id"] = "candidate-obsolete"
    atomic_write_json(path, payload)
    with pytest.raises(InvocationAdmissionError, match="release_interface_mismatch"):
        authority.recheck(first.identity)
    assert value.release_digest in transformations


def test_scoped_and_logical_invocation_share_the_native_channel_and_transition_cut(graph, monkeypatch):
    from contextlib import contextmanager

    from adaos.services.applications.runtime_channel import RuntimeChannelConflict
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep

    store, authority, app, value, *_ = graph
    channel = ApplicationRuntimeChannel(store.state_dir, app.application_id)
    calls = []
    connection = ApplicationRuntimeChannel._connection

    @contextmanager
    def observe_connection(owner, **options):
        calls.append(owner.application_id)
        with connection(owner, **options) as con:
            yield con

    def scoped():
        return authority.selected("desktop", app.application_id)

    def logical():
        return authority.selected_edition(app.application_id)

    with monkeypatch.context() as observe:
        observe.setattr(ApplicationRuntimeChannel, "_connection", observe_connection)
        for read in (scoped, logical):
            calls.clear()
            assert read().identity.release_digest == value.release_digest
            assert calls == [app.application_id]

    snapshot = channel.read_snapshot()
    with pytest.raises(RuntimeChannelConflict):
        ApplicationRuntimeTransition(channel).run(
            "pending-invocation", contract_digest=digest("pending-invocation"), expected=snapshot.placements,
            expected_channel=snapshot.review_payload(), target=snapshot.selected_edition,
            steps=[TransitionStep("pending", lambda _: {"ok": False})],
        )
    with monkeypatch.context() as observe:
        observe.setattr(ApplicationRuntimeChannel, "_connection", observe_connection)
        for read in (scoped, logical):
            calls.clear()
            with pytest.raises(InvocationAdmissionError, match="runtime_admission_unavailable"):
                read()
            assert calls == [app.application_id]


def test_exact_dependency_does_not_substitute_another_package(graph):
    store, authority, app, value, provider, provider_release = graph
    new = release(provider, "provider", supporting=("skill:worker",), version="2.0.0")
    store.put_release(new)
    store.save_installation(installation(new, revision=2), expected_revision=1)
    store.save_runtime_selection(selection(new, room="provider-room", revision=2, trial=False),
                                 expected_revision=1)
    host = authority.selected("desktop", app.application_id)
    with pytest.raises(InvocationAdmissionError, match="exact_provider_missing"):
        authority.component(host, "skill:worker")


def test_committed_dependency_binding_does_not_depend_on_provider_placement(graph, tmp_path, monkeypatch):
    store, authority, app, value, provider, provider_release = graph
    host = authority.selected("desktop", app.application_id)
    worker = next(p for p in provider_release.project_release.components if p.key == "skill:worker")
    closure = WorkspaceLock(
        lock_revision=1, updated_at="2026-12-08T00:00:00Z",
        slots=(WorkspaceSlot("host", value.project_release.project_id, value.project_release.version,
                             value.release_digest),),
        components=(*value.project_release.components, worker),
        bindings=(DependencyBinding("scenario:page", "skill:worker", worker.digest),),
    )
    root = tmp_path / "physical-workspace"
    path = root / ".adaos/workspace.lock.json"
    atomic_write_json(path, closure.to_dict())
    # A committed closure is the binding owner; no global provider discovery.
    monkeypatch.setattr(authority.navigation, "component_candidates", prohibit_scan)
    requirement = authority.component(host, "skill:worker", workspace_root=root)
    assert isinstance(requirement.provider.identity, RuntimeClosureProviderIdentity)
    assert requirement.package == worker
    assert requirement.provider.identity.consumer_application_id == app.application_id
    assert requirement.provider.identity.runtime_root_ref == "workspace"

    ApplicationRuntimeChannel(tmp_path, provider.application_id).retire()
    assert authority.component(host, "skill:worker", workspace_root=root) == requirement
    # Unrelated committed lock revisions must not invalidate this address.
    other = provider_release.project_release.components[0]
    revision = replace(closure, lock_revision=2, previous_lock_revision=1,
                       components=(*closure.components, other),
                       bindings=(*closure.bindings, DependencyBinding(other.key, worker.key, worker.digest)))
    atomic_write_json(path, revision.to_dict())
    assert authority.component(host, "skill:worker", workspace_root=root) == requirement
    # A real package without a dependency edge is not a binding.
    atomic_write_json(path, replace(revision, lock_revision=3, previous_lock_revision=2,
                                   bindings=revision.bindings[1:]).to_dict())
    with pytest.raises(InvocationAdmissionError, match="runtime_closure_dependency_unbound"):
        authority.component(host, "skill:worker", workspace_root=root)

    duplicate = replace(closure.slots[0], slot_id="another_host_slot")
    atomic_write_json(path, replace(revision, lock_revision=4, previous_lock_revision=3,
                                   slots=(*revision.slots, duplicate)).to_dict())
    with pytest.raises(InvocationAdmissionError, match="runtime_closure_release_changed"):
        authority.component(host, "skill:worker", workspace_root=root)


def test_logical_provider_can_be_unplaced_without_changing_caller_authority(graph):
    store, authority, app, _, provider, provider_release = graph
    host = authority.selected("desktop", app.application_id)
    original = authority.component(host, "skill:worker")
    channel = ApplicationRuntimeChannel(store.state_dir, provider.application_id)
    snapshot = channel.read_snapshot()
    assert channel.detach_placement(snapshot.placements[0], expected_channel=snapshot.review_payload()) == "detached"
    assert authority.component(host, "skill:worker") == original
    assert authority.recheck_edition(original.provider.identity) == original.provider
    assert authority.recheck(host.identity).identity == host.identity
    assert host.identity.webspace_id == "desktop"
    with pytest.raises(InvocationAdmissionError, match="selection_missing"):
        authority.selected("desktop", provider.application_id, release_digest=provider_release.release_digest)
    assert channel.read() == ()


@pytest.mark.parametrize("change", ["another_placement", "unrelated_definition", "another_provider", "provider_installation"])
def test_logical_provider_rechecks_the_current_component_membership(graph, monkeypatch, change):
    store, authority, app, _, _, provider_release = graph
    host = authority.selected("desktop", app.application_id)
    original = authority.component(host, "skill:worker")
    selected_edition = authority.selected_edition
    changed = False

    def observe_provider(*args, **kwargs):
        nonlocal changed
        observed = selected_edition(*args, **kwargs)
        if changed:
            return observed
        changed = True
        if change == "another_placement":
            store.save_runtime_selection(selection(provider_release, room="another-desktop", trial=False),
                                         expected_revision=0)
        elif change == "unrelated_definition":
            store.save_application(application("unrelated", "another_screen"), expected_revision=0)
        elif change == "provider_installation":
            store.save_installation(installation(provider_release, revision=2), expected_revision=1)
        else:
            add_selected(store, "another_provider", presentation="another_screen", supporting=("skill:worker",),
                         room="another-desktop")
        return observed

    monkeypatch.setattr(authority, "selected_edition", observe_provider)
    if change == "another_provider":
        with pytest.raises(InvocationAdmissionError, match="provider_index_changed"):
            authority.component(host, "skill:worker")
    elif change == "provider_installation":
        with pytest.raises(InvocationAdmissionError, match="application_edition_changed"):
            authority.component(host, "skill:worker")
    else:
        assert authority.component(host, "skill:worker") == original


def test_logical_provider_revision_rejects_same_identity_cutover_aba(graph):
    store, authority, app, _, provider, _ = graph
    host = authority.selected("desktop", app.application_id)
    identity = authority.component(host, "skill:worker").provider.identity
    channel = ApplicationRuntimeChannel(store.state_dir, provider.application_id)
    old = channel.read()[0]
    intermediate = replace(old, source="local_trial", runtime_root_ref="trial:other", revision=old.revision+1)
    channel.select(intermediate, expected_revision=old.revision)
    channel.select(replace(old, revision=old.revision+2), expected_revision=intermediate.revision)
    with pytest.raises(InvocationAdmissionError, match="application_edition_changed"):
        authority.recheck_edition(identity)


def test_committed_closure_never_falls_back_to_other_provider_on_package_change(graph, tmp_path):
    store, authority, app, value, provider, provider_release = graph
    host = authority.selected("desktop", app.application_id)
    worker = next(p for p in provider_release.project_release.components if p.key == "skill:worker")
    wrong = replace(worker, digest=digest("other-package"))
    root = tmp_path / "physical-workspace"
    atomic_write_json(root / ".adaos/workspace.lock.json", WorkspaceLock(
        lock_revision=1, updated_at="2026-12-08T00:00:00Z",
        slots=(WorkspaceSlot("host", value.project_release.project_id, value.project_release.version,
                             value.release_digest),),
        components=(*value.project_release.components, wrong),
        bindings=(DependencyBinding("scenario:page", "skill:worker", wrong.digest),),
    ).to_dict())
    # The other selected provider still advertises the old expected package,
    # but the actual committed delivery is different.
    with pytest.raises(InvocationAdmissionError, match="runtime_closure_package_changed"):
        authority.component(host, "skill:worker", workspace_root=root)


def test_ambiguous_frozen_presentation_has_no_implicit_owner(graph):
    store, authority, *_ = graph
    add_selected(store, "host2", presentation="page")
    with pytest.raises(InvocationAdmissionError, match="presentation_owner_ambiguous") as error:
        authority.presentation("desktop", "scenario:page")
    assert error.value.code == "context_ambiguous"


def test_legacy_release_is_not_a_frozen_launch_contract(tmp_path):
    store = ApplicationStore(tmp_path)
    app, value = add_selected(store, "legacy", presentation="legacy", declared=False)
    ApplicationRegistryProjection(tmp_path).navigation.rebuild(store)
    authority = ApplicationInvocationAuthority(tmp_path)
    with pytest.raises(InvocationAdmissionError, match="presentation_not_declared"):
        authority.presentation("desktop", "scenario:legacy", materialized_application_id=app.application_id,
                               materialized_release_digest=value.release_digest)


def test_frozen_modal_launcher_id_is_not_a_component_address(tmp_path):
    # This is the existing Slideshow release shape: the frozen entry is a
    # logical launcher id, and the delivered skill owns the actual WebUI.
    store = ApplicationStore(tmp_path)
    app = application("modal-app", "unused")
    app = replace(app, entrypoints=({"entrypoint_id": "main", "presentation_ref": "worker_app"},))
    value = release(app, supporting=("skill:worker",), declared_ref="worker_app")
    store.save_application(app, expected_revision=0)
    store.put_release(value)
    store.save_installation(installation(value), expected_revision=0)
    store.save_runtime_selection(selection(value, trial=False), expected_revision=0)
    ApplicationRegistryProjection(tmp_path).navigation.rebuild(store)
    authority = ApplicationInvocationAuthority(tmp_path)
    result = authority.presentation("desktop", "worker_app")
    assert result.identity.application_id == "modal-app"
    assert result.interface["entrypoint_status"] == "exact"
    # Declaration is not proof of an actual rendered launcher. The launch
    # issuer will additionally require exact package/launch-surface evidence.
    assert authority.component(result, "skill:worker").provider.identity == result.identity
    with pytest.raises(InvocationAdmissionError, match="component_outside_release"):
        authority.component(result, "skill:other")


def envelope_for(graph):
    _, authority, app, value, *_ = graph
    host = authority.selected("desktop", app.application_id)
    provider = authority.component(host, "skill:worker")
    actor = SubjectRef("user", "owner")
    origin = InvocationOrigin("desktop", "page", "scenario:page", "generation-1",
                              digest("payload"), "launch:1")
    launch = InvocationLaunch(actor, actor, "desktop-session:one", host.identity, origin)
    envelope = InvocationEnvelope(
        invocation_id="inv:1", root_invocation_id="inv:1", parent_invocation_id=None,
        created_at=time.time(), principal=InvocationPrincipal(actor, actor, launch.session_ref),
        application=host.identity, origin=origin, effective_scope=ScopeRef("webspace", "desktop"),
        permission_id="workspace.read", app_capability="app.view",
        decision_digest=digest("decision"), grant_ref="grant:one",
        approval_ref=None, binding=ComponentBinding(
            "skill:worker", provider.package_digest, provider.version, "worker.read",
            digest("contract"), "slot:one", provider.provider.identity,
            provider.package.manifest_digest, digest("resolved-manifest"),
        ), input_digest=digest("input"), effect="read_only",
        control=InvocationControl("request:1", "idempotency:1", time.time() + 30), admitted_by="node:one",
        grant_revision=1, grant_set_digest=digest("grants"),
    )
    return envelope


def test_envelope_is_immutable_and_projection_has_no_authority_secrets(graph):
    envelope = envelope_for(graph)
    before = envelope.digest
    with pytest.raises(FrozenInstanceError):
        envelope.application.application_id = "different"
    detached = envelope.to_dict()
    detached["authority"]["application_id"] = "different"
    assert envelope.digest == before
    assert detached["authority"]["kind"] == "application"
    projection = envelope.projection()
    assert projection["application_id"] == "host"
    assert projection["component_ref"] == "skill:worker"
    assert "principal" not in projection and "grant_ref" not in projection
    assert "binding" not in projection and "input_digest" not in projection
    with pytest.raises(InvocationContractError, match="scope mismatch"):
        replace(envelope, effective_scope=ScopeRef("webspace", "different"))


def test_logical_binding_wire_roundtrip_preserves_historical_scoped_provider_evidence(graph):
    envelope = envelope_for(graph)
    document = envelope.to_dict()
    assert document["binding"]["provider"]["kind"] == "selected_application_edition"
    assert "webspace_id" not in document["binding"]["provider"]
    assert document["authority"]["webspace_id"] == "desktop"
    assert InvocationEnvelope.from_mapping(document) == envelope
    assert InvocationEnvelope.from_mapping(document).digest == envelope.digest
    _, authority, _, _, provider, _ = graph
    old = authority.selected("provider-room", provider.application_id).identity
    historical = replace(envelope, binding=replace(envelope.binding, provider=old))
    assert InvocationEnvelope.from_mapping(historical.to_dict()) == historical
    assert historical.binding.provider_kind == "selected_application"


def test_execution_holds_logical_provider_lease_without_creating_placement(graph, tmp_path):
    from types import SimpleNamespace
    from adaos.services.applications.runtime_selection import application_execution
    from adaos.services.applications.runtime_channel import RuntimeChannelConflict
    store, _, _, _, provider, _ = graph
    channel = ApplicationRuntimeChannel(store.state_dir, provider.application_id)
    snapshot = channel.read_snapshot()
    assert channel.detach_placement(snapshot.placements[0], expected_channel=snapshot.review_payload()) == "detached"
    envelope = envelope_for(graph)
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: store.state_dir,
        workspace_dir=lambda: tmp_path/"workspace", runtime_channel_ref="workspace"))
    actor = envelope.principal.actor
    with verified_caller(actor), verified_invocation(request_id="request:1", idempotency_key="idempotency:1",
                                                    webspace_id="desktop"):
        with admitted_invocation(envelope), application_execution(ctx, "worker"):
            assert current_caller_scope() == ScopeRef("webspace", "desktop")
            with pytest.raises(RuntimeChannelConflict, match="executing"):
                channel.retire()
    assert channel.read() == ()
    assert channel.read_edition() == snapshot.selected_edition


@pytest.mark.parametrize("journal_mode, expected_connections", [("delete", 1), ("wal", 2)])
def test_owned_tool_reuses_the_current_channel_under_its_execution_lease(
    graph, tmp_path, monkeypatch, journal_mode, expected_connections,
):
    from contextlib import closing, contextmanager
    import sqlite3
    from types import SimpleNamespace

    from adaos.services.applications.runtime_selection import application_execution

    store, authority, app, value, *_ = graph
    host = authority.selected("desktop", app.application_id)
    local = authority.component(host, "skill:local")
    channel = ApplicationRuntimeChannel(store.state_dir, app.application_id)
    with closing(sqlite3.connect(channel.path, isolation_level=None)) as con:
        assert con.execute(f"PRAGMA journal_mode={journal_mode}").fetchone()[0] == journal_mode
    envelope = envelope_for(graph)
    envelope = replace(envelope, binding=replace(
        envelope.binding, component_ref=local.component_ref, package_digest=local.package_digest,
        package_version=local.version, package_manifest_digest=local.package.manifest_digest,
        entry_point="local.read", provider=host.identity,
    ))
    ctx = SimpleNamespace(paths=SimpleNamespace(
        state_dir=lambda: store.state_dir,
        workspace_dir=lambda: tmp_path / "workspace",
        runtime_channel_ref="workspace",
    ))
    connections = []
    connection = ApplicationRuntimeChannel._connection

    @contextmanager
    def observe_connection(owner, **options):
        connections.append(owner.application_id)
        with connection(owner, **options) as con:
            yield con

    monkeypatch.setattr(ApplicationRuntimeChannel, "_connection", observe_connection)
    with verified_caller(envelope.principal.actor), verified_invocation(
        request_id="request:1", idempotency_key="idempotency:1", webspace_id="desktop",
    ):
        with admitted_invocation(envelope), application_execution(ctx, "local"):
            assert current_envelope() is envelope
            assert connections == [app.application_id] * expected_connections
        store.save_installation(installation(value, revision=2), expected_revision=1)
        with admitted_invocation(envelope), pytest.raises(InvocationAdmissionError, match="application_runtime_changed"):
            with application_execution(ctx, "local"):
                pytest.fail("the leased placement does not replace current installation admission")


@pytest.mark.parametrize("case", ["later_incarnation", "historical_identity"])
def test_worker_requires_the_admitted_native_placement(graph, tmp_path, case):
    from types import SimpleNamespace

    from adaos.services.applications.runtime_selection import application_execution

    store, _, app, *_ = graph
    envelope = envelope_for(graph)
    if case == "later_incarnation":
        channel = ApplicationRuntimeChannel(store.state_dir, app.application_id)
        before = channel.read_snapshot()
        placement = before.placement("desktop")
        assert channel.detach_placement(placement, expected_channel=before.review_payload()) == "detached"
        channel.select(placement, expected_revision=0, join_existing=True, expected_edition_revision=before.edition_revision)
        assert channel.read_snapshot().placement("desktop") == placement
    else:
        retained = envelope.to_dict()
        retained["authority"].pop("placement_generation", None)
        envelope = InvocationEnvelope.from_mapping(retained)
        assert envelope.to_dict() == retained
    ctx = SimpleNamespace(paths=SimpleNamespace(
        state_dir=lambda: store.state_dir,
        workspace_dir=lambda: tmp_path / "workspace",
        runtime_channel_ref="workspace",
    ))
    with verified_caller(envelope.principal.actor), verified_invocation(
        request_id="request:1", idempotency_key="idempotency:1", webspace_id="desktop",
    ), admitted_invocation(envelope):
        with pytest.raises(InvocationAdmissionError, match="application_runtime_changed"):
            with application_execution(ctx, "worker"):
                pytest.fail("the old scoped identity reached the worker")


def test_existing_policy_stack_projects_and_resets_admitted_identity(graph):
    envelope = envelope_for(graph)
    actor = envelope.principal.actor
    with verified_caller(actor), verified_invocation(
        request_id="request:1", idempotency_key="idempotency:1", webspace_id="desktop",
    ):
        bind_application({"application_id": "host", "application_title": "Host"})
        try:
            with admitted_invocation(envelope):
                assert current_envelope() is envelope
                assert current_invocation()["invocation_id"] == "inv:1"
                assert current_invocation_ref() == InvocationRef("inv:1", "inv:1")
                from adaos.services.eventbus import LocalEventBus

                bus = LocalEventBus()
                events = []
                bus.subscribe("test.invocation.cause", events.append)
                bus.publish(Event("test.invocation.cause", {"value": 1}, "test", time.time()))
                assert normalize_event_envelope(events[0]).invocation_ref == InvocationRef("inv:1", "inv:1")
                assert current_caller_scope() == ScopeRef("webspace", "desktop")
                assert current_application()["application_id"] == "host"
                assert current_application()["provider_application_id"] == "shared"
                assert current_application()["tool_ref"] == "tool:worker:read"
                with pytest.raises(InvocationAdmissionError, match="nested_admission_required"):
                    with verified_invocation(request_id="request:2", idempotency_key=None):
                        pass
                with pytest.raises(CallerAccessDenied):
                    with verified_caller(SubjectRef("user", "other")):
                        pass
            assert current_envelope() is None
            assert current_caller_scope() is None
            assert "invocation_id" not in current_invocation()
        finally:
            clear_application()
    assert current_invocation() is None
    assert current_application() is None


def test_envelope_cannot_promote_a_different_verified_actor(graph):
    envelope = envelope_for(graph)
    with verified_caller(SubjectRef("user", "other")), verified_invocation(
        request_id="request:1", idempotency_key="idempotency:1", webspace_id="desktop",
    ):
        with pytest.raises(InvocationAdmissionError, match="invocation_ingress_mismatch"):
            with admitted_invocation(envelope):
                pass
