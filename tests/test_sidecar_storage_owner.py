"""The actual native index and authenticated storage owner, not a mock engine."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
import uuid

import duckdb
import httpx
import psutil
import pytest

from adaos.apps.storage_owner import OwnerServer, offline_import_admitted
from adaos.apps.supervisor_runtime.storage_owner import StorageOwnerController
from adaos.services.continuation_observation import install_journal
from adaos.services.operation_registry import OperationRegistry, PAGE_SIZE
from adaos.services.storage.duckdb_operation_registry import DuckDBOperationRegistry, write_authority
from adaos.services.storage.owner_protocol import (
    ENABLE_ENV, STATE_ENV, OPERATIONS_PATH, HEALTH_PATH, StorageOperationRegistry, StorageOwnerUnavailable,
    atomic_json, binding_path, index_path, read_endpoint,
)

NODE = "hub:storage-fixture"
SUBNET = "sn_storage_fixture"
TOKEN = "isolated-storage-test-token"
INSTANCE = "runtime-fixture-1"
ROOT = Path(__file__).resolve().parents[1]


def event(revision, *, node=NODE, operation="update.1", status="running"):
    return {"node_id": node, "operation_id": operation, "kind": "automatic_update",
            "status": status, "revision": revision, "webspace_id": "desktop",
            "started_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-01T10:01:00Z"}


def put(registry, *rows):
    with registry.connect() as db, db:
        registry.begin_write(db)
        for row in rows:
            registry.store(db, row)


def exchange(member, hub):
    member.acknowledge(hub.node_id, hub.respond(member.node_id, member.request(hub.node_id)))


def admit(state, instance=INSTANCE, *, ready=True, age=0):
    atomic_json(state / "supervisor" / "realtime-binding.json", {
        "schema": "adaos.realtime.active-binding.v1", "transition_role": "active",
        "runtime_instance_id": instance, "runtime_host": "127.0.0.1", "runtime_port": 18777,
        "ready": ready, "serving_state": "ready" if ready else "recovering",
        "authority_state": "verified", "shared_state_write_authorized": ready,
        "observed_at": time.time() - age,
    })


def stopped(state):
    atomic_json(state / "supervisor" / "operator-stop.json", {
        "schema": "adaos.supervisor.operator_stop.v1", "state": "confirmed",
        "base_dir": str(state.parent.resolve()), "node_id": NODE, "subnet_id": SUBNET,
    })
    admit(state, ready=False)


def test_transient_binding_read_is_retried_but_other_runtime_is_never_admitted(tmp_path, monkeypatch):
    from adaos.apps import storage_owner
    with OwnerServer(SimpleNamespace(state=tmp_path), TOKEN, uuid.uuid4().hex) as server:
        observations = iter([None, {"runtime_instance_id": INSTANCE}])
        monkeypatch.setattr(storage_owner, "read_active_binding", lambda path: next(observations))
        server.require_runtime(INSTANCE)
        observations = iter([{"runtime_instance_id": "another-active-core"}, {"runtime_instance_id": INSTANCE}])
        with pytest.raises(StorageOwnerUnavailable, match="runtime_not_admitted"):
            server.require_runtime(INSTANCE)
        # A mismatch was not retried into the next binding.
        assert next(observations)["runtime_instance_id"] == INSTANCE


def test_parallel_binding_checks_do_not_hold_overlapping_receipt_handles(tmp_path, monkeypatch):
    from adaos.apps import storage_owner
    active = 0
    max_active = 0
    calls = 0
    guard = threading.Lock()
    def observed(path):
        nonlocal active, max_active, calls
        with guard:
            active += 1
            calls += 1
            max_active = max(max_active, active)
        time.sleep(0.002)
        with guard:
            active -= 1
        return {"runtime_instance_id": INSTANCE}
    monkeypatch.setattr(storage_owner, "read_active_binding", observed)
    with OwnerServer(SimpleNamespace(state=tmp_path), TOKEN, uuid.uuid4().hex) as server:
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: server.require_runtime(INSTANCE), range(40)))
    assert max_active == 1 and calls == 40  # no cached admission


def test_offline_native_import_preserves_heads_history_epochs_and_next_sequence(tmp_path):
    assert duckdb.__version__ == "2.0.1"
    state = tmp_path / "state"
    legacy = OperationRegistry(state, SUBNET, NODE)
    member = OperationRegistry(tmp_path / "member", SUBNET, "member-a")
    put(legacy, *(event(2**32 + i) for i in range(PAGE_SIZE + 3)))
    put(member, event(1, node="member-a", operation="install.1"))
    exchange(member, legacy)
    exchange(member, legacy)
    before = legacy.snapshot(), legacy.history(NODE, "update.1", limit=100), legacy.request("member-a")
    with legacy.connect() as db, db:
        db.execute("UPDATE sqlite_sequence SET seq=1000 WHERE name='operations'")
    with pytest.raises(StorageOwnerUnavailable, match="offline_import_required"):
        DuckDBOperationRegistry(state, SUBNET, NODE)
    archive = legacy.path.read_bytes()
    with closing(DuckDBOperationRegistry(state, SUBNET, NODE, allow_legacy_import=True)) as native:
        assert (native.snapshot(), native.history(NODE, "update.1", limit=100), native.request("member-a")) == before
        put(native, event(2**32 + 100, status="completed"))
        assert native.snapshot()["revision"] == 1001
        assert native.snapshot()["items"][0]["status"] == "running"  # other member's active operation
        assert native.history(NODE, "update.1")[-1] == before[1][49]
        exchange(member, native)
        assert member.history(NODE, "update.1", after_revision=2**32 + 66)[-1]["status"] == "completed"
    assert legacy.path.read_bytes() == archive
    assert binding_path(state, SUBNET).is_file()
    with pytest.raises(StorageOwnerUnavailable, match="legacy_backend_retired"):
        legacy.snapshot()
    with closing(DuckDBOperationRegistry(state, SUBNET, NODE)) as reopened:
        assert reopened.snapshot()["revision"] == 1001


def test_corrupt_import_is_not_selected_and_incomplete_publication_never_falls_back(tmp_path):
    legacy = OperationRegistry(tmp_path, SUBNET, NODE)
    put(legacy, event(1))
    with legacy.connect() as db, db:
        db.execute("UPDATE heads SET seq=999")
    with pytest.raises(StorageOwnerUnavailable, match="head_mismatch"):
        DuckDBOperationRegistry(tmp_path, SUBNET, NODE, allow_legacy_import=True)
    assert not binding_path(tmp_path, SUBNET).exists()
    final_path = index_path(tmp_path, SUBNET)
    assert not final_path.exists()
    final_path.write_bytes(b"incomplete prepared database")
    with pytest.raises(StorageOwnerUnavailable, match="uncommitted_preparation"):
        DuckDBOperationRegistry(tmp_path, SUBNET, NODE, allow_legacy_import=True)
    with pytest.raises(StorageOwnerUnavailable, match="legacy_backend_retired"):
        legacy.snapshot()


def test_project_real_journals_and_replicate_across_sqlite_and_duckdb(tmp_path):
    state = tmp_path / "state"
    journal = state / "applications" / "operation_events"
    journal.mkdir(parents=True)
    for seq, status in enumerate(("applying", "succeeded"), 1):
        operation = {"schema": "adaos.application.development_operation.v1", "operation_id": "publish.1",
                     "application_id": "applications", "action": "publish_to_registry", "subnet_ref": "subnet:" + SUBNET,
                     "revision": seq, "status": status, "intent": {}, "stage": "publishing",
                     "created_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-01T11:00:00Z"}
        (journal / f"{seq:020d}.json").write_text(json.dumps({"sequence": seq, "operation": operation}))
    path = state / "tool-continuations.sqlite3"
    with closing(sqlite3.connect(path)) as source, source:
        source.execute("CREATE TABLE continuations(id TEXT PRIMARY KEY,status TEXT,attempts INTEGER)")
        install_journal(source)
        source.execute("INSERT INTO continuations VALUES ('continuation.1','armed',0)")
        source.execute("INSERT INTO observation_scopes(id,node,subnet,webspace) VALUES (?,?,?,?)",
                       ("continuation.1", NODE, SUBNET, "desktop"))
        source.execute("UPDATE continuations SET status='completed' WHERE id='continuation.1'")
    atomic_json(state / "supervisor" / "update_attempt.json", {
        "authority": "supervisor", "accepted": True, "action": "update", "state": "completed",
        "source_policy": {"confirmed": True, "hub_id": SUBNET}, "requested_at": 100,
        "updated_at": 200, "target_version": "1.2.3",
    })
    with closing(DuckDBOperationRegistry(state, SUBNET, NODE)) as native:
        assert native.project_application_events(limit=1) == 1
        assert native.project_application_events() == 1
        assert native.project_application_events() == 0
        assert native.project_continuation_events(path) == 2
        assert native.project_continuation_events(path) == 0
        stamp, count = native.project_core_update_events(None)
        assert count == 1 and native.project_core_update_events(stamp) == (stamp, 0)
        replica = OperationRegistry(tmp_path / "replica", SUBNET, "hub")
        exchange(native, replica)
        assert [(x["kind"], x["status"]) for x in native.snapshot()["items"]] == [
            (x["kind"], x["status"]) for x in replica.snapshot()["items"]]
        assert {x["kind"] for x in replica.snapshot()["items"]} == {"publish_stable", "continuation", "core_update"}
        assert [x["status"] for x in replica.history(NODE, "publish.1")] == ["running", "completed"]
        assert [x["status"] for x in native.history(NODE, "continuation.1")] == ["queued", "completed"]


def test_owner_domain_cursor_never_skips_concurrent_commits_or_revoked_transaction(tmp_path):
    with closing(DuckDBOperationRegistry(tmp_path, SUBNET, NODE)) as native:
        def write(n):
            peer = f"peer-{n}"
            page = {"epoch": uuid.uuid4().hex, "start": 0, "seq": 3,
                    "rows": [event(i, node=peer) for i in range(1, 4)]}
            return native.respond(peer, {"seen": {"epoch": "", "seq": 0}, "page": page})

        def read(_):
            return native.snapshot(limit=20)["revision"]

        with ThreadPoolExecutor(max_workers=4) as workers:
            futures = [workers.submit(write, n) for n in range(4)]
            readers = [workers.submit(read, n) for n in range(6)]
            assert all(f.result()["accepted"]["seq"] == 3 for f in futures)
            assert all(f.result() in {0, 3, 6, 9, 12} for f in readers)
        assert native.snapshot()["revision"] == 12
        calls = 0
        def revoked():
            nonlocal calls
            calls += 1
            if calls > 1:
                raise StorageOwnerUnavailable("storage_owner_runtime_not_admitted")
        with pytest.raises(StorageOwnerUnavailable), write_authority(revoked):
            put(native, event(1))
        assert native.snapshot()["revision"] == 12
        with pytest.raises(ValueError), native.connect() as db, db:
            native.store(db, event(1, node="peer-0", status="completed"))
        assert native.snapshot()["revision"] == 12


def test_batch_replay_deduplicates_and_preserves_newest_head(tmp_path):
    with closing(DuckDBOperationRegistry(tmp_path, SUBNET, NODE)) as registry:
        peer = "member-order"
        epoch = uuid.uuid4().hex
        def reply(start, rows):
            return registry.respond(peer, {"seen": {"epoch": "", "seq": 0},
                "page": {"epoch": epoch, "start": start, "seq": start + len(rows), "rows": rows}})
        newest = event(9, node=peer, status="completed")
        page = [newest, event(2, node=peer), newest, event(7, node=peer)]
        assert reply(0, page)["accepted"]["seq"] == 4
        assert reply(0, page)["accepted"]["seq"] == 4
        assert registry.snapshot()["revision"] == 3
        assert registry.snapshot()["items"] == [newest]
        assert [r["revision"] for r in registry.history(peer, "update.1")] == [2, 7, 9]
        with pytest.raises(ValueError, match="conflicts"):
            reply(4, [event(10, node=peer), {**newest, "status": "failed"}])
        assert registry.snapshot()["revision"] == 3
        assert reply(4, [event(10, node=peer)])["accepted"]["seq"] == 5


def test_source_file_wait_does_not_hold_native_domain_writer(tmp_path, monkeypatch):
    path = tmp_path / "applications" / "operation_events" / "00000000000000000001.json"
    atomic_json(path, {"sequence": 1, "operation": {
        "schema": "adaos.application.development_operation.v1", "operation_id": "publish.wait",
        "application_id": "applications", "action": "publish_to_registry", "subnet_ref": "subnet:" + SUBNET,
        "revision": 1, "status": "applying", "intent": {},
        "created_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-01T11:00:00Z",
    }})
    started, release = threading.Event(), threading.Event()
    original = Path.read_bytes
    def delayed_read(candidate):
        if candidate == path:
            started.set()
            assert release.wait(5)
        return original(candidate)
    monkeypatch.setattr(Path, "read_bytes", delayed_read)
    with closing(DuckDBOperationRegistry(tmp_path, SUBNET, NODE)) as registry:
        with ThreadPoolExecutor(max_workers=2) as pool:
            projection = pool.submit(registry.project_application_events)
            try:
                assert started.wait(3)
                # A peer can commit while the immutable source file is still
                # being read; neither a read connection nor writer lock is held.
                put(registry, event(1, node="peer-other"))
                assert registry.snapshot()["revision"] == 1
            finally:
                release.set()
            assert projection.result() == 1
        assert registry.snapshot()["revision"] == 2


@pytest.mark.asyncio
async def test_successor_waits_for_previous_storage_process_to_drain(tmp_path, monkeypatch):
    monkeypatch.setenv(ENABLE_ENV, "1")
    first = StorageOwnerController(tmp_path, NODE, SUBNET, TOKEN, source_root=ROOT)
    second = StorageOwnerController(tmp_path, NODE, SUBNET, TOKEN, source_root=ROOT)
    pending = None
    try:
        await first.start()
        original = first.status()["generation"]
        pending = asyncio.create_task(second.start(handoff_wait_s=8))
        await asyncio.sleep(0.5)
        assert first.status()["ready"]
        await first.stop()
        assert await pending
        assert second.status()["ready"] and second.status()["generation"] != original
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await first.stop()
        await second.stop()


@pytest.mark.asyncio
async def test_real_owner_lease_renewal_under_parallel_reads(tmp_path, monkeypatch):
    monkeypatch.setenv(ENABLE_ENV, "1")
    controller = StorageOwnerController(tmp_path, NODE, SUBNET, TOKEN, source_root=ROOT)
    renew_stop = threading.Event()
    renew_errors = []
    renewals = []
    def renew():
        while not renew_stop.wait(0.025):
            try:
                admit(tmp_path)
                renewals.append(time.monotonic())
            except Exception as exc:
                renew_errors.append(type(exc).__name__)
                break
    worker = None
    try:
        await controller.start()
        admit(tmp_path)
        worker = threading.Thread(target=renew, daemon=True)
        worker.start()
        with closing(StorageOperationRegistry(tmp_path, SUBNET, NODE, token=TOKEN, instance=INSTANCE)) as client:
            def reads():
                with ThreadPoolExecutor(max_workers=4) as pool:
                    return list(pool.map(lambda _: client.snapshot(limit=1)["revision"], range(200)))
            assert await asyncio.to_thread(reads) == [0] * 200
        assert renewals and not renew_errors
    finally:
        renew_stop.set()
        if worker is not None:
            await asyncio.to_thread(worker.join, 3)
        await controller.stop()


@pytest.mark.asyncio
async def test_real_process_admission_recovery_and_durable_binding(tmp_path, monkeypatch):
    state = tmp_path / "state"
    legacy = OperationRegistry(state, SUBNET, NODE)
    put(legacy, event(1))
    monkeypatch.setenv(ENABLE_ENV, "1")
    controller = StorageOwnerController(state, NODE, SUBNET, TOKEN, source_root=ROOT)
    client = StorageOperationRegistry(state, SUBNET, NODE, token=TOKEN, instance=INSTANCE)
    next_client = StorageOperationRegistry(state, SUBNET, NODE, token=TOKEN, instance="runtime-fixture-2")
    try:
        with pytest.raises(StorageOwnerUnavailable):
            await controller.start(allow_legacy_import=True)  # no positive stop proof
        assert not binding_path(state, SUBNET).exists()
        stopped(state)
        assert offline_import_admitted(state, NODE, SUBNET)
        assert await controller.start(allow_legacy_import=True)
        admit(state)
        original = controller.status()
        assert original["ready"] and client.snapshot()["items"] == [event(1)]
        atomic_json(state / "applications" / "operation_events" / "00000000000000000001.json", {
            "sequence": 1, "operation": {
                "schema": "adaos.application.development_operation.v1", "operation_id": "publish.worker",
                "application_id": "applications", "action": "publish_to_registry", "subnet_ref": "subnet:" + SUBNET,
                "revision": 1, "status": "applying", "intent": {}, "stage": "publishing",
                "created_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-01T11:00:00Z",
            },
        })
        assert client.project_application_events() == 1
        assert client.history(NODE, "publish.worker")[0]["status"] == "running"
        assert not await controller.start()
        receipt = read_endpoint(state, node_id=NODE, subnet_id=SUBNET)
        base = f"http://127.0.0.1:{receipt['port']}"
        headers = {"X-AdaOS-Token": TOKEN, "X-AdaOS-Storage-Generation": receipt["generation"],
                   "X-AdaOS-Runtime-Instance": INSTANCE}
        with httpx.Client(trust_env=False, timeout=2) as http:
            assert http.get(base + HEALTH_PATH).status_code == 403
            assert http.post(base + OPERATIONS_PATH, headers=headers,
                             json={"operation": "sql", "arguments": {}}).status_code == 400
            assert http.post(base + OPERATIONS_PATH, headers=headers,
                             json={"operation": "project_continuations", "arguments": {"limit": 64, "path": "other"}}).status_code == 400
        # No second process may open the database or replace the listener.
        competing = StorageOwnerController(state, NODE, SUBNET, TOKEN, source_root=ROOT)
        try:
            with pytest.raises(StorageOwnerUnavailable):
                await competing.start()
        finally:
            await competing.stop()
        assert controller.status()["generation"] == original["generation"]
        admit(state, age=9)
        with pytest.raises(StorageOwnerUnavailable, match="runtime_not_admitted"):
            client.snapshot()
        admit(state, "runtime-fixture-2")
        with pytest.raises(StorageOwnerUnavailable, match="runtime_not_admitted"):
            client.snapshot()
        assert next_client.history(NODE, "update.1") == [event(1)]
        assert controller.status()["generation"] == original["generation"]
        peer = OperationRegistry(tmp_path / "peer", SUBNET, "member-a")
        put(peer, event(1, node="member-a", operation="install.1"))
        peer.acknowledge(NODE, next_client.respond("member-a", peer.request(NODE)))
        # Terminate only the exact fixture process to test crash recovery.
        psutil.Process(original["pid"]).kill()
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            current = controller.status()
            if current["ready"] and current["generation"] != original["generation"]:
                break
            await asyncio.sleep(0.1)
        else:
            pytest.fail(f"storage recovery did not converge: {controller.status()}")
        admit(state, "runtime-fixture-2")
        assert next_client.snapshot()["revision"] == 3
        assert next_client.history("member-a", "install.1") == [event(1, node="member-a", operation="install.1")]
        await controller.stop()
        assert not controller.status()["ready"]
        with pytest.raises(StorageOwnerUnavailable):
            next_client.snapshot()
        monkeypatch.delenv(ENABLE_ENV)
        # The persisted selection survives reboot/shell environment changes.
        controller = StorageOwnerController(state, NODE, SUBNET, TOKEN, source_root=ROOT)
        assert controller.configured
        assert await controller.start()
        env = {}
        controller.runtime_environment(env)
        for key, value in {**env, "ADAOS_RUNTIME_INSTANCE_ID": "runtime-fixture-2", "ADAOS_TOKEN": TOKEN}.items():
            monkeypatch.setenv(key, value)
        admit(state, "runtime-fixture-2")
        ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: state),
                              config=SimpleNamespace(subnet_id=SUBNET, node_id=NODE))
        facade = OperationRegistry.from_context(ctx)
        assert isinstance(facade, StorageOperationRegistry)
        assert facade.snapshot()["revision"] == 3
        monkeypatch.setenv(ENABLE_ENV, "0")
        assert OperationRegistry.from_context(ctx).snapshot()["revision"] == 3
        # An isolated Trial's private scratch state does not become a shared writer.
        ctx.paths.state_dir = lambda: tmp_path / "trial"
        assert type(OperationRegistry.from_context(ctx)) is OperationRegistry
        monkeypatch.delenv(STATE_ENV)
        monkeypatch.setenv(ENABLE_ENV, "1")
        with pytest.raises(StorageOwnerUnavailable, match="supervisor_scope"):
            OperationRegistry.from_context(ctx)
    finally:
        client.close()
        next_client.close()
        await controller.stop()
