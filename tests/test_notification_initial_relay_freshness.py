import json
import time
from dataclasses import replace

import pytest

from adaos.services import pending_actions, trial_permission_notifications
from adaos.services.development_tickets import DevelopmentTicketService, PUBLICATION_PERMISSION_PENDING_ACTION_KIND
from adaos.services.notifications import delivery, relay
from test_notification_delivery import configure
from test_notification_relay import guard_for
from test_notification_runtime import emit, notification_runtime
from test_pending_actions import pending_action_docs
from test_trial_permission_delivery import trial_request


@pytest.fixture
def original(notification_runtime, monkeypatch):
    service, binding, _, clock = notification_runtime
    binding, _, endpoints = configure(service, binding, transports=("telegram",))
    monkeypatch.setattr(delivery, "live_application_authority", lambda *args: True)
    emit(service, binding)
    guard = guard_for(service)
    monkeypatch.setattr(relay.time, "time", lambda: clock[0])
    return service, endpoints[0], clock, lambda: relay.authorize(guard["intent_id"], guard["token"])


def test_fast_authority_read_once_for_single_source(original, monkeypatch):
    _, _, clock, authorize = original
    calls = []
    def check(*args):
        calls.append(True)
        return True
    monkeypatch.setattr(delivery, "live_application_authority", check)
    proof = authorize()
    assert proof["allowed"] and proof["valid_until"] == clock[0] + 1 and len(calls) == 1


def test_ordinary_notice_does_not_spend_its_freshness_window_loading_trial_permissions(original, monkeypatch):
    _, _, clock, authorize = original
    # Loading the Pending Actions service in a cold worker can take over one second.
    def cold_permission_check(trials, now):
        clock[0] += 1.8
        return None, float("inf")

    monkeypatch.setattr(relay, "_pending_trial_window", cold_permission_check)
    proof = authorize()
    assert proof["allowed"] and proof["valid_until"] == clock[0] + 1


def test_slow_actual_trial_ticket_allows_one_fresh_send_in_each_selected_channel(trial_request, notification_runtime, monkeypatch):
    from adaos.services.trial_permission_actions import owner_ref

    ctx, ticket, action = trial_request
    service, binding, _, clock = notification_runtime
    clock[0] = time.time()
    configure(service, replace(binding, principal_ref=owner_ref(ctx)))
    trial_permission_notifications.publish_notice(ctx, ticket, action, locale="en")
    with service.store.connect() as con:
        rows = con.execute("""SELECT i.route_id, e.payload_json FROM conversation_output_intents i
            JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id""").fetchall()
    assert {row["route_id"] for row in rows} == {"route:telegram", "route:max"}
    get_ticket = DevelopmentTicketService.get_ticket
    reads = []
    def slow_ticket(self, ticket_id):
        reads.append(ticket_id)
        clock[0] += 1.3
        return get_ticket(self, ticket_id)
    monkeypatch.setattr(DevelopmentTicketService, "get_ticket", slow_ticket)
    monkeypatch.setattr(relay.time, "time", lambda: clock[0])
    for row in rows:
        guard = json.loads(row["payload_json"])["payload"]["data"]["relay_guard"]
        proof = relay.authorize(guard["intent_id"], guard["token"])
        assert proof["allowed"] and proof["valid_until"] == clock[0] + 1
    assert reads == [ticket["ticket_id"]] * 2


@pytest.mark.parametrize("second_delay,expected", [(0.01, True), (1.3, False)])
def test_unknown_authority_slow_read_is_bounded_and_never_issues_expired_proof(original, monkeypatch, second_delay, expected):
    _, _, clock, authorize = original
    delays = iter([1.3, second_delay])
    def check(*args):
        clock[0] += next(delays)
        return True
    monkeypatch.setattr(delivery, "live_application_authority", check)
    proof = authorize()
    assert proof["allowed"] is expected
    if expected:
        assert 0.9 < proof["valid_until"] - clock[0] <= 1
    else:
        assert proof["next_eligible_at"] - clock[0] > 4.5


@pytest.mark.parametrize("change", ["none", "decision", "ticket", "endpoint", "muted", "expires", "expired",
                                    "decision_during_policy", "ticket_during_policy", "endpoint_during_final_check"])
def test_slow_trial_rechecks_exact_owner_decision_and_binding_before_issuing_proof(original, monkeypatch, change):
    service, endpoint, clock, authorize = original
    authority = {"action_id": "pa.test", "webspace_id": "desktop", "ticket_id": "ticket.1",
                 "task_id": "task.2", "package_digest": "sha256:package", "expires_at": clock[0] + 20}
    domain = {key: authority[key] for key in ("ticket_id", "task_id", "package_digest")}
    action = {"id": "pa.test", "kind": PUBLICATION_PERMISSION_PENDING_ACTION_KIND,
              "status": "pending", "domain_ref": domain}
    monkeypatch.setattr(trial_permission_notifications, "notice_authority", lambda record: authority)
    def update_endpoint():
        with service.store.connect() as con:
            con.execute("UPDATE notification_endpoints SET revision=revision+1 WHERE endpoint_id=?", (endpoint["endpoint_id"],))
            con.commit()
    def pending(*, webspace_id):
        assert webspace_id == "desktop"
        if change == "endpoint_during_final_check":
            update_endpoint()
        return {"by_id": {action["id"]: action}}
    monkeypatch.setattr(pending_actions, "list_pending_actions", pending)
    evaluate = relay.evaluate_output
    def policy(*args, **kwargs):
        if change == "decision_during_policy":
            action["status"] = "responded"
        if change == "ticket_during_policy":
            DevelopmentTicketService().state_path.write_text("changed", encoding="utf-8")
        return evaluate(*args, **kwargs)
    monkeypatch.setattr(relay, "evaluate_output", policy)
    calls = []
    def check(record, ctx):
        calls.append(True)
        clock[0] += 3.25
        if change == "decision":
            action["status"] = "responded"
        elif change == "ticket":
            DevelopmentTicketService().state_path.write_text("changed", encoding="utf-8")
        elif change == "endpoint":
            update_endpoint()
        elif change == "muted":
            prefs = service.preferences.read(record["principal_ref"], record["subnet_ref"])
            prefs["defaults"]["mode"] = "off"
            service.preferences.write(record["principal_ref"], record["subnet_ref"], prefs, expected_revision=prefs["revision"])
        elif change == "expires":
            action["expires_at"] = clock[0] + 0.25
        elif change == "expired":
            action["expires_at"] = clock[0]
        return None
    monkeypatch.setattr(delivery, "initial_delivery_block", check)
    proof = authorize()
    assert len(calls) == 1
    if change in {"none", "expires"}:
        assert proof["allowed"] and proof["valid_until"] - clock[0] == (1 if change == "none" else 0.25)
    else:
        assert not proof["allowed"]
        if change.startswith("decision"):
            assert proof["reason"] == "decision_changed"
        if change == "expired":
            assert proof["reason"] == "expired"
        if change in {"ticket_during_policy", "endpoint_during_final_check"}:
            assert proof["reason"] == "source_check_pending" and proof["next_eligible_at"] - clock[0] > 4.5
