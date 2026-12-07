from copy import deepcopy
from dataclasses import replace
import time
from types import SimpleNamespace

import pytest

from adaos.services import conversation_delivery, durable_delivery, max_delivery, pending_actions
from adaos.services.development_tickets import DevelopmentTicketService
from adaos.services.notifications.delivery import initial_delivery_block
from adaos.services.trial_permission_actions import owner_ref
from adaos.services.trial_permission_notifications import (
    _authorized_button, message_outcome, messenger_buttons, publish_notice, respond_from_messenger,
)
from test_notification_delivery import configure
from test_notification_runtime import notification_runtime
from test_pending_actions import pending_action_docs
from test_trial_permission_delivery import trial_request
from test_trial_review_message_updates import confirmed


@pytest.mark.parametrize("choice", ["approve", "refuse"])
def test_durable_response_and_permission_effect_have_distinct_states(
    choice, trial_request, notification_runtime, monkeypatch,
):
    ctx, ticket, action = trial_request
    service, binding, _, clock = notification_runtime
    clock[0] = time.time()
    principal = owner_ref(ctx)
    configure(service, replace(binding, principal_ref=principal))
    notice = publish_notice(ctx, ticket, action, locale="ru")
    record = service.get(principal, notice["notification_id"])
    assert message_outcome(record, ctx) is None
    assert initial_delivery_block(record, ctx) is None
    responder = {"type": "transport", "transport": "telegram", "actor": principal, "verified": True}
    pending_actions.respond_pending_action(action["id"], choice, ctx=ctx, webspace_id=action["webspace_id"],
        responder=responder, idempotency_key="owner-permission-choice")
    assert message_outcome(record, ctx) == ("processing", choice)
    assert initial_delivery_block(record, ctx) == "decision_changed"
    unused = SimpleNamespace(send=lambda *args: pytest.fail("A recorded answer reached the sender"))
    assert conversation_delivery.dispatch_once(unused, transport="telegram")
    with service.store.connect(read_only=True) as con:
        status, reason = con.execute(
            "SELECT status, last_error FROM conversation_output_intents WHERE route_id='route:telegram'"
        ).fetchone()
    assert (status, reason) == ("suppressed", "decision_changed")
    request = record["producer_binding"]["authority"]

    def assert_scoped():
        changed = deepcopy(record)
        changed["producer_binding"]["authority"]["task_id"] = "other-task"
        assert message_outcome(changed, ctx) is None
        assert initial_delivery_block(changed, ctx) == "permission_denied"
        assert message_outcome({**record, "subnet_ref": "subnet:other"}, ctx) is None
        assert initial_delivery_block({**record, "subnet_ref": "subnet:other"}, ctx) == "permission_denied"

    assert_scoped()
    result = DevelopmentTicketService().handle_publication_permission_response(
        ticket_id=ticket["ticket_id"], object_type="scenario", object_id="infra_ops", response_action_id=choice,
        task_id=request["task_id"], package_digest=request["package_digest"], pending_action_id=action["id"],
        responder=responder, resume=False,
    )
    assert result["ok"] and result["recovery"] is None
    assert message_outcome(record, ctx) == ("responded", choice)
    assert initial_delivery_block(record, ctx) == "decision_changed"
    assert_scoped()
    later = deepcopy(result["ticket"])
    later["metadata"]["publication_permission_decision"]["package_digest"] = "later-package"
    monkeypatch.setattr(DevelopmentTicketService, "get_ticket", lambda self, key: later)
    assert message_outcome(record, ctx) == ("responded", choice)
    event = next(e for e in later["history"] if e["kind"] == "publication_permission_decided")
    event["actor"] = "user:other"
    assert message_outcome(record, ctx) == ("processing", choice)


@pytest.mark.asyncio
@pytest.mark.parametrize(("channel", "source", "message_id"), [
    ("max", "max.root.mailbox", "mid.approval"), ("telegram", "io.nats", "793"),
])
async def test_callback_matches_the_receipted_original_keyboard(
    channel, source, message_id, trial_request, notification_runtime, monkeypatch,
):
    ctx, ticket, action = trial_request
    service, binding, _, clock = notification_runtime
    clock[0] = time.time()
    configure(service, replace(binding, principal_ref=owner_ref(ctx)))

    class Root:
        def request(self, method, path, **kwargs):
            if path.endswith("/capabilities"):
                return {"schema": "adaos.notifications.relay_capabilities.v1", "guard_version": 1,
                        "online_source_check": True, "personal_destinations_only": True, "authority_routing_version": 1,
                        "trial_permission_buttons": True}
            return {"accepted": True, "guard_version": 1}

    monkeypatch.setattr(max_delivery, "root_client", Root)
    publish_notice(ctx, ticket, action, locale="ru")
    assert conversation_delivery.dispatch_once(transport=channel)
    with service.store.connect(read_only=True) as con:
        (intent_id,) = con.execute("SELECT intent_id FROM conversation_output_intents WHERE route_id=?",
                                   ("route:" + channel,)).fetchone()
    token = messenger_buttons(durable_delivery.get_envelope(intent_id))[0]["token"]
    metadata = {"io_type": channel, "hub_id": "A", "bot_id": "test", "idempotency_key": "owner-click",
                "chat_id": "202" if channel == "max" else "101", "user_id": "alice" if channel == "max" else "101",
                "binding_id": "binding:max", f"{channel}_source_message_id": message_id}
    # A click can win the race with a genuine receipt. Inspecting it never chooses for the owner.
    assert _authorized_button(ctx, token, metadata)[1] == "approve"
    confirmed(service, intent_id, channel, [message_id])
    with pytest.raises(PermissionError, match="another messenger message"):
        await respond_from_messenger(ctx, token, {**metadata, f"{channel}_source_message_id": "828"}, source=source)
    assert pending_actions.list_pending_actions(webspace_id=action["webspace_id"])["by_id"][action["id"]]["status"] == "pending"
    result = await respond_from_messenger(ctx, token, metadata, source=source)
    assert result["response"]["response_action_id"] == "approve"


def test_failed_message_wake_does_not_prevent_recovery_after_the_permission_commit(trial_request, monkeypatch):
    from adaos.services.builder.automation import BuilderAutomationService
    from adaos.services.notifications import message_updates

    ctx, ticket, action = trial_request
    tickets = DevelopmentTicketService()
    principal = owner_ref(ctx)
    meta = ticket["metadata"]
    events = []

    def failed_delivery(context, *, action_id, principal, choice, domain, applied):
        stored = tickets.get_ticket(ticket["ticket_id"])["metadata"]["publication_permission_decision"]
        assert stored["approved"] is True and stored["actor"] == principal
        assert applied and choice == "approve" and action_id == action["id"]
        assert domain == {"ticket_id": ticket["ticket_id"], "task_id": meta["task_id"], "package_digest": meta["package_digest"]}
        events.append("decision committed")
        raise OSError("test delivery unavailable")

    def recover(**kwargs):
        assert kwargs["permission_decision"]["approval_id"] == "pending-action:" + action["id"]
        events.append("continued")
        return {"ok": True}

    monkeypatch.setattr(message_updates, "permission_response_committed", failed_delivery, raising=False)
    monkeypatch.setattr(BuilderAutomationService, "from_context", lambda **_: SimpleNamespace(recover_validated_result=recover))
    result = tickets.handle_publication_permission_response(
        ticket_id=ticket["ticket_id"], object_type="scenario", object_id="infra_ops", response_action_id="approve",
        task_id=meta["task_id"], package_digest=meta["package_digest"], pending_action_id=action["id"],
        responder={"actor": principal},
    )
    assert result["ok"] and result["recovery"] == {"ok": True}
    assert events == ["decision committed", "continued"]


@pytest.mark.parametrize("choice", ["approve", "refuse"])
def test_restart_applies_a_verified_response_once_if_its_route_was_interrupted(choice, trial_request, monkeypatch):
    from adaos.services.builder.automation import BuilderAutomationService

    ctx, ticket, action = trial_request
    principal = owner_ref(ctx)
    ticket_id = ticket["ticket_id"]
    # Simulate the stop after the PA store committed, before the event consumer ran.
    monkeypatch.setattr(pending_actions, "_publish_route_response", lambda *_: None)
    pending_actions.respond_pending_action(action["id"], choice, ctx=ctx, webspace_id=action["webspace_id"],
        responder={"actor": principal, "type": "transport", "verified": True}, idempotency_key="owner-reply")
    tickets = DevelopmentTicketService()
    assert "publication_permission_decision" not in tickets.get_ticket(ticket_id)["metadata"]
    recoveries = []

    def recover(**kwargs):
        recoveries.append(kwargs["permission_decision"]["approval_id"])
        return {"ok": True}

    monkeypatch.setattr(BuilderAutomationService, "from_context", lambda **_: SimpleNamespace(recover_validated_result=recover))
    tickets.restore_ticket_pending_actions()
    tickets.restore_ticket_pending_actions()
    saved = tickets.get_ticket(ticket_id)
    assert saved["metadata"]["publication_permission_decision"]["approved"] is (choice == "approve")
    assert saved["metadata"]["publication_permission_decision"]["actor"] == principal
    assert [entry["pending_action_id"] for entry in saved["history"] if entry["kind"] == "publication_permission_decided"] == [action["id"]]
    assert recoveries == (["pending-action:" + action["id"]] if choice == "approve" else [])


@pytest.mark.parametrize("mismatch", ["actor", "unverified", "id", "task_id", "package_digest", "webspace_id"])
def test_restart_ignores_a_response_outside_its_verified_permission_request(mismatch, trial_request, monkeypatch):
    ctx, ticket, action = trial_request
    tickets = DevelopmentTicketService()
    record = deepcopy(action)
    record.update(status="responded", response={"response_action_id": "approve", "responder": {"actor": owner_ref(ctx), "verified": True}})
    if mismatch in {"task_id", "package_digest"}:
        record["domain_ref"][mismatch] = "different"
    elif mismatch == "actor":
        record["response"]["responder"]["actor"] = "user:other"
    elif mismatch == "unverified":
        record["response"]["responder"]["verified"] = False
    else:
        record[mismatch] = "different"
    monkeypatch.setattr(DevelopmentTicketService, "reconcile_publication_permission_projection",
                        lambda self, key: {"ticket": ticket, "pending_action": record})
    tickets.restore_publication_permission_projections()
    assert "publication_permission_decision" not in tickets.get_ticket(ticket["ticket_id"])["metadata"]
