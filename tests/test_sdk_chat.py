from __future__ import annotations

from adaos.domain import Event
from adaos.sdk import chat
from adaos.services import conversation_interactions, conversation_response, conversation_store
from adaos.services.conversational_runtime import (
    build_conversation_output,
    response_envelope_from_conversation_output,
)
from adaos.services.eventbus import LocalEventBus


def test_chat_send_materializes_visible_message_and_ledger() -> None:
    bus = LocalEventBus()
    seen: list[Event] = []
    bus.subscribe("io.out.chat.append", lambda ev: seen.append(ev))

    result = chat.send(
        "visible reply",
        conversation_id="conv.chat",
        webspace_id="desktop",
        channel_id="general",
        owner="core:general_assistant",
        actor_id="agent:core:general",
        actor_label="Ada",
        bus=bus,
    )

    assert result["materialized"] is True
    assert seen and seen[0].payload["text"] == "visible reply"
    assert seen[0].payload["_meta"]["route_id"] == "dialog"
    history = chat.history("conv.chat", limit=5)
    assert history["messages"][0]["text"] == "visible reply"
    assert history["messages"][0]["active_agent_id"] == "agent:core:general"


def test_chat_response_does_not_reuse_transport_ingress_idempotency_key() -> None:
    conversation_id = "conv.chat.transport-idempotency"
    ingress_key = "transport:telegram:main-bot:42:100"
    conversation_store.upsert_conversation(
        conversation_id=conversation_id,
        webspace_id="desktop",
        owner="skill:builder_skill",
    )
    conversation_store.append_message(
        conversation_id=conversation_id,
        thread_id="prompt-project:scenario:builder",
        webspace_id="desktop",
        channel_id="builder",
        owner="skill:builder_skill",
        role="user",
        text="Строитель, что выбрано?",
        payload={"id": "m.transport.input"},
        meta={"idempotency_key": ingress_key},
        request_id="telegram:main-bot:42:100",
        turn_trace_id="trace.transport.100",
        idempotency_key=ingress_key,
    )

    result = chat.send(
        "Конструктор: сейчас выбран Builder (builder).",
        conversation_id=conversation_id,
        thread_id="prompt-project:scenario:builder",
        webspace_id="desktop",
        channel_id="builder",
        owner="skill:builder_skill",
        route_id="telegram",
        request_id="telegram:main-bot:42:100",
        turn_trace_id="trace.transport.100",
        meta={"idempotency_key": ingress_key, "io_type": "telegram"},
        bus=None,
    )

    stored = result["stored_message"]
    history = chat.history(conversation_id, thread_id="prompt-project:scenario:builder", limit=5)
    assert stored["from"] == "hub"
    assert [item["from"] for item in history["messages"]] == ["user", "hub"]
    assert stored["_meta"]["idempotency_key"] == ingress_key
    assert stored["_meta"]["response_idempotency_key"].startswith("response:")


def test_chat_start_thread_and_history_filter_messages() -> None:
    conversation_store.ensure_schema()
    conversation_store.upsert_conversation(
        conversation_id="conv.threaded",
        webspace_id="desktop",
        owner="skill:test",
    )
    thread = chat.start_thread("conv.threaded", thread_id="thread.one", title="One")
    assert thread is not None
    assert thread["thread_id"] == "thread.one"

    chat.send(
        "thread message",
        conversation_id="conv.threaded",
        thread_id="thread.one",
        webspace_id="desktop",
        channel_id="builder",
        owner="skill:test",
        bus=None,
    )
    chat.send(
        "main message",
        conversation_id="conv.threaded",
        webspace_id="desktop",
        channel_id="builder",
        owner="skill:test",
        bus=None,
    )

    thread_history = chat.history("conv.threaded", thread_id="thread.one")
    full_history = chat.history("conv.threaded")
    assert [item["text"] for item in thread_history["messages"]] == ["thread message"]
    assert [item["text"] for item in full_history["messages"]] == ["thread message", "main message"]


def test_response_envelope_materializes_chat_and_speech() -> None:
    bus = LocalEventBus()
    chat_events: list[Event] = []
    say_events: list[Event] = []
    bus.subscribe("io.out.chat.append", lambda ev: chat_events.append(ev))
    bus.subscribe("io.out.say", lambda ev: say_events.append(ev))

    result = conversation_response.materialize_tool_result(
        {
            "ok": True,
            "response_envelope": {
                "conversation_id": "conv.envelope",
                "content": [{"type": "text", "text": "Envelope reply"}],
                "render_targets": ["text_tail", "speech_text"],
                "speech_text": "Speak this",
            },
        },
        webspace_id="desktop",
        conversation_id="conv.envelope",
        channel_id="conversational",
        owner="skill:test",
        bus=bus,
        route_id="voice_chat",
        actor_id="agent:test:arseni",
        actor_label="Арсений",
        raw_meta={"request_id": "req.1"},
        payload_meta={
            "turn_trace_id": "trace.1",
            "active_agent_gender": "male",
            "active_agent_voice": "ru-male",
            "active_agent_icon": "male-outline",
            "active_agent_avatar_ref": "resource:assistant.arseni.avatar",
            "voice_profile": {"gender": "male", "voice": "ru-male", "lang": "ru-RU"},
        },
    )

    assert result["materialized"] is True
    assert chat_events[0].payload["text"] == "Envelope reply"
    assert chat_events[0].payload["_meta"]["turn_trace_id"] == "trace.1"
    assert chat_events[0].payload["active_agent_id"] == "agent:test:arseni"
    assert chat_events[0].payload["active_agent_avatar_ref"] == "resource:assistant.arseni.avatar"
    assert chat_events[0].payload["voice_gender"] == "male"
    assert chat_events[0].payload["voice"] == "ru-male"
    assert say_events[0].payload["text"] == "Speak this"
    assert say_events[0].payload["active_agent_id"] == "agent:test:arseni"
    assert say_events[0].payload["active_agent_gender"] == "male"
    assert say_events[0].payload["active_agent_avatar_ref"] == "resource:assistant.arseni.avatar"
    assert say_events[0].payload["voice_gender"] == "male"
    assert say_events[0].payload["voice"] == "ru-male"
    assert say_events[0].payload["voice_profile"]["gender"] == "male"
    projection = conversation_store.list_projection("conv.envelope")
    assert projection["messages"][0]["text"] == "Envelope reply"
    assert projection["messages"][0]["voice_gender"] == "male"
    assert projection["messages"][0]["active_agent_avatar_ref"] == "resource:assistant.arseni.avatar"


def test_response_materialization_can_leave_chat_projection_to_its_owner() -> None:
    bus = LocalEventBus()
    chat_events: list[Event] = []
    say_events: list[Event] = []
    bus.subscribe("io.out.chat.append", lambda ev: chat_events.append(ev))
    bus.subscribe("io.out.say", lambda ev: say_events.append(ev))

    result = conversation_response.materialize_response(
        {
            "content": [{"type": "text", "text": "Owned projection"}],
            "render_targets": ["text_tail", "speech_text"],
        },
        webspace_id="desktop",
        conversation_id="conv.owned.projection",
        channel_id="builder",
        owner="skill:builder",
        bus=bus,
        route_id="voice_chat",
        publish_chat_event=False,
    )

    assert result["stored_message"]["text"] == "Owned projection"
    assert result["published_chat"][0]["text"] == "Owned projection"
    assert chat_events == []
    assert say_events[0].payload["text"] == "Owned projection"
    assert conversation_store.list_projection("conv.owned.projection")["messages"][0]["text"] == "Owned projection"


def test_tool_message_actions_reach_the_live_chat_and_retained_thread() -> None:
    bus = LocalEventBus()
    seen: list[Event] = []
    bus.subscribe("io.out.chat.append", seen.append)
    action = {
        "id": "open-preview",
        "label": "Open Preview",
        "action": {"type": "openUrl", "params": {"url": "/?webspace_id=desktop-dev", "target": "_blank"}},
    }
    scope = dict(webspace_id="desktop", conversation_id="conv.preview.link", channel_id="builder",
                 thread_id="project.notes", owner="skill:test", request_id="preview.request", bus=bus)
    result = {"message": "Preview is ready", "message_actions": [action]}
    first = conversation_response.materialize_tool_result(result, **scope)
    replay = conversation_response.materialize_tool_result(result, **scope)

    assert first["stored_message"]["id"] == replay["stored_message"]["id"]
    assert seen[0].payload["actions"] == [action]
    messages = chat.history("conv.preview.link", thread_id="project.notes")["messages"]
    assert len(messages) == 1
    assert messages[0]["actions"] == [action]
    assert "actions" not in conversation_response.materialize_tool_result(
        {"message": "Available commands", "actions": ["repair"]},
        **{**scope, "request_id": "separate.request"},
    )["published_chat"][0]


def test_tool_result_receipt_only_message_is_not_materialized() -> None:
    bus = LocalEventBus()
    seen: list[Event] = []
    bus.subscribe("io.out.chat.append", lambda ev: seen.append(ev))

    result = conversation_response.materialize_tool_result(
        {
            "ok": True,
            "message": "Builder: restored UI revision 022.",
            "chat_emit": {
                "mode": "receipt_only",
                "persisted": False,
                "reason": "revision_current_success_not_persistent",
            },
        },
        webspace_id="desktop-dev",
        conversation_id="conv.receipt.only",
        channel_id="builder",
        owner="skill:builder",
        bus=bus,
        route_id="voice_chat",
    )

    assert result["materialized"] is False
    assert result["reason"] == "tool_result_message_receipt_only"
    assert seen == []
    conversation_store.ensure_schema()
    assert conversation_store.list_projection("conv.receipt.only")["messages"] == []


def test_present_negotiates_an_existing_interaction_without_creating_a_duplicate() -> None:
    bus = LocalEventBus()
    seen: list[Event] = []
    bus.subscribe("io.out.chat.append", lambda event: seen.append(event))
    interaction = conversation_interactions.create_interaction(
        interaction_id="interaction.sdk.present",
        conversation_id="conversation.sdk.present",
        owner="skill:test",
        prompt="Choose",
        input_spec={"kind": "choice", "required_fields": [], "choices": [{"value": "inspect", "label": "Inspect"}], "sensitive": False},
        actions=[
            {
                "action_id": "inspect",
                "label": "Inspect",
                "command": "builder.process.inspect",
                "value": "inspect",
                "risk": "read",
                "confirmation_required": False,
            }
        ],
    )

    result = chat.present(
        interaction,
        conversation_id="conversation.sdk.present",
        owner="skill:test",
        webspace_id="desktop",
        channel_id="builder",
        bus=bus,
    )

    assert result["presentation"]["mode"] == "buttons"
    assert seen[0].payload["actions"][0]["token"].startswith("ia:0:")
    assert conversation_store.get_interaction("interaction.sdk.present")["status"] == "awaiting_input"


def test_response_planner_infers_structured_targets() -> None:
    envelope = conversation_response.normalize_response_envelope(
        {
            "content": [
                {"type": "text", "text": "Review the draft"},
                {"type": "card", "data": {"title": "Draft"}},
                {"type": "pending_action", "data": {"id": "pa.1"}},
            ],
            "speech_text": "Review the draft",
            "pending_action": {"id": "pa.1"},
        },
        conversation_id="conv.plan",
        meta={"response_policy": "structure_inferred"},
    )

    assert envelope["render_targets"] == ("text_tail", "speech_text", "card", "pending_action")
    assert envelope["response_plan"]["schema"] == "adaos.conversation.response_plan.v1"
    assert "structured_card_content" in envelope["response_plan"]["reason"]
    assert "pending_action_content" in envelope["response_plan"]["reason"]


def test_response_planner_adds_speech_for_voice_policy() -> None:
    bus = LocalEventBus()
    chat_events: list[Event] = []
    say_events: list[Event] = []
    bus.subscribe("io.out.chat.append", lambda ev: chat_events.append(ev))
    bus.subscribe("io.out.say", lambda ev: say_events.append(ev))

    result = conversation_response.materialize_response(
        {"content": [{"type": "text", "text": "Need one detail"}]},
        webspace_id="desktop",
        conversation_id="conv.voice.plan",
        channel_id="conversational",
        owner="skill:test",
        bus=bus,
        route_id="voice_chat",
        meta={"response_policy": "ask"},
    )

    assert result["render_targets"] == ("text_tail", "speech_text")
    assert result["envelope"]["response_plan"]["reason"] == "text_content+voice_policy:ask"
    assert chat_events and chat_events[0].payload["text"] == "Need one detail"
    assert say_events and say_events[0].payload["text"] == "Need one detail"


def test_response_normalizer_preserves_semantic_output_identity() -> None:
    output = build_conversation_output(
        output_id="output.semantic.1",
        conversation_id="conv.semantic",
        kind="result",
        summary="The workflow completed.",
        risk_level="low",
        reason={
            "code": "workflow_completed",
            "explanation": "The terminal state was reached.",
            "retryable": False,
            "source": "workflow",
        },
        now="2026-01-01T00:00:00+00:00",
    )

    direct = conversation_response.normalize_response_envelope(
        output,
        conversation_id="conv.semantic",
    )
    durable = conversation_response.normalize_response_envelope(
        response_envelope_from_conversation_output(
            output,
            now="2026-01-01T00:00:01+00:00",
        ),
        conversation_id="conv.semantic",
    )

    assert direct["content"] == [{"type": "text", "text": "The workflow completed."}]
    assert direct["meta"]["semantic_output_id"] == "output.semantic.1"
    assert direct["meta"]["semantic_output_reason"]["code"] == "workflow_completed"
    assert durable["meta"]["semantic_output_id"] == "output.semantic.1"
    assert durable["meta"]["response_envelope_id"].startswith("response:")
