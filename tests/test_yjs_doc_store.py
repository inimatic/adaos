from __future__ import annotations

import asyncio
import hashlib
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest
import y_py as Y

from adaos.services.yjs import doc as ydoc_module
from adaos.services.yjs import store as ystore_module
from adaos.services.yjs.doc import (
    async_get_ydoc,
    async_read_ydoc,
    get_ydoc,
    run_detached_ydoc_mutation,
)
from adaos.services.yjs.store import get_ystore_for_webspace, reset_ystore_for_webspace, ystore_write_metadata

pytestmark = pytest.mark.anyio


def _webspace_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


async def test_async_get_ydoc_uses_diff_writeback() -> None:
    webspace_id = _webspace_id("diff-writeback")
    store = get_ystore_for_webspace(webspace_id)
    try:
        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("ui").set(txn, "current_scenario", "infrascope")

        snapshot = store.runtime_snapshot()
        assert snapshot["diff_write_total"] == 1
        assert snapshot["snapshot_write_total"] == 0
        assert snapshot["update_log_entries"] == 1
        assert snapshot["update_log_bytes"] > 0

        async with async_get_ydoc(webspace_id, read_only=True) as ydoc:
            assert ydoc.get_map("ui").get("current_scenario") == "infrascope"

        snapshot = store.runtime_snapshot()
        assert snapshot["apply_total"] >= 1
        assert snapshot["applied_update_total"] >= 1
        assert snapshot["applied_update_bytes"] >= snapshot["update_log_bytes"]
        assert snapshot["running"] is False
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_detached_navigation_store_fence_is_after_metadata_await(monkeypatch):
    from adaos.services.yjs import projection_convergence as convergence

    webspace_id = _webspace_id("detached-navigation-fence")
    store = get_ystore_for_webspace(webspace_id)
    first, newer = "nav:first", "nav:newer"
    assert convergence.claim_navigation(webspace_id, first)
    doc = Y.YDoc()
    with doc.begin_transaction() as txn:
        doc.get_map("ui").set(txn, "current_scenario", "first")
    update = bytes(Y.encode_state_as_update(doc))

    async def metadata():
        assert convergence.claim_navigation(webspace_id, newer)
        return b""

    monkeypatch.setattr(store, "get_metadata", metadata)
    try:
        async with ystore_write_metadata(governed=True):
            with pytest.raises(convergence.NavigationSuperseded):
                await store.write_update(update, update_kind="diff", notify=False,
                                         expected_navigation_id=first)
            assert store.runtime_snapshot()["update_log_entries"] == 0
            assert await store.write_update(update, update_kind="diff", notify=False,
                                            expected_navigation_id=newer)
        assert store.runtime_snapshot()["update_log_entries"] == 1
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_pending_action_history_survives_room_eviction_before_observer_write(monkeypatch, tmp_path) -> None:
    from adaos.services import pending_actions

    webspace_id = _webspace_id("pending-action-history")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "1")
    monkeypatch.setattr(ystore_module, "ystore_path_for_webspace", lambda _: tmp_path / "desktop.ysnap")
    monkeypatch.setattr(ydoc_module, "_resolve_live_room", lambda _: None)
    ctx = SimpleNamespace(config=SimpleNamespace(node_id="local-node"))
    request = {
        "ctx": ctx,
        "webspace_id": webspace_id,
        "kind": "nlu.teacher.candidate_confirmation",
        "title": "Confirm command understanding",
        "actions": ["test", "approve", "refuse", "postpone"],
        "response_topic": "nlp.teacher.candidate.confirmation.response",
    }
    store = get_ystore_for_webspace(webspace_id)
    try:
        old = await pending_actions.publish_pending_action_async(**request)
        room = SimpleNamespace(
            ydoc=Y.YDoc(), ystore=store, _task_group=object(),
            _thread_id=threading.get_ident(), _loop=asyncio.get_running_loop(),
        )
        await store.apply_updates(room.ydoc)
        monkeypatch.setattr(ydoc_module, "_resolve_live_room", lambda _: room)
        recent = await pending_actions.publish_pending_action_async(**request)
        observed = await pending_actions.list_pending_actions_async(webspace_id=webspace_id)
        assert set(observed["active"]) == {old["id"], recent["id"]}

        proof = {"application_id": "app", "version": "1.2.3"}
        await pending_actions.cancel_pending_action_async(
            old["id"], reason="selected_component_has_no_service", ctx=ctx,
            webspace_id=webspace_id, evidence=proof,
        )
        # Retire the room before its observer has written either live mutation.
        monkeypatch.setattr(ydoc_module, "_resolve_live_room", lambda _: None)
        eviction = await ystore_module.evict_ystore_for_webspace(webspace_id, store=store)
        assert eviction["persisted"]

        restored = await pending_actions.list_pending_actions_async(webspace_id=webspace_id)
        assert restored["active"] == [recent["id"]]
        archived = restored["by_id"][old["id"]]
        assert archived["status"] == "cancelled"
        assert archived["cancellation"]["evidence"] == proof
        assert not archived.get("response")
    finally:
        reset_ystore_for_webspace(webspace_id)


@pytest.mark.parametrize("unpersisted", [None, "new_clock", "deletion"])
async def test_retiring_room_verifies_durable_clock_and_deletion_parity(monkeypatch, tmp_path, unpersisted) -> None:
    from adaos.services.agent_context import get_ctx
    from adaos.services import incident_registry
    from adaos.services.yjs import gateway_ws

    webspace_id = _webspace_id("verified-checkpoint")
    path = tmp_path / "room.ysnap"
    sightings = []
    monkeypatch.setattr(incident_registry, "record_incident", lambda **kwargs: sightings.append(kwargs))
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "1")
    monkeypatch.setattr(ystore_module, "ystore_path_for_webspace", lambda _: path)
    store = get_ystore_for_webspace(webspace_id)
    live = Y.YDoc()
    with live.begin_transaction() as txn:
        live.get_map("data").set(txn, "keep", "baseline")
    older = bytes(Y.encode_state_as_update(live))
    async with ystore_write_metadata(root_names=["data"], governed=True):
        await store.write_update(older)
    await store.backup_to_disk()
    previous = path.read_bytes()
    vector = Y.encode_state_vector(live)
    with live.begin_transaction() as txn:
        live.get_map("data").set(txn, "accepted", "after baseline")
    async with ystore_write_metadata(root_names=["data"], governed=True):
        await store.write_update(Y.encode_state_as_update(live, vector))
    if unpersisted == "new_clock":
        with live.begin_transaction() as txn:
            live.get_map("data").set(txn, "new", "live room only")
    elif unpersisted == "deletion":
        with live.begin_transaction() as txn:
            live.get_map("data").pop(txn, "keep")

    monkeypatch.setitem(gateway_ws.y_server.rooms, webspace_id, SimpleNamespace(ydoc=live, ystore=store))
    result = await gateway_ws.reset_live_webspace_room(
        webspace_id, close_reason="y_server_shutdown", prewarm_after_reset=False,
    )

    assert result["checkpoint_verified"] is (unpersisted is None)
    assert result["ystore_snapshot_persisted"] is (unpersisted is None)
    reopened = Y.YDoc()
    if unpersisted:
        assert path.read_bytes() == previous
        assert len(sightings) == 1
        assert sightings[0]["signal"] == "handoff_unverified"
        evidence = sightings[0]["evidence"]
        assert "yjs_checkpoint_live_state_mismatch" in evidence["reason"]
        kind, identity, digest = evidence["recovery_ref"].split(":")
        assert kind == "ystore"
        target = get_ctx().paths.state_dir() / "private_recovery" / "yjs" / f"{identity}.{digest}.ysnap"
        replay = target.read_bytes()
        assert hashlib.sha256(replay).hexdigest() == digest
        Y.apply_update(reopened, replay)
        assert reopened.get_map("data").get("keep") == "baseline"
    else:
        assert sightings == []
        Y.apply_update(reopened, path.read_bytes())
    assert reopened.get_map("data").get("accepted") == "after baseline"


async def test_delayed_backup_cannot_replace_verified_checkpoint(monkeypatch, tmp_path) -> None:
    from adaos.services.yjs.sync_protocol import document_checkpoint_fingerprint

    webspace_id = _webspace_id("checkpoint-backup-order")
    path = tmp_path / "room.ysnap"
    monkeypatch.setattr(ystore_module, "ystore_path_for_webspace", lambda _: path)
    store = get_ystore_for_webspace(webspace_id)
    live = Y.YDoc()
    persist = ystore_module._persist_desktop_snapshot
    old_write_ready = threading.Event()
    release_old_write = threading.Event()

    def delayed_write(*args):
        if not old_write_ready.is_set():
            old_write_ready.set()
            assert release_old_write.wait(5)
        return persist(*args)

    monkeypatch.setattr(ystore_module, "_persist_desktop_snapshot", delayed_write)
    with live.begin_transaction() as txn:
        live.get_map("data").set(txn, "status", "old")
    async with ystore_write_metadata(root_names=["data"], governed=True):
        await store.write_update(Y.encode_state_as_update(live))
    delayed = asyncio.create_task(store.backup_to_disk())
    try:
        assert await asyncio.to_thread(old_write_ready.wait, 5)
        before = Y.encode_state_vector(live)
        with live.begin_transaction() as txn:
            live.get_map("data").set(txn, "status", "accepted")
        async with ystore_write_metadata(root_names=["data"], governed=True):
            await store.write_update(Y.encode_state_as_update(live, before))
        result = await ystore_module.evict_ystore_for_webspace(
            webspace_id, store=store, expected_checkpoint=document_checkpoint_fingerprint(live),
        )
        assert result["checkpoint_verified"] is True
    finally:
        release_old_write.set()
        await delayed
        reset_ystore_for_webspace(webspace_id)

    reopened = Y.YDoc()
    Y.apply_update(reopened, path.read_bytes())
    assert reopened.get_map("data").get("status") == "accepted"


async def test_async_get_ydoc_discards_corrupt_replay_before_write(monkeypatch) -> None:
    webspace_id = _webspace_id("corrupt-replay")
    store = get_ystore_for_webspace(webspace_id)

    def _raise_apply_update(_ydoc: object, _update: bytes) -> None:
        raise RuntimeError("bad yjs update")

    monkeypatch.setattr(ystore_module.Y, "apply_update", _raise_apply_update)

    try:
        store._loaded_from_disk = True
        store._updates = [(b"bad-update", b"", 1.0)]
        store._base_snapshot_present = True

        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("ui").set(txn, "current_scenario", "todo_list_5b9319fa")

        snapshot = store.runtime_snapshot()
        assert snapshot["last_disk_load_mode"] == "discarded_corrupt_state"
        assert snapshot["update_log_entries"] == 1
        assert snapshot["diff_write_total"] == 1
        assert snapshot["update_log_bytes"] > len(b"bad-update")
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_quarantines_corrupt_persisted_snapshot_before_y_py_load(monkeypatch, tmp_path) -> None:
    webspace_id = _webspace_id("corrupt-persisted")
    path = tmp_path / f"{webspace_id}.ysnap"
    path.write_bytes(b"not-a-valid-yjs-update")

    class _PreflightResult:
        returncode = 1
        stderr = b"thread panicked in y_py"

    monkeypatch.setattr(ystore_module, "ystore_path_for_webspace", lambda _webspace_id: path)
    monkeypatch.setattr(ystore_module.subprocess, "run", lambda *_args, **_kwargs: _PreflightResult())
    store = get_ystore_for_webspace(webspace_id)
    try:
        await store._load_from_disk_if_needed()

        snapshot = store.runtime_snapshot()
        assert snapshot["last_disk_load_mode"] == "corrupt_snapshot_quarantined"
        assert snapshot["update_log_entries"] == 0
        assert path.exists() is False
        assert list(tmp_path.glob(f"{path.name}.corrupt.*"))
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_snapshot_check_timeout_preserves_checkpoint_and_can_retry(monkeypatch, tmp_path) -> None:
    webspace_id = _webspace_id("deferred-validation")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "1")
    path = tmp_path / "desktop.ysnap"
    persisted = Y.YDoc()
    with persisted.begin_transaction() as txn:
        persisted.get_map("data").set(txn, "value", "retained")
    checkpoint = bytes(Y.encode_state_as_update(persisted))
    persisted = None
    txn = None
    path.write_bytes(checkpoint)
    monkeypatch.setattr(ystore_module, "ystore_path_for_webspace", lambda _key: path)
    monkeypatch.setattr(ystore_module, "_prepare_runtime_projection_snapshot", lambda _path: {"changed": False})
    monkeypatch.setattr(ystore_module, "_preflight_snapshot_file", lambda _path: (False, "timeout"))
    store = get_ystore_for_webspace(webspace_id)
    try:
        with pytest.raises(ystore_module.YStoreSnapshotValidationDeferred) as failure:
            async with async_read_ydoc(webspace_id):
                pytest.fail("unverified checkpoint must not be admitted")
        tb = failure.value.__traceback__
        while tb is not None:
            if "/services/yjs/" in tb.tb_frame.f_code.co_filename.replace("\\", "/"):
                assert not any(isinstance(value, Y.YDoc) for value in tb.tb_frame.f_locals.values())
            tb = tb.tb_next
        del failure
        await store.backup_to_disk()
        assert path.read_bytes() == checkpoint
        assert not list(tmp_path.glob("*.corrupt.*"))
        assert store.runtime_snapshot()["last_backup_skip_reason"] == "snapshot_validation_deferred"

        monkeypatch.setattr(ystore_module, "_preflight_snapshot_file", lambda _path: (True, "ok"))
        async with async_read_ydoc(webspace_id) as restored:
            assert restored.get_map("data").get("value") == "retained"
        restored = None
        assert path.read_bytes() == checkpoint
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_replace_snapshot_update_replaces_old_crdt_history() -> None:
    webspace_id = _webspace_id("replace-snapshot")
    store = get_ystore_for_webspace(webspace_id)
    try:
        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("ui").set(txn, "stale_key", "old")

        fresh = Y.YDoc()
        with fresh.begin_transaction() as txn:
            fresh.get_map("ui").set(txn, "current_scenario", "todo_list_5b9319fa")

        result = await store.replace_snapshot_update(
            Y.encode_state_as_update(fresh),
            state_vector=Y.encode_state_vector(fresh),
            backup_kind="test_replace_snapshot",
        )

        assert result["ok"] is True
        assert result["previous_entries"] >= 1
        snapshot = store.runtime_snapshot()
        assert snapshot["update_log_entries"] == 1
        assert snapshot["base_snapshot_present"] is True
        assert snapshot["last_backup_kind"] == "test_replace_snapshot"
        assert snapshot["last_backup_mode"] == "replace_snapshot"

        async with async_get_ydoc(webspace_id, read_only=True) as ydoc:
            ui_map = ydoc.get_map("ui")
            assert ui_map.get("current_scenario") == "todo_list_5b9319fa"
            assert ui_map.get("stale_key") is None
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_memory_ystore_supports_sync_readers_from_worker_threads() -> None:
    webspace_id = _webspace_id("threaded-readers")
    errors: list[BaseException] = []
    threads: list[threading.Thread] = []
    try:
        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("data").set(txn, "flag", True)

        def _reader() -> None:
            try:
                with get_ydoc(webspace_id, read_only=True) as ydoc:
                    assert ydoc.get_map("data").get("flag") is True
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=_reader, name=f"ystore-reader-{idx}") for idx in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5.0)

        alive = [thread.name for thread in threads if thread.is_alive()]
        assert not alive
        assert not errors
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_async_read_ydoc_collects_timings_without_name_error() -> None:
    webspace_id = _webspace_id("read-timings")
    timings: dict[str, float] = {}
    try:
        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("ui").set(txn, "current_scenario", "web_desktop")

        async with async_read_ydoc(webspace_id, timings=timings, timing_prefix="probe.") as ydoc:
            assert ydoc.get_map("ui").get("current_scenario") == "web_desktop"

        assert "probe.ystore_start" in timings
        assert "probe.ystore_apply_updates" in timings
        assert "probe.ystore_stop" in timings
        assert "probe.total" in timings
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_apply_updates_yields_between_replay_chunks(monkeypatch) -> None:
    webspace_id = _webspace_id("apply-yield")
    store = get_ystore_for_webspace(webspace_id)
    sleep_calls: list[float] = []
    applied: list[bytes] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    def _fake_apply_update(_ydoc: object, update: bytes) -> None:
        applied.append(bytes(update))

    monkeypatch.setattr(ystore_module, "_YSTORE_APPLY_YIELD_BYTES", 3)
    monkeypatch.setattr(ystore_module, "_YSTORE_APPLY_YIELD_MS", 0.0)
    monkeypatch.setattr(ystore_module.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(ystore_module.Y, "apply_update", _fake_apply_update)

    try:
        store._loaded_from_disk = True
        store._updates = [(b"aa", b"", 1.0), (b"bb", b"", 2.0), (b"cc", b"", 3.0)]

        await store.apply_updates(object())

        assert applied == [b"aa", b"bb", b"cc"]
        assert sleep_calls == [0]
        snapshot = store.runtime_snapshot()
        assert snapshot["last_apply_yield_total"] == 1
        assert snapshot["apply_yield_total"] == 1
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_async_get_ydoc_skips_noop_flush() -> None:
    webspace_id = _webspace_id("noop-flush")
    store = get_ystore_for_webspace(webspace_id)
    try:
        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("data").set(txn, "flag", True)

        first = store.runtime_snapshot()
        assert first["diff_write_total"] == 1
        assert first["update_log_entries"] == 1

        async with async_get_ydoc(webspace_id):
            pass

        second = store.runtime_snapshot()
        assert second["diff_write_total"] == 1
        assert second["update_log_entries"] == 1
        assert second["write_skipped_total"] == 0
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_async_get_ydoc_byte_budget_compacts_replay_window(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_MAX_UPDATES", "128")
    monkeypatch.setenv("ADAOS_YSTORE_REPLAY_WINDOW", "32")
    monkeypatch.setenv("ADAOS_YSTORE_MAX_REPLAY_BYTES", "700")
    webspace_id = _webspace_id("byte-budget")
    store = get_ystore_for_webspace(webspace_id)
    value = "x" * 256
    try:
        for idx in range(6):
            async with async_get_ydoc(webspace_id) as ydoc:
                with ydoc.begin_transaction() as txn:
                    ydoc.get_map("data").set(txn, f"key_{idx}", value)

        snapshot = store.runtime_snapshot()
        assert snapshot["compact_total"] >= 1, (
            snapshot["max_update_log_entries"],
            snapshot["update_log_entries"],
            snapshot["write_total"],
            snapshot["write_skipped_total"],
        )
        assert snapshot["last_compact_reason"] == "byte_limit"
        assert snapshot["base_snapshot_present"] is True
        assert snapshot["update_log_entries"] < 6
        assert snapshot["replay_window_byte_limit"] == 700

        async with async_read_ydoc(webspace_id) as ydoc:
            data_map = ydoc.get_map("data")
            for idx in range(6):
                assert data_map.get(f"key_{idx}") == value
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_runtime_snapshot_reports_replay_byte_budget(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_MAX_REPLAY_BYTES", "2048")
    webspace_id = _webspace_id("runtime-byte-budget")
    store = get_ystore_for_webspace(webspace_id)
    try:
        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("ui").set(txn, "current_scenario", "infrascope")

        snapshot = store.runtime_snapshot()
        assert snapshot["replay_window_byte_limit"] == 2048
        assert snapshot["replay_window_bytes"] >= 0
        assert "base_snapshot_present" in snapshot
        assert "last_compact_reason" in snapshot
        assert "auto_backup_total" in snapshot
        assert "last_auto_backup_reason" in snapshot
        assert snapshot["auto_backup_large_update_bytes"] == 1024 * 1024
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_async_get_ydoc_entry_limit_compacts_below_replay_ceiling(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_MAX_UPDATES", "8")
    monkeypatch.setenv("ADAOS_YSTORE_REPLAY_WINDOW", "7")
    monkeypatch.setenv("ADAOS_YSTORE_COMPACT_TARGET_REPLAY_ENTRIES", "3")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_AFTER_COMPACT", "0")
    webspace_id = _webspace_id("entry-target")
    store = get_ystore_for_webspace(webspace_id)
    ydoc = Y.YDoc()
    try:
        for idx in range(9):
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("data").set(txn, f"item_{idx}", idx)
            async with ystore_write_metadata(governed=True, source="test", owner="test"):
                await store.write_update(Y.encode_state_as_update(ydoc), update_kind="diff")

        snapshot = store.runtime_snapshot()
        assert snapshot["compact_total"] >= 1
        assert snapshot["last_compact_reason"] == "entry_limit"
        assert snapshot["compact_target_replay_entries"] == 3
        assert snapshot["replay_window_entries"] == 3
        assert snapshot["replay_window_limit"] == 7
        assert snapshot["update_log_entries"] == 4

        async with async_read_ydoc(webspace_id) as ydoc:
            data_map = ydoc.get_map("data")
            for idx in range(9):
                assert data_map.get(f"item_{idx}") == idx
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_backup_to_disk_compacts_runtime_log(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_AFTER_COMPACT", "0")
    webspace_id = _webspace_id("backup-compact")
    store = get_ystore_for_webspace(webspace_id)
    try:
        for idx in range(3):
            async with async_get_ydoc(webspace_id) as ydoc:
                with ydoc.begin_transaction() as txn:
                    ydoc.get_map("data").set(txn, f"item_{idx}", idx)

        before = store.runtime_snapshot()
        assert before["update_log_entries"] == 3

        await store.backup_to_disk(compact_runtime=True, backup_kind="manual")

        after = store.runtime_snapshot()
        assert after["snapshot_file_exists"] is True
        assert after["backup_total"] >= 1
        assert after["update_log_entries"] == 1
        assert after["base_snapshot_present"] is True
        assert after["last_compact_reason"] == "backup_compaction"

        async with async_read_ydoc(webspace_id) as ydoc:
            data_map = ydoc.get_map("data")
            for idx in range(3):
                assert data_map.get(f"item_{idx}") == idx
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_snapshot_preflight_runs_outside_event_loop(monkeypatch, tmp_path) -> None:
    webspace_id = _webspace_id("preflight-thread")
    path = tmp_path / f"{webspace_id}.ysnap"
    path.write_bytes(b"snapshot")
    owner_thread_id = threading.get_ident()
    preflight_thread_ids: list[int] = []

    def _preflight(_path):
        preflight_thread_ids.append(threading.get_ident())
        return False, "test_corrupt"

    monkeypatch.setattr(ystore_module, "ystore_path_for_webspace", lambda _webspace_id: path)
    monkeypatch.setattr(ystore_module, "_preflight_snapshot_file", _preflight)
    store = get_ystore_for_webspace(webspace_id)
    try:
        await store._load_from_disk_if_needed()

        assert preflight_thread_ids
        assert preflight_thread_ids[0] != owner_thread_id
        assert store.runtime_snapshot()["last_disk_load_mode"] == "corrupt_snapshot_quarantined"
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_backup_file_probe_runs_outside_event_loop(monkeypatch) -> None:
    webspace_id = _webspace_id("backup-probe-thread")
    store = get_ystore_for_webspace(webspace_id)
    owner_thread_id = threading.get_ident()
    probe_thread_ids: list[int] = []

    def _file_info(_path):
        probe_thread_ids.append(threading.get_ident())
        return False, 0

    monkeypatch.setattr(ystore_module, "_snapshot_file_info", _file_info)
    try:
        await store.backup_to_disk()

        assert probe_thread_ids
        assert probe_thread_ids[0] != owner_thread_id
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_runtime_snapshot_has_no_filesystem_probe(monkeypatch) -> None:
    webspace_id = _webspace_id("snapshot-no-io")
    store = get_ystore_for_webspace(webspace_id)
    monkeypatch.setattr(
        ystore_module,
        "ystore_path_for_webspace",
        lambda _webspace_id: (_ for _ in ()).throw(AssertionError("runtime snapshot must use observed state")),
    )
    try:
        snapshot = store.runtime_snapshot()

        assert snapshot["snapshot_file_exists"] is False
        assert snapshot["snapshot_file_observed"] is False
    finally:
        ystore_module._YSTORE_CACHE.pop(webspace_id, None)


async def test_async_get_ydoc_replaces_partial_doc_and_preserves_good_base(monkeypatch) -> None:
    webspace_id = _webspace_id("corrupt-tail")
    store = get_ystore_for_webspace(webspace_id)
    original_apply_update = ystore_module.Y.apply_update
    base_doc = Y.YDoc()
    with base_doc.begin_transaction() as txn:
        base_doc.get_map("ui").set(txn, "current_scenario", "web_desktop")
    base_update = Y.encode_state_as_update(base_doc)
    bad_update = b"bad-tail-update"
    partially_mutated_docs: list[object] = []

    def _apply_update(ydoc: Y.YDoc, update: bytes) -> None:
        if bytes(update) == bad_update:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("ui").set(txn, "partial_tail", True)
            partially_mutated_docs.append(ydoc)
            raise RuntimeError("bad yjs tail")
        original_apply_update(ydoc, update)

    monkeypatch.setattr(ystore_module.Y, "apply_update", _apply_update)

    try:
        store._loaded_from_disk = True
        store._updates = [(base_update, b"", 1.0), (bad_update, b"", 2.0)]
        store._base_snapshot_present = True

        async with async_get_ydoc(webspace_id) as ydoc:
            assert partially_mutated_docs
            assert ydoc is not partially_mutated_docs[0]
            assert ydoc.get_map("ui").get("current_scenario") == "web_desktop"
            assert ydoc.get_map("ui").get("partial_tail") is None
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("ui").set(txn, "recovered", True)

        snapshot = store.runtime_snapshot()
        assert snapshot["last_disk_load_mode"] == "recovered_base_after_corrupt_tail"
        assert snapshot["update_log_entries"] == 2

        async with async_get_ydoc(webspace_id, read_only=True) as ydoc:
            assert ydoc.get_map("ui").get("current_scenario") == "web_desktop"
            assert ydoc.get_map("ui").get("recovered") is True
            assert ydoc.get_map("ui").get("partial_tail") is None
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_sync_get_ydoc_serializes_native_replay_per_webspace(monkeypatch) -> None:
    webspace_id = _webspace_id("serialized-threaded-readers")
    store = get_ystore_for_webspace(webspace_id)
    original_apply_updates = store.apply_updates
    probe_lock = threading.Lock()
    start_barrier = threading.Barrier(3)
    errors: list[BaseException] = []
    active = 0
    max_active = 0

    async def _observed_apply_updates(ydoc: Y.YDoc) -> None:
        nonlocal active, max_active
        with probe_lock:
            active += 1
            max_active = max(max_active, active)
        try:
            # This executes in each worker's private event loop.  The delay
            # makes an unguarded implementation overlap reliably.
            await asyncio.sleep(0.05)
            await original_apply_updates(ydoc)
        finally:
            with probe_lock:
                active -= 1

    monkeypatch.setattr(store, "apply_updates", _observed_apply_updates)
    try:
        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("data").set(txn, "flag", True)

        def _reader() -> None:
            try:
                start_barrier.wait(timeout=2.0)
                with get_ydoc(webspace_id, read_only=True) as ydoc:
                    assert ydoc.get_map("data").get("flag") is True
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=_reader, name=f"serialized-reader-{idx}") for idx in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5.0)

        assert not [thread.name for thread in threads if thread.is_alive()]
        assert not errors
        assert max_active == 1
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_detached_async_and_sync_ydoc_replay_share_one_session(monkeypatch) -> None:
    webspace_id = _webspace_id("serialized-mixed-readers")
    store = get_ystore_for_webspace(webspace_id)
    try:
        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("data").set(txn, "flag", True)

        original_apply_updates = store.apply_updates
        probe_lock = threading.Lock()
        active = 0
        max_active = 0

        async def _observed_apply_updates(ydoc: Y.YDoc) -> None:
            nonlocal active, max_active
            with probe_lock:
                active += 1
                max_active = max(max_active, active)
            try:
                await asyncio.sleep(0.05)
                await original_apply_updates(ydoc)
            finally:
                with probe_lock:
                    active -= 1

        monkeypatch.setattr(store, "apply_updates", _observed_apply_updates)

        async def _async_reader() -> None:
            async with async_read_ydoc(webspace_id, prefer_live_room=False) as ydoc:
                assert ydoc.get_map("data").get("flag") is True

        def _sync_reader() -> None:
            with get_ydoc(webspace_id, read_only=True) as ydoc:
                assert ydoc.get_map("data").get("flag") is True

        await asyncio.gather(
            _async_reader(),
            _async_reader(),
            asyncio.to_thread(_sync_reader),
        )

        assert max_active == 1
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_backup_to_disk_compacts_prefix_when_concurrent_append(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_AFTER_COMPACT", "0")
    webspace_id = _webspace_id("backup-prefix-compact")
    store = get_ystore_for_webspace(webspace_id)
    tail_doc = Y.YDoc()
    with tail_doc.begin_transaction() as txn:
        tail_doc.get_map("data").set(txn, "tail", "preserved")
    tail_update = Y.encode_state_as_update(tail_doc)
    appended = False
    real_persist_snapshot = ystore_module._persist_snapshot

    def _persist_with_concurrent_append(path, snapshot):
        nonlocal appended
        written = real_persist_snapshot(path, snapshot)
        if not appended:
            appended = True
            with store._lock:
                store._updates.append((tail_update, b"", ystore_module.time.time()))
                store._generation += 1
                store._last_write_at = ystore_module.time.time()
                store._last_update_bytes = len(tail_update)
        return written

    monkeypatch.setattr(ystore_module, "_persist_snapshot", _persist_with_concurrent_append)

    try:
        for idx in range(3):
            async with async_get_ydoc(webspace_id) as ydoc:
                with ydoc.begin_transaction() as txn:
                    ydoc.get_map("data").set(txn, f"item_{idx}", idx)

        await store.backup_to_disk(compact_runtime=True, backup_kind="manual")

        after = store.runtime_snapshot()
        assert after["update_log_entries"] == 2
        assert after["base_snapshot_present"] is True
        assert after["replay_window_entries"] == 1
        assert after["last_compact_reason"] == "backup_prefix_compaction"
        assert after["persisted_up_to_date"] is False

        async with async_read_ydoc(webspace_id) as ydoc:
            data_map = ydoc.get_map("data")
            for idx in range(3):
                assert data_map.get(f"item_{idx}") == idx
            assert data_map.get("tail") == "preserved"
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_backup_to_disk_records_encode_panic_without_compacting(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_AFTER_COMPACT", "0")
    webspace_id = _webspace_id("backup-panic")
    store = get_ystore_for_webspace(webspace_id)

    class _YjsPanic(BaseException):
        pass

    try:
        for idx in range(3):
            async with async_get_ydoc(webspace_id) as ydoc:
                with ydoc.begin_transaction() as txn:
                    ydoc.get_map("data").set(txn, f"item_{idx}", idx)

        before = store.runtime_snapshot()
        monkeypatch.setattr(
            ystore_module,
            "_encode_snapshot_artifacts",
            lambda updates: (_ for _ in ()).throw(_YjsPanic("Couldn't get item's parent")),
        )

        with pytest.raises(RuntimeError, match="yjs_backup_failed:manual"):
            await store.backup_to_disk(compact_runtime=True, backup_kind="manual")

        after = store.runtime_snapshot()
        assert after["backup_failed_total"] == 1
        assert after["backup_failed_by_kind"]["manual"] == 1
        assert after["last_backup_kind"] == "manual"
        assert after["last_backup_mode"] == "encoded_runtime_log:failed"
        assert after["last_backup_skip_reason"] == "error"
        assert "Couldn't get item's parent" in after["last_backup_error"]
        assert after["update_log_entries"] == before["update_log_entries"]
        assert after["update_log_bytes"] == before["update_log_bytes"]
        assert after["last_compact_reason"] != "backup_compaction"
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_auto_backup_failure_enters_backoff_without_retry_loop(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_MAX_UPDATES", "128")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_AFTER_COMPACT", "1")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_REPLAY_PRESSURE_ENTRIES", "2")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_REPLAY_PRESSURE_BYTES", "0")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_REPLAY_PRESSURE_DEBOUNCE_SEC", "0.01")
    monkeypatch.setenv("ADAOS_YSTORE_SNAPSHOT_COMPACTION_FAILURE_BACKOFF_SEC", "60")
    webspace_id = _webspace_id("auto-backup-failure-backoff")
    store = get_ystore_for_webspace(webspace_id)
    attempts = 0

    class _YjsPanic(BaseException):
        pass

    def _fail_encode(_updates):
        nonlocal attempts
        attempts += 1
        raise _YjsPanic("Couldn't get item's parent")

    monkeypatch.setattr(ystore_module, "_encode_snapshot_artifacts", _fail_encode)
    try:
        for idx in range(2):
            async with async_get_ydoc(webspace_id) as ydoc:
                with ydoc.begin_transaction() as txn:
                    ydoc.get_map("data").set(txn, f"item_{idx}", idx)

        for _ in range(20):
            if int(store.runtime_snapshot().get("backup_failed_total") or 0) >= 1:
                break
            await asyncio.sleep(0.02)

        failed = store.runtime_snapshot()
        assert attempts == 1
        assert failed["backup_failed_total"] == 1
        assert failed["snapshot_compaction_failure_streak"] == 1
        assert failed["snapshot_compaction_backoff_remaining_s"] > 0
        assert failed["auto_backup_inflight"] is False

        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("data").set(txn, "after_failure", True)
        await asyncio.sleep(0.05)

        contained = store.runtime_snapshot()
        assert attempts == 1
        assert contained["backup_failed_total"] == 1
        assert contained["update_log_entries"] == 3
        assert contained["snapshot_compaction_backoff_remaining_s"] > 0
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_replay_compaction_panic_retains_update_and_enters_backoff(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_MAX_UPDATES", "8")
    monkeypatch.setenv("ADAOS_YSTORE_REPLAY_WINDOW", "7")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_AFTER_COMPACT", "0")
    monkeypatch.setenv("ADAOS_YSTORE_SNAPSHOT_COMPACTION_FAILURE_BACKOFF_SEC", "60")
    webspace_id = _webspace_id("replay-compaction-failure-backoff")
    store = get_ystore_for_webspace(webspace_id)
    attempts = 0

    class _YjsPanic(BaseException):
        pass

    def _fail_compaction(**_kwargs):
        nonlocal attempts
        attempts += 1
        raise _YjsPanic("Couldn't get item's parent")

    monkeypatch.setattr(store, "_compact_updates_locked", _fail_compaction)
    ydoc = Y.YDoc()
    try:
        for idx in range(10):
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("data").set(txn, f"item_{idx}", idx)
            async with ystore_write_metadata(governed=True, source="test", owner="test"):
                accepted = await store.write_update(Y.encode_state_as_update(ydoc), update_kind="diff")
            assert accepted is True

        snapshot = store.runtime_snapshot()
        assert attempts == 1
        assert snapshot["update_log_entries"] == 10
        assert snapshot["snapshot_compaction_failure_streak"] == 1
        assert snapshot["snapshot_compaction_backoff_remaining_s"] > 0
        assert snapshot["snapshot_compaction_suppressed_total"] >= 1
        assert "Couldn't get item's parent" in snapshot["last_snapshot_compaction_error"]
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_backup_to_disk_reuses_runtime_base_snapshot_without_reencode(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_AFTER_COMPACT", "0")
    webspace_id = _webspace_id("backup-fast-path")
    store = get_ystore_for_webspace(webspace_id)
    try:
        for idx in range(3):
            async with async_get_ydoc(webspace_id) as ydoc:
                with ydoc.begin_transaction() as txn:
                    ydoc.get_map("data").set(txn, f"item_{idx}", idx)

        await store.backup_to_disk(compact_runtime=True, backup_kind="manual")
        path = ystore_module.ystore_path_for_webspace(webspace_id)
        assert path.exists() is True
        path.unlink()

        monkeypatch.setattr(
            ystore_module,
            "_encode_snapshot_artifacts",
            lambda updates: (_ for _ in ()).throw(AssertionError("encode should not run for base snapshot fast-path")),
        )

        await store.backup_to_disk(compact_runtime=True, backup_kind="manual")

        snapshot = store.runtime_snapshot()
        assert snapshot["snapshot_file_exists"] is True
        assert snapshot["backup_fast_path_total"] >= 1
        assert snapshot["last_backup_mode"] == "runtime_base_snapshot"
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_backup_to_disk_skips_when_persisted_generation_is_current(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_AFTER_COMPACT", "0")
    webspace_id = _webspace_id("backup-skip")
    store = get_ystore_for_webspace(webspace_id)
    try:
        for idx in range(3):
            async with async_get_ydoc(webspace_id) as ydoc:
                with ydoc.begin_transaction() as txn:
                    ydoc.get_map("data").set(txn, f"item_{idx}", idx)

        await store.backup_to_disk(compact_runtime=True, backup_kind="manual")

        monkeypatch.setattr(
            ystore_module,
            "_encode_snapshot_artifacts",
            lambda updates: (_ for _ in ()).throw(AssertionError("encode should not run when persisted generation is current")),
        )
        monkeypatch.setattr(
            ystore_module,
            "_persist_snapshot",
            lambda path, snapshot: (_ for _ in ()).throw(AssertionError("persist should not run when snapshot is already current")),
        )

        await store.backup_to_disk(compact_runtime=True, backup_kind="manual")

        snapshot = store.runtime_snapshot()
        assert snapshot["backup_skipped_total"] >= 1
        assert snapshot["persisted_up_to_date"] is True
        assert snapshot["last_backup_mode"] == "runtime_base_snapshot:skipped"
        assert snapshot["last_backup_kind"] == "manual"
        assert snapshot["last_backup_skip_reason"] == "persisted_generation_current"
        assert snapshot["last_backup_written_bytes"] == 0
        assert snapshot["backup_by_kind"]["manual"] >= 2
        assert snapshot["backup_skipped_by_kind"]["manual"] >= 1
        assert snapshot["backup_written_by_kind"]["manual"] >= 1
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_auto_backup_after_pressure_compaction(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_MAX_UPDATES", "128")
    monkeypatch.setenv("ADAOS_YSTORE_REPLAY_WINDOW", "32")
    monkeypatch.setenv("ADAOS_YSTORE_MAX_REPLAY_BYTES", "700")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_AFTER_COMPACT", "1")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_COOLDOWN_SEC", "0")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_DEBOUNCE_SEC", "0.05")
    webspace_id = _webspace_id("auto-backup")
    store = get_ystore_for_webspace(webspace_id)
    value = "y" * 256
    try:
        for idx in range(6):
            async with async_get_ydoc(webspace_id) as ydoc:
                with ydoc.begin_transaction() as txn:
                    ydoc.get_map("data").set(txn, f"key_{idx}", value)

        for _ in range(20):
            snapshot = store.runtime_snapshot()
            if int(snapshot.get("auto_backup_total") or 0) >= 1:
                break
            await asyncio.sleep(0.05)

        snapshot = store.runtime_snapshot()
        assert snapshot["auto_backup_total"] >= 1
        assert snapshot["last_auto_backup_reason"] == "byte_limit"
        assert snapshot["snapshot_file_exists"] is True
        assert snapshot["base_snapshot_present"] is True
        assert snapshot["update_log_entries"] == 1
        assert snapshot["last_compact_reason"] == "backup_compaction"

        async with async_read_ydoc(webspace_id) as ydoc:
            data_map = ydoc.get_map("data")
            for idx in range(6):
                assert data_map.get(f"key_{idx}") == value
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_auto_backup_after_large_update(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_AFTER_COMPACT", "1")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_COOLDOWN_SEC", "0")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_DEBOUNCE_SEC", "0.05")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_LARGE_UPDATE_DEBOUNCE_SEC", "0.05")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_LARGE_UPDATE_BYTES", "4")
    webspace_id = _webspace_id("large-update-auto-backup")
    store = get_ystore_for_webspace(webspace_id)
    ydoc = Y.YDoc()
    with ydoc.begin_transaction() as txn:
        ydoc.get_map("data").set(txn, "blob", "x" * 1024)
    update = Y.encode_state_as_update(ydoc)
    try:
        await store.write_update(update, update_kind="diff")

        for _ in range(20):
            snapshot = store.runtime_snapshot()
            if int(snapshot.get("auto_backup_total") or 0) >= 1:
                break
            await asyncio.sleep(0.05)

        snapshot = store.runtime_snapshot()
        assert snapshot["auto_backup_total"] >= 1
        assert snapshot["last_auto_backup_reason"] == "large_update"
        assert snapshot["auto_backup_large_update_debounce_sec"] == 0.05
        assert snapshot["snapshot_file_exists"] is True
        assert snapshot["base_snapshot_present"] is True
        assert snapshot["update_log_entries"] == 1
        assert snapshot["runtime_compaction_eligible"] is False
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_auto_backup_after_replay_pressure(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_AFTER_COMPACT", "1")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_COOLDOWN_SEC", "0")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_REPLAY_PRESSURE_ENTRIES", "2")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_REPLAY_PRESSURE_BYTES", "0")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_REPLAY_PRESSURE_DEBOUNCE_SEC", "0.05")
    webspace_id = _webspace_id("replay-pressure-auto-backup")
    store = get_ystore_for_webspace(webspace_id)
    try:
        for idx in range(3):
            async with async_get_ydoc(webspace_id) as ydoc:
                with ydoc.begin_transaction() as txn:
                    ydoc.get_map("data").set(txn, f"item_{idx}", idx)

        before = store.runtime_snapshot()
        assert before["auto_backup_replay_pressure_entries"] == 2

        for _ in range(20):
            snapshot = store.runtime_snapshot()
            if int(snapshot.get("auto_backup_total") or 0) >= 1:
                break
            await asyncio.sleep(0.05)

        after = store.runtime_snapshot()
        assert after["auto_backup_total"] >= 1
        assert after["last_auto_backup_reason"] == "replay_pressure"
        assert after["snapshot_file_exists"] is True
        assert after["base_snapshot_present"] is True
        assert after["update_log_entries"] == 1
        assert after["runtime_compaction_eligible"] is False
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_replay_pressure_schedules_backup_after_cooldown(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_AFTER_COMPACT", "1")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_COOLDOWN_SEC", "0.2")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_REPLAY_PRESSURE_ENTRIES", "1")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_REPLAY_PRESSURE_BYTES", "0")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_REPLAY_PRESSURE_DEBOUNCE_SEC", "0.02")
    webspace_id = _webspace_id("replay-pressure-cooldown")
    store = get_ystore_for_webspace(webspace_id)
    try:
        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("data").set(txn, "first", 1)

        for _ in range(30):
            snapshot = store.runtime_snapshot()
            if int(snapshot.get("auto_backup_total") or 0) >= 1:
                break
            await asyncio.sleep(0.02)

        first_backup = store.runtime_snapshot()
        assert first_backup["auto_backup_total"] >= 1
        assert first_backup["last_auto_backup_reason"] == "replay_pressure"

        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("data").set(txn, "second", 2)

        delayed = store.runtime_snapshot()
        assert delayed["auto_backup_inflight"] is True
        assert delayed["auto_backup_total"] == first_backup["auto_backup_total"]

        for _ in range(40):
            snapshot = store.runtime_snapshot()
            if int(snapshot.get("auto_backup_total") or 0) > int(first_backup.get("auto_backup_total") or 0):
                break
            await asyncio.sleep(0.02)

        after = store.runtime_snapshot()
        assert after["auto_backup_total"] > first_backup["auto_backup_total"]
        assert after["last_auto_backup_reason"] == "replay_pressure"
        assert after["update_log_entries"] == 1
        assert after["runtime_compaction_eligible"] is False
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_request_runtime_compaction_collapses_runtime_log(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_AFTER_COMPACT", "1")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_COOLDOWN_SEC", "0")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_DEBOUNCE_SEC", "0.05")
    webspace_id = _webspace_id("idle-compaction")
    store = get_ystore_for_webspace(webspace_id)
    try:
        for idx in range(3):
            async with async_get_ydoc(webspace_id) as ydoc:
                with ydoc.begin_transaction() as txn:
                    ydoc.get_map("data").set(txn, f"item_{idx}", idx)

        before = store.runtime_snapshot()
        assert before["runtime_compaction_eligible"] is True
        assert before["update_log_entries"] == 3

        scheduled = await store.request_runtime_compaction(reason="room_reset")
        assert scheduled is True

        for _ in range(20):
            snapshot = store.runtime_snapshot()
            if int(snapshot.get("auto_backup_total") or 0) >= 1 and int(snapshot.get("update_log_entries") or 0) == 1:
                break
            await asyncio.sleep(0.05)

        after = store.runtime_snapshot()
        assert after["auto_backup_total"] >= 1
        assert after["last_auto_backup_reason"] == "idle_room_reset"
        assert after["update_log_entries"] == 1
        assert after["base_snapshot_present"] is True
        assert after["runtime_compaction_eligible"] is False
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_request_runtime_compaction_respects_quiet_window(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_AFTER_COMPACT", "1")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_COOLDOWN_SEC", "0")
    monkeypatch.setenv("ADAOS_YSTORE_AUTOBACKUP_DEBOUNCE_SEC", "0.05")
    webspace_id = _webspace_id("quiet-compaction")
    store = get_ystore_for_webspace(webspace_id)
    try:
        for idx in range(3):
            async with async_get_ydoc(webspace_id) as ydoc:
                with ydoc.begin_transaction() as txn:
                    ydoc.get_map("data").set(txn, f"item_{idx}", idx)

        assert await store.request_runtime_compaction(reason="replay_pressure", min_quiet_sec=999.0) is False
        quiet_snapshot = store.runtime_snapshot()
        assert quiet_snapshot["auto_backup_inflight"] is False
        assert quiet_snapshot["update_log_entries"] == 3

        assert await store.request_runtime_compaction(reason="replay_pressure", min_quiet_sec=0.0) is True
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_evict_ystore_for_webspace_releases_runtime_memory_and_preserves_snapshot() -> None:
    webspace_id = _webspace_id("evict-store")
    store = get_ystore_for_webspace(webspace_id)
    try:
        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("data").set(txn, "flag", "persisted")

        before = store.runtime_snapshot()
        assert before["update_log_entries"] == 1

        result = await ystore_module.evict_ystore_for_webspace(
            webspace_id,
            persist_snapshot=True,
            compact_runtime=True,
            backup_kind="test_evict",
        )

        assert result["ystore_found"] is True
        assert result["persisted"] is True
        assert result["released_update_entries"] >= 1
        assert webspace_id not in ystore_module._YSTORE_CACHE

        after = store.runtime_snapshot()
        assert after["update_log_entries"] == 0
        assert after["running"] is False

        restored = get_ystore_for_webspace(webspace_id)
        assert restored is not store
        assert restored.runtime_snapshot()["update_log_entries"] == 0

        async with async_read_ydoc(webspace_id) as ydoc:
            assert ydoc.get_map("data").get("flag") == "persisted"
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_async_get_ydoc_reuses_cached_state_vector_for_compacted_store(monkeypatch) -> None:
    webspace_id = _webspace_id("cached-state-vector")
    store = get_ystore_for_webspace(webspace_id)
    try:
        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("data").set(txn, "flag", True)

        await store.backup_to_disk(compact_runtime=True, backup_kind="manual")
        store_snapshot = store.runtime_snapshot()
        assert store_snapshot["update_log_entries"] == 1
        assert store_snapshot["cached_state_vector_bytes"] > 0

        encode_calls = 0
        original_encode_state_vector = ydoc_module.Y.encode_state_vector

        def _counting_encode_state_vector(ydoc):
            nonlocal encode_calls
            encode_calls += 1
            return original_encode_state_vector(ydoc)

        monkeypatch.setattr(ydoc_module.Y, "encode_state_vector", _counting_encode_state_vector)

        async with async_get_ydoc(webspace_id):
            pass

        assert encode_calls == 1
        snapshot = store.runtime_snapshot()
        assert snapshot["state_vector_fast_path_total"] >= 1
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_async_get_ydoc_builds_state_vector_cache_after_restore(monkeypatch) -> None:
    webspace_id = _webspace_id("restored-state-vector")
    store = get_ystore_for_webspace(webspace_id)
    try:
        async with async_get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("data").set(txn, "flag", "restored")

        await store.backup_to_disk(compact_runtime=True, backup_kind="manual")

        ystore_module._YSTORE_CACHE.pop(webspace_id, None)
        restored = get_ystore_for_webspace(webspace_id)
        assert restored.runtime_snapshot()["cached_state_vector_bytes"] == 0

        encode_calls = 0
        original_encode_state_vector = ydoc_module.Y.encode_state_vector

        def _counting_encode_state_vector(ydoc):
            nonlocal encode_calls
            encode_calls += 1
            return original_encode_state_vector(ydoc)

        monkeypatch.setattr(ydoc_module.Y, "encode_state_vector", _counting_encode_state_vector)

        async with async_get_ydoc(webspace_id):
            pass

        assert encode_calls == 2
        snapshot = restored.runtime_snapshot()
        assert snapshot["state_vector_compute_total"] >= 1
        assert snapshot["state_vector_fast_path_total"] >= 1
        assert snapshot["cached_state_vector_bytes"] > 0
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_ystore_encode_state_as_update_keeps_snapshot_path_for_seed_flows() -> None:
    webspace_id = _webspace_id("snapshot-write")
    store = get_ystore_for_webspace(webspace_id)
    ydoc = Y.YDoc()
    with ydoc.begin_transaction() as txn:
        ydoc.get_map("data").set(txn, "seeded", True)

    try:
        await store.start()
        await store.encode_state_as_update(ydoc)

        snapshot = store.runtime_snapshot()
        assert snapshot["snapshot_write_total"] == 1
        assert snapshot["diff_write_total"] == 0
        assert snapshot["update_log_entries"] == 1
        assert snapshot["update_log_bytes"] > 0
    finally:
        store.stop()
        reset_ystore_for_webspace(webspace_id)


def test_get_ydoc_stops_store_after_context() -> None:
    webspace_id = _webspace_id("sync-stop")
    store = get_ystore_for_webspace(webspace_id)
    try:
        with get_ydoc(webspace_id) as ydoc:
            with ydoc.begin_transaction() as txn:
                ydoc.get_map("data").set(txn, "sync_flag", True)
            assert store.runtime_snapshot()["running"] is True

        snapshot = store.runtime_snapshot()
        assert snapshot["running"] is False
        assert snapshot["diff_write_total"] == 1
        assert snapshot["update_log_entries"] == 1
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_get_ydoc_rejects_active_loop_without_leaking_coroutine() -> None:
    webspace_id = _webspace_id("sync-active-loop")
    try:
        with pytest.raises(RuntimeError, match="active event loop"):
            with get_ydoc(webspace_id, read_only=True):
                pass
        await asyncio.sleep(0)
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_async_get_ydoc_prefers_live_room_when_requested(monkeypatch) -> None:
    class _FakeStore:
        def __init__(self) -> None:
            self.start_calls = 0
            self.stop_calls = 0
            self.apply_updates_calls = 0
            self.write_updates: list[bytes] = []

        async def start(self) -> None:
            self.start_calls += 1

        def stop(self) -> None:
            self.stop_calls += 1

        async def apply_updates(self, ydoc) -> None:  # noqa: ARG002
            self.apply_updates_calls += 1

        async def current_state_vector(self) -> bytes | None:
            return None

        async def write_update(self, update: bytes, *, update_kind: str = "raw", notify: bool = True) -> bool:  # noqa: ARG002
            self.write_updates.append(bytes(update or b""))
            return True

    room_doc = Y.YDoc()
    fake_store = _FakeStore()
    room = SimpleNamespace(
        ydoc=room_doc,
        ystore=fake_store,
        _task_group=object(),
        _thread_id=threading.get_ident(),
        _loop=asyncio.get_running_loop(),
    )

    monkeypatch.setattr(ydoc_module, "get_ystore_for_webspace", lambda _webspace_id: fake_store)
    monkeypatch.setattr(ydoc_module, "_resolve_live_room", lambda _webspace_id: room)

    async with async_get_ydoc("live-room-fast-path", prefer_live_room=True) as ydoc:
        assert ydoc is room_doc
        with ydoc.begin_transaction() as txn:
            ydoc.get_map("ui").set(txn, "current_scenario", "infrascope")

    assert fake_store.start_calls == 0
    assert fake_store.stop_calls == 0
    assert fake_store.apply_updates_calls == 0
    assert len(fake_store.write_updates) == 1
    assert room_doc.get_map("ui").get("current_scenario") == "infrascope"


async def test_async_read_ydoc_prefers_live_room_without_store_replay(monkeypatch) -> None:
    class _FakeStore:
        async def start(self) -> None:
            raise AssertionError("ystore.start should not run on async_read_ydoc live-room path")

        def stop(self) -> None:
            raise AssertionError("ystore.stop should not run on async_read_ydoc live-room path")

        async def apply_updates(self, ydoc) -> None:  # noqa: ARG002
            raise AssertionError("ystore.apply_updates should not run on async_read_ydoc live-room path")

    room_doc = Y.YDoc()
    with room_doc.begin_transaction() as txn:
        room_doc.get_map("data").set(txn, "flag", True)
    room = SimpleNamespace(
        ydoc=room_doc,
        ystore=object(),
        _task_group=object(),
        _thread_id=threading.get_ident(),
        _loop=asyncio.get_running_loop(),
    )

    monkeypatch.setattr(ydoc_module, "get_ystore_for_webspace", lambda _webspace_id: _FakeStore())
    monkeypatch.setattr(ydoc_module, "_resolve_live_room", lambda _webspace_id: room)

    async with async_read_ydoc("live-room-read-only") as ydoc:
        assert ydoc is room_doc
        assert ydoc.get_map("data").get("flag") is True


async def test_mutate_live_room_invalidates_cached_current_scenario(monkeypatch) -> None:
    webspace_id = "live-room-cache-invalidation"
    room_doc = Y.YDoc()
    with room_doc.begin_transaction() as txn:
        room_doc.get_map("ui").set(txn, "current_scenario", "old_scenario")
    room = SimpleNamespace(
        ydoc=room_doc,
        ystore=object(),
        _task_group=object(),
        _thread_id=threading.get_ident(),
        _loop=asyncio.get_running_loop(),
    )

    monkeypatch.setattr(ydoc_module, "_resolve_live_room", lambda _webspace_id: room)
    ydoc_module.invalidate_live_map_value_cache()

    assert ydoc_module.try_read_live_map_value(webspace_id, "ui", "current_scenario") == (
        True,
        "old_scenario",
    )

    applied = ydoc_module.mutate_live_room(
        webspace_id,
        lambda ydoc, txn: ydoc.get_map("ui").set(txn, "current_scenario", "new_scenario"),
        root_names=["ui"],
        governed=True,
    )

    assert applied is True
    assert ydoc_module.try_read_live_map_value(webspace_id, "ui", "current_scenario") == (
        True,
        "new_scenario",
    )


async def test_submit_live_room_mutation_awaits_direct_transaction_diff(monkeypatch) -> None:
    webspace_id = "live-room-command-direct"
    room_doc = Y.YDoc()
    room = SimpleNamespace(
        ydoc=room_doc,
        ystore=object(),
        _task_group=object(),
        _thread_id=threading.get_ident(),
        _loop=asyncio.get_running_loop(),
    )
    marked: list[bytes] = []
    monkeypatch.setattr(ydoc_module, "_resolve_live_room", lambda _webspace_id: room)
    monkeypatch.setattr(
        ydoc_module,
        "mark_backend_room_update",
        lambda _webspace_id, update, **_kwargs: marked.append(bytes(update)),
    )

    def _unexpected_full_doc_encode(*_args, **_kwargs):
        raise AssertionError("live-room command should use the transaction diff")

    monkeypatch.setattr(ydoc_module.Y, "encode_state_vector", _unexpected_full_doc_encode)
    ydoc_module.reset_live_room_command_diagnostics()

    result = await ydoc_module.submit_live_room_mutation(
        webspace_id,
        lambda ydoc, txn: (
            ydoc.get_map("registry").set(txn, "revision", 1)
            or True
        ),
        root_names=["registry"],
        governed=True,
    )

    assert result["accepted"] is True
    assert result["applied"] is True
    assert result["changed"] is True
    assert result["mutator_result"] is True
    assert result["handoff"] == "direct"
    assert result["room_generation"] is not None
    assert result["encode_mode"] == "transaction_diff"
    assert result["update_bytes"] == len(marked[0])
    assert room_doc.get_map("registry").get("revision") == 1

    unchanged = await ydoc_module.submit_live_room_mutation(
        webspace_id,
        lambda _ydoc, _txn: False,
        root_names=["registry"],
        governed=True,
    )

    assert unchanged["accepted"] is True
    assert unchanged["applied"] is True
    assert unchanged["changed"] is False
    assert unchanged["mutator_result"] is False
    assert unchanged["room_generation"] == result["room_generation"]
    assert unchanged["reason"] == "unchanged"
    assert unchanged["update_bytes"] == 0
    assert len(marked) == 1
    diagnostics = ydoc_module.live_room_command_diagnostics_snapshot()
    assert diagnostics["submitted_total"] == 2
    assert diagnostics["applied_total"] == 1
    assert diagnostics["unchanged_total"] == 1
    assert diagnostics["direct_total"] == 2


async def test_submit_live_room_mutation_schedules_client_broadcast(monkeypatch) -> None:
    webspace_id = "live-room-command-broadcast"
    room_doc = Y.YDoc()
    scheduled: list[tuple[object, tuple[object, ...]]] = []

    class _TaskGroup:
        def start_soon(self, fn, *args) -> None:
            scheduled.append((fn, args))

    async def _tracked_client_send(_client, _message, _update_bytes) -> None:
        return None

    client = object()
    room = SimpleNamespace(
        ydoc=room_doc,
        ystore=object(),
        _task_group=_TaskGroup(),
        _thread_id=threading.get_ident(),
        _loop=asyncio.get_running_loop(),
        clients=[client],
        _tracked_client_send=_tracked_client_send,
    )
    monkeypatch.setattr(ydoc_module, "_resolve_live_room", lambda _webspace_id: room)
    monkeypatch.setattr(ydoc_module, "mark_backend_room_update", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        ydoc_module,
        "_create_yjs_update_message",
        lambda update: b"update:" + bytes(update or b""),
    )

    result = await ydoc_module.submit_live_room_mutation(
        webspace_id,
        lambda ydoc, txn: ydoc.get_map("registry").set(txn, "revision", 7),
        root_names=["registry"],
        governed=True,
    )

    assert result["applied"] is True
    assert result["changed"] is True
    assert result["direct_client_broadcast_clients"] == 1
    assert result["direct_client_broadcast_scheduled"] == 1
    assert result["direct_client_broadcast_bytes"] == result["update_bytes"]
    assert result["direct_client_broadcast_reason"] == "task_group"
    assert len(scheduled) == 1
    fn, args = scheduled[0]
    assert fn is _tracked_client_send
    assert args[0] is client
    assert args[1].startswith(b"update:")
    assert args[2] == result["update_bytes"]


async def test_submit_live_room_mutation_rejects_stale_room_generation(monkeypatch) -> None:
    webspace_id = "live-room-command-stale-generation"
    room_doc = Y.YDoc()
    room = SimpleNamespace(
        ydoc=room_doc,
        ystore=object(),
        _task_group=object(),
        _thread_id=threading.get_ident(),
        _loop=asyncio.get_running_loop(),
    )
    monkeypatch.setattr(ydoc_module, "_resolve_live_room", lambda _webspace_id: room)
    generation = ydoc_module.live_room_generation(webspace_id)
    assert isinstance(generation, int)
    mutated: list[bool] = []
    ydoc_module.reset_live_room_command_diagnostics()

    result = await ydoc_module.submit_live_room_mutation(
        webspace_id,
        lambda _ydoc, _txn: mutated.append(True),
        root_names=["registry"],
        governed=True,
        expected_room_generation=generation + 1,
    )

    assert result["accepted"] is False
    assert result["applied"] is False
    assert result["changed"] is False
    assert result["reason"] == "room_generation_changed"
    assert result["room_generation"] == generation
    assert result["expected_room_generation"] == generation + 1
    assert mutated == []
    diagnostics = ydoc_module.live_room_command_diagnostics_snapshot()
    assert diagnostics["submitted_total"] == 1
    assert diagnostics["rejected_total"] == 1


async def test_submit_live_room_mutation_hands_off_to_room_owner_loop(monkeypatch) -> None:
    webspace_id = "live-room-command-owner-loop"
    ready = threading.Event()
    shared: dict[str, object] = {}

    def _run_owner_loop() -> None:
        class _OwnerRoom:
            pass

        owner_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(owner_loop)
        room = _OwnerRoom()
        room.ydoc = Y.YDoc()
        room.ystore = object()
        room._task_group = object()
        room._thread_id = threading.get_ident()
        room._loop = owner_loop
        shared["loop"] = owner_loop
        shared["thread_id"] = threading.get_ident()
        shared["room"] = room
        ready.set()
        owner_loop.run_forever()
        shared.pop("room", None)
        del room
        owner_loop.close()

    owner_thread = threading.Thread(target=_run_owner_loop, name="test-yjs-room-owner")
    owner_thread.start()
    assert await asyncio.to_thread(ready.wait, 2.0)
    owner_loop = shared["loop"]
    mutation_threads: list[int] = []
    observed_revisions: list[int] = []
    monkeypatch.setattr(ydoc_module, "_resolve_live_room", lambda _webspace_id: shared["room"])
    monkeypatch.setattr(ydoc_module, "mark_backend_room_update", lambda *_args, **_kwargs: None)

    def _mutate(ydoc, txn) -> bool:
        mutation_threads.append(threading.get_ident())
        ydoc.get_map("registry").set(txn, "revision", 2)
        observed_revisions.append(ydoc.get_map("registry").get("revision"))
        return True

    try:
        result = await ydoc_module.submit_live_room_mutation(
            webspace_id,
            _mutate,
            root_names=["registry"],
            governed=True,
        )
        assert result["applied"] is True
        assert result["handoff"] == "owner_loop"
        assert mutation_threads == [shared["thread_id"]]
        assert observed_revisions == [2]
    finally:
        owner_loop.call_soon_threadsafe(owner_loop.stop)
        await asyncio.to_thread(owner_thread.join, 2.0)
    assert owner_thread.is_alive() is False


async def test_sync_live_map_snapshot_hands_read_to_owner_loop(monkeypatch) -> None:
    webspace_id = "live-room-read-owner-loop"
    ready = threading.Event()
    shared: dict[str, object] = {}

    def _run_owner_loop() -> None:
        class _OwnerRoom:
            pass

        owner_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(owner_loop)
        room = _OwnerRoom()
        room.ydoc = Y.YDoc()
        with room.ydoc.begin_transaction() as txn:
            room.ydoc.get_map("data").set(txn, "status", "ready")
            room.ydoc.get_map("data").set(txn, "unrelated", "unchanged")
        room.ystore = object()
        room._task_group = object()
        room._thread_id = threading.get_ident()
        room._loop = owner_loop
        shared["loop"] = owner_loop
        shared["room"] = room
        ready.set()
        owner_loop.run_forever()
        shared.pop("room", None)
        del room
        owner_loop.close()

    owner_thread = threading.Thread(target=_run_owner_loop, name="test-yjs-read-owner")
    owner_thread.start()
    assert await asyncio.to_thread(ready.wait, 2.0)
    owner_loop = shared["loop"]
    monkeypatch.setattr(ydoc_module, "_resolve_live_room", lambda _webspace_id: shared["room"])

    try:
        hit, maps = await asyncio.to_thread(
            ydoc_module.read_live_maps_snapshot_sync,
            webspace_id,
            ("data",),
        )
        assert hit is True
        assert maps == {"data": {"status": "ready", "unrelated": "unchanged"}}
        hit, narrow = await asyncio.to_thread(
            ydoc_module.read_live_maps_snapshot_sync,
            webspace_id,
            ("data",),
            keys_by_map={"data": ("status",)},
        )
        assert hit is True
        assert narrow == {"data": {"status": "ready"}}
        with pytest.raises(RuntimeError, match="requires_owner_handoff"):
            with get_ydoc(webspace_id, read_only=True):
                pass
    finally:
        owner_loop.call_soon_threadsafe(owner_loop.stop)
        await asyncio.to_thread(owner_thread.join, 2.0)
    assert owner_thread.is_alive() is False


async def test_submit_live_room_mutation_reports_pending_room(monkeypatch) -> None:
    monkeypatch.setattr(ydoc_module, "_resolve_live_room", lambda _webspace_id: None)
    ydoc_module.reset_live_room_command_diagnostics()

    result = await ydoc_module.submit_live_room_mutation(
        "live-room-command-pending",
        lambda _ydoc, _txn: True,
        root_names=["registry"],
        governed=True,
    )

    assert result["accepted"] is False
    assert result["applied"] is False
    assert result["reason"] == "room_not_ready"
    diagnostics = ydoc_module.live_room_command_diagnostics_snapshot()
    assert diagnostics["pending_room_total"] == 1


async def test_detached_ydoc_mutation_keeps_event_loop_responsive_and_thread_affine() -> None:
    webspace_id = _webspace_id("detached-responsive")
    caller_thread = threading.get_ident()
    worker_threads: list[int] = []
    ticks = 0
    ydoc_module.reset_detached_mutation_diagnostics()

    async def _ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.005)

    def _mutate(ydoc: Y.YDoc) -> str:
        worker_threads.append(threading.get_ident())
        threading.Event().wait(0.1)
        with ydoc.begin_transaction() as txn:
            ydoc.get_map("data").set(txn, "status", "ready")
        return "applied"

    ticker = asyncio.create_task(_ticker())
    try:
        result = await run_detached_ydoc_mutation(
            webspace_id,
            _mutate,
            load_mark_roots=["data"],
            governed=True,
            write_owner="skill:test",
        )
        assert result == "applied"
        assert worker_threads and worker_threads[0] != caller_thread
        assert ticks >= 5
        async with async_get_ydoc(webspace_id, read_only=True) as ydoc:
            assert ydoc.get_map("data").get("status") == "ready"
        diagnostics = ydoc_module.detached_mutation_diagnostics_snapshot()
        assert diagnostics["submitted_total"] == 1
        assert diagnostics["completed_total"] == 1
        assert diagnostics["failed_total"] == 0
        assert diagnostics["active_total"] == 0
        assert diagnostics["last_result"]["owner"] == "skill:test"
    finally:
        ticker.cancel()
        await asyncio.gather(ticker, return_exceptions=True)
        reset_ystore_for_webspace(webspace_id)


async def test_detached_ydoc_mutation_waits_for_started_worker_after_cancellation() -> None:
    webspace_id = _webspace_id("detached-cancel")
    worker_started = threading.Event()
    release_worker = threading.Event()
    ydoc_module.reset_detached_mutation_diagnostics()

    def _mutate(ydoc: Y.YDoc) -> None:
        worker_started.set()
        release_worker.wait(2.0)
        with ydoc.begin_transaction() as txn:
            ydoc.get_map("data").set(txn, "status", "persisted-after-cancel")

    task = asyncio.create_task(
        run_detached_ydoc_mutation(
            webspace_id,
            _mutate,
            load_mark_roots=["data"],
            governed=True,
        )
    )
    try:
        assert await asyncio.to_thread(worker_started.wait, 1.0)
        task.cancel()
        await asyncio.sleep(0.02)
        assert task.done() is False
        release_worker.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with async_get_ydoc(webspace_id, read_only=True) as ydoc:
            assert ydoc.get_map("data").get("status") == "persisted-after-cancel"
        diagnostics = ydoc_module.detached_mutation_diagnostics_snapshot()
        assert diagnostics["cancel_wait_total"] == 1
        assert diagnostics["completed_total"] == 1
        assert diagnostics["active_total"] == 0
        assert diagnostics["last_result"]["cancelled"] is True
    finally:
        release_worker.set()
        reset_ystore_for_webspace(webspace_id)


async def test_detached_ydoc_mutation_surfaces_flush_failure(monkeypatch) -> None:
    webspace_id = _webspace_id("detached-flush-failure")
    store = get_ystore_for_webspace(webspace_id)
    ydoc_module.reset_detached_mutation_diagnostics()

    async def _fail_write(*_args, **_kwargs) -> bool:
        raise OSError("disk full")

    monkeypatch.setattr(store, "write_update", _fail_write)

    def _mutate(ydoc: Y.YDoc) -> None:
        with ydoc.begin_transaction() as txn:
            ydoc.get_map("data").set(txn, "status", "must-fail")

    try:
        with pytest.raises(OSError, match="disk full"):
            await run_detached_ydoc_mutation(
                webspace_id,
                _mutate,
                load_mark_roots=["data"],
                governed=True,
            )
        diagnostics = ydoc_module.detached_mutation_diagnostics_snapshot()
        assert diagnostics["failed_total"] == 1
        assert diagnostics["completed_total"] == 0
        assert diagnostics["active_total"] == 0
        assert diagnostics["last_result"]["error"] == "OSError"
    finally:
        reset_ystore_for_webspace(webspace_id)


async def test_detached_ydoc_mutation_rejects_nested_native_return_value() -> None:
    webspace_id = _webspace_id("detached-native-return")
    try:
        with pytest.raises(TypeError, match="must not return or contain"):
            await run_detached_ydoc_mutation(
                webspace_id,
                lambda ydoc: {"nested": [ydoc]},
                governed=True,
            )
    finally:
        reset_ystore_for_webspace(webspace_id)
