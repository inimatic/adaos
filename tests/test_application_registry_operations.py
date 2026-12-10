from dataclasses import replace
import sqlite3

import pytest

from adaos.domain.application import ApplicationOperation
from adaos.domain.application_access import canonical_payload_digest
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications import registry_operations
from adaos.services.applications.store import ApplicationStore
from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
from test_application_registry_navigation import application


def operation(identity, *, app_id="sample", day=1, status="planned"):
    plan = {"action": "accept_stable", "release_digest": "sha256:" + "a" * 64}
    return ApplicationOperation(
        operation_id=identity, application_id=app_id, kind="promote_stable",
        status=status, actor_ref="user:owner", subnet_ref="subnet:publisher",
        plan_digest=canonical_payload_digest(plan), idempotency_key="test:" + identity,
        expected_revision=0, revision=1, plan=plan,
        created_at=f"2026-12-{day:02d}T00:00:00+00:00",
    )


@pytest.fixture
def operations(tmp_path):
    store = ApplicationStore(tmp_path)
    registry = ApplicationRegistryProjection(tmp_path)
    for app_id in ("sample", "other"):
        store.save_application(application(app_id), expected_revision=0)
    old = operation("old", day=1)
    current = operation("current", day=2)
    other = operation("other", app_id="other", day=3)
    for value in (old, current, other):
        store.put_operation(value)
    registry.navigation.rebuild(store)
    assert registry.navigation.work_state() == "operations_unprepared"
    receipt = registry.navigation.rebuild_operations(store)
    assert receipt["operations_examined"] == 3
    assert receipt["latest_operations"] == 2
    assert registry.navigation.diagnostics()["current_operation_records"] == 3
    return store, registry.navigation, old, current


def test_scope_latest_operation_without_historical_walk(operations, monkeypatch):
    store, projection, old, current = operations
    monkeypatch.setattr(store, "_operation_summaries", lambda: pytest.fail("indexed operation view scanned history"))
    assert [item["operation_id"] for item in store.latest_operation_summaries("sample")] == ["current"]
    assert [item["operation_id"] for item in store.latest_operation_summaries(application_ids=("other",))] == ["other"]
    assert store.latest_operation_summaries(application_ids=()) == ()
    assert store.latest_application_operation("sample", require_addressed=True) == current
    before = projection.diagnostics()
    store.save_operation(replace(old, revision=2, status="succeeded"), expected_revision=1)
    assert store.latest_operation_summaries("sample")[0]["operation_id"] == current.operation_id
    after = projection.diagnostics()
    assert after["generation"] == before["generation"]
    assert after["operation_generation"] > before["operation_generation"]


def test_committed_operation_status_remains_observable_when_index_apply_fails(operations, monkeypatch):
    store, projection, _, current = operations
    failed = replace(current, revision=2, status="failed", recovery_reason="Needs exact diagnosis")
    with monkeypatch.context() as patch:
        patch.setattr(registry_operations, "apply_operation_summary",
                      lambda *args: (_ for _ in ()).throw(sqlite3.OperationalError("projection failed")))
        assert store.save_operation(failed, expected_revision=1) == failed
    monkeypatch.setattr(store, "_operation_summaries", lambda: pytest.fail("pending operation fallback scanned history"))
    observed = store.latest_operation_summaries("sample")[0]
    assert observed["status"] == "failed"
    assert observed["revision"] == 2
    assert observed["recovery_reason"] == "Needs exact diagnosis"
    assert store.latest_application_operation("sample", require_addressed=True) == failed
    assert store.latest_application_operation("sample", action=current.plan["action"],
        release_digest=current.plan["release_digest"], require_addressed=True) == failed
    assert projection.diagnostics()["pending_intents"] == 1
    # Rebuilding navigation must not consume an unrelated operation intent.
    projection.rebuild(store)
    assert projection.diagnostics()["pending_intents"] == 1
    assert projection.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    assert store.latest_operation_summaries("sample")[0] == observed
    assert store.latest_application_operation("sample", require_addressed=True) == failed


def test_before_effect_operation_intent_is_not_an_accepted_operation(operations):
    store, projection, _, current = operations
    proposed = operation("not_committed", day=4)
    projection.begin_operation(proposed)
    assert store.latest_operation_summaries("sample")[0]["operation_id"] == current.operation_id
    assert store.latest_application_operation("sample", require_addressed=True) == current
    assert projection.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    assert store.latest_operation_summaries("sample")[0]["operation_id"] == current.operation_id
    assert projection.diagnostics()["pending_intents"] == 0


def test_exact_release_latest_is_not_the_unrelated_newer_application_operation(operations, monkeypatch):
    store, projection, old, current = operations
    action, digest = current.plan["action"], current.plan["release_digest"]
    new_plan = {"action": "another_action", "release_digest": "sha256:" + "b" * 64}
    newer = replace(operation("newer", day=4), plan=new_plan, plan_digest=canonical_payload_digest(new_plan))
    store.put_operation(newer)
    monkeypatch.setattr(store, "_operation_summaries", lambda: pytest.fail("current owner lookup scanned history"))
    assert store.latest_application_operation("sample", require_addressed=True) == newer
    assert store.latest_application_operation("sample", action=action, release_digest=digest, require_addressed=True) == current
    assert store.latest_application_operation("sample", action="unmatched", release_digest=digest, require_addressed=True) is None

    # If a pending exact record changed its filter membership, the old
    # scalar index cannot hide the next actual matching operation.
    moved = replace(current, revision=2, plan=new_plan, plan_digest=canonical_payload_digest(new_plan))
    with monkeypatch.context() as patch:
        patch.setattr(registry_operations, "apply_operation_summary",
                      lambda *args: (_ for _ in ()).throw(sqlite3.OperationalError("projection failed")))
        store.save_operation(moved, expected_revision=1)
    assert store.latest_application_operation("sample", action=action, release_digest=digest, require_addressed=True) == old
    assert projection.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    assert store.latest_application_operation("sample", action=action, release_digest=digest, require_addressed=True) == old


def test_latest_operation_rechecks_relevant_relation_and_not_unrelated_updates(operations, monkeypatch):
    store, projection, _, current = operations
    original = store.get_operation
    additions = [operation("other-later", app_id="other", day=5), operation("sample-later", day=6)]
    def changed(operation_id):
        result = original(operation_id)
        store.put_operation(additions.pop(0))
        return result
    monkeypatch.setattr(store, "get_operation", changed)
    assert store.latest_application_operation("sample", require_addressed=True) == current
    with pytest.raises(NavigationProjectionUnavailable, match="operation_membership_changed"):
        store.latest_application_operation("sample", require_addressed=True)


def test_previously_committed_pending_operation_source_cannot_be_reported_absent(operations):
    store, projection, old, current = operations
    projection.begin_operation(replace(old, revision=2))
    store._current_path("operations", old.operation_id).unlink()
    with pytest.raises(NavigationProjectionUnavailable, match="operation_source_unavailable"):
        store.latest_application_operation("sample", require_addressed=True)
    assert projection.recover_pending(store, older_than_seconds=0)["pending"] == 1


def test_unprepared_latest_operation_is_not_authoritative_absence(operations, monkeypatch):
    store, projection, _, current = operations
    with projection._write() as con:
        con.execute("UPDATE application_navigation_state SET operations_ready=0 WHERE singleton=1")
    monkeypatch.setattr(store, "_operation_summaries", lambda: pytest.fail("serving operation lookup scanned history"))
    with pytest.raises(NavigationProjectionUnavailable, match="operation_profile_unprepared"):
        store.latest_application_operation("sample", require_addressed=True)
    projection.rebuild_operations(store)
    assert store.latest_application_operation("sample", require_addressed=True) == current


def test_prepared_filtered_records_and_latest_per_application_expand_only_matches(operations, monkeypatch):
    store, projection, old, current = operations
    a = replace(old, revision=2, status="unknown")
    b = replace(current, revision=2, status="failed")
    # Preserve the actual original immutable operation times/ids.
    c = replace(store.get_operation("other"), revision=2, status="unknown")
    for value in (a, b, c):
        store.save_operation(value, expected_revision=1)
    monkeypatch.setattr(store, "_operation_summaries", lambda: pytest.fail("prepared filter scanned history"))
    expanded = []
    original = store.get_operation
    def read(operation_id):
        expanded.append(operation_id)
        return original(operation_id)
    monkeypatch.setattr(store, "get_operation", read)
    assert store.list_operations(statuses={"unknown"}, actions={"accept_stable"}, latest_only=True) == (c, a)
    assert expanded == [c.operation_id, a.operation_id]
    expanded.clear()
    assert store.list_operations("sample", latest_only=True) == (b,)
    assert expanded == [b.operation_id]
    expanded.clear()
    assert store.list_operations("other", statuses={"failed"}) == ()
    assert not expanded
    assert store.list_operations("sample", statuses=()) == ()
    # A committed but unprojected status enters the filtered relation, even
    # though the old scalar row did not match the request.
    changed = replace(b, revision=3, status="unknown")
    with monkeypatch.context() as patch:
        patch.setattr(registry_operations, "apply_operation_summary",
                      lambda *args: (_ for _ in ()).throw(sqlite3.OperationalError("projection failed")))
        store.save_operation(changed, expected_revision=2)
    assert store.list_operations(statuses={"unknown"}, latest_only=True) == (c, changed)
    assert store.list_operations("sample", statuses={"failed"}) == ()
    assert projection.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    assert store.list_operations(statuses={"unknown"}, latest_only=True) == (c, changed)


def test_older_operation_relation_is_migrated_only_by_owner_preparation(operations, monkeypatch):
    store, projection, _, current = operations
    with projection._write() as con:
        con.execute("DROP TABLE application_operation_index")
        con.execute("""CREATE TABLE application_operation_index(
            operation_id TEXT PRIMARY KEY,application_id TEXT NOT NULL,
            action TEXT,release_digest TEXT,created_at TEXT NOT NULL,
            revision INTEGER NOT NULL,payload_json TEXT NOT NULL)""")
        con.execute("UPDATE application_navigation_state SET profile_version=14,operations_ready=1 WHERE singleton=1")
    monkeypatch.setattr(store, "_operation_summaries", lambda: pytest.fail("serving operation lookup scanned history"))
    with pytest.raises(NavigationProjectionUnavailable, match="operation_profile_unprepared"):
        store.latest_application_operation("sample", require_addressed=True)
    projection.rebuild_operations(store)
    assert store.latest_application_operation("sample", require_addressed=True) == current
    assert store.list_operations("sample", statuses={"planned"}, latest_only=True) == (current,)
