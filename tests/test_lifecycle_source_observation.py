"""Source observations batch metadata and retain real ownership ambiguity."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from adaos.domain.artifact_release import ResolvedDependency
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications.lifecycle import ApplicationLifecycleService
from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
from adaos.services.applications.store import ApplicationStore
from test_application_registry_navigation import application, digest, installation, release, selection


def test_project_observation_does_not_enumerate_unrelated_runtime_or_installations(tmp_path, monkeypatch):
    def forbidden():
        raise AssertionError('A Project association does not need runtime admission discovery')
    store = ApplicationStore(tmp_path)
    monkeypatch.setattr(store, "list_applications", lambda: (
        replace(application("owner"), legacy_project_id="project"),))
    monkeypatch.setattr(store, "list_runtime_selections", forbidden)
    monkeypatch.setattr(store, "list_installations", forbidden)
    service = ApplicationLifecycleService(SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path)), store=store)
    service.snapshot = lambda application_id, **kwargs: {'owner': application_id}
    assert service.for_source('project', 'project') == {'owner': 'owner'}


def test_component_observation_reads_installations_once_not_for_each_definition(tmp_path, monkeypatch):
    calls = []
    store = ApplicationStore(tmp_path)
    monkeypatch.setattr(store, "list_applications", lambda: tuple(
        SimpleNamespace(application_id=f'app-{index}', entrypoints=()) for index in range(200)))
    monkeypatch.setattr(store, "list_runtime_selections", lambda: ())
    monkeypatch.setattr(store, "list_installations", lambda: calls.append(True) or (
        SimpleNamespace(application_id='app-42', status='active', installed_release_digest='exact'),))
    monkeypatch.setattr(store, "release_owns_source", lambda application_id, digest, ref:
                        (application_id, digest, ref) == ('app-42', 'exact', 'skill:owned'))
    service = ApplicationLifecycleService(SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path)), store=store)
    service.snapshot = lambda application_id, **kwargs: {'owner': application_id}
    assert service.for_source('skill', 'owned') == {'owner': 'app-42'}
    assert calls == [True]


def test_two_real_source_owners_stay_ambiguous(tmp_path, monkeypatch):
    store = ApplicationStore(tmp_path)
    monkeypatch.setattr(store, "list_applications", lambda: tuple(
        SimpleNamespace(application_id=identity, entrypoints=({'presentation_ref':'scenario:shared'},))
        for identity in ('first', 'second')))
    monkeypatch.setattr(store, "list_runtime_selections", lambda: ())
    monkeypatch.setattr(store, "list_installations", lambda: ())
    service = ApplicationLifecycleService(SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path)), store=store)
    assert service.for_source('scenario', 'shared')['reason'] == 'ApplicationOwnershipAmbiguous'


def test_verified_ownership_projection_excludes_shared_members(tmp_path, monkeypatch):
    store = ApplicationStore(tmp_path)
    release = SimpleNamespace(project_release=SimpleNamespace(composition_lock=SimpleNamespace(members=(
        SimpleNamespace(ref='skill:owned', lifecycle='owned'),
        SimpleNamespace(ref='skill:dependency', lifecycle='shared'),))))
    monkeypatch.setattr(store, '_verified_release', lambda *_args: release)
    assert store.release_owns_source('app', 'exact', 'skill:owned')
    assert not store.release_owns_source('app', 'exact', 'skill:dependency')


@pytest.fixture
def addressed_source(tmp_path, monkeypatch):
    store = ApplicationStore(tmp_path)
    app = application("owner", "editor")
    stable = release(app, supporting=("skill:worker",))
    provider = application("other", "other_editor")
    dependency = ResolvedDependency(
        kind="skill", artifact_id="worker", version="1.0.0",
        package_digest=digest("worker"), version_spec="^1.0.0",
    )
    shared = release(provider, "other_editor", dependencies=(dependency,))
    for definition, value in ((app, stable), (provider, shared)):
        store.save_application(definition, expected_revision=0)
        store.put_release(value)
    store.save_installation(installation(stable), expected_revision=0)
    selected = selection(shared, room="other-room")
    store.save_runtime_selection(selected, expected_revision=0)
    nav = ApplicationRegistryProjection(tmp_path).navigation
    nav.rebuild(store)
    service = ApplicationLifecycleService(SimpleNamespace(
        paths=SimpleNamespace(state_dir=lambda: tmp_path), application_registry_profile_required=True,
    ), store=store)
    service.snapshot = lambda application_id, **kwargs: {"owner": application_id}
    return SimpleNamespace(store=store, service=service, nav=nav, app=app, stable=stable, provider=provider, selected=selected)


def forbid_global_discovery(monkeypatch, store):
    for name in ("list_applications", "list_installations", "list_runtime_selections"):
        monkeypatch.setattr(store, name, lambda *_: pytest.fail("current source read enumerated global owner state"))


def test_prepared_source_uses_project_definition_and_active_delivery_relations(addressed_source, monkeypatch):
    f = addressed_source
    forbid_global_discovery(monkeypatch, f.store)
    assert f.service.for_source("project", f.app.legacy_project_id) == {"owner": "owner"}
    assert f.service.for_source("scenario", "editor") == {"owner": "owner"}
    # Both Applications deliver this skill, but a shared dependency is not
    # an ownership assertion. Match only the bound composition member.
    assert f.nav.delivery_candidates("skill:worker").application_ids == ("other", "owner")
    assert f.service.for_source("skill", "worker") == {"owner": "owner"}
    assert f.service.for_source("skill", "missing")["reason"] == "ApplicationNotRegistered"


def test_prepared_selected_and_installed_owners_remain_ambiguous(addressed_source, monkeypatch):
    f = addressed_source
    other = release(f.provider, "other_editor", supporting=("skill:worker",), version="2.0.0")
    f.store.put_release(other)
    f.store.save_runtime_selection(selection(other, room="other-room", revision=2), expected_revision=1)
    forbid_global_discovery(monkeypatch, f.store)
    assert f.service.for_source("skill", "worker")["reason"] == "ApplicationOwnershipAmbiguous"


def test_serving_profile_unprepared_is_not_missing_or_compatibility(tmp_path, monkeypatch):
    store = ApplicationStore(tmp_path)
    forbid_global_discovery(monkeypatch, store)
    service = ApplicationLifecycleService(SimpleNamespace(
        paths=SimpleNamespace(state_dir=lambda: tmp_path), application_registry_profile_required=True,
    ), store=store)
    value = service.for_source("skill", "missing")
    assert value["available"] is False and value["reason"] == "ApplicationRegistryPreparing"
    with pytest.raises(NavigationProjectionUnavailable, match="source_profile_unprepared"):
        store.list_source_applications("project", "missing", require_addressed=True)


def test_pending_source_relation_is_not_absence(addressed_source, monkeypatch):
    f = addressed_source
    f.nav.begin_definition(f.app.application_id, replace(f.app, revision=2, entrypoints=(
        {"entrypoint_id": "main", "presentation_ref": "scenario:changed"},
    )))
    forbid_global_discovery(monkeypatch, f.store)
    assert f.service.for_source("scenario", "changed")["reason"] == "ApplicationRegistryUnavailable"


def test_delivery_candidates_must_match_exact_current_channel(addressed_source, monkeypatch):
    f = addressed_source
    original = f.store.read_application_runtime_channel
    def changed(application_id, **kwargs):
        snapshot = original(application_id, **kwargs)
        if application_id == f.provider.application_id:
            # Even a candidate that was previously only a shared dependency
            # could change ownership. Do not report a unique owner from its
            # stale delivery witness.
            return snapshot.with_edition(snapshot.selected_edition, (
                replace(f.selected, revision=f.selected.revision + 1),
            ))
        return snapshot
    monkeypatch.setattr(f.store, "read_application_runtime_channel", changed)
    forbid_global_discovery(monkeypatch, f.store)
    assert f.service.for_source("skill", "worker")["reason"] == "ApplicationRegistryUnavailable"


def test_current_project_read_rechecks_related_obligation(addressed_source, monkeypatch):
    f = addressed_source
    original = f.store.get_application
    def read(application_id):
        actual = original(application_id)
        f.nav.begin_definition(application_id, replace(actual, revision=2, display={"title": "Changed"}))
        return actual
    monkeypatch.setattr(f.store, "get_application", read)
    forbid_global_discovery(monkeypatch, f.store)
    assert f.service.for_source("project", f.app.legacy_project_id)["reason"] == "ApplicationRegistryUnavailable"
