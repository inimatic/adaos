import asyncio
from pathlib import Path
from types import SimpleNamespace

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
    monkeypatch.setattr(operation_activity, "activity_snapshot", lambda *_args: observed)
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
