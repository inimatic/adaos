from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event, Lock, current_thread
from types import SimpleNamespace

import pytest

from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications import registry_owner_operations as owners
from adaos.services.applications.development import ApplicationDevelopmentCoordinator
from adaos.services.applications.distribution_journal import DistributionOperationJournal
from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
from adaos.services.applications.store import ApplicationStore
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock


def _publish(coordinator, app, key, *, queue=False, source="dev", subnet="subnet:home"):
    return coordinator.execute(
        "publish_to_registry", app, actor_ref="user:owner", subnet_ref=subnet,
        capability="applications.publish", expected_revision=1, idempotency_key=key,
        intent={"release_digest": "release:" + key, "release_notes": "private notes",
                "source_webspace_id": source, "private_intent": "do not copy"},
        callback=lambda: {"private_result": ["large"] * 4096}, queue=queue,
    )


def _distribution(journal, app, candidate):
    value = {"schema": "adaos.application.distribution_operation.v1", "application_id": app,
             "candidate_id": candidate, "release_digest": "release:" + candidate,
             "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-02T00:00:00Z",
             "upload": {"status": "completed", "private_receipt": "do not copy"},
             "publications": {"stable": {"status": "dispatching"}}}
    with mutation_lock(journal.lock_path):
        journal.save(value)
    return value


@pytest.fixture
def prepared(tmp_path):
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    distribution = DistributionOperationJournal(tmp_path)
    operation = _publish(coordinator, "target", "one")
    queued = _publish(coordinator, "target", "two", queue=True)
    _publish(coordinator, "unrelated", "three", subnet="subnet:other")
    _distribution(distribution, "target", "candidate-1")
    _distribution(distribution, "unrelated", "candidate-2")
    store = ApplicationStore(tmp_path)
    nav = ApplicationRegistryProjection(tmp_path).navigation
    nav.rebuild(store)
    nav.rebuild_operations(store)
    assert nav.work_state() == "owner_operations_unprepared"
    assert nav.rebuild_owner_operations(store, "authoring")["operations_examined"] == 3
    assert nav.rebuild_owner_operations(store, "distribution")["operations_examined"] == 2
    assert nav.work_state() == "ready"
    return coordinator, distribution, store, nav, operation, queued


def test_exact_native_profiles_without_source_inventory_or_private_copies(prepared, monkeypatch):
    coordinator, distribution, _, nav, operation, queued = prepared
    before = nav.diagnostics()
    original = coordinator.get
    reads = []
    def exact(operation_id):
        assert operation_id in {operation["operation_id"], queued["operation_id"]}
        reads.append(operation_id)
        return original(operation_id)
    monkeypatch.setattr(coordinator, "get", exact)
    monkeypatch.setattr(coordinator, "_legacy_summaries", lambda: pytest.fail("legacy summary scan"))
    monkeypatch.setattr(coordinator, "observe_operation_sources", lambda *_: pytest.fail("authoring inventory scan"))
    monkeypatch.setattr(distribution, "authoritative_operation_summaries", lambda: pytest.fail("distribution inventory scan"))
    monkeypatch.setattr(distribution, "get", lambda *_: pytest.fail("nonpending distribution hydrated"))

    assert coordinator.queued_publications() == [{"created_at": queued["created_at"], "operation_id": queued["operation_id"]}]
    assert len(coordinator.summaries("target")) == 2
    assert len(coordinator.summaries(subnet_ref="subnet:other")) == 1
    assert reads == []
    assert coordinator.list("target", statuses=("succeeded",)) == [operation]
    assert reads == [operation["operation_id"]]
    notes = coordinator.publication_summaries("target")
    assert notes[0]["intent"]["release_notes"] == "private notes"
    assert reads == [operation["operation_id"]] * 2
    assert distribution.summaries("target")[0]["display_operation_id"] == "distribution:candidate-1"
    with nav._read() as con:
        payloads = " ".join(row[0] for row in con.execute("SELECT payload_json FROM application_owner_operation_index"))
        assert all(token not in payloads for token in ("private notes", "private_result", "private_intent", "private_receipt"))
    assert nav.diagnostics()["generation"] == before["generation"]


def test_development_index_groups_prepared_history_after_schema_upgrade(prepared, monkeypatch):
    from adaos.sdk import applications
    from adaos.services.applications import development

    coordinator, _, _, nav, _, _ = prepared
    monkeypatch.setattr(development, "utc_now", lambda: "2040-01-01T00:00:00Z")
    _publish(coordinator, "target", "blank-source", source="\u2003", queue=True)
    coordinator.execute("delete", "retired", actor_ref="user:owner", subnet_ref="subnet:home",
                        capability="applications.develop", expected_revision=1, idempotency_key="delete",
                        intent={}, callback=lambda: {"ok": True})
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:home")
    monkeypatch.setattr(applications, "_state_dir", lambda: coordinator.state_dir)
    monkeypatch.setattr(applications, "require_ctx", lambda _: SimpleNamespace(application_registry_profile_required=True))
    expected = applications._local_development_index()
    assert set(expected) == {"target"}
    assert expected["target"] == {"exists": True, "status": "planned", "latest_action": "publish_to_registry",
                                  "updated_at": "2040-01-01T00:00:00Z", "operation_count": 3,
                                  "source_webspace_id": "dev"}
    before = nav.diagnostics()["owner_operations"]
    with nav._write() as con:
        con.execute(f"DROP INDEX {owners.AUTHORING_UPDATED_INDEX}")
        con.execute(f"DROP INDEX {owners.AUTHORING_SOURCE_INDEX}")
        for trigger in owners.AUTHORING_COUNT_TRIGGERS:
            con.execute(f"DROP TRIGGER {trigger}")
        con.execute("DROP TABLE application_authoring_operation_count")
    assert nav.authoring_development_states("subnet:home") is None
    assert applications._local_development_index() == expected
    with closing(nav.registry._connect()):
        pass
    assert nav.diagnostics()["owner_operations"] == before
    monkeypatch.setattr(ApplicationDevelopmentCoordinator, "summaries",
                        lambda *_, **__: pytest.fail("development index read individual operation summaries"))
    assert applications._local_development_index() == expected
    assert applications._local_development_index("target") == expected
    assert applications._local_development_index("unrelated") == {}


def test_authoring_counts_follow_older_projected_writes_in_the_same_transaction(prepared):
    _, _, _, nav, original, queued = prepared

    def counts(con):
        return {tuple(row[:2]): row[2] for row in con.execute("SELECT * FROM application_authoring_operation_count")}

    target, other, moved = ("subnet:home", "target"), ("subnet:other", "unrelated"), ("subnet:other", "target")
    with nav._write() as con:
        assert counts(con) == {target: 2, other: 1}
        con.execute("UPDATE application_owner_operation_index SET subnet_ref='subnet:other' WHERE family='authoring' AND operation_id=?",
                    (queued["operation_id"],))
        assert counts(con) == {target: 1, other: 1, moved: 1}
        con.execute("DELETE FROM application_owner_operation_index WHERE family='authoring' AND operation_id=?",
                    (original["operation_id"],))
        assert counts(con) == {other: 1, moved: 1}
        con.rollback()
    assert nav.authoring_development_states("subnet:home")["target"]["operation_count"] == 2
    with nav._read() as con:
        assert counts(con) == {target: 2, other: 1}


def test_successful_write_updates_native_only_cut_and_queue(prepared):
    coordinator, distribution, _, nav, _, queued = prepared
    before = nav.diagnostics()
    result = coordinator.recover(queued["operation_id"], actor_ref="user:owner", subnet_ref="subnet:home",
                                 capability="applications.recover", callback=lambda _: {"ok": True}, queued_only=True)
    assert result["status"] == "succeeded" and coordinator.queued_publications() == []
    assert coordinator.list("target", statuses=("planned",)) == []
    _distribution(distribution, "target", "candidate-3")
    after = nav.diagnostics()
    assert after["generation"] == before["generation"]
    assert after["desktop_generation"] == before["desktop_generation"]
    assert after["operation_generation"] == before["operation_generation"]
    assert after["owner_operations"]["authoring"]["generation"] > before["owner_operations"]["authoring"]["generation"]
    assert after["owner_operations"]["distribution"]["current_records"] == 3
    assert after["pending_intents"] == 0


def test_postcommit_pending_status_recovery_uses_native_lock(prepared, monkeypatch):
    coordinator, distribution, store, nav, operation, queued = prepared
    from adaos.sdk import applications
    from adaos.services.applications import registry_navigation as navigation
    changed = dict(queued, status="failed", revision=queued["revision"] + 1, updated_at="2040-01-01T00:00:00Z")
    with monkeypatch.context() as patch:
        patch.setattr(navigation, "apply_owner_operation",
                      lambda *a: (_ for _ in ()).throw(RuntimeError("write projection interrupted")))
        with mutation_lock(coordinator.lock_path):
            coordinator._persist(coordinator._path(changed["operation_id"]), changed)
        _distribution(distribution, "target", "new-pending")
    assert coordinator.get(changed["operation_id"]) == changed
    assert coordinator.queued_publications() == []
    assert coordinator.list("target", statuses=("failed",)) == [changed]
    assert coordinator.recent_history("target", limit=1) == ([changed], 2)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:home")
    monkeypatch.setattr(applications, "_state_dir", lambda: coordinator.state_dir)
    monkeypatch.setattr(applications, "require_ctx", lambda _: SimpleNamespace(application_registry_profile_required=True))
    assert nav.authoring_development_states("subnet:home", "target") is None
    pending_development = applications._local_development_index("target")
    assert pending_development["target"]["status"] == "failed"
    assert pending_development["target"]["operation_count"] == 2
    assert {item["operation_id"] for item in distribution.summaries("target")} == {"candidate-1", "new-pending"}
    recent, count = distribution.recent_history("target", limit=1)
    assert [item["operation_id"] for item in recent] == ["new-pending"] and count == 2
    assert nav.diagnostics()["pending_by_family"] == {"authoring": 1, "distribution": 1}
    # Rebuilding the unrelated navigation and ApplicationOperation cuts
    # must not discard native owner obligations.
    nav.rebuild(store)
    nav.rebuild_operations(store)
    assert nav.diagnostics()["pending_by_family"] == {"authoring": 1, "distribution": 1}
    original_lock = navigation.mutation_lock
    paths = []
    def observed_lock(path, **kwargs):
        paths.append(Path(path))
        return original_lock(path, **kwargs)
    monkeypatch.setattr(navigation, "mutation_lock", observed_lock)
    assert nav.recover_pending(store, older_than_seconds=0)["recovered"] == 2
    assert coordinator.lock_path in paths and store.lock_path in paths
    # For the authoring obligation, the very first acquired lock is its
    # own, never the Application lock used by its progress event writer.
    assert paths[0] == coordinator.lock_path
    assert nav.diagnostics()["pending_intents"] == 0
    assert nav.authoring_development_states("subnet:home", "target") == pending_development


@pytest.mark.parametrize("family", ["authoring", "distribution"])
@pytest.mark.parametrize("after_effect", [False, True])
def test_native_owner_restart_resolves_the_operation_at_its_commit_boundary(prepared, family, after_effect, monkeypatch):
    authoring, distribution, store, nav, _, queued = prepared
    before_id = queued["operation_id"] if family == "authoring" else "candidate-1"
    owner = authoring if family == "authoring" else distribution
    previous = owner.get(before_id)
    neighboring = {
        "authoring": authoring.summaries("unrelated"),
        "distribution": distribution.summaries("unrelated"),
    }
    projection = nav.registry
    projection.start_epoch(runtime_instance_id="before-native-operation-crash")
    nav.rebuild(store)
    nav.rebuild_operations(store)
    for kind in neighboring:
        assert nav.rebuild_owner_operations(store, kind)["status"] == "ready"

    code = r"""
import os, sys
from pathlib import Path
from adaos.services.applications import development, distribution_journal
from adaos.services.applications import registry_owner_operations
from adaos.services.applications.registry_navigation import ApplicationNavigationProjection
from adaos.services.mutation_lock import mutation_lock

state = Path(sys.argv[1])
family, phase, operation_id, expected_module = sys.argv[2:]
assert Path(registry_owner_operations.__file__).resolve() == Path(expected_module)
if phase == "after":
    ApplicationNavigationProjection.finish_owner_operation = lambda *_: os._exit(73)
if family == "authoring":
    owner = development.ApplicationDevelopmentCoordinator(state)
    current = owner.get(operation_id)
    updated = dict(current, status="failed", revision=current["revision"] + 1, updated_at="2040-01-01T00:00:00Z")
    if phase == "before":
        development.atomic_write_json = lambda *_: os._exit(73)
    with mutation_lock(owner.lock_path):
        owner._persist(owner._path(operation_id), updated)
else:
    owner = distribution_journal.DistributionOperationJournal(state)
    current = owner.get(operation_id)
    updated = dict(current, publications={"stable": {"status": "completed"}}, updated_at="2040-01-01T00:00:00Z")
    if phase == "before":
        distribution_journal.atomic_write_json = lambda *_: os._exit(73)
    with mutation_lock(owner.lock_path):
        owner.save(updated)
raise AssertionError("Native owner crash point was not reached")
"""
    loaded_module = Path(owners.__file__).resolve()
    env = dict(os.environ, PYTHONPATH=str(loaded_module.parents[3]),
               PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(store.state_dir), family, "after" if after_effect else "before",
         before_id, str(loaded_module)],
        env=env, capture_output=True, timeout=30,
    )
    assert result.returncode == 73, result.stderr.decode(errors="replace")
    assert nav.diagnostics()["pending_by_family"] == {family: 1}
    assert projection.snapshot_trust_state(for_startup=True)["trusted_snapshot"] is False
    durable = owner.get(before_id)
    assert durable["updated_at"] == ("2040-01-01T00:00:00Z" if after_effect else previous["updated_at"])
    if not after_effect:
        assert durable == previous

    projection.start_epoch(runtime_instance_id="after-native-operation-crash")
    nav.rebuild(store)
    nav.rebuild_operations(store)
    for kind in neighboring:
        assert nav.rebuild_owner_operations(store, kind, reuse_sources=True)["status"] == "ready"
    assert nav.diagnostics()["pending_intents"] == 0
    monkeypatch.setattr(authoring, "_legacy_summaries", lambda: pytest.fail("authoring inventory traversed"))
    monkeypatch.setattr(distribution, "authoritative_operation_summaries", lambda: pytest.fail("distribution inventory traversed"))
    indexed = next(item for item in owner.summaries("target") if item["operation_id"] == before_id)
    expected = owners.owner_operation_summary(family, durable)
    assert indexed == (authoring._public_summary(expected) if family == "authoring" else expected)
    assert authoring.summaries("unrelated") == neighboring["authoring"]
    assert distribution.summaries("unrelated", require_addressed=True) == neighboring["distribution"]
    assert nav.recover_pending(store, older_than_seconds=0)["examined"] == 0


def test_absence_and_changed_membership_are_not_invented(prepared, monkeypatch):
    coordinator, _, store, nav, operation, _ = prepared
    absent = dict(operation, operation_id="appdevop.before-effect", revision=1, status="planned")
    with mutation_lock(coordinator.lock_path):
        nav.begin_owner_operation("authoring", absent)
    assert coordinator.list("target") == coordinator.list("target", statuses=("succeeded", "planned"))
    assert nav.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    with mutation_lock(coordinator.lock_path):
        nav.begin_owner_operation("authoring", operation)
        coordinator._path(operation["operation_id"]).unlink()
    with pytest.raises(NavigationProjectionUnavailable, match="authoring_operation_source_unavailable"):
        coordinator.summaries("target")
    assert nav.recover_pending(store, older_than_seconds=0)["recovered"] == 0
    assert nav.diagnostics()["pending_by_family"] == {"authoring": 1}


def test_hydration_fences_new_matching_membership(prepared, monkeypatch):
    coordinator, _, _, nav, operation, _ = prepared
    get = coordinator.get
    inserted = False
    def read_then_insert(operation_id):
        nonlocal inserted
        value = get(operation_id)
        if not inserted:
            inserted = True
            _publish(ApplicationDevelopmentCoordinator(coordinator.state_dir), "target", "new")
        return value
    monkeypatch.setattr(coordinator, "get", read_then_insert)
    with pytest.raises(NavigationProjectionUnavailable, match="authoring_operation_membership_changed"):
        coordinator.list("target", statuses=("succeeded",))


def test_obligation_must_precede_current_owner_and_progress_write(prepared, monkeypatch):
    coordinator, _, _, nav, operation, _ = prepared
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection
    original = coordinator.get(operation["operation_id"])
    changed = dict(original, revision=original["revision"] + 1, status="failed")
    monkeypatch.setattr(ApplicationStore, "record_development_progress",
                        lambda *_: pytest.fail("progress appended without obligation"))
    monkeypatch.setattr(ApplicationNavigationProjection, "begin_owner_operation",
                        lambda *a: (_ for _ in ()).throw(NavigationProjectionUnavailable("registry_write_failed")))
    with mutation_lock(coordinator.lock_path), pytest.raises(NavigationProjectionUnavailable):
        coordinator._persist(coordinator._path(changed["operation_id"]), changed)
    assert coordinator.get(operation["operation_id"]) == original
    assert nav.diagnostics()["pending_intents"] == 0


def test_native_owner_identity_cannot_move_indexed_address(prepared):
    coordinator, _, _, nav, operation, _ = prepared
    invalid = dict(operation, application_id="another-application", revision=operation["revision"] + 1)
    with mutation_lock(coordinator.lock_path), pytest.raises(NavigationProjectionUnavailable,
                                                              match="owner_operation_identity_mismatch"):
        coordinator._persist(coordinator._path(operation["operation_id"]), invalid)
    assert coordinator.get(operation["operation_id"]) == operation
    assert nav.diagnostics()["pending_intents"] == 0


def test_strict_worker_defers_unprepared_and_owner_worker_adopts(tmp_path, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.applications import publication_runtime
    from adaos.services.applications.lifecycle_runtime import reconcile_navigation_projection
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    queued = _publish(coordinator, "target", "queued", queue=True)
    strict = ApplicationDevelopmentCoordinator(tmp_path, require_addressed=True)
    monkeypatch.setattr(strict, "_legacy_summaries", lambda: pytest.fail("strict unprepared scan"))
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path), application_registry_profile_required=True)
    with pytest.raises(NavigationProjectionUnavailable, match="authoring_operation_profile_unprepared"):
        strict.queued_publications()
    monkeypatch.setattr(publication_runtime, "runtime_shared_state_write_authorized", lambda: True)
    monkeypatch.setattr(strict, "recover", lambda *a, **k: pytest.fail("unprepared effect replay"))
    publication_runtime.reconcile_queued_publication(owner, strict)
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    result = reconcile_navigation_projection(owner)
    assert result["owner_operations"]["authoring"]["operations_examined"] == 1
    assert result["owner_operations"]["distribution"]["operations_examined"] == 0
    assert strict.queued_publications()[0]["operation_id"] == queued["operation_id"]
    assert reconcile_navigation_projection(owner) == {"status": "ready"}


def test_old_profile_migrates_unprepared_and_epoch_reset_fences_native_reads(prepared):
    coordinator, _, store, nav, operation, _ = prepared
    strict = ApplicationDevelopmentCoordinator(coordinator.state_dir, require_addressed=True)
    with nav._write() as con:
        con.execute("UPDATE application_navigation_state SET profile_version=15 WHERE singleton=1")
    with pytest.raises(NavigationProjectionUnavailable, match="profile_unprepared"):
        strict.summaries("target")
    # The next legitimate writer initializes the schema through APREG.
    _publish(coordinator, "target", "after-migration")
    assert nav.unprepared_owner_operation_families() == owners.OWNER_OPERATION_FAMILIES
    nav.rebuild(store)
    nav.rebuild_operations(store)
    nav.rebuild_owner_operations(store, "authoring")
    assert strict.summaries("target")
    nav.registry.start_epoch(runtime_instance_id="test-new-epoch")
    with pytest.raises(NavigationProjectionUnavailable, match="profile_unprepared"):
        strict.summaries("target")


def test_cancelled_authoring_preparation_retires_its_bounded_read_batch(prepared, monkeypatch):
    coordinator, _, store, nav, operation, _ = prepared
    previous_preparation = nav.diagnostics()["owner_operations"]["authoring"]["last_preparation"]
    for ordinal in range(34):
        identity = f"appdevop.retained-{ordinal:02}"
        atomic_write_json(coordinator._path(identity), {**operation, "operation_id": identity})
    cancelled = Event()
    observed = []
    active = set()
    lock = Lock()
    original = coordinator._read

    def cancel_after_read(path, *, source=None):
        reader = current_thread().name
        with lock:
            observed.append(reader)
            active.add(reader)
        try:
            return original(path, source=source)
        finally:
            cancelled.set()
            with lock:
                active.remove(reader)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(ApplicationDevelopmentCoordinator, "_read", staticmethod(cancel_after_read))
        with pytest.raises(NavigationProjectionUnavailable, match="rebuild_cancelled"):
            nav.rebuild_owner_operations(store, "authoring", cancelled=cancelled.is_set)
    assert 1 <= len(observed) <= 16 and len(set(observed)) <= 4
    assert all(name.startswith("application-authoring-recovery") for name in observed)
    assert not active
    by_family = nav.diagnostics()["owner_operations"]
    assert not by_family["authoring"]["ready"] and by_family["authoring"]["current_records"] == 3
    assert by_family["authoring"]["last_preparation"] == previous_preparation
    assert by_family["distribution"]["ready"]
    assert nav.rebuild_owner_operations(store, "authoring")["operations_examined"] == 37
    state = nav.diagnostics()["owner_operations"]["authoring"]
    assert state["ready"] and state["last_preparation"]["operations_examined"] == 37
    phases = state["last_preparation"]["phases_ms"]
    assert set(phases) == {"owner_lock_wait", "projection_fence", "native_source", "projection_acquire", "projection_rows"}
    assert all(value >= 0 for value in phases.values())
    nav.registry.start_epoch(runtime_instance_id="prepare-next-epoch")
    state = nav.diagnostics()["owner_operations"]["authoring"]
    assert not state["ready"] and "last_preparation" not in state


@pytest.mark.parametrize("legacy_writer", (False, True), ids=("current-writer", "legacy-writer"))
def test_authoring_preparation_rechecks_records_after_a_concurrent_native_write(prepared, monkeypatch, legacy_writer):
    coordinator, _, store, nav, template, _ = prepared
    active_owner = ApplicationDevelopmentCoordinator(coordinator.state_dir, require_addressed=True)
    observed = Event()
    release_scan = Event()
    original = ApplicationDevelopmentCoordinator.observe_operation_sources
    scans = []

    def observe_sources(owner, prepared):
        records = list(original(owner, prepared))
        scans.append(records)
        if len(scans) == 1:
            observed.set()
            assert release_scan.wait(15)
        yield from records

    def write_during_scan():
        if legacy_writer:
            operation = {**template, "operation_id": "appdevop.legacy-during-scan"}
            with mutation_lock(active_owner.lock_path):
                atomic_write_json(active_owner._path(operation["operation_id"]), operation)
            return operation
        return active_owner.execute(
            "update_metadata", "target", actor_ref="user:owner", subnet_ref="subnet:home",
            capability="applications.develop", expected_revision=1, idempotency_key="metadata-during-scan",
            intent={}, callback=lambda: {"revision": 2},
        )

    monkeypatch.setattr(ApplicationDevelopmentCoordinator, "observe_operation_sources", observe_sources)
    with ThreadPoolExecutor(max_workers=2) as workers:
        preparation = workers.submit(nav.rebuild_owner_operations, store, "authoring", reuse_sources=True)
        try:
            assert observed.wait(5)
            operation = workers.submit(write_during_scan).result(timeout=4)
            assert operation["status"] == "succeeded"
            with pytest.raises(NavigationProjectionUnavailable, match="authoring_operation_profile_unprepared"):
                _publish(active_owner, "target", "publication-during-scan", queue=True)
            assert not preparation.done()
        finally:
            release_scan.set()
        assert preparation.result(timeout=10)["operations_examined"] == 4

    observed_ids = {summary["operation_id"] for summary in active_owner.summaries("target")}
    assert operation["operation_id"] in observed_ids
    assert len(scans) == 2 and [len(records) for records in scans] == [3, 4]
    operations = nav.diagnostics()["owner_operations"]
    assert operations["authoring"]["last_preparation"]["source_retries"] == 1
    assert operations["authoring"]["ready"] and operations["distribution"]["ready"]


@pytest.mark.parametrize("restart", ["sealed", "open", "validator-changed"])
def test_restart_validates_changed_owner_records_at_their_native_addresses(prepared, restart, monkeypatch):
    coordinator, distribution, store, nav, operation, queued = prepared
    previous = nav.registry.start_epoch(runtime_instance_id="previous")
    nav.rebuild(store)
    nav.rebuild_operations(store)
    for family in owners.OWNER_OPERATION_FAMILIES:
        nav.rebuild_owner_operations(store, family)
    if restart != "open":
        nav.registry.seal_epoch(previous["epoch_id"], verify_snapshot=False)
    if restart == "validator-changed":
        monkeypatch.setattr(owners, "_OWNER_SOURCE_VALIDATOR", b"verified-test-validator-v2")

    revised = {**operation, "status": "failed", "revision": operation["revision"] + 1}
    atomic_write_json(coordinator._path(operation["operation_id"]), revised)
    coordinator._path(queued["operation_id"]).unlink()
    remote = distribution.get("candidate-1")
    atomic_write_json(distribution.path("candidate-1"), {**remote, "status": "failed"})

    nav.registry.start_epoch(runtime_instance_id="restarted")
    nav.rebuild(store, only_if_unprepared=True)
    for family in owners.OWNER_OPERATION_FAMILIES:
        nav.rebuild_owner_operations(store, family, reuse_sources=True)
        result = nav.diagnostics()["owner_operations"][family]["last_preparation"]
        assert result["operations_examined"] == 2
        assert result["operations_validated"] == (1 if restart == "sealed" else 2)
        assert result["operations_reused"] == (1 if restart == "sealed" else 0)
    assert coordinator.list("target") == [revised]
    assert distribution.summaries("target", require_addressed=True)[0]["status"] == "failed"
    assert len(coordinator.summaries("unrelated")) == 1
    assert len(distribution.summaries("unrelated", require_addressed=True)) == 1


def test_owner_operation_source_migration_precedes_preparation(prepared):
    _, _, store, nav, _, _ = prepared
    # Existing profile 22 databases can have all required indexes before the
    # source witness was introduced.
    with closing(sqlite3.connect(nav.registry.db_path)) as con, con:
        con.execute("DROP TABLE application_owner_operation_source")
    nav.registry.start_epoch(runtime_instance_id="upgraded")
    assert nav.rebuild_owner_operations(store, "authoring", reuse_sources=True)["operations_examined"] == 3
    result = nav.diagnostics()["owner_operations"]["authoring"]["last_preparation"]
    assert result["operations_validated"] == 3
    assert result["operations_reused"] == 0


def test_owner_operation_source_witness_checks_the_indexed_fields(prepared):
    coordinator, _, store, nav, operation, _ = prepared
    with nav._write() as con:
        con.execute("""UPDATE application_owner_operation_index SET status='failed'
                      WHERE family='authoring' AND operation_id=?""", (operation["operation_id"],))

    nav.rebuild_owner_operations(store, "authoring", reuse_sources=True)
    result = nav.diagnostics()["owner_operations"]["authoring"]["last_preparation"]
    assert result["operations_validated"] == 1
    assert result["operations_reused"] == 2
    assert coordinator.list("target", statuses=("succeeded",)) == [operation]
