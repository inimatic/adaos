import json
from datetime import datetime, timedelta, timezone
from threading import Event, Thread

import pytest

from adaos.domain.application import RuntimeSelection
from adaos.services.applications import recovery_budget
from adaos.services.applications.recovery_rotation import QUARANTINE, RecoveryRotation, _point_key
from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep
from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.node_maintenance.recovery import register_point


def publish(rotation, candidate, letter, *, stable=False, registered=True):
    release = "sha256:" + letter * 64
    mode = "stable" if stable else "beta"
    channel = ApplicationRuntimeChannel(rotation.state, "sample")
    if not channel.path.is_file():
        with channel._connection() as connection:
            channel._initialize(connection, ())
    cut = channel.read_snapshot()
    current = cut.placement("desktop")
    target = RuntimeSelection(application_id="sample", webspace_id="desktop", release_digest=release,
        source="stable_installation" if stable else "local_trial", runtime_root_ref="workspace" if stable else f"trial:{candidate}",
        revision=current.revision + 1 if current else 1)
    point = rotation.storage.logical_root / _point_key("sample", candidate, release)
    operation = f"application-{mode}:sample:{candidate}"
    steps = ("protect_and_adopt_data", "publish_verify") if stable else ("snapshot_migrate_data", "activate_verify")
    contract = "sha256:" + "f" * 64
    ApplicationRuntimeTransition(channel).run(operation, contract_digest=contract, expected=cut.placements,
        expected_channel=cut.review_payload(), target=target, steps=[TransitionStep(step, lambda _: {"ok": True}) for step in steps])
    atomic_write_json(point / f"{mode}.intent.json", {"contract": contract, "target": target.to_dict()})
    (point / "snapshot").write_bytes(b"recoverable synthetic data")
    if registered:
        register_point(point, application_id="sample", candidate_id=candidate, release_digest=release,
                       operation_id=operation, status="completed")
    return point


@pytest.fixture
def rotation(tmp_path, monkeypatch):
    from adaos.services.applications import runtime_transition
    today = [datetime(2026, 12, 14, tzinfo=timezone.utc)]
    monkeypatch.setattr(runtime_transition, "utc_now", lambda: today[0].isoformat())
    instance = RecoveryRotation(tmp_path / "private", clock=lambda: today[0])

    def elapse(**delta):
        today[0] += timedelta(**delta)

    return instance, elapse


def test_review_quarantine_and_bounded_purge_preserve_journals(rotation):
    owner, elapse = rotation
    retired = publish(owner, "old", "a")
    live = publish(owner, "live", "b")
    unknown = owner.storage.logical_root / ("c" * 64)
    unknown.mkdir()
    for index in range(410):
        (retired / str(index)).write_bytes(b"small")

    plan = owner.review()
    assert [row["point_id"] for row in plan["candidates"]] == [retired.name]
    with pytest.raises(ValueError, match="exact reviewed"):
        owner.apply("f" * 64, actor="owner:test")
    receipt = owner.apply(plan["plan_digest"], actor="owner:test")
    assert owner.apply(plan["plan_digest"], actor="owner:test") == receipt
    assert receipt["quarantined"] == [retired.name]
    quarantined = owner.storage.logical_root / QUARANTINE / retired.name
    assert quarantined.is_dir() and not retired.exists()
    elapse(hours=71)
    assert not owner.advance()
    assert quarantined.is_dir()
    elapse(hours=1)
    for _ in range(30):
        assert owner.advance()
        if not quarantined.exists():
            break
    assert not quarantined.exists() and live.exists() and unknown.exists()
    assert not retired.exists()
    assert owner.storage.replay_document(retired / "beta.intent.json")["target"]["runtime_root_ref"] == "trial:old"
    channel = ApplicationRuntimeChannel(owner.state, "sample")
    assert ApplicationRuntimeTransition(channel).get("application-beta:sample:old")["completed"]
    with pytest.raises(ValueError, match="retired"):
        owner.storage.path(retired / "snapshot")


def test_hold_changes_plan_and_access_restores_quarantine(rotation):
    owner, elapse = rotation
    retired = publish(owner, "old", "a", registered=False)
    publish(owner, "live", "b")
    plan = owner.review()
    assert plan["candidates"][0]["attribution"] == "legacy_intent"
    owner.hold(retired.name, actor="owner:test", reason="check restore", until=(owner.clock() + timedelta(days=1)).isoformat())
    result = owner.apply(plan["plan_digest"], actor="owner:test")
    assert result["changed"] == [retired.name] and not result["quarantined"] and retired.is_dir()
    owner.hold(retired.name, actor="owner:test", reason="restore checked")
    plan = owner.review()
    assert owner.apply(plan["plan_digest"], actor="owner:test")["quarantined"] == [retired.name]
    with owner.storage.access():
        assert owner.storage.path(retired / "snapshot").read_bytes() == b"recoverable synthetic data"
    assert [row["point_id"] for row in owner.review()["candidates"]] == [retired.name]


def test_stable_retention_begins_after_a_verified_replacement(rotation):
    owner, elapse = rotation
    retired = publish(owner, "old", "a", stable=True)
    replacement = publish(owner, "new", "b", stable=True, registered=False)
    assert next(row for row in owner.review()["points"] if row["point_id"] == retired.name)["reason"] == "stable_replacement_unverified"
    assert not owner.review()["candidates"]
    register_point(replacement, application_id="sample", candidate_id="new", release_digest="sha256:" + "b" * 64,
                   operation_id="application-stable:sample:new", status="completed")
    assert not owner.review()["candidates"]
    elapse(days=30)
    assert [row["point_id"] for row in owner.review()["candidates"]] == [retired.name]


def test_only_latest_verified_predecessor_occupies_stable_rollback_slot(rotation):
    owner, elapse = rotation
    retired = publish(owner, "old", "a", stable=True)
    elapse(days=1)
    previous = publish(owner, "second", "b", stable=True)
    elapse(days=7)
    live = publish(owner, "third", "c", stable=True)
    plan = owner.review()
    assert [row["point_id"] for row in plan["candidates"]] == [retired.name]
    assert {row["point_id"]: row["reason"] for row in plan["points"]} == {
        retired.name: "eligible", previous.name: "rollback_stable", live.name: "active_reference"}


def test_legacy_stable_journal_proves_replacement_without_current_channel_header(rotation):
    owner, elapse = rotation
    old = publish(owner, "old", "a", stable=True)
    elapse(days=1)
    publish(owner, "new", "b", stable=True)
    channel = ApplicationRuntimeChannel(owner.state, "sample")
    with channel._connection() as db:
        for operation, raw in db.execute("SELECT operation_id, document FROM transitions").fetchall():
            record = json.loads(raw)
            record.pop("completed_channel")
            db.execute("UPDATE transitions SET document=? WHERE operation_id=?", (json.dumps(record), operation))
    assert next(row for row in owner.review()["points"] if row["point_id"] == old.name)["reason"] == "rollback_stable"
    elapse(days=30)
    assert [row["point_id"] for row in owner.review()["candidates"]] == [old.name]


def test_owner_can_purge_exact_reviewed_payload_and_keep_history(rotation):
    owner, _ = rotation
    retired = publish(owner, "old", "a")
    (retired / "snapshot.receipt.json").write_text('{"digest":"receipt"}', encoding="utf-8")
    live = publish(owner, "live", "b")
    history = publish(owner, "journal", "c")
    (live / "snapshot").unlink()
    plan = owner.review()
    assert plan["history_point_count"] == 1 and plan["payload_point_count"] == 2
    assert [row["point_id"] for row in plan["candidates"]] == [retired.name]
    with pytest.raises(ValueError, match="owner approval"):
        owner.apply(plan["plan_digest"], actor="core:recovery-rotation", purge=True)
    receipt = owner.apply(plan["plan_digest"], actor="owner:test", purge=True)
    assert receipt["owner_approved_purge"] and receipt["quarantined"] == [retired.name]
    while owner.advance(limit=4, plan_digest=plan["plan_digest"]):
        pass
    assert not retired.exists()
    assert owner.storage.replay_document(retired / "snapshot.receipt.json") == {"digest": "receipt"}
    assert (history / "snapshot").is_file()


def test_archives_only_reviewed_history_and_resumes_after_partial_removal(rotation, monkeypatch):
    from adaos.services.applications import recovery_rotation

    owner, _ = rotation
    old = publish(owner, "old", "a")
    (old / "snapshot").unlink()
    atomic_write_json(old / "data.receipt.json", {"verified": True})
    live = publish(owner, "live", "b")
    (live / "snapshot").unlink()
    plan = owner.review()
    assert plan["archive_candidates"] == [old.name]
    remove = recovery_rotation.remove_archived_directory

    def interrupt(point, files):
        (point / "data.receipt.json").unlink()
        raise OSError("interrupted history removal")

    monkeypatch.setattr(recovery_rotation, "remove_archived_directory", interrupt)
    with pytest.raises(OSError, match="interrupted"):
        owner.archive_history(plan["plan_digest"], actor="owner:test")
    assert owner.storage.replay_document(old / "data.receipt.json") == {"verified": True}
    monkeypatch.setattr(recovery_rotation, "remove_archived_directory", remove)
    assert owner.archive_history(plan["plan_digest"], actor="owner:test")["archived"] == [old.name]
    assert live.is_dir() and not old.exists()
    assert owner.review()["archived_point_count"] == 1


def test_automatic_rotation_drains_reviewed_history_over_multiple_slices(rotation):
    owner, _ = rotation
    retired = [publish(owner, f"older-{index}", "a") for index in range(17)]
    for point in retired:
        (point / "snapshot").unlink()
    live = publish(owner, "current", "b")
    review = owner.review()
    assert len(review["archive_candidates"]) == 17
    assert not owner.tick()
    assert all(point.exists() for point in retired)

    owner.set_automatic(True)
    assert owner.tick()
    assert sum(point.exists() for point in retired) == 1

    restarted = RecoveryRotation(owner.storage.private, clock=owner.clock)
    assert restarted.tick()
    assert not restarted.tick()
    assert not any(point.exists() for point in retired) and live.is_dir()
    assert restarted.status()["last_review"]["plan_digest"] == review["plan_digest"]


def test_running_legacy_core_blocks_archive(rotation, monkeypatch):
    from adaos.services.node_maintenance import worker

    owner, _ = rotation
    old = publish(owner, "old", "a")
    (old / "snapshot").unlink()
    publish(owner, "live", "b")
    plan = owner.review()
    monkeypatch.setattr(worker, "observation", lambda _: {"active": True, "application_recovery_rotation": 1})
    with pytest.raises(ValueError, match="active Core"):
        owner.archive_history(plan["plan_digest"], actor="owner:test")
    assert old.is_dir()


def test_historical_trial_source_only_protects_reachable_candidates(rotation, monkeypatch):
    from adaos.services.applications.lifecycle_operations import ApplicationLifecycleOperations
    owner, _ = rotation
    orphan = publish(owner, "orphan", "a")
    source = publish(owner, "parent", "b")
    publish(owner, "child", "c")
    monkeypatch.setattr(ApplicationLifecycleOperations, "reference_index", staticmethod(
        lambda *args, **kwargs: {"orphan": ["retained_data_source:unknown_inactive"],
                                "parent": ["retained_data_source:child"], "child": []}))
    assert [row["point_id"] for row in owner.review()["candidates"]] == [orphan.name]
    assert source.is_dir()


def test_capacity_counts_concurrent_reservations(rotation, monkeypatch):
    owner, _ = rotation
    storage = owner.storage
    monkeypatch.setattr(recovery_budget, "volume", lambda _: {"free_bytes": recovery_budget.MIN_FREE_BYTES + 100, "id": "test"})
    reserved, release = Event(), Event()

    def first():
        with recovery_budget.reserve_recovery(storage, storage.logical_root / "old", 60):
            reserved.set()
            assert release.wait(5)

    writer = Thread(target=first)
    writer.start()
    try:
        assert reserved.wait(5)
        with pytest.raises(recovery_budget.RecoveryCapacityError, match="40 bytes"):
            with recovery_budget.reserve_recovery(storage, storage.logical_root / "new", 41):
                pytest.fail("overcommitted recovery admission")
    finally:
        release.set()
        writer.join(5)
    with recovery_budget.reserve_recovery(storage, storage.logical_root / "new", 100):
        pass
