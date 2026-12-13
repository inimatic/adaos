import asyncio
from pathlib import Path
from types import SimpleNamespace
import pytest

from adaos.services.applications import operation_activity
from adaos.services.applications.development import ApplicationDevelopmentCoordinator, publication_stage
from adaos.services.applications.publication_readiness import PublicationPreconditionFailed
from adaos.services.applications.publication_runtime import reconcile_queued_publication


def test_confirmed_publication_returns_then_core_records_preflight_failure(tmp_path, monkeypatch):
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))

    def premature_execution():
        raise AssertionError("request must return before execution")

    admitted = coordinator.execute("publish_prerelease", "example", actor_ref="user:owner",
        subnet_ref="subnet:owner", capability="applications.publish", expected_revision=1,
        idempotency_key="confirmed", intent={"candidate_id": "candidate-example", "source_webspace_id": "desktop"},
        callback=premature_execution, queue=True)
    assert admitted["status"] == "planned"
    assert admitted["stage"] == "queued"

    def replay(operation):
        assert operation["operation_id"] == admitted["operation_id"]
        publication_stage("testing")
        raise PublicationPreconditionFailed("CandidateTestExecutionUnavailable")

    from adaos.sdk.builder import applications
    monkeypatch.setattr(applications, "_replay_development_operation", replay)
    reconcile_queued_publication(owner)
    failed = coordinator.get(admitted["operation_id"])
    assert failed["status"] == "failed"
    assert failed["stage"] == "testing"
    assert failed["effects_started"] is False
    assert failed["result"]["error"]["code"] == "CandidateTestExecutionUnavailable"
    resumed = coordinator.queue_publication_recovery(failed["operation_id"], actor_ref="user:owner",
        subnet_ref="subnet:owner", capability="applications.recover")
    assert resumed["operation_id"] == failed["operation_id"]
    assert resumed["status"] == "planned"


def test_subscription_recovers_snapshot_and_only_pushes_changed_facts(tmp_path, monkeypatch):
    owner = SimpleNamespace(bus=object(), paths=SimpleNamespace(state_dir=lambda: tmp_path),
                            config=SimpleNamespace(node_id="node-owner"))
    scope = (Path(tmp_path), "desktop", "example")
    observed = {"items": [{"task": {"id": "test", "status": "queued"}}]}
    emissions = []
    monkeypatch.setattr(operation_activity, "activity_snapshot", lambda *_args, **_kwargs: observed)
    monkeypatch.setattr(operation_activity, "emit", lambda _bus, _name, payload, _source: emissions.append(payload))
    handlers = {}
    bus = SimpleNamespace(subscribe=handlers.__setitem__)
    operation_activity.bind_operation_activity(bus, owner)
    subscription = handlers["webio.stream.subscription.changed"]
    event = SimpleNamespace(payload={"receiver": operation_activity.RECEIVER, "webspace_id": "desktop",
        "params": {"application_id": "example"}, "subscription_id": "sample"})
    operation_activity._send(owner, scope)
    assert not emissions
    try:
        subscription(event)
        asyncio.run(handlers["webio.stream.snapshot.requested"](event))
        operation_activity._read_subscriptions(owner, tmp_path)
        assert len(emissions) == 1
        assert emissions[-1]["_meta"]["params"] == {"application_id": "example"}
        assert emissions[-1]["_meta"]["node_id"] == "node-owner"
        observed = {"items": [{"task": {"id": "test", "status": "running"}}]}
        operation_activity._read_subscriptions(owner, tmp_path)
        assert len(emissions) == 2
        assert emissions[-1]["data"]["items"][0]["task"]["status"] == "running"
    finally:
        event.payload["action"] = "unsubscribed"
        subscription(event)


def test_activity_tick_reads_each_native_application_once_for_its_current_room_subscriptions(tmp_path, monkeypatch):
    from dataclasses import replace

    from adaos.domain.application import ApplicationOperation
    from adaos.domain.artifact_release import canonical_payload_digest
    from adaos.services.applications.store import ApplicationStore

    state = tmp_path / 'state'
    store = ApplicationStore(state)
    projection = store._navigation_projection()
    projection.rebuild(store)
    projection.rebuild_operations(store)
    projection.rebuild_owner_operations(store, 'authoring')
    plan = {'action': 'update', 'target_version': '2.0'}
    operation = store.put_operation(ApplicationOperation(
        operation_id='update.1', application_id='example', kind='update', status='applying',
        actor_ref='user:owner', subnet_ref='subnet:tenant', plan=plan, plan_digest=canonical_payload_digest(plan),
        idempotency_key='activity-test', expected_revision=0, revision=1,
    ))
    rooms = ((state, 'desktop-a', 'example'), (state, 'desktop-b', 'example'))
    other_app = (state, 'desktop-a', 'different-app')
    other_state = (tmp_path / 'other-state', 'desktop', 'example')
    subscriptions = {scope: {'current'} for scope in (*rooms, other_app, other_state)}
    monkeypatch.setattr(operation_activity, '_SUBSCRIPTIONS', subscriptions)
    monkeypatch.setattr(operation_activity, '_LAST', {})
    messages = []
    monkeypatch.setattr(operation_activity, 'emit', lambda _bus, _event, payload, _source: messages.append(payload))
    reads = []
    original = operation_activity.activity_snapshot
    def observe(state_dir, application_id, webspace_id, **kwargs):
        reads.append((state_dir, application_id, kwargs['require_addressed']))
        return original(state_dir, application_id, webspace_id, **kwargs)
    monkeypatch.setattr(operation_activity, 'activity_snapshot', observe)
    owner = SimpleNamespace(bus=object(), config=SimpleNamespace(node_id='fixture-node'),
                            application_registry_profile_required=True)

    operation_activity._read_subscriptions(owner, state)
    assert reads == [(state, 'example', True), (state, 'different-app', True)]
    received = {(row['_meta']['webspace_id'], row['_meta']['params']['application_id']): row['data'] for row in messages}
    assert len(received) == 3
    assert received['desktop-a', 'example'] == received['desktop-b', 'example']
    assert received['desktop-a', 'example']['items'][0]['task']['status'] == 'running'
    assert received['desktop-a', 'different-app']['items'] == []
    assert all(row['_meta']['node_id'] == 'fixture-node' for row in messages)

    messages.clear()
    reads.clear()
    operation_activity._read_subscriptions(owner, state)
    assert len(reads) == 2 and not messages
    store.save_operation(replace(operation, status='succeeded', revision=2), expected_revision=1)
    subscriptions.pop(rooms[1])
    operation_activity._read_subscriptions(owner, state)
    message, = messages
    assert message['_meta']['webspace_id'] == 'desktop-a'
    assert message['data']['items'][0]['task']['status'] == 'completed'


def test_publication_recovery_from_other_workspace_keeps_the_ticket_and_exact_intent(tmp_path):
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    original = coordinator.execute("publish_to_registry", "example", actor_ref="user:owner",
        subnet_ref="subnet:owner", capability="applications.publish", expected_revision=1,
        idempotency_key="publication", intent={"source_webspace_id": "desktop", "release_digest": "sha256:" + "1" * 64},
        callback=lambda: {"ok": False, "status": "blocked", "development_ticket_id": "dticket.fixture"})
    row, = operation_activity.activity_snapshot(tmp_path, "example", "dev1")["items"]
    assert row["task"]["id"] == original["operation_id"]
    assert row["task"]["status"] == "failed"
    assert row["next_actions"] == [
        {"type": "open_dev_ticket", "ticket_id": "dticket.fixture"},
        {"type": "continue_publication", "operation_id": original["operation_id"]},
    ]
    assert row["next_action"] == row["next_actions"][0]
    assert coordinator.get(original["operation_id"]) == original


@pytest.mark.parametrize("kind", ["install", "update"])
def test_application_deployment_activity_is_not_tied_to_its_origin_workspace(tmp_path, kind):
    from adaos.domain.application import ApplicationOperation
    from adaos.domain.artifact_release import canonical_payload_digest
    from adaos.services.applications.store import ApplicationStore

    plan = {"webspace_id": "desktop", "target_version": "1.2.3"}
    operation = ApplicationOperation(operation_id="deployment-fixture", application_id="example", kind=kind,
        status="applying", actor_ref="user:owner", subnet_ref="subnet:owner", plan_digest=canonical_payload_digest(plan),
        idempotency_key="deployment-fixture", expected_revision=0, revision=1, plan=plan)
    ApplicationStore(tmp_path).put_operation(operation)
    origin = operation_activity.activity_snapshot(tmp_path, "example", "desktop")
    other = operation_activity.activity_snapshot(tmp_path, "example", "dev1")
    assert origin == other
    row, = other["items"]
    assert row["task"]["id"] == operation.operation_id
    assert row["task"]["label_key"] == kind
    assert row["task"]["status"] == "running"
    assert not operation_activity.activity_snapshot(tmp_path, "other-app", "dev1")["items"]


@pytest.mark.parametrize("second_change", [False, True])
def test_beta_repeats_environment_invalidated_tests_once_before_effects(tmp_path, monkeypatch, second_change):
    from adaos.sdk.builder import applications
    c = ApplicationDevelopmentCoordinator(tmp_path)
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    operation = c.execute("publish_prerelease", "example", actor_ref="user:owner", subnet_ref="subnet:owner",
        capability="applications.publish", expected_revision=2, idempotency_key="beta", intent={"candidate_id": "exact"},
        queue=True, callback=lambda: pytest.fail("ran in request"))
    calls = []

    def replay(row):
        calls.append((row["operation_id"], row["intent"]["candidate_id"]))
        publication_stage("testing")
        if len(calls) == 1 or second_change:
            raise PublicationPreconditionFailed("CandidateTestEnvironmentChanged")
        publication_stage("publishing")
        return {"ok": True}

    monkeypatch.setattr(applications, "_replay_development_operation", replay)
    reconcile_queued_publication(owner, c)
    identity = operation["operation_id"]
    queued = c.get(identity)
    assert queued["status"] == "planned" and queued["test_recheck_pending"] and not queued["effects_started"]
    assert operation_activity._publication_task(queued, "1.0")["status"] == "queued"
    reconcile_queued_publication(owner, c)
    reconcile_queued_publication(owner, c)
    assert calls == [(identity, "exact"), (identity, "exact")]
    assert c.get(identity)["status"] == ("failed" if second_change else "succeeded")


def test_newer_beta_supersedes_recheck_and_effects_are_never_replayed(tmp_path):
    c = ApplicationDevelopmentCoordinator(tmp_path)
    auth = dict(actor_ref="user:owner", subnet_ref="subnet:owner")
    def create(key):
        return c.execute("publish_prerelease", "example", **auth, capability="applications.publish",
                         expected_revision=2, idempotency_key=key, intent={"candidate_id": key}, queue=True,
                         callback=lambda: pytest.fail("ran in request"))["operation_id"]
    def reject(stage):
        publication_stage(stage)
        raise PublicationPreconditionFailed("CandidateTestEnvironmentChanged")

    older = create("older")
    recovery = dict(**auth, capability="applications.recover", queued_only=True)
    assert c.recover(older, **recovery, callback=lambda _: reject("testing"))["test_recheck_pending"]
    newer = create("newer")
    previous = c.recover(older, **recovery, callback=lambda _: pytest.fail("replayed superseded candidate"))
    assert previous["recovery_reason"] == "PublicationSuperseded"
    with pytest.raises(PublicationPreconditionFailed):
        c.recover(newer, **recovery, callback=lambda _: reject("publishing"))
    assert c.get(newer)["status"] == "unknown"
    assert c.get(newer)["effects_started"] and c.queued_publications() == []


def test_queue_observes_other_process_writes_and_never_replays_a_stale_unknown(tmp_path, monkeypatch):
    reader = ApplicationDevelopmentCoordinator(tmp_path)
    writer = ApplicationDevelopmentCoordinator(tmp_path)
    auth = dict(actor_ref="user:owner", subnet_ref="subnet:owner")
    assert reader.queued_publications() == []
    started = writer.execute("publish_to_registry", "example", **auth, capability="applications.publish",
                             expected_revision=1, intent={"release_digest": "release"}, idempotency_key="stable",
                             queue=True, callback=lambda: pytest.fail("executed on admission"))
    identity = started["operation_id"]
    assert reader.queued_publications()[0]["operation_id"] == identity
    with monkeypatch.context() as scoped:
        scoped.setattr(reader, "_summary", lambda *_: pytest.fail("reopened unchanged journal"))
        assert reader.queued_publications()[0]["operation_id"] == identity

    def disconnect(_op):
        publication_stage("publishing")
        raise ConnectionError("receipt unavailable")

    with pytest.raises(ConnectionError):
        writer.recover(identity, **auth, capability="applications.recover", callback=disconnect)
    stale = reader.recover(identity, **auth, capability="applications.recover",
                           callback=lambda *_: pytest.fail("retried after effects"), queued_only=True)
    assert stale["status"] == "unknown" and stale["effects_started"]
    assert reader.queued_publications() == []
    writer.queue_publication_recovery(identity, **auth, capability="applications.recover")
    assert reader.queued_publications()[0]["operation_id"] == identity


def test_stable_publication_reuses_exact_request_and_streams_each_checkpoint(tmp_path, monkeypatch):
    from adaos.sdk.builder import applications
    from adaos.services.artifact_pipeline.source_validation import _SUITE_OBSERVER
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    args = dict(actor_ref="user:owner", subnet_ref="subnet:owner", capability="applications.publish",
                expected_revision=1, intent={"release_digest": "sha256:" + "a" * 64}, queue=True,
                callback=lambda: pytest.fail("the request dispatched publication"))
    operation = coordinator.execute("publish_to_registry", "example", idempotency_key="first", **args)
    second = coordinator.execute("publish_to_registry", "example", idempotency_key="second", **args)
    assert second == operation == coordinator.find_idempotency("second")
    assert coordinator.execute("publish_to_registry", "example", idempotency_key="second", **args) == operation
    seen = []
    def replay(current):
        assert current["operation_id"] == operation["operation_id"]
        for stage in ("testing", "verification", "publishing", "confirming"):
            publication_stage(stage)
            if stage == "testing":
                _SUITE_OBSERVER.get()("skill:example", 2, 3)
            row = operation_activity.activity_snapshot(tmp_path, "example", "desktop")["items"][0]["task"]
            seen.append((row["stage_id"], row["progress"]["completed"], row.get("test_suite")))
        return {"ok": True}
    monkeypatch.setattr(applications, "_replay_development_operation", replay)
    reconcile_queued_publication(owner)
    assert seen == [("testing", 0, {"ref": "skill:example", "index": 2, "total": 3}),
                    ("verification", 1, None), ("publishing", 2, None), ("confirming", 3, None)]
    row = operation_activity.activity_snapshot(tmp_path, "example", "desktop")["items"][0]["task"]
    assert (row["status"], row["progress"]["completed"]) == ("completed", 4)


def test_stable_recovery_adopts_interrupted_legacy_request_from_original_actor(tmp_path, monkeypatch):
    from adaos.services.applications import development
    c = ApplicationDevelopmentCoordinator(tmp_path)
    class ProcessStopped(BaseException):
        pass
    def stop():
        raise ProcessStopped()
    auth = dict(actor_ref="user:owner", subnet_ref="subnet:owner")
    args = dict(capability="applications.publish", expected_revision=1, intent={"release_digest": "release"})
    with monkeypatch.context() as mp:
        mp.setattr(development, "utc_now", lambda: "2020-01-01T00:00:00+00:00")
        with pytest.raises(ProcessStopped):
            c.execute("publish_to_registry", "example", **auth, **args, callback=stop, idempotency_key="interrupted")
    interrupted = c.find_idempotency("interrupted")
    assert interrupted["status"] == "applying"
    with pytest.raises(development.ApplicationDevelopmentError):
        c.queue_publication_recovery(interrupted["operation_id"], actor_ref="user:other",
                                     subnet_ref="subnet:owner", capability="applications.recover")
    adopted = c.queue_publication_recovery(interrupted["operation_id"], **auth, capability="applications.recover")
    assert adopted["status"] == "planned" and adopted["queued_for_core"] and adopted["effects_started"]
    assert adopted["operation_id"] == interrupted["operation_id"]


def test_worker_resumes_after_process_exit_without_waiting_for_the_last_stage_to_expire(tmp_path, monkeypatch):
    from adaos.sdk.builder import applications
    c = ApplicationDevelopmentCoordinator(tmp_path)
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    operation = c.execute("publish_to_registry", "example", actor_ref="user:owner", subnet_ref="subnet:owner",
        capability="applications.publish", expected_revision=1, idempotency_key="stable",
        intent={"release_digest": "release"}, queue=True, callback=lambda: pytest.fail("unexpected invocation"))
    class ProcessStopped(BaseException):
        pass
    def interrupted(record):
        publication_stage("publishing")
        raise ProcessStopped()
    monkeypatch.setattr(applications, "_replay_development_operation", interrupted)
    with pytest.raises(ProcessStopped):
        reconcile_queued_publication(owner)
    assert c.get(operation["operation_id"])["status"] == "applying"
    monkeypatch.setattr(applications, "_replay_development_operation", lambda record: {"ok": True})
    reconcile_queued_publication(owner)
    resumed = c.get(operation["operation_id"])
    assert resumed["status"] == "succeeded" and resumed["recovery_attempt"] == 2
