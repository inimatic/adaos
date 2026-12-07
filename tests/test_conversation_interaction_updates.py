import json
from types import SimpleNamespace

import pytest

from adaos.services import conversation_interactions as interactions
from adaos.services import conversation_interaction_updates as updates
from adaos.services import conversation_delivery, conversation_store as store, max_delivery
from adaos.services.agent_context import get_ctx


@pytest.fixture(autouse=True)
def callback_hub(monkeypatch):
    local = SimpleNamespace(sql=get_ctx().sql, config=SimpleNamespace(subnet_id="h"))
    monkeypatch.setattr(updates, "get_ctx", lambda: local)
    monkeypatch.setattr(max_delivery, "get_ctx", lambda: local)


def click(transport="telegram", *, verified=True, navigation=False, **changes):
    interaction = interactions.create_interaction(conversation_id="conversation.edit", owner="skill:test",
        prompt="Проверить новую сборку?", input_spec={"kind": "choice", "choices": [{"label": "Проверить", "value": "ok"}]},
        actions=[{"action_id": "start", "label": "Проверить", "command": "build.verify", "value": "ok",
                  "risk": "read" if navigation else "local_reversible"}])
    profile = interactions.standard_capability_profile(transport, locale="ru")
    presentation = interactions.negotiate_presentation(interaction, profile)
    mid = "123" if transport == "telegram" else "mid.123"
    meta = {"io_type": transport, "hub_id": "h", "chat_id": "42", "user_id": "4", "bot_id": "bot",
            "binding_id": "binding", f"{transport}_source_message_id": mid,
            "telegram_callback_query_id" if transport == "telegram" else "max_callback_id": "opaque-callback",
            "source_message_ref": {"transport": transport, "bot_id": "bot", "chat_id": "42", "message_id": mid}, **changes}
    args = {"actor_id": f"transport:{transport}:4", "idempotency_key": "callback-1", "metadata": meta,
            "transport_verified": verified}
    return interactions.submit_action_token(presentation["actions"][0]["token"], **args)


def table(sql):
    with get_ctx().sql.connect() as con:
        return con.execute(sql).fetchall()


def delivery(transport, events, *, wrong_then_correct=False):
    if transport == "max":
        rows = table("SELECT request_json FROM max_outbound_attempts ORDER BY rowid")
        command = json.loads(rows[-1][0])
        receipt = {"schema": "adaos.max.delivery_receipt.v1", "receipt_id": "receipt." + command["delivery_attempt_id"],
            "completed_at": "2026-12-07T10:00:00Z", "transport": "max", "delivered": True,
            "delivery_attempt_id": command["delivery_attempt_id"], "operation_key": command["operation_key"],
            "external_message_ids": ["mid.123"], "error": None}
        accept = max_delivery.complete
    else:
        command = events[-1].payload
        protocol = command["_protocol"]
        receipt = {"schema": "adaos.telegram.delivery_receipt.v1", "receipt_id": "receipt." + protocol["delivery_attempt_id"],
                   "completed_at": "2026-12-07T10:00:00Z", "transport": "telegram",
                   "delivered": True, "delivery_attempt_id": protocol["delivery_attempt_id"],
                   "operation_key": protocol["operation_key"], "external_message_ids": ["123"]}
        accept = conversation_delivery.apply_receipt
    if wrong_then_correct:
        with pytest.raises(ValueError, match="original provider message"):
            accept({**receipt, "external_message_ids": ["999"]})
    accept(receipt)
    assert set(command["options"]) == {"edit_message_id"}
    assert not command["messages"][0].get("keyboard")
    return command["messages"][0]["text"]


@pytest.mark.parametrize("transport", ["telegram", "max"])
def test_original_button_advances_only_after_committed_outcome_and_provider_ack(transport):
    result = click(transport)
    events = []
    bus = SimpleNamespace(publish=events.append)
    assert updates.reconcile_once(bus, now=1)
    response_id = result["response"]["response_id"]
    claimed = store.claim_interaction_dispatch(response_id, lease_owner="worker")
    store.complete_interaction_dispatch(claimed["dispatch_id"], lease_owner="worker", status="succeeded")
    # Completion arrived while the progress edit was on the wire. Recovery
    # reuses its key, until the provider confirms the original message id.
    assert updates.reconcile_once(bus, now=2)
    assert "Принято в работу" in delivery(transport, events, wrong_then_correct=True)
    # A provider receipt wakes the accepted stage immediately, then the
    # already committed terminal outcome is sent on the next bounded tick.
    assert updates.reconcile_once(bus, now=3)
    assert updates.reconcile_once(bus, now=3)
    assert "Выполнено" in delivery(transport, events)
    assert updates.reconcile_once(bus, now=4)
    assert not updates.reconcile_once(bus, now=80)
    assert not table("SELECT response_id FROM conversation_interaction_message_edits")
    assert store.get_interaction_dispatch(response_id=response_id)["attempt_count"] == 1


@pytest.mark.parametrize("status", ["failed", "rejected", "cancelled", "input_required", "outcome_unknown"])
def test_terminal_before_first_transport_tick_uses_actual_result(status):
    response = click()
    claim = store.claim_interaction_dispatch(response["response"]["response_id"], lease_owner="worker")
    store.complete_interaction_dispatch(claim["dispatch_id"], lease_owner="worker", status=status)
    events = []
    assert updates.reconcile_once(SimpleNamespace(publish=events.append), now=1)
    assert "Принято в работу" in delivery("telegram", events)
    assert updates.reconcile_once(SimpleNamespace(publish=events.append), now=2)
    assert updates.reconcile_once(SimpleNamespace(publish=events.append), now=2)
    assert updates._TEXT[status][0] in events[-1].payload["messages"][0]["text"]
    assert events[-1].payload["_protocol"]["presentation_state"] == status


@pytest.mark.parametrize("metadata", [
    {"verified": False}, {"verified": None}, {"legacy_text_action": True}, {"telegram_callback_query_id": ""},
    {"hub_id": "other"}, {"transport": "max", "binding_id": ""},
    {"source_message_ref": {"transport": "telegram", "bot_id": "other", "chat_id": "42", "message_id": "123"}},
])
def test_unproven_callback_never_edits(metadata):
    click(**metadata)
    assert not table("SELECT response_id FROM conversation_interaction_message_edits")


def test_immediate_choice_has_one_selection_edit():
    response = click(navigation=True)
    claim = store.claim_interaction_dispatch(response["response"]["response_id"], lease_owner="worker")
    store.complete_interaction_dispatch(claim["dispatch_id"], lease_owner="worker", status="succeeded")
    events = []
    bus = SimpleNamespace(publish=events.append)
    assert updates.reconcile_once(bus, now=1)
    assert "Выбрано" in delivery("telegram", events)
    assert updates.reconcile_once(bus, now=12)
    assert not updates.reconcile_once(bus, now=30)


@pytest.mark.parametrize("now", [150, 250])
def test_source_retention_expires_the_unsent_copy_after_the_operation(now):
    result = click()
    ref = result["interaction"]["interaction_id"]
    store.configure_interaction_retention(ref, content_retention_until=100, audit_retention_until=200)
    assert store.apply_interaction_retention(now_epoch=now)["preserved_active"] == 1
    assert table("SELECT response_id FROM conversation_interaction_message_edits")
    claim = store.claim_interaction_dispatch(result["response"]["response_id"], lease_owner="worker")
    store.complete_interaction_dispatch(claim["dispatch_id"], lease_owner="worker", status="succeeded")
    store.apply_interaction_retention(now_epoch=now)
    assert not table("SELECT response_id FROM conversation_interaction_message_edits")


def test_restarted_projector_reuses_in_flight_provider_operation():
    selection = click()
    events = []
    def interrupted(event):
        events.append(event)
        raise ConnectionError("relay disconnected")

    with pytest.raises(ConnectionError):
        updates.reconcile_once(SimpleNamespace(publish=interrupted), now=1)
    claim = store.claim_interaction_dispatch(selection["response"]["response_id"], lease_owner="worker")
    store.complete_interaction_dispatch(claim["dispatch_id"], lease_owner="worker", status="failed")
    bus = SimpleNamespace(publish=events.append)
    assert not updates.reconcile_once(bus, now=15)
    assert updates.reconcile_once(bus, now=32)
    assert [ev.payload["options"] for ev in events] == [{"edit_message_id": 123}] * 2
    assert events[0].payload["_protocol"]["operation_key"] == events[1].payload["_protocol"]["operation_key"]
    assert "Принято в работу" in delivery("telegram", events)
    assert updates.reconcile_once(bus, now=33)
    assert updates.reconcile_once(bus, now=33)
    assert "Не удалось выполнить" in delivery("telegram", events)
    assert updates.reconcile_once(bus, now=34)
    assert not updates.reconcile_once(bus, now=90)
