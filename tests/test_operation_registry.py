import copy
import json

import pytest

from adaos.services.operation_registry import OperationRegistry, PAGE_SIZE


def event(revision, status, *, node="member-a", op="update.1", kind="automatic_update"):
    return {"node_id": node, "operation_id": op, "application_id": "applications", "kind": kind,
            "status": status, "revision": revision, "webspace_id": "desktop",
            "release_digest": "sha256:" + "a"*64, "started_at": "2026-12-01T10:00:00Z",
            "updated_at": "2026-12-01T10:01:00Z"}


def put(registry, row):
    with registry.connect() as db, db:
        db.execute("BEGIN IMMEDIATE")
        registry.store(db, row)


def exchange(member, hub):
    request = member.request(hub.node_id)
    reply = hub.respond(member.node_id, request)
    member.acknowledge(hub.node_id, reply)


def test_reconnect_catches_up_both_directions_including_finished_stages(tmp_path):
    a, b, hub = [OperationRegistry(tmp_path/n, "subnet", n) for n in ("member-a","member-b","hub")]
    put(hub, event(1,"completed",node="hub",op="publish.1",kind="publish_stable"))
    put(a, event(1,"running"))
    request = a.request("hub")
    hub.respond("member-a", request)  # lost acknowledgement
    put(a, event(2,"completed"))
    a = OperationRegistry(tmp_path/"member-a","subnet","member-a")
    exchange(a,hub)
    exchange(a,hub)
    exchange(b,hub)
    assert [r["status"] for r in b.history("member-a","update.1")] == ["running", "completed"]
    assert {r["kind"] for r in b.snapshot(webspace_id="desktop")["items"]} == {"automatic_update","publish_stable"}
    assert not b.snapshot(webspace_id="different")["items"]
    assert len(a.history("hub","publish.1")) == 1
    assert a.request("hub")["page"]["rows"] == []


def test_exchange_pages_survive_hub_database_rebuild(tmp_path):
    a, hub = [OperationRegistry(tmp_path/n, "subnet", n) for n in ("member-a","hub")]
    with a.connect() as db, db:
        for i in range(PAGE_SIZE + 3):
            a.store(db, event(i,"running"))
    exchange(a,hub)
    exchange(a,hub)
    assert len(hub.history("member-a","update.1",limit=100)) == PAGE_SIZE + 3
    rebuilt = OperationRegistry(tmp_path/"rebuilt","subnet","hub")
    for _ in range(3):
        exchange(a,rebuilt)
    assert rebuilt.history("member-a","update.1",limit=100) == hub.history("member-a","update.1",limit=100)


def test_exchange_accepts_only_admitted_origin_and_bounded_metadata(tmp_path):
    a, hub = [OperationRegistry(tmp_path/n, "subnet", n) for n in ("member-a","hub")]
    put(a,event(1,"running"))
    request = a.request("hub")
    for replace in ({"node_id":"member-b"},{"arguments":{"private":"must never leave the owner"}},{"revision":-3}):
        forged = copy.deepcopy(request)
        forged["page"]["rows"][0].update(replace)
        with pytest.raises(ValueError):
            hub.respond("member-a", forged)
    assert hub.snapshot()["items"] == []
    exchange(a,hub)
    assert hub.snapshot()["items"][0]["node_id"] == "member-a"


def test_historical_and_new_application_events_replay_without_viewers(tmp_path):
    registry = OperationRegistry(tmp_path,"sn_local","hub")
    journal = tmp_path/"applications"/"operation_events"
    journal.mkdir(parents=True)
    for seq, status in enumerate(("applying","succeeded"),1):
        op = {"schema":"adaos.application.development_operation.v1", "operation_id":"publish.1",
              "application_id":"applications", "action":"publish_to_registry", "subnet_ref":"subnet:sn_local",
              "revision":seq, "status":status, "intent":{"release_digest":"sha256:"+"a"*64},
              "stage":"publishing", "created_at":"2026-12-01T10:00:00Z", "updated_at":"2026-12-01T11:00:00Z"}
        (journal/f"{seq:020}.json").write_text(json.dumps({"sequence":seq,"operation":op}))
    assert registry.project_application_events(limit=1) == 1
    assert registry.snapshot()["items"][0]["status"] == "running"
    assert registry.project_application_events() == 1
    assert registry.project_application_events() == 0
    observed = registry.history("hub","publish.1")
    assert [(r["kind"],r["status"]) for r in observed] == [("publish_stable","running"),("publish_stable","completed")]


def test_authoring_contract_describes_actual_publication_rows():
    from jsonschema import validate
    from adaos.sdk.applications import operation_activity_contract
    from adaos.services.applications.operation_activity import RECEIVER, _publication_task
    contract = operation_activity_contract()
    assert contract["receiver"] == RECEIVER
    for example in contract["examples"]:
        validate(example, contract["payload_schema"])
    row = _publication_task({"operation_id":"appdev.real", "revision":2,
        "action":"publish_to_registry","stage":"verification","status":"applying",
        "created_at":"2026-01-02T03:04:05Z","updated_at":"2026-01-02T03:05:05Z"}, "1.0")
    validate({"items":[{"task":row}]}, contract["payload_schema"])


def test_native_operation_publisher_emits_an_address_only_dashboard_notification():
    from types import SimpleNamespace

    from adaos.services.application_operation_projection import APPLICATION_DASHBOARD_CHANGED_TOPIC
    from adaos.services.eventbus import LocalEventBus
    from adaos.services.project_deployment.default_runtime import _application_operation_publisher

    bus = LocalEventBus()
    operations, dashboard = [], []
    bus.subscribe("application.operation.changed", operations.append)
    bus.subscribe(APPLICATION_DASHBOARD_CHANGED_TOPIC, dashboard.append)
    publish = _application_operation_publisher(SimpleNamespace(bus=bus))
    operation = {"kind": "update", "application_id": "calendar", "status": "planned", "private": "review payload"}

    publish({"operation": operation})
    assert len(operations) == 1 and not dashboard
    publish({"operation": {**operation, "status": "succeeded"}})
    publish({"operation": {**operation, "kind": "remove", "status": "succeeded"}})
    assert len(operations) == 3
    assert [event.payload for event in dashboard] == [{"application_id": "calendar"}] * 2


def test_frozen_trials_catch_up_after_upgrade_and_share_only_operation_metadata(tmp_path):
    from adaos.services.applications.store import ApplicationStore
    owner = {"schema": "adaos.application.development_operation.v1", "operation_id": "trial.1",
             "action": "create_trial", "application_id": "builder", "subnet_ref": "subnet:tenant",
             "actor_ref": "user:private", "intent": {"source_webspace_id": "desktop",
             "source_checkpoint": {"change_id": "private-change"}, "permission_decision": {"secret": "private"}},
             "created_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-01T10:01:00Z"}
    store = ApplicationStore(tmp_path)
    member = OperationRegistry(tmp_path, "tenant", "member")
    hub = OperationRegistry(tmp_path / "hub", "tenant", "hub")
    for rev, stage in enumerate(("queued", "testing", "awaiting_permission"), 1):
        store.record_development_progress({**owner, "revision": rev, "stage": stage,
            "status": "failed" if stage == "awaiting_permission" else "applying"})
    # The old registry reached the end of the journal before the upgrade.
    with member.connect() as db, db:
        member.advance(db, "applications", "", 3)
    store.record_development_progress({**owner, "operation_id": "other", "action": "create_trial", "intent": {},
                                      "revision": 1, "status": "planned"})
    assert member.project_application_events(limit=1) == 1
    assert not member.snapshot()["items"]
    assert member.project_application_events(limit=2) == 2
    assert member.project_application_events(limit=2) == 1
    assert member.project_application_events() == 0
    exchange(member, hub)
    assert [(r["status"], r["stage"]) for r in hub.history("member", "trial.1")] == [
        ("running", "applying"), ("running", "testing"), ("input_required", "waiting")]
    row, = hub.snapshot(webspace_id="desktop")["items"]
    assert row["kind"] == "workflow" and row["application_id"] == "builder"
    assert "private" not in json.dumps(row)
    store.record_development_progress({**owner, "revision": 4, "stage": "permission_denied", "status": "failed"})
    assert member.project_application_events() == 1
    exchange(member, hub)
    assert hub.snapshot()["items"][0]["status"] == "cancelled"


def test_existing_revision_replays_when_the_release_projection_gains_fields(tmp_path):
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.applications.development_journal import development_progress
    from adaos.services.application_operation_projection import application_metadata
    owner = {"schema": "adaos.application.development_operation.v1", "operation_id": "pub.1",
             "revision": 1, "application_id": "applications", "subnet_ref": "subnet:tenant",
             "action": "publish_prerelease", "status": "succeeded", "updated_at": "2026-01-02T03:04:05Z",
             "created_at": "2026-01-02T03:04:04Z", "result": {"release": {"version": "1.2",
             "release_digest": "sha256:" + "1" * 64}}}
    old = development_progress(owner)
    del old["result"]["release"]["version"]
    store = ApplicationStore(tmp_path)
    first = store._append_operation_payload_event_unlocked(old)
    assert store.record_development_progress(owner) == first
    row = application_metadata(development_progress(owner), "node", "tenant")
    assert (row["version"], row["release_digest"]) == ("1.2", "sha256:" + "1" * 64)


def test_supervisor_attempts_replay_after_drain_and_reach_another_member(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from adaos.apps import supervisor
    from adaos.services import node_config
    from adaos.services.core_update_observation import catch_up

    base = tmp_path / "member"
    base.mkdir()
    (base / "node.yaml").touch()
    monkeypatch.setattr(supervisor, "current_base_dir", lambda: base)
    monkeypatch.setattr(node_config, "load_config", lambda: SimpleNamespace(subnet_id="subnet", node_id="origin"))
    member = OperationRegistry(base / "state", "subnet", "origin")
    hub = OperationRegistry(tmp_path / "hub", "subnet", "hub")
    viewer = OperationRegistry(tmp_path / "viewer", "subnet", "viewer")
    attempt = {"authority": "supervisor", "action": "update", "state": "active", "accepted": True,
               "requested_at": 1001.1, "target_version": "a" * 40, "source_policy": {"hub_id": "subnet", "confirmed": True},
               "prepare_lease_token": "private", "reason": "private"}
    for now, state, phase in [(1002, "countdown", "countdown"), (1003, "preparing", "prepare"),
                              (1004, "preparing", "prepare"), (1005, "validated", "root_promotion")]:
        supervisor._write_update_attempt({**attempt, "updated_at": now, "last_status": {"state": state, "phase": phase}})
    final = {**attempt, "state": "completed", "updated_at": 1006, "completed_at": 1006}
    supervisor._write_update_attempt(final)
    stamp, indexed = catch_up(member, None)
    assert indexed == 4 and catch_up(member, stamp) == (stamp, 0)
    # A late heartbeat cannot reopen a terminal attempt. A later genuine attempt has its own identity.
    supervisor._write_update_attempt({**attempt, "updated_at": 1007})
    supervisor._write_update_attempt({**attempt, "requested_at": 1100, "updated_at": 1101})
    stamp, indexed = catch_up(member, stamp)
    assert indexed == 1
    exchange(member, hub)
    exchange(viewer, hub)
    exchange(member, hub)
    items = viewer.snapshot()["items"]
    assert len(items) == 2 and "private" not in json.dumps(items)
    completed = next(row for row in items if row["status"] == "completed")
    history = viewer.history("origin", completed["operation_id"])
    assert [(row["status"],row["stage"]) for row in history] == [
        ("queued","waiting"), ("running","planned"), ("running","confirming"), ("completed","completed")]
    assert all(row["kind"] == "core_update" and row["version"] == "a"*40 for row in history)


def test_legacy_core_attempt_requires_local_policy_and_catches_up_after_upgrade(tmp_path):
    from adaos.services.core_update_observation import catch_up

    registry = OperationRegistry(tmp_path, "subnet", "node")
    path = tmp_path / "supervisor" / "update_attempt.json"
    path.parent.mkdir()
    attempt = {"authority":"supervisor", "action":"update", "state":"completed", "requested_at":100,
               "updated_at":200, "accepted":True, "target_version":"/private/path", "secret":"private"}
    for policy in ({}, {"hub_id":"other","confirmed":True}, {"hub_id":"subnet","confirmed":False}):
        path.write_text(json.dumps({**attempt,"source_policy":policy}), encoding="utf-8")
        assert catch_up(registry, None)[1] == 0
    path.write_text(json.dumps({**attempt,"source_policy":{"hub_id":"subnet","confirmed":True}}), encoding="utf-8")
    assert catch_up(registry, None)[1] == 1
    row, = registry.snapshot()["items"]
    assert row["kind"] == "core_update" and row["status"] == "completed" and "version" not in row
    assert "private" not in json.dumps(row)


@pytest.mark.parametrize("old_state,previous_status", [("active", "running"), ("planned", "queued")])
def test_replay_retires_legacy_preparation_on_all_nodes_and_keeps_real_retries(tmp_path, old_state, previous_status):
    from adaos.services.core_update_observation import catch_up, record_attempt

    member = OperationRegistry(tmp_path / "member", "subnet", "member")
    journal = OperationRegistry(member.state / "supervisor", "subnet", member.node_id)
    hub = OperationRegistry(tmp_path / "hub", "subnet", "hub")
    base = {"authority": "supervisor", "action": "update", "accepted": True, "target_version": "a" * 40,
            "source_policy": {"hub_id": "subnet", "confirmed": True}}
    done = {**base, "requested_at": 200, "updated_at": 202, "state": "completed"}
    record_attempt(journal, done)
    # Recreate the two pre-upgrade heads. Both had already reached the remote Hub.
    record_attempt(journal, {**base, "requested_at": 100, "updated_at": 101, "state": old_state,
                             "last_status": {"state": "preparing"}})
    path = journal.state / "update_attempt.json"
    path.write_text(json.dumps(done), encoding="utf-8")
    catch_up(member, path.stat().st_mtime_ns)
    exchange(member, hub)
    assert [row["status"] for row in hub.snapshot()["items"]] == [previous_status, "completed"]

    stamp, indexed = catch_up(member, None)
    assert indexed == 1 and catch_up(member, None) == (stamp, 0)
    exchange(member, hub)
    assert [row["status"] for row in hub.history("member", "coreupdate.100000000")] == [previous_status, "cancelled"]
    assert [row["status"] for row in hub.history("member", "coreupdate.200000000")] == ["completed"]

    retry = {**base, "requested_at": 300, "updated_at": 301, "state": "planned"}
    record_attempt(journal, retry)
    record_attempt(journal, {**retry, "updated_at": 302, "state": "active", "last_status": {"state": "preparing"}})
    record_attempt(journal, {**retry, "updated_at": 303, "state": "active", "last_status": {"state": "countdown"}})
    catch_up(member, stamp)
    exchange(member, hub)
    history = hub.history("member", "coreupdate.300000000")
    assert [(row["status"], row["stage"]) for row in history] == [
        ("queued", "planned"), ("running", "planned"), ("queued", "waiting")]
