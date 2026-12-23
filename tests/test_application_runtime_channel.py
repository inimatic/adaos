from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import json
import multiprocessing
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from adaos.domain.application import ApplicationContractError, RuntimeSelection, SelectedRuntimeEdition
from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict, RuntimeChannelSnapshot
from adaos.services.applications.store import ApplicationRevisionConflict, ApplicationStore


DIGEST = "sha256:" + "a" * 64


def selection(webspace="desktop", *, beta=False, revision=1):
    return RuntimeSelection(webspace_id=webspace, application_id="sample",
        source="local_trial" if beta else "stable_installation", release_digest=DIGEST,
        runtime_root_ref="trial:candidate" if beta else "workspace", revision=revision)


def test_current_channel_reads_open_only_existing_native_state(tmp_path, monkeypatch):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    assert channel.observe_snapshot().snapshot is None
    assert not channel.path.parent.exists()
    selected = channel.select(selection(), expected_revision=0)
    is_file = Path.is_file
    mkdir = Path.mkdir

    def forbid_probe(path, *args, **kwargs):
        assert path != channel.path
        return is_file(path, *args, **kwargs)

    def forbid_preparation(path, *args, **kwargs):
        assert path != channel.path.parent
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", forbid_probe)
    monkeypatch.setattr(Path, "mkdir", forbid_preparation)
    observed = channel.observe_snapshot()
    assert observed.snapshot.placement("desktop") == selected
    assert not observed.transition_pending


def test_catalog_channel_read_retains_the_transition_fence(tmp_path):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    with channel._connection() as con:
        con.execute("CREATE TABLE transitions (completed INTEGER, document TEXT)")
        con.execute("INSERT INTO transitions VALUES (0, ?)", (json.dumps({"operation_id": "pending"}),))
    with pytest.raises(RuntimeChannelConflict, match="transition has no native source channel"):
        channel.observe_snapshot()
    with pytest.raises(RuntimeChannelConflict, match="transition has no native source channel"):
        ApplicationRuntimeChannel.read_catalog_snapshot(
            tmp_path, pending_application_ids=set(), record_keys={channel.path.stem},
        )


def test_one_channel_across_webspaces_and_cas(tmp_path):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    channel.select(selection(), expected_revision=0)
    channel.select(selection("mobile"), expected_revision=0)
    channel.select(selection(beta=True, revision=2), expected_revision=1)
    values = channel.read()
    assert {item.runtime_root_ref for item in values} == {"trial:candidate"}
    assert {item.revision for item in values} == {2}
    with pytest.raises(ApplicationRevisionConflict):
        channel.select(selection("mobile", revision=2), expected_revision=1)
    with pytest.raises(RuntimeChannelConflict, match="Another Webspace"):
        channel.select(selection("new"), expected_revision=0)
    with channel.execution("trial:candidate", DIGEST):
        pass
    with pytest.raises(RuntimeChannelConflict, match="inactive"):
        with channel.execution("workspace", DIGEST):
            pytest.fail("Stable must not execute")


def test_conflicting_legacy_channels_are_not_silently_reconciled(tmp_path):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    with pytest.raises(RuntimeChannelConflict, match="explicit reconciliation"):
        channel.select(selection(revision=2), expected_revision=1,
                       legacy=[selection(), selection("mobile", beta=True)])
    assert channel.read() is None


def test_idle_legacy_selection_is_adopted_without_changing_revision(tmp_path):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    current = selection()
    with channel.execution("workspace", DIGEST, legacy=[current]):
        assert channel.read() == (current,)


def test_native_edition_revision_changes_only_when_edition_changes(tmp_path):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    first = channel.select(selection(), expected_revision=0)
    initial = channel.read_snapshot()
    assert ApplicationRuntimeChannel(tmp_path, "sample").read_snapshot() is initial
    assert not initial.legacy
    assert initial.edition_revision == 1
    assert initial.selected_edition.matches(first)
    assert initial.placement_generations == (("desktop", 1),)
    assert "webspace_id" not in initial.selected_edition.to_dict()
    second = channel.select(selection("mobile"), expected_revision=0, join_existing=True)
    attached = channel.read_snapshot()
    assert attached.selected_edition == initial.selected_edition
    assert attached.placements == (first, second)
    assert attached.placements_revision == initial.placements_revision + 1
    assert attached.placement_generations == (("desktop", 1), ("mobile", 2))
    assert channel.detach_placement(second, expected_channel=attached.review_payload()) == "detached"
    detached = channel.read_snapshot()
    assert detached.selected_edition == initial.selected_edition and detached.placements == initial.placements
    assert detached.placements_revision == initial.placements_revision + 2
    assert detached.placement_generations == initial.placement_generations
    with pytest.raises(RuntimeChannelConflict, match="Exact Application channel witness"):
        channel.detach_placement(first)
    assert channel.detach_placement(first, expected_channel=detached.review_payload()) == "detached"
    empty = channel.read_snapshot()
    assert empty.selected_edition == initial.selected_edition and empty.placements == ()
    assert empty.placements_revision == detached.placements_revision + 1
    assert empty.placement_generations == ()
    channel.select(first, expected_revision=0, join_existing=True, expected_edition_revision=empty.edition_revision)
    assert channel.read_snapshot().selected_edition == initial.selected_edition
    assert channel.read_snapshot().placement_generation("desktop") == empty.placements_revision + 1
    beta = channel.select(selection(beta=True, revision=2), expected_revision=1)
    changed = channel.read_snapshot()
    assert changed.edition_revision == 2 and changed.selected_edition.matches(beta)
    assert changed.placement_generation("desktop") == changed.placements_revision
    channel.retire()
    retired = ApplicationRuntimeChannel(tmp_path, "sample").read_snapshot()
    assert retired.placements == () and retired.selected_edition is None
    assert retired.edition_revision == 3
    channel.retire()
    assert channel.read_snapshot() == retired
    channel.select(selection(), expected_revision=0)
    assert channel.read_snapshot().edition_revision == 4


def test_legacy_native_document_is_observed_then_migrated_at_owner_write(tmp_path):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    first = replace(selection(revision=5), updated_at="2026-05-01T10:00:00+02:00")
    second = replace(selection("mobile", revision=7), updated_at="2026-05-01T09:00:00Z")
    raw = json.dumps({"schema": "adaos.application.runtime_channel.v1",
                      "application_id": "sample", "selections": [first.to_dict(), second.to_dict()]})
    channel.path.parent.mkdir(parents=True)
    with sqlite3.connect(channel.path) as con:
        con.execute("CREATE TABLE channel (id INTEGER PRIMARY KEY, document TEXT NOT NULL)")
        con.execute("INSERT INTO channel VALUES (1,?)", (raw,))
    observed = channel.read_snapshot()
    assert observed.legacy and observed.edition_revision == 1
    assert observed.selected_edition.updated_at == second.updated_at
    with sqlite3.connect(channel.path) as con:
        assert con.execute("SELECT document FROM channel").fetchone()[0] == raw
    third = channel.select(selection("third"), expected_revision=0, join_existing=True)
    migrated = channel.read_snapshot()
    assert not migrated.legacy and migrated.selected_edition == observed.selected_edition
    assert migrated.placements == (first, second, third)
    assert migrated.placement_generations == (("desktop", 1), ("mobile", 1), ("third", 2))
    # The v1 placement representation remains readable by older code.
    with sqlite3.connect(channel.path) as con:
        doc = json.loads(con.execute("SELECT document FROM channel").fetchone()[0])
        assert doc["schema"] == "adaos.application.runtime_channel.v1"
        assert tuple(RuntimeSelection.from_mapping(item) for item in doc["selections"]) == migrated.placements
        assert doc["placement_generations"] == dict(migrated.placement_generations)


def test_existing_native_header_without_generations_migrates_only_at_owner_write(tmp_path):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    first = channel.select(selection(), expected_revision=0)
    second = channel.select(selection("mobile"), expected_revision=0)
    current = channel.read_snapshot()
    # Simulate the previous actual native document format. Do not infer
    # prior room incarnations from its placement-local revisions.
    with sqlite3.connect(channel.path) as con:
        doc = json.loads(con.execute("SELECT document FROM channel").fetchone()[0])
        del doc["placement_generations"]
        raw = json.dumps(doc)
        con.execute("UPDATE channel SET document=?", (raw,))
    observed = channel.read_snapshot()
    assert not observed.legacy and observed.placements == (first, second)
    assert observed.placement_generations == (("desktop", 2), ("mobile", 2))
    assert observed.review_payload() == current.review_payload()
    with sqlite3.connect(channel.path) as con:
        assert con.execute("SELECT document FROM channel").fetchone()[0] == raw
    third = channel.select(selection("third"), expected_revision=0, join_existing=True)
    migrated = channel.read_snapshot()
    assert migrated.placement_generations == (("desktop", 2), ("mobile", 2), ("third", 3))
    channel.detach_placement(third, expected_channel=migrated.review_payload())
    current = channel.read_snapshot()
    assert current.placement_generations == observed.placement_generations
    assert current.placements_revision == observed.placements_revision + 2
    # Whole-cut review and APREG consumers still compare the same global
    # content, not an independently reconstructed room stamp.
    reconstructed = RuntimeChannelSnapshot.from_review("sample", current.placements, current.review_payload())
    assert reconstructed.placement_generations != current.placement_generations
    assert reconstructed.review_payload() == current.review_payload()
    assert current.matches_review(reconstructed.placements, reconstructed.review_payload())


@pytest.mark.parametrize("bad", [None, [], {}, {"desktop": 0}, {"desktop": 2},
                                  {"desktop": True}, {"desktop": "1"}, {"desktop": 1, "other": 1}])
def test_invalid_native_room_generations_cannot_certify_channel(tmp_path, bad):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    current = channel.select(selection(), expected_revision=0)
    assert channel.read_snapshot().placements == (current,)
    with sqlite3.connect(channel.path) as con:
        doc = json.loads(con.execute("SELECT document FROM channel").fetchone()[0])
        doc["placement_generations"] = bad
        con.execute("UPDATE channel SET document=?", (json.dumps(doc),))
    with pytest.raises(RuntimeChannelConflict, match="placement generations"):
        channel.read_snapshot()
    with pytest.raises(RuntimeChannelConflict, match="placement generations"):
        with channel.execution(current.runtime_root_ref, current.release_digest):
            pytest.fail("Invalid incarnation map must not certify current authority")


@pytest.mark.parametrize("mutation", ["missing_header", "revision", "owner", "root", "retired_with_placement",
                                     "extra_webspace", "missing_placement_cut", "unplaced_v1", "non_array"])
def test_explicit_edition_header_never_falls_back_to_conflicting_placements(tmp_path, mutation):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    channel.select(selection(beta=True), expected_revision=0)
    with sqlite3.connect(channel.path) as con:
        doc = json.loads(con.execute("SELECT document FROM channel").fetchone()[0])
        if mutation == "missing_header":
            del doc["selected_edition"]
        elif mutation == "revision":
            doc["edition_revision"] += 1
        elif mutation == "owner":
            doc["selected_edition"]["application_id"] = "another"
        elif mutation == "root":
            doc["selected_edition"]["runtime_root_ref"] = "trial:different-candidate"
        elif mutation == "retired_with_placement":
            doc["selected_edition"] = None
        elif mutation == "extra_webspace":
            doc["selected_edition"]["webspace_id"] = "desktop"
        elif mutation == "missing_placement_cut":
            del doc["placements_revision"]
        elif mutation == "unplaced_v1":
            doc["selections"] = []
        else:
            doc["selections"] = {}
        con.execute("UPDATE channel SET document=?", (json.dumps(doc),))
    with pytest.raises(RuntimeChannelConflict):
        channel.read()
    with pytest.raises(RuntimeChannelConflict):
        with channel.execution("trial:candidate", DIGEST):
            pytest.fail("Inconsistent channel must never be an execution authority")


def test_catalog_snapshot_preserves_native_retirement_and_legacy_identity(tmp_path, monkeypatch):
    store = ApplicationStore(tmp_path)
    current = ApplicationRuntimeChannel(tmp_path, "sample")
    current.select(selection(), expected_revision=0)
    retirement = ApplicationRuntimeChannel(tmp_path, "retired")
    retired_selection = replace(selection(), application_id="retired")
    retirement.select(retired_selection, expected_revision=0)
    retirement.retire()
    legacy = replace(selection(), application_id="migration")
    monkeypatch.setattr(store, "_list_current", lambda *_args: (retired_selection, legacy))
    snapshots, pending = store.runtime_channel_catalog_snapshot()
    by_id = {item.application_id: item for item in snapshots}
    assert not pending
    assert by_id["sample"] == current.read_snapshot()
    assert by_id["retired"] == retirement.read_snapshot()
    assert by_id["retired"].edition_revision == 2 and by_id["retired"].placements == ()
    assert by_id["migration"].legacy and by_id["migration"].placements == (legacy,)
    assert store.read_application_runtime_channel("retired") == by_id["retired"]
    assert store.read_application_runtime_channel("migration", authority_only=True) == by_id["migration"]
    assert set(store.list_runtime_selections()) == {current.read()[0], legacy}
    unrelated = ApplicationRuntimeChannel(tmp_path, "unrelated")
    unrelated.path.write_bytes(b"not a channel database")
    native_glob = Path.glob

    def addressed_paths(path, pattern):
        if path == unrelated.path.parent:
            pytest.fail("addressed channel lookup enumerated the native directory")
        return native_glob(path, pattern)

    with monkeypatch.context() as current_io:
        current_io.setattr(Path, "glob", addressed_paths)
        addressed, pending = store.runtime_channel_catalog_snapshot(
            channel_record_keys={ApplicationRuntimeChannel(tmp_path, app_id).path.stem
                                 for app_id in ("sample", "retired", "migration", "missing")},
            include_pending=False,
        )
    assert {item.application_id: item for item in addressed} == by_id
    assert not pending


def test_edition_payload_has_identity_not_a_synthetic_placement():
    item = selection(beta=True, revision=4)
    edition = SelectedRuntimeEdition.from_selection(item, revision=2)
    assert SelectedRuntimeEdition.from_mapping(edition.to_dict()) == edition
    assert edition.place("mobile", revision=7, updated_at=item.updated_at) == replace(
        item, webspace_id="mobile", revision=7,
    )
    with pytest.raises(ApplicationContractError):
        SelectedRuntimeEdition.from_mapping({**edition.to_dict(), "webspace_id": "desktop"})


def test_local_definition_deletion_refuses_unplaced_selected_edition(tmp_path):
    from adaos.services.applications.store import ApplicationStoreError
    from test_application_registry_navigation import application
    store = ApplicationStore(tmp_path)
    app = application()
    store.save_application(app, expected_revision=0)
    channel = ApplicationRuntimeChannel(tmp_path, app.application_id)
    channel.select(selection(), expected_revision=0)
    snapshot = channel.read_snapshot()
    assert channel.detach_placement(snapshot.placements[0], expected_channel=snapshot.review_payload()) == "detached"
    with pytest.raises(ApplicationStoreError, match="selected"):
        store.delete_unpublished_application(app.application_id, expected_revision=1)
    assert store.get_application(app.application_id) == app
    channel.retire()
    assert store.delete_unpublished_application(app.application_id, expected_revision=1)["definition_removed"]


def test_unplaced_selected_channel_has_logical_lease_but_no_scoped_placement(tmp_path):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    current = channel.select(selection(beta=True), expected_revision=0)
    before = channel.read_snapshot()
    assert channel.detach_placement(current, expected_channel=before.review_payload()) == "detached"
    unplaced = channel.read_snapshot()
    assert unplaced.edition_revision == before.edition_revision
    assert unplaced.placements_revision == before.placements_revision + 1
    assert RuntimeChannelSnapshot.from_review("sample", (), unplaced.review_payload()) == unplaced
    assert channel.read() == ()
    assert channel.read_edition() == before.selected_edition
    with sqlite3.connect(channel.path) as con:
        raw = json.loads(con.execute("SELECT document FROM channel WHERE id=1").fetchone()[0])
        assert raw["schema"] == "adaos.application.runtime_channel.v2"
        assert raw["selections"] == []
    edition_witness = (unplaced.edition_revision, current.source)
    with channel.execution(current.runtime_root_ref, current.release_digest, expected_edition=edition_witness):
        pass
    with pytest.raises(RuntimeChannelConflict, match="selection changed"):
        with channel.execution(current.runtime_root_ref, current.release_digest,
                               expected_selection=(current.webspace_id, current.revision, current.source)):
            pytest.fail("No room placement may be fabricated")
    with pytest.raises(RuntimeChannelConflict, match="exact join witness"):
        channel.select(selection("next", beta=True), expected_revision=0, join_existing=True)
    with pytest.raises(RuntimeChannelConflict, match="edition changed"):
        channel.select(selection("next", beta=True), expected_revision=0, join_existing=True,
                       expected_edition_revision=unplaced.edition_revision + 1)
    channel.select(selection("next", beta=True), expected_revision=0, join_existing=True,
                   expected_edition_revision=unplaced.edition_revision)
    assert channel.read_snapshot().selected_edition == unplaced.selected_edition
    assert channel.read_snapshot().placements_revision == unplaced.placements_revision + 1


def test_reviewed_placement_cut_rejects_detach_reattach_aba(tmp_path):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    channel.select(selection(), expected_revision=0)
    second = channel.select(selection("mobile"), expected_revision=0)
    reviewed = channel.read_snapshot()
    assert channel.detach_redundant_placement(second, expected_channel=reviewed.review_payload()) == "detached"
    # Even an identical per-placement payload cannot recreate the set cut.
    channel.select(second, expected_revision=0, join_existing=True,
                   expected_edition_revision=reviewed.edition_revision)
    assert channel.read_snapshot().placement("mobile") == second
    assert channel.read_snapshot().placement_generation("desktop") == reviewed.placement_generation("desktop")
    assert channel.read_snapshot().placement_generation("mobile") == reviewed.placements_revision + 2
    with pytest.raises(RuntimeChannelConflict, match="placement cut changed"):
        channel.detach_redundant_placement(second, expected_channel=reviewed.review_payload())
    assert channel.read_snapshot().placement("mobile") == second


def test_unplaced_edition_still_fences_verified_and_internal_execution(tmp_path, monkeypatch):
    from adaos.services.applications import runtime_selection
    from adaos.services.policy.application import bind_application, clear_application
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    current = channel.select(selection(beta=True), expected_revision=0)
    snapshot = channel.read_snapshot()
    assert channel.detach_placement(snapshot.placements[0], expected_channel=snapshot.review_payload()) == "detached"
    monkeypatch.setattr(ApplicationStore, "release_has_component", lambda *_a, **_k: True)
    stable = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path, runtime_channel_ref="workspace"))
    trial = SimpleNamespace(authority_state_dir=tmp_path,
                            paths=SimpleNamespace(state_dir=lambda: tmp_path/"trial", runtime_channel_ref=current.runtime_root_ref))
    with pytest.raises(RuntimeChannelConflict, match="inactive"):
        with runtime_selection.application_execution(stable, "worker"):
            pytest.fail("Unplaced Trial must fence the inactive Stable copy")
    with runtime_selection.application_execution(trial, "worker"):
        pass
    bind_application({"application_id": "sample", "release_digest": current.release_digest,
                      "runtime_root_ref": current.runtime_root_ref, "component_ref": "skill:worker"})
    try:
        with runtime_selection.application_execution(trial, "worker"):
            pass
    finally:
        clear_application()


def test_list_selections_does_not_realpath_each_channel(tmp_path, monkeypatch):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    current = selection()
    channel.select(current, expected_revision=0)

    monkeypatch.setattr(
        Path,
        "resolve",
        lambda *_args, **_kwargs: pytest.fail(
            "trusted runtime channel paths must not require filesystem realpath"
        ),
    )

    assert ApplicationRuntimeChannel.list_selections(tmp_path) == (current,)


def test_concurrent_readers_keep_cutover_blocked_even_after_caller_stops_waiting(tmp_path):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    channel.select(selection(), expected_revision=0)
    entered = threading.Barrier(3)
    finish = threading.Event()

    def execute():
        with channel.execution("workspace", DIGEST):
            entered.wait(timeout=5)
            assert finish.wait(10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        readers = [pool.submit(execute) for _ in range(2)]
        entered.wait(timeout=5)
        try:
            with pytest.raises(TimeoutError):
                readers[0].result(timeout=0.01)
            with pytest.raises(RuntimeChannelConflict, match="executing"):
                channel.select(selection(beta=True, revision=2), expected_revision=1)
            other = ApplicationRuntimeChannel(tmp_path, "unrelated")
            other.select(replace(selection(), application_id="unrelated"), expected_revision=0)
            assert channel.read()[0].runtime_root_ref == "workspace"
        finally:
            finish.set()
        for reader in readers:
            reader.result(timeout=5)
    channel.select(selection(beta=True, revision=2), expected_revision=1)


def _process_reader(root, ready, finish):
    with ApplicationRuntimeChannel(Path(root), "sample").execution("workspace", DIGEST):
        ready.set()
        assert finish.wait(10)


def test_another_process_holds_the_execution_lease(tmp_path):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    channel.select(selection(), expected_revision=0)
    ctx = multiprocessing.get_context("spawn")
    ready, finish = ctx.Event(), ctx.Event()
    process = ctx.Process(target=_process_reader, args=(str(tmp_path), ready, finish))
    process.start()
    try:
        # Cold spawn imports can take longer on an I/O-constrained stand.
        # This is startup allowance, not a relaxation of the SQLite lease test.
        assert ready.wait(45)
        with pytest.raises(RuntimeChannelConflict, match="executing"):
            channel.select(selection(beta=True, revision=2), expected_revision=1)
    finally:
        finish.set()
        process.join(10)
        if process.is_alive():
            process.terminate()
            process.join(5)
    assert process.exitcode == 0
    channel.select(selection(beta=True, revision=2), expected_revision=1)


def test_rejected_tool_releases_lease(tmp_path):
    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    channel.select(selection(), expected_revision=0)
    with pytest.raises(ValueError):
        with channel.execution("workspace", DIGEST):
            raise ValueError("tool failed")
    channel.select(selection(beta=True, revision=2), expected_revision=1)


def test_native_execution_uses_node_authority_and_rejects_stale_beta(tmp_path, monkeypatch):
    from adaos.services.applications import runtime_selection

    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    channel.select(selection(beta=True), expected_revision=0)
    release = SimpleNamespace(project_release=SimpleNamespace(components=[SimpleNamespace(kind="skill", artifact_id="worker")]))
    class Store:
        def __init__(self, state):
            assert state == tmp_path
        def list_runtime_selections(self):
            return channel.read()
        def get_release(self, *_args):
            return release
    monkeypatch.setattr(runtime_selection, "ApplicationStore", Store)
    stable = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    beta = SimpleNamespace(authority_state_dir=tmp_path, paths=SimpleNamespace(
        state_dir=lambda: tmp_path / "isolated", runtime_channel_ref="trial:candidate"))
    with pytest.raises(RuntimeChannelConflict, match="inactive"):
        with runtime_selection.application_execution(stable, "worker"):
            pytest.fail("Stable must not execute during Beta")
    timings = {}
    with runtime_selection.application_execution(beta, "worker", timings=timings):
        with pytest.raises(RuntimeChannelConflict, match="executing"):
            channel.select(selection(revision=2), expected_revision=1)
    assert set(timings) == {
        "application_identity_ms", "application_selections_ms",
        "application_pending_selections_ms", "application_component_membership_ms",
        "application_channel_fence_ms",
    }
    assert all(isinstance(value, float) and value >= 0 for value in timings.values())
    channel.select(selection(revision=2), expected_revision=1)
    with pytest.raises(RuntimeChannelConflict, match="inactive"):
        with runtime_selection.application_execution(beta, "worker"):
            pytest.fail("Old Beta must not execute after acceptance")
    with runtime_selection.application_execution(stable, "worker"):
        pass


def test_verified_application_execution_fences_exact_channel_without_global_scan(tmp_path, monkeypatch):
    from adaos.services.applications import runtime_selection
    from adaos.services.policy.application import bind_application, clear_application

    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    selected = selection()
    channel.select(selected, expected_revision=0)

    class UnexpectedStore:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("verified ingress must not scan ApplicationStore")

    monkeypatch.setattr(runtime_selection, "ApplicationStore", UnexpectedStore)
    ctx = SimpleNamespace(paths=SimpleNamespace(
        state_dir=lambda: tmp_path,
        runtime_channel_ref="workspace",
    ))
    bind_application({
        "application_id": "sample",
        "release_digest": selected.release_digest,
        "runtime_root_ref": selected.runtime_root_ref,
        "component_ref": "skill:worker",
    })
    try:
        timings = {}
        with runtime_selection.application_execution(ctx, "worker", timings=timings):
            with pytest.raises(RuntimeChannelConflict, match="executing"):
                channel.select(selection(beta=True, revision=2), expected_revision=1)
        assert set(timings) == {
            "application_identity_ms", "application_channel_read_ms", "application_channel_fence_ms",
        }
        assert all(isinstance(value, float) and value >= 0 for value in timings.values())
    finally:
        clear_application()


def test_runtime_selection_snapshot_reads_channels_once_and_masks_empty_ones(tmp_path, monkeypatch):
    import adaos.services.applications.runtime_channel as module
    from adaos.services.applications.store import ApplicationStore

    current = selection()
    ApplicationRuntimeChannel(tmp_path, 'sample').select(current, expected_revision=0)
    ApplicationRuntimeChannel(tmp_path, 'retired').retire()
    store = ApplicationStore(tmp_path)
    stale = replace(current, application_id='retired')
    legacy = replace(current, application_id='legacy')
    monkeypatch.setattr(store, '_list_current', lambda *_args: [stale, legacy])
    original_connect = module.sqlite3.connect
    opens = []

    def counted_connect(*args, **kwargs):
        opens.append(args[0])
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(module.sqlite3, 'connect', counted_connect)
    active, pending = store.runtime_selection_snapshot()
    assert set(active) == {current, legacy}
    assert pending == ()
    assert len(opens) == 2  # exactly one read per existing channel


def test_execution_memoizes_only_duplicate_membership_within_one_admission(tmp_path, monkeypatch):
    from adaos.services.applications import runtime_selection

    calls = []
    owns = False
    choices = (selection(), selection('mobile'))

    def membership(*args, **kwargs):
        calls.append((args, kwargs))
        return owns

    store = SimpleNamespace(runtime_selection_snapshot=lambda **_kw: (choices, ()),
                            release_has_component=membership)
    monkeypatch.setattr(runtime_selection, 'ApplicationStore', lambda _state: store)
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    with runtime_selection.application_execution(ctx, 'worker'):
        pass
    assert len(calls) == 1
    owns = True  # a subsequent admission must re-check membership and acquire a lease
    with runtime_selection.application_execution(ctx, 'worker'):
        assert ApplicationRuntimeChannel(tmp_path, 'sample').read() == choices
    assert len(calls) == 2


def test_verified_compatibility_execution_ignores_empty_channel_tombstone(
    tmp_path,
) -> None:
    from adaos.services.applications import runtime_selection
    from adaos.services.policy.application import bind_application, clear_application

    channel = ApplicationRuntimeChannel(tmp_path, "sample")
    channel.retire()
    ctx = SimpleNamespace(
        paths=SimpleNamespace(
            state_dir=lambda: tmp_path,
            runtime_channel_ref="workspace",
        )
    )
    bind_application(
        {
            "application_id": "sample",
            "release_digest": DIGEST,
            "runtime_root_ref": "workspace",
            "component_ref": "skill:worker",
        }
    )
    try:
        with runtime_selection.application_execution(ctx, "worker"):
            pass
    finally:
        clear_application()

    assert channel.read() == ()


def test_installed_home_read_uses_the_stable_lease_outside_trial(tmp_path, monkeypatch):
    from adaos.services.applications import runtime_selection
    from adaos.services.policy.application import bind_application, clear_application
    from adaos.services.workspaces import index

    channel = ApplicationRuntimeChannel(tmp_path, "web_desktop")
    trial = replace(selection(beta=True), application_id="web_desktop")
    channel.select(trial, expected_revision=0)
    monkeypatch.setattr(index, "get_workspace", lambda _: SimpleNamespace(
        is_dev=False, effective_home_scenario="web_desktop"))
    installation = SimpleNamespace(status="active", installed_release_digest=DIGEST)
    monkeypatch.setattr(runtime_selection, "ApplicationStore", lambda _: SimpleNamespace(
        get_installation=lambda _: installation, get_channels=lambda _: {"channels": {"stable": DIGEST}}))
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path, runtime_channel_ref="workspace"))
    access = {
        "application_id": "web_desktop", "component_ref": "skill:web_desktop_runtime_skill",
        "release_digest": DIGEST, "runtime_root_ref": "workspace", "webspace_id": "root-desktop",
    }
    try:
        bind_application(access | {"_workspace_home_read": True})
        with runtime_selection.application_execution(ctx, "web_desktop_runtime_skill"):
            with pytest.raises(RuntimeChannelConflict, match="executing"):
                channel.retire()
        assert channel.read() == (trial,)

        installation.status = "removed"
        with pytest.raises(RuntimeChannelConflict, match="Installed Home changed"):
            with runtime_selection.application_execution(ctx, "web_desktop_runtime_skill"):
                pytest.fail("Missing Stable installation")
        installation.status = "active"

        for context in (access, access | {"_workspace_home_read": True, "webspace_id": trial.webspace_id}):
            bind_application(context)
            with pytest.raises(RuntimeChannelConflict, match="inactive"):
                with runtime_selection.application_execution(ctx, "web_desktop_runtime_skill"):
                    pytest.fail("Stable Home lease is limited to authorized reads outside the Trial")
    finally:
        clear_application()


def test_application_caller_does_not_fence_shared_dependency_to_its_trial(
    tmp_path, monkeypatch
) -> None:
    from adaos.services.applications import runtime_selection
    from adaos.services.policy.application import bind_application, clear_application

    channel = ApplicationRuntimeChannel(tmp_path, "management")
    selected = replace(selection(beta=True), application_id="management")
    channel.select(selected, expected_revision=0)
    caller_release = SimpleNamespace(
        project_release=SimpleNamespace(
            components=[SimpleNamespace(kind="skill", artifact_id="management_skill")]
        )
    )

    class Store:
        def __init__(self, state):
            assert state == tmp_path

        def get_release(self, *_args):
            return caller_release

        def list_runtime_selections(self):
            return channel.read()

    monkeypatch.setattr(runtime_selection, "ApplicationStore", Store)
    ctx = SimpleNamespace(
        paths=SimpleNamespace(
            state_dir=lambda: tmp_path,
            runtime_channel_ref="workspace",
        )
    )
    bind_application(
        {
            "application_id": "management",
            "release_digest": selected.release_digest,
            "runtime_root_ref": selected.runtime_root_ref,
            "component_ref": "skill:shared_browser_skill",
        }
    )
    try:
        with runtime_selection.application_execution(ctx, "shared_browser_skill"):
            pass
    finally:
        clear_application()


def test_trial_resolution_is_node_wide_but_never_overrides_dev(tmp_path, monkeypatch):
    from adaos.services.agent_context import get_ctx
    from adaos.services.applications import runtime_selection
    from adaos.services.workspaces import index

    choices = [selection(beta=True), selection("mobile", beta=True)]
    runtime_selection._SELECTED_TRIAL_CACHE.clear()
    runtime_selection._TRIAL_SELECTION_FINGERPRINT_CACHE.clear()
    fingerprints = []
    monkeypatch.setattr(
        runtime_selection,
        "_trial_selection_fingerprint",
        lambda _state_dir: fingerprints.append(True) or (("channel", 1, 1),),
    )
    release = SimpleNamespace(accepted_candidate_id="candidate", project_release=SimpleNamespace(
        components=[SimpleNamespace(kind="scenario", artifact_id="screen")]))
    monkeypatch.setattr(runtime_selection, "ApplicationStore", lambda _: SimpleNamespace(
        list_runtime_selections=lambda: choices, get_release=lambda *_args: release))
    monkeypatch.setattr(index, "get_workspace", lambda name: SimpleNamespace(is_dev=name == "preview"))
    calls = []
    monkeypatch.setattr(runtime_selection.NativeTrialRuntime, "resolve", lambda *args: calls.append(args) or "beta")
    assert runtime_selection.selected_trial(get_ctx(), "unplaced", "scenario", "screen") == "beta"
    assert len(calls) == 1
    assert runtime_selection.selected_trial(get_ctx(), "preview", "scenario", "screen") is None
    assert len(calls) == 1
    assert len(fingerprints) == 1


def test_scenario_trial_cache_expires_without_a_channel_update(tmp_path, monkeypatch):
    from adaos.services.applications import runtime_selection
    from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable
    from adaos.services.artifact_pipeline.trial_activation import TRIAL_ACTIVATION_SCHEMA, TrialActivationStore

    candidate_id = "candidate"
    deadline = datetime(2026, 11, 29, tzinfo=timezone.utc)
    TrialActivationStore(tmp_path / "artifact_pipeline/trial-activations").save(
        {
            "schema": TRIAL_ACTIVATION_SCHEMA,
            "candidate_ref": {"candidate_id": candidate_id},
            "expires_at": deadline.isoformat(),
        }
    )
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    runtime = SimpleNamespace(candidate_id=candidate_id, release_digest=DIGEST)
    wall_time = deadline.timestamp() - 1
    resolutions = 0

    def resolve(*_args):
        nonlocal resolutions
        resolutions += 1
        if wall_time >= deadline.timestamp():
            raise TrialRuntimeUnavailable("Trial has expired")
        return runtime

    monkeypatch.setattr(runtime_selection.time, "time", lambda: wall_time)
    monkeypatch.setattr(runtime_selection, "_selected_trial_uncached", resolve)

    assert runtime_selection.selected_trial(ctx, "desktop", "scenario", "screen") is runtime
    assert runtime_selection.selected_trial(ctx, "desktop", "scenario", "screen") is runtime
    assert resolutions == 1

    wall_time = deadline.timestamp()
    with pytest.raises(TrialRuntimeUnavailable, match="Trial has expired"):
        runtime_selection.selected_trial(ctx, "desktop", "scenario", "screen")
    assert resolutions == 2


def test_exact_trial_resolution_reads_only_requested_application(tmp_path, monkeypatch):
    from adaos.services.applications import runtime_selection
    from adaos.services.workspaces import index

    selected = selection(beta=True)
    release = SimpleNamespace(
        accepted_candidate_id="candidate",
        project_release=SimpleNamespace(
            components=[SimpleNamespace(kind="skill", artifact_id="management_skill")]
        ),
    )
    store = SimpleNamespace(
        get_runtime_selection=lambda webspace, application: (
            selected
            if (webspace, application) == ("desktop", "sample")
            else pytest.fail("unexpected runtime authority lookup")
        ),
        get_release=lambda application, digest: (
            release
            if (application, digest) == ("sample", DIGEST)
            else pytest.fail("unexpected release lookup")
        ),
    )
    monkeypatch.setattr(runtime_selection, "ApplicationStore", lambda _: store)
    monkeypatch.setattr(index, "get_workspace", lambda _: SimpleNamespace(is_dev=False))
    runtime_selection._SELECTED_TRIAL_CACHE.clear()
    runtime_selection._EXACT_TRIAL_SELECTION_FINGERPRINT_CACHE.clear()
    fingerprint_calls = []
    original_stat_fingerprint = runtime_selection._exact_trial_selection_stat_fingerprint
    monkeypatch.setattr(
        runtime_selection,
        "_exact_trial_selection_stat_fingerprint",
        lambda *args: fingerprint_calls.append(args)
        or original_stat_fingerprint(*args),
    )
    resolved = []

    def resolve(context, candidate, digest, *, application_id):
        resolved.append((context, candidate, digest, application_id))
        return "exact-beta"

    monkeypatch.setattr(
        runtime_selection.NativeTrialRuntime,
        "resolve",
        resolve,
    )
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))

    assert runtime_selection.selected_trial_exact(
        ctx,
        "desktop",
        "sample",
        DIGEST,
        "skill",
        "management_skill",
    ) == "exact-beta"
    assert runtime_selection.selected_trial_exact(
        ctx,
        "desktop",
        "sample",
        DIGEST,
        "skill",
        "management_skill",
    ) == "exact-beta"
    assert resolved == [(ctx, "candidate", DIGEST, "sample")]
    # One pre-resolution stat plus one stable post-resolution stat. The second
    # page read reuses that bounded authority fingerprint instead of walking
    # the same files again.
    assert len(fingerprint_calls) == 2


def test_selected_application_is_webspace_exact_and_never_overrides_dev(tmp_path, monkeypatch):
    from adaos.services.agent_context import get_ctx
    from adaos.services.applications import runtime_selection
    from adaos.services.workspaces import index

    desktop = selection()
    mobile = selection("mobile")
    release = SimpleNamespace(project_release=SimpleNamespace(
        components=[SimpleNamespace(kind="scenario", artifact_id="screen")]))
    monkeypatch.setattr(runtime_selection, "ApplicationStore", lambda _: SimpleNamespace(
        list_runtime_selections=lambda: [desktop, mobile],
        get_release=lambda *_args: release,
    ))
    monkeypatch.setattr(index, "get_workspace", lambda name: SimpleNamespace(is_dev=name == "preview"))

    assert runtime_selection.selected_application(
        get_ctx(), "desktop", "scenario", "screen"
    ) == desktop
    assert runtime_selection.selected_application(
        get_ctx(), "mobile", "scenario", "screen"
    ) == mobile
    assert runtime_selection.selected_application(
        get_ctx(), "preview", "scenario", "screen"
    ) is None


def test_selected_application_uses_exact_active_installation_without_runtime_selection(
    tmp_path,
    monkeypatch,
):
    from adaos.services.agent_context import get_ctx
    from adaos.services.applications import runtime_selection
    from adaos.services.workspaces import index

    installation = SimpleNamespace(
        application_id="research_platform",
        installed_release_digest=DIGEST,
        status="active",
        component_refs=(
            {"component_ref": "scenario:research_workbench"},
        ),
    )
    monkeypatch.setattr(
        runtime_selection,
        "ApplicationStore",
        lambda _: SimpleNamespace(
            list_runtime_selections=lambda: [],
            list_installations=lambda: [installation],
        ),
    )
    monkeypatch.setattr(index, "get_workspace", lambda _name: SimpleNamespace(is_dev=False))

    selected = runtime_selection.selected_application(
        get_ctx(), "desktop", "scenario", "research_workbench"
    )

    assert selected == runtime_selection.InstalledApplicationAuthority(
        application_id="research_platform",
        release_digest=DIGEST,
        webspace_id="desktop",
    )


def test_selected_application_fails_closed_for_ambiguous_stable_owners(
    tmp_path,
    monkeypatch,
):
    from adaos.services.agent_context import get_ctx
    from adaos.services.applications import runtime_selection
    from adaos.services.workspaces import index

    installations = [
        SimpleNamespace(
            application_id=application_id,
            installed_release_digest=DIGEST,
            status="active",
            component_refs=(
                {"component_ref": "scenario:research_workbench"},
            ),
        )
        for application_id in ("research_a", "research_b")
    ]
    monkeypatch.setattr(
        runtime_selection,
        "ApplicationStore",
        lambda _: SimpleNamespace(
            list_runtime_selections=lambda: [],
            list_installations=lambda: installations,
        ),
    )
    monkeypatch.setattr(index, "get_workspace", lambda _name: SimpleNamespace(is_dev=False))

    with pytest.raises(
        runtime_selection.TrialRuntimeUnavailable,
        match="Ambiguous installed Application authority",
    ):
        runtime_selection.selected_application(
            get_ctx(), "desktop", "scenario", "research_workbench"
        )
