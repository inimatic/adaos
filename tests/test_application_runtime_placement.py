import asyncio
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest

from adaos.domain.application import Application, RuntimeSelection
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications import runtime_placement
from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict, RuntimeChannelSnapshot
from adaos.services.applications.store import ApplicationStore
from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable
from adaos.services.agent_context import get_ctx


@pytest.fixture
def placement(tmp_path, monkeypatch):
    selected = RuntimeSelection(webspace_id="desktop", application_id="sample", source="local_trial",
        release_digest="sha256:" + "a" * 64, runtime_root_ref="trial:sample-beta", revision=4)
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    channel.select(replace(selected, revision=1), expected_revision=0)
    calls = []
    admission = {"admission": "admitted", "admission_kind": "installed_local_beta"}
    before_save = []

    class Store:
        def runtime_application_ids_for_entrypoint(self, ref, **_kwargs):
            return ("sample",) if ref == "scenario:editor" else ()

        def list_application_runtime_selections(self, application_id, **_kwargs):
            assert application_id == "sample"
            return channel.read()

        def read_application_runtime_channel(self, application_id, **_kwargs):
            assert application_id == "sample"
            return channel.read_snapshot()

        def release_has_runtime_entrypoint(self, application_id, digest, presentation_ref):
            return presentation_ref == "scenario:editor"

        def save_runtime_selection(self, value, **kwargs):
            calls.append((value, kwargs))
            for effect in before_save:
                effect(value)
            return channel.select(value, **kwargs)

        def get_runtime_selection(self, room, app):
            return next(item for item in channel.read() if item.webspace_id == room)

    monkeypatch.setattr(runtime_placement, "ApplicationStore", lambda _: Store())
    monkeypatch.setattr(runtime_placement, "get_workspace", lambda _: SimpleNamespace(is_dev=False))
    monkeypatch.setattr(runtime_placement, "observe_runtime_admission", lambda *_, **__: admission)
    return SimpleNamespace(ctx=get_ctx(), channel=channel, calls=calls, admission=admission, before_save=before_save)


@pytest.fixture
def editor_application():
    return Application(
        application_id="sample", legacy_project_id="sample", publisher_ref="subnet:publisher",
        slug="sample", display={"title": "Sample"}, visibility="private",
        entrypoints=({"entrypoint_id": "main", "presentation_ref": "scenario:editor"},),
        publisher={"publisher_ref": "subnet:publisher", "display_name": "Publisher",
                   "subnet_short_ref": "publisher", "release_key_ref": "key:publisher",
                   "release_key_fingerprint": "sha256:" + "a" * 64, "home_zone": "lo",
                   "trust_relation": "local"},
    )


def test_entrypoint_index_observes_definition_creation_and_change(tmp_path, editor_application):
    reader = ApplicationStore(tmp_path)
    writer = ApplicationStore(tmp_path)
    assert reader.application_ids_for_entrypoint("scenario:editor") == ()
    definition = editor_application
    ApplicationRegistryProjection(tmp_path).navigation.rebuild(writer)
    writer.save_application(definition, expected_revision=0)
    assert reader.application_ids_for_entrypoint("scenario:editor") == ("sample",)
    writer.save_application(replace(definition, revision=2, entrypoints=(
        {"entrypoint_id": "main", "presentation_ref": "scenario:overview"},
    )), expected_revision=1)
    assert reader.application_ids_for_entrypoint("scenario:editor") == ()
    assert reader.application_ids_for_entrypoint("scenario:overview") == ("sample",)


def test_navigation_entrypoint_index_ignores_unselected_definitions(tmp_path, editor_application, monkeypatch):
    from adaos.services.applications import store as store_module
    from test_application_registry_navigation import release, selection

    store = ApplicationStore(tmp_path)
    store.save_application(editor_application, expected_revision=0)
    value = store.put_release(release(editor_application))
    store.save_runtime_selection(selection(value), expected_revision=0)
    unused = replace(editor_application, application_id="unused", slug="unused",
                     legacy_project_id="unused")
    store.save_application(unused, expected_revision=0)
    ApplicationRegistryProjection(tmp_path).navigation.rebuild(store)
    original = store_module._read
    unused_path = store_module.application_definition_record_path(tmp_path, "unused")

    def read(path):
        assert path != unused_path, "An unselected definition is not a navigation input"
        return original(path)

    monkeypatch.setattr(store_module, "_read", read)
    assert store.runtime_application_ids_for_entrypoint("scenario:editor") == ("sample",)
    assert store.runtime_application_ids_for_entrypoint("scenario:other") == ()


def test_open_ignores_locked_channel_of_unrelated_application(tmp_path, editor_application, monkeypatch):
    from test_application_registry_navigation import release, selection

    store = ApplicationStore(tmp_path)
    store.save_application(editor_application, expected_revision=0)
    store.save_application(replace(
        editor_application, application_id="unrelated", slug="unrelated", legacy_project_id="unrelated",
        entrypoints=({"entrypoint_id": "main", "presentation_ref": "scenario:other"},),
    ), expected_revision=0)
    selected = selection(store.put_release(release(editor_application)))
    store.save_runtime_selection(selected, expected_revision=0)
    other_channel = ApplicationRuntimeChannel(tmp_path, "unrelated")
    other_channel.retire()
    ApplicationRegistryProjection(tmp_path).navigation.rebuild(store)
    monkeypatch.setattr(ApplicationStore, "release_has_runtime_entrypoint", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(runtime_placement, "observe_runtime_admission", lambda *_args, **_kwargs: {
        "admission": "admitted", "admission_kind": "installed_local_beta",
    })
    monkeypatch.setattr(runtime_placement, "get_workspace", lambda _: SimpleNamespace(is_dev=False))
    monkeypatch.setattr(runtime_placement, "is_workspace_deleted", lambda _: False)
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    with sqlite3.connect(other_channel.path) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        assert runtime_placement.attach_scenario_runtime(ctx, "second", "editor", workspace=SimpleNamespace(is_dev=False))
    assert store.get_runtime_selection("second", "sample").release_digest == selected.release_digest


def test_join_cannot_resurrect_a_tombstoned_workspace(placement, monkeypatch):
    monkeypatch.setattr(runtime_placement, "is_workspace_deleted", lambda _: True)
    with pytest.raises(TrialRuntimeUnavailable, match="Workspace no longer admits"):
        runtime_placement.attach_scenario_runtime(
            placement.ctx, "deleted", "editor", workspace=SimpleNamespace(is_dev=False),
        )
    assert placement.calls == []
    assert [item.webspace_id for item in placement.channel.read()] == ["desktop"]


def test_deleted_workspace_reconciliation_retains_edition_at_zero_placements(editor_application, monkeypatch):
    from pathlib import Path
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.workspaces import index
    from test_application_registry_navigation import release, selection

    ctx = get_ctx()
    store = ApplicationStore(Path(ctx.paths.state_dir()))
    store.save_application(editor_application, expected_revision=0)
    value = release(editor_application)
    store.put_release(value)
    keep = selection(value, room="retained")
    removed = selection(value, room="deleted")
    store.save_runtime_selection(keep, expected_revision=0)
    store.save_runtime_selection(removed, expected_revision=0)
    ApplicationRegistryProjection(store.state_dir).navigation.rebuild(store)
    index.ensure_workspace("retained")
    index.ensure_workspace("deleted")
    with pytest.raises(ValueError, match="not a committed deletion"):
        runtime_placement.reconcile_deleted_workspace_placements(ctx, "deleted", apply=True)
    index.delete_workspace("deleted")
    monkeypatch.setattr(ApplicationStore, "list_runtime_selections",
                        lambda *_: pytest.fail("scoped cleanup enumerated unrelated channels"))
    preview = runtime_placement.reconcile_deleted_workspace_placements(ctx, "deleted")
    assert preview["applied"] is False and preview["placements"][0]["status"] == "detachable"
    assert store.get_runtime_selection("deleted", editor_application.application_id) == removed
    result = runtime_placement.reconcile_deleted_workspace_placements(ctx, "deleted", apply=True)
    assert result["complete"] is True and result["placements"][0]["status"] == "detached"
    assert store.list_webspace_runtime_selections("deleted", require_addressed=True) == ()
    assert store.list_application_runtime_selections(editor_application.application_id, require_addressed=True) == (keep,)
    assert runtime_placement.reconcile_deleted_workspace_placements(ctx, "deleted", apply=True)["complete"]

    before = store.read_application_runtime_channel(editor_application.application_id)
    index.delete_workspace("retained")
    assert runtime_placement.reconcile_deleted_workspace_placements(ctx, "retained")["placements"][0]["status"] == "detachable"
    last = runtime_placement.reconcile_deleted_workspace_placements(ctx, "retained", apply=True)
    assert last["complete"] and last["placements"][0]["status"] == "detached"
    after = store.read_application_runtime_channel(editor_application.application_id, require_addressed=True)
    assert after.selected_edition == before.selected_edition and after.placements == ()
    assert after.placements_revision == before.placements_revision + 1
    with pytest.raises(FileNotFoundError):
        store.get_runtime_selection("retained", editor_application.application_id)
    navigation = ApplicationRegistryProjection(store.state_dir).navigation
    assert navigation.component_candidates("scenario:editor", include_placements=False).selected_editions == (after.selected_edition,)
    # Passive observation and rebuild preserve the logical owner; no old
    # deleted room may be resurrected by an explicit Open.
    assert navigation.rebuild(store)["selected_applications"] == 1
    assert store.read_application_runtime_channel(editor_application.application_id) == after
    assert not runtime_placement.attach_scenario_runtime(ctx, "retained", "editor")
    index.ensure_workspace("next")
    monkeypatch.setattr(runtime_placement, "observe_runtime_admission", lambda *_args, **_kw: {
        "admission": "admitted", "admission_kind": "installed_local_beta"})
    assert runtime_placement.attach_scenario_runtime(ctx, "next", "editor")
    joined = store.read_application_runtime_channel(editor_application.application_id)
    assert joined.selected_edition == after.selected_edition
    assert joined.placements_revision == after.placements_revision + 1
    assert [item.webspace_id for item in joined.placements] == ["next"]


@pytest.mark.asyncio
async def test_core_recovers_workspace_placement_after_delete_returns(editor_application, monkeypatch):
    from adaos.services.applications import lifecycle_runtime
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.scenario.webspace_runtime import WebspaceService
    from adaos.services.workspaces import index
    from test_application_registry_navigation import release, selection

    owner = get_ctx()
    store = ApplicationStore(owner.paths.state_dir())
    store.save_application(editor_application, expected_revision=0)
    version = release(editor_application)
    store.put_release(version)
    kept = selection(version, room="kept")
    retired = selection(version, room="retired")
    store.save_runtime_selection(kept, expected_revision=0)
    store.save_runtime_selection(retired, expected_revision=0)
    store._navigation_projection().rebuild(store)
    index.ensure_workspace("kept")
    index.ensure_workspace("retired")
    before = store.read_application_runtime_channel(editor_application.application_id)

    async def skip_listing(_self, _workspace_id):
        pass

    monkeypatch.setattr(WebspaceService, "_sync_listing", skip_listing)
    observed_rooms = []
    read_placements = ApplicationStore.list_webspace_runtime_selections

    def observe_placements(store, room, *, require_addressed=False):
        observed_rooms.append(room)
        assert require_addressed
        return read_placements(store, room, require_addressed=True)

    with monkeypatch.context() as interrupted:
        def unavailable(*_args, **_kwargs):
            raise NavigationProjectionUnavailable("workspace_selection_projection_pending")

        interrupted.setattr(ApplicationStore, "list_webspace_runtime_selections", unavailable)
        assert await WebspaceService(owner).delete("retired") is True

    assert index.is_workspace_deleted("retired")
    assert store.get_runtime_selection("retired", editor_application.application_id) == retired
    assert [room for _, room in index.pending_workspace_placement_cleanups(limit=4)] == ["retired"]
    monkeypatch.setattr(ApplicationStore, "list_webspace_runtime_selections", observe_placements)

    repaired = asyncio.Event()
    loop = asyncio.get_running_loop()
    reconcile = runtime_placement.reconcile_pending_workspace_placements

    def observe_repair(ctx):
        reconcile(ctx)
        loop.call_soon_threadsafe(repaired.set)

    monkeypatch.setattr(runtime_placement, "reconcile_pending_workspace_placements", observe_repair)
    worker = asyncio.create_task(lifecycle_runtime._reconcile(owner))
    try:
        await asyncio.wait_for(repaired.wait(), 8)
    finally:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker

    assert observed_rooms == ["retired", "retired"]
    assert index.pending_workspace_placement_cleanups(limit=4) == ()
    assert index.is_workspace_deleted("retired")
    after = store.read_application_runtime_channel(editor_application.application_id, require_addressed=True)
    assert after.selected_edition == before.selected_edition
    assert after.placements == (kept,)
    assert after.placements_revision == before.placements_revision + 1


def test_legacy_workspace_tombstones_join_and_leave_the_pending_cleanup_queue():
    from adaos.services.workspaces import index

    with get_ctx().sql.connect() as con:
        con.execute("CREATE TABLE y_workspace_tombstones(workspace_id TEXT PRIMARY KEY, deleted_at INTEGER NOT NULL)")
        con.executemany("INSERT INTO y_workspace_tombstones VALUES (?,?)", [("first", 1), ("second", 2)])
    first, second = index.pending_workspace_placement_cleanups(limit=2)
    assert [first[1], second[1]] == ["first", "second"]

    index.defer_workspace_placement_cleanup(first[0])
    deferred = index.pending_workspace_placement_cleanups(limit=2)
    assert deferred[0] == second and deferred[1][1] == "first" and deferred[1][0] > second[0]
    index.defer_workspace_placement_cleanup(first[0])
    assert index.pending_workspace_placement_cleanups(limit=2) == deferred

    with get_ctx().sql.connect() as con:
        con.execute("DELETE FROM y_workspace_tombstones WHERE workspace_id='second'")
        index._apply_workspace_schema(con)
    assert index.pending_workspace_placement_cleanups(limit=2) == deferred[1:]
    with index.workspace_lifecycle_lock("first"):
        index.complete_workspace_placement_cleanup("first")
    with get_ctx().sql.connect() as con:
        index._apply_workspace_schema(con)
    assert index.is_workspace_deleted("first")
    assert index.pending_workspace_placement_cleanups(limit=2) == ()


def test_redundant_detach_rejects_changed_exact_selection(placement):
    first = placement.channel.read()[0]
    second = replace(first, webspace_id="second", revision=1)
    placement.channel.select(second, expected_revision=0, join_existing=True)
    with pytest.raises(RuntimeChannelConflict, match="changed before detachment"):
        placement.channel.detach_placement(replace(second, revision=2),
            expected_channel=placement.channel.read_snapshot().review_payload())
    assert len(placement.channel.read()) == 2


def test_targeted_admission_preserves_ambiguity(placement, monkeypatch):
    store = runtime_placement.ApplicationStore(None)
    first = placement.channel.read()[0]
    store.runtime_application_ids_for_entrypoint = lambda ref: ("sample", "other")
    store.read_application_runtime_channel = lambda app: RuntimeChannelSnapshot.from_legacy(
        app, (replace(first, application_id=app),))
    monkeypatch.setattr(runtime_placement, "ApplicationStore", lambda _: store)
    with pytest.raises(RuntimeChannelConflict, match="Ambiguous Application owner"):
        runtime_placement.attach_scenario_runtime(placement.ctx, "second", "editor")
    assert placement.calls == []


@pytest.mark.parametrize("admission_kind", ["temporary_trial", "installed_local_beta"])
@pytest.mark.parametrize("admission", ["admitted", "expiring"])
def test_open_new_desktop_joins_exact_beta_and_keeps_existing_placements(placement, admission_kind, admission):
    placement.admission.update(admission_kind=admission_kind, admission=admission,
                               expires_at="2027-01-01T00:00:00Z")
    original_admission = dict(placement.admission)
    before = placement.channel.read()
    assert runtime_placement.attach_scenario_runtime(placement.ctx, "second", "editor")
    after = placement.channel.read()
    assert tuple(item for item in after if item.webspace_id != "second") == before
    target = next(item for item in after if item.webspace_id == "second")
    assert (target.source, target.release_digest, target.runtime_root_ref) == (
        before[0].source, before[0].release_digest, before[0].runtime_root_ref)
    assert target.revision == 1
    assert not runtime_placement.attach_scenario_runtime(placement.ctx, "second", "editor")
    assert len(placement.calls) == 1
    assert placement.admission == original_admission


def test_release_bound_open_does_not_join_a_changed_channel(placement):
    from adaos.domain.application import ApplicationReleaseChanged, ApplicationReleaseExpectation

    before = placement.channel.read()
    with pytest.raises(ApplicationReleaseChanged):
        runtime_placement.attach_scenario_runtime(placement.ctx, "second", "editor",
            release_expectation=ApplicationReleaseExpectation("sample", "sha256:" + "b" * 64))
    assert placement.channel.read() == before
    assert not placement.calls
    assert runtime_placement.attach_scenario_runtime(placement.ctx, "second", "editor",
        release_expectation=ApplicationReleaseExpectation("sample", before[0].release_digest))


@pytest.mark.parametrize("unavailable", ["expired", "recovery_required", "unavailable"])
def test_open_cannot_join_unavailable_trial(placement, unavailable):
    placement.admission.update(admission=unavailable, reason="NotAdmitted", admission_kind="temporary_trial")
    with pytest.raises(TrialRuntimeUnavailable):
        runtime_placement.attach_scenario_runtime(placement.ctx, "second", "editor")
    assert placement.calls == []


def test_open_dev_or_unrelated_scenario_does_not_attach_beta(placement, monkeypatch):
    assert not runtime_placement.attach_scenario_runtime(placement.ctx, "second", "other")
    monkeypatch.setattr(runtime_placement, "get_workspace", lambda _: SimpleNamespace(is_dev=True))
    assert not runtime_placement.attach_scenario_runtime(placement.ctx, "dev", "editor")
    assert placement.calls == []


@pytest.mark.parametrize("change", ["cutover", "retirement"])
def test_concurrent_channel_change_cannot_be_reversed_by_opening_desktop(placement, change):
    def change_channel(_):
        if change == "retirement":
            placement.channel.retire()
        else:
            current = placement.channel.read()[0]
            placement.channel.select(replace(current, revision=current.revision + 1,
                release_digest="sha256:" + "b" * 64, runtime_root_ref="trial:other-beta"),
                expected_revision=current.revision)
    placement.before_save.append(change_channel)
    with pytest.raises(RuntimeChannelConflict):
        runtime_placement.attach_scenario_runtime(placement.ctx, "second", "editor")
    assert all(item.webspace_id != "second" for item in placement.channel.read())


def test_concurrent_same_channel_open_is_idempotent(placement):
    placement.before_save.append(lambda value: placement.channel.select(value, expected_revision=0))
    assert runtime_placement.attach_scenario_runtime(placement.ctx, "second", "editor")
    assert len(placement.channel.read()) == 2


def test_open_joins_a_selected_beta_without_manufacturing_an_anchor(placement):
    current = placement.channel.read_snapshot()
    assert placement.channel.detach_placement(current.placements[0], expected_channel=current.review_payload()) == "detached"
    unplaced = placement.channel.read_snapshot()
    assert placement.channel.read_snapshot() == unplaced
    assert runtime_placement.attach_scenario_runtime(placement.ctx, "second", "editor")
    attached = placement.channel.read_snapshot()
    assert attached.selected_edition == unplaced.selected_edition
    assert attached.placements_revision == unplaced.placements_revision + 1
    assert tuple(item.webspace_id for item in attached.placements) == ("second",)
    assert placement.calls[0][1]["expected_edition_revision"] == unplaced.edition_revision


def test_same_identity_edition_aba_cannot_attach_stale_open(placement):
    original = placement.channel.read()[0]
    def cutover_and_return(_):
        intermediate = replace(original, release_digest="sha256:" + "b" * 64,
                               runtime_root_ref="trial:other", revision=original.revision + 1)
        placement.channel.select(intermediate, expected_revision=original.revision)
        placement.channel.select(replace(original, revision=original.revision + 2),
                                 expected_revision=intermediate.revision)
    placement.before_save.append(cutover_and_return)
    with pytest.raises(RuntimeChannelConflict, match="edition changed"):
        runtime_placement.attach_scenario_runtime(placement.ctx, "second", "editor")
    assert placement.channel.read_snapshot().placement("second") is None


def test_explicit_selected_stable_joins_same_edition(placement):
    current = placement.channel.read()[0]
    placement.channel.select(replace(current, source="stable_installation", runtime_root_ref="workspace", revision=2),
        expected_revision=1)
    before = placement.channel.read_snapshot()
    placement.admission.update(admission="admitted", admission_kind="stable")
    assert runtime_placement.attach_scenario_runtime(placement.ctx, "second", "editor")
    joined = placement.channel.read_snapshot()
    assert joined.selected_edition == before.selected_edition
    assert joined.placement("second").runtime_root_ref == "workspace"
    assert joined.placements_revision == before.placements_revision + 1


def test_explicit_selected_stable_without_exact_installation_cannot_attach(placement):
    current = placement.channel.read()[0]
    placement.channel.select(replace(current, source="stable_installation", runtime_root_ref="workspace", revision=2),
        expected_revision=1)
    cut = placement.channel.read_snapshot()
    assert placement.channel.detach_placement(cut.placements[0], expected_channel=cut.review_payload()) == "detached"
    placement.admission.update(admission="unavailable", reason="SelectedInstallationChanged")
    with pytest.raises(TrialRuntimeUnavailable, match="SelectedInstallationChanged"):
        runtime_placement.attach_scenario_runtime(placement.ctx, "second", "editor")
    assert placement.calls == []


def test_explicit_core_home_is_not_claimed_by_an_unrelated_temporary_trial(placement, monkeypatch):
    placement.admission["admission_kind"] = "temporary_trial"
    store = runtime_placement.ApplicationStore(None)
    store.release_has_runtime_entrypoint = lambda *_, **__: True
    store.runtime_application_ids_for_entrypoint = lambda ref: ("sample",)
    monkeypatch.setattr(runtime_placement, "ApplicationStore", lambda _: store)
    before = placement.channel.read()
    monkeypatch.setattr(runtime_placement, "get_workspace", lambda _: SimpleNamespace(
        is_dev=False, effective_home_scenario="web_desktop",
        home_scenario_ref_overlay={"application_id":"core:desktop","scenario_id":"web_desktop"}))
    store.runtime_application_ids_for_entrypoint = lambda ref: pytest.fail("Core Home must not look up unrelated placements")
    assert not runtime_placement.attach_scenario_runtime(placement.ctx, "second", "web_desktop")
    assert placement.channel.read() == before
    assert placement.calls == []


@pytest.mark.parametrize("home_ref", [{}, {"scenario_id": "web_desktop", "application_id": "sample"}])
def test_go_home_distinguishes_a_legacy_desktop_from_an_explicit_application(placement, monkeypatch, home_ref):
    placement.admission["admission_kind"] = "temporary_trial"
    store = runtime_placement.ApplicationStore(None)
    store.release_has_runtime_entrypoint = lambda *_, **__: True
    store.runtime_application_ids_for_entrypoint = lambda ref: ("sample",)
    monkeypatch.setattr(runtime_placement, "ApplicationStore", lambda _: store)
    monkeypatch.setattr(runtime_placement, "get_workspace", lambda _: SimpleNamespace(
        is_dev=False, effective_home_scenario="web_desktop", home_scenario_ref_overlay=home_ref))
    before = placement.channel.read()

    if home_ref:
        assert runtime_placement.attach_scenario_runtime(placement.ctx, "second", "web_desktop", home_navigation=True)
        assert len(placement.calls) == 1
        assert next(item for item in placement.channel.read() if item.webspace_id == "second").release_digest == before[0].release_digest
    else:
        assert not runtime_placement.attach_scenario_runtime(placement.ctx, "second", "web_desktop", home_navigation=True)
        assert placement.channel.read() == before
        assert placement.calls == []


@pytest.mark.parametrize("versioned", [False, True])
def test_legacy_management_home_preserves_builtin_until_explicit_versioned_launch(placement, monkeypatch, versioned):
    selection = replace(placement.channel.read()[0], application_id="web_desktop")
    home = {"scenario_id": "web_desktop", "application_id": "web_desktop", "title": "Management"}
    if versioned:
        home["release_digest"] = selection.release_digest
    calls = []
    store = SimpleNamespace(runtime_application_ids_for_entrypoint=lambda ref: ("web_desktop",),
        list_application_runtime_selections=lambda app: (selection,),
        read_application_runtime_channel=lambda app: RuntimeChannelSnapshot.from_legacy(app, (selection,)),
        release_has_runtime_entrypoint=lambda *_, **__: True,
        save_runtime_selection=lambda value, **kwargs: calls.append((value, kwargs)))
    monkeypatch.setattr(runtime_placement, "ApplicationStore", lambda _: store)
    monkeypatch.setattr(runtime_placement, "get_workspace", lambda _: SimpleNamespace(
        is_dev=False, effective_home_scenario="web_desktop", home_scenario_ref_overlay=home))
    placement.admission["admission_kind"] = "temporary_trial"
    if versioned:
        assert runtime_placement.attach_scenario_runtime(placement.ctx, "second", "web_desktop", home_navigation=True)
        assert len(calls) == 1 and calls[0][0].release_digest == selection.release_digest
    else:
        assert not runtime_placement.attach_scenario_runtime(placement.ctx, "second", "web_desktop", home_navigation=True)
        assert calls == []
        # Explicit Application navigation is distinct from the legacy Home.
        assert runtime_placement.attach_scenario_runtime(placement.ctx, "second", "web_desktop")
        assert len(calls) == 1 and calls[0][0].runtime_root_ref == selection.runtime_root_ref


def test_core_home_reference_does_not_block_an_explicit_beta_launch(placement, monkeypatch):
    placement.admission["admission_kind"] = "temporary_trial"
    monkeypatch.setattr(runtime_placement, "get_workspace", lambda _: SimpleNamespace(
        is_dev=False, effective_home_scenario="web_desktop",
        home_scenario_ref_overlay={"application_id":"core:desktop","scenario_id":"web_desktop"}))
    assert runtime_placement.attach_scenario_runtime(placement.ctx, "second", "editor")
    assert len(placement.calls) == 1
