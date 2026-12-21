from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from adaos.domain.application import ApplicationOperation
from adaos.domain.application_access import canonical_payload_digest
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications import registry_operations, registry_owner_operations, store as application_store
from adaos.services.applications.store import ApplicationStore, ApplicationStoreError
from adaos.services.mutation_lock import mutation_lock
from adaos.services.artifact_pipeline.storage import atomic_write_json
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


def test_installed_rich_models_only_open_current_operations_at_their_addresses(operations, monkeypatch):
    from adaos.services.applications.service import ApplicationService
    from test_application_registry_navigation import installation, release

    store, _, _, current = operations
    app = store.get_application("sample")
    presentation = app.entrypoints[0]["presentation_ref"].partition(":")[2]
    selected = store.put_release(release(app, presentation))
    store.save_installation(installation(selected), expected_revision=0)
    service = ApplicationService(store)
    expected = service.list_models(installed_only=True)
    get_operation = store.get_operation
    opened = []

    def observe(address):
        opened.append(address)
        assert address == current.operation_id
        return get_operation(address)

    monkeypatch.setattr(store, "get_operation", observe)
    monkeypatch.setattr(store, "_operation_summaries", lambda: pytest.fail("installed model opened the operation inventory"))
    assert service.list_models(installed_only=True) == expected
    assert opened == [current.operation_id]


def test_operation_diagnostics_count_only_executed_inventory_fallbacks(tmp_path, monkeypatch):
    from adaos.services.applications.development import ApplicationDevelopmentCoordinator
    from adaos.services.applications.distribution_journal import DistributionOperationJournal

    store = ApplicationStore(tmp_path)
    navigation = ApplicationRegistryProjection(tmp_path).navigation
    authoring = ApplicationDevelopmentCoordinator(tmp_path, require_addressed=True)
    distribution = DistributionOperationJournal(tmp_path)
    queries = {
        "operation": lambda strict: store.latest_operation_summaries(require_addressed=strict),
        "addressed_operation": lambda strict: store.list_operations(require_addressed=strict),
        "authoring_operation": lambda strict: (
            authoring if strict else ApplicationDevelopmentCoordinator(tmp_path)
        ).summaries(),
        "distribution_operation": lambda strict: distribution.summaries("sample", require_addressed=strict),
    }
    with monkeypatch.context() as held:
        def unexpected(*_args, **_kwargs):
            pytest.fail("a required indexed read scanned native history")

        held.setattr(ApplicationStore, "_operation_summaries", unexpected)
        held.setattr(ApplicationDevelopmentCoordinator, "_legacy_summaries", unexpected)
        held.setattr(DistributionOperationJournal, "authoritative_operation_summaries", unexpected)
        for profile, read in queries.items():
            reason = f"{profile.removeprefix('addressed_')}_profile_unprepared"
            with pytest.raises(NavigationProjectionUnavailable, match=reason):
                read(True)

    counts = navigation.diagnostics()["process_lookup_counts"]
    assert counts == {f"{profile}.profile_unprepared": 1 for profile in queries}
    for read in queries.values():
        assert not read(False)

    counts = navigation.diagnostics()["process_lookup_counts"]
    assert counts == {f"{profile}.{outcome}": count for profile in queries
                      for outcome, count in (("profile_unprepared", 2), ("unprepared_fallback", 1))}

    navigation.rebuild(store)
    navigation.rebuild_operations(store)
    for family in ("authoring", "distribution"):
        navigation.rebuild_owner_operations(store, family)
    for profile, read in queries.items():
        assert not read(True)
        assert navigation.diagnostics()["process_lookup_counts"][f"{profile}.indexed"] >= 1
        assert navigation.diagnostics()["process_lookup_counts"][f"{profile}.unprepared_fallback"] == 1


def test_committed_operation_status_remains_observable_when_index_apply_fails(operations, monkeypatch):
    store, projection, _, current = operations
    failed = replace(current, revision=2, status="failed", recovery_reason="Needs exact diagnosis")
    with monkeypatch.context() as patch:
        patch.setattr(registry_operations, "apply_operation_summary",
                      lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("projection failed")))
        assert store.save_operation(failed, expected_revision=1) == failed
    monkeypatch.setattr(store, "_operation_summaries", lambda: pytest.fail("pending operation fallback scanned history"))
    observed = store.latest_operation_summaries("sample")[0]
    assert observed["status"] == "failed"
    assert observed["revision"] == 2
    assert observed["recovery_reason"] == "Needs exact diagnosis"
    assert store.latest_application_operation("sample", require_addressed=True) == failed
    assert store.list_latest_operations_for_ids(("sample",)) == (failed,)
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


@pytest.mark.parametrize("restart", ["sealed", "open", "validator-changed", "explicit", "damaged-summary"])
def test_restart_validates_only_changed_application_operation_sources(operations, restart, monkeypatch):
    store, nav, old, current = operations
    original = nav.registry.start_epoch(runtime_instance_id="before-operation-source-reuse")
    nav.rebuild(store)
    assert nav.rebuild_operations(store)["operations_validated"] == 3
    if restart != "open":
        nav.registry.seal_epoch(original["epoch_id"], verify_snapshot=False)
    if restart == "validator-changed":
        monkeypatch.setattr(registry_owner_operations, "_OWNER_SOURCE_VALIDATOR", b"verified-application-operation-test-v2")
    if restart == "damaged-summary":
        with sqlite3.connect(nav.registry.db_path) as con:
            con.execute("UPDATE application_operation_index SET status='failed' WHERE operation_id=?",
                        (old.operation_id,))

    committed = replace(current, revision=2, status="succeeded")
    atomic_write_json(store._current_path("operations", committed.operation_id), committed.to_dict())
    nav.registry.start_epoch(runtime_instance_id="after-operation-source-reuse")
    nav.rebuild(store, only_if_unprepared=True)
    result = nav.rebuild_operations(store, reuse_sources=restart != "explicit")
    assert result["operations_examined"] == 3
    reused = {"sealed": 2, "damaged-summary": 1}.get(restart, 0)
    assert result["operations_reused"] == reused
    assert result["operations_validated"] == 3 - reused
    assert store.latest_application_operation("sample", require_addressed=True) == committed
    assert store.list_operations("sample", statuses=("planned",), require_addressed=True) == (old,)


def test_operation_preparation_cannot_publish_across_a_new_epoch(operations, monkeypatch):
    store, nav, _, _ = operations
    source_observations = store.observe_navigation_operation_sources

    def restart_while_reading(prepared):
        for index, value in enumerate(source_observations(prepared)):
            if index == 0:
                nav.registry.start_epoch(runtime_instance_id="during-operation-preparation")
            yield value

    monkeypatch.setattr(store, "observe_navigation_operation_sources", restart_while_reading)
    with pytest.raises(NavigationProjectionUnavailable, match="operation_rebuild_cut_changed"):
        nav.rebuild_operations(store, reuse_sources=True)
    assert nav.work_state() == "unprepared"


@pytest.mark.parametrize("create", [False, True])
@pytest.mark.parametrize("phase", ["before", "native_committed", "event_committed"])
def test_native_operation_exit_recovers_only_committed_progress(operations, create, phase):
    store, nav, _, current = operations
    previous_other = store.latest_application_operation("other", require_addressed=True)
    proposed = operation("proposed", day=4) if create else replace(current, revision=2, status="failed")
    registry = nav.registry
    registry.start_epoch(runtime_instance_id="before-application-operation-writer-exit")
    nav.rebuild(store)
    nav.rebuild_operations(store)
    _, checkpoint = store.list_operation_events(application_id="sample")

    code = r"""
import json, os, sys
from pathlib import Path
from adaos.domain.application import ApplicationOperation
from adaos.services.applications import store as native

state, expected_module, mode, when = sys.argv[1:]
assert Path(native.__file__).resolve() == Path(expected_module)
owner = native.ApplicationStore(Path(state))
proposed = ApplicationOperation.from_mapping(json.loads(sys.stdin.buffer.read()))
current_path = owner._current_path("operations", proposed.operation_id)
atomic_write_json = native.atomic_write_json

def crash_at_commit(path, *args, **kwargs):
    if path == current_path:
        if when == "before":
            os._exit(73)
        if when == "native_committed":
            atomic_write_json(path, *args, **kwargs)
            os._exit(73)
    elif when == "event_committed" and path.parent.name == "operation_events" and path.stem.isdigit():
        atomic_write_json(path, *args, **kwargs)
        os._exit(73)
    return atomic_write_json(path, *args, **kwargs)

native.atomic_write_json = crash_at_commit
if mode == "create":
    owner.put_operation(proposed)
else:
    owner.save_operation(proposed, expected_revision=proposed.revision - 1)
raise AssertionError("ApplicationOperation commit was not reached")
"""
    loaded_module = Path(application_store.__file__).resolve()
    env = dict(os.environ, PYTHONPATH=str(loaded_module.parents[3]), PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(store.state_dir), str(loaded_module),
         "create" if create else "update", phase],
        input=json.dumps(proposed.to_dict()).encode(), env=env, capture_output=True, timeout=30,
    )
    assert result.returncode == 73, result.stderr.decode(errors="replace")
    assert nav.diagnostics()["pending_intents"] == 1
    assert registry.snapshot_trust_state(for_startup=True)["trusted_snapshot"] is False
    after_effect = phase != "before"
    expected = proposed if after_effect else current
    assert store.latest_application_operation("sample", require_addressed=True) == expected

    if create and after_effect:
        collision = replace(operation("collision", app_id="other"), idempotency_key=proposed.idempotency_key)
        with pytest.raises(ApplicationStoreError, match="idempotency key already names another"):
            store.put_operation(collision)
    if phase == "event_committed":
        # A different writer can finish first without skipping the interrupted journal tail.
        previous_other = store.save_operation(replace(previous_other, revision=2, status="succeeded"),
                                              expected_revision=1)

    registry.start_epoch(runtime_instance_id="after-application-operation-writer-exit")
    nav.rebuild(store)
    nav.rebuild_operations(store)
    assert nav.diagnostics()["pending_intents"] == 0
    assert store.latest_application_operation("sample", require_addressed=True) == expected
    assert store.latest_application_operation("other", require_addressed=True) == previous_other
    resumed, _ = store.list_operation_events(application_id="sample", cursor=checkpoint)
    assert [(event["operation_id"], event["operation_revision"]) for event in resumed] == (
        [(proposed.operation_id, proposed.revision)] if after_effect else []
    )

    if not after_effect:
        retry = replace(proposed, updated_at="2040-01-02T00:00:00+00:00")
        recovered = store.put_operation(retry) if create else store.save_operation(retry, expected_revision=1)
        assert recovered == retry
        resumed, _ = store.list_operation_events(application_id="sample", cursor=checkpoint)
        assert [event["operation"] for event in resumed] == [retry.to_dict()]
    elif create:
        assert store.put_operation(proposed) == proposed
        assert store.list_operation_events(application_id="sample", cursor=checkpoint)[0] == resumed


def test_live_recovery_restores_the_exact_committed_operation_event(operations, monkeypatch):
    store, nav, _, current = operations
    proposed = replace(current, revision=2, status="failed")
    _, checkpoint = store.list_operation_events(application_id="sample")
    settle = store._settle_committed_operation_receipts_unlocked

    def interrupted(value):
        if value == proposed:
            raise OSError("Application event write interrupted")
        settle(value)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_settle_committed_operation_receipts_unlocked", interrupted)
        with pytest.raises(OSError, match="Application event write interrupted"):
            store.save_operation(proposed, expected_revision=1)
    assert store.latest_application_operation("sample", require_addressed=True) == proposed
    assert nav.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    resumed, cursor = store.list_operation_events(application_id="sample", cursor=checkpoint)
    assert [event["operation"] for event in resumed] == [proposed.to_dict()]
    assert nav.recover_pending(store, older_than_seconds=0)["examined"] == 0
    assert store.list_operation_events(application_id="sample", cursor=cursor)[0] == ()


def test_writer_can_correct_a_legacy_progress_event_that_never_committed(operations):
    store, _, _, current = operations
    uncommitted = replace(current, revision=2, status="failed")
    with mutation_lock(store.lock_path):
        old_event = store._append_operation_payload_event_unlocked(uncommitted.to_dict())
    _, checkpoint = store.list_operation_events(application_id="sample")

    committed = replace(current, revision=2, status="succeeded")
    assert store.save_operation(committed, expected_revision=1) == committed
    resumed, _ = store.list_operation_events(application_id="sample", cursor=checkpoint)
    (event,) = resumed
    assert event["event_id"] != old_event["event_id"]
    assert event["operation"] == committed.to_dict()
    assert store.latest_application_operation("sample", require_addressed=True) == committed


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
                      lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("projection failed")))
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


@pytest.mark.parametrize("remove_latest", [False, True])
def test_restart_keeps_an_unavailable_committed_operation_at_its_address(operations, remove_latest):
    store, nav, old, current = operations
    neighboring = store.latest_application_operation("other", require_addressed=True)
    removed = current if remove_latest else old
    nav.begin_operation(replace(removed, revision=2))
    path = store._current_path("operations", removed.operation_id)
    retained = path.read_bytes()
    path.unlink()

    nav.registry.start_epoch(runtime_instance_id="missing-current-application-operation")
    nav.rebuild(store)
    nav.rebuild_operations(store)

    assert nav.diagnostics()["pending_intents"] == 1
    with pytest.raises(NavigationProjectionUnavailable, match="operation_source_unavailable"):
        store.latest_application_operation("sample", require_addressed=True)
    if remove_latest:
        with pytest.raises(NavigationProjectionUnavailable, match="operation_source_unavailable"):
            store.latest_operation_summaries("sample", require_addressed=True)
    else:
        assert store.latest_operation_summaries("sample", require_addressed=True)[0]["operation_id"] == current.operation_id
    assert store.latest_application_operation("other", require_addressed=True) == neighboring

    path.write_bytes(retained)
    assert nav.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    assert store.latest_application_operation("sample", require_addressed=True) == current
    assert store.latest_operation_summaries("sample", require_addressed=True)[0]["operation_id"] == current.operation_id
    assert nav.diagnostics()["pending_intents"] == 0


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
                      lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("projection failed")))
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
