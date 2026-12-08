from dataclasses import replace
import sqlite3

import pytest

from adaos.domain.application import ApplicationOperation
from adaos.domain.application_access import canonical_payload_digest
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications import registry_operations
from adaos.services.applications.store import ApplicationStore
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
    return store, registry.navigation, old, current


def test_scope_latest_operation_without_historical_walk(operations, monkeypatch):
    store, projection, old, current = operations
    monkeypatch.setattr(store, "_operation_summaries", lambda: pytest.fail("indexed operation view scanned history"))
    assert [item["operation_id"] for item in store.latest_operation_summaries("sample")] == ["current"]
    assert [item["operation_id"] for item in store.latest_operation_summaries(application_ids=("other",))] == ["other"]
    assert store.latest_operation_summaries(application_ids=()) == ()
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
    assert projection.diagnostics()["pending_intents"] == 1
    # Rebuilding navigation must not consume an unrelated operation intent.
    projection.rebuild(store)
    assert projection.diagnostics()["pending_intents"] == 1
    assert projection.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    assert store.latest_operation_summaries("sample")[0] == observed


def test_before_effect_operation_intent_is_not_an_accepted_operation(operations):
    store, projection, _, current = operations
    proposed = operation("not_committed", day=4)
    projection.begin_operation(proposed)
    assert store.latest_operation_summaries("sample")[0]["operation_id"] == current.operation_id
    assert projection.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    assert store.latest_operation_summaries("sample")[0]["operation_id"] == current.operation_id
    assert projection.diagnostics()["pending_intents"] == 0
