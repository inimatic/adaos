from datetime import datetime, timedelta, timezone
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import time

import pytest

from test_application_lifecycle_operations import operations, verified_operations
from test_native_trial_runtime import activation_record, native_paths
from adaos.services.applications.finalization_runtime import reconcile_finalizations
from adaos.services.applications.lifecycle_operations import ApplicationLifecycleOperations
from adaos.services.applications.runtime_channel import RuntimeChannelConflict
from adaos.services.applications.service import ApplicationServiceError
from adaos.services.root.client import RootHttpError


def test_confirmed_finalization_waits_for_the_serving_operation_profile(verified_operations, monkeypatch):
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.store import ApplicationStore

    ops, subnet, _, candidate = verified_operations
    receipt = confirm(ops, subnet, candidate)
    operation_id = receipt['operation_id']
    before = ops.store.get_operation(operation_id)
    navigation = ApplicationRegistryProjection(ops.state).navigation
    assert navigation.rebuild(ops.store)['status'] == 'ready'
    assert navigation.work_state() == 'operations_unprepared'
    prior_counts = navigation.diagnostics()['process_lookup_counts']
    monkeypatch.setattr(ops.owner, 'application_registry_profile_required', True, raising=False)
    monkeypatch.setattr(ApplicationStore, '_operation_summaries', lambda *_: pytest.fail('serving scan of native history'))
    effects = []

    def publish(_self, operation):
        effects.append(operation.operation_id)
        return {'ok': True}

    monkeypatch.setattr(ApplicationLifecycleOperations, '_effect', publish)
    assert reconcile_finalizations(ops.owner) == []
    assert ops.store.get_operation(operation_id) == before
    assert effects == []
    counts = navigation.diagnostics()['process_lookup_counts']
    assert counts['addressed_operation.profile_unprepared'] > prior_counts.get('addressed_operation.profile_unprepared', 0)
    assert counts.get('addressed_operation.unprepared_fallback', 0) == prior_counts.get('addressed_operation.unprepared_fallback', 0)

    assert navigation.rebuild_operations(ops.store)['status'] == 'ready'
    assert reconcile_finalizations(ops.owner) == [{'operation_id': operation_id, 'status': 'succeeded'}]
    assert reconcile_finalizations(ops.owner) == []
    assert effects == [operation_id]


def test_recovery_relocation_rejects_finalize_before_publication_effects(verified_operations, monkeypatch):
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from adaos.services.applications.transition_observation import operation_task
    from adaos.services.node_maintenance.migration import gate_paths

    ops, subnet, _, candidate = verified_operations
    operation = confirm(ops, subnet, candidate)
    gate, _ = gate_paths(ops.workspace.parent / 'recovery/applications')
    atomic_write_json(gate, {'job_id': 'migration', 'status': 'running'})
    monkeypatch.setattr(ops.__class__, '_effect', lambda *_: pytest.fail('No effect may start during recovery relocation'))
    result = reconcile_finalizations(ops.owner)
    assert result[0]['status'] == 'pending'
    observed = ops.store.get_operation(operation['operation_id'])
    execution = observed.result['execution']
    assert execution['effects_started'] is False
    assert execution['failure'] == {'code': 'RecoveryRelocationInProgress', 'stage': 'preflight'}
    task = operation_task({'operation_id': observed.operation_id, 'status': observed.status,
        'execution_status': execution['status'], 'execution_failure': execution['failure']})
    assert execution['status'] == 'retrying'
    assert task['status'] == 'queued'
    assert 'relocation is in progress' in task['message']
    assert 'No application data was changed' in task['message']
    assert 'error' not in task


def test_exact_finalize_progress_survives_a_later_successful_beta_renewal(verified_operations, monkeypatch):
    from types import SimpleNamespace
    from adaos.sdk import applications
    from adaos.services.artifact_pipeline.activation import WorkspaceSlotPackageConflict
    from adaos.services.applications.finalization_runtime import finalization_failure

    ops, subnet, activations, candidate = verified_operations
    activations.update(candidate.candidate_id, expires_at=(datetime.now(timezone.utc) + timedelta(hours=24)).isoformat())
    blocked = WorkspaceSlotPackageConflict(
        SimpleNamespace(project_id='provider-app', slot_id='provider-slot'),
        SimpleNamespace(key='skill:provider', version='1.0.7', digest='sha256:active'),
        SimpleNamespace(version='1.0.6', digest='sha256:required'))
    operation = confirm(ops, subnet, candidate)
    def reject(*_):
        raise blocked
    monkeypatch.setattr(ops.__class__, '_preflight_finalization', reject)
    assert reconcile_finalizations(ops.owner)[0]['status'] == 'failed'
    failed = ops.store.get_operation(operation['operation_id'])
    assert failed.result['execution']['effects_started'] is False
    assert failed.result['execution']['failure'] == {**finalization_failure(blocked), 'stage': 'preflight'}

    renewal = ops.plan('example', 'renew_beta', actor_ref='user:owner', subnet_ref=subnet,
        capability='applications.plan', idempotency_key='renew-after-failed-acceptance',
        expected_revision=ops.observer.snapshot('example')['revision'])
    assert ops.apply(renewal['operation_id'], plan_digest=renewal['plan_digest'],
        actor_ref='user:owner', subnet_ref=subnet, capability='applications.apply')['status'] == 'succeeded'
    assert ops.observer.snapshot('example')['operation']['action'] == 'renew_beta'
    monkeypatch.setattr(applications, '_service', lambda: ops.service)
    before = ops.store.get_operation(operation['operation_id'])
    observed = applications.get_operation(operation['operation_id'])
    assert observed['status'] == 'failed'
    assert observed['task']['id'] == operation['operation_id']
    assert observed['task']['status'] == 'failed'
    assert 'provider-app uses skill:provider 1.0.7' in observed['task']['error']
    assert 'Beta requires 1.0.6' in observed['task']['error']
    assert 'No application data was changed' in observed['task']['error']
    assert ops.store.get_operation(operation['operation_id']) == before
    renewed = applications.get_operation(renewal['operation_id'])
    assert renewed['task']['id'] == renewal['operation_id']
    assert renewed['task']['status'] == 'completed'


@pytest.mark.parametrize("code", ["CandidateTestSourceUnavailable", "CandidateTestsUnverified"])
def test_blocked_candidate_hands_off_to_one_builder_ticket(verified_operations, monkeypatch, code):
    from adaos.services.applications.operation_activity import activity_snapshot
    from adaos.services.applications.publication_readiness import PublicationPreconditionFailed
    from adaos.services.applications.transition_observation import observed_finalization_task
    from adaos.services.development_tickets import DevelopmentTicketService

    ops, subnet, _, candidate = verified_operations
    first = confirm(ops, subnet, candidate)

    def reject(*_):
        raise PublicationPreconditionFailed(code)

    monkeypatch.setattr(ApplicationLifecycleOperations, "_preflight_finalization", reject)
    monkeypatch.setattr(ApplicationLifecycleOperations, "_effect",
                        lambda *_: pytest.fail("Missing test source must block effects"))
    assert reconcile_finalizations(ops.owner)[0]["status"] == "failed"
    snapshot = ops.observer.snapshot("example")
    assert not snapshot["actions"]["promote_stable"]["eligible"]
    assert snapshot["actions"]["promote_stable"]["reason"] == code
    with pytest.raises(RuntimeChannelConflict, match=code):
        ops.finalize("example", candidate_id=candidate.candidate_id, release_digest=candidate.release_digest,
            expected_revision=snapshot["revision"], actor_ref="user:owner", subnet_ref=subnet,
            capability="applications.publish", idempotency_key="new-review")
    assert not reconcile_finalizations(ops.owner)
    tickets = DevelopmentTicketService(state_dir=ops.state).list_tickets()
    assert len(tickets) == 1
    ticket = tickets[0]
    assert ticket["target_scope"]["digest"] == candidate.release_digest
    assert ticket["metadata"]["application_finalization"]["effects_started"] is False
    operation = ops.store.get_operation(first["operation_id"])
    failure = operation.result["execution"]["failure"]
    assert failure["stage"] == "preflight"
    assert failure["development_ticket_id"] == ticket["ticket_id"]
    task = observed_finalization_task(operation, ops.state)
    assert "Dev tickets" in task["error"]
    assert "next_action" not in task
    row, = activity_snapshot(ops.state, "example", "another-workspace")["items"]
    assert row["task"]["id"] == operation.operation_id
    assert row["next_action"] == {"type": "open_dev_ticket", "ticket_id": ticket["ticket_id"]}
    assert "next_actions" not in row  # Preflight failures can be reviewed afresh, not recovered as applied effects.


def test_retained_test_block_after_effects_exposes_ticket_and_exact_recovery_across_workspaces(verified_operations, monkeypatch):
    import json
    from jsonschema import validate
    from adaos.sdk import applications
    from adaos.services.applications.development import ApplicationDevelopmentCoordinator
    from adaos.services.applications.operation_activity import activity_snapshot
    from adaos.services.applications.dashboard import project_application_dashboard
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep
    from adaos.services.development_tickets import DevelopmentTicketService

    ops, subnet, _, candidate = verified_operations
    old_publication = ApplicationDevelopmentCoordinator(ops.state).execute(
        "publish_to_registry", "example", actor_ref="user:owner", subnet_ref=subnet,
        capability="applications.publish", expected_revision=1, idempotency_key="older-publication",
        intent={"source_webspace_id": "desktop"}, callback=lambda: {"ok": True})
    review = confirm(ops, subnet, candidate)
    operation = ops.store.get_operation(review["operation_id"])
    assert operation.plan["webspace_id"] == "desktop"
    channel = ApplicationRuntimeChannel(ops.state, "example")
    expected = ops.store.list_application_runtime_selections("example")
    selected = expected[0]
    target = replace(selected, source="stable_installation", runtime_root_ref="workspace",
                     revision=selected.revision + 1)

    def unverified(_key):
        raise ValueError("Missing candidate test results")

    with pytest.raises(ValueError, match="Missing candidate test results"):
        ApplicationRuntimeTransition(channel).run(
            f"application-stable:example:{candidate.candidate_id}", contract_digest=operation.plan_digest,
            expected=expected, target=target, publication_review={"review_id": operation.operation_id},
            steps=(TransitionStep("protect_and_adopt_data", lambda _: {"ok": True}),
                   TransitionStep("adopt_configuration", lambda _: {"ok": True}),
                   TransitionStep("publish_verify", unverified)),
        )
    ops.service._transition_operation(operation, "unknown", recovery_reason="ValueError", result={
        **operation.result,
        "execution": {"status": "blocked", "attempts": 1, "failure": {"code": "CandidateTestSourceUnavailable"}},
    })
    monkeypatch.setattr(ApplicationLifecycleOperations, "_effect", lambda *_: pytest.fail("The earlier effects are retained"))
    monkeypatch.setattr(applications, "_service", lambda: ops.service)

    assert reconcile_finalizations(ops.owner) == []
    assert reconcile_finalizations(ops.owner) == []

    tickets = DevelopmentTicketService(state_dir=ops.state).list_tickets()
    assert len(tickets) == 1
    ticket = tickets[0]
    followup = ticket["metadata"]["application_finalization"]
    assert followup["effects_started"] is True
    assert followup["candidate_id"] == candidate.candidate_id
    assert followup["operation_id"] == operation.operation_id
    observed = applications.get_operation(operation.operation_id)
    assert observed["status"] == "unknown"
    assert observed["next_action"] == {"type": "open_dev_ticket", "ticket_id": ticket["ticket_id"]}
    continuation = {"type": "recover_lifecycle", "operation_id": operation.operation_id,
                    "plan_digest": operation.plan_digest, "idempotency_key": operation.idempotency_key}
    assert observed["next_actions"] == [observed["next_action"], continuation]
    assert observed["task"]["progress"] == {"completed": 2, "total": 4}
    assert "Continue the exact Stable operation" in observed["task"]["error"]

    # The provenance Webspace may not be the observer's placement (not even
    # present there). A prior successful publication must not hide this fence.
    before = ops.store.get_operation(operation.operation_id)
    schema = json.loads((Path(__file__).resolve().parents[1] /
                         "src/adaos/abi/applications.operation_activity.v1.json").read_text(encoding="utf8"))["payload_schema"]
    for room in ("desktop", "dev1", "unplaced"):
        activity = activity_snapshot(ops.state, "example", room)
        validate(activity, schema)
        rows = {row["task"]["id"]: row for row in activity["items"]}
        assert rows[old_publication["operation_id"]]["task"]["status"] == "completed"
        row = rows[operation.operation_id]
        assert row["task"]["status"] == "failed"
        assert row["task"]["error_key"] == "StableTestSourceRecoveryRequired"
        assert row["task"]["progress"] == {"completed": 2, "total": 4}
        assert row["next_actions"] == observed["next_actions"]
    assert not activity_snapshot(ops.state, "another-app", "dev1")["items"]
    snapshot = ops.observer.snapshot("example", webspace_id="dev1")
    assert snapshot["operation"]["next_actions"] == observed["next_actions"]
    dashboard = project_application_dashboard({
        "application": {"application_id": "example", "publisher_ref": subnet},
        "lifecycle": snapshot,
        "active_release": {"version": candidate.version, "release_digest": candidate.release_digest},
    }, local_subnet_ref=subnet)
    assert dashboard["busy"]
    assert dashboard["operation"]["operation_id"] == operation.operation_id
    assert dashboard["operation"]["next_actions"] == observed["next_actions"]
    assert ops.store.get_operation(operation.operation_id) == before

    from adaos.services.applications.transition_observation import operation_task_action_fields
    raw = before.to_dict()
    for invalid in ({**raw, "status": "reconciling"},
                    {**raw, "plan": {**raw["plan"], "release_digest": "another-release"}},
                    {**raw, "result": {**raw["result"], "confirmation": {"confirmed": False}}}):
        actions = operation_task_action_fields(invalid)
        assert "next_actions" not in actions
        assert actions.get("next_action", {}).get("type") != "recover_lifecycle"


def test_shared_dependency_preflight_failure_preserves_structured_reason():
    from adaos.services.artifact_pipeline.activation import SharedSkillConflict
    from adaos.services.artifact_pipeline.publication import PublicationError
    from adaos.services.applications.finalization_runtime import finalization_failure, retryable_finalization_error
    from adaos.services.applications.transition_observation import operation_task
    try:
        try:
            raise SharedSkillConflict([{'skill': 'skill:provider', 'active_consumers': ['scenario:desktop'],
                'active_digest': 'sha256:active', 'candidate_digest': 'sha256:reviewed'}])
        except SharedSkillConflict as cause:
            raise PublicationError('workflow publication admission failed') from cause
    except PublicationError as error:
        failure = finalization_failure(error)
        assert failure['code'] == 'SharedSkillConflict'
        assert not retryable_finalization_error(error)
    task = operation_task({'operation_id': 'op', 'status': 'unknown', 'execution_status': 'blocked',
                           'execution_failure': failure})
    assert task['status'] == 'failed'
    assert 'skill:provider' in task['error'] and 'scenario:desktop' in task['error']
    assert 'No application data was moved' in task['error']


@pytest.mark.parametrize('review_id, release_digest, visible', [
    ('exact-operation', 'sha256:reviewed', True),
    ('later-operation', 'sha256:reviewed', False),
    ('exact-operation', 'sha256:other', False),
])
def test_exact_progress_ignores_a_transition_for_another_intent(tmp_path, monkeypatch, review_id, release_digest, visible):
    from types import SimpleNamespace
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition
    from adaos.services.applications.transition_observation import observed_finalization_task
    operation = SimpleNamespace(operation_id='exact-operation', application_id='sample', status='applying', recovery_reason=None,
        revision=2, created_at='2026-11-16T10:00:00Z', updated_at='2026-11-16T10:00:01Z',
        result={'execution': {'status': 'running', 'effects_started': True}},
        plan={'candidate_id': 'candidate', 'release_digest': 'sha256:reviewed'})
    journal = {'intent': {'publication_review': {'review_id': review_id},
        'target': {'release_digest': release_digest}, 'steps': ['protect_and_adopt_data', 'publish_verify']},
        'receipts': {'protect_and_adopt_data': {}}, 'running_step': 'publish_verify'}
    monkeypatch.setattr(ApplicationRuntimeTransition, 'get', lambda self, key:
        journal if key == 'application-stable:sample:candidate' else None)
    before = set(tmp_path.rglob('*'))
    task = observed_finalization_task(operation, tmp_path)
    assert ('progress' in task) is visible
    if visible:
        assert task['progress'] == {'completed': 1, 'total': 3}
    assert set(tmp_path.rglob('*')) == before  # Observation does not create channel state.


def test_finalize_shows_channel_confirmation_after_workspace_cutover(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition
    from adaos.services.applications.transition_observation import observed_finalization_task

    steps = ['protect_and_adopt_data', 'adopt_configuration', 'publish_verify']
    operation = SimpleNamespace(operation_id='acceptance', application_id='sample', status='reconciling', recovery_reason=None,
        revision=8, created_at='2026-11-30T10:00:00Z', updated_at='2026-12-01T10:00:01Z',
        result={'execution': {'status': 'running', 'effects_started': True, 'started_at': '2026-12-01T10:00:01Z'}},
        plan={'candidate_id': 'candidate', 'release_digest': 'sha256:reviewed'})
    record = {'intent': {'publication_review': {'review_id': operation.operation_id},
        'target': {'release_digest': 'sha256:reviewed'}, 'steps': steps},
        'receipts': {step: {'ok': True} for step in steps}, 'completed': True}
    monkeypatch.setattr(ApplicationRuntimeTransition, 'get', lambda self, key: record)

    running = observed_finalization_task(operation, tmp_path)
    assert running['started_at'] == '2026-12-01T10:00:01Z'
    assert running['stage_id'] == 'confirm_stable_channel'
    assert running['progress'] == {'completed': 3, 'total': 4}
    assert running['stages'][-1]['status'] == 'running'

    operation.status = 'succeeded'
    operation.result['execution']['status'] = 'completed'
    completed = observed_finalization_task(operation, tmp_path)
    assert completed['progress'] == {'completed': 4, 'total': 4}
    assert completed['stages'][-1]['status'] == 'completed'


@pytest.mark.parametrize('publication_started', [False, True])
@pytest.mark.parametrize('failure', ['FinalizationBlocked', 'CandidateTestsUnverified'])
def test_legacy_preflight_settles_only_without_a_promotion_journal(verified_operations, monkeypatch, publication_started, failure):
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from adaos.sdk import applications

    ops, subnet, _, candidate = verified_operations
    receipt = confirm(ops, subnet, candidate)
    operation = ops.store.get_operation(receipt['operation_id'])
    execution = {'attempts': 1, 'status': 'blocked', 'failure': {'code': failure}}
    if failure == 'CandidateTestsUnverified':
        execution['effects_started'] = True
    blocked = {**operation.result, 'execution': execution}
    reason = 'ValueError' if failure == 'FinalizationBlocked' else 'PublicationPreconditionFailed'
    ops.service._transition_operation(operation, 'unknown', result=blocked, recovery_reason=reason)
    monkeypatch.setattr(ops.__class__, '_effect', lambda *_: pytest.fail('Historical settlement must be observation only'))
    if publication_started:
        atomic_write_json(ops.state / 'artifact_pipeline/promotions' / f'{candidate.candidate_id}.json',
            {'phase': 'channel_moved', 'release_digest': candidate.release_digest})

    outcomes = reconcile_finalizations(ops.owner)
    monkeypatch.setattr(applications, '_service', lambda: ops.service)
    observed = applications.get_operation(operation.operation_id)
    assert ops.store.get_runtime_selection('desktop', 'example').source == 'local_trial'
    if publication_started:
        assert outcomes == []
        assert observed['status'] == 'unknown'
        if failure == 'CandidateTestsUnverified':
            ticket_id = observed['next_action']['ticket_id']
            assert observed['result']['execution'] == {**execution,
                'failure': {**execution['failure'], 'development_ticket_id': ticket_id}}
        else:
            assert observed['result'] == blocked
    else:
        assert outcomes == [{'operation_id': operation.operation_id, 'status': 'failed'}]
        assert observed['status'] == 'failed'
        assert observed['result']['execution'] == {**execution, 'effects_started': False,
                                                  'failure': {'code': failure, 'stage': 'preflight'}}
        if failure == 'CandidateTestsUnverified':
            assert not reconcile_finalizations(ops.owner)
            observed = applications.get_operation(operation.operation_id)
            assert observed['next_action']['type'] == 'open_dev_ticket'
            assert 'next_action' not in observed['task']
        assert observed['task']['status'] == 'failed'


def test_exact_legacy_cutover_progress_uses_the_retained_original_review(verified_operations, monkeypatch):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep
    from adaos.sdk import applications

    ops, subnet, _, candidate = verified_operations
    receipt = confirm(ops, subnet, candidate)
    operation = ops.store.get_operation(receipt['operation_id'])
    channel = ApplicationRuntimeChannel(ops.state, operation.application_id)
    expected = channel.read()
    target = expected[0].advance(expected_revision=expected[0].revision, source='stable_installation',
        release_digest=candidate.release_digest, runtime_root_ref='workspace')
    def stop(_key):
        raise ValueError('interrupted publication')
    with pytest.raises(ValueError, match='interrupted publication'):
        ApplicationRuntimeTransition(channel).run(f'application-stable:example:{candidate.candidate_id}',
            contract_digest=candidate.release_digest, expected=expected, target=target,
            steps=[TransitionStep('protect_and_adopt_data', lambda _key: {'ok': True}),
                TransitionStep('publish_verify', stop)])
    ops.service._transition_operation(operation, 'unknown', result={**operation.result,
        'execution': {'attempts': 1, 'status': 'blocked', 'failure': {'code': 'FinalizationBlocked'}}},
        recovery_reason='ValueError')

    assert reconcile_finalizations(ops.owner) == []
    monkeypatch.setattr(applications, '_service', lambda: ops.service)
    task = applications.get_operation(operation.operation_id)['task']
    assert task['progress'] == {'completed': 1, 'total': 3}
    assert task['stage_id'] == 'publish_verify'
    assert task['stages'][-2]['status'] == 'failed'
    assert task['stages'][-1]['status'] == 'pending'


def test_shared_dependency_rejection_before_transition_is_terminal_not_an_unknown_fence(verified_operations, monkeypatch):
    from adaos.services.artifact_pipeline.activation import SharedSkillConflict
    ops, subnet, _, candidate = verified_operations
    def blocked(*_):
        raise SharedSkillConflict([{'skill': 'skill:provider', 'active_consumers': ['scenario:desktop']}])
    monkeypatch.setattr(ApplicationLifecycleOperations, '_preflight_finalization', blocked)
    admitted = confirm(ops, subnet, candidate)
    assert reconcile_finalizations(ops.owner) == [{'operation_id': admitted['operation_id'], 'status': 'failed'}]
    op = ops.store.get_operation(admitted['operation_id'])
    assert op.status == 'failed' and op.result['confirmation'] == admitted['result']['confirmation']
    observed = ops.observer.snapshot('example')
    assert observed['transition'] is None and observed['runtime']['source'] == 'local_trial'
    assert observed['actions']['deactivate_beta']['eligible']


def confirm(ops, subnet, candidate, **changes):
    args = dict(candidate_id=candidate.candidate_id, release_digest=candidate.release_digest,
        expected_revision=ops.observer.snapshot('example')['revision'], actor_ref='user:owner',
        subnet_ref=subnet, capability='applications.publish', idempotency_key='confirmed-finalize')
    args.update(changes)
    return ops.finalize('example', **args)


def test_stable_progress_keeps_a_stage_between_preflight_and_the_cutover_journal():
    from adaos.services.applications.transition_observation import operation_task

    task = operation_task({
        "operation_id": "confirmed",
        "action": "promote_stable",
        "status": "reconciling",
        "execution_status": "running",
        "execution_effects_started": True,
    })
    assert task["stage_id"] == "prepare_stable_release"
    assert "source checkpoint" in task["message"]


@pytest.mark.parametrize("fail_inventory", [False, True])
def test_stable_preflight_passes_the_sealed_project_release_to_the_data_binder(
    verified_operations, monkeypatch, fail_inventory,
):
    from types import SimpleNamespace

    from adaos.domain.artifact_release import ProjectRelease
    from adaos.services.applications import lifecycle_operations, local_release_transition
    from adaos.services.applications.transition_observation import observed_finalization_task
    from adaos.services.artifact_pipeline.trial_activation import trial_workspace_root

    ops, subnet, _, candidate = verified_operations
    trial = trial_workspace_root(ops.workspace, candidate.candidate_id)
    (trial / ".adaos/data-transition.json").write_text("{}", encoding="utf-8")
    envelope = ops.store.get_release("example", candidate.release_digest)
    admitted = confirm(ops, subnet, candidate)

    def bind(owner, runtime, release, *, application_id, persist_binding):
        assert isinstance(release, ProjectRelease) and release == envelope.project_release
        assert application_id == "example" and persist_binding is False
        running = ops.store.get_operation(admitted["operation_id"])
        assert running.result["execution"]["effects_started"] is False
        task = observed_finalization_task(running, ops.state)
        assert task["stage_id"] == "data_inventory"
        assert task["progress"]["completed"] > 0
        if fail_inventory:
            raise AttributeError("private.xlsx")
        return SimpleNamespace(verify_stable_adoption_preflight=lambda: None)

    def effect(_ops, operation):
        assert not fail_inventory
        assert operation.result["execution"]["effects_started"] is True
        return {"ok": True}

    monkeypatch.setattr(local_release_transition, "bind_local_data_lifecycle", bind)
    monkeypatch.setattr(ops.__class__, "_effect", effect)
    diagnostics = []
    monkeypatch.setattr(lifecycle_operations._LOG, "error", lambda message, *args: diagnostics.append(message % args))
    expected = "failed" if fail_inventory else "succeeded"
    assert reconcile_finalizations(ops.owner)[0]["status"] == expected
    saved = ops.store.get_operation(admitted["operation_id"])
    if fail_inventory:
        task = observed_finalization_task(saved, ops.state)
        assert any(stage["id"] == "data_inventory" and stage["status"] == "failed" for stage in task["stages"])
        diagnostic, = diagnostics
        assert saved.operation_id in diagnostic and "exception=AttributeError" in diagnostic
        assert "private.xlsx" not in diagnostic and "private.xlsx" not in str(task)


def test_finalize_from_an_unplaced_webspace_uses_the_reviewed_beta_placement(verified_operations, monkeypatch):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel

    ops, subnet, _, candidate = verified_operations
    channel = ApplicationRuntimeChannel(ops.state, 'example')
    selected = channel.read()[0]
    channel.retire()
    ops.store.save_runtime_selection(replace(selected, webspace_id='dev1'), expected_revision=0)
    receipt = confirm(ops, subnet, candidate, webspace_id='desktop')
    assert receipt['plan']['webspace_id'] == 'dev1'
    assert receipt['plan']['requested_webspace_id'] == 'desktop'
    assert receipt['plan']['affected_webspace_ids'] == ['dev1']
    assert confirm(ops, subnet, candidate, webspace_id='desktop') == receipt
    with pytest.raises(RuntimeChannelConflict, match='IdempotencyKeyNamesDifferentLifecycleIntent'):
        confirm(ops, subnet, candidate, webspace_id='dev1')

    def publish(self, operation):
        assert self.store.get_runtime_selection(operation.plan['webspace_id'], 'example').release_digest == candidate.release_digest
        return {'ok': True}
    monkeypatch.setattr(ApplicationLifecycleOperations, '_effect', publish)
    assert reconcile_finalizations(ops.owner) == [{'operation_id': receipt['operation_id'], 'status': 'succeeded'}]
    with pytest.raises(FileNotFoundError):
        ops.store.get_runtime_selection('desktop', 'example')


def test_finalize_of_unplaced_edition_reviews_owner_without_inventing_room(verified_operations, monkeypatch):
    from adaos.domain.application import SelectedRuntimeEdition
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep
    ops, subnet, _, candidate = verified_operations
    channel = ApplicationRuntimeChannel(ops.state, "example")
    current = channel.read_snapshot()
    assert channel.detach_placement(current.placements[0], expected_channel=current.review_payload()) == "detached"
    cut = channel.read_snapshot()
    receipt = confirm(ops, subnet, candidate)
    plan = receipt["plan"]
    assert plan["webspace_id"] is None and plan["requested_webspace_id"] == "desktop"
    assert plan["affected_webspace_ids"] == [] and plan["expected_selections"] == []
    assert plan["expected_channel"] == cut.review_payload()
    def publish(owner, application_id, **kwargs):
        assert kwargs["webspace_id"] is None
        target = SelectedRuntimeEdition(application_id, "stable_installation", candidate.release_digest,
                                        "workspace", cut.edition_revision + 1)
        ApplicationRuntimeTransition(channel).run("tested-finalize", contract_digest=receipt["plan_digest"],
            expected=(), expected_channel=cut.review_payload(), target=target,
            steps=[TransitionStep("verified-fixture-publication", lambda _: {"ok": True})])
        return {"ok": True}
    monkeypatch.setattr("adaos.services.applications.candidate_acceptance.accept_selected_candidate", publish)
    assert reconcile_finalizations(ops.owner) == [{"operation_id": receipt["operation_id"], "status": "succeeded"}]
    assert channel.read_snapshot().placements == ()
    assert channel.read_snapshot().selected_edition.source == "stable_installation"


def test_unplaced_finalize_does_not_reuse_review_after_an_actual_join(verified_operations, monkeypatch):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    ops, subnet, _, candidate = verified_operations
    channel = ApplicationRuntimeChannel(ops.state, "example")
    current = channel.read_snapshot()
    assert channel.detach_placement(current.placements[0], expected_channel=current.review_payload()) == "detached"
    cut = channel.read_snapshot()
    receipt = confirm(ops, subnet, candidate)
    channel.select(cut.selected_edition.place("desktop"), expected_revision=0, join_existing=True,
                   expected_edition_revision=cut.edition_revision)
    monkeypatch.setattr("adaos.services.applications.candidate_acceptance.accept_selected_candidate",
                        lambda *_args, **_kw: pytest.fail("stale reviewed membership cannot publish"))
    assert reconcile_finalizations(ops.owner) == [{"operation_id": receipt["operation_id"], "status": "failed"}]
    assert channel.read_snapshot().selected_edition == cut.selected_edition


def test_confirmation_is_durable_before_ack_and_needs_no_open_browser(verified_operations, monkeypatch):
    ops, subnet, _, candidate = verified_operations
    effects = []
    monkeypatch.setattr(ApplicationLifecycleOperations, '_effect', lambda self, op: effects.append(op.operation_id) or {'ok': True})
    revision = ops.observer.snapshot('example')['revision']
    admitted = confirm(ops, subnet, candidate)
    assert admitted['status'] == 'applying' and effects == []
    assert admitted['result']['confirmation']['plan_digest'] == admitted['plan_digest']
    opening = ops.observer.snapshot('example')
    assert opening['actions']['open']['eligible']
    assert opening['operation']['task']['stage_id'] == 'check_stable_inputs'
    # A lost HTTP acknowledgement repeats the same confirmed intent, even after
    # the lifecycle revision changes; it neither creates another plan nor effect.
    assert confirm(ops, subnet, candidate, expected_revision=revision) == admitted
    assert reconcile_finalizations(ops.owner) == [{'operation_id': admitted['operation_id'], 'status': 'succeeded'}]
    assert effects == [admitted['operation_id']]
    assert reconcile_finalizations(ops.owner) == []
    assert confirm(ops, subnet, candidate, expected_revision=revision)['status'] == 'succeeded'


def test_unconfirmed_plan_and_closed_review_never_start_finalization(verified_operations, monkeypatch):
    ops, subnet, _, candidate = verified_operations
    monkeypatch.setattr(ApplicationLifecycleOperations, '_effect', lambda *_: pytest.fail('Unconfirmed effect'))
    planned = ops.plan('example', 'promote_stable', actor_ref='user:owner', subnet_ref=subnet,
        capability='applications.plan', idempotency_key='review-only',
        expected_revision=ops.observer.snapshot('example')['revision'])
    assert reconcile_finalizations(ops.owner) == []
    assert ops.store.get_operation(planned['operation_id']).status == 'planned'


def test_queued_finalize_blocks_conflicting_plans_and_previously_reviewed_commands(verified_operations, monkeypatch):
    ops, subnet, activations, candidate = verified_operations
    activations.update(candidate.candidate_id, expires_at=(datetime.now(timezone.utc) + timedelta(hours=24)).isoformat())
    prior = ops.plan('example', 'renew_beta', actor_ref='user:owner', subnet_ref=subnet,
        capability='applications.plan', idempotency_key='renew-before-finalize',
        expected_revision=ops.observer.snapshot('example')['revision'])
    admitted = confirm(ops, subnet, candidate)
    snapshot = ops.observer.snapshot('example')
    assert snapshot.get('transition') is None  # The worker has not started yet.
    for name in ('deactivate_beta', 'restore_stable', 'uninstall_beta', 'renew_beta'):
        assert not snapshot['actions'][name]['eligible']
        assert snapshot['actions'][name]['reason'] == 'RuntimeOperationPending'
    with pytest.raises(RuntimeChannelConflict, match='RuntimeOperationPending'):
        ops.plan('example', 'deactivate_beta', actor_ref='user:owner', subnet_ref=subnet,
            capability='applications.plan', idempotency_key='interfering-command', expected_revision=snapshot['revision'])
    monkeypatch.setattr(ApplicationLifecycleOperations, '_effect', lambda *_: pytest.fail('Interfering effect'))
    with pytest.raises(RuntimeChannelConflict, match='RuntimeOperationPending'):
        ops.apply(prior['operation_id'], plan_digest=prior['plan_digest'], actor_ref='user:owner',
            subnet_ref=subnet, capability='applications.apply')
    assert ops.store.get_operation(admitted['operation_id']).status == 'applying'


def test_distinct_concurrent_confirmations_admit_only_one_application_operation(verified_operations):
    ops, subnet, _, candidate = verified_operations
    revision = ops.observer.snapshot('example')['revision']
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(confirm, ops, subnet, candidate, expected_revision=revision,
            idempotency_key=f'independent-confirmation-{idx}') for idx in range(2)]
        successes, rejected = [], []
        for future in futures:
            try:
                successes.append(future.result())
            except RuntimeChannelConflict as exc:
                rejected.append(str(exc))
    assert len(successes) == 1 and rejected == ['RuntimeOperationPending']
    assert len(ops.store.list_operations('example')) == 1


def test_superseded_legacy_unknown_history_does_not_freeze_a_current_installation(verified_operations, monkeypatch):
    ops, subnet, activations, candidate = verified_operations
    activations.update(candidate.candidate_id, expires_at=(datetime.now(timezone.utc) + timedelta(hours=24)).isoformat())
    current = confirm(ops, subnet, candidate)
    original = ops.store.get_operation(current['operation_id'])
    legacy_plan = {**original.plan,'action':'retain_local_beta'}
    from adaos.domain.artifact_release import canonical_payload_digest
    historical = replace(original, operation_id='applifecycle.historical-retention', status='unknown',
        idempotency_key='historical-retention-key',
        created_at='2020-01-01T00:00:00+00:00', updated_at='2020-01-01T00:00:00+00:00',
        plan=legacy_plan, plan_digest=canonical_payload_digest(legacy_plan), result={})
    ops.store.put_operation(historical)
    monkeypatch.setattr(ApplicationLifecycleOperations, '_effect', lambda *_: {'ok':True})
    assert reconcile_finalizations(ops.owner)[0]['status'] == 'succeeded'
    planned=ops.plan('example','renew_beta',actor_ref='user:owner',subnet_ref=subnet,
        capability='applications.plan',idempotency_key='after-completed-operation',
        expected_revision=ops.observer.snapshot('example')['revision'])
    assert planned['status']=='planned'


def test_concurrent_confirmation_replays_the_first_persisted_plan(verified_operations, monkeypatch):
    ops, subnet, _, candidate = verified_operations
    revision = ops.observer.snapshot('example')['revision']
    checks = []
    original = ops._verify_reviewed_beta
    def verify(*args):
        checks.append('verify')
        time.sleep(.05)
        return original(*args)
    monkeypatch.setattr(ops, '_verify_reviewed_beta', verify)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(confirm, ops, subnet, candidate, expected_revision=revision) for _ in range(2)]
        admitted = [future.result() for future in futures]
    assert admitted[0] == admitted[1]
    assert checks == ['verify']
    assert len(ops.store.list_operations('example')) == 1


def test_restart_resumes_same_confirmed_intent_without_new_confirmation(verified_operations, monkeypatch):
    ops, subnet, _, candidate = verified_operations
    admitted = confirm(ops, subnet, candidate)
    calls = []
    def effect(self, op):
        calls.append(op.operation_id)
        if len(calls) == 1:
            raise SystemExit('process interrupted after durable admission')
        return {'ok': True, 'release_digest': candidate.release_digest}
    monkeypatch.setattr(ApplicationLifecycleOperations, '_effect', effect)
    with pytest.raises(SystemExit):
        reconcile_finalizations(ops.owner)
    # Recreate the coordinator from disk; the prepared-review TTL has passed.
    interrupted = ops.store.get_operation(admitted['operation_id'])
    assert interrupted.status == 'reconciling'
    fresh = ApplicationLifecycleOperations(ops.owner)
    assert reconcile_finalizations(fresh.owner, now=datetime.now(timezone.utc) + timedelta(days=1))[0]['status'] == 'succeeded'
    assert calls == [admitted['operation_id'], admitted['operation_id']]
    assert fresh.store.get_operation(admitted['operation_id']).result['ok']


@pytest.mark.parametrize('interruption', [TimeoutError('lost acknowledgement'),
    RootHttpError('connection reset', status_code=0), RootHttpError('gateway timeout', status_code=504),
    RootHttpError('Failed to store draft archive', status_code=500, error_code='draft_store_failed')])
def test_transient_transport_retries_same_intent_but_business_rejection_stops(verified_operations, monkeypatch, interruption):
    ops, subnet, _, candidate = verified_operations
    admitted = confirm(ops, subnet, candidate)
    calls = []
    def effect(self, op):
        calls.append(op.operation_id)
        if len(calls) == 1:
            raise interruption
        raise RootHttpError('Candidate evidence changed', status_code=409)
    monkeypatch.setattr(ApplicationLifecycleOperations, '_effect', effect)
    assert reconcile_finalizations(ops.owner)[0]['status'] == 'pending'
    assert reconcile_finalizations(ops.owner) == []
    assert reconcile_finalizations(ops.owner, now=datetime.now(timezone.utc) + timedelta(minutes=5))[0]['status'] == 'pending'
    assert ops.store.get_operation(admitted['operation_id']).result['execution']['status'] == 'blocked'
    execution = ops.store.get_operation(admitted['operation_id']).result['execution']
    assert execution['failure'] == {'code': 'ReleaseServiceRejected', 'status_code': 409}
    assert 'retry_at' not in execution
    projected = ops.observer.snapshot('example')['operation']
    assert projected['execution_failure'] == execution['failure']
    assert reconcile_finalizations(ops.owner, now=datetime.now(timezone.utc) + timedelta(hours=1)) == []
    assert calls == [admitted['operation_id']] * 2


@pytest.mark.parametrize('status', [0, 408, 429, 500, 502, 503, 504])
def test_root_transport_and_availability_failures_are_retryable(status):
    from adaos.services.applications.finalization_runtime import finalization_failure, retryable_finalization_error
    error = RootHttpError('private upstream message', status_code=status, payload={'token': 'private'})
    assert retryable_finalization_error(error)
    assert finalization_failure(error) == {'code': 'ReleaseServiceUnavailable', 'status_code': status}


@pytest.mark.parametrize('status', [400, 401, 403, 404, 409, 422, 501])
def test_root_rejections_are_not_retried_or_exposed_as_raw_upstream_messages(status):
    from adaos.services.applications.finalization_runtime import finalization_failure, retryable_finalization_error
    error = RootHttpError('private upstream message', status_code=status, payload={'token': 'private'})
    assert not retryable_finalization_error(error)
    assert finalization_failure(error) == {'code': 'ReleaseServiceFailed' if status >= 500 else 'ReleaseServiceRejected', 'status_code': status}


def test_source_checkpoint_failure_is_distinct_from_a_business_rejection():
    from adaos.services.applications.finalization_runtime import finalization_failure
    from adaos.services.applications.transition_observation import operation_task
    failure = finalization_failure(RootHttpError('private body', status_code=500, error_code='draft_store_failed'))
    assert failure == {'code': 'SourceCheckpointUnavailable', 'status_code': 500}
    operation = {'operation_id': 'original', 'status': 'unknown', 'execution_status': 'retrying', 'execution_failure': failure}
    assert 'source checkpoint' in operation_task(operation)['message']
    operation['execution_status'] = 'blocked'
    assert 'source checkpoint' in operation_task(operation)['error']


def test_data_divergence_is_blocked_with_retained_branch_explanation():
    from adaos.services.applications.data_lifecycle import StableDataDiverged
    from adaos.services.applications.finalization_runtime import finalization_failure, retryable_finalization_error
    from adaos.services.applications.transition_observation import operation_task
    error = StableDataDiverged('skill:sample', 'state.sqlite')
    wrapped = RuntimeError('adapter failure')
    wrapped.__cause__ = error
    failure = finalization_failure(wrapped)
    assert failure == {'code': 'StableDataDiverged', 'component_ref': 'skill:sample', 'database': 'state.sqlite'}
    assert not retryable_finalization_error(error)
    task = operation_task({'operation_id': 'original', 'status': 'unknown',
        'execution_status': 'blocked', 'execution_failure': failure})
    assert task['status'] == 'failed' and not task['can_cancel']
    assert 'Both data branches are retained' in task['error']
    assert 'release service' not in task['error']


def test_root_unavailability_stops_after_bounded_retries_with_retained_receipts(verified_operations, monkeypatch):
    ops, subnet, _, candidate = verified_operations
    admitted = confirm(ops, subnet, candidate)
    calls = []
    def effect(self, op):
        calls.append(op.operation_id)
        raise RootHttpError('lost acknowledgement', status_code=0)
    monkeypatch.setattr(ApplicationLifecycleOperations, '_effect', effect)
    for attempt in range(5):
        assert reconcile_finalizations(ops.owner, now=datetime.now(timezone.utc) + timedelta(hours=1))
    op = ops.store.get_operation(admitted['operation_id'])
    assert op.result['confirmation'] == admitted['result']['confirmation']
    execution = dict(op.result['execution'])
    assert datetime.fromisoformat(execution.pop('started_at')).replace(microsecond=0) <= datetime.fromisoformat(op.updated_at)
    assert execution == {'attempts': 5, 'status': 'blocked',
        'effects_started': True,
        'failure': {'code': 'ReleaseServiceUnavailable', 'status_code': 0}}
    assert reconcile_finalizations(ops.owner, now=datetime.now(timezone.utc) + timedelta(hours=2)) == []
    assert calls == [admitted['operation_id']] * 5


@pytest.mark.parametrize('interruption', [SystemExit('process interrupted'),
    RootHttpError('Root connection reset after adoption', status_code=0)])
def test_restart_continues_journal_without_repeating_data_adoption(verified_operations, monkeypatch, interruption):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep
    ops, subnet, _, candidate = verified_operations
    admitted = confirm(ops, subnet, candidate)
    channel = ApplicationRuntimeChannel(ops.state, 'example')
    expected = channel.read()
    target = replace(expected[0], source='stable_installation', runtime_root_ref='workspace', revision=expected[0].revision + 1)
    counts = {'adoption': 0, 'activation': 0}
    def adopt(key):
        counts['adoption'] += 1
        return {'ok': True, 'effect_key': key}
    def activate(key):
        counts['activation'] += 1
        if counts['activation'] == 1:
            raise interruption
        return {'ok': True, 'effect_key': key}
    def effect(self, operation):
        return ApplicationRuntimeTransition(channel).run('application-stable:example:candidate-example',
            contract_digest=candidate.release_digest, expected=expected, target=target,
            steps=[TransitionStep('adopt_data', adopt), TransitionStep('activate', activate)]) | {'ok': True}
    monkeypatch.setattr(ApplicationLifecycleOperations, '_effect', effect)
    if isinstance(interruption, SystemExit):
        with pytest.raises(SystemExit):
            reconcile_finalizations(ops.owner)
    else:
        assert reconcile_finalizations(ops.owner)[0]['status'] == 'pending'
    assert counts == {'adoption': 1, 'activation': 1}
    assert channel.pending_transitions()
    assert reconcile_finalizations(ops.owner, now=datetime.now(timezone.utc) + timedelta(minutes=5))[0]['status'] == 'succeeded'
    assert counts == {'adoption': 1, 'activation': 2}
    assert not channel.pending_transitions()
    assert channel.read()[0].source == 'stable_installation'
    assert channel.read()[0].runtime_root_ref == 'workspace'
    assert ops.store.get_operation(admitted['operation_id']).status == 'succeeded'


@pytest.mark.parametrize('published_pointer_attempt', [False, True])
def test_watchdog_releases_only_the_confirmed_preparation_fence(verified_operations, monkeypatch, published_pointer_attempt):
    from adaos.services.applications.data_lifecycle import LocalApplicationDataLifecycle
    from adaos.services.applications.publication_readiness import PublicationPreconditionFailed
    from adaos.services.artifact_pipeline.publication import PROMOTION_OPERATION_SCHEMA
    from adaos.services.artifact_pipeline.storage import atomic_write_json

    ops, subnet, _, candidate = verified_operations
    admitted = confirm(ops, subnet, candidate)
    lifecycle = LocalApplicationDataLifecycle(state_root=ops.state, private_root=ops.workspace.parent,
        application_id='example', candidate_id=candidate.candidate_id, release_digest=candidate.release_digest,
        stable_digest=None, components=())
    selected = lifecycle.channel.read_snapshot()
    calls = []

    def fail_with_fence():
        if lifecycle.channel.pending_transitions():
            raise PublicationPreconditionFailed('StableDatabaseSnapshotMissing')

    def accept(*_args, **_kwargs):
        calls.append('accept')
        lifecycle.select_stable_attempt()
        return lifecycle.accept_beta(webspace_id='desktop', publish=lambda _: pytest.fail('Preparation failed'))

    monkeypatch.setattr(lifecycle, 'verify_stable_adoption_preflight', fail_with_fence)
    monkeypatch.setattr('adaos.services.applications.candidate_acceptance.accept_selected_candidate', accept)
    monkeypatch.setattr('adaos.services.applications.local_release_transition.bind_local_data_lifecycle',
                        lambda *_args, **_kwargs: lifecycle)
    first = reconcile_finalizations(ops.owner)
    assert first[0]['status'] == 'pending'
    assert len(lifecycle.channel.pending_transitions()) == 1
    blocked = ops.store.get_operation(admitted['operation_id'])
    assert blocked.result['execution']['failure']['code'] == 'StableDatabaseSnapshotMissing'
    assert 'retry_at' not in blocked.result['execution']

    atomic_write_json(ops.state / 'artifact_pipeline/promotions/candidate-example.json', {
        'schema': PROMOTION_OPERATION_SCHEMA, 'candidate_id': candidate.candidate_id,
        'release_digest': candidate.release_digest, 'status': 'paused', 'receipts': {},
        'stable_cutover_started': published_pointer_attempt})
    restarted = ApplicationLifecycleOperations(ops.owner)
    if published_pointer_attempt:
        assert reconcile_finalizations(restarted.owner) == []
        assert lifecycle.channel.pending_transitions()
        assert restarted.store.get_operation(admitted['operation_id']).status == 'unknown'
        assert calls == ['accept']
        return
    assert reconcile_finalizations(restarted.owner) == [{'operation_id': admitted['operation_id'], 'status': 'cancelled'}]
    assert lifecycle.channel.read_snapshot() == selected
    assert not lifecycle.channel.pending_transitions()
    with lifecycle.channel.execution('trial:candidate-example', candidate.release_digest):
        pass
    recovered = restarted.store.get_operation(admitted['operation_id'])
    assert recovered.result['execution']['effects_started'] is False
    assert recovered.result['execution']['failure'] == blocked.result['execution']['failure']
    assert calls == ['accept']


def test_restart_finishes_application_projection_of_committed_cutover(verified_operations, monkeypatch):
    from test_application_promotion_reconciliation import installed_promotion
    from adaos.services.applications.data_lifecycle import LocalApplicationDataLifecycle
    from adaos.services.applications.materialization import request_materialization

    ops, subnet, _, candidate = verified_operations
    admitted = confirm(ops, subnet, candidate)
    lifecycle = LocalApplicationDataLifecycle(state_root=ops.state, private_root=ops.workspace.parent,
        application_id='example', candidate_id=candidate.candidate_id, release_digest=candidate.release_digest,
        stable_digest=None, components=())
    calls = []

    def accept(*_args, **_kwargs):
        calls.append('accept')
        lifecycle.select_stable_attempt()

        def publish(_key):
            installed_promotion(ops, candidate, select_stable=False)
            return {'ok': True, 'release_digest': candidate.release_digest}

        assert lifecycle.accept_beta(webspace_id='desktop', publish=publish)['completed']
        raise SystemExit('cutover committed before the operation result was written')

    monkeypatch.setattr('adaos.services.applications.candidate_acceptance.accept_selected_candidate', accept)
    with pytest.raises(SystemExit):
        reconcile_finalizations(ops.owner)
    cut = lifecycle.channel.read_snapshot()
    assert cut.selected_edition.source == 'stable_installation'
    assert not lifecycle.channel.pending_transitions()
    assert not ops.store.get_channels('example')['channels'].get('stable')

    def adopt(owner, application_id, **kwargs):
        assert kwargs['release_digest'] == candidate.release_digest
        calls.append('project')
        return {'ok': True, 'runtime_refresh': request_materialization(owner, application_id)}

    monkeypatch.setattr('adaos.services.applications.workspace_adoption.adopt_published_workspace', adopt)
    restarted = ApplicationLifecycleOperations(ops.owner)
    assert reconcile_finalizations(restarted.owner) == [{'operation_id': admitted['operation_id'], 'status': 'succeeded'}]
    assert reconcile_finalizations(restarted.owner) == []
    assert calls == ['accept', 'project']
    assert lifecycle.channel.read_snapshot() == cut
    result = restarted.store.get_operation(admitted['operation_id']).result
    assert result['publication']['status'] == 'observed_completed_publication'
    assert result['stable_promotion']['status'] == 'reconciled'
    assert ops.store.get_channels('example')['channels']['stable'] == candidate.release_digest
    assert result['runtime_refresh']['pending']


@pytest.mark.parametrize('changes', [
    {'capability': 'applications.plan'}, {'actor_ref': 'agent:other'},
    {'release_digest': 'sha256:' + '0' * 64}, {'candidate_id': 'another-candidate'},
    {'expected_revision': 'sha256:' + '0' * 64},
])
def test_confirmation_cannot_change_reviewed_authority_or_identity(verified_operations, changes):
    ops, subnet, _, candidate = verified_operations
    with pytest.raises((PermissionError, RuntimeChannelConflict, FileNotFoundError, ApplicationServiceError)):
        confirm(ops, subnet, candidate, **changes)
    assert ops.store.list_operations('example') == ()


def test_operation_progress_invalidates_existing_lifecycle_stream(verified_operations):
    ops, subnet, _, candidate = verified_operations
    from adaos.services.applications.lifecycle_runtime import observe_lifecycle_leases
    from adaos.services.applications.lifecycle_events import LifecycleEvents
    observe_lifecycle_leases(ops.owner)
    cursor = LifecycleEvents(ops.state).poll()['cursor']
    admitted = confirm(ops, subnet, candidate)
    assert observe_lifecycle_leases(ops.owner)['changed'] == 1
    events = LifecycleEvents(ops.state).poll(cursor=cursor)
    assert events['events'][0]['observation']['operation']['operation_id'] == admitted['operation_id']
    assert 'applications.detail' in events['invalidates']
