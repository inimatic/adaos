from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from adaos.domain.application import RuntimeSelection
from adaos.services.applications import materialization
from adaos.services.applications.runtime_channel import RuntimeChannelSnapshot
from adaos.services.artifact_pipeline.storage import atomic_write_json


def _channel_catalog(selections):
    grouped = {}
    for selection in selections:
        grouped.setdefault(selection.application_id, []).append(selection)
    return tuple(RuntimeChannelSnapshot.from_legacy(app, values) for app, values in grouped.items()), ()


def test_unplaced_materialization_identity_observes_edition_without_changing_placed_legacy_keys():
    from adaos.domain.artifact_release import canonical_payload_digest
    item = RuntimeSelection(application_id="sample", webspace_id="desktop", source="local_trial",
                            runtime_root_ref="trial:sample", release_digest="sha256:" + "a"*64, revision=1)
    snapshot = RuntimeChannelSnapshot.from_legacy("sample", (item,))
    legacy = canonical_payload_digest({"application_id": "sample", "selections": [item.to_dict()],
                                       "webspace_ids": ["desktop"]})
    assert materialization._materialization_identity("sample", (item,), ["desktop"], [],
        selected_edition=snapshot.selected_edition) == legacy
    unplaced = snapshot.with_edition(snapshot.selected_edition, ())
    first = materialization._materialization_identity("sample", (), ["desktop"], [],
        selected_edition=unplaced.selected_edition)
    retired = unplaced.with_edition(None, ())
    restored = retired.with_edition(unplaced.selected_edition, ())
    assert materialization._materialization_identity("sample", (), ["desktop"], [],
        selected_edition=retired.selected_edition) != first
    assert materialization._materialization_identity("sample", (), ["desktop"], [],
        selected_edition=restored.selected_edition) != first


def test_stable_startup_uses_durable_queue_without_reopening_completed_or_addressed_receipts(tmp_path, monkeypatch):
    from adaos.services.workspaces import index
    from adaos.services.scenario import webspace_runtime

    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    def selection(application_id, room, *, source="stable_installation", revision=1):
        return RuntimeSelection(application_id=application_id, webspace_id=room, source=source,
            runtime_root_ref="workspace" if source == "stable_installation" else "trial:fixture",
            release_digest="sha256:" + "a" * 64, revision=revision)

    selections = [
        selection("management", "desktop"),
        selection("notes", "office"),
        selection("retired", "deleted"),
        selection("preview", "trial-preview", source="local_trial"),
    ]
    store = SimpleNamespace(list_runtime_selections=lambda: tuple(selections),
                            list_application_runtime_selections=lambda app: tuple(
                                item for item in selections if item.application_id == app),
                            read_application_runtime_channel=lambda app: RuntimeChannelSnapshot.from_legacy(
                                app, tuple(item for item in selections if item.application_id == app)),
                            runtime_channel_catalog_snapshot=lambda **_: _channel_catalog(selections))
    monkeypatch.setattr(materialization, "ApplicationStore", lambda _: store)
    monkeypatch.setattr(index, "deleted_workspace_ids", lambda: {"deleted"})
    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("eager rebuild")))
    materialization.request_materialization(owner, "management", webspace_ids=("desktop",))
    addressed = materialization.request_path(tmp_path, "management")
    original = json.loads(addressed.read_text())
    result = materialization.recover_materialization_requests(owner)
    assert result["status"] == "queued"
    assert {item["application_id"] for item in result["requests"]} == {"management", "notes"}
    assert json.loads(addressed.read_text()) == original
    atomic_write_json(addressed, {**original, "status": "completed"})
    assert materialization.recover_materialization_requests(owner, application_ids={"management"})["status"] == "receipts_current"
    assert json.loads(addressed.read_text())["status"] == "completed"
    selections[0] = selection("management", "desktop", revision=2)
    assert materialization.recover_materialization_requests(owner, application_ids={"management"})["status"] == "queued"
    recovered = json.loads(addressed.read_text())
    assert recovered["priority_webspace_ids"] == ["desktop"]
    assert recovered["priority_requested_at"] == original["priority_requested_at"]
    assert recovered["request_digest"] != original["request_digest"]


def test_serving_startup_recovers_only_addressed_stable_placements(tmp_path, monkeypatch):
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.workspaces import index
    from test_application_registry_navigation import application, release, selection

    store = ApplicationStore(tmp_path)
    projection = ApplicationRegistryProjection(tmp_path)
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path), application_registry_profile_required=True)
    for app_id, room, trial in (("eligible", "desktop", False), ("retired", "deleted", False),
                                ("trial", "preview", True)):
        value = store.save_application(application(app_id, room), expected_revision=0)
        exact = store.put_release(release(value, room))
        store.save_runtime_selection(selection(exact, room=room, trial=trial), expected_revision=0)
    monkeypatch.setattr(index, "deleted_workspace_ids", lambda: {"deleted"})

    def forbid_inventory(*args, **kwargs):
        pytest.fail("serving startup opened the full native channel inventory")

    with monkeypatch.context() as preparing:
        preparing.setattr(ApplicationStore, "runtime_channel_catalog_snapshot", forbid_inventory)
        assert materialization.recover_materialization_requests(owner)["status"] == "deferred"
    projection.navigation.rebuild(store)
    monkeypatch.setattr(ApplicationStore, "runtime_channel_catalog_snapshot", forbid_inventory)
    reads = []
    read = ApplicationStore.read_application_runtime_channel

    def observe_read(self, application_id, **kwargs):
        reads.append(application_id)
        return read(self, application_id, **kwargs)

    monkeypatch.setattr(ApplicationStore, "read_application_runtime_channel", observe_read)
    result = materialization.recover_materialization_requests(owner)
    assert result["status"] == "queued"
    assert reads == ["eligible"]
    assert [row["application_id"] for row in result["requests"]] == ["eligible"]
    path = materialization.request_path(tmp_path, "eligible")
    queued = json.loads(path.read_text(encoding="utf-8"))
    atomic_write_json(path, {**queued, "status": "completed"})
    assert materialization.recover_materialization_requests(owner)["status"] == "receipts_current"
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "completed"
    def observe_interrupted_change(self, application_id, **kwargs):
        current = observe_read(self, application_id, **kwargs)
        projection.navigation.begin_selection(current, projection.navigation.prepare_selection_interface(current))
        return current

    monkeypatch.setattr(ApplicationStore, "read_application_runtime_channel", observe_interrupted_change)
    reads.clear()
    result = materialization.recover_materialization_requests(owner)
    assert result["reason"] == "registry_materialization_scope_changed" and result["requests"] == []
    assert reads == ["eligible"]
    reads.clear()
    assert materialization.recover_materialization_requests(owner)["status"] == "deferred"
    assert reads == []
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "completed"


def test_deleted_room_during_durable_rebuild_settles_without_retry(tmp_path, monkeypatch):
    from adaos.services import component_updates
    from adaos.services.workspaces.index import WorkspaceDeletedError
    from adaos.services.scenario import webspace_runtime

    owner, _ = setup_requests(tmp_path, monkeypatch, total=1)
    calls = []
    monkeypatch.setattr(component_updates.ComponentUpdateService, "reconcile_local_trials", lambda *_, **__: None)

    async def rebuild(room, **_kwargs):
        calls.append(room)
        if room == "isolated-0":
            raise WorkspaceDeletedError("workspace_deleted:isolated-0")
        return {"ok": True, "accepted": True}

    materialization.request_materialization(owner, "app0", webspace_ids=("target",))
    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", rebuild)
    assert asyncio.run(materialization.reconcile_materializations(owner))[0]["status"] == "completed"
    record = json.loads(materialization.request_path(tmp_path, "app0").read_text())
    assert any(item.get("reason") == "workspace_deleted" and item["ok"] for item in record["observations"])
    assert asyncio.run(materialization.reconcile_materializations(owner)) == []
    assert calls == ["target", "isolated-0"]


def test_live_projection_readiness_requires_exact_post_commit_core_ack(monkeypatch):
    from adaos.services.yjs import projection_convergence
    observed = {'state': 'applied', 'published_at': 1793117290,
        'identity': {'application_id': 'chat', 'application_release_digest': 'sha256:exact'}}
    monkeypatch.setattr(projection_convergence, 'snapshot', lambda _room: observed)
    query = lambda: materialization.live_projection_ready('chat', 'sha256:exact', 'room', since='2026-10-27T16:02:13Z')
    assert query()
    observed['identity']['application_release_digest'] = 'sha256:old'
    assert not query()
    observed['identity']['application_release_digest'] = 'sha256:exact'
    observed['state'] = 'awaiting_client'
    assert not query()
    observed['state'] = 'applied'
    observed['published_at'] = 1
    assert not query()


def setup_requests(tmp_path, monkeypatch, *, completed=False, total=2):
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    selections = [RuntimeSelection(webspace_id=f"isolated-{index}", application_id=f"app{index}",
        source="stable_installation", release_digest="sha256:" + "a" * 64,
        runtime_root_ref="workspace", revision=1) for index in range(total)]
    calls = []

    class Store:
        def __init__(self, _state):
            pass

        def list_runtime_selections(self):
            calls.append(threading.get_ident())
            time.sleep(0.1)
            return selections

        def list_application_runtime_selections(self, application_id):
            return tuple(item for item in selections if item.application_id == application_id)

        def read_application_runtime_channel(self, application_id, **_kwargs):
            return RuntimeChannelSnapshot.from_legacy(application_id,
                                                       self.list_application_runtime_selections(application_id))

        def runtime_channel_catalog_snapshot(self, **_kwargs):
            return _channel_catalog(self.list_runtime_selections())

    monkeypatch.setattr(materialization, "ApplicationStore", Store)
    for selection in selections:
        materialization.request_materialization(owner, selection.application_id)
        if completed:
            path = materialization.request_path(tmp_path, selection.application_id)
            request = json.loads(path.read_text())
            atomic_write_json(path, {**request, "status": "completed"})
    calls.clear()
    return owner, calls


@pytest.mark.asyncio
async def test_committed_materialization_wakes_only_its_addressed_application(tmp_path, monkeypatch):
    from adaos.services import component_updates
    from adaos.services.scenario import webspace_runtime

    owner, catalog_reads = setup_requests(tmp_path, monkeypatch, total=3)
    watcher = materialization.MaterializationWakeup(tmp_path)
    watcher.register()
    try:
        for _ in range(2):
            receipt = await asyncio.to_thread(
                materialization.request_materialization, owner, "retired-app", webspace_ids=("affected",),
            )
            assert receipt["pending"]
        pending = await watcher.wait(0.5)
        assert pending == {"retired-app"}
        request = materialization.request_path(tmp_path, "retired-app")
        assert json.loads(request.read_text())["status"] == "pending"
        assert await watcher.wait(0.01) is None
    finally:
        watcher.close()

    rebuilt = []

    async def rebuild(room, **_kwargs):
        rebuilt.append(room)
        return {"ok": True}

    monkeypatch.setattr(component_updates.ComponentUpdateService, "reconcile_local_trials", lambda *_, **__: 0)
    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", rebuild)
    neighbor = materialization.request_path(tmp_path, "app0")
    before = neighbor.read_bytes()
    dispatch = materialization.MaterializationDispatch(priority_streak=3)
    assert await materialization.reconcile_materializations(owner, application_ids=pending, dispatch=dispatch) == []
    assert json.loads(request.read_text())["status"] == "pending"
    dispatch.priority_streak = 0
    result = await materialization.reconcile_materializations(owner, application_ids=pending, dispatch=dispatch)
    assert result == [{"application_id": "retired-app", "status": "completed"}]
    assert rebuilt == ["affected"] and catalog_reads == []
    assert neighbor.read_bytes() == before
    assert json.loads(request.read_text())["observations"] == [{"webspace_id": "affected", "ok": True}]
    assert dispatch.priority_streak == 1


@pytest.mark.asyncio
async def test_core_lifecycle_reconciles_addressed_request_before_next_watchdog(tmp_path, monkeypatch):
    from adaos.services import component_updates
    from adaos.services.applications import finalization_runtime, lifecycle_runtime, promotion_reconciliation
    from adaos.services.distributed_runtime import relation_observation
    from adaos.services.project_deployment import activation_observation, catalog_observation, operation_observation
    from adaos.services.scenario import webspace_runtime

    owner, catalog_reads = setup_requests(tmp_path, monkeypatch, total=1, completed=True)
    for module, name in (
        (lifecycle_runtime, "reconcile_navigation_projection"),
        (activation_observation, "reconcile_activation_observation"),
        (catalog_observation, "reconcile_deployment_catalog_observation"),
        (operation_observation, "reconcile_operation_observation"),
        (relation_observation, "reconcile_distributed_observations"),
        (promotion_reconciliation, "reconcile_completed_workspace_promotions"),
        (finalization_runtime, "reconcile_finalizations"),
    ):
        monkeypatch.setattr(module, name, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(lifecycle_runtime, "recover_materialization_requests", lambda _: {"status": "not_required"})

    started, completed = asyncio.Event(), asyncio.Event()
    rebuilt = []

    async def observe_reconcile(*args, **kwargs):
        result = await materialization.reconcile_materializations(*args, **kwargs)
        if kwargs.get("application_ids") == {"retired-app"} and result:
            completed.set()
        if kwargs.get("application_ids") is None:
            started.set()
        return result

    async def rebuild(room, **_kwargs):
        rebuilt.append(room)
        return {"ok": True}

    monkeypatch.setattr(lifecycle_runtime, "reconcile_materializations", observe_reconcile)
    monkeypatch.setattr(component_updates.ComponentUpdateService, "reconcile_local_trials", lambda *_, **__: 0)
    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", rebuild)
    worker = asyncio.create_task(lifecycle_runtime._reconcile(owner))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        receipt = await asyncio.to_thread(
            materialization.request_materialization, owner, "retired-app", webspace_ids=("former-placement",),
        )
        assert receipt["pending"]
        await asyncio.wait_for(completed.wait(), timeout=5)
        request = materialization.request_path(tmp_path, "retired-app")
        assert json.loads(request.read_text())["status"] == "completed"
        assert rebuilt == ["former-placement"] and len(catalog_reads) == 1
    finally:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker


def test_rejected_navigation_allows_addressed_refresh_of_the_previous_view(tmp_path, monkeypatch):
    from collections import OrderedDict
    from adaos.services import component_updates
    from adaos.services.scenario import webspace_runtime
    from adaos.services.yjs import projection_convergence as convergence

    for name in ('_projections', '_navigations', '_navigation_requests', '_browser_navigation_sequences'):
        monkeypatch.setattr(convergence, name, OrderedDict())
    owner, _ = setup_requests(tmp_path, monkeypatch, total=1)
    room = 'isolated-0'
    convergence.publish(room, {'generation': 'g1', 'scenario_id': 'applications',
        'payload_hash': 'hash', 'complete': True, 'navigation_id': 'nav:old'})
    convergence.claim_navigation(room, 'nav:missing')
    assert convergence.reject_navigation_before_materialization(
        room, 'nav:missing', previous_scenario='applications')
    monkeypatch.setattr(component_updates.ComponentUpdateService, 'reconcile_local_trials',
                        lambda *_args, **_kwargs: None)
    calls = []

    async def rebuild(room, **kwargs):
        calls.append((room, kwargs['scenario_id'], kwargs['request_id'], kwargs['refresh_basis']))
        return {'ok': True, 'accepted': True}

    monkeypatch.setattr(webspace_runtime, 'rebuild_webspace_from_sources', rebuild)
    assert asyncio.run(materialization.reconcile_materializations(owner))[0]['status'] == 'completed'
    assert len(calls) == 1
    assert calls[0][:2] == (room, 'applications')
    assert calls[0][2].startswith("refresh:")
    assert calls[0][3]["navigation_fence"] == "nav:missing"


@pytest.mark.parametrize("case", ["matching", "another_active_app", "changed", "unapplied", "older", "new_notice", "superseded"])
def test_lifecycle_reconciliation_reuses_only_an_exact_applied_projection(tmp_path, monkeypatch, case):
    from collections import OrderedDict
    from adaos.services import component_updates
    from adaos.services.scenario import webspace_runtime
    from adaos.services.yjs import projection_convergence as convergence

    for name in ("_projections", "_navigations", "_navigation_requests", "_selector_commits"):
        monkeypatch.setattr(convergence, name, OrderedDict())
    owner, _ = setup_requests(tmp_path, monkeypatch, total=1)
    room, scenario = "isolated-0", "example"
    active_application = "other-app" if case == "another_active_app" else "app0"

    def identity(dependencies):
        return webspace_runtime.canonical_materialization_identity(
            webspace_id=room, scenario_id=scenario, source_fingerprint="example-source",
            policy_fingerprint="policy", dependencies_fingerprint=dependencies,
            application_id=active_application, application_release_digest="sha256:" + "a" * 64,
            runtime_authority_digest="sha256:" + "b" * 64,
        )

    contract = {"generation": "exact-open", "scenario_id": scenario, "payload_hash": "payload",
        "complete": True, "navigation_id": "nav:ordinary-open", "identity": identity("inputs")}
    convergence.publish(room, contract, launch_surfaces=[], require_launch_surfaces=True)
    if case != "unapplied":
        assert convergence.acknowledge(room, "client", contract)["ok"]
    if case == "older":
        convergence._projections[room]["published_at"] = 1.0
    monkeypatch.setattr(component_updates.ComponentUpdateService, "reconcile_local_trials",
                        lambda *a, **k: int(case == "new_notice"))
    monkeypatch.setattr(webspace_runtime, "_resolve_projection_refresh_space", lambda _: "workspace")

    def observe(**kwargs):
        assert kwargs["require_addressed"] is True
        if case == "superseded":
            assert convergence.claim_navigation(room, "nav:new-intent")
        return identity("changed-dependency" if case == "changed" else "inputs")

    monkeypatch.setattr(webspace_runtime, "_scenario_switch_materialization_identity", observe)
    rebuilds = []

    async def rebuild(target, **kwargs):
        rebuilds.append(target)
        current = convergence.runtime_refresh_basis(target) == kwargs["refresh_basis"]
        return {"ok": current, "accepted": current, "error": None if current else "refresh_basis_changed"}

    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", rebuild)
    status = asyncio.run(materialization.reconcile_materializations(owner))[0]["status"]
    assert status == ("pending" if case == "superseded" else "completed")
    record = json.loads(materialization.request_path(tmp_path, "app0").read_text())
    reusable = case in {"matching", "another_active_app"}
    assert rebuilds == ([] if reusable else [room])
    assert record["observations"][0].get("retained_generation") == ("exact-open" if reusable else None)
    assert convergence.snapshot(room)["generation"] == "exact-open"


def test_placement_only_changes_preserve_other_rooms_exact_materialization_receipts(tmp_path, monkeypatch):
    from adaos.services import component_updates
    from adaos.services.scenario import webspace_runtime
    from dataclasses import replace

    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    first = RuntimeSelection(webspace_id="left", application_id="sample", source="stable_installation",
        release_digest="sha256:" + "a" * 64, runtime_root_ref="workspace", revision=1)
    second = replace(first, webspace_id="right")
    current = [RuntimeChannelSnapshot.from_legacy("sample", (first, second))]
    store = SimpleNamespace(
        read_application_runtime_channel=lambda _: current[0],
        runtime_channel_catalog_snapshot=lambda **_: (tuple(current), ()),
    )
    monkeypatch.setattr(materialization, "ApplicationStore", lambda _: store)
    monkeypatch.setattr(component_updates.ComponentUpdateService, "reconcile_local_trials", lambda *_, **__: None)
    calls = []
    async def rebuild(room, **kwargs):
        calls.append(room)
        return {"ok": True, "accepted": True}
    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", rebuild)

    materialization.request_materialization(owner, "sample")
    assert asyncio.run(materialization.reconcile_materializations(owner))[0]["status"] == "completed"
    assert set(calls) == {"left", "right"}
    path = materialization.request_path(tmp_path, "sample")
    receipt = json.loads(path.read_text())
    # Migration can qualify an unchanged historical request without reopening.
    legacy = dict(receipt)
    legacy.pop("room_witnesses")
    atomic_write_json(path, legacy)
    assert asyncio.run(materialization.reconcile_materializations(owner)) == []
    assert json.loads(path.read_text())["room_witnesses"] == receipt["room_witnesses"]

    calls.clear()
    third = replace(first, webspace_id="third")
    current[0] = current[0].with_edition(current[0].selected_edition, (first, second, third))
    assert asyncio.run(materialization.reconcile_materializations(owner))[0]["status"] == "completed"
    assert calls == ["third"]
    assert json.loads(path.read_text())["room_witnesses"]["left"] == receipt["room_witnesses"]["left"]

    calls.clear()
    current[0] = current[0].with_edition(current[0].selected_edition, (first, second))
    assert asyncio.run(materialization.reconcile_materializations(owner))[0]["status"] == "completed"
    assert calls == ["third"]  # only the removed placement needs settlement

    calls.clear()
    new_first = replace(first, release_digest="sha256:"+"b"*64, revision=2)
    new_second = replace(new_first, webspace_id="right")
    current[0] = current[0].with_edition(new_first, (new_first, new_second))
    assert asyncio.run(materialization.reconcile_materializations(owner))[0]["status"] == "completed"
    assert set(calls) == {"left", "right", "third"}  # a new logical edition changes every retained witness


def test_refresh_that_loses_observed_navigation_during_trial_reconciliation_defers(tmp_path, monkeypatch):
    from collections import OrderedDict
    from adaos.services import component_updates
    from adaos.services.scenario import webspace_runtime
    from adaos.services.yjs import projection_convergence as convergence

    for name in ("_projections", "_navigations", "_navigation_requests", "_browser_navigation_sequences"):
        monkeypatch.setattr(convergence, name, OrderedDict())
    owner, _ = setup_requests(tmp_path, monkeypatch, total=1)
    room = "isolated-0"
    convergence.publish(room, {"generation": "old", "scenario_id": "applications",
        "payload_hash": "hash", "complete": True, "navigation_id": "nav:historical"})
    def changed(*_, **__):
        assert convergence.claim_navigation(room, "nav:new")
    monkeypatch.setattr(component_updates.ComponentUpdateService, "reconcile_local_trials", changed)
    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources",
                        lambda *_, **__: (_ for _ in ()).throw(AssertionError("stale refresh executed")))
    assert asyncio.run(materialization.reconcile_materializations(owner))[0]["status"] == "pending"
    receipt = json.loads(materialization.request_path(tmp_path, "app0").read_text())
    assert receipt["observations"][0]["reason"] == "refresh_basis_changed"


def test_completed_requests_use_one_off_loop_catalog_snapshot(tmp_path, monkeypatch):
    owner_thread = threading.get_ident()
    owner, calls = setup_requests(tmp_path, monkeypatch, completed=True)
    for path in (tmp_path / "applications/materialization_requests").glob("*.json"):
        legacy = json.loads(path.read_text())
        legacy.pop("priority_webspace_ids", None)
        atomic_write_json(path, legacy)

    async def exercise():
        task = asyncio.create_task(materialization.reconcile_materializations(owner))
        beats = 0
        while not task.done():
            await asyncio.sleep(0.01)
            beats += 1
        assert await task == []
        assert beats >= 5

    asyncio.run(exercise())
    assert len(calls) == 1 and calls[0] != owner_thread


def test_ambient_reconciliation_observes_completed_request_after_an_addressed_channel_change(tmp_path):
    from dataclasses import replace
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel

    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    native = ApplicationRuntimeChannel(tmp_path, "sample")
    initial = RuntimeSelection(application_id="sample", webspace_id="desktop", source="stable_installation",
                               release_digest="sha256:" + "a" * 64, runtime_root_ref="workspace", revision=1)
    native.select(initial, expected_revision=0)
    materialization.request_materialization(owner, "sample")
    path = materialization.request_path(tmp_path, "sample")
    original = json.loads(path.read_text(encoding="utf-8"))
    atomic_write_json(path, {**original, "status": "completed"})
    unrelated = ApplicationRuntimeChannel(tmp_path, "unrelated")
    unrelated.path.write_bytes(b"not a channel database")

    assert materialization._prepare_materialization_work(tmp_path, 8, 4, datetime.now(timezone.utc)) == []

    native.select(replace(initial, webspace_id="mobile"), expected_revision=0, join_existing=True)
    due = materialization._prepare_materialization_work(tmp_path, 8, 4, datetime.now(timezone.utc))
    assert {room for _, room, _, _ in due} == {"desktop", "mobile"}
    recovered = json.loads(path.read_text(encoding="utf-8"))
    assert recovered["request_digest"] != original["request_digest"]
    assert set(recovered["room_witnesses"]) == {"desktop", "mobile"}


def test_pending_rebuilds_keep_owner_affinity_and_bound_work(tmp_path, monkeypatch):
    from adaos.services import component_updates
    from adaos.services.scenario import webspace_runtime
    from adaos.services.yjs import projection_convergence

    owner_thread = threading.get_ident()
    owner, calls = setup_requests(tmp_path, monkeypatch, total=3)
    rebuilds, metadata_threads = [], []
    monkeypatch.setattr(
        projection_convergence,
        "runtime_refresh_basis",
        lambda room: {
            "ready": True,
            "reason": "projected_navigation",
            "navigation_fence": f"nav:{room}:current",
            "scenario_id": f"scenario:{room}",
            "generation": f"generation:{room}",
        },
    )

    class Updates:
        def __init__(self, **_kwargs):
            metadata_threads.append(threading.get_ident())

        def reconcile_local_trials(self, *_args, **_kwargs):
            metadata_threads.append(threading.get_ident())

    async def rebuild(room, **_kwargs):
        rebuilds.append((room, threading.get_ident(), _kwargs.get("request_id"),
                         _kwargs["refresh_basis"]["navigation_fence"]))
        return {"ok": True}

    original_write = materialization.atomic_write_json

    def record_write(*args, **kwargs):
        metadata_threads.append(threading.get_ident())
        return original_write(*args, **kwargs)

    monkeypatch.setattr(component_updates, "ComponentUpdateService", Updates)
    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", rebuild)
    monkeypatch.setattr(materialization, "atomic_write_json", record_write)
    results = asyncio.run(materialization.reconcile_materializations(owner, limit=2))
    assert len(results) == len(rebuilds) == 2
    assert all(item["status"] == "completed" for item in results)
    assert len(calls) == 1 and calls[0] != owner_thread
    assert all(thread == owner_thread for _, thread, _, _ in rebuilds)
    assert all(request.startswith("refresh:") and fence == f"nav:{room}:current"
               for room, _thread, request, fence in rebuilds)
    assert metadata_threads and all(thread != owner_thread for thread in metadata_threads)


def test_old_completion_cannot_overwrite_new_request(tmp_path, monkeypatch):
    from adaos.services import component_updates
    from adaos.services.scenario import webspace_runtime

    owner, _calls = setup_requests(tmp_path, monkeypatch, total=1)
    path = materialization.request_path(tmp_path, "app0")
    monkeypatch.setattr(component_updates.ComponentUpdateService, "reconcile_local_trials", lambda *_args, **_kwargs: None)

    async def rebuild(_room, **_kwargs):
        request = json.loads(path.read_text())
        atomic_write_json(path, {**request, "request_digest": "newer-request", "status": "pending"})
        return {"ok": True}

    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", rebuild)
    assert asyncio.run(materialization.reconcile_materializations(owner)) == []
    assert json.loads(path.read_text())["request_digest"] == "newer-request"
    assert json.loads(path.read_text())["status"] == "pending"


def test_target_is_first_and_partial_success_is_durable_and_not_rebuilt(tmp_path, monkeypatch):
    from adaos.services import component_updates
    from adaos.services.scenario import webspace_runtime

    owner, _ = setup_requests(tmp_path, monkeypatch, total=1)
    materialization.request_materialization(owner, "app0", webspace_ids=("target",))
    path = materialization.request_path(tmp_path, "app0")
    calls = []
    fail = True
    monkeypatch.setattr(component_updates.ComponentUpdateService, "reconcile_local_trials", lambda *_args, **_kwargs: None)

    async def rebuild(room, **_kwargs):
        calls.append(room)
        if room == "isolated-0":
            progress = json.loads(path.read_text())
            assert progress["status"] == "pending"
            assert progress["observations"][0] == {"webspace_id": "target", "ok": True}
            if fail:
                raise RuntimeError("temporary offline projection")
        return {"ok": True}

    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", rebuild)
    assert asyncio.run(materialization.reconcile_materializations(owner))[0]["status"] == "pending"
    assert calls == ["target", "isolated-0"]
    fail = False
    request = json.loads(path.read_text())
    retry_at = datetime.fromisoformat(request["observations"][1]["next_retry_at"])
    assert asyncio.run(materialization.reconcile_materializations(
        owner, now=retry_at + timedelta(microseconds=1)
    ))[0]["status"] == "completed"
    assert calls == ["target", "isolated-0", "isolated-0"]
    assert json.loads(path.read_text())["attempts"] == 2


def test_resource_pressure_reserves_addressed_projection_and_retains_ambient_request(tmp_path, monkeypatch):
    from adaos.services import component_updates
    from adaos.services.scenario import webspace_runtime
    from adaos.services.runtime_pressure import GATE

    owner, _ = setup_requests(tmp_path, monkeypatch, total=1)
    materialization.request_materialization(owner, "app0", webspace_ids=("target",))
    path = materialization.request_path(tmp_path, "app0")
    calls = []
    monkeypatch.setattr(component_updates.ComponentUpdateService, "reconcile_local_trials", lambda *_a, **_kw: None)

    async def rebuild(room, **kwargs):
        calls.append(room)
        return {"ok": True}

    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", rebuild)
    GATE.start()
    try:
        GATE.observe({}, ("control:attachment_control",))
        assert asyncio.run(materialization.reconcile_materializations(owner, room_limit=1))[0]["status"] == "pending"
        assert calls == ["target"]
        retained = json.loads(path.read_text())
        assert retained["status"] == "pending"
        assert asyncio.run(materialization.reconcile_materializations(owner)) == []
        assert calls == ["target"]
        for _ in range(5):
            GATE.observe({}, ())
        assert asyncio.run(materialization.reconcile_materializations(owner))[0]["status"] == "completed"
        assert calls == ["target", "isolated-0"]
    finally:
        GATE.stop()


def test_navigation_in_progress_defers_background_projection(tmp_path, monkeypatch):
    from adaos.services import component_updates
    from adaos.services.scenario import webspace_runtime
    from adaos.services.yjs import projection_convergence

    owner, _ = setup_requests(tmp_path, monkeypatch, total=1)
    rebuilds = []
    monkeypatch.setattr(
        projection_convergence,
        "current_navigation_projection",
        lambda _room: {
            "ready": False,
            "reason": "navigation_in_progress",
            "request_id": "nav:new",
            "scenario_id": None,
        },
    )
    monkeypatch.setattr(
        component_updates.ComponentUpdateService,
        "reconcile_local_trials",
        lambda *_args, **_kwargs: None,
    )

    async def rebuild(*args, **kwargs):
        rebuilds.append((args, kwargs))
        return {"ok": True}

    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", rebuild)

    result = asyncio.run(materialization.reconcile_materializations(owner))

    assert result[0]["status"] == "pending"
    assert rebuilds == []
    request = json.loads(materialization.request_path(tmp_path, "app0").read_text())
    assert request["observations"][0]["reason"] == "navigation_in_progress"


def test_new_addressed_application_runs_ahead_of_full_legacy_backlog(tmp_path, monkeypatch):
    from adaos.services import component_updates
    from adaos.services.scenario import webspace_runtime

    owner, _ = setup_requests(tmp_path, monkeypatch, total=20)
    paths = sorted((tmp_path / "applications/materialization_requests").glob("*.json"))
    application = json.loads(paths[-1].read_text())["application_id"]
    stale = json.loads(paths[0].read_text())["application_id"]
    materialization.request_materialization(owner, stale, webspace_ids=("legacy-desk",))
    for path in paths[:-1]:
        record = json.loads(path.read_text())
        record.update(requested_at="2026-01-01T00:00:00+00:00", attempts=6500)
        if record["application_id"] == stale:
            # A change in the catalog triggers an internal regeneration on this
            # tick, without a new user request for the old priority desk.
            record.update(priority_requested_at=record["requested_at"], request_digest="old")
        atomic_write_json(path, record)
    materialization.request_materialization(owner, application, webspace_ids=("review-desktop",))
    calls = []

    async def rebuild(room, **_kwargs):
        calls.append(room)
        return {"ok": True}

    monkeypatch.setattr(component_updates.ComponentUpdateService, "reconcile_local_trials", lambda *_, **__: None)
    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", rebuild)
    result = asyncio.run(materialization.reconcile_materializations(owner, limit=2, room_limit=3))
    assert calls[0] == "review-desktop"
    assert 1 < len(calls) <= 3 and len(result) <= 2
    record = json.loads(paths[-1].read_text())
    assert record["observations"][0] == {"webspace_id": "review-desktop", "ok": True}

    # A second click and a new process tick pick up the same receipt.
    materialization.request_materialization(owner, application, webspace_ids=("review-desktop",))
    assert json.loads(paths[-1].read_text()) == record
    asyncio.run(materialization.reconcile_materializations(owner, limit=2, room_limit=3))
    assert calls.count("review-desktop") == 1


def test_one_room_ticks_serve_due_retry_amid_continuous_addressed_arrivals(tmp_path, monkeypatch):
    from adaos.services import component_updates
    from adaos.services.scenario import webspace_runtime

    observed = datetime(2026, 12, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(materialization, "utc_now", lambda: observed.isoformat())
    owner, _ = setup_requests(tmp_path, monkeypatch, total=1)
    old = materialization.request_path(tmp_path, "app0")
    record = json.loads(old.read_text())
    record["observations"] = [{"webspace_id": "isolated-0", "ok": False, "failure_count": 8,
                              "next_retry_at": (observed + timedelta(minutes=5)).isoformat()}]
    atomic_write_json(old, record)
    calls = []

    async def rebuild(room, **_kwargs):
        calls.append(room)
        return {"ok": True}

    monkeypatch.setattr(component_updates.ComponentUpdateService, "reconcile_local_trials", lambda *_, **__: None)
    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", rebuild)
    for index in range(5):
        observed += timedelta(minutes=1)
        if index == 3:
            observed += timedelta(minutes=2)
        app, room = f"incoming-{index}", f"review-{index}"
        materialization.request_materialization(owner, app, webspace_ids=(room,))
        materialization.request_materialization(owner, app, webspace_ids=(room,))
        asyncio.run(materialization.reconcile_materializations(owner, limit=1, room_limit=1, now=observed))
        assert len(calls) == index + 1
    assert calls == ["review-0", "review-1", "review-2", "isolated-0", "review-4"]
    assert json.loads(old.read_text())["status"] == "completed"
    # An obsolete digest may be replaced; process scheduling survives the replacement.
    dispatch = json.loads(old.read_text())["last_dispatch"]
    materialization.request_materialization(owner, "app0", webspace_ids=("new-desk",))
    replacement = json.loads(old.read_text())
    assert replacement["last_dispatch"] == dispatch
    stale_repair = materialization._record_materialization_request(
        tmp_path, "app0", [], (), expected_request_digest=record["request_digest"])
    assert stale_repair["status"] == "superseded"
    assert json.loads(old.read_text()) == replacement
