from types import SimpleNamespace

import pytest

from adaos.services.root import client as module
from adaos.services.root.client import RootHttpClient, RootHttpError
from adaos.services.root.service import CheckpointPreflightUnavailable


@pytest.mark.parametrize('status', [0, 502, 503, 504])
def test_draft_read_recovers_transient_ingress_without_changing_request(monkeypatch, status):
    calls, clock = [], [0.0]
    def request(method, endpoint, **kwargs):
        calls.append((method, endpoint, kwargs))
        assert method == 'GET'  # A read retry never includes a Forge write.
        if len(calls) < 3:
            raise RootHttpError('temporary', status_code=status)
        return {'commit': 'exact', 'metadata': {'change_id': 'same'}}
    def sleep(delay): clock[0] += delay
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    client = RootHttpClient(base_url='https://example.invalid')
    monkeypatch.setattr(RootHttpClient, '_request', lambda self, *args, **kwargs: request(*args, **kwargs))
    result = client.get_draft_info(kind='scenarios', name='photo', node_id='node', timeout=3)
    assert result == {'commit': 'exact', 'metadata': {'change_id': 'same'}}
    assert len(calls) == 3 and clock[0] == .75
    assert all(c[1] == '/v1/scenarios/draft' and c[2]['params'] == {'name': 'photo', 'node_id': 'node'} for c in calls)
    assert all(0 < c[2]['timeout'] <= 3 for c in calls)


@pytest.mark.parametrize('status', [400, 401, 403, 404, 409, 429, 500])
def test_draft_read_preserves_definitive_or_unclassified_refusal(monkeypatch, status):
    calls = []
    error = RootHttpError('explicit refusal', status_code=status)
    def request(*args, **kwargs):
        calls.append((args, kwargs))
        raise error
    client = RootHttpClient(base_url='https://example.invalid')
    monkeypatch.setattr(RootHttpClient, '_request', lambda self, *args, **kwargs: request(*args, **kwargs))
    with pytest.raises(RootHttpError) as caught:
        client.get_draft_info(kind='skills', name='photo', node_id='node')
    assert caught.value is error and len(calls) == 1


def test_draft_read_exhaustion_stays_bounded_and_does_not_fabricate_absence(monkeypatch):
    clock, calls = [0.0], []
    def sleep(delay): clock[0] += delay
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    def request(*args, **kwargs):
        calls.append(kwargs)
        raise RootHttpError('still unavailable', status_code=503)
    client = RootHttpClient(base_url='https://example.invalid')
    monkeypatch.setattr(RootHttpClient, '_request', lambda self, *args, **kwargs: request(*args, **kwargs))
    with pytest.raises(RootHttpError):
        client.get_draft_info(kind='scenarios', name='photo', node_id='node', timeout=.3)
    assert len(calls) == 3 and 0 < clock[0] < .3


def test_draft_read_reserves_budget_after_a_real_timeout(monkeypatch):
    clock, calls = [0.0], []
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: clock[0],
        sleep=lambda delay: clock.__setitem__(0, clock[0] + delay)))
    def request(*args, **kwargs):
        assert args[0] == 'GET'
        calls.append(kwargs['timeout'])
        if len(calls) < 3:
            clock[0] += kwargs['timeout']
            raise RootHttpError('connection timed out', status_code=0)
        return {'commit': 'observed'}
    client = RootHttpClient(base_url='https://example.invalid')
    monkeypatch.setattr(RootHttpClient, '_request', lambda self, *args, **kwargs: request(*args, **kwargs))
    assert client.get_draft_info(kind='skills', name='fixture', node_id='node', timeout=15) == {'commit': 'observed'}
    assert len(calls) == 3 and all(0 < x < 15 for x in calls) and clock[0] < 15


@pytest.mark.parametrize('unresolved', [False, True])
def test_checkpoint_owner_retains_distinct_write_outcomes_without_secret_payload(unresolved):
    cause = RootHttpError('private upstream body', status_code=503, payload={'token': 'private'})
    error = CheckpointPreflightUnavailable(unresolved_write=unresolved, cause=cause)
    details = error.recovery_context
    assert details['phase'] == ('reconciliation' if unresolved else 'preflight')
    assert details['write_outcome'] == ('unresolved' if unresolved else 'not_started')
    assert details['status_code'] == 503 and details['cause_type'] == 'RootHttpError'
    assert details['recovery_command'] == 'reconcile_checkpoint'
    assert details['model_rerun_required'] is False and 'private' not in str(details)


def test_checkpoint_reconciliation_queues_existing_no_model_worker_in_background():
    from adaos.services.builder.automation import BuilderAutomationService
    current = {'session_id': 'session', 'status': 'failed', 'current_task_id': 'task.same',
               'change_id': 'change.same', 'task': {'status': 'completed'}, 'last_result': {'status': 'completed'},
               'last_failure': {'stage': 'forge_checkpoint'},
               'completion_readiness': {'vcs_checkpoints': [{'ok': False, 'kind': 'scenario', 'name': 'photo'}]}}
    launches = []
    class Service(BuilderAutomationService):
        def get_session(self, *args): return current
        def refresh_session(self, value): return value
        def _save_session(self, value, **kwargs): current.update(value)
        def _launch_worker(self, session_id, **kwargs): launches.append((session_id, kwargs))
        def project_session(self, value): return {'status': value['status']}
        def _finalize_completed_session(self, value): raise AssertionError('Do not block the chat request')
    service = object.__new__(Service); service.background = True
    result = service.reconcile_checkpoint(object_type='scenario', object_id='photo')
    assert result['status'] == 'automation_recovery_queued' and result['model_started'] is False
    assert launches == [('session', {'recovery_only': True})]
    assert current['current_task_id'] == 'task.same' and current['change_id'] == 'change.same'
    assert current['reconciliation_history'][-1]['mode'] == 'retry_exact'
    assert current['progress']['status'] == current['status'] == 'commit_ready'
    assert current['progress']['stage'] == 'checkpoint_reconciliation'


@pytest.mark.parametrize('unresolved,changed,expected_calls', [(False, False, 3), (True, False, 1), (False, True, 1)])
def test_builder_retained_worker_waits_for_read_only_dependency_recovery(monkeypatch, unresolved, changed, expected_calls):
    from adaos.services.builder import automation as worker_module
    from adaos.services.builder.automation import BuilderAutomationService

    clock, calls, verified = [0.0], [], []
    monkeypatch.setattr(worker_module, 'time', SimpleNamespace(monotonic=lambda: clock[0],
        sleep=lambda delay: clock.__setitem__(0, clock[0] + delay)))
    class Owner(BuilderAutomationService):
        def _verify_coverage_recovery_sources(self, session, refs):
            verified.extend(refs)
            if changed:
                raise ValueError('DEV source changed')
    owner = object.__new__(Owner)
    result = {'task_id': 'task.exact', 'commit_hash': 'a' * 40}
    session = {'current_task_id': 'task.exact', 'change_id': 'change.exact', 'last_result': result,
        'task': {'task_id': 'task.exact', 'status': 'completed', 'result': result}}
    kwargs = {'kind': 'skill', 'artifact_id': 'fixture', 'metadata': {'change_id': 'change.exact'}}
    def checkpoint(**kw):
        calls.append(kw)
        if len(calls) < 3:
            clock[0] += 15
            raise CheckpointPreflightUnavailable(unresolved_write=unresolved,
                cause=RootHttpError('connection unavailable', status_code=0))
        return {'ok': True, 'commit': 'verified'}
    remote = SimpleNamespace(checkpoint_artifact=checkpoint)
    if changed:
        with pytest.raises(ValueError, match='DEV source changed'):
            owner._checkpoint_with_read_recovery(session, remote, kwargs)
    elif unresolved:
        with pytest.raises(CheckpointPreflightUnavailable):
            owner._checkpoint_with_read_recovery(session, remote, kwargs)
    else:
        assert owner._checkpoint_with_read_recovery(session, remote, kwargs)['commit'] == 'verified'
        assert verified == ['skill:fixture', 'skill:fixture'] and clock[0] == 45
    assert calls == [kwargs] * expected_calls
