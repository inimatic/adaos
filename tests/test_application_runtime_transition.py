from dataclasses import replace

import pytest

from adaos.domain.application import RuntimeSelection, SelectedRuntimeEdition
from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict, RuntimeTransitionPending
from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep


DIGEST = "sha256:" + "a" * 64


def initial(root):
    channel = ApplicationRuntimeChannel(root, "sample")
    stable = RuntimeSelection(webspace_id="desktop", application_id="sample", source="stable_installation",
                              release_digest=DIGEST, runtime_root_ref="workspace", revision=1)
    channel.select(stable, expected_revision=0)
    beta = replace(stable, source="local_trial", runtime_root_ref="trial:candidate", revision=2)
    return channel, stable, beta


def test_transition_fences_both_channels_and_commits_all_webspaces(tmp_path):
    channel, stable, beta = initial(tmp_path)
    channel.select(replace(stable, webspace_id="mobile"), expected_revision=0)
    expected = channel.read()
    review = channel.read_snapshot().review_payload()
    effects = []

    def migrate(key):
        for root in ["workspace", "trial:candidate"]:
            with pytest.raises(RuntimeTransitionPending, match="fenced") as fenced:
                with channel.execution(root, DIGEST):
                    pytest.fail("No runtime may run during migration")
            assert fenced.value.application_id == "sample"
            assert fenced.value.operation_ids == ("cycle1",)
        with pytest.raises(RuntimeChannelConflict, match="fenced"):
            channel.select(beta, expected_revision=1)
        effects.append(key)
        return {"ok": True, "snapshot_digest": DIGEST}

    steps = [TransitionStep("snapshot-and-migrate", migrate)]
    runner = ApplicationRuntimeTransition(channel)
    result = runner.run("cycle1", contract_digest=DIGEST, expected=expected, expected_channel=review,
                        target=beta, steps=steps)
    assert result["completed"]
    assert len(effects) == 1
    assert {v.runtime_root_ref for v in channel.read()} == {"trial:candidate"}
    assert {v.revision for v in channel.read()} == {2}
    with channel.execution("trial:candidate", DIGEST):
        pass
    assert runner.run("cycle1", contract_digest=DIGEST, expected=expected, expected_channel=review,
                      target=beta, steps=steps) == result
    assert len(effects) == 1


def test_native_observation_reads_selection_and_pending_in_one_transaction(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from adaos.services.applications.store import ApplicationStore

    channel, stable, beta = initial(tmp_path)
    before = channel.read_snapshot()
    runner = ApplicationRuntimeTransition(channel)
    attempts = []
    def effect(key):
        attempts.append(key)
        if len(attempts) == 1:
            raise RuntimeError("fixture interruption")
        return {"ok": True}

    kwargs = dict(contract_digest=DIGEST, expected=before.placements,
                  expected_channel=before.review_payload(), target=beta,
                  steps=[TransitionStep("apply", effect)])
    with pytest.raises(RuntimeError, match="fixture interruption"):
        runner.run("observed", **kwargs)
    with channel._connection() as connection:
        # Retain the same pending journal in its previous schema.
        connection.execute("DROP INDEX IF EXISTS transitions_pending")
    real_connection = ApplicationRuntimeChannel._connection
    opens = []
    @contextmanager
    def counted(owner, **options):
        opens.append(owner.application_id)
        with real_connection(owner, **options) as con:
            yield con
    store = ApplicationStore(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(ApplicationRuntimeChannel, "_connection", counted)
        patch.setattr(ApplicationRuntimeChannel, "pending_transitions",
                      lambda *_: pytest.fail("second transition observation"))
        pending = store.observe_application_runtime_channel("sample")
        assert pending.snapshot == before
        assert pending.transition_pending
        assert [item["operation_id"] for item in pending.pending_transitions] == ["observed"]
        assert opens == ["sample"]
    with channel._connection() as connection:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='transitions_pending'"
        ).fetchone() is None
    result = runner.run("observed", **kwargs)
    assert result["completed"] and attempts[0] == attempts[1]
    with channel._connection() as connection:
        lookup = connection.execute("EXPLAIN QUERY PLAN SELECT document FROM transitions WHERE completed=0").fetchone()
        assert "transitions_pending" in lookup[3]
    observed = store.observe_application_runtime_channel("sample")
    assert not observed.transition_pending
    assert observed.snapshot.review_payload() == result["completed_channel"]


def test_progress_observes_live_step_failure_and_exact_resume_without_private_error(tmp_path):
    from adaos.services.applications.transition_observation import observe_transition

    channel, stable, beta = initial(tmp_path)
    runner = ApplicationRuntimeTransition(channel)
    fail = True

    def effect(_key):
        progress = observe_transition(runner.get('progress'))
        assert progress['status'] == 'applying'
        assert progress['phase'] == 'adopt'
        assert progress['next_action'] == 'wait'
        if fail:
            raise ValueError('private business record must never enter progress')
        return {'ok': True}

    steps = [TransitionStep('adopt', effect)]
    with pytest.raises(ValueError):
        runner.run('progress', contract_digest=DIGEST, expected=[stable], target=beta, steps=steps)
    progress = observe_transition(runner.get('progress'))
    assert progress['status'] == 'recovery_required'
    assert progress['failure'] == {'code': 'TransitionStepFailed', 'exception_type': 'ValueError'}
    assert 'private business' not in str(progress)
    assert progress['retry_allowed'] is False
    assert progress['runtime_fenced'] is True
    fail = False
    result = runner.run('progress', contract_digest=DIGEST, expected=[stable], target=beta, steps=steps)
    assert observe_transition(result)['status'] == 'succeeded'
    assert observe_transition(result)['completed_steps'] == ['adopt']


def test_stale_worker_marker_is_not_evidence_of_active_execution():
    import os
    from adaos.services.applications.transition_observation import observe_transition
    record = {'operation_id': 'interrupted', 'progress': {'state': 'applying',
        'worker_pid': os.getpid(), 'worker_id': 'no-longer-running'}}
    assert observe_transition(record)['status'] == 'recovery_required'


def test_crash_retains_fence_and_resumes_only_unacknowledged_effect(tmp_path):
    channel, stable, beta = initial(tmp_path)
    calls = []
    fail = True

    def snapshot(key):
        calls.append(("snapshot", key))
        return {"ok": True}

    def migrate(key):
        calls.append(("migrate", key))
        if fail:
            raise SystemExit("simulated process interruption after effect")
        return {"ok": True}

    steps = [TransitionStep("snapshot", snapshot), TransitionStep("migrate", migrate)]
    with pytest.raises(SystemExit):
        ApplicationRuntimeTransition(channel).run("cycle1", contract_digest=DIGEST, expected=[stable], target=beta, steps=steps)
    restored = ApplicationRuntimeChannel(tmp_path, "sample")
    with pytest.raises(RuntimeChannelConflict, match="fenced"):
        with restored.execution("workspace", DIGEST):
            pass
    fail = False
    result = ApplicationRuntimeTransition(restored).run("cycle1", contract_digest=DIGEST, expected=[stable], target=beta, steps=steps)
    assert result["completed"]
    assert [name for name, _ in calls] == ["snapshot", "migrate", "migrate"]
    assert calls[1][1] == calls[2][1]


def test_pending_transition_cannot_be_replaced_or_relabelled(tmp_path):
    channel, stable, beta = initial(tmp_path)
    runner = ApplicationRuntimeTransition(channel)
    steps = [TransitionStep("effect", lambda _: {"ok": False})]
    with pytest.raises(RuntimeChannelConflict, match="not verified"):
        runner.run("cycle1", contract_digest=DIGEST, expected=[stable], target=beta, steps=steps)
    with pytest.raises(RuntimeChannelConflict, match="different intent"):
        runner.run("cycle1", contract_digest="sha256:" + "b" * 64, expected=[stable], target=beta, steps=steps)
    with pytest.raises(RuntimeChannelConflict, match="fenced"):
        runner.run("cycle2", contract_digest=DIGEST, expected=[stable], target=beta, steps=steps)


def test_busy_runtime_prevents_any_effect_and_stale_intent_is_rejected(tmp_path):
    channel, stable, beta = initial(tmp_path)
    runner = ApplicationRuntimeTransition(channel)
    steps = [TransitionStep("effect", lambda _: pytest.fail("Must not start effects"))]
    with channel.execution("workspace", DIGEST):
        with pytest.raises(RuntimeChannelConflict, match="executing"):
            runner.run("cycle1", contract_digest=DIGEST, expected=[stable], target=beta, steps=steps)
    channel.select(beta, expected_revision=1)
    with pytest.raises(RuntimeChannelConflict, match="changed before"):
        runner.run("cycle1", contract_digest=DIGEST, expected=[stable], target=beta, steps=steps)


@pytest.mark.parametrize('use_snapshot', [False, True])
def test_new_release_components_are_fenced_before_selection_commits(tmp_path, monkeypatch, use_snapshot):
    from types import SimpleNamespace
    from adaos.services.applications import runtime_selection

    channel, stable, beta = initial(tmp_path)
    beta = replace(beta, release_digest="sha256:" + "b" * 64)

    def release(_app, digest):
        name = "new_skill" if digest == beta.release_digest else "old_skill"
        return SimpleNamespace(project_release=SimpleNamespace(components=[SimpleNamespace(kind="skill", artifact_id=name)]))

    store = SimpleNamespace(list_runtime_selections=lambda: channel.read(), get_release=release)
    if use_snapshot:
        store.runtime_selection_snapshot = lambda **kw: ApplicationRuntimeChannel.read_catalog_snapshot(tmp_path, **kw)[:2]
        def forbidden_scan():
            pytest.fail('snapshot-aware admission must not repeat the catalog scan')
        store.list_runtime_selections = forbidden_scan
    monkeypatch.setattr(runtime_selection, "ApplicationStore", lambda _: store)
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path, runtime_channel_ref="trial:candidate"))

    def activate(_key):
        assert ApplicationRuntimeChannel.list_selections(tmp_path) == (stable,)
        assert beta in ApplicationRuntimeChannel.list_selections(tmp_path, include_pending=True)
        pending_apps: set[str] = set()
        selected, targets, _ = ApplicationRuntimeChannel.read_catalog_snapshot(
            tmp_path, include_pending=False, pending_application_ids=pending_apps,
        )
        assert selected == (stable,) and not targets and pending_apps == {"sample"}
        with pytest.raises(RuntimeChannelConflict, match="fenced"):
            with runtime_selection.application_execution(ctx, "new_skill"):
                pytest.fail("New skill must not escape pending application cutover")
        return {"ok": True}

    ApplicationRuntimeTransition(channel).run("cycle1", contract_digest=DIGEST, expected=[stable], target=beta,
                                               steps=[TransitionStep("activate", activate)])
    assert ApplicationRuntimeChannel.list_selections(tmp_path, include_pending=True) == (beta,)


def test_failed_transition_can_be_aborted_without_success_or_target_admission(tmp_path):
    channel, stable, beta = initial(tmp_path)
    runner = ApplicationRuntimeTransition(channel)
    steps = [TransitionStep("migrate", lambda _: {"ok": False})]
    with pytest.raises(RuntimeChannelConflict):
        runner.run("cycle1", contract_digest=DIGEST, expected=[stable], target=beta, steps=steps)
    calls = []

    def restore(key):
        calls.append(key)
        with pytest.raises(RuntimeChannelConflict, match="fenced"):
            with channel.execution("workspace", DIGEST):
                pass
        return {"ok": True}

    recovery = [TransitionStep("restore", restore)]
    result = runner.abort("cycle1", contract_digest=DIGEST, steps=recovery)
    assert result["aborted"] and not result["completed"]
    assert channel.read() == (stable,)
    assert ApplicationRuntimeChannel.list_selections(tmp_path, include_pending=True) == (stable,)
    with channel.execution("workspace", DIGEST):
        pass
    assert runner.abort("cycle1", contract_digest=DIGEST, steps=recovery) == result
    assert len(calls) == 1
    with pytest.raises(RuntimeChannelConflict, match="cancelled"):
        runner.run("cycle1", contract_digest=DIGEST, expected=[stable], target=beta, steps=steps)
    completed = runner.run("cycle2", contract_digest=DIGEST, expected=[stable], target=beta,
                          steps=[TransitionStep("migrate", lambda _: {"ok": True})])
    assert completed["completed"]


def test_interrupted_recovery_replays_exact_step_and_keeps_fence(tmp_path):
    channel, stable, beta = initial(tmp_path)
    runner = ApplicationRuntimeTransition(channel)
    steps = [TransitionStep("migrate", lambda _: {"ok": False})]
    with pytest.raises(RuntimeChannelConflict):
        runner.run("cycle1", contract_digest=DIGEST, expected=[stable], target=beta, steps=steps)
    keys = []

    def interrupted(key):
        keys.append(key)
        raise SystemExit("lost recovery acknowledgement")

    with pytest.raises(SystemExit):
        runner.abort("cycle1", contract_digest=DIGEST, steps=[TransitionStep("restore", interrupted)])
    with pytest.raises(RuntimeChannelConflict, match="recovering"):
        runner.run("cycle1", contract_digest=DIGEST, expected=[stable], target=beta, steps=steps)
    with pytest.raises(RuntimeChannelConflict, match="fenced"):
        with channel.execution("workspace", DIGEST):
            pass
    with pytest.raises(RuntimeChannelConflict, match="intent changed"):
        runner.abort("cycle1", contract_digest=DIGEST, steps=[TransitionStep("skip", lambda _: {"ok": True})])
    result = runner.abort("cycle1", contract_digest=DIGEST, steps=[TransitionStep("restore", lambda key: keys.append(key) or {"ok": True})])
    assert result["aborted"] and keys[0] == keys[1]


def test_recovery_rejects_wrong_contract_and_completed_transition(tmp_path):
    channel, stable, beta = initial(tmp_path)
    runner = ApplicationRuntimeTransition(channel)
    runner.run("cycle1", contract_digest=DIGEST, expected=[stable], target=beta,
               steps=[TransitionStep("migrate", lambda _: {"ok": True})])
    steps = [TransitionStep("restore", lambda _: pytest.fail("Must not restore"))]
    with pytest.raises(RuntimeChannelConflict, match="exact retained"):
        runner.abort("cycle1", contract_digest="sha256:" + "b" * 64, steps=steps)
    with pytest.raises(RuntimeChannelConflict, match="Completed"):
        runner.abort("cycle1", contract_digest=DIGEST, steps=steps)


def unplaced(channel):
    """Produce the unplaced source through the ordinary native owner."""
    for placement in channel.read_snapshot().placements:
        before = channel.read_snapshot()
        assert channel.detach_placement(placement, expected_channel=before.review_payload()) == "detached"
    return channel.read_snapshot()


def test_reviewed_channel_rejects_placement_set_aba_even_with_identical_records(tmp_path):
    channel, stable, beta = initial(tmp_path)
    before = channel.read_snapshot()
    cut = unplaced(channel)
    # The exact same placement value can return after detaching. The native
    # monotone membership revision still distinguishes the reviewed cut.
    channel.select(stable, expected_revision=0, join_existing=True,
                   expected_edition_revision=cut.edition_revision)
    actual = channel.read_snapshot()
    assert actual.placements == before.placements
    assert actual.placements_revision == before.placements_revision + 2
    runner = ApplicationRuntimeTransition(channel)
    steps = [TransitionStep("effect", lambda _: pytest.fail("stale membership may not start effects"))]
    with pytest.raises(RuntimeChannelConflict, match="changed before"):
        runner.run("stale", contract_digest=DIGEST, expected=before.placements,
                   expected_channel=before.review_payload(), target=beta, steps=steps)
    with pytest.raises(RuntimeChannelConflict, match="changed before"):
        runner.run("legacy-stale", contract_digest=DIGEST, expected=before.placements,
                   target=beta, steps=steps)
    assert runner.get("stale") is None


def test_unplaced_transition_fences_logical_target_and_recovers_exact_cut(tmp_path):
    channel, stable, _beta = initial(tmp_path)
    original = unplaced(channel)
    target = SelectedRuntimeEdition("sample", "local_trial", "sha256:" + "b" * 64,
                                    "trial:candidate", original.edition_revision + 1)
    runner = ApplicationRuntimeTransition(channel)
    effects = []

    def interrupt(key):
        effects.append(key)
        selected, pending, identities = channel.read_catalog_snapshot(tmp_path, include_pending=True)
        assert selected == () and pending == (target,) and identities == {"sample"}
        with pytest.raises(RuntimeTransitionPending):
            with channel.execution("workspace", stable.release_digest,
                                   expected_edition=(original.edition_revision, stable.source)):
                pytest.fail("Logical source must remain fenced")
        raise SystemExit("lost effect acknowledgement")

    with pytest.raises(RuntimeChannelConflict, match="exact reviewed channel"):
        runner.run("unreviewed", contract_digest=DIGEST, expected=(), target=target,
                   steps=[TransitionStep("effect", interrupt)])
    with pytest.raises(RuntimeChannelConflict, match="changed before"):
        runner.retire_reviewed("unreviewed-retire", contract_digest=DIGEST, expected=(),
                               steps=[TransitionStep("effect", interrupt)])
    with pytest.raises(SystemExit):
        runner.run("cycle", contract_digest=DIGEST, expected=(), expected_channel=original.review_payload(),
                   target=target, steps=[TransitionStep("effect", interrupt)])
    record = runner.get("cycle")
    assert record["intent"]["expected_channel"] == original.review_payload()
    assert record["intent"]["expected"] == []
    assert record["intent"]["target"] == target.to_dict()
    assert channel.read_snapshot() == original
    recovered = ApplicationRuntimeTransition(ApplicationRuntimeChannel(tmp_path, "sample"))
    result = recovered.run("cycle", contract_digest=DIGEST, expected=(),
        expected_channel=original.review_payload(), target=target,
        steps=[TransitionStep("effect", lambda key: effects.append(key) or {"ok": True})])
    assert result["completed"] and effects[0] == effects[1]
    current = channel.read_snapshot()
    assert result["completed_channel"] == current.review_payload()
    assert current.selected_edition.matches(target)
    assert current.edition_revision == target.revision
    assert current.placements == ()
    assert current.placements_revision == original.placements_revision
    assert channel.read_catalog_snapshot(tmp_path, include_pending=True)[1] == ()
    with channel.execution(target.runtime_root_ref, target.release_digest,
                           expected_edition=(target.revision, target.source)):
        pass
    # The exact completed operation can be read, but a stale empty review
    # cannot become a fresh retirement of the new edition.
    with pytest.raises(RuntimeChannelConflict, match="changed before"):
        runner.retire_reviewed("stale-retire", contract_digest=DIGEST, expected=(),
            expected_channel=original.review_payload(), steps=[TransitionStep("effect", interrupt)])


def test_unplaced_rejection_restores_edition_without_placing_or_replaying(tmp_path):
    channel, stable, _beta = initial(tmp_path)
    source = unplaced(channel)
    target = SelectedRuntimeEdition("sample", "local_trial", "sha256:" + "b" * 64,
                                    "trial:candidate", source.edition_revision + 1)
    runner = ApplicationRuntimeTransition(channel)
    runner.run("beta", contract_digest=DIGEST, expected=(), expected_channel=source.review_payload(),
               target=target, steps=[TransitionStep("prepare", lambda _: {"ok": True})])
    beta = channel.read_snapshot()
    calls = []

    def restore(key):
        calls.append(key)
        _, pending, _ = channel.read_catalog_snapshot(tmp_path, include_pending=True)
        assert len(pending) == 1 and isinstance(pending[0], SelectedRuntimeEdition)
        assert pending[0].matches(stable) and pending[0].revision == beta.edition_revision + 1
        assert channel.read_snapshot() == beta
        return {"ok": True}

    result = runner.reject_completed("beta", contract_digest=DIGEST, expected_current=(),
        expected_current_channel=beta.review_payload(), steps=[TransitionStep("restore", restore)])
    assert result["completed"] and result["intent"]["restored"] == []
    restored = channel.read_snapshot()
    assert restored.selected_edition.matches(stable)
    assert restored.edition_revision == source.edition_revision + 2
    assert restored.placements == () and restored.placements_revision == source.placements_revision
    assert runner.reject_completed("beta", contract_digest=DIGEST, expected_current=(),
        expected_current_channel=beta.review_payload(), steps=[TransitionStep("restore", restore)]) == result
    assert len(calls) == 1
    # Same edition identity and empty placement membership are not the old source.
    with pytest.raises(RuntimeChannelConflict, match="changed before"):
        runner.retire_reviewed("aba", contract_digest=DIGEST, expected=(),
            expected_channel=source.review_payload(), steps=[TransitionStep("retire", restore)])
    retired = runner.retire_reviewed("retire", contract_digest=DIGEST, expected=(),
        expected_channel=restored.review_payload(), steps=[TransitionStep("retire", lambda _: {"ok": True})])
    assert retired["completed"]
    assert channel.read_snapshot().selected_edition is None
    assert channel.read_snapshot().edition_revision == restored.edition_revision + 1


def test_retained_legacy_effect_key_is_not_rewritten_when_header_is_adopted(tmp_path):
    import hashlib
    from adaos.services.applications.runtime_transition import _json
    channel, stable, beta = initial(tmp_path)
    # Pre-header journal written by the original placement-only owner.
    intent = {"contract_digest": DIGEST, "expected": [stable.to_dict()],
              "target": beta.to_dict(), "steps": ["effect"]}
    fingerprint = hashlib.sha256(_json(intent).encode()).hexdigest()
    record = {"schema": "adaos.application.runtime_transition.v1", "operation_id": "legacy",
              "fingerprint": fingerprint, "intent": intent, "completed": False,
              "receipts": {}, "running_step": "effect"}
    with channel._connection() as db:
        db.execute("BEGIN EXCLUSIVE")
        db.execute("CREATE TABLE transitions (operation_id TEXT PRIMARY KEY, completed INTEGER NOT NULL, document TEXT NOT NULL)")
        db.execute("INSERT INTO transitions VALUES (?, 0, ?)", ("legacy", _json(record)))
        db.commit()
    keys = []
    resumed = ApplicationRuntimeTransition(channel).run("legacy", contract_digest=DIGEST, expected=[stable],
        target=beta, steps=[TransitionStep("effect", lambda key: keys.append(key) or {"ok": True})])
    assert resumed["completed"] and resumed["fingerprint"] == fingerprint and resumed["intent"] == intent
    assert keys == [hashlib.sha256(_json(["sample", "legacy", fingerprint, "effect"]).encode()).hexdigest()]
