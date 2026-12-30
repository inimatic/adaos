from dataclasses import replace
import json
import time
from types import SimpleNamespace

import pytest

from adaos.services import conversation_delivery, max_delivery
from adaos.services.agent_context import get_ctx
from adaos.services.development_tickets import DevelopmentTicketService
from adaos.services.trial_permission_actions import list_personal_actions, owner_ref
from adaos.services.trial_permission_notifications import (
    publish_notice,
    respond_from_messenger,
)
from test_notification_delivery import configure
from test_notification_runtime import notification_runtime
from test_pending_actions import pending_action_docs


@pytest.mark.parametrize(("outcome", "label"), [
    (("processing", "refuse"), "Accepted for processing."),
    (("responded", "refuse"), "Permission for this Trial was denied."),
    (("expired", None), "Request expired"),
    (("superseded", None), "Request superseded"),
])
def test_closed_message_keeps_the_original_trial_heading(outcome, label):
    from adaos.services.notifications.message_updates import _result_text

    heading = "Applications 0.1.76 · Trial permissions"
    payload = {"text": f"{heading}\n\nOriginal permission details",
               "data": {"presentation_locale": "en", "trial_permission_buttons": {"refuse": "Refuse"}}}
    assert _result_text(payload, outcome) == f"{heading}\n{label}"
    assert _result_text({"data": payload["data"]}, outcome) == label


@pytest.fixture
def trial_request(tmp_path, monkeypatch, pending_action_docs):
    monkeypatch.setattr("adaos.services.development_tickets.current_authority_state_dir", lambda: tmp_path)
    service = DevelopmentTicketService()
    ctx = get_ctx()
    digest = "sha256:" + "b" * 64
    ticket = service.report_publication_gate_failure(
        component_type="scenario", component_id="infra_ops", gate="live_readiness",
        error="TrialPermissionReviewRequired", task_id="task.one", webspace_id="release-desk",
        run_policy="await_user_permission_decision",
        metadata={"requires_user_decision": True, "decision_kind": "trial_permission",
                  "package_digest": digest, "declared_permissions": ["workspace.read", "workspace.write"],
                  "application_title": "Infrastructure", "package_version": "0.1.8"},
    )["ticket"]
    result = service.publish_publication_permission_pending_action(
        ticket["ticket_id"], object_type="scenario", object_id="infra_ops", task_id="task.one",
        webspace_id="release-desk", package_digest=digest, permissions=["workspace.read", "workspace.write"],
        ctx=ctx,
    )
    return ctx, result["ticket"], result["pending_action"]


@pytest.mark.asyncio
async def test_trial_decision_is_one_personal_card_without_writing_other_desktops(trial_request, pending_action_docs):
    ctx, ticket, action = trial_request
    owner = owner_ref(ctx)
    cards = await list_personal_actions(ctx, principal={"kind": "user", "actor_id": owner}, locale="ru")
    assert len(cards) == 1
    card = cards[0]
    assert card["id"] == action["id"]
    assert card["domain_ref"]["ticket_id"] == ticket["ticket_id"]
    assert card["webspace_id"] == "release-desk"
    assert card["title"] == "Infrastructure · Разрешения для Trial"
    assert "Пакет сценария infra_ops 0.1.8" in card["request_text"]
    assert "читать данные рабочего пространства" in card["request_text"]
    assert "При отказе" in card["request_text"]
    assert await list_personal_actions(ctx, principal={"kind": "user", "actor_id": "user:guest"}) == []
    assert set(pending_action_docs) == {"release-desk"}


def test_trial_versions_follow_the_same_task_and_exact_package(trial_request, monkeypatch):
    from adaos.services.builder.automation import BuilderAutomationService
    from adaos.services.trial_permission_actions import active_request, decision_copy, reviewed_trial_project

    _, ticket, _ = trial_request
    req = active_request(ticket)
    session = {"session_id": "automation.scenario.infra_ops", "current_task_id": req["task_id"],
               "completion_readiness": {"project_composition_checkpoint": {
                   "status": "applied", "project_ref": "project:infra_ops", "version": "0.1.5",
                   "task_id": req["task_id"], "checkpointed_component_refs": ["scenario:infra_ops"]},
                   "vcs_checkpoints": [{"ok": True, "kind": "scenario", "name": "infra_ops", "package_digest": req["package_digest"]}]}}
    project = reviewed_trial_project(session, "scenario", "infra_ops", req["task_id"], req["package_digest"])
    recorded = {**ticket, "metadata": {**ticket["metadata"], "trial_project": project,
                "permission_purposes": {"workspace.read": "Read the selected folder.",
                                        "unrequested.write": "Write to unrelated folders."}}}
    copy = decision_copy(recorded, req, locale="ru")
    assert copy["title"] == "Infrastructure 0.1.5 · Разрешения для Trial"
    assert "Пакет сценария infra_ops 0.1.8" in copy["request_text"]
    assert "Read the selected folder." in copy["request_text"]
    assert "Write to unrelated folders." not in copy["request_text"]
    assert "0.1.5" not in decision_copy(recorded, {**req, "package_digest": "another-package"}, locale="en")["title"]
    assert "Read the selected folder." not in decision_copy(recorded, {**req, "package_digest": "another-package"}, locale="en")["request_text"]
    assert reviewed_trial_project(session, "scenario", "infra_ops", "other-task", req["package_digest"]) is None
    legacy = {**ticket, "metadata": {**ticket["metadata"], "session_id": session["session_id"]}}
    monkeypatch.setattr(BuilderAutomationService, "from_context",
                        classmethod(lambda cls, **kwargs: SimpleNamespace(get_session=lambda *args: session)))
    assert decision_copy(legacy, req, locale="en")["title"] == "Infrastructure 0.1.5 · Trial permissions"
    session["completion_readiness"]["project_composition_checkpoint"]["status"] = "superseded"
    assert decision_copy(legacy, req, locale="en")["title"] == "Infrastructure · Trial permissions"


def test_closing_trial_ticket_cancels_the_card_in_its_original_webspace(trial_request, pending_action_docs):
    from adaos.services.pending_actions import list_pending_actions

    _, ticket, action = trial_request
    result = DevelopmentTicketService().close_ticket(ticket["ticket_id"], reason="obsolete", actor="user:owner")
    snapshot = list_pending_actions(webspace_id="release-desk")
    assert result["status"] == "closed"
    assert snapshot["active"] == []
    assert snapshot["by_id"][action["id"]]["cancellation"]["reason"] == "ticket_closed"
    assert set(pending_action_docs) == {"release-desk"}


@pytest.mark.asyncio
async def test_personal_history_restores_terminal_trial_without_offering_a_second_decision(trial_request):
    ctx, ticket, action = trial_request
    principal = {"kind": "user", "actor_id": owner_ref(ctx)}
    assert await list_personal_actions(ctx, principal=principal, history=True) == []
    DevelopmentTicketService().close_ticket(ticket["ticket_id"], reason="obsolete", actor=principal["actor_id"])
    card, = await list_personal_actions(ctx, principal=principal, history=True, locale="ru")
    assert (card["id"], card["webspace_id"], card["status"]) == (action["id"], "release-desk", "cancelled")
    assert card["allowed_actions"] == [] and "Разрешения для Trial" in card["title"]
    assert await list_personal_actions(ctx, principal=principal) == []
    assert await list_personal_actions(ctx, principal={"kind": "user", "actor_id": "user:guest"}, history=True) == []


@pytest.mark.asyncio
async def test_response_to_stale_trial_retires_it_without_a_decision(trial_request, monkeypatch):
    from adaos.services import pending_actions

    ctx, ticket, action = trial_request
    # Model a historical card whose ticket was closed without updating its room.
    with monkeypatch.context() as old_runtime:
        old_runtime.setattr(pending_actions, "cancel_pending_action", lambda *a, **k: None)
        DevelopmentTicketService().close_ticket(ticket["ticket_id"], reason="obsolete", actor="user:owner")
    routed = []
    monkeypatch.setattr(pending_actions, "_publish_route_response", lambda *args: routed.append(args))
    args = {"ctx": ctx, "webspace_id": action["webspace_id"]}
    with pytest.raises(PermissionError, match="verified owner"):
        await pending_actions.respond_pending_action_async(action["id"], "postpone", **args,
            responder={"verified": True, "actor": "user:other"})
    assert (await pending_actions.list_pending_actions_async(webspace_id=action["webspace_id"]))["active"] == [action["id"]]
    args["responder"] = {"verified": True, "actor": owner_ref(ctx)}
    result = await pending_actions.respond_pending_action_async(action["id"], "postpone", **args)
    assert result["outcome"] == "already_processed" and result["terminal"] is True
    assert result["action"]["status"] == "cancelled" and result["response"] is None
    assert (await pending_actions.respond_pending_action_async(action["id"], "approve", **args))["duplicate"]
    assert (await pending_actions.list_pending_actions_async(webspace_id=action["webspace_id"]))["active"] == []
    assert routed == []
    assert DevelopmentTicketService().get_ticket(ticket["ticket_id"])["status"] == "closed"


@pytest.mark.asyncio
@pytest.mark.parametrize("first_transport", ["telegram", "max"])
async def test_selected_telegram_and_max_buttons_share_the_exact_decision(
    trial_request, notification_runtime, monkeypatch, first_transport,
):
    ctx, ticket, action = trial_request
    service, binding, _, clock = notification_runtime
    clock[0] = time.time()
    binding, _, _ = configure(service, replace(binding, principal_ref=owner_ref(ctx)))
    # Delivery preferences must resolve their exact destinations even when
    # more than a page of historical browser registrations sorts before them.
    with service.store.connect() as con:
        con.executemany("""INSERT INTO notification_endpoints(
            endpoint_id,principal_ref,subnet_ref,transport,route_id,revision,status,label,
            capabilities_json,observed_at,expires_at,binding_digest) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", [
            (f"endpoint:{index:064x}", binding.principal_ref, binding.subnet_ref, "web",
             f"historical-browser:{index}", 1, "active", "Browser", "{}", clock[0] - 86400, None, "historical")
            for index in range(120)
        ])
        con.commit()
    sent = []

    class Root:
        def request(self, method, path, **kwargs):
            if path.endswith("/capabilities"):
                return {"schema": "adaos.notifications.relay_capabilities.v1", "guard_version": 1,
                        "online_source_check": True, "personal_destinations_only": True,
                        "authority_routing_version": 1, "trial_permission_buttons": True}
            sent.extend(kwargs["json"]["messages"])
            return {"accepted": True, "guard_version": 1}

    monkeypatch.setattr(max_delivery, "root_client", Root)
    profile = SimpleNamespace(language="ru", locale="en-US")
    monkeypatch.setattr("adaos.services.trial_permission_notifications.current_user_profile_service",
                        lambda _ctx: SimpleNamespace(get_profile=lambda: profile))
    first = publish_notice(ctx, ticket, action)
    assert publish_notice(ctx, ticket, action, locale="ru") == first
    assert publish_notice(ctx, ticket, action, locale="en") == first
    active = service.list(binding.principal_ref, view="needs_action", kind="pending_action")["items"]
    assert [item["kind"] for item in active] == ["pending_action"]
    assert service.list(binding.principal_ref, view="needs_action", kind="notification")["items"] == []
    assert conversation_delivery.dispatch_once(transport="telegram")
    assert conversation_delivery.dispatch_once(transport="max")
    assert not conversation_delivery.dispatch_once(transport="max")

    tg_buttons = sent[0]["keyboard"]["inline_keyboard"][0]
    assert "Разрешения для Trial" in sent[0]["text"]
    assert "Пакет сценария infra_ops 0.1.8" in sent[0]["text"]
    assert [button["text"] for button in tg_buttons] == ["Разрешить для Trial", "Отказать"]
    assert all(len(button["callback_data"].encode()) <= 64 for button in tg_buttons)
    with service.store.connect() as con:
        max_message = json.loads(con.execute("SELECT request_json FROM max_outbound_attempts").fetchone()[0])["messages"][0]
    assert "Разрешения для Trial" in max_message["text"]
    assert "Пакет сценария infra_ops 0.1.8" in max_message["text"]
    assert max_message["keyboard"]["inline_keyboard"][0][0]["text"] == "Разрешить для Trial"
    max_button = max_message["keyboard"]["inline_keyboard"][1][0]["callback_data"]
    assert max_button != tg_buttons[1]["callback_data"]

    tg = {"io_type": "telegram", "hub_id": "A", "bot_id": "test", "chat_id": "101", "user_id": "101",
          "idempotency_key": "telegram-click"}
    max_meta = {"io_type": "max", "hub_id": "A", "bot_id": "test", "chat_id": "202", "user_id": "alice",
                "binding_id": "binding:max", "idempotency_key": "max-click"}
    with pytest.raises(PermissionError, match="verified messenger"):
        await respond_from_messenger(ctx, tg_buttons[0]["callback_data"], tg, source="io.http")
    with pytest.raises(PermissionError, match="another messenger binding"):
        await respond_from_messenger(ctx, tg_buttons[0]["callback_data"], {**tg, "user_id": "999"}, source="io.nats")
    with pytest.raises(PermissionError):
        await respond_from_messenger(ctx, max_button, tg, source="io.nats")
    attempts = [
        (tg_buttons[0]["callback_data"], tg, "io.nats", "approve"),
        (max_button, max_meta, "max.root.mailbox", "refuse"),
    ]
    if first_transport == "max":
        attempts.reverse()
    first_token, first_meta, first_source, decision = attempts[0]
    result = await respond_from_messenger(ctx, first_token, first_meta, source=first_source)
    assert result["action"]["id"] == action["id"]
    assert result["response"]["responder"]["actor"] == owner_ref(ctx)
    assert result["response"]["response_action_id"] == decision
    second_token, second_meta, second_source, _ = attempts[1]
    processed = await respond_from_messenger(ctx, second_token, second_meta, source=second_source)
    assert processed["outcome"] == "already_processed" and processed["response"] is None
    assert processed["action"]["response"]["response_action_id"] == decision


@pytest.mark.parametrize("send_to_max", [False, True])
def test_center_only_and_deselected_endpoints_do_not_send(trial_request, notification_runtime, send_to_max):
    ctx, ticket, action = trial_request
    service, binding, _, clock = notification_runtime
    clock[0] = time.time()
    binding, _, endpoints = configure(service, replace(binding, principal_ref=owner_ref(ctx)))
    prefs = service.preferences.read(binding.principal_ref, binding.subnet_ref)
    prefs["defaults"] = {"mode": "immediate", "endpoint_ids": [endpoints[1]["endpoint_id"]]} if send_to_max else {
        "mode": "center_only", "endpoint_ids": [],
    }
    service.preferences.write(binding.principal_ref, binding.subnet_ref, prefs, expected_revision=1)
    publish_notice(ctx, ticket, action, locale="en")
    with service.store.connect() as con:
        routes = list(con.execute("SELECT route_id FROM conversation_output_intents"))
    assert [row[0] for row in routes] == (["route:max"] if send_to_max else [])


def test_application_pa_route_keeps_other_notifications_and_inherits_on_reset(trial_request, notification_runtime):
    from adaos.services.notifications.pending_actions import PendingActionChannels
    from test_notification_runtime import emit

    ctx, ticket, action = trial_request
    service, binding, _, clock = notification_runtime
    clock[0] = time.time()
    binding, _, (telegram, max_endpoint) = configure(service, replace(binding, principal_ref=owner_ref(ctx)))
    routes = PendingActionChannels(binding.principal_ref, binding.subnet_ref, service=service)
    inherited = routes.settings("infra_ops")
    assert inherited["rule"] is None
    assert set(inherited["effective"]["endpoint_ids"]) == {telegram["endpoint_id"], max_endpoint["endpoint_id"]}
    selected = routes.write("infra_ops", {"mode": "immediate", "endpoint_ids": [max_endpoint["endpoint_id"]]},
                            expected_revision=inherited["revision"])
    assert selected["effective"]["endpoint_ids"] == [max_endpoint["endpoint_id"]]
    assert routes.settings("other")["rule"] is None
    emit(service, binding)
    notice = publish_notice(ctx, ticket, action, locale="ru")
    result = routes.delivery(action["id"], canonical=False)
    by_transport = {item["transport"]: item for item in result["items"]}
    assert by_transport["max"]["delivery_status"] == "pending"
    assert by_transport["telegram"]["delivery_status"] is None
    assert selected["inherited"] == inherited["inherited"]
    with service.store.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM notification_outputs").fetchone()[0] == 3
    removed = routes.write("infra_ops", None, expected_revision=selected["revision"])
    assert removed["rule"] is None
    assert removed["effective"]["endpoint_ids"] == inherited["effective"]["endpoint_ids"]
    assert publish_notice(ctx, ticket, action, locale="ru") == notice
    assert routes.delivery(action["id"], canonical=False)["items"] == result["items"]


def test_unverified_max_binding_is_visible_but_cannot_receive_a_pending_action(trial_request, notification_runtime):
    from adaos.services.notifications.pending_actions import PendingActionChannels

    ctx, ticket, action = trial_request
    service, binding, _, clock = notification_runtime
    clock[0] = time.time()
    binding, _, (max_endpoint,) = configure(service, replace(binding, principal_ref=owner_ref(ctx)), transports=("max",))
    routes = PendingActionChannels(binding.principal_ref, binding.subnet_ref, service=service)
    with service.store.connect() as con:
        con.execute("""UPDATE notification_endpoints
            SET capabilities_json=json_set(capabilities_json,'$.source_audience','unverified')
            WHERE endpoint_id=?""", (max_endpoint["endpoint_id"],))
        con.commit()
    publish_notice(ctx, ticket, action, locale="ru")
    settings = routes.settings()
    assert settings["endpoints"][0]["status"] == "unverified"
    endpoint = routes.delivery(action["id"], canonical=False)["items"][0]
    assert endpoint["status"] == "unverified"
    assert not endpoint["can_send"]
    with pytest.raises(PermissionError):
        routes.send(action["id"], canonical=False, endpoint_id=endpoint["endpoint_id"], expected_revision=endpoint["revision"])


@pytest.mark.asyncio
async def test_one_shot_max_uses_private_trial_outbox_under_pa_mute(trial_request, notification_runtime):
    from adaos.services import durable_delivery
    from adaos.services.notifications.pending_actions import PendingActionChannels
    from adaos.services.notifications.relay import authorize
    from adaos.services.trial_permission_notifications import messenger_buttons

    ctx, ticket, action = trial_request
    service, binding, _, clock = notification_runtime
    clock[0] = time.time()
    binding, _, (max_endpoint,) = configure(service, replace(binding, principal_ref=owner_ref(ctx)), transports=("max",))
    routes = PendingActionChannels(binding.principal_ref, binding.subnet_ref, service=service)
    routes.write(None, {"mode": "off", "endpoint_ids": []}, expected_revision=1)
    notice = publish_notice(ctx, ticket, action, locale="en")
    assert service.get(binding.principal_ref, notice["notification_id"])["text"] == ""

    args = {"canonical": False, "endpoint_id": max_endpoint["endpoint_id"], "expected_revision": max_endpoint["revision"],
            "locale": "ru"}
    assert routes.delivery(action["id"], canonical=False)["items"][0]["can_send"]
    assert routes.send(action["id"], **args)["items"][0]["delivery_status"] == "pending"
    assert routes.send(action["id"], **args)["items"][0]["delivery_status"] == "pending"
    with pytest.raises(PermissionError):
        PendingActionChannels("user:another", binding.subnet_ref, service=service).send(action["id"], **args)
    assert routes.settings()["queue_count"] == 1
    with service.store.connect() as con:
        output = con.execute("SELECT intent_id FROM notification_outputs").fetchone()
    envelope = durable_delivery.get_envelope(output["intent_id"])
    guard = envelope["payload"]["data"]["relay_guard"]
    assert authorize(guard["intent_id"], guard["token"])["allowed"]
    assert conversation_delivery.dispatch_once(now=clock[0], transport="max")
    with service.store.connect() as con:
        messages = json.loads(con.execute("SELECT request_json FROM max_outbound_attempts").fetchone()[0])["messages"]
    assert "Infrastructure · Разрешения для Trial" in messages[0]["text"]
    assert "Пакет сценария infra_ops 0.1.8" in messages[0]["text"]
    assert "Разрешения для Trial" in messages[0]["text"]
    buttons = messenger_buttons(envelope)
    assert [button["label"] for button in buttons] == ["Разрешить для Trial", "Отказать"]
    result = await respond_from_messenger(ctx, buttons[0]["token"], {
        "io_type": "max", "hub_id": "A", "bot_id": "test", "chat_id": "202", "user_id": "alice",
        "binding_id": "binding:max", "idempotency_key": "one-shot-max-answer",
    }, source="max.root.mailbox")
    assert result["action"]["id"] == action["id"]
    assert result["response"]["response_action_id"] == "approve"
    assert routes.settings()["effective"]["mode"] == "off"


@pytest.mark.asyncio
async def test_trial_response_updates_delivered_surfaces_and_late_receipts(trial_request, notification_runtime, monkeypatch):
    from adaos.services import durable_delivery, telegram_delivery
    from adaos.services.notifications.message_updates import reconcile_message_updates
    from adaos.services.notifications.relay import authorize
    from adaos.services.trial_permission_notifications import messenger_buttons

    ctx, ticket, action = trial_request
    service, binding, _, clock = notification_runtime
    clock[0] = time.time()
    binding, _, _ = configure(service, replace(binding, principal_ref=owner_ref(ctx)))
    accepted = []

    class Root:
        supports_updates = False

        def request(self, method, path, **kwargs):
            if path.endswith("/capabilities"):
                return {"schema": "adaos.notifications.relay_capabilities.v1", "guard_version": 1,
                        "online_source_check": True, "personal_destinations_only": True, "authority_routing_version": 1,
                        "trial_permission_buttons": True, "telegram_message_updates": self.supports_updates}
            if path.endswith("/receipt/status"):
                assert kwargs["json"] == {"operation_key": accepted[-1]["operation_key"]}
                return {"schema": "adaos.max.receipt_status.v1", "ok": True, "found": False, "receipt": None}
            accepted.append(kwargs["json"])
            return {"ok": True, "accepted": True, "guard_version": 1}

    monkeypatch.setattr(max_delivery, "root_client", Root)
    publish_notice(ctx, ticket, action, locale="ru")
    assert conversation_delivery.dispatch_once(transport="telegram")
    assert conversation_delivery.dispatch_once(transport="max")
    with service.store.connect() as con:
        originals = {row["route_id"]: dict(row) for row in con.execute("SELECT * FROM conversation_output_intents")}
        max_send = con.execute("SELECT operation_key FROM max_outbound_attempts").fetchone()
    original_max = originals["route:max"]
    original_tg = originals["route:telegram"]
    max_delivery.complete({
        "schema": "adaos.max.delivery_receipt.v1", "receipt_id": "original-max",
        "delivery_attempt_id": original_max["transport_attempt_id"], "operation_key": max_send["operation_key"],
        "transport": "max", "delivered": True, "external_message_ids": ["mid.original"], "error": None,
        "completed_at": durable_delivery._now(),
    })
    assert reconcile_message_updates(service) == 0

    original_envelope = durable_delivery.get_envelope(original_max["envelope_id"])
    await respond_from_messenger(ctx, messenger_buttons(original_envelope)[0]["token"], {
        "io_type": "max", "hub_id": "A", "bot_id": "test", "chat_id": "202", "user_id": "alice",
        "binding_id": "binding:max", "idempotency_key": "decision-fanout",
    }, source="max.root.mailbox")

    # The committed click queued the edit to the receipted MAX original
    # before the permission consumer or any periodic reconciliation ran.
    with service.store.connect(read_only=True) as con:
        assert con.execute("SELECT COUNT(*) FROM notification_message_copy_edits").fetchone()[0] == 1
    assert reconcile_message_updates(service) == 0
    # Telegram's provider confirmation may arrive after the decision.
    tg_attempt = telegram_delivery.get_attempt(original_tg["transport_attempt_id"])
    conversation_delivery.apply_receipt({
        "schema": "adaos.telegram.delivery_receipt.v1", "receipt_id": "original-tg",
        "delivery_attempt_id": tg_attempt["attempt_id"], "operation_key": tg_attempt["operation_key"],
        "transport": "telegram", "delivered": True, "external_message_ids": ["412"], "duplicate_suppressed": 0,
        "error": None, "completed_at": durable_delivery._now(),
    })
    assert reconcile_message_updates(service) == 1
    assert reconcile_message_updates(service) == 0
    with service.store.connect(read_only=True) as con:
        edits = {row["original_intent_id"]: row["update_intent_id"] for row in con.execute(
            "SELECT original_intent_id,update_intent_id FROM notification_message_copy_edits"
        )}
    heading = original_envelope["payload"]["text"].splitlines()[0]
    assert "Trial" in heading
    expected = f"{heading}\nПринято в работу."
    for original, mid in ((original_max, "mid.original"), (original_tg, "412")):
        envelope = durable_delivery.get_envelope(edits[original["intent_id"]])
        assert envelope["payload"]["text"] == expected
        assert not messenger_buttons(envelope)
        data = envelope["payload"]["data"]
        assert data["message_update"]["external_message_id"] == mid
        guard = data["relay_guard"]
        assert authorize(guard["intent_id"], guard["token"])["message_update_digest"]

    meta = ticket["metadata"]
    applied = DevelopmentTicketService().handle_publication_permission_response(
        ticket_id=ticket["ticket_id"], object_type="scenario", object_id="infra_ops", response_action_id="approve",
        task_id=meta["task_id"], package_digest=meta["package_digest"], pending_action_id=action["id"],
        responder={"actor": owner_ref(ctx)}, resume=False,
    )
    assert applied["ok"] and applied["decision"]["approved"]
    # The result is durable while both acknowledgement edits still await provider proof.
    assert reconcile_message_updates(service) == 0

    clock[0] = time.time()
    assert conversation_delivery.dispatch_once(transport="max", now=clock[0])
    assert conversation_delivery.dispatch_once(transport="telegram", now=clock[0])
    assert len(accepted) == 1
    with service.store.connect() as con:
        max_edit = json.loads(con.execute("SELECT request_json FROM max_outbound_attempts WHERE operation_key!=?",
                                          (max_send["operation_key"],)).fetchone()[0])
        assert max_edit["options"] == {"edit_message_id": "mid.original"}
        state = con.execute("SELECT status,last_error FROM conversation_output_intents WHERE intent_id=?",
                            (edits[original_tg["intent_id"]],)).fetchone()
        assert tuple(state) == ("retry_wait", "telegram_message_updates_unavailable")
        con.execute("UPDATE conversation_output_intents SET next_attempt_at=? WHERE intent_id=?",
                    (clock[0], edits[original_tg["intent_id"]]))
        con.commit()
    Root.supports_updates = True
    assert conversation_delivery.dispatch_once(transport="telegram", now=clock[0])
    assert len(accepted) == 2
    assert accepted[-1]["options"] == {"edit_message_id": 412}
    assert accepted[-1]["messages"] == [{"type": "text", "text": expected}]

    tg_edit_id = edits[original_tg["intent_id"]]
    with service.store.connect() as con:
        con.execute("UPDATE conversation_output_intents SET status='reconciling',next_attempt_at=0 WHERE intent_id=?",
                    (tg_edit_id,))
        con.commit()
    monkeypatch.setattr(conversation_delivery, "query_receipt", lambda _: {"ok": True, "found": False, "receipt": None})
    assert conversation_delivery.reconcile_once()
    with service.store.connect(read_only=True) as con:
        retry = con.execute("SELECT status,next_attempt_at FROM conversation_output_intents WHERE intent_id=?",
                            (tg_edit_id,)).fetchone()
    assert retry["status"] == "retry_wait"
    assert conversation_delivery.dispatch_once(transport="telegram", now=retry["next_attempt_at"])
    assert accepted[-1] == accepted[-2]  # The same operation can recover a lost Root acknowledgement.

    root = Root()
    assert max_delivery.dispatch_once(root)
    assert accepted[-1] == max_edit
    for expected_status in ("accepted", "pending"):
        with service.store.connect() as con:
            row = con.execute("SELECT status FROM max_outbound_attempts WHERE attempt_id=?",
                              (max_edit["delivery_attempt_id"],)).fetchone()
            assert row["status"] == expected_status
            con.execute("UPDATE max_outbound_attempts SET next_attempt_at=0 WHERE attempt_id=?",
                        (max_edit["delivery_attempt_id"],))
            con.commit()
        assert max_delivery.dispatch_once(root)
    assert accepted[-1] == accepted[-2] == max_edit
    edit_receipt = {
        "schema": "adaos.max.delivery_receipt.v1", "receipt_id": "edited-max",
        "delivery_attempt_id": max_edit["delivery_attempt_id"], "operation_key": max_edit["operation_key"],
        "transport": "max", "delivered": True, "external_message_ids": ["mid.original"], "error": None,
        "completed_at": durable_delivery._now(),
    }
    with pytest.raises(ValueError, match="does not match the delivered copy"):
        max_delivery.complete({**edit_receipt, "external_message_ids": ["mid.other"]})
    max_delivery.complete(edit_receipt)
    assert reconcile_message_updates(service) == 1
    with service.store.connect(read_only=True) as con:
        tg_attempt_id = con.execute("SELECT transport_attempt_id FROM conversation_output_intents WHERE intent_id=?",
                                    (tg_edit_id,)).fetchone()[0]
    tg_receipt = {
        "schema": "adaos.telegram.delivery_receipt.v1", "receipt_id": "edited-tg",
        "delivery_attempt_id": tg_attempt_id, "operation_key": telegram_delivery.get_attempt(tg_attempt_id)["operation_key"],
        "transport": "telegram", "delivered": True, "external_message_ids": ["412"], "duplicate_suppressed": 0,
        "error": None, "completed_at": durable_delivery._now(),
    }
    with pytest.raises(ValueError, match="does not match the delivered copy"):
        conversation_delivery.apply_receipt({**tg_receipt, "external_message_ids": ["413"]})
    assert reconcile_message_updates(service) == 0
    conversation_delivery.apply_receipt(tg_receipt)
    assert reconcile_message_updates(service) == 1
    with service.store.connect(read_only=True) as con:
        final_edits = dict(con.execute("SELECT original_intent_id,update_intent_id FROM notification_message_copy_edits"))
    assert set(final_edits) == set(edits)
    for original, mid in ((original_max, "mid.original"), (original_tg, "412")):
        output = durable_delivery.get_envelope(final_edits[original["intent_id"]])
        assert output["payload"]["text"] == f"{heading}\nРазрешение для Trial выдано."
        update = output["payload"]["data"]["message_update"]
        assert update["external_message_id"] == mid and update["previous_intent_id"] == edits[original["intent_id"]]
        assert not messenger_buttons(output)
    assert reconcile_message_updates(service) == 0
