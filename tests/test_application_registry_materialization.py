"""Actual navigation consumers use addressed current Application facts."""
from dataclasses import replace
import json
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


def test_combined_materialization_cut_preserves_independent_access_and_epoch_fences(tmp_path):
    store, nav, _, app, value = fixture_state(tmp_path)
    initial = nav.materialization_cut(space="workspace", include_shared=True)
    assert initial.generation == nav.current_generation()
    assert initial.desktop_cut == nav.desktop_catalog_cut(space="workspace")
    assert initial.shared_render_cut == nav.shared_render_cut()
    assert nav.materialization_cut_current(initial, space="workspace")

    from adaos.domain.application_access import ApplicationAccessGrant
    from test_application_registry_navigation import digest
    grant = ApplicationAccessGrant(
        grant_id="appgrant.fixture", subject_ref="user:fixture", application_id=app.application_id,
        application_roles=(), permission_ceiling=(), explicit_denies=(), constraints={},
        issuer_ref="user:owner", reviewed_permission_profile_digest=digest("profile"),
    )
    nav.begin_access_grant(grant)
    access_pending = nav.materialization_cut(space="workspace", include_shared=True)
    assert initial.same_identity(access_pending)
    assert access_pending.shared_render_cut is None
    assert nav.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    access_settled = nav.materialization_cut(space="workspace", include_shared=True)
    assert initial.same_identity(access_settled)
    assert access_settled.shared_render_cut != initial.shared_render_cut

    with nav._write() as con:
        con.execute("UPDATE application_navigation_state SET epoch_id='other-epoch' WHERE singleton=1")
    assert nav.current_generation() == initial.generation
    assert not nav.materialization_cut_current(initial, space="workspace")


def test_placement_publication_keeps_another_webspace_resolvable(tmp_path, monkeypatch):
    from adaos.sdk import applications as sdk_applications
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection

    store, nav, ctx, app, value = fixture_state(tmp_path)
    left = store.save_runtime_selection(selection(value, trial=False), expected_revision=0)
    right = selection(value, room="another-webspace", trial=False)
    before = runtime_selection.addressed_scenario_release_observation(
        ctx, left.webspace_id, "editor", workspace_is_dev=False,
    )

    with monkeypatch.context() as interrupted:
        def lose_publication(_nav, _intent, _snapshot, _descriptor, *, transition_pending, placement_webspace_id):
            assert not transition_pending and placement_webspace_id == right.webspace_id
        interrupted.setattr(ApplicationNavigationProjection, "finish_selection", lose_publication)
        store.save_runtime_selection(right, expected_revision=0)

    assert store.get_runtime_selection(right.webspace_id, app.application_id) == right
    assert nav.materialization_cut(space="workspace", webspace_id=left.webspace_id) is not None
    assert nav.desktop_inventory(webspace_id=left.webspace_id).selections == (left,)
    runtime = webspace_runtime.WebspaceScenarioRuntime(ctx)
    stamp = runtime._desktop_catalog_source_stamp(ctx.paths.scenarios_dir(), store.state_dir,
        space="workspace", webspace_id=left.webspace_id, require_addressed=True)
    assert any(ref.startswith("apreg:desktop:") for ref, *_ in stamp)
    monkeypatch.setattr(sdk_applications, "_state_dir", lambda: store.state_dir)
    monkeypatch.setattr(sdk_applications, "_service", lambda: SimpleNamespace(store=store))
    assert sdk_applications._application_home_pin_facts(
        app.application_id, webspace_id=left.webspace_id,
    ) == (("scenario:editor",), True)
    with pytest.raises(NavigationProjectionUnavailable, match="desktop_catalog_projection_pending"):
        sdk_applications._application_home_pin_facts(app.application_id, webspace_id=right.webspace_id)
    during = runtime_selection.addressed_scenario_release_observation(
        ctx, left.webspace_id, "editor", workspace_is_dev=False,
    )
    assert during.digest == before.digest
    with pytest.raises(NavigationProjectionUnavailable, match="desktop_catalog_projection_pending"):
        nav.materialization_cut(space="workspace", webspace_id=right.webspace_id)
    with pytest.raises(NavigationProjectionUnavailable, match="desktop_catalog_projection_pending"):
        runtime._desktop_catalog_source_stamp(ctx.paths.scenarios_dir(), store.state_dir,
            space="workspace", webspace_id=right.webspace_id, require_addressed=True)
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_projection_pending"):
        nav.component_candidates("scenario:editor", webspace_id=right.webspace_id)
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_projection_pending"):
        nav.selections_for_application(app.application_id)

    assert nav.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    assert nav.selections_for_application(app.application_id) == (right, left)

    def unexpected_release_work(*_args, **_kwargs):
        pytest.fail("a placement change cannot recompile or rewrite the selected release")

    with monkeypatch.context() as ordinary:
        ordinary.setattr(ApplicationNavigationProjection, "prepare_selection_interface", unexpected_release_work)
        ordinary.setattr(ApplicationNavigationProjection, "_apply_selection", unexpected_release_work)
        assert store.detach_runtime_placement(right) == "detached"
    assert nav.selections_for_application(app.application_id) == (left,)
    assert nav.desktop_inventory(webspace_id=right.webspace_id).selections == ()


def test_scenario_open_keeps_its_cut_during_neighbor_placement_commit(tmp_path, monkeypatch):
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection

    store, nav, ctx, _, value = fixture_state(tmp_path)
    left = store.save_runtime_selection(selection(value, trial=False), expected_revision=0)
    right = selection(value, room="another-webspace", trial=False)
    original = ApplicationNavigationProjection.component_cut_current
    left_cut = nav.materialization_cut(space="workspace", webspace_id=left.webspace_id)
    right_cut = nav.materialization_cut(space="workspace", webspace_id=right.webspace_id)
    aggregate = nav.current_generation()
    observed_generations = []

    def advance_on_first_recheck(projection, generation, **scope):
        observed_generations.append(generation)
        if len(observed_generations) == 1:
            store.save_runtime_selection(right, expected_revision=0)
        return original(projection, generation, **scope)

    monkeypatch.setattr(ApplicationNavigationProjection, "component_cut_current", advance_on_first_recheck)
    result = runtime_selection.addressed_scenario_release_observation(
        ctx, left.webspace_id, "editor", workspace_is_dev=False,
    )
    assert result.authority == left
    assert observed_generations == [left_cut.generation]
    assert nav.materialization_cut_current(left_cut, space="workspace", webspace_id=left.webspace_id)
    assert not nav.materialization_cut_current(right_cut, space="workspace", webspace_id=right.webspace_id)
    assert nav.desktop_inventory(webspace_id=left.webspace_id).selections == (left,)
    assert nav.desktop_inventory(webspace_id=right.webspace_id).selections == (right,)
    assert nav.current_generation() > aggregate


def test_warm_exact_materialization_reuses_combined_registry_cut(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection
    from adaos.services.scenario.webspace_components.cache import WebspaceCacheState
    from adaos.services.workspaces import index

    store, nav, ctx, app, release_value = fixture_state(tmp_path)
    store.set_channel(app.application_id, "stable", release_value.release_digest, expected_release_digest=None)
    store.save_runtime_selection(selection(release_value, trial=False), expected_revision=0)
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    workspace_reads = []
    def observe_workspace(target):
        workspace_reads.append(target)
        return index.WebspaceManifest(target, str(tmp_path / "desktop.yjs"), 0, kind="workspace", source_mode="workspace")
    monkeypatch.setattr(index, "observe_workspace_manifest", observe_workspace)
    monkeypatch.setattr(webspace_runtime, "describe_webspace_overlay_state",
                        lambda *_: pytest.fail("exact identity entered legacy Workspace mutation path"))
    monkeypatch.setattr(webspace_runtime, "_skill_sources_fingerprint_for_materialization", lambda *_: "skills")
    monkeypatch.setattr(webspace_runtime, "_scenario_source_fingerprint_for_materialization", lambda *_, **__: "source")
    monkeypatch.setattr(webspace_runtime, "_RUNTIME", replace(webspace_runtime._RUNTIME, cache=WebspaceCacheState()))
    def identity(retention):
        return webspace_runtime._scenario_switch_materialization_identity(
            webspace_id="desktop", scenario_id="editor", source_mode="workspace",
            require_addressed=True, retention_sink=retention)

    retention = {}
    first = identity(retention)
    assert first is not None and first["runtime_authority_digest"] and retention["cut"]
    assert workspace_reads == ["desktop"]
    original_read = ApplicationNavigationProjection._read
    reads = []
    @contextmanager
    def counted(owner):
        reads.append(True)
        with original_read(owner) as con:
            yield con

    with monkeypatch.context() as guard:
        guard.setattr(ApplicationNavigationProjection, "_read", counted)
        guard.setattr(ApplicationNavigationProjection, "desktop_catalog_cut",
                      lambda *_, **__: pytest.fail("warm identity reopened desktop cut"))
        guard.setattr(ApplicationNavigationProjection, "shared_render_cut",
                      lambda *_, **__: pytest.fail("warm identity reopened access cut"))
        second_retention = {}
        assert identity(second_retention) == first
        assert second_retention == retention
    # One initial owner cut, one exact component-candidate read, one final
    # owner cut. Native source/authority witnesses are still independently read.
    assert reads == [True, True, True]
    assert workspace_reads == ["desktop", "desktop"]
    for absent_or_dev in (
        None,
        index.WebspaceManifest("desktop", str(tmp_path / "desktop.yjs"), 0,
                               kind="dev", source_mode="dev"),
    ):
        with monkeypatch.context() as guard:
            guard.setattr(index, "observe_workspace_manifest", lambda _target: absent_or_dev)
            guard.setattr(runtime_selection, "selected_application",
                          lambda *_a, **_kw: pytest.fail("missing/DEV Workspace reached selected Application"))
            assert identity({}) is None

    from adaos.domain.application_access import ApplicationAccessGrant
    from test_application_registry_navigation import digest
    grant = ApplicationAccessGrant(
        grant_id="appgrant.fixture", subject_ref="user:fixture", application_id=app.application_id,
        application_roles=(), permission_ceiling=(), explicit_denies=(), constraints={},
        issuer_ref="user:owner", reviewed_permission_profile_digest=digest("profile"),
    )
    with monkeypatch.context() as guard:
        def change_access(*_, **__):
            nav.begin_access_grant(grant)
            return "source"
        guard.setattr(webspace_runtime, "_scenario_source_fingerprint_for_materialization", change_access)
        changed = {}
        assert identity(changed) == first
        assert changed == {}
    assert nav.recover_pending(store, older_than_seconds=0)["recovered"] == 1

    with monkeypatch.context() as guard:
        def change_epoch(*_, **__):
            with nav._write() as con:
                con.execute("UPDATE application_navigation_state SET epoch_id='replaced' WHERE singleton=1")
            return "source"
        guard.setattr(webspace_runtime, "_scenario_source_fingerprint_for_materialization", change_epoch)
        assert identity({}) is None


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
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection
    original = ApplicationNavigationProjection.desktop_inventory
    changed = False
    def concurrent_commit(self, *args, **kwargs):
        nonlocal changed
        result = original(self, *args, **kwargs)
        if not changed:
            changed = True
            store.save_application(replace(app, revision=2, display={"title": "Changed"}), expected_revision=1)
        return result
    monkeypatch.setattr(ApplicationNavigationProjection, "desktop_inventory", concurrent_commit)
    with pytest.raises(NavigationProjectionUnavailable, match="desktop_catalog_changed_during_read"):
        webspace_runtime.WebspaceScenarioRuntime(ctx)._list_desktop_scenarios("workspace", webspace_id="desktop")


def test_desktop_discovery_stamp_does_not_walk_current_application_collections(tmp_path, monkeypatch):
    store, nav, ctx, _, _ = fixture_state(tmp_path)
    runtime = webspace_runtime.WebspaceScenarioRuntime(ctx)
    original = os.scandir
    forbidden = {store.root / name for name in ("installations", "runtime_selections", "runtime_channels")}
    scenarios = ctx.paths.scenarios_dir()

    def scandir(path):
        if isinstance(path, (str, Path)) and Path(path) in forbidden:
            pytest.fail("current desktop catalog enumerated Application authority files")
        if isinstance(path, (str, Path)) and (Path(path) == scenarios or scenarios in Path(path).parents):
            pytest.fail("current desktop catalog enumerated the scenario tree")
        return original(path)

    monkeypatch.setattr(os, "scandir", scandir)
    stamp = runtime._desktop_catalog_source_stamp(ctx.paths.scenarios_dir(), store.state_dir, space="workspace")
    assert any(row[0].startswith("apreg:desktop:") for row in stamp)


def test_current_desktop_catalog_tracks_only_declared_workspace_manifest_dependencies(tmp_path, monkeypatch):
    from adaos.sdk.developer import compositions
    from test_application_registry_projection import _project, _write_project

    store, nav, ctx, _, _ = fixture_state(tmp_path)
    projects = tmp_path / 'projects'
    _write_project(projects, _project('legacy', 'scenario:declared'))
    nav.registry.rebuild_workspace_projects(projects, parser=compositions._parse_project,
                                             schema_bytes=compositions._schema_path().read_bytes())
    scenes = ctx.paths.scenarios_dir()
    orphan = scenes / 'orphan'
    orphan.mkdir()
    orphan_manifest = orphan / 'scenario.yaml'
    orphan_manifest.write_text('id: orphan\ntype: desktop\n', encoding='utf-8')
    monkeypatch.setattr(webspace_runtime.scenarios_loader, 'get_ctx', lambda: ctx)

    def guard_scan(original):
        def invoke(path):
            if isinstance(path, (str, Path)) and (Path(path) == scenes or scenes in Path(path).parents):
                pytest.fail('prepared catalog enumerated scenario directories')
            return original(path)
        return invoke

    monkeypatch.setattr(os, 'scandir', guard_scan(os.scandir))
    monkeypatch.setattr(os, 'listdir', guard_scan(os.listdir))
    runtime = webspace_runtime.WebspaceScenarioRuntime(ctx)

    def ids():
        return {entry[0] for entry in runtime._list_desktop_scenarios('workspace', webspace_id='desktop')}

    assert ids() == {'editor'}  # declared Project but no scenario directory yet
    declared = scenes / 'declared'
    declared.mkdir()
    assert ids() == {'editor'}  # exact missing-manifest witness is now tracked
    manifest = declared / 'scenario.yaml'
    manifest.write_text('id: declared\ntype: widget\n', encoding='utf-8')
    assert ids() == {'editor'}
    manifest.write_text('id: declared\ntype: desktop\n', encoding='utf-8')
    assert ids() == {'editor', 'declared'}

    # A change to a scenario that has no declared launcher is unrelated.
    orphan_manifest.write_text('id: orphan\ntype: desktop\ntitle: Updated\n', encoding='utf-8')
    with monkeypatch.context() as guard:
        guard.setattr(ApplicationStore, 'get_application',
                      lambda *_: pytest.fail('unrelated scenario invalidated launcher membership'))
        assert ids() == {'editor', 'declared'}
    manifest.unlink()
    assert ids() == {'editor'}
    manifest.write_text('id: declared\ntype: desktop\n', encoding='utf-8')
    assert ids() == {'editor', 'declared'}


def test_current_desktop_catalog_observes_missing_primary_and_exact_fallback_manifest(tmp_path, monkeypatch):
    from adaos.sdk.developer import compositions
    from test_application_registry_projection import _project, _write_project

    _, nav, ctx, _, _ = fixture_state(tmp_path)
    projects = tmp_path / 'projects'
    _write_project(projects, _project('legacy', 'scenario:declared'))
    nav.registry.rebuild_workspace_projects(projects, parser=compositions._parse_project,
                                             schema_bytes=compositions._schema_path().read_bytes())
    primary = ctx.paths.scenarios_dir() / 'declared'
    primary.mkdir()
    repo = tmp_path / 'repo'
    fallback = repo / '.adaos' / 'workspace' / 'scenarios' / 'declared'
    fallback.mkdir(parents=True)
    fallback_manifest = fallback / 'scenario.yaml'
    fallback_manifest.write_text('id: declared\ntype: desktop\n', encoding='utf-8')
    ctx.paths.repo_root = lambda: repo
    monkeypatch.setattr(webspace_runtime.scenarios_loader, 'get_ctx', lambda: ctx)
    runtime = webspace_runtime.WebspaceScenarioRuntime(ctx)

    def ids():
        return {entry[0] for entry in runtime._list_desktop_scenarios('workspace', webspace_id='desktop')}

    assert ids() == {'editor', 'declared'}
    primary_manifest = primary / 'scenario.yaml'
    primary_manifest.write_text('id: declared\ntype: widget\n', encoding='utf-8')
    assert ids() == {'editor'}  # the primary now masks the fallback
    primary_manifest.unlink()
    assert ids() == {'editor', 'declared'}
    fallback_manifest.write_text('id: declared\ntype: widget\n', encoding='utf-8')
    assert ids() == {'editor'}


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
    assert entries[0][4:] == (app.application_id, value.release_digest)
    # Current cache hit checks its cut and matching witnesses, not all apps.
    monkeypatch.setattr(ApplicationStore, "get_application", explode)
    assert runtime._list_desktop_scenarios("workspace", webspace_id="desktop") == entries


def test_prepared_desktop_metadata_uses_owner_checkpoint_not_installed_file_stats(tmp_path, monkeypatch):
    from adaos.services.applications.store import application_definition_record_path, application_release_record_path
    from adaos.services.scenario.webspace_components.cache import WebspaceCacheState

    store, nav, ctx, app, value = fixture_state(tmp_path)
    cache = WebspaceCacheState()
    monkeypatch.setattr(webspace_runtime, "_RUNTIME", replace(webspace_runtime._RUNTIME, cache=cache))
    runtime = webspace_runtime.WebspaceScenarioRuntime(ctx)
    first = runtime._list_desktop_scenarios("workspace", webspace_id="desktop", require_addressed=True)
    assert [entry[0] for entry in first] == ["editor"]
    owner_paths = {str(application_definition_record_path(store.state_dir, app.application_id)),
                   str(application_release_record_path(store.state_dir, app.application_id, value.release_digest))}
    original = runtime._desktop_catalog_dependency_stamp
    with monkeypatch.context() as guard:
        def checked(path):
            assert str(path) not in owner_paths, "prepared launcher hit rediscovered owner metadata"
            return original(path)
        guard.setattr(runtime, "_desktop_catalog_dependency_stamp", checked)
        assert runtime._list_desktop_scenarios("workspace", webspace_id="desktop", require_addressed=True) == first
    before = nav.desktop_catalog_cut(space="workspace")
    store.save_installation(installation(value, revision=2, status="removed"), expected_revision=1)
    assert nav.desktop_catalog_cut(space="workspace") != before
    assert runtime._list_desktop_scenarios("workspace", webspace_id="desktop", require_addressed=True) == []


def test_cold_desktop_uses_prepared_static_release_and_definition_facts(tmp_path, monkeypatch):
    from adaos.services.scenario.webspace_components.cache import WebspaceCacheState
    from adaos.services.applications.store import application_definition_record_path, application_release_record_path

    store, nav, ctx, app, value = fixture_state(tmp_path)
    cache = WebspaceCacheState()
    monkeypatch.setattr(webspace_runtime, "_RUNTIME", replace(webspace_runtime._RUNTIME, cache=cache))
    runtime = webspace_runtime.WebspaceScenarioRuntime(ctx)
    owner_paths = {str(application_definition_record_path(store.state_dir, app.application_id)),
                   str(application_release_record_path(store.state_dir, app.application_id, value.release_digest))}
    stamp = runtime._desktop_catalog_dependency_stamp

    def checked(path):
        assert str(path) not in owner_paths, "cold prepared metadata statted an immutable owner source"
        return stamp(path)

    def forbidden(*_args, **_kwargs):
        pytest.fail("cold prepared launcher expanded native metadata")

    monkeypatch.setattr(runtime, "_desktop_catalog_dependency_stamp", checked)
    monkeypatch.setattr(ApplicationStore, "get_application", forbidden)
    monkeypatch.setattr(ApplicationStore, "get_verified_release_projection", forbidden)
    monkeypatch.setattr(ApplicationRegistryProjection, "list_workspace_projects", forbidden)
    entries = runtime._list_desktop_scenarios("workspace", webspace_id="first-touch", require_addressed=True)
    assert len(entries) == 1 and entries[0][0] == "editor" and entries[0][4:] == (
        app.application_id, value.release_digest)
    assert runtime._list_desktop_scenarios("workspace", webspace_id="another-cold-room", require_addressed=True) == entries


def test_desktop_inventory_hydrates_only_actual_matching_placements(tmp_path, monkeypatch):
    from adaos.domain.application import RuntimeSelection

    store = ApplicationStore(tmp_path/"state")
    for app_id, scenario, trial in (("trial_app", "trial_screen", True), ("stable_app", "stable_screen", False)):
        app = application(app_id, scenario)
        value = release(app, scenario)
        store.save_application(app, expected_revision=0)
        store.put_release(value)
        if not trial:
            store.save_installation(installation(value), expected_revision=0)
        for room in ("target", *(f"unrelated-{n:02d}" for n in range(12))):
            store.save_runtime_selection(selection(value, room=room, trial=trial), expected_revision=0)
    nav = ApplicationRegistryProjection(store.state_dir).navigation
    nav.rebuild(store)
    original = RuntimeSelection.from_mapping
    hydrated = []

    def read(cls, raw):
        hydrated.append((raw["application_id"], raw["webspace_id"]))
        return original(raw)

    monkeypatch.setattr(RuntimeSelection, "from_mapping", classmethod(read))
    inventory = nav.desktop_inventory(space="workspace", webspace_id="target")
    assert set(inventory.channel_application_ids) == {"trial_app", "stable_app"}
    assert tuple(item.application_id for item in inventory.selected_editions) == ("trial_app",)
    assert {(item.application_id, item.webspace_id) for item in inventory.selections} == {
        ("trial_app", "target"), ("stable_app", "target"),
    }
    # Native edition headers have no synthetic room. No unrelated
    # RuntimeSelection object is hydrated, even for the Trial owner.
    assert sorted(hydrated) == [("stable_app", "target"), ("trial_app", "target")]
    hydrated.clear()
    assert {item.application_id for item in nav.selections_for_webspace("target")} == {"trial_app", "stable_app"}
    assert sorted(hydrated) == [("stable_app", "target"), ("trial_app", "target")]


def test_missing_prepared_launcher_metadata_uses_only_exact_compatibility_source(tmp_path, monkeypatch):
    from adaos.services.applications.release_interface import RELEASE_INTERFACE_COMPILER_VERSION
    from adaos.services.scenario.webspace_components.cache import WebspaceCacheState

    store, nav, ctx, app, value = fixture_state(tmp_path)
    monkeypatch.setattr(webspace_runtime, "_RUNTIME",
        replace(webspace_runtime._RUNTIME, cache=WebspaceCacheState()))
    with nav._write() as con:
        con.execute("""DELETE FROM application_release_interface
            WHERE application_id=? AND release_digest=? AND compiler_version=?""",
            (app.application_id, value.release_digest, RELEASE_INTERFACE_COMPILER_VERSION))
    original = ApplicationStore.get_verified_release_projection
    reads = []

    def read(self, application_id, release_digest, **kwargs):
        reads.append((application_id, release_digest))
        return original(self, application_id, release_digest, **kwargs)

    monkeypatch.setattr(ApplicationStore, "get_verified_release_projection", read)
    runtime = webspace_runtime.WebspaceScenarioRuntime(ctx)
    assert runtime._list_desktop_scenarios("workspace", webspace_id="old-compiler",
                                          require_addressed=True)[0][0] == "editor"
    assert reads == [(app.application_id, value.release_digest)]


def test_current_desktop_still_observes_external_trial_admission_witness(tmp_path, monkeypatch):
    from adaos.services.applications import lifecycle
    from adaos.services.scenario.webspace_components.cache import WebspaceCacheState

    store, nav, ctx, _, value = fixture_state(tmp_path, trial=True)
    monkeypatch.setattr(webspace_runtime, "_RUNTIME", replace(webspace_runtime._RUNTIME, cache=WebspaceCacheState()))
    path = admission_path(store.state_dir, value.accepted_candidate_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("admitted", encoding="utf-8")
    monkeypatch.setattr(lifecycle, "observe_runtime_admission", lambda *_args, **_kwargs: {
        "admission": path.read_text(encoding="utf-8"), "admission_kind": "installed_local_beta",
    })
    runtime = webspace_runtime.WebspaceScenarioRuntime(ctx)
    assert [item[0] for item in runtime._list_desktop_scenarios("workspace", webspace_id="desktop")] == ["editor"]
    before = nav.desktop_catalog_cut(space="workspace")
    path.write_text("unavailable", encoding="utf-8")
    assert nav.desktop_catalog_cut(space="workspace") == before
    assert runtime._list_desktop_scenarios("workspace", webspace_id="desktop") == []


def test_current_desktop_uses_committed_channel_fence_without_native_file_reads(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore, TRIAL_ACTIVATION_SCHEMA
    from adaos.services.scenario.webspace_components.cache import WebspaceCacheState
    from test_application_registry_navigation import digest

    store, nav, ctx, app, beta = fixture_state(tmp_path, trial=True)
    stable = release(app, "stable_screen", version="1.1.0")
    store.put_release(stable)
    TrialActivationStore(store.state_dir / "artifact_pipeline/trial-activations").save({
        "schema": TRIAL_ACTIVATION_SCHEMA, "idempotency_key": "admission",
        "candidate_ref": {"candidate_id": beta.accepted_candidate_id, "release_digest": beta.release_digest},
        "status": "active", "expires_at": (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat(),
    })
    monkeypatch.setattr(webspace_runtime, "_RUNTIME", replace(webspace_runtime._RUNTIME, cache=WebspaceCacheState()))
    runtime = webspace_runtime.WebspaceScenarioRuntime(ctx)
    channel = ApplicationRuntimeChannel(store.state_dir, app.application_id)
    runner = ApplicationRuntimeTransition(channel)
    snapshot = channel.read_snapshot()
    path_reads = []
    stamp = runtime._desktop_catalog_dependency_stamp

    def addressed_ids():
        # Both cold and warm listing use derived current state for the pending
        # fence, but still retain exact activation/Candidate/admission witnesses.
        with monkeypatch.context() as guard:
            def checked(path):
                path = Path(path)
                assert path.parent != channel.path.parent, "launcher statted a native channel"
                path_reads.append(path)
                return stamp(path)
            guard.setattr(runtime, "_desktop_catalog_dependency_stamp", checked)
            guard.setattr(ApplicationRuntimeChannel, "_connection",
                          lambda *_: pytest.fail("launcher reopened a native channel"))
            return [entry[0] for entry in runtime._list_desktop_scenarios(
                "workspace", webspace_id="desktop", require_addressed=True)]

    assert addressed_ids() == addressed_ids() == ["editor"]
    assert admission_path(store.state_dir, beta.accepted_candidate_id) in path_reads
    original_cut = nav.desktop_catalog_cut(space="workspace")
    original_shared = nav.shared_render_cut()
    original_changes = nav.catalog_changes(after=0, limit=1000).next_sequence
    attempts = []

    def apply(key):
        attempts.append(key)
        assert channel.pending_transitions()
        assert nav.desktop_inventory(space="workspace", webspace_id="desktop").pending_application_ids == {app.application_id}
        assert nav.desktop_catalog_cut(space="workspace") != original_cut
        assert nav.shared_render_cut() != original_shared
        assert nav.catalog_changes(after=0, limit=1000).next_sequence == original_changes
        assert addressed_ids() == addressed_ids() == []
        raise RuntimeError("fixture interrupted")

    kwargs = dict(contract_digest=digest("pending-fence"), expected=snapshot.placements,
                  expected_channel=snapshot.review_payload(), target=selection(stable, revision=2, trial=False),
                  steps=(TransitionStep("apply", apply),))
    with pytest.raises(RuntimeError, match="fixture interrupted"):
        runner.run("pending-fence", **kwargs)
    pending_cut = nav.desktop_catalog_cut(space="workspace")
    assert nav.diagnostics()["pending_runtime_fences"] == 1
    # Progress writes in the retained journal do not advance launcher or
    # membership cuts. A current native rebuild still observes its fence.
    assert addressed_ids() == []
    assert nav.desktop_catalog_cut(space="workspace") == pending_cut
    assert nav.rebuild(store)["pending_runtime_fences"] == 1
    assert addressed_ids() == []
    rebuilt = nav.desktop_catalog_cut(space="workspace")
    recovered = runner.abort("pending-fence", contract_digest=kwargs["contract_digest"],
                            steps=(TransitionStep("verify-source", lambda _: {"ok": True}),))
    assert recovered["aborted"] is True and not channel.pending_transitions()
    assert channel.read_snapshot() == snapshot
    assert nav.diagnostics()["pending_runtime_fences"] == 0
    assert nav.desktop_catalog_cut(space="workspace") != rebuilt
    assert addressed_ids() == addressed_ids() == ["editor"]
    assert len(attempts) == 1


def test_exact_stable_open_uses_one_discovery_cut_and_one_final_fence(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection
    from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable

    store, nav, ctx, app, value = fixture_state(tmp_path)
    reads = []
    original = ApplicationNavigationProjection._read

    @contextmanager
    def tracked(self):
        reads.append(True)
        with original(self) as con:
            yield con

    monkeypatch.setattr(ApplicationNavigationProjection, "_read", tracked)
    observed = runtime_selection.addressed_scenario_release_observation(ctx, "desktop", "editor", workspace_is_dev=False)
    assert observed is not None
    assert (observed.authority.application_id, observed.authority.release_digest) == (app.application_id, value.release_digest)
    assert reads == [True, True]

    # A change after authoritative hydration cannot certify the earlier cut.
    # The fresh discovery encounters the matching pending owner obligation.
    get_installation = ApplicationStore.get_installation
    changed = False

    def concurrent_change(self, application_id):
        nonlocal changed
        result = get_installation(self, application_id)
        if not changed:
            changed = True
            nav.begin_installation(installation(value, revision=2, status="removed"))
        return result

    monkeypatch.setattr(ApplicationStore, "get_installation", concurrent_change)
    with pytest.raises(TrialRuntimeUnavailable, match="addressed_projection_pending"):
        runtime_selection.addressed_scenario_release_observation(ctx, "desktop", "editor", workspace_is_dev=False)


def test_release_bound_materialization_fences_exact_edition_placement_and_source(tmp_path, monkeypatch):
    import asyncio
    import json
    from collections import OrderedDict
    from adaos.domain.application import ApplicationReleaseExpectation, ApplicationReleaseChanged
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore
    from adaos.services.workspaces import index
    from adaos.services.yjs import projection_convergence as convergence

    store, nav, ctx, app, value = fixture_state(tmp_path)
    stable = store.save_runtime_selection(selection(value, trial=False), expected_revision=0)
    channel = ApplicationRuntimeChannel(store.state_dir, app.application_id)
    expectation = ApplicationReleaseExpectation(app.application_id, value.release_digest)
    monkeypatch.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: False)
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(webspace_runtime, "_skill_sources_fingerprint_for_materialization", lambda *_, **__: "skills")
    monkeypatch.setattr(webspace_runtime, "_scenario_source_fingerprint_for_materialization", lambda *_, **__: "source")
    monkeypatch.setattr(index, "observe_workspace_manifest", lambda target:
                        index.WebspaceManifest(target, str(tmp_path / "desktop.yjs"), 0, kind="workspace", source_mode="workspace"))
    monkeypatch.setattr(webspace_runtime, "describe_webspace_overlay_state",
                        lambda *_: pytest.fail("exact identity entered legacy Workspace mutation path"))
    monkeypatch.setattr(webspace_runtime.WebspaceScenarioRuntime, "_list_desktop_scenarios", lambda *a, **k: [])
    identity = webspace_runtime._scenario_switch_materialization_identity(
        webspace_id="desktop", scenario_id="editor", source_mode="workspace", require_addressed=True,
    )
    observation = runtime_selection.addressed_scenario_release_observation(ctx, "desktop", "editor", observe_admission=True)
    assert identity["runtime_authority_digest"] == observation.digest
    assert observation.admission_fact["admission"] == "admitted"
    assert webspace_runtime._verify_expected_scenario_release("desktop", "editor", expectation, observation.digest)
    assert not webspace_runtime._verify_expected_scenario_release("desktop", "editor", expectation, None)
    # The former opaque whole-channel profile has no room incarnation.
    # A retained old precondition cannot silently become a current v2 one.
    old_cut = replace(observation.channel.snapshot, legacy=True)
    old_digest = replace(observation, channel=replace(observation.channel, snapshot=old_cut)).digest
    assert old_digest != observation.digest
    assert not webspace_runtime._verify_expected_scenario_release("desktop", "editor", expectation, old_digest)

    # The asynchronous publication boundary consumes resolver evidence, not
    # only the digest asserted by the Open request.
    for name in ("_projections", "_navigations", "_navigation_requests", "_selector_commits"):
        monkeypatch.setattr(convergence, name, OrderedDict())
    async def immediate(function, *args, **kwargs):
        return function(*args, **kwargs)
    monkeypatch.setattr(webspace_runtime, "run_runtime_interactive", immediate)
    request = "nav:exact-native-cut"
    monkeypatch.setattr(webspace_runtime, "describe_webspace_rebuild_state", lambda *_: {"request_id": request})
    assert convergence.claim_navigation("desktop", request,
        target=convergence.NavigationTarget("editor", release_expectation=expectation))
    asyncio.run(webspace_runtime.require_current_navigation_release("desktop", request, "editor", identity))

    # Independent actual placement changes the complete discovery/lifecycle
    # cut, but not the already-placed room's release and incarnation. The
    # ordinary addressed fallback is still required if the discovery changed.
    before_other = channel.read_snapshot()
    other = store.save_runtime_selection(selection(value, room="other", trial=False), expected_revision=0)
    with_other = channel.read_snapshot()
    assert with_other.observation_digest() != before_other.observation_digest()
    assert with_other.placement_generation("desktop") == before_other.placement_generation("desktop")
    unchanged = runtime_selection.addressed_scenario_release_observation(ctx, "desktop", "editor")
    assert unchanged.digest == observation.digest
    assert webspace_runtime._verify_expected_scenario_release("desktop", "editor", expectation, observation.digest)
    if observation.component_cut is not None and observation.component_cut != unchanged.component_cut:
        assert runtime_selection.recheck_bound_placed_scenario_release(ctx, "desktop", "editor",
            app.application_id, value.release_digest, observation.digest, observation.component_cut) is None
    asyncio.run(webspace_runtime.require_current_navigation_release("desktop", request, "editor", identity))
    assert channel.detach_placement(other, expected_channel=with_other.review_payload()) == "detached"
    assert webspace_runtime._verify_expected_scenario_release("desktop", "editor", expectation, observation.digest)
    asyncio.run(webspace_runtime.require_current_navigation_release("desktop", request, "editor", identity))

    snapshot = channel.read_snapshot()
    assert channel.detach_placement(stable, expected_channel=snapshot.review_payload()) == "detached"
    channel.select(stable, expected_revision=0, join_existing=True,
                   expected_edition_revision=snapshot.edition_revision)
    assert channel.read_snapshot().placement("desktop") == stable  # exact placement-object ABA
    assert webspace_runtime._verify_expected_scenario_release("desktop", "editor", expectation)
    with pytest.raises(ApplicationReleaseChanged):
        asyncio.run(webspace_runtime.require_current_navigation_release("desktop", request, "editor", identity))
    current = runtime_selection.addressed_scenario_release_observation(ctx, "desktop", "editor")
    assert current.digest != observation.digest

    # Different execution roots sharing the same immutable Project release
    # cannot reuse the earlier materialized authority.
    monkeypatch.setattr(TrialActivationStore, "load", lambda *_: {
        "status": "completed", "expires_at": "2099-01-01T00:00:00Z",
        "candidate_ref": {"candidate_id": value.accepted_candidate_id, "release_digest": value.release_digest},
    })
    snapshot = channel.read_snapshot()
    beta = replace(stable, source="local_trial", runtime_root_ref=f"trial:{value.accepted_candidate_id}", revision=2)
    channel.select(beta, expected_revision=1, expected_channel=snapshot.review_payload())
    assert webspace_runtime._verify_expected_scenario_release("desktop", "editor", expectation)
    assert not webspace_runtime._verify_expected_scenario_release("desktop", "editor", expectation, current.digest)
    snapshot = channel.read_snapshot()
    channel.select(replace(stable, revision=3), expected_revision=2, expected_channel=snapshot.review_payload())
    restored = runtime_selection.addressed_scenario_release_observation(ctx, "desktop", "editor")
    assert restored.digest != current.digest

    # Installation revision and exact immutable source bytes are independent
    # witnesses even if the effective release digest does not change.
    store.save_installation(installation(value, revision=2), expected_revision=1)
    installed = runtime_selection.addressed_scenario_release_observation(ctx, "desktop", "editor")
    assert installed.digest != restored.digest
    raw = store._release_path(app.application_id, value.release_digest)
    raw.write_text(json.dumps(json.loads(raw.read_text(encoding="utf8")), ensure_ascii=False, indent=4), encoding="utf8")
    assert not webspace_runtime._verify_expected_scenario_release("desktop", "editor", expectation, installed.digest)
    assert webspace_runtime._verify_expected_scenario_release("desktop", "editor", expectation)


def test_exact_open_reuses_one_native_channel_and_verified_release_read(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection

    store, nav, ctx, app, value = fixture_state(tmp_path)
    store.save_runtime_selection(selection(value, trial=False), expected_revision=0)
    with nav._write() as con:
        con.execute("UPDATE application_navigation_state SET epoch_id='bound-epoch' WHERE singleton=1")
    monkeypatch.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: False)
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    native, registry, release_reads = [], [], []
    connection, read = ApplicationRuntimeChannel._connection, ApplicationNavigationProjection._read
    verified = ApplicationStore._verified_release_record
    @contextmanager
    def native_read(owner, **options):
        native.append(owner.application_id)
        with connection(owner, **options) as con:
            yield con
    @contextmanager
    def registry_read(owner):
        registry.append(True)
        with read(owner) as con:
            yield con
    def release_read(owner, app_id, digest):
        release_reads.append((app_id, digest))
        return verified(owner, app_id, digest)
    monkeypatch.setattr(ApplicationRuntimeChannel, "_connection", native_read)
    monkeypatch.setattr(ApplicationNavigationProjection, "_read", registry_read)
    monkeypatch.setattr(ApplicationStore, "_verified_release_record", release_read)
    monkeypatch.setattr(ApplicationRuntimeChannel, "pending_transitions",
                        lambda *_: pytest.fail("separate native journal read"))
    monkeypatch.setattr(ApplicationStore, "get_release", lambda *_: pytest.fail("duplicate exact release body"))
    expectation = ApplicationReleaseExpectation(app.application_id, value.release_digest)
    observed = webspace_runtime._verify_expected_scenario_release(
        "desktop", "editor", expectation, return_observation=True)
    assert observed.component_cut == (nav.current_generation(), "bound-epoch")
    assert native == [app.application_id]
    assert registry == [True, True, True]  # two Open reads and the independent test witness
    assert release_reads == [(app.application_id, value.release_digest)]
    native.clear()
    registry.clear()
    release_reads.clear()
    assert webspace_runtime._verify_expected_scenario_release(
        "desktop", "editor", expectation, observed.digest, component_cut=observed.component_cut)
    assert registry == [True]  # only the unchanged discovery cut, not a second candidate lookup
    assert native == [app.application_id]
    assert release_reads == [(app.application_id, value.release_digest)]


def test_bound_placed_recheck_requires_fresh_owner_and_falls_back_on_changed_registry_cut(tmp_path, monkeypatch):
    import json
    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel

    store, nav, ctx, app, value = fixture_state(tmp_path)
    placed = store.save_runtime_selection(selection(value, trial=False), expected_revision=0)
    with nav._write() as con:
        con.execute("UPDATE application_navigation_state SET epoch_id='first-epoch' WHERE singleton=1")
    monkeypatch.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: False)
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    expectation = ApplicationReleaseExpectation(app.application_id, value.release_digest)
    observation = runtime_selection.addressed_scenario_release_observation(
        ctx, "desktop", "editor", observe_admission=True)
    assert observation.component_cut is not None
    original = runtime_selection.addressed_scenario_release_observation
    discoveries = []
    def full_lookup(*args, **kwargs):
        discoveries.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(runtime_selection, "addressed_scenario_release_observation", full_lookup)
    def verify():
        return webspace_runtime._verify_expected_scenario_release(
            "desktop", "editor", expectation, observation.digest, component_cut=observation.component_cut)
    with monkeypatch.context() as guard:
        guard.setattr(ApplicationStore, "get_channels",
                      lambda *_: pytest.fail("a bound launcher classified its publication channel"))
        assert verify() and not discoveries

    # A different projection epoch with the same generation cannot certify
    # the original discovery. The full owner lookup may independently prove it.
    with nav._write() as con:
        con.execute("UPDATE application_navigation_state SET epoch_id='new-epoch' WHERE singleton=1")
    assert verify() and discoveries == [True]
    observation = original(ctx, "desktop", "editor", observe_admission=True)
    unrelated = application("unrelated_owner", "other_screen")
    store.save_application(unrelated, expected_revision=0)
    discoveries.clear()
    assert verify() and discoveries == [True]
    observation = original(ctx, "desktop", "editor", observe_admission=True)

    # Dynamic admission and the actual native and release-byte witnesses
    # are still read even when component discovery has not changed.
    discoveries.clear()
    with monkeypatch.context() as guard:
        def absent_installation(*_):
            raise FileNotFoundError(app.application_id)
        guard.setattr(ApplicationStore, "get_installation", absent_installation)
        assert not verify() and not discoveries
    with monkeypatch.context() as guard:
        guard.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: True)
        assert not verify() and not discoveries
        guard.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: None)
        assert not verify() and not discoveries
    raw = store._release_path(app.application_id, value.release_digest)
    original_bytes = raw.read_bytes()
    raw.write_text(json.dumps(json.loads(original_bytes), ensure_ascii=False, indent=4), encoding="utf8")
    assert not verify() and not discoveries
    raw.write_bytes(original_bytes)
    assert verify() and not discoveries

    # Even an actual same-placement ABA has advanced the native cut.
    channel = ApplicationRuntimeChannel(store.state_dir, app.application_id)
    snapshot = channel.read_snapshot()
    assert channel.detach_placement(placed, expected_channel=snapshot.review_payload()) == "detached"
    channel.select(placed, expected_revision=0, join_existing=True,
                   expected_edition_revision=snapshot.edition_revision)
    assert channel.read_snapshot().placement("desktop") == placed
    assert not verify()
    observation = original(ctx, "desktop", "editor", observe_admission=True)
    # Another selected owner for the same component invalidates discovery.
    duplicate = application("second_owner", "editor")
    store.save_application(duplicate, expected_revision=0)
    duplicate_release = release(duplicate)
    store.put_release(duplicate_release)
    store.save_runtime_selection(selection(duplicate_release, trial=False), expected_revision=0)
    discoveries.clear()
    assert not verify() and discoveries == [True]


def test_trial_source_validation_reuses_open_discovery_and_fences_same_placement(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable

    store, nav, ctx, app, value = fixture_state(tmp_path, trial=True)
    with nav._write() as con:
        con.execute("UPDATE application_navigation_state SET epoch_id='bound-trial' WHERE singleton=1")
    observed = runtime_selection.addressed_scenario_release_observation(
        ctx, "desktop", "editor", workspace_is_dev=False)
    assert observed.component_cut is not None
    assert observed.authority.runtime_root_ref == f"trial:{value.accepted_candidate_id}"
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    source = Mock()
    trial = SimpleNamespace(candidate_id=value.accepted_candidate_id, release_digest=value.release_digest,
                            component=Mock(return_value=object()), verified_source=source)
    resolve = Mock(return_value=trial)
    monkeypatch.setattr(runtime_selection.NativeTrialRuntime, "resolve", resolve)
    rediscovery = Mock(return_value=trial)
    monkeypatch.setattr(runtime_selection, "selected_trial", rediscovery)

    def validate():
        return webspace_runtime._scenario_exists_in_webspace(
            "editor", space="workspace", webspace_id="desktop", require_admission=True,
            workspace_is_dev=False, bound_trial=observed)

    assert validate()
    rediscovery.assert_not_called()
    resolve.assert_called_once_with(ctx, value.accepted_candidate_id, value.release_digest, application_id=app.application_id)
    source.assert_called_once_with(trial.component.return_value)
    source.side_effect = TrialRuntimeUnavailable("Trial source differs from its package")
    with pytest.raises(TrialRuntimeUnavailable, match="differs from its package"):
        validate()
    rediscovery.assert_not_called()
    source.side_effect = None

    observe = runtime_selection.addressed_scenario_release_observation
    reobserve = Mock(wraps=observe)
    monkeypatch.setattr(runtime_selection, "addressed_scenario_release_observation", reobserve)
    with nav._write() as con:
        con.execute("UPDATE application_navigation_state SET epoch_id='new-trial' WHERE singleton=1")
    assert validate()
    reobserve.assert_called_once_with(ctx, "desktop", "editor", workspace_is_dev=False, open_destination=False)
    assert source.call_count == 3
    observed = observe(
        ctx, "desktop", "editor", workspace_is_dev=False)

    # A detach/rejoin can recreate the same selection fields. The current
    # placement generation must still invalidate the previous observation.
    placed = observed.authority
    channel = ApplicationRuntimeChannel(store.state_dir, app.application_id)
    snapshot = channel.read_snapshot()
    assert channel.detach_placement(placed, expected_channel=snapshot.review_payload()) == "detached"
    channel.select(placed, expected_revision=0, join_existing=True,
                   expected_edition_revision=snapshot.edition_revision)
    assert channel.read_snapshot().placement("desktop") == placed
    with pytest.raises(TrialRuntimeUnavailable, match="placement changed"):
        validate()
    assert source.call_count == 3
    rediscovery.assert_not_called()
    reobserve.assert_called_once()


def test_implicit_installation_open_respects_native_pending_transition(tmp_path, monkeypatch):
    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep

    store, _, ctx, app, value = fixture_state(tmp_path)
    monkeypatch.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: False)
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    expectation = ApplicationReleaseExpectation(app.application_id, value.release_digest)
    assert webspace_runtime._verify_expected_scenario_release("desktop", "editor", expectation)
    snapshot = store.read_application_runtime_channel(app.application_id)
    channel = ApplicationRuntimeChannel(store.state_dir, app.application_id)
    with pytest.raises(RuntimeChannelConflict):
        ApplicationRuntimeTransition(channel).run("pending-installation",
            contract_digest="sha256:" + "a"*64, expected=snapshot.placements,
            expected_channel=snapshot.review_payload(), target=selection(value, trial=False),
            steps=[TransitionStep("verify", lambda _: {"ok": False})])
    observed = runtime_selection.addressed_scenario_release_observation(ctx, "desktop", "editor", observe_admission=True)
    assert observed.authority.release_digest == value.release_digest
    assert observed.channel.transition_pending
    assert observed.admission_fact["reason"] == "RuntimeTransitionPending"
    assert not webspace_runtime._verify_expected_scenario_release("desktop", "editor", expectation)


@pytest.mark.parametrize("placement", ["implicit", "placed", "unplaced"])
def test_bound_open_reuses_exact_preflight_for_placement_without_rediscovery(tmp_path, monkeypatch, placement):
    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.services.applications import runtime_placement
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel

    store, _, ctx, app, value = fixture_state(tmp_path)
    channel = ApplicationRuntimeChannel(store.state_dir, app.application_id)
    if placement != "implicit":
        first = store.save_runtime_selection(selection(value, trial=False), expected_revision=0)
        if placement == "unplaced":
            snapshot = channel.read_snapshot()
            assert channel.detach_placement(first, expected_channel=snapshot.review_payload()) == "detached"
    row = SimpleNamespace(is_dev=False)
    monkeypatch.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: False)
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(runtime_placement, "get_workspace", lambda _: row)
    monkeypatch.setattr(runtime_placement, "is_workspace_deleted", lambda _: False)
    expectation = ApplicationReleaseExpectation(app.application_id, value.release_digest)
    observed = webspace_runtime._verify_expected_scenario_release("desktop", "editor", expectation,
                                                                return_observation=True)
    assert isinstance(observed, runtime_selection.RuntimeAuthorityObservation)
    monkeypatch.setattr(runtime_placement, "scenario_runtime_channel",
                        lambda *_, **__: pytest.fail("placement repeated global entrypoint discovery"))
    attached = runtime_placement.attach_scenario_runtime(ctx, "desktop", "editor", workspace=row,
        release_expectation=expectation, open_observation=observed)
    assert attached is (placement == "unplaced")
    actual = channel.read_snapshot()
    if placement == "implicit":
        assert actual is None
    else:
        assert actual.selected_edition == observed.channel.snapshot.selected_edition
        assert actual.placement("desktop") is not None


def test_bound_placement_cannot_join_a_same_release_edition_changed_after_preflight(tmp_path, monkeypatch):
    from adaos.domain.application import ApplicationReleaseChanged, ApplicationReleaseExpectation, SelectedRuntimeEdition
    from adaos.services.applications import runtime_placement
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep

    store, _, ctx, app, value = fixture_state(tmp_path)
    first = store.save_runtime_selection(selection(value, trial=False), expected_revision=0)
    channel = ApplicationRuntimeChannel(store.state_dir, app.application_id)
    snapshot = channel.read_snapshot()
    assert channel.detach_placement(first, expected_channel=snapshot.review_payload()) == "detached"
    row = SimpleNamespace(is_dev=False)
    monkeypatch.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: False)
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(runtime_placement, "get_workspace", lambda _: row)
    monkeypatch.setattr(runtime_placement, "is_workspace_deleted", lambda _: False)
    expectation = ApplicationReleaseExpectation(app.application_id, value.release_digest)
    observed = webspace_runtime._verify_expected_scenario_release("desktop", "editor", expectation,
                                                                return_observation=True)
    current = channel.read_snapshot()
    target = SelectedRuntimeEdition(app.application_id, "local_trial", value.release_digest,
                                    f"trial:{value.accepted_candidate_id}", current.edition_revision + 1)
    result = ApplicationRuntimeTransition(channel).run("same-release-cutover",
        contract_digest="sha256:" + "a" * 64, expected=current.placements, expected_channel=current.review_payload(),
        target=target, steps=[TransitionStep("verify", lambda _: {"ok": True})])
    assert result["completed"]
    current = channel.read_snapshot()
    with pytest.raises(ApplicationReleaseChanged):
        runtime_placement.attach_scenario_runtime(ctx, "desktop", "editor", workspace=row,
            release_expectation=expectation, open_observation=observed)
    assert channel.read_snapshot() == current and not current.placements


def test_exact_logical_open_can_bind_only_the_single_actual_attachment(tmp_path, monkeypatch):
    from adaos.domain.application import ApplicationReleaseExpectation, SelectedRuntimeEdition
    from adaos.services.applications import runtime_placement

    store, _, ctx, app, value = fixture_state(tmp_path)
    store.save_runtime_selection(selection(value, room="other", trial=False), expected_revision=0)
    row = SimpleNamespace(is_dev=False)
    monkeypatch.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: False)
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(runtime_placement, "get_workspace", lambda _: row)
    monkeypatch.setattr(runtime_placement, "is_workspace_deleted", lambda _: False)
    observe = lambda: runtime_selection.addressed_scenario_release_observation(ctx, "desktop", "editor", observe_admission=True)
    before = observe()
    assert isinstance(before.authority, SelectedRuntimeEdition)
    expected = ApplicationReleaseExpectation(app.application_id, value.release_digest, before.digest)
    legacy_digest = before._digest(scope_logical=False)
    assert before.matches_legacy_logical_digest(legacy_digest)
    # Other placements can commit between observation, attachment and the
    # next read. The selected edition and this room define the native effect.
    store.save_runtime_selection(selection(value, room="another", trial=False), expected_revision=0)
    current = observe()
    assert current.digest == before.digest
    assert not current.matches_legacy_logical_digest(legacy_digest)
    receipts = []
    assert runtime_placement.attach_scenario_runtime(ctx, "desktop", "editor", workspace=row,
        release_expectation=expected, open_observation=before, placement_receipts=receipts)
    receipt, = receipts
    after = observe()
    assert after.digest != before.digest and before.matches_attachment(after, receipt)
    assert not after.matches_attachment(before, receipt)
    store.save_runtime_selection(selection(value, room="third", trial=False), expected_revision=0)
    later = observe()
    assert before.matches_attachment(later, receipt) and later.digest == after.digest

    assert store.detach_runtime_placement(receipt.selection) == "detached"
    store.save_runtime_selection(receipt.selection, expected_revision=0)
    replaced = observe()
    assert replaced.authority == receipt.selection
    assert not before.matches_attachment(replaced, receipt)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["placed_v1", "placed_v2", "logical_v3", "logical_legacy", "stale_v2", "untyped_v2"])
async def test_switch_admission_binds_native_witness_before_any_rebuild(tmp_path, monkeypatch, case):
    import asyncio
    from unittest.mock import Mock
    from adaos.domain.application import ApplicationReleaseChanged, ApplicationReleaseExpectation
    from adaos.services.applications import runtime_placement
    from adaos.services.scenario.webspace_components.scenario_switching import (
        ScenarioSwitchOperations, WebspaceScenarioSwitchingService,
    )
    from adaos.services.scenario.webspace_components.state import WebspaceTaskState
    from adaos.services.yjs import projection_convergence as convergence

    store, nav, ctx, app, value = fixture_state(tmp_path)
    room = "bound-runtime-" + case.replace("_", "-")
    logical = case in {"logical_v3", "logical_legacy"}
    first_room = "other" if logical else room
    store.save_runtime_selection(selection(value, room=first_room, trial=False), expected_revision=0)
    with nav._write() as con:
        con.execute("UPDATE application_navigation_state SET epoch_id='switch-epoch' WHERE singleton=1")
    row = SimpleNamespace(is_dev=False, effective_kind="workspace", effective_source_mode="workspace",
                          effective_home_scenario="home")
    monkeypatch.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: False)
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(runtime_placement, "get_workspace", lambda _: row)
    monkeypatch.setattr(runtime_placement, "is_workspace_deleted", lambda _: False)
    observation = lambda: runtime_selection.addressed_scenario_release_observation(ctx, room, "editor", observe_admission=True)
    before = observation()
    status = {"pending": False, "status": "ready", "scenario_id": "home"}
    planned = []
    def schedule(target, **kwargs):
        planned.append(kwargs)
        status.update(pending=True, status="scheduled", scenario_id=kwargs["scenario_id"], request_id=kwargs["request_id"])
    verify = Mock(side_effect=lambda target, scenario, expected: webspace_runtime._verify_expected_scenario_release(
        target, scenario, expected, return_observation=True))
    if case == "untyped_v2":
        verify = Mock(return_value=True)
    attach = Mock(side_effect=lambda target, scenario, **kwargs:
        runtime_placement.attach_scenario_runtime(ctx, target, scenario, **kwargs))
    ops = ScenarioSwitchOperations(
        task_state=WebspaceTaskState(), log=Mock(), workspace_index=SimpleNamespace(get_workspace=lambda _: row),
        describe_operational_state=lambda _: asyncio.sleep(0, result=SimpleNamespace(current_scenario="home", effective_home_scenario="home")),
        describe_rebuild_state=lambda _: dict(status), record_timing=lambda *args: None,
        materialization_scenario_from_rebuild_state=lambda _: "home", read_effective_materialization_scenario=None,
        scenario_switch_mode=lambda: "pointer_only", copy_timing_map=lambda _: {},
        derive_phase_timings=lambda **kwargs: {}, finalize_timing_map=lambda value, **kwargs: value,
        scenario_exists_for_switch=lambda *args, **kwargs: True, set_rebuild_status=Mock(),
        set_rebuild_status_if_current=Mock(), sync_webspace_listing_target=None,
        schedule_scenario_switch_rebuild=schedule, complete_scenario_switch_rebuild=None,
        prepare_scenario_runtime=attach, verify_scenario_release=verify,
    )
    request_id = "nav:bound-runtime-" + case
    options = dict(request_id=request_id, wait_for_rebuild=False, expected_application_id=app.application_id,
                   expected_release_digest=value.release_digest)
    if case != "placed_v1":
        expected_digest = before._digest(scope_logical=False) if case == "logical_legacy" else before.digest
        options["expected_runtime_authority_digest"] = "sha256:"+"f"*64 if case == "stale_v2" else expected_digest
    service = WebspaceScenarioSwitchingService()
    result = await service.switch(ops, room, "editor", **options)
    if case in {"stale_v2", "untyped_v2"}:
        assert result["error"] == "application_release_changed" and not result["accepted"]
        assert not planned and not attach.called
        assert convergence.navigation_runtime_authority_digest(room, request_id) is None
        return
    after = observation()
    assert result["accepted"] and len(planned) == 1
    assert result["runtime_authority_digest"] == after.digest
    assert convergence.navigation_runtime_authority_digest(room, request_id) == after.digest
    assert after.component_cut is not None
    assert convergence.navigation_runtime_authority_component_cut(room, request_id) == after.component_cut
    assert verify.call_count == (2 if logical else 1)
    assert (before.digest != after.digest) is logical
    def identity(ref):
        return {"schema": "adaos.materialization.identity.v1", "webspace_id": room,
                "scenario_id": "editor", "application_id": app.application_id,
                "application_release_digest": value.release_digest,
                "runtime_authority_digest": ref}
    convergence.require_navigation_release_identity(room, request_id, "editor", identity(after.digest))
    # Retry an admitted logical Open with its original immutable intent;
    # the actual post-attachment witness remains the request's fence.
    await asyncio.sleep(0)
    duplicate = await service.switch(ops, room, "editor", **options)
    assert duplicate["accepted"] and duplicate["runtime_authority_digest"] == after.digest
    assert len(planned) == 1
    store.save_runtime_selection(selection(value, room="later-room", trial=False), expected_revision=0)
    independent = observation()
    assert independent.digest == after.digest
    convergence.require_navigation_release_identity(room, request_id, "editor", identity(independent.digest))
    # The same actual placement payload in this room is no longer the same
    # admitted incarnation once its owner removed and reattached it.
    assert store.detach_runtime_placement(independent.authority) == "detached"
    store.save_runtime_selection(independent.authority, expected_revision=0, join_existing=True,
        expected_edition_revision=independent.channel.snapshot.edition_revision)
    changed = observation()
    assert changed.authority == after.authority
    assert changed.digest != after.digest
    with pytest.raises(ApplicationReleaseChanged):
        convergence.require_navigation_release_identity(room, request_id, "editor", identity(changed.digest))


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
    monkeypatch.setattr(ApplicationStore, "list_selected_runtime_editions",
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
    monkeypatch.setattr(ApplicationStore, "list_selected_runtime_editions",
                        lambda *_: pytest.fail("current materialization walked global runtime state"))
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(
        webspace_runtime._log,
        "warning",
        lambda message, *args: slow_logs.append(message % args),
    )
    monkeypatch.setattr(webspace_runtime, "_skill_sources_fingerprint_for_materialization", lambda *_, **__: "skills")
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


@pytest.mark.parametrize("placed", [False, True])
def test_switch_observation_reuses_real_addressed_catalog_and_exact_payload_identity(tmp_path, monkeypatch, placed):
    from collections import OrderedDict
    from adaos.services.scenario.application_switch_observation import observe_application_switches
    from adaos.services.scenario.webspace_components.cache import WebspaceCacheState
    from adaos.services.skill import service_supervisor
    from adaos.services.workspaces import index
    from adaos.services.yjs import projection_convergence as convergence

    store, nav, ctx, app, value = fixture_state(tmp_path)
    if placed:
        store.save_runtime_selection(selection(value, trial=False), expected_revision=0)
    for name in ("_projections", "_navigations", "_navigation_requests", "_selector_commits"):
        monkeypatch.setattr(convergence, name, OrderedDict())
    cache = WebspaceCacheState()
    monkeypatch.setattr(webspace_runtime, "_RUNTIME", replace(webspace_runtime._RUNTIME, cache=cache))
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    row = index.WebspaceManifest("desktop", str(tmp_path / "desktop.yjs"), 0, kind="workspace", source_mode="workspace")
    monkeypatch.setattr(index, "get_workspace", lambda _: row)
    monkeypatch.setattr(index, "observe_workspace_manifest", lambda _: row)
    monkeypatch.setattr(index, "ensure_workspace", lambda *_: pytest.fail("passive observation created a Workspace"))
    monkeypatch.setattr(webspace_runtime, "_skill_sources_fingerprint_for_materialization", lambda *_, **__: "skills")
    monkeypatch.setattr(webspace_runtime, "_scenario_source_fingerprint_for_materialization", lambda *_, **__: "source")
    monkeypatch.setattr(service_supervisor, "observe_application_service_execution", lambda _: ((), False))
    # A current observation may not reopen the old global collection paths.
    monkeypatch.setattr(ApplicationStore, "list_installations", lambda *_: pytest.fail("global installation scan"))
    monkeypatch.setattr(ApplicationStore, "list_runtime_selections", lambda *_: pytest.fail("global selection scan"))
    monkeypatch.setattr(ApplicationStore, "list_selected_runtime_editions", lambda *_: pytest.fail("global authority scan"))

    identity = webspace_runtime._scenario_switch_materialization_identity(
        webspace_id="desktop", scenario_id="editor", source_mode="workspace",
    )
    assert identity["application_id"] == app.application_id
    key = webspace_runtime._materialized_webspace_cache_key(identity, cache_mode="payload_only")
    cache.put_materialized_webspace(
        key, {"identity": identity, "cache_mode": "payload_only", "materialized_payload": {
                  "webspace_id": "desktop", "scenario_id": "editor", "metadata": {"materialization": {"identity": identity},
                      "application": {"id": app.application_id, "release_digest": value.release_digest}},
              },
              "_cache_size_bytes": 100}, max_entries=4, max_bytes=1024,
    )
    # A current-selector-only overlay creation no longer changes a page key.
    row.ui_overlay_json = json.dumps({"workspace": {"currentScenario": "editor"}})
    result = observe_application_switches("desktop")
    assert result["state"] == "ready"
    assert len(result["entries"]) == 1
    assert result["entries"][0]["application_id"] == app.application_id
    assert result["entries"][0]["release_digest"] == value.release_digest
    assert result["entries"][0]["view_state"] == "warm_view"
    assert result["entries"][0]["execution_state"] == "unknown"
    # An actual declarative overlay change invalidates the old cache identity.
    row.ui_overlay_json = json.dumps({"desktop": {"pinnedApplications": ["changed"]}})
    assert observe_application_switches("desktop")["entries"] == []
    row.ui_overlay_json = None
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep
    channel = ApplicationRuntimeChannel(store.state_dir, app.application_id)
    snapshot = store.read_application_runtime_channel(app.application_id)
    target = snapshot.selected_edition or selection(value, trial=False)
    with pytest.raises(RuntimeChannelConflict):
        ApplicationRuntimeTransition(channel).run("switcher-pending",
            contract_digest="sha256:" + "a" * 64, expected=snapshot.placements,
            expected_channel=snapshot.review_payload(), target=target,
            steps=[TransitionStep("verify", lambda _: {"ok": False})])
    # A resident page is not selectable readiness across a native transition
    # fence, either with an actual placement or an implicit installation.
    blocked = observe_application_switches("desktop")
    assert blocked["state"] == "ready" and blocked["entries"] == []


@pytest.mark.parametrize("trial", [False, True])
def test_release_precondition_observes_only_addressed_authority_without_warming(tmp_path, monkeypatch, trial):
    store, nav, ctx, app, value = fixture_state(tmp_path, trial=trial, alias=True)
    from adaos.services.workspaces import index

    monkeypatch.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: False)
    monkeypatch.setattr(index, "get_workspace", lambda _: SimpleNamespace(is_dev=False))
    monkeypatch.setattr(ApplicationStore, "list_installations", lambda *_: pytest.fail("global installation scan"))
    monkeypatch.setattr(ApplicationStore, "list_runtime_selections", lambda *_: pytest.fail("global selection scan"))
    monkeypatch.setattr(runtime_selection.NativeTrialRuntime, "resolve", lambda *_: pytest.fail("executor warming"))
    room = "second" if trial else "desktop"  # unbound Trial witness uses the existing admitted release
    observed = runtime_selection.addressed_scenario_release_observation(ctx, room, "editor")
    assert observed is not None
    assert observed.authority.application_id == app.application_id
    assert observed.authority.release_digest == value.release_digest
    assert runtime_selection.addressed_scenario_release_observation(ctx, room, "missing") is None


def test_unplaced_trial_has_logical_discovery_but_no_scoped_materialization_owner(tmp_path, monkeypatch):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.workspaces import index
    store, nav, ctx, app, value = fixture_state(tmp_path, trial=True)
    channel = ApplicationRuntimeChannel(store.state_dir, app.application_id)
    current = channel.read_snapshot()
    assert channel.detach_placement(current.placements[0], expected_channel=current.review_payload()) == "detached"
    edition = channel.read_edition()
    monkeypatch.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: False)
    monkeypatch.setattr(index, "get_workspace", lambda _: SimpleNamespace(is_dev=False))
    monkeypatch.setattr(ApplicationStore, "list_runtime_selections", lambda *_: pytest.fail("global selection scan"))
    monkeypatch.setattr(ApplicationStore, "runtime_channel_catalog_snapshot", lambda *_a, **_k: pytest.fail("global channel scan"))
    monkeypatch.setattr(runtime_selection.NativeTrialRuntime, "resolve", lambda *_: pytest.fail("passive executor warming"))
    assert runtime_selection.selected_application(ctx, "", "scenario", "editor", require_addressed=True) == edition
    assert runtime_selection.selected_application(ctx, "desktop", "scenario", "editor", require_addressed=True) is None
    observed = runtime_selection.addressed_scenario_release_observation(ctx, "desktop", "editor")
    assert observed is not None
    assert observed.authority == edition
    assert not hasattr(edition, "webspace_id")


def test_trial_launcher_materialization_uses_the_current_webspace_placement_cut(tmp_path, monkeypatch):
    store, nav, ctx, app, value = fixture_state(tmp_path, trial=True)
    other = application("other_app", "other_editor")
    other_release = release(other, "other_editor")
    store.save_application(other, expected_revision=0)
    store.put_release(other_release)
    store.save_runtime_selection(selection(other_release, room="other-room"), expected_revision=0)
    monkeypatch.setattr(ApplicationStore, "list_runtime_selections", lambda *_: pytest.fail("semantic launcher scan of unrelated selections"))
    monkeypatch.setattr(runtime_selection, "_trial_launcher_availability", lambda *_: {"status": "ready"})
    monkeypatch.setattr(runtime_selection.NativeTrialRuntime, "resolve", lambda *_: pytest.fail("launcher warming"))
    entries = runtime_selection.trial_launcher_entries(ctx, "desktop")
    assert [(item["application_id"], item["scenario_id"], item["runtime_selection"]["release_digest"]) for item in entries] == [
        (app.application_id, "editor", value.release_digest),
    ]
    assert runtime_selection.trial_launcher_entries(ctx, "empty-room") == []


def test_unbound_desktop_observes_the_beta_it_will_open_not_its_old_stable_view(tmp_path, monkeypatch):
    from collections import OrderedDict
    from contextlib import contextmanager
    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.services.applications import lifecycle, runtime_placement
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection
    from adaos.services.scenario.application_switch_observation import observe_application_switches
    from adaos.services.scenario.webspace_components.cache import WebspaceCacheState
    from adaos.services.skill import service_supervisor
    from adaos.services.workspaces import index
    from adaos.services.yjs import projection_convergence as convergence

    store, nav, ctx, app, stable = fixture_state(tmp_path)
    beta = release(app, version="1.1.0")
    store.put_release(beta)
    selected = selection(beta, room="other-room")
    store.save_runtime_selection(selected, expected_revision=0)
    room = "unbound-desktop"
    row = index.WebspaceManifest(room, str(tmp_path / "desktop.yjs"), 0, kind="workspace", source_mode="workspace")
    monkeypatch.setattr(index, "get_workspace", lambda _: row)
    monkeypatch.setattr(index, "observe_workspace_manifest", lambda _: row)
    monkeypatch.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: False)
    admission = lambda *_, **__: {"admission": "admitted", "admission_kind": "installed_local_beta"}
    monkeypatch.setattr(lifecycle, "observe_runtime_admission", admission)
    monkeypatch.setattr(runtime_placement, "observe_runtime_admission", admission)
    for name in ("_projections", "_navigations", "_navigation_requests", "_selector_commits"):
        monkeypatch.setattr(convergence, name, OrderedDict())
    cache = WebspaceCacheState()
    monkeypatch.setattr(webspace_runtime, "_RUNTIME", replace(webspace_runtime._RUNTIME, cache=cache))
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(webspace_runtime, "_skill_sources_fingerprint_for_materialization", lambda *_, **__: "skills")
    monkeypatch.setattr(webspace_runtime, "_scenario_source_fingerprint_for_materialization", lambda *_, **__: "old-stable-source")
    monkeypatch.setattr(webspace_runtime, "describe_webspace_overlay_state", lambda *_: {"desktop": {}})
    monkeypatch.setattr(service_supervisor, "observe_application_service_execution", lambda _: ((), False))
    monkeypatch.setattr(ApplicationStore, "list_runtime_selections", lambda *_: pytest.fail("global selection scan"))
    monkeypatch.setattr(runtime_selection.NativeTrialRuntime, "resolve", lambda *_: pytest.fail("passive Trial warming"))

    # Materialization of the old local view still sees the installed Stable;
    # explicit Open joins the current exact Beta channel in the other room.
    old = webspace_runtime._scenario_switch_materialization_identity(webspace_id=room, scenario_id="editor", source_mode="workspace")
    assert old["application_release_digest"] == stable.release_digest
    observed = runtime_selection.addressed_scenario_release_observation(ctx, room, "editor")
    assert observed is not None
    intended = observed.authority
    assert intended == store.read_application_runtime_channel(app.application_id).selected_edition
    assert not hasattr(intended, "webspace_id")
    basis = webspace_runtime.prepare_scenario_switch_identity_basis(room, "workspace", workspace_row=row)
    assert basis is not None
    authority = {}
    # One shared initial/final cut. An exact candidate does not reopen a
    # global generation snapshot or repeat its selected owner lookup.
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection
    original_selected = runtime_selection.selected_application
    selected_reads = []
    def selected_once(*args, **kwargs):
        selected_reads.append(args[3])
        return original_selected(*args, **kwargs)
    with monkeypatch.context() as local:
        local.setattr(ApplicationNavigationProjection, "current_generation",
                      lambda *_: pytest.fail("candidate reopened the aggregate generation"))
        local.setattr(ApplicationNavigationProjection, "catalog_cut_current",
                      lambda *_: pytest.fail("candidate repeated the aggregate cut check"))
        local.setattr(ApplicationNavigationProjection, "materialization_cut",
                      lambda *_, **__: pytest.fail("candidate reopened the combined cut"))
        local.setattr(ApplicationNavigationProjection, "materialization_cut_current",
                      lambda *_, **__: pytest.fail("candidate repeated the combined cut check"))
        local.setattr(runtime_selection, "selected_application", selected_once)
        identity = webspace_runtime._scenario_switch_materialization_identity(
            webspace_id=room, scenario_id="editor", source_mode="workspace", basis=basis,
            require_addressed=True, authority_sink=authority,
        )
    assert identity["application_release_digest"] == stable.release_digest
    assert authority["open_authority"] == intended
    assert selected_reads == ["editor"]
    assert nav.component_cut_current(basis.registry_generation, epoch_id=basis.registry_cut.epoch_id, webspace_id=room)
    assert nav.materialization_cut_current(basis.registry_cut, space="workspace", webspace_id=room)
    request = "nav:old-stable"
    assert convergence.claim_navigation(room, request, target=convergence.NavigationTarget("editor"))
    convergence.publish(room, {"generation": "old", "scenario_id": "editor", "payload_hash": "old-hash", "complete": True,
        "navigation_id": request, "identity": old})
    original_read = ApplicationNavigationProjection._read
    cut_reads = []
    @contextmanager
    def counted(owner):
        cut_reads.append(True)
        with original_read(owner) as con:
            yield con
    with monkeypatch.context() as local:
        local.setattr(ApplicationNavigationProjection, "_read", counted)
        observation = observe_application_switches(room)
    # One preliminary basis, one bounded candidate cut, one final
    # observation recheck. No duplicate cut between basis and the batch.
    assert cut_reads == [True, True, True]
    assert observation["state"] == "ready"
    assert len(observation["entries"]) == 1
    entry = observation["entries"][0]
    assert (entry["release_digest"], entry["view_state"], entry["selectable"]) == (beta.release_digest, "cold", True)
    assert observation["runtime_authority_precondition"] == "application_runtime_authority.v1"
    intended = runtime_selection.addressed_scenario_release_observation(ctx, room, "editor", observe_admission=True)
    assert entry["runtime_authority_digest"] == intended.digest
    passive = runtime_selection.addressed_scenario_release_observation(
        ctx, room, "editor", observe_admission=True, open_destination=False,
    )
    assert passive.authority.release_digest == stable.release_digest
    assert passive.digest == old["runtime_authority_digest"]
    assert webspace_runtime._verify_expected_scenario_release(
        room, "editor", ApplicationReleaseExpectation(app.application_id, stable.release_digest),
        passive.digest, open_destination=False,
    )
    # A real owner change after preliminary capture must be refused by the
    # batch before any candidate hydration, not disclosed as old readiness.
    capture = webspace_runtime.prepare_scenario_switch_identity_basis
    with monkeypatch.context() as local:
        def change_after_capture(*args, **kwargs):
            candidate_basis = capture(*args, **kwargs)
            other = application("other_installed", "other_screen")
            store.save_application(other, expected_revision=0)
            other_release = release(other, "other_screen")
            store.put_release(other_release)
            store.save_installation(installation(other_release), expected_revision=0)
            assert not nav.materialization_cut_current(candidate_basis.registry_cut, space="workspace")
            return candidate_basis
        local.setattr(webspace_runtime, "prepare_scenario_switch_identity_basis", change_after_capture)
        local.setattr(webspace_runtime, "_scenario_switch_materialization_identity",
                      lambda **_: pytest.fail("changed candidate cut expanded stale identity"))
        changed = observe_application_switches(room)
        assert changed["state"] == "changing" and changed["entries"] == []
        assert changed["condition"] == "candidate_cut_unavailable"
    with pytest.raises(FileNotFoundError):
        store.get_runtime_selection(room, app.application_id)

    expectation = ApplicationReleaseExpectation(app.application_id, beta.release_digest)
    assert webspace_runtime._verify_expected_scenario_release(room, "editor", expectation)
    monkeypatch.setattr(runtime_placement, "get_workspace", lambda _: row)
    monkeypatch.setattr(runtime_placement, "is_workspace_deleted", lambda _: False)
    assert runtime_placement.attach_scenario_runtime(ctx, room, "editor", workspace=row, release_expectation=expectation)
    assert store.get_runtime_selection(room, app.application_id).release_digest == beta.release_digest


def test_builtin_home_does_not_skip_an_explicit_release_bound_open(monkeypatch):
    from adaos.domain.application import ApplicationReleaseChanged, ApplicationReleaseExpectation
    from adaos.services.applications import runtime_placement

    workspace = SimpleNamespace(is_dev=False, effective_home_scenario="web_desktop",
                                home_scenario_ref_overlay={"application_id": "core:desktop"})
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: Path("unused")))
    expected = ApplicationReleaseExpectation("web_desktop", "sha256:" + "a" * 64, "sha256:" + "b" * 64)
    monkeypatch.setattr(runtime_placement, "ApplicationStore", lambda _: SimpleNamespace())
    assert not runtime_placement.attach_scenario_runtime(
        ctx, "desktop", "web_desktop", workspace=workspace, home_navigation=True, release_expectation=expected,
    )
    with pytest.raises(ApplicationReleaseChanged):
        # A release-bound Open must reach the native authority check. The
        # test deliberately supplies no observation to qualify this request.
        runtime_placement.attach_scenario_runtime(
            ctx, "desktop", "web_desktop", workspace=workspace, release_expectation=expected,
        )


def test_post_attach_observation_survives_neighbor_intent_and_publication(tmp_path, monkeypatch):
    store, nav, ctx, _, value = fixture_state(tmp_path)
    store.save_runtime_selection(selection(value, room="first", trial=False), expected_revision=0)

    def observe():
        return runtime_selection.addressed_scenario_release_observation(
            ctx, "desktop", "editor", workspace_is_dev=False, observe_admission=True,
        )

    before = observe()
    attached = selection(value, room="desktop", trial=False)
    receipts = []
    store.save_runtime_selection(attached, expected_revision=0, join_existing=True,
                                 expected_edition_revision=before.channel.snapshot.edition_revision,
                                 placement_receipts=receipts)
    receipt, = receipts
    committed = []
    rechecks = []
    navigation_type = type(nav)
    current = navigation_type.component_cut_current
    finish = navigation_type.finish_selection

    def recheck(navigation, *args, **kwargs):
        if not rechecks:
            with monkeypatch.context() as paused:
                paused.setattr(navigation_type, "finish_selection",
                               lambda self, *facts, **options: committed.append((self, facts, options)))
                store.save_runtime_selection(selection(value, room="neighbor", trial=False), expected_revision=0)
        result = current(navigation, *args, **kwargs)
        rechecks.append(result)
        return result

    monkeypatch.setattr(navigation_type, "component_cut_current", recheck)
    post = observe()
    assert before.matches_attachment(post, receipt)
    assert rechecks == [True]
    owner, facts, options = committed[0]
    finish(owner, *facts, **options)
    generation, epoch = post.component_cut
    assert current(nav, generation, epoch_id=epoch, webspace_id="desktop")
    assert {item.webspace_id for item in store.read_application_runtime_channel(attached.application_id).placements} == {
        "first", "desktop", "neighbor",
    }
