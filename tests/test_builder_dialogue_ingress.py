import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from adaos.domain.personalization_access import SubjectRef
from adaos.sdk.builder.conversation import current_turn
from adaos.services import conversation_links as links, conversation_store as store, dialog_runtime
from adaos.services.builder import dialogue_ingress
from adaos.services.builder.prototype_launch_observation import observe_preflight_rejections
from adaos.services.policy.caller import current_caller, verified_caller
from adaos.services.policy.invocation import dialog_source_message_id, verified_invocation
from test_notification_delivery import configure
from test_notification_runtime import notification_runtime


def test_legacy_prototype_preflight_observes_only_the_exact_failed_launch(tmp_path):
    runtime_log = tmp_path / "runtime.log"
    response_id = "response." + "1" * 32
    handler = str(tmp_path / "handlers" / "main.py")
    from adaos.sdk.builder import prototype

    frames = [{"function": name, "filename": handler} for name in (
        "prototype_chatgpt_edit", "_submit_llm_webui_transform_job", "_builder_llm_webui_transform_request",
        "_current_semantic_context",
    )] + [{"function": "verify_semantic_source", "filename": str(Path(prototype.__file__).resolve())}]
    entry = {"logger": "adaos.builder.conversation", "time": "2026-12-24T08:30:35.900000+00:00",
             "msg": f"Builder decision needs reconciliation response_id={response_id} error_type=BuilderWorkflowError",
             "exception": {"type": "BuilderWorkflowError", "frames": frames}}
    unknown = {"status": "outcome_unknown", "operation": "builder.prototype.edit", "response_id": response_id,
               "dispatch_updated_at": "2026-12-24T08:30:35+00:00", "reason_code": "inspect_builder_owner_receipt"}
    runtime_log.write_text(json.dumps(entry), encoding="utf-8")
    assert observe_preflight_rejections([unknown], runtime_log, tmp_path) == {response_id}
    assert observe_preflight_rejections([{**unknown, "attempt_id": "ai-present"}], runtime_log, tmp_path) == set()
    assert observe_preflight_rejections([{**unknown, "dispatch_updated_at": "2026-12-24T08:45:35+00:00"}],
                                        runtime_log, tmp_path) == set()
    entry["exception"]["frames"][2]["function"] = "_parse_llm_webui_transform_output"
    runtime_log.write_text(json.dumps(entry), encoding="utf-8")
    assert observe_preflight_rejections([unknown], runtime_log, tmp_path) == set()


def test_current_turn_binds_persisted_message_and_primary_project(monkeypatch):
    from adaos.sdk.io.context import io_meta
    from adaos.services import personalization_runtime

    def profile(uid, *, actor):
        assert uid == actor.id == "alice"
        return SimpleNamespace(language="ru", locale="en-US")

    monkeypatch.setattr(personalization_runtime, "current_user_profile_service",
                        lambda: SimpleNamespace(get_profile=profile))
    ws = "turn-" + uuid4().hex
    address = {"conversation_id": "chat." + ws, "webspace_id": ws, "owner": links.BUILDER_OWNER}
    store.upsert_conversation(**address)
    thread = "prompt-project:scenario:edited"
    skill = SimpleNamespace(name="builder_skill")
    monkeypatch.setattr(dialogue_ingress, "get_ctx", lambda: SimpleNamespace(skill_ctx=SimpleNamespace(get=lambda: skill)))
    granted = []
    monkeypatch.setattr(dialogue_ingress.access, "require", granted.append)
    app = SimpleNamespace(application_id="app-edited", legacy_project_id="edition", display={"title": "Edited"})
    monkeypatch.setattr(dialogue_ingress.development_tickets, "_publisher_plans",
                        lambda capability: SimpleNamespace(publisher_applications=lambda: [app]))
    monkeypatch.setattr(dialogue_ingress.compositions, "project_for_component",
                        lambda component: {"id": "edition", "primary_ref": "scenario:edited"})

    def message(identity, topic, text, role="user"):
        store.append_message(**address, thread_id=topic, channel_id="builder", text=text, role=role,
                             payload={"id": identity, "application_id": "another-app"})

    def active(event):
        return verified_invocation(request_id=event, idempotency_key=event, webspace_id=ws, conversation_actor_id="user:alice")

    with verified_caller(SubjectRef("user", "alice")), active("one"):
        source = dialog_source_message_id(ws)
        assert current_turn()["reason"] == "source_message_unavailable"
        message("before-" + ws, thread, "earlier")
        message("other-" + ws, "different", "other project")
        message(source, thread, "Which project is open?")
        message("later-" + ws, thread, "later")
        turn = current_turn()
        assert turn["locale"] == "ru"
        with io_meta({"language_code": "en-GB"}):
            assert current_turn()["locale"] == "en"
        assert (turn["actor_ref"], turn["scope"], turn["application_id"], turn["thread_id"]) == (
            "user:alice", "application", "app-edited", thread)
        assert turn["text"] == "Which project is open?"
        assert turn["conversation_context"]["messages"] == [
            {"id": "before-" + ws, "role": "user", "text": "earlier"}, {"id": source, "role": "user"}]
        assert set(granted) == {"workspace.read", "applications.develop"}
        skill.name = "other_skill"
        assert current_turn()["status"] == "unavailable"
        skill.name = "builder_skill"
        with verified_caller(SubjectRef("user", "other")):
            assert current_turn()["reason"] == "verified_user_required"
    with verified_caller(SubjectRef("user", "alice")), active("one"):
        assert current_turn() == turn
    with verified_caller(SubjectRef("user", "alice")), active("two"):
        message(dialog_source_message_id(ws), links.builder_intake_thread(ws, "user:alice"), "Create a project")
        assert current_turn()["scope"] == "projectless"
        assert current_turn()["application_id"] is None
        assert current_turn()["projects"] == [{"project_ref": "project:edition", "name": "Edited"}]
        frame = current_turn()["frame"]
        create, select = frame["actions"]
        assert create["command"] == "builder.project.create" and create["target_ref"] == "webspace:" + ws
        assert select["command"] == "builder.project.select" and select["target_ref"] == "project:edition"
        assert frame["generation"] == select["expected_generation"] == current_turn()["frame"]["generation"]
        assert dialogue_ingress.intake_frame(ws, "another-topic", [], "ru")["generation"] != frame["generation"]
    with verified_caller(SubjectRef("user", "alice")), active("three"):
        message(dialog_source_message_id(ws), "prompt-project:skill:dependency", "where am I?")
        assert current_turn()["reason"] == "project_topic_unresolved"
    with verified_caller(SubjectRef("user", "alice")), active("catalog-busy"):
        metadata = {"verified_user_ref": "user:alice"}
        pending = dialogue_ingress.retain_unresolved_route(ws, thread, metadata)
        source = dialog_source_message_id(ws)
        assert pending == links.builder_intake_thread(ws, "user:alice")
        store.append_message(**address, thread_id=pending, channel_id="builder", text="Keep this request", role="user",
                             payload={"id": source}, meta=metadata)
        assert store.owned_user_turn(source, webspace_id=ws, channel_id="builder", owner=links.BUILDER_OWNER)["route_resolution"] == "registry_busy"
        assert current_turn()["reason"] == "project_catalog_busy"
        assert dialogue_ingress.verified_followup(ws, "Keep this request", "voice_chat", {
            **metadata, "source_message_id": source, "thread_id": pending}) is None
    assert current_turn()["status"] == "unavailable"


def test_web_deep_link_selected_project_wins_over_its_stale_topic(monkeypatch):
    ws, cid = "target-" + uuid4().hex, "chat-" + uuid4().hex
    actor = SubjectRef("user", "alice")
    old = "prompt-project:scenario:builder"
    target = "prompt-project:scenario:recipes"
    def resolve(project, user):
        assert user == actor.ref()
        if project != "project:home_recipes":
            raise ValueError("not a visible project")
        return target
    monkeypatch.setattr(dialogue_ingress, "_confirmed_project_topic", resolve)
    metadata = {"builder_selected_target": {"object_type": "project", "object_id": "home_recipes"}}
    denied = {"builder_selected_target": {"object_type": "project", "object_id": "foreign"}}
    with verified_caller(actor), verified_invocation(request_id="deep-link", idempotency_key="deep-link",
        webspace_id=ws, conversation_actor_id=actor.ref()):
        assert dialogue_ingress.route_thread(ws, cid, old, metadata) == target
        intake = dialogue_ingress.route_thread(ws, cid, old, denied)
        assert intake == links.builder_intake_thread(ws, actor.ref())
        assert denied["builder_route_resolution"] == "selected_project_unavailable"
        assert not dialogue_ingress.verified_followup(ws, "Do work", "voice_chat", {
            **denied, "source_message_id": dialog_source_message_id(ws), "thread_id": intake, "conversation_id": cid})
        address = {"conversation_id": cid, "webspace_id": ws, "owner": links.BUILDER_OWNER}
        store.upsert_conversation(**address)
        store.append_message(**address, thread_id=target, channel_id="builder", role="user", text="Approved ingress",
                             payload={"id": dialog_source_message_id(ws)})
        # Replay keeps the admitted address even if the visible selection changed.
        assert dialogue_ingress.route_thread(ws, cid, old, {"builder_selected_target": {
            "object_type": "project", "object_id": "foreign"}}) == target
        action = dialogue_ingress.verified_followup(ws, "Approved ingress", "voice_chat",
            {"source_message_id": dialog_source_message_id(ws), "thread_id": target, "conversation_id": cid})
        assert action["skill"] == "builder_skill" and action["tool"] == "chat"
        assert action["payload"]["_meta"]["thread_id"] == target
        assert action["payload"]["_meta"]["route_id"] == "voice_chat"
        assert not dialogue_ingress.verified_followup(ws, "other", "voice_chat",
            {"source_message_id": "wrong", "thread_id": target})


@pytest.mark.parametrize("transport,sender,chat", [("telegram", "101", "101"), ("max", "alice", "202")])
def test_personal_messenger_resolves_exact_paired_sender_only_for_builder(notification_runtime, monkeypatch, transport, sender, chat):
    from adaos.sdk.builder import conversation
    from adaos.sdk.io.context import io_meta

    service, binding, _, _ = notification_runtime
    binding, endpoints, items = configure(service, binding, transports=(transport,))
    metadata = {"hub_id": "A", "bot_id": "test", "user_id": sender, "chat_id": chat,
                "io_type": transport, "webspace_id": "desktop", "binding_id": "binding:" + transport}
    focus = dialog_runtime.transport_focus_scope("desktop", metadata)
    assert endpoints.personal_dialog_principal(transport, {**metadata, "user_id": "another"}) is None
    assert endpoints.personal_dialog_principal(transport, metadata) == binding.principal_ref
    with verified_invocation(request_id="turn", idempotency_key="turn", webspace_id="desktop",
                             conversation_actor_id=f"transport:{transport}:{sender}", conversation_focus_ref=focus):
        skill = SimpleNamespace(name="builder_skill")
        monkeypatch.setattr(dialogue_ingress, "get_ctx", lambda: SimpleNamespace(skill_ctx=SimpleNamespace(get=lambda: skill)))
        monkeypatch.setattr(dialogue_ingress.access, "require", lambda cap: True)
        monkeypatch.setattr(dialogue_ingress.development_tickets, "_publisher_plans",
                            lambda cap: SimpleNamespace(publisher_applications=lambda: []))
        address = {"conversation_id": "chat." + focus, "webspace_id": "desktop", "owner": links.BUILDER_OWNER}
        store.upsert_conversation(**address)
        source = dialog_source_message_id("desktop")
        thread = links.builder_intake_thread("desktop", focus)
        store.append_message(**address, thread_id=thread, channel_id="builder", text="Hello", role="user", payload={"id": source})
        observed = []
        monkeypatch.setattr(conversation, "_dialog_model", lambda project: ("configured", {}, "user"))
        def inference(*args, **kwargs):
            observed.append(current_caller().ref())
            return '{"reply":"Hello","proposals":[]}', {}
        monkeypatch.setattr(conversation, "_root_dialogue", inference)
        with io_meta(metadata):
            assert current_turn()["scope"] == "projectless"
            assert current_caller() is None
            assert conversation.respond("Hello", request_id=source, frame={})["message"] == "Hello"
            assert conversation.respond("Other text", request_id=source, frame={})["disposition"] == "input_required"
            assert conversation.respond_in_application("Hello", request_id=source, application_id="other")["effects"] == []
        assert observed == [binding.principal_ref]
        assert current_caller() is None
        with dialogue_ingress.bind_messenger_user("builder_skill", "chat", metadata):
            assert current_caller().ref() == binding.principal_ref
        with dialogue_ingress.bind_messenger_user("another_skill", "chat", metadata):
            assert current_caller() is None
        with dialogue_ingress.bind_messenger_user("builder_skill", "chat", {**metadata, "chat_id": "other"}):
            assert current_caller() is None
        ep = items[0]
        endpoints.set_status(binding.principal_ref, ep["endpoint_id"], expected_revision=ep["revision"], status="paused")
        with dialogue_ingress.bind_messenger_user("builder_skill", "chat", metadata):
            assert current_caller() is None
