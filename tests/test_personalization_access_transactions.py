import json
import multiprocessing
import os
import threading
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor

import pytest

from adaos.domain.personalization_access import Grant, Membership, ScopeRef, SessionKey, SubjectRef
from adaos.services.personalization_access import (
    PersonalizationAccessError, PersonalizationAccessService, PersonalizationAccessStore,
)


OWNER = SubjectRef("user", "owner")
READER = SubjectRef("user", "reader")
SCOPE = ScopeRef("skill", "sample")


def _grant(store):
    store.put_grant(Grant(grant_id="read", subject=READER, scope=SCOPE,
                          capabilities=("workspace.read",), issued_by=OWNER))


def test_stale_access_instance_cannot_restore_a_revoked_grant_by_writing_audit(tmp_path):
    path = tmp_path / "access.json"
    writer = PersonalizationAccessStore(path)
    _grant(writer)
    stale = PersonalizationAccessService(PersonalizationAccessStore(path), owner=OWNER)
    writer.update_grant("read", {"status": "revoked"})
    decision = stale.evaluate(actor=READER, action="workspace.read", scope=SCOPE)
    assert decision.decision == "deny"
    assert writer.get_grant("read")["status"] == "revoked"
    assert writer.list_audit(decision="deny")


def test_stale_access_instances_merge_distinct_writes_and_partial_updates(tmp_path):
    path = tmp_path / "access.json"
    first, second = PersonalizationAccessStore(path), PersonalizationAccessStore(path)
    _grant(first)
    second.put_user(READER)
    first.update_grant("read", {"status": "revoked"})
    second.update_grant("read", {"metadata": {"note": "not a regrant"}})
    assert first.get_user("reader")
    assert second.get_grant("read")["status"] == "revoked"
    assert first.get_grant("read")["metadata"]["note"] == "not a regrant"


@pytest.mark.parametrize("persisted", [False, True])
@pytest.mark.parametrize("caught_inside", [False, True])
def test_access_batch_rolls_back_failed_nested_operations(tmp_path, persisted, caught_inside):
    store = PersonalizationAccessStore(tmp_path / "access.json" if persisted else None)
    store.put_user(OWNER)
    before = store.snapshot()
    with pytest.raises((ValueError, PersonalizationAccessError)):
        with store.batch():
            store.put_user(READER)
            try:
                with store.batch():
                    store.put_user(SubjectRef("user", "another"))
                    raise ValueError("failed transaction")
            except ValueError:
                if not caught_inside:
                    raise
    assert store.snapshot() == before


def test_access_failed_persistence_does_not_leak_pending_facts(tmp_path, monkeypatch):
    store = PersonalizationAccessStore(tmp_path / "access.json")
    store.put_user(OWNER)
    before = store.snapshot()
    def fail():
        raise OSError("unavailable disk")
    monkeypatch.setattr(store, "_save_now", fail)
    with pytest.raises(OSError):
        store.put_user(READER)
    assert store.snapshot() == before


def test_live_access_diagnostics_count_only_changed_committed_input_families(tmp_path, monkeypatch):
    from adaos.services.policy.live_input_diagnostics import live_policy_input_commit_counts

    path = tmp_path / "access.json"
    store, other = PersonalizationAccessStore(path), PersonalizationAccessStore(path)
    session = SessionKey("private-session", "key", subject=READER)
    membership = Membership(READER, SCOPE, "guest", grant_id="private-membership")
    baseline = live_policy_input_commit_counts()
    with store.batch():
        other.put_session(session)
        other.put_membership(membership)
        assert live_policy_input_commit_counts() == baseline
    committed = live_policy_input_commit_counts()
    assert committed == {**baseline, "session_commit_total": baseline["session_commit_total"] + 1,
                         "membership_commit_total": baseline["membership_commit_total"] + 1}
    other.put_session(session)
    other.put_membership(membership)
    with store.batch():
        other.update_session(session.session_id, {"status": "revoked"})
        other.put_session(session)
    assert live_policy_input_commit_counts() == committed

    def fail():
        raise OSError("write failed")

    with monkeypatch.context() as failed:
        failed.setattr(store, "_save_now", fail)
        with pytest.raises(OSError, match="write failed"):
            store.delete_user_account(READER.id)
    assert store.get_session(session.session_id)["status"] == "active"
    assert live_policy_input_commit_counts() == committed
    store.delete_user_account(READER.id)
    assert live_policy_input_commit_counts() == {**committed, "session_commit_total": committed["session_commit_total"] + 1,
        "membership_commit_total": committed["membership_commit_total"] + 1}


@pytest.mark.parametrize("contents", ["{", "[]", '{"grants": []}'])
def test_corrupt_access_facts_are_not_replaced_with_empty_state(tmp_path, contents):
    path = tmp_path / "access.json"
    store = PersonalizationAccessStore(path)
    path.write_text(contents, encoding="utf-8")
    with pytest.raises(PersonalizationAccessError):
        store.put_user(OWNER)
    assert path.read_text(encoding="utf-8") == contents


def test_access_returns_detached_nested_records():
    store = PersonalizationAccessStore()
    returned = store.put_user(READER, metadata={"nested": {"value": 1}})
    returned["metadata"]["nested"]["value"] = 2
    snapshot = store.snapshot()
    snapshot["users"]["reader"]["metadata"]["nested"]["value"] = 3
    users_only = store.snapshot(buckets=("users",))
    assert set(users_only) == {"users"}
    users_only["users"]["reader"]["metadata"]["nested"]["value"] = 4
    assert store.get_user("reader")["metadata"]["nested"]["value"] == 1


def test_persisted_access_uses_compact_encoding_without_losing_unicode_or_audit(tmp_path):
    path = tmp_path / "access.json"
    store = PersonalizationAccessStore(path)
    store.put_user(READER, metadata={"label": "Семья", "nested": {"value": 1}})
    service = PersonalizationAccessService(store, owner=OWNER)
    service.evaluate(actor=READER, action="workspace.write", scope=SCOPE)
    encoded = path.read_text(encoding="utf-8")
    assert "\n" not in encoded
    assert "Семья" in encoded
    assert json.loads(encoded) == store.snapshot()
    reloaded = PersonalizationAccessStore(path)
    assert reloaded.get_user("reader")["metadata"]["label"] == "Семья"
    assert reloaded.list_audit(decision="deny")


def test_access_serializes_threads_on_one_instance(tmp_path):
    store = PersonalizationAccessStore(tmp_path / "access.json")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda index: store.put_user(SubjectRef("user", f"user-{index}")), range(24)))
    assert len(store.snapshot()["users"]) == 24


def test_nested_factories_join_the_same_path_transaction(tmp_path):
    path = tmp_path / "access.json"
    outer = PersonalizationAccessStore(path)
    _grant(outer)
    with outer.batch():
        outer.put_user(OWNER)
        inner = PersonalizationAccessStore(path)
        assert inner.get_user("owner")
        inner.update_grant("read", {"status": "revoked"})
        assert outer.get_grant("read")["status"] == "revoked"
        outer.put_user(READER)
    result = PersonalizationAccessStore(path).snapshot()
    assert set(result["users"]) == {"owner", "reader"}
    assert result["grants"]["read"]["status"] == "revoked"


def test_nested_policy_reads_reuse_the_held_filesystem_lock(tmp_path, monkeypatch):
    from adaos.services import personalization_access as module

    path = tmp_path / "access.json"
    store = PersonalizationAccessStore(path)
    _grant(store)
    original = module.mutation_lock
    acquisitions = []

    @contextmanager
    def counted_lock(target):
        acquisitions.append(target)
        with original(target):
            yield

    monkeypatch.setattr(module, "mutation_lock", counted_lock)
    with store.batch():
        for _ in range(172):
            assert store.get_grant("read")["status"] == "active"
        facade = PersonalizationAccessStore(path)
        assert facade.get_grant("read")["status"] == "active"
    assert len(acquisitions) == 1
    # A later committed read observes the file generation, not the writer lock.
    assert store.get_grant("read")["status"] == "active"
    assert len(acquisitions) == 1
    store.update_grant("read", {"status": "revoked"})
    assert len(acquisitions) == 2


def test_realtime_read_does_not_wait_for_staged_access_writer(tmp_path):
    path = tmp_path / "access.json"
    writer = PersonalizationAccessStore(path)
    _grant(writer)
    reader = PersonalizationAccessStore(path)
    staged, commit = threading.Event(), threading.Event()

    def revoke():
        with writer.batch():
            writer.update_grant("read", {"status": "revoked"})
            assert writer.get_grant("read")["status"] == "revoked"
            staged.set()
            assert commit.wait(5)

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(revoke)
        assert staged.wait(2)
        try:
            with reader.read_batch():
                assert reader.get_grant("read")["status"] == "active"
                # Another facade joins exactly this committed observation.
                assert PersonalizationAccessStore(path).get_grant("read")["status"] == "active"
                commit.set()
                pending.result(timeout=2)
                assert reader.get_grant("read")["status"] == "active"
            assert reader.get_grant("read")["status"] == "revoked"
        finally:
            commit.set()


def test_access_snapshot_is_not_mutable_or_reusable_after_commit(tmp_path):
    path = tmp_path / "access.json"
    store = PersonalizationAccessStore(path)
    _grant(store)
    with store.read_batch():
        record = store.get_grant("read")
        record["status"] = "revoked"
        assert store.get_grant("read")["status"] == "active"
        with pytest.raises(PersonalizationAccessError, match="cannot mutate"):
            PersonalizationAccessStore(path).update_grant("read", {"status": "revoked"})
    store.update_grant("read", {"status": "revoked"})
    assert store.get_grant("read")["status"] == "revoked"
    path.write_text("{", encoding="utf-8")
    with pytest.raises(PersonalizationAccessError):
        store.get_grant("read")


def test_atomic_replace_invalidates_same_size_same_mtime_snapshot(tmp_path):
    path = tmp_path / "access.json"
    store = PersonalizationAccessStore(path)
    _grant(store)
    assert store.get_grant("read")["status"] == "active"
    original = path.stat()
    payload = path.read_bytes()
    replacement = tmp_path / "next.json"
    replacement.write_bytes(payload.replace(b'"status":"active"', b'"status":"denied"'))
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    replacement.replace(path)
    assert path.stat().st_size == original.st_size
    assert store.get_grant("read")["status"] == "denied"


def test_nested_factory_failure_rolls_back_the_outer_transaction(tmp_path):
    path = tmp_path / "access.json"
    outer = PersonalizationAccessStore(path)
    outer.put_user(OWNER)
    with pytest.raises(PersonalizationAccessError, match="aborted"):
        with outer.batch():
            inner = PersonalizationAccessStore(path)
            try:
                with inner.batch():
                    inner.put_user(READER)
                    raise ValueError("nested operation failed")
            except ValueError:
                pass
    assert set(outer.snapshot()["users"]) == {"owner"}


def _process_writer(path, ready, start, prefix):
    store = PersonalizationAccessStore(path)
    ready.put(prefix)
    if not start.wait(30):
        raise RuntimeError("parent did not release the test barrier")
    for index in range(8):
        store.put_user(SubjectRef("user", f"{prefix}-{index}"))


def test_access_serializes_processes_without_restoring_revoked_facts(tmp_path):
    path = tmp_path / "access.json"
    parent = PersonalizationAccessStore(path)
    _grant(parent)
    context = multiprocessing.get_context("spawn")
    ready, start = context.Queue(), context.Event()
    children = [context.Process(target=_process_writer, args=(path, ready, start, prefix)) for prefix in ("a", "b")]
    try:
        for child in children:
            child.start()
        assert {ready.get(timeout=30), ready.get(timeout=30)} == {"a", "b"}
        parent.update_grant("read", {"status": "revoked"})
        start.set()
        for child in children:
            child.join(timeout=30)
            assert child.exitcode == 0
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join(timeout=5)
        ready.close()
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert len(persisted["users"]) == 16
    assert persisted["grants"]["read"]["status"] == "revoked"
