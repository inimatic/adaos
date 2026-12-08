"""Actual navigation consumers use addressed current Application facts."""
from dataclasses import replace
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications import runtime_selection
from adaos.services.applications.local_beta_admission import admission_path
from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
from adaos.services.applications.store import ApplicationStore
from adaos.services.scenario import webspace_runtime
from test_application_registry_navigation import application, installation, release, selection


def fixture_state(tmp_path, *, trial=False, alias=False):
    app = application("actual_app", "editor")
    if alias:
        app = replace(app, legacy_project_id="legacy_project")
    store = ApplicationStore(tmp_path / "state")
    store.save_application(app, expected_revision=0)
    value = release(app)
    store.put_release(value)
    if trial:
        store.save_runtime_selection(selection(value), expected_revision=0)
    else:
        store.save_installation(installation(value), expected_revision=0)
    projection = ApplicationRegistryProjection(store.state_dir)
    projection.navigation.rebuild(store)
    scenes = tmp_path / "scenarios"
    scenes.mkdir()
    ctx = SimpleNamespace(paths=SimpleNamespace(
        state_dir=lambda: store.state_dir, scenarios_dir=lambda: scenes,
    ))
    return store, projection.navigation, ctx, app, value


def test_desktop_cut_ignores_unpublished_definitions_and_unrelated_release_history(tmp_path):
    store, nav, _, _, value = fixture_state(tmp_path)
    cut = nav.desktop_catalog_cut(space="workspace")
    other = application("unrelated", "other_screen")
    store.save_application(other, expected_revision=0)
    other_release = release(other, "other_screen")
    store.put_release(other_release)
    assert nav.desktop_catalog_cut(space="workspace") == cut
    nav.begin_definition(other.application_id, replace(other, revision=2))
    assert nav.desktop_catalog_cut(space="workspace") == cut
    nav.recover_pending(store, older_than_seconds=0)
    store.save_installation(installation(other_release), expected_revision=0)
    assert nav.desktop_catalog_cut(space="workspace") != cut


def test_desktop_checkpoint_is_owner_maintained_and_separates_dev_and_operation_changes(tmp_path, monkeypatch):
    from adaos.sdk.developer import compositions
    from adaos.services.applications import registry_catalog
    from test_application_registry_projection import _project, _write_project
    from test_application_registry_operations import operation

    store, nav, _, app, value = fixture_state(tmp_path)
    workspace_cut = nav.desktop_catalog_cut(space="workspace")
    dev_cut = nav.desktop_catalog_cut(space="dev")
    # Re-import of identical immutable facts and operation observation do
    # not alter any launcher, even when the operation's Application is installed.
    store.put_release(value)
    store.put_operation(operation("launcher-operation", app_id=app.application_id, day=1))
    assert nav.desktop_catalog_cut(space="workspace") == workspace_cut
    assert nav.desktop_catalog_cut(space="dev") == dev_cut
    projects = tmp_path / "development_projects"
    _write_project(projects, _project("dev_only", "scenario:dev_only"))
    projection = nav.registry
    schema = compositions._schema_path().read_bytes()
    projection.rebuild_development_projects(projects, parser=compositions._parse_project, schema_bytes=schema)
    assert nav.desktop_catalog_cut(space="workspace") == workspace_cut
    assert nav.desktop_catalog_cut(space="dev") != dev_cut

    # A warm checkpoint is a stored, scoped generation, not a different
    # scan/hash of the current Application/Project collection on every read.
    monkeypatch.setattr(registry_catalog, "application_launcher_witness",
                        lambda *_: pytest.fail("launcher checkpoint rebuilt an owner witness"))
    monkeypatch.setattr(registry_catalog, "project_launcher_witness",
                        lambda *_: pytest.fail("launcher checkpoint scanned Projects"))
    assert nav.desktop_catalog_cut(space="workspace") == workspace_cut


def test_desktop_current_read_does_not_publish_a_superseded_checkpoint(tmp_path, monkeypatch):
    store, nav, ctx, app, value = fixture_state(tmp_path)
    original = ApplicationStore.get_verified_release_projection
    changed = False
    def concurrent_commit(self, *args, **kwargs):
        nonlocal changed
        result = original(self, *args, **kwargs)
        if not changed:
            changed = True
            store.save_application(replace(app, revision=2, display={"title": "Changed"}), expected_revision=1)
        return result
    monkeypatch.setattr(ApplicationStore, "get_verified_release_projection", concurrent_commit)
    with pytest.raises(NavigationProjectionUnavailable, match="desktop_catalog_changed_during_read"):
        webspace_runtime.WebspaceScenarioRuntime(ctx)._list_desktop_scenarios("workspace", webspace_id="desktop")


def test_desktop_discovery_stamp_does_not_walk_current_application_collections(tmp_path, monkeypatch):
    store, nav, ctx, _, _ = fixture_state(tmp_path)
    runtime = webspace_runtime.WebspaceScenarioRuntime(ctx)
    original = os.scandir
    forbidden = {store.root / name for name in ("installations", "runtime_selections", "runtime_channels")}

    def scandir(path):
        if isinstance(path, (str, Path)) and Path(path) in forbidden:
            pytest.fail("current desktop catalog enumerated Application authority files")
        return original(path)

    monkeypatch.setattr(os, "scandir", scandir)
    stamp = runtime._desktop_catalog_source_stamp(ctx.paths.scenarios_dir(), store.state_dir, space="workspace")
    assert any(row[0].startswith("apreg:desktop:") for row in stamp)


def test_desktop_catalog_reads_current_inventory_and_keeps_exact_release_launcher(tmp_path, monkeypatch):
    store, nav, ctx, app, value = fixture_state(tmp_path)
    # A newer DEV definition is not the installed release's launcher.
    store.save_application(replace(app, revision=2, entrypoints=(
        {"entrypoint_id": "main", "presentation_ref": "scenario:dev_new"},
    )), expected_revision=1)
    def explode(*args, **kwargs):
        pytest.fail("current desktop inventory scanned unrelated authority records")
    monkeypatch.setattr(ApplicationStore, "list_installations", explode)
    monkeypatch.setattr(ApplicationStore, "list_runtime_selections", explode)
    runtime = webspace_runtime.WebspaceScenarioRuntime(ctx)
    entries = runtime._list_desktop_scenarios("workspace", webspace_id="desktop")
    assert [entry[0] for entry in entries] == ["editor"]
    assert entries[0][-1] == app.application_id
    # Current cache hit checks its cut and matching witnesses, not all apps.
    monkeypatch.setattr(ApplicationStore, "get_application", explode)
    assert runtime._list_desktop_scenarios("workspace", webspace_id="desktop") == entries


def test_dirty_current_catalog_is_not_an_empty_desktop(tmp_path):
    store, nav, ctx, _, value = fixture_state(tmp_path)
    nav.begin_installation(installation(value, revision=2, status="removed"))
    with pytest.raises(NavigationProjectionUnavailable, match="desktop_catalog_projection_pending"):
        webspace_runtime.WebspaceScenarioRuntime(ctx)._list_desktop_scenarios("workspace", webspace_id="desktop")
    assert nav.recover_pending(store, older_than_seconds=0)["recovered"] == 1


def test_addressed_materialization_fingerprint_changes_only_relevant_runtime_facts(tmp_path, monkeypatch):
    store, nav, _, app, value = fixture_state(tmp_path, trial=True)
    selected = store.get_runtime_selection("desktop", app.application_id)
    trial = SimpleNamespace(candidate_id=value.accepted_candidate_id, release_digest=value.release_digest)
    monkeypatch.setattr(runtime_selection, "_trial_selection_fingerprint",
                        lambda *_: pytest.fail("addressed identity used global fingerprint"))
    first = runtime_selection.addressed_runtime_authority_fingerprint(store.state_dir, selected, trial)
    unrelated = application("unrelated", "other_screen")
    store.save_application(unrelated, expected_revision=0)
    other = release(unrelated, "other_screen")
    store.put_release(other)
    store.save_runtime_selection(selection(other), expected_revision=0)
    assert runtime_selection.addressed_runtime_authority_fingerprint(store.state_dir, selected, trial) == first
    witness = admission_path(store.state_dir, trial.candidate_id)
    witness.parent.mkdir(parents=True, exist_ok=True)
    witness.write_text('{"fixture": "changed"}', encoding="utf-8")
    assert runtime_selection.addressed_runtime_authority_fingerprint(store.state_dir, selected, trial) != first


def test_exact_materialization_carries_application_not_legacy_project_identity(tmp_path, monkeypatch):
    store, nav, ctx, app, value = fixture_state(tmp_path, trial=True, alias=True)
    calls = []
    slow_logs = []
    def exact(_ctx, room, application_id, release_digest, kind, component_id, **kwargs):
        calls.append((room, application_id, release_digest, kind, component_id))
        return SimpleNamespace(project_id=app.legacy_project_id, candidate_id=value.accepted_candidate_id,
                               release_digest=value.release_digest)
    monkeypatch.setattr(runtime_selection, "selected_trial_exact", exact)
    monkeypatch.setattr(runtime_selection, "selected_trial", lambda *_: pytest.fail("exact launch did global Trial discovery"))
    monkeypatch.setattr(runtime_selection, "runtime_authority_fingerprint",
                        lambda *_: pytest.fail("current materialization walked global runtime state"))
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(
        webspace_runtime._log,
        "warning",
        lambda message, *args: slow_logs.append(message % args),
    )
    monkeypatch.setattr(webspace_runtime, "_skill_sources_fingerprint_for_materialization", lambda *_: "skills")
    monkeypatch.setattr(webspace_runtime, "_elapsed_ms", lambda _started: 300.0)
    monkeypatch.setattr(webspace_runtime, "describe_webspace_overlay_state", lambda *_: {})
    monkeypatch.setattr(webspace_runtime.WebspaceScenarioRuntime, "_list_desktop_scenarios", lambda *a, **k: [])
    identity = webspace_runtime._scenario_switch_materialization_identity(
        webspace_id="desktop", scenario_id="editor", source_mode="workspace",
    )
    assert calls == [("desktop", app.application_id, value.release_digest, "scenario", "editor")]
    assert identity["application_id"] == app.application_id
    assert identity["application_release_digest"] == value.release_digest
    assert any("runtime_authority_source=addressed_owner_witnesses" in item for item in slow_logs)
