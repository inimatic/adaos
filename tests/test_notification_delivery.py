from copy import deepcopy
import json
import time

import pytest

from adaos.services import conversation_delivery, durable_delivery
from adaos.services.agent_context import get_ctx
from adaos.services.notifications import delivery
from adaos.services.notifications.endpoints import EndpointService
from adaos.services.notifications.runtime import NotificationService
from test_notification_runtime import notification_runtime, emit


class Adapter:
    def __init__(self):
        self.sent = []

    def send(self, envelope, route, attempt):
        self.sent.append((envelope, route, attempt))
        return {"delivered": True, "receipt": {"provider_message_id": str(len(self.sent)), "evidence": "provider_created"}}


def test_verified_core_dependency_uses_selected_personal_channels_and_replay_retains_exact_ticket(notification_runtime, monkeypatch):
    from types import SimpleNamespace
    from adaos.sdk.navigation import parse_url
    from adaos.services import core_capability_notifications as notices, pending_actions
    from adaos.services.development_tickets import DevelopmentTicketService
    from adaos.services.notifications.pending_actions import PendingActionChannels
    from adaos.services.trial_permission_notifications import messenger_buttons
    from adaos.services import personalization_runtime

    service, binding, _, clock = notification_runtime
    clock[0] = time.time()
    _, _, endpoints = configure(service, binding)
    channels = PendingActionChannels(binding.principal_ref, binding.subnet_ref, service=service)
    channels.write(None, {"mode": "immediate", "endpoint_ids": [e["endpoint_id"] for e in endpoints]}, expected_revision=1)
    card = {"id": "pa.core.42", "kind": notices.KIND, "webspace_id": "desktop", "status": "pending", "created_at": clock[0],
            "domain_ref": {"ticket_id": "dticket.42", "core_ticket_id": "dticket.core"}}
    ticket = {"ticket_id": "dticket.42", "status": "ready_for_builder", "summary": "Applications",
              "metadata": {"core_capability": {"stage": "verified", "core_ticket_id": "dticket.core"}},
              "target_scope": {"project_id": "applications"},
              "pending_action_refs": [{"kind": notices.KIND, "id": card["id"], "core_ticket_id": "dticket.core"}]}
    monkeypatch.setattr(notices, "owner_ref", lambda ctx: binding.principal_ref)
    monkeypatch.setattr(notices, "NotificationService", lambda ctx: service)
    monkeypatch.setattr(personalization_runtime, "current_user_profile_service",
        lambda ctx: SimpleNamespace(get_profile=lambda: SimpleNamespace(language="ru", locale="ru")))
    monkeypatch.setattr(DevelopmentTicketService, "get_ticket", lambda self, key: ticket if key == ticket["ticket_id"] else None)
    monkeypatch.setattr(pending_actions, "list_pending_actions", lambda *, webspace_id: {"by_id": {card["id"]: card}})
    receipt = notices.publish_notice(service.ctx, ticket, card)
    assert notices.publish_notice(service.ctx, ticket, card)["notification_id"] == receipt["notification_id"]
    record = service.get(binding.principal_ref, receipt["notification_id"])
    assert record["decision_refs"] == [card["id"]] and notices.notice_is_current(record, service.ctx)
    assert channels.delivery(card["id"], canonical=False)["source_available"]
    assert [item["source_id"] for item in service.list(binding.principal_ref, kind="pending_action", view="needs_action")["items"]] == [card["id"]]
    adapter = Adapter()
    assert conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert not conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert {route["transport"] for _, route, _ in adapter.sent} == {"telegram", "max"}
    for envelope, _, _ in adapter.sent:
        button, = messenger_buttons(envelope)
        destination = parse_url(button["url"])
        assert (destination["builder_ticket_id"], destination["subnet_id"], destination["webspace_id"]) == ("dticket.42", "A", "desktop")
        assert button["label"] == "Открыть задачу в Builder" and "token" not in button
    assert not notices.notice_is_current({**record, "principal_ref": "user:other"}, service.ctx)
    card["status"] = "responded"
    assert not notices.notice_is_current(record, service.ctx)
    assert notices.publish_notice(service.ctx, ticket, card) is None
    assert not service.list(binding.principal_ref, view="needs_action")["items"]

    import asyncio
    async def room(webspace):
        assert webspace == 'desktop'
        return {card['id']: card}
    monkeypatch.setattr(DevelopmentTicketService, 'tickets_with_pending_action', lambda self, kind: [ticket])
    card['response'] = {'responder': {'verified': True, 'actor': binding.principal_ref}}
    history = asyncio.run(notices.personal_actions(binding.principal_ref, True, room))
    assert history == [{**card, 'allowed_actions': []}]
    assert not asyncio.run(notices.personal_actions('user:other', True, room))
    assert not asyncio.run(notices.personal_actions(binding.principal_ref, False, room))


def configure(service, binding, *, transports=("telegram", "max")):
    ctx = get_ctx()
    from types import SimpleNamespace
    ctx.config = SimpleNamespace(subnet_id="A")
    endpoints = EndpointService(clock=service.clock)
    items = []
    for transport in transports:
        route = durable_delivery.create_reply_route("notice-scope", route_id="route:" + transport,
            transport=transport, principal_scope=[binding.principal_ref],
            destination_ref={"hub_id": str(ctx.config.subnet_id), "chat_id": "101" if transport == "telegram" else "202", "bot_id": "test",
                             "user_id": "alice", "binding_id": "binding:" + transport},
            channel_context={"chat_type": "private" if transport == "telegram" else "dialog"})
        # Service-only route admission itself enforces the actual configured Hub.
        from dataclasses import replace
        binding = replace(binding, subnet_ref="subnet:" + str(ctx.config.subnet_id))
        endpoint = endpoints.admit_route(binding.principal_ref, binding.subnet_ref, route["route_id"], label=transport)
        items.append(endpoint)
    prefs = service.preferences.read(binding.principal_ref, binding.subnet_ref)
    prefs["defaults"] = {"mode": "immediate", "endpoint_ids": [x["endpoint_id"] for x in items]}
    service.preferences.write(binding.principal_ref, binding.subnet_ref, prefs, expected_revision=0)
    return binding, endpoints, items


def test_shared_outbox_multicast_and_no_second_transcript(notification_runtime, monkeypatch):
    service, binding, _, clock = notification_runtime
    binding, endpoints, items = configure(service, binding)
    monkeypatch.setattr(delivery, "live_application_authority", lambda *a: True)
    receipt = emit(service, binding)
    adapter = Adapter()
    assert conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert not conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert {x[1]["transport"] for x in adapter.sent} == {"telegram", "max"}
    assert all(x[0]["payload"]["text"].endswith("Reviewer: Completed: Document") for x in adapter.sent)
    assert emit(service, binding) == receipt
    with service.store.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM conversation_output_intents WHERE status='delivered'").fetchone()[0] == 2


def test_conversation_adopts_shared_defaults_and_rechecks_after_exact_override(notification_runtime):
    from adaos.services import conversation_publication, conversation_routing, conversation_store
    from adaos.services.notifications.source_controls import set_rule

    service, binding, _, clock = notification_runtime
    clock[0] = time.time()
    binding, _, endpoints = configure(service, binding)
    prefs = service.preferences.read(binding.principal_ref, binding.subnet_ref)
    prefs["share_with_conversations"] = True
    service.write_preferences(binding.principal_ref, binding.subnet_ref, prefs, expected_revision=prefs["revision"])
    chat_id = "shared-routing-test"
    conversation_store.upsert_conversation(conversation_id=chat_id, owner="skill:review", webspace_id="desk")
    conversation = conversation_store.get_conversation(chat_id)
    routes = conversation_routing.plan(conversation, binding.principal_ref, None, {})
    assert {route["endpoint_id"] for route in routes.values()} == {endpoint["endpoint_id"] for endpoint in endpoints}
    origin = conversation_routing.plan(conversation, binding.principal_ref, None, {"io_type": "max", "chat_id": "202"})
    assert len(origin) == 1
    conversation_publication.publish(publication_key="message", conversation_id=chat_id, owner="skill:review",
        webspace_id="desk", text="Review ready", route_ids=list(routes), shared_routes=routes)
    adapter = Adapter()
    assert conversation_delivery.dispatch_once(adapter, now=time.time(), transport="telegram")
    scope = {"subnet_ref": binding.subnet_ref, "purpose": "conversation", "conversation_id": chat_id}
    set_rule(service, binding.principal_ref, binding.subnet_ref, scope,
             {"mode": "center_only", "endpoint_ids": []}, expected_revision=prefs["revision"] + 1)
    assert conversation_delivery.dispatch_once(adapter, now=time.time(), transport="max")
    assert len(adapter.sent) == 1 and adapter.sent[0][1]["transport"] == "telegram"
    assert conversation_routing.plan(conversation, binding.principal_ref, None, {}) == {}
    with service.store.connect(read_only=True) as con:
        assert con.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0] == 1


def test_shared_conversation_root_guard_rechecks_after_queue_admission(notification_runtime):
    from adaos.services import conversation_publication, conversation_routing, conversation_store
    from adaos.services.notifications.relay import authorize
    from adaos.services.notifications.source_controls import set_rule

    service, binding, _, clock = notification_runtime
    clock[0] = time.time()
    binding, _, (endpoint,) = configure(service, binding, transports=("max",))
    chat_id = "shared-relay-test"
    scope = {"subnet_ref": binding.subnet_ref, "purpose": "conversation", "conversation_id": chat_id}
    conversation_store.upsert_conversation(conversation_id=chat_id, owner="skill:review", webspace_id="desk")
    set_rule(service, binding.principal_ref, binding.subnet_ref, scope,
             {"mode": "immediate", "endpoint_ids": [endpoint["endpoint_id"]]}, expected_revision=1)
    routes = conversation_routing.plan(conversation_store.get_conversation(chat_id), binding.principal_ref, None, {})
    receipt = conversation_publication.publish(publication_key="mirror", conversation_id=chat_id,
        owner="skill:review", webspace_id="desk", text="Private transcript turn", route_ids=list(routes), shared_routes=routes)
    intent, = receipt["intent_ids"]
    guard = durable_delivery.get_envelope(intent)["payload"]["data"]["relay_guard"]
    assert not authorize(intent, guard["token"])["allowed"]

    class Queued:
        def send(self, envelope, route, attempt):
            return {"accepted": True, "accepted_state": "queued_for_relay"}

    assert conversation_delivery.dispatch_once(Queued(), transport="max")
    assert authorize(intent, guard["token"])["allowed"]
    set_rule(service, binding.principal_ref, binding.subnet_ref, scope,
             {"mode": "center_only", "endpoint_ids": []}, expected_revision=2)
    proof = authorize(intent, guard["token"])
    assert not proof["allowed"] and proof["reason"] == "route_deselected"


def test_speech_delivery_requires_exact_browser_and_reports_playback(notification_runtime):
    from adaos.services import conversation_publication, conversation_routing, conversation_store
    from adaos.services.notifications import device_delivery
    from adaos.services.notifications.source_controls import set_rule

    service, binding, _, clock = notification_runtime
    clock[0] = time.time()
    binding, endpoint_service, _ = configure(service, binding)
    device = endpoint_service.admit_device(binding.principal_ref, binding.subnet_ref, "session:voice", permission="granted", speech_playback=True)
    chat_id = "speech-routing-test"
    conversation_store.upsert_conversation(conversation_id=chat_id, owner="skill:review", webspace_id="desk")
    scope = {"subnet_ref": binding.subnet_ref, "purpose": "conversation", "conversation_id": chat_id}
    set_rule(service, binding.principal_ref, binding.subnet_ref, scope,
             {"mode": "center_only", "endpoint_ids": [], "playback_endpoint_id": device["endpoint_id"]}, expected_revision=1)
    conversation = conversation_store.get_conversation(chat_id)
    assert not conversation_routing.plan(conversation, binding.principal_ref, None,
        {"voice_output_owner": {"kind": "browser"}})
    routes = conversation_routing.plan(conversation, binding.principal_ref, None, {})
    publication = conversation_publication.publish(publication_key="speech", conversation_id=chat_id,
        owner="skill:review", webspace_id="desk", text="Review ready", route_ids=list(routes), shared_routes=routes)
    assert conversation_delivery.dispatch_once(now=time.time(), transport="web")
    with pytest.raises(PermissionError):
        device_delivery.pull(binding.principal_ref, device["endpoint_id"], "session:another")
    item, = device_delivery.pull(binding.principal_ref, device["endpoint_id"], "session:voice")["items"]
    assert item["kind"] == "speech" and item["text"] == "Review ready"
    proof = {key: item[key] for key in ("intent_id", "presentation_token")}
    assert device_delivery.speech_playback_allowed(binding.principal_ref, device["endpoint_id"], "session:voice", **proof)
    assert not device_delivery.speech_playback_allowed(binding.principal_ref, device["endpoint_id"], "session:wrong", **proof)
    result = device_delivery.acknowledge(binding.principal_ref, device["endpoint_id"], "session:voice",
        intent_id=item["intent_id"], presentation_token=item["presentation_token"], evidence="played")
    assert result == {"status": "played", "read": False}
    assert conversation_publication.output_status(publication["publication_id"])[0]["status"] == "delivered"

    next_publication = conversation_publication.publish(publication_key="speech:next", conversation_id=chat_id,
        owner="skill:review", webspace_id="desk", text="A later reply", route_ids=list(routes), shared_routes=routes)
    assert conversation_delivery.dispatch_once(transport="web")
    item, = device_delivery.pull(binding.principal_ref, device["endpoint_id"], "session:voice")["items"]
    proof = {key: item[key] for key in ("intent_id", "presentation_token")}
    set_rule(service, binding.principal_ref, binding.subnet_ref, scope,
             {"mode": "off", "endpoint_ids": []}, expected_revision=2)
    assert not device_delivery.speech_playback_allowed(binding.principal_ref, device["endpoint_id"], "session:voice", **proof)
    assert device_delivery.acknowledge(binding.principal_ref, device["endpoint_id"], "session:voice",
        **proof, evidence="cancelled") == {"status": "cancelled", "read": False}
    assert conversation_publication.output_status(next_publication["publication_id"])[0]["status"] == "suppressed"


def test_temporary_policy_expires_over_latest_rules_and_keeps_distinct_pa_mode(notification_runtime):
    from adaos.services.notifications.policy import effective_choice

    service, binding, _, clock = notification_runtime
    binding, _, endpoints = configure(service, binding)
    prefs = service.preferences.read(binding.principal_ref, binding.subnet_ref)
    prefs["temporary_profile"] = {"expires_at": clock[0] + 30, "rules": [
        {"scope": {"purpose": "notification"}, "choice": {"mode": "off", "endpoint_ids": []}},
        {"scope": {"pending_actions": True}, "choice": {"mode": "immediate", "endpoint_ids": [endpoints[1]["endpoint_id"]]}},
    ]}
    service.write_preferences(binding.principal_ref, binding.subnet_ref, prefs, expected_revision=1)
    saved = service.preferences.read(binding.principal_ref, binding.subnet_ref)
    assert effective_choice({}, saved, now=clock[0])["mode"] == "off"
    assert effective_choice({"pending_actions": True}, saved, now=clock[0])["endpoint_ids"] == [endpoints[1]["endpoint_id"]]
    saved["defaults"] = {"mode": "center_only", "endpoint_ids": []}
    service.write_preferences(binding.principal_ref, binding.subnet_ref, saved, expected_revision=2)
    restored = NotificationService().preferences.read(binding.principal_ref, binding.subnet_ref)
    assert effective_choice({"pending_actions": True}, restored, now=clock[0] + 31)["mode"] == "center_only"


def test_one_shot_canonical_decision_is_retired_when_interaction_changes(notification_runtime, monkeypatch):
    from dataclasses import replace
    from datetime import datetime, timedelta, timezone
    from pathlib import Path

    from adaos.services import conversation_interactions
    from adaos.services.notifications import pending_actions
    from adaos.services.notifications.relay import authorize

    service, binding, _, clock = notification_runtime
    clock[0] = datetime.now(timezone.utc).timestamp()
    binding, _, (endpoint,) = configure(service, binding, transports=("max",))
    binding = replace(binding, instance_id="decision-example")
    manifest_path = Path(__file__).resolve().parents[1] / "src/adaos/skills_templates/notification_decision/notifications.json"
    service.admit_catalog(binding, json.loads(manifest_path.read_text(encoding="utf-8")))
    interaction = conversation_interactions.create_interaction(
        conversation_id="decision-delivery", owner=binding.author_ref, prompt="Review tomorrow's plan",
        actions=[{"action_id": "approve", "label": "Approve", "command": "approve", "value": "approve",
                  "principal_scope": [binding.principal_ref]}],
        task_ref={"kind": "task", "id": "review-plan"},
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        metadata={"interaction_role": "required_decision"},
    )
    action_id = interaction["interaction_id"]
    routes = pending_actions.PendingActionChannels(binding.principal_ref, binding.subnet_ref, service=service)
    routes.write(binding.application_id, {"mode": "center_only", "endpoint_ids": []}, expected_revision=1)
    service.emit(binding, category_id="decision.required", event_id="plan-review", source_id="plan-review",
                 source_revision=1, payload={"title": "Plan review", "interaction_id": action_id})
    monkeypatch.setattr(pending_actions, "live_application_authority", lambda *_: True)
    monkeypatch.setattr(delivery, "live_application_authority", lambda *_: True)

    view = routes.send(action_id, canonical=True, endpoint_id=endpoint["endpoint_id"], expected_revision=endpoint["revision"])
    assert view["items"][0]["response_surface"] == "desktop"
    with service.store.connect() as con:
        output = con.execute("SELECT intent_id FROM notification_outputs").fetchone()
    guard = durable_delivery.get_envelope(output["intent_id"])["payload"]["data"]["relay_guard"]
    assert authorize(guard["intent_id"], guard["token"])["allowed"] is True
    conversation_interactions.transition_interaction(
        action_id, "cancel", expected_generation=interaction["generation"], reason="test_decision_changed",
    )
    assert authorize(guard["intent_id"], guard["token"])["reason"] == "decision_changed"
    adapter = Adapter()
    assert conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert adapter.sent == []
    assert routes.delivery(action_id, canonical=True)["items"][0]["delivery_status"] == "suppressed"


def test_latest_mute_and_source_withdrawal_stop_queued_sends(notification_runtime, monkeypatch):
    service, binding, _, clock = notification_runtime
    binding, _, _ = configure(service, binding)
    monkeypatch.setattr(delivery, "live_application_authority", lambda *a: True)
    emit(service, binding)
    prefs = service.preferences.read(binding.principal_ref, binding.subnet_ref)
    prefs["defaults"]["mode"] = "off"
    service.preferences.write(binding.principal_ref, binding.subnet_ref, prefs, expected_revision=1)
    adapter = Adapter()
    assert conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert adapter.sent == []
    with service.store.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM conversation_output_intents WHERE status='suppressed'").fetchone()[0] == 2


def test_quiet_notice_is_rescheduled_after_restart_using_current_policy(notification_runtime, monkeypatch):
    service, binding, _, clock = notification_runtime
    binding, _, _ = configure(service, binding)
    monkeypatch.setattr(delivery, "live_application_authority", lambda *a: True)
    prefs = service.preferences.read(binding.principal_ref, binding.subnet_ref)
    prefs["quiet_hours"].update(enabled=True, timezone="Europe/Moscow")
    service.preferences.write(binding.principal_ref, binding.subnet_ref, prefs, expected_revision=1)
    receipt = emit(service, binding)
    assert service.get(binding.principal_ref, receipt["notification_id"])["decision"]["reason"] == "quiet_hours"
    adapter = Adapter()
    assert not conversation_delivery.dispatch_once(adapter, now=clock[0])
    clock[0] = 1794200400  # 05:00 UTC, 08:00 Moscow
    restarted = NotificationService(clock=service.clock)
    assert restarted.schedule_due() == 1
    assert conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert len(adapter.sent) == 2


def test_revoked_endpoint_and_source_grant_are_final_dispatch_gates(notification_runtime, monkeypatch):
    service, binding, _, clock = notification_runtime
    binding, endpoints, items = configure(service, binding)
    emit(service, binding)
    endpoints.set_status(binding.principal_ref, items[0]["endpoint_id"], status="paused", expected_revision=1)
    # No fake authority override: there is no Application grant for this fixture.
    adapter = Adapter()
    assert conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert adapter.sent == []
    with service.store.connect() as con:
        errors = [r[0] for r in con.execute("SELECT last_error FROM conversation_output_intents")]
    assert "endpoint_paused_or_revoked" in errors
    assert "permission_denied" in errors


def test_old_content_is_suppressed_and_new_content_keeps_stable_author(notification_runtime, monkeypatch):
    service, binding, _, clock = notification_runtime
    binding, _, _ = configure(service, binding)
    monkeypatch.setattr(delivery, "live_application_authority", lambda *a: True)
    emit(service, binding)
    emit(service, binding, event_id="E2", source_revision=2, payload={"title": "Final"})
    adapter = Adapter()
    for _ in range(2):
        assert conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert not conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert len(adapter.sent) == 2
    assert all(x[0]["payload"]["text"].endswith("Reviewer: Completed: Final") for x in adapter.sent)


def test_conversation_dispatch_rechecks_quiet_policy_not_the_frozen_flag(monkeypatch):
    from adaos.services import conversation_store, conversation_publication
    from adaos.services.conversation_attention import default_attention_policy
    monkeypatch.setattr(conversation_publication.time, "time", lambda: 1794168000.0)
    attention = default_attention_policy()
    attention["quiet_hours"].update(enabled=True, timezone="Europe/Moscow")
    conversation_store.upsert_conversation(conversation_id="quiet:legacy", owner="skill:test", webspace_id="test",
        policy={"output_route_ids": ["route:quiet"], "attention_policy": attention})
    durable_delivery.create_reply_route("quiet:legacy", route_id="route:quiet", transport="telegram",
        principal_scope=["user:alice"], destination_ref={"hub_id": "A"})
    result = conversation_publication.publish(conversation_id="quiet:legacy", owner="skill:test", webspace_id="test",
        publication_key="one", text="Completed", route_ids=["route:quiet"])
    # The envelope was created with default attention; dispatch must use current policy.
    envelope = durable_delivery.get_envelope(result["intent_ids"][0])
    assert envelope["attention_plan"]["quiet_hours_applied"] is False
    adapter = Adapter()
    assert conversation_delivery.dispatch_once(adapter, now=1794168000)
    assert adapter.sent == []
    assert not conversation_delivery.dispatch_once(adapter, now=1794168001)
    assert conversation_delivery.dispatch_once(adapter, now=1794200400)
    assert len(adapter.sent) == 1


def test_quiet_schedule_survives_clock_jumps_without_replaying_delivery(notification_runtime, monkeypatch):
    service, binding, _, clock = notification_runtime
    binding, _, _ = configure(service, binding, transports=("max",))
    monkeypatch.setattr(delivery, "live_application_authority", lambda *a: True)
    prefs = service.preferences.read(binding.principal_ref, binding.subnet_ref)
    prefs["quiet_hours"].update(enabled=True, timezone="Europe/Moscow")
    service.preferences.write(binding.principal_ref, binding.subnet_ref, prefs, expected_revision=1)
    receipt = emit(service, binding)
    adapter = Adapter()
    clock[0] -= 3600
    restarted = NotificationService(clock=service.clock)
    restarted.schedule_due()
    assert not conversation_delivery.dispatch_once(adapter, now=clock[0])
    clock[0] = 1794204000  # forward beyond the persisted 05:00 UTC due time
    assert restarted.schedule_due() == 1
    assert conversation_delivery.dispatch_once(adapter, now=clock[0])
    clock[0] -= 7200
    restarted.schedule_due()
    assert not conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert emit(restarted, binding) == receipt
    assert len(adapter.sent) == 1


def test_timezone_change_replans_quiet_notification_without_waiting_for_old_due(notification_runtime, monkeypatch):
    service, binding, _, clock = notification_runtime
    binding, _, _ = configure(service, binding, transports=("max",))
    monkeypatch.setattr(delivery, "live_application_authority", lambda *a: True)
    prefs = service.preferences.read(binding.principal_ref, binding.subnet_ref)
    prefs["quiet_hours"].update(enabled=True, timezone="Europe/Moscow")
    service.preferences.write(binding.principal_ref, binding.subnet_ref, prefs, expected_revision=1)
    receipt = emit(service, binding)
    prefs = service.preferences.read(binding.principal_ref, binding.subnet_ref)
    prefs["quiet_hours"]["timezone"] = "UTC"
    service.preferences.write(binding.principal_ref, binding.subnet_ref, prefs, expected_revision=2)
    assert service.recheck_preferences() == 1
    adapter = Adapter()
    assert conversation_delivery.dispatch_once(adapter, now=clock[0])
    assert len(adapter.sent) == 1
    assert service.get(binding.principal_ref, receipt["notification_id"])["decision"]["reason"] == "immediate"


def test_quiet_window_does_not_label_a_still_current_source_as_expired(notification_runtime):
    from dataclasses import replace
    service, binding, manifest, clock = notification_runtime
    binding, _, _ = configure(service, binding, transports=("max",))
    binding = replace(binding, release_digest="sha256:short-lived")
    manifest["categories"][0]["lifetime_seconds"] = 900
    service.admit_catalog(binding, manifest)
    prefs = service.preferences.read(binding.principal_ref, binding.subnet_ref)
    prefs["quiet_hours"].update(enabled=True, timezone="Europe/Moscow")
    service.preferences.write(binding.principal_ref, binding.subnet_ref, prefs, expected_revision=1)
    receipt = emit(service, binding)
    record = service.get(binding.principal_ref, receipt["notification_id"])
    assert record["source_state"] == "active" and record["expires_at"] > clock[0]
    assert record["decision"]["reason"] == "deferred_beyond_expiry"
    assert record["decision"]["visible"] and not record["decision"]["alert"]
    assert not conversation_delivery.dispatch_once(Adapter(), now=clock[0])
