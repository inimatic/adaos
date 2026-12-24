import json
from uuid import uuid4
from types import SimpleNamespace

import pytest

from adaos.sdk import chat
from adaos.sdk.builder import conversation
from adaos.services import conversation_interactions as interactions, conversation_store
from adaos.services.builder import dialogue, dialogue_choices, dialogue_ingress
from adaos.services.builder.conversation_turn import turn_view
from adaos.services.builder.workflow import BuilderWorkflowService
from adaos.services.conversation_response import _tool_result_response
from adaos.services.agent_context import get_ctx
from adaos.services.policy.invocation import verified_invocation
from test_builder_workflow import (
    _apply_evidence, _confirmed, _prepare_candidate, _publish_candidate, workflow_project,
)


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("coverage", [False, True])
def test_retained_recovery_choice_signs_exact_task_and_uses_model_free_label(monkeypatch, stale, coverage):
    from adaos.services.builder import dialogue_observation
    recovery = {"task_id": "task.validated", "command": "retry_automation",
                "operation": "builder.implementation.iterate", "recovery_command": "reconcile_checkpoint",
                "model_policy": "forbid", "failed_stage": "forge_checkpoint",
                "write_outcome": "not_started", "confirmation_required": True}
    if coverage:
        recovery.update(command="start_trial", operation="builder.trial.prepare", failed_stage="checkpoint_coverage",
                        write_outcome="reconcile_required", missing_refs=["skill:recipes_skill"])
    turn = {"scope": "application", "project_ref": "scenario:recipes", "application_id": "recipes",
            "actor_ref": "user:owner", "source_message_id": "message:1", "conversation_id": "chat:one",
            "thread_id": "prompt-project:scenario:recipes", "webspace_id": "desktop", "locale": "ru"}
    binding = {"command": recovery["operation"], "project_ref": turn["project_ref"], "change_ref": "change:one",
               "expected_generation": 3, "target_ref": "change:one", "risk": "trial_activation" if coverage else "isolated_write",
               "model_policy": "forbid", "recovery_task_id": recovery["task_id"],
               "recovery_command": recovery["recovery_command"]}
    menu = {"metadata": {"project_ref": turn["project_ref"], "change_ref": "change:one", "frame_generation": 3},
            "actions": [{"action_id": "retry", "command": recovery["command"], "value": recovery["operation"],
                         "target_ref": {"kind": "change", "id": "one"}, "risk": binding["risk"],
                         "label": "Retry", "confirmation_required": True}]}
    monkeypatch.setattr(dialogue_choices, "_current_menu", lambda *_a, **_kw: menu)
    monkeypatch.setattr(dialogue_observation, "current_retained_recovery", lambda *_a: None if stale else recovery)
    captured = {}
    def create(**kw):
        captured.update(kw)
        return {**kw, "status": "created", "expires_at": "2999-01-01T00:00:00+00:00"}
    monkeypatch.setattr(interactions, "create_interaction", create)
    monkeypatch.setattr(chat, "prepare_presentation", lambda *_a, **_kw: {"response_envelope": {"ok": True}})
    result = dialogue_choices.present(turn, {"source_message_id": turn["source_message_id"],
        "proposals": [{"binding": binding, "input_text": None}]}, transport="web")
    if stale:
        assert result["disposition"] == "context_changed" and not captured
    else:
        assert result["response_envelope"]["ok"]
        assert captured["metadata"]["decision_context"]["retained_recovery"] == recovery
        assert "task.validated" in captured["prompt"] and "Codex" in captured["prompt"]
        assert captured["actions"][0]["label_ref"] == ("builder.action.recovery_coverage" if coverage else "builder.action.recovery_checkpoint")
        if coverage:
            assert "skill:recipes_skill" in captured["prompt"] and "Trial ещё не запущен" in captured["prompt"]


def test_native_trial_uses_router_topic_and_keeps_model_and_callback_in_trial(tmp_path, monkeypatch, request):
    from adaos.adapters.sdk.inproc_skill_context import _current_skill
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services import conversation_inference
    from adaos.services.agent_context import use_ctx
    from adaos.services.conversation_links import builder_intake_thread
    from adaos.services.policy.caller import verified_caller
    from adaos.services.policy.invocation import dialog_source_message_id
    from test_sdk_trial_authoring import _contexts

    owner, trial = _contexts(tmp_path)
    ws = "trial-" + uuid4().hex
    address = {"conversation_id": "chat:" + ws, "webspace_id": ws, "owner": "skill:builder_skill"}
    actor = SubjectRef("user", "author")
    thread = builder_intake_thread(ws, actor.ref())
    with use_ctx(owner):
        conversation_store.upsert_conversation(**address)
    skill_dir = tmp_path / "builder_skill"
    skill_dir.mkdir()
    (skill_dir / "skill.yaml").write_text("capabilities: [applications.develop, workspace.read]", encoding="utf-8")
    token = _current_skill.set(None)
    request.addfinalizer(lambda: _current_skill.reset(token))
    trial.skill_ctx.set_loaded("builder_skill", skill_dir)
    monkeypatch.setattr(dialogue_ingress.access, "require", lambda capability: True)
    monkeypatch.setattr(dialogue_ingress.development_tickets, "_publisher_plans",
                        lambda capability: SimpleNamespace(publisher_applications=lambda: []))
    with verified_caller(actor), verified_invocation(request_id="question", idempotency_key="question",
                                                     webspace_id=ws, conversation_actor_id=actor.ref()):
        source = dialog_source_message_id(ws)
        with use_ctx(owner):
            conversation_store.append_message(**address, thread_id=thread, channel_id="builder", role="user",
                                              text="Create a draft", payload={"id": source})
        with use_ctx(trial):
            # A different database, with no copy of the human message.
            assert conversation_store.owned_user_turn(source, webspace_id=ws, channel_id="builder",
                                                     owner=address["owner"]) is None
            with verified_caller(SubjectRef("user", "other")):
                assert conversation.current_turn()["reason"] == "verified_user_required"
                assert conversation_inference.observer(source) is None
            turn = conversation.current_turn()
            assert (turn["source_message_id"], turn["text"], turn["scope"]) == (source, "Create a draft", "projectless")

            def provider(*args, **kwargs):
                assert get_ctx() is trial
                assert conversation_inference.observer("foreign-source") is None
                observe = conversation_inference.observer(source, dialogue_transport="root", context_read=True)
                observe({"job_id": "original", "status": "queued", "_client": {"base_url": "http://localhost:9000"}})
                assert conversation_inference.release_observer(source, "original")
                return '{"reply":"Ready","proposals":[]}', {}

            monkeypatch.setattr(conversation, "_dialog_model", lambda project: ("configured", {}, "user"))
            monkeypatch.setattr(conversation, "_root_dialogue", provider)
            assert conversation.respond(turn["text"], frame=turn["frame"], request_id=source)["message"] == "Ready"
            proposal = _proposal(turn, turn["frame"], "builder.project.create", "Create a draft", title="Draft")
            envelope = conversation.prepare_reply(proposal)["response_envelope"]
            interaction_id = envelope["interaction"]["interaction_id"]
            assert not conversation_store.get_interaction(interaction_id)
        with use_ctx(owner):
            assert conversation_inference.reply_for(source, ws, address["conversation_id"], address["owner"], thread=thread)
            response = interactions.submit_response(interaction_id, actor_id=actor.ref(), expected_generation=0,
                action_token=envelope["actions"][0]["token"], idempotency_key="approve")["response"]
    ran = []
    def apply(choice):
        ran.append(get_ctx())
        assert get_ctx() is trial
        return {"status": "succeeded", "receipt_ref": "project:test-draft"}

    response_id = response["response_id"]
    with use_ctx(trial), _callback(turn, response_id):
        assert conversation.read_confirmed_action(response_id + "-foreign")["status"] == "unavailable"
        for _ in range(2):
            assert conversation.handle_confirmed_action(response_id, apply)["outcome"]["status"] == "succeeded"
        assert ran == [trial] and get_ctx() is trial

        from adaos.services.builder import discussion_recovery

        def recover_in_authority(choice):
            assert get_ctx() is owner
            return {"status": "succeeded", "receipt_ref": choice["change_ref"]}
        monkeypatch.setattr(discussion_recovery, "_execute_authoring", recover_in_authority)
        assert discussion_recovery.execute({"change_ref": "change:admitted"})["receipt_ref"] == "change:admitted"
        assert get_ctx() is trial

        from adaos.services.builder.work_plans import BuilderWorkPlans

        def owner_state():
            assert get_ctx() is owner
            return SimpleNamespace(lifecycle_state=lambda *_: {"change": {"change_id": "old", "status": "superseded"},
                                                                "active_phase": "prototype"})
        monkeypatch.setattr(BuilderWorkflowService, "from_context", owner_state)
        plans = BuilderWorkPlans(tmp_path / "workplans", "subnet:publisher")
        observed = plans._conversation_status({"conversation": {"target": "scenario:recipes", "change_id": "old", "dispatch": {}}})
        assert observed["status"] == "superseded"
        assert get_ctx() is trial

        from adaos.services.builder import dialogue_decisions
        from adaos.sdk.builder import workflow as workflow_sdk

        receipts = []
        def owner_call(result):
            assert get_ctx() is owner
            return result
        fake_plans = SimpleNamespace(
            publisher_application=lambda _id: owner_call(SimpleNamespace(application_id="recipes")),
            reserve_discussion_plan=lambda *a, **k: owner_call({"iteration_id": "iteration.new"}),
            record_discussion_dispatch=lambda _app, _iteration, state, **kw: owner_call(receipts.append(state)),
        )
        monkeypatch.setattr(dialogue_ingress.development_tickets, "_publisher_plans", lambda *_: fake_plans)
        monkeypatch.setattr(workflow_sdk, "invoke_interaction_response", lambda *a, **k:
                            owner_call({"decision_receipt": {"status": "succeeded", "receipt_ref": "new"}}))
        def start_in_trial(*args):
            assert get_ctx() is trial
            return {"status": "dispatched", "attempt_id": "native"}
        monkeypatch.setattr(dialogue_decisions, "_start_discussion_change", start_in_trial)
        choice = {"application_id": "recipes", "discussion_plan": {}, "operation": "builder.change.plan_and_start",
                  "response_id": response_id, "user_ref": actor.ref(), "actor_ref": actor.ref(),
                  "project_ref": "scenario:recipes", "input_text": "Approved", "webspace_id": ws}
        assert dialogue_decisions._apply_discussion_plan(choice, {})["attempt_id"] == "native"
        assert receipts == ["change_recorded", "dispatching", "dispatched"] and get_ctx() is trial


def _proposal(turn, frame, command, argument=None, target=None, *, title=None, requirements=None):
    row = next(r for r in frame["actions"] if r["command"] == command and (not target or target == r["target_ref"]))
    data = {"reply": "Готово", "proposals": [{"operation": command, "target_ref": row["target_ref"],
            "generation": frame["generation"], "review_id": None, "input_text": argument, "project_title": title,
            "requirements": requirements}]}
    tools = dialogue.DialogueTools(turn_view(frame, projects=turn.get("projects", [])),
                                   {"available": False, "messages": []})
    return {**dialogue.inspect_reply(json.dumps(data), tools, locale="ru"), "source_message_id": turn["source_message_id"]}


def _receiver(monkeypatch, turn, projects=(), text="Продолжай"):
    skill = SimpleNamespace(name="builder_skill")
    monkeypatch.setattr(get_ctx().skill_ctx, "get", lambda: skill)
    monkeypatch.setattr(dialogue_ingress.access, "require", lambda capability: True)
    apps = [SimpleNamespace(application_id=p["project_ref"], legacy_project_id=p["project_ref"][8:],
                             display={"title": p["name"]}) for p in projects]
    monkeypatch.setattr(dialogue_ingress.development_tickets, "_publisher_plans",
                        lambda capability: SimpleNamespace(publisher_applications=lambda: apps))
    address = {"conversation_id": turn["conversation_id"], "webspace_id": turn["webspace_id"], "owner": "skill:builder_skill"}
    conversation_store.upsert_conversation(**address)
    conversation_store.append_message(**address, thread_id=turn["thread_id"], channel_id="builder", role="user",
                                      text=text, payload={"id": turn["source_message_id"]})
    return skill, apps


def _callback(turn, response_id):
    return verified_invocation(request_id=response_id, idempotency_key=response_id,
                               webspace_id=turn["webspace_id"], interaction_response_id=response_id)


@pytest.mark.parametrize("transport", ["web", "telegram", "max"])
def test_chat_delivers_exact_project_choice_and_input_once(monkeypatch, transport):
    ws = "owner-" + uuid4().hex
    thread = "intake:" + ws
    actor = "user:owner" if transport == "web" else f"transport:{transport}:owner"
    projects = [{"project_ref": "project:one", "name": "First"}, {"project_ref": "project:two", "name": "Other"}]
    frame = dialogue_ingress.intake_frame(ws, thread, projects, "ru")
    turn = {"status": "ready", "scope": "projectless", "actor_ref": actor, "webspace_id": ws, "projects": projects,
            "thread_id": thread, "conversation_id": "chat:" + ws, "source_message_id": "message:" + ws,
            "locale": "ru", "frame": frame}
    if transport != "web":
        from adaos.services.notifications import endpoints
        turn.update(user_ref="user:owner", principal_route={"user_id": "owner", "chat_id": "private-room"})
        endpoint = SimpleNamespace(personal_dialog_principal=lambda channel, route: "user:owner")
        monkeypatch.setattr(endpoints, "EndpointService", lambda: endpoint)
    skill, apps = _receiver(monkeypatch, turn, projects)
    monkeypatch.setattr(conversation, "current_turn", lambda: turn)
    monkeypatch.setattr(chat, "send", lambda *a, **k: pytest.fail("The Router owns delivery"))
    result = _proposal(turn, frame, "builder.project.create", "Диспетчерский журнал", title="Порт · 07")
    incomplete = conversation.prepare_reply(_proposal(turn, frame, "builder.project.create"))
    assert incomplete["disposition"] == "input_required" and "приложение" in incomplete["message"]
    assert "response_envelope" not in incomplete
    envelope = _tool_result_response(conversation.prepare_reply(result))
    assert envelope["request_id"] == turn["source_message_id"]
    assert len(envelope["actions"]) == 1
    assert "Диспетчерский журнал" in envelope["content"][0]["text"] and "Готово" not in envelope["content"][0]["text"]
    address, action = envelope["interaction"], envelope["actions"][0]
    assert action["enabled"] and action["principal_scope"] == [actor]
    assert action["token"] == conversation.prepare_reply(result)["response_envelope"]["actions"][0]["token"]
    iid = address["interaction_id"]
    snapshot = conversation_store.get_interaction(iid)
    assert snapshot["metadata"]["proposal_inputs"] == {action["action_id"]: "Диспетчерский журнал"}
    assert "Название · Порт · 07" in envelope["content"][0]["text"]
    assert snapshot["metadata"]["decision_context"]["proposal_titles"] == {action["action_id"]: "Порт · 07"}
    assert snapshot["thread_id"] == thread and snapshot["owner"] == "skill:builder_skill"
    assert conversation.prepare_reply(_proposal(turn, frame, "builder.project.select", target="project:two"))["disposition"] == "context_changed"
    assert not conversation_store.list_interaction_responses(iid)
    with pytest.raises(interactions.ConversationInteractionError, match="principal"):
        interactions.submit_response(iid, actor_id="user:other", action_token=action["token"],
                                     expected_generation=0, idempotency_key="other")
    exact = dict(actor_id=actor, expected_generation=0, action_token=action["token"], idempotency_key="my-click")
    delivered = interactions.submit_response(iid, **exact)["response"]
    assert delivered["consumed_command"]["target_ref"]["id"] == ws
    assert delivered["response_id"] == interactions.submit_response(iid, **exact)["response"]["response_id"]
    assert conversation.prepare_reply(result)["disposition"] == "context_changed"
    rid = delivered["response_id"]
    assert conversation.read_confirmed_action(rid)["status"] == "unavailable"
    address = {"conversation_id": turn["conversation_id"], "webspace_id": ws, "owner": "skill:builder_skill"}
    def followup(topic, user="user:owner", participant=actor):
        source = "followup:" + uuid4().hex
        conversation_store.append_message(**address, thread_id=topic, channel_id="builder", role="user",
                                          text="Что произошло после нажатия?", payload={"id": source})
        return conversation_store.read_topic_action_outcomes(
            source, **address, channel_id="builder", thread_id=topic, actor_id=participant, user_ref=user, focus_ref=actor)
    assert followup(thread) == [{"operation": "builder.project.create", "status": "pending"}]
    calls = []
    def create(choice):
        assert dialogue_ingress.access.current_user()["id"] == "owner"
        calls.append(choice)
        return {"status": "succeeded", "receipt_ref": "project:test-draft"}
    with _callback(turn, rid):
        skill.name = "another_skill"
        assert conversation.read_confirmed_action(rid)["status"] == "unavailable"
        skill.name = "builder_skill"
        assert conversation.read_confirmed_action(rid + "-other")["status"] == "unavailable"
        saved = apps.pop()
        assert conversation.read_confirmed_action(rid)["reason"] == "choice_changed"
        apps.append(saved)
        ready = conversation.read_confirmed_action(rid)
        assert ready["status"] == "ready" and ready["actor_ref"] == actor and ready["thread_id"] == thread
        assert ready["locale"] == "ru"
        assert ready["input_text"] == "Диспетчерский журнал" and ready["target_ref"]["id"] == ws
        assert ready["project_title"] == "Порт · 07"
        if transport != "web":
            binding = endpoint.personal_dialog_principal
            endpoint.personal_dialog_principal = lambda channel, route: "user:another"
            assert conversation.read_confirmed_action(rid)["status"] == "unavailable"
            endpoint.personal_dialog_principal = binding
        for _ in range(2):
            outcome = conversation.handle_confirmed_action(rid, create)["outcome"]
            assert outcome["status"] == "succeeded" and outcome["outcome"]["receipt_ref"] == "project:test-draft"
        assert calls == [ready]
        assert dialogue_ingress.access.current_user() is None
    expected = [{"operation": "builder.project.create", "status": "succeeded", "receipt_ref": "project:test-draft"}]
    assert followup(thread) == expected
    assert followup(thread, user="user:other") == []
    assert followup(thread, participant="user:other") == []
    assert followup(thread + "-different") == []
    from adaos.services.policy.invocation import dialog_source_message_id
    from adaos.services.policy.caller import verified_caller
    from adaos.domain.personalization_access import SubjectRef
    with verified_caller(SubjectRef("user", "owner")), verified_invocation(
            request_id="later-question", idempotency_key="later-question", webspace_id=ws, conversation_actor_id=actor):
        source = dialog_source_message_id(ws)
        conversation_store.append_message(**address, thread_id=thread, channel_id="builder", role="user",
                                          text="Черновик готов?", payload={"id": source})
        assert dialogue_ingress.recent_actions(source, address["conversation_id"], thread) == expected
        assert not dialogue_ingress.recent_actions(source, address["conversation_id"], "other")
        observed = turn_view(frame, run={"recent_actions": expected})
        tools = dialogue.DialogueTools(observed, {"available": False, "messages": []})
        assert tools.execute("read_builder_context", {"sections": ["process"]})["process"]["recent_actions"] == expected


def test_prototype_confirmation_uses_current_workflow_command_and_does_not_start_implementation(workflow_project, monkeypatch):
    owner, _ = workflow_project
    owner.transition("scenario", "recipes", "plan_change_set", metadata={"change_set_id": "CH-card",
                     "request": "Уточнить карточку", "issues": [{"issue_id": "card", "title": "Карточка",
                     "lane": "prototype", "acceptance_criteria": ["Виден рейс"]}]})
    frame = owner.interaction_frame("scenario", "recipes", locale="ru")
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: owner)
    turn = {"status": "ready", "scope": "application", "application_id": "recipes", "project_ref": "scenario:recipes",
            "actor_ref": "user:owner", "webspace_id": "desktop", "thread_id": "prompt-project:scenario:recipes",
            "conversation_id": "chat:" + uuid4().hex, "source_message_id": "message:" + uuid4().hex, "locale": "ru"}
    _receiver(monkeypatch, turn, [{"project_ref": "project:recipe-edition", "name": "Recipes"}])
    monkeypatch.setattr(dialogue_ingress.compositions, "project_for_component",
                        lambda component: {"id": "recipe-edition", "primary_ref": component})
    monkeypatch.setattr(conversation, "current_turn", lambda: turn)
    result = _proposal(turn, frame, "builder.prototype.approve")
    response = conversation.prepare_reply(result)["response_envelope"]
    action, = response["actions"]
    assert (action["command"], action["value"], action["confirmation_required"]) == (
        "accept_prototype", "builder.prototype.approve", True)
    ref = response["interaction"]["interaction_id"]
    assert "Ревизия прототипа · 001" in response["content"][0]["text"] and "recipes" in response["content"][0]["text"]
    saved = conversation_store.get_interaction(ref)
    assert saved["metadata"]["prototype_revision"] == "001"
    result["proposals"][0]["binding"]["prototype_revision"] = "different"
    assert conversation.prepare_reply(result)["disposition"] == "context_changed"
    result["proposals"][0]["binding"]["prototype_revision"] = "001"
    assert interactions.resolve_unbound_text(turn["conversation_id"], "да", actor_id=turn["actor_ref"],
                                             idempotency_key="just-text")["status"] != "answered"
    assert not conversation_store.list_interaction_responses(ref)
    assert owner.interaction_frame("scenario", "recipes", locale="ru")["generation"] == frame["generation"]
    turn["source_message_id"] = "message:other"
    assert conversation.prepare_reply(result)["disposition"] == "context_changed"
    result["source_message_id"] = turn["source_message_id"]
    result["proposals"][0]["binding"]["expected_generation"] += 1
    assert conversation.prepare_reply(result)["disposition"] == "context_changed"
    accepted = interactions.submit_response(ref, actor_id=turn["actor_ref"], expected_generation=0,
                                            action_token=action["token"], values={"confirmed": True},
                                            idempotency_key="reviewed-prototype")["response"]
    approvals = []
    def approve(choice):
        from adaos.sdk.builder import workflow
        approval = workflow.invoke_interaction_response("scenario", "recipes", accepted, actor=choice["actor_ref"])
        approvals.append(approval["workflow"]["governed"]["state"])
        assert approval["decision_receipt"]["receipt_ref"] == approval["invocation"]["invocation_id"]
        return approval["decision_receipt"]
    with _callback(turn, accepted["response_id"]):
        for _ in range(2):
            assert conversation.handle_confirmed_action(accepted["response_id"], approve)["outcome"]["status"] == "succeeded"
    assert approvals == ["automation_ready"]
    after = owner.interaction_frame("scenario", "recipes", locale="ru")
    assert any(row["command"] == "builder.implementation.start" for row in after["actions"])
    assert after["generation"] == frame["generation"] + 1


def test_prototype_edit_retains_the_model_input_at_its_admitted_length(workflow_project, monkeypatch):
    owner, _ = workflow_project
    owner.transition("scenario", "recipes", "plan_change_set", metadata={
        "change_set_id": "CH-prototype",
        "request": "Adjust file browsing",
        "issues": [{"issue_id": "browsing", "title": "File browsing", "lane": "prototype",
                    "acceptance_criteria": ["Use one browsing row per pane"]}],
    })
    frame = owner.interaction_frame("scenario", "recipes", locale="en")
    turn = {"status": "ready", "scope": "application", "application_id": "recipes", "project_ref": "scenario:recipes",
            "actor_ref": "user:owner", "webspace_id": "desktop", "thread_id": "prompt-project:scenario:recipes",
            "conversation_id": "chat:" + uuid4().hex, "source_message_id": "message:" + uuid4().hex, "locale": "en"}
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: owner)
    _receiver(monkeypatch, turn, [{"project_ref": "project:recipe-edition", "name": "Recipes"}])
    monkeypatch.setattr(dialogue_ingress.compositions, "project_for_component",
                        lambda component: {"id": "recipe-edition", "primary_ref": component})
    monkeypatch.setattr(conversation, "current_turn", lambda: turn)

    proposed = ("Keep file navigation within each source. " * 63).strip()
    assert 2000 < len(proposed) <= dialogue.DIALOGUE_TEXT_LIMIT
    result = _proposal(turn, frame, "builder.prototype.edit", proposed)
    response = conversation.prepare_reply(result)["response_envelope"]
    action, = response["actions"]
    saved = conversation_store.get_interaction(response["interaction"]["interaction_id"])
    assert saved["metadata"]["decision_context"]["proposal_inputs"][action["action_id"]] == proposed


def test_chat_implementation_start_binds_the_reviewed_application_identity(workflow_project, monkeypatch):
    owner, _ = workflow_project
    owner.transition("scenario", "recipes", "plan_change_set", metadata={
        "change_set_id": "CH-recipe", "request": "Сохранить рецепт", "issues": [
            {"issue_id": "view", "title": "Карточка", "lane": "prototype", "acceptance_criteria": ["Виден рецепт"]},
            {"issue_id": "save", "title": "Сохранить", "lane": "automation", "acceptance_criteria": ["Можно открыть рецепт"]}]})
    owner.transition("scenario", "recipes", "stabilize_prototype", metadata={"confirmed": True, "revision": "001"})
    frame = owner.interaction_frame("scenario", "recipes", locale="ru")
    turn = {"status": "ready", "scope": "application", "application_id": "recipes", "project_ref": "scenario:recipes",
            "actor_ref": "user:owner", "webspace_id": "desktop", "thread_id": "prompt-project:scenario:recipes",
            "conversation_id": "chat:" + uuid4().hex, "source_message_id": "start:" + uuid4().hex,
            "project_title": "Рецепты", "locale": "ru"}
    _receiver(monkeypatch, turn, [{"project_ref": "project:p", "name": "Рецепты"},
                                 {"project_ref": "project:other", "name": "Копия"}])
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: owner)
    monkeypatch.setattr(conversation, "current_turn", lambda: turn)
    composition = {"id": "p", "primary_ref": "scenario:recipes"}
    monkeypatch.setattr(dialogue_ingress.compositions, "project_for_component", lambda ref: composition)
    proposal = _proposal(turn, frame, "builder.implementation.start")
    assert conversation.prepare_reply(proposal)["disposition"] == "context_changed"
    turn["technical_application_id"] = "p"
    response = conversation.prepare_reply(proposal)["response_envelope"]
    assert "Рецепты" in response["content"][0]["text"] and "Идентификатор приложения · p" in response["content"][0]["text"]
    interaction_id = response["interaction"]["interaction_id"]
    assert conversation_store.get_interaction(interaction_id)["metadata"]["decision_context"]["confirmed_technical_application_id"] == "p"
    answered = interactions.submit_response(interaction_id, actor_id=turn["actor_ref"], expected_generation=0,
        action_token=response["actions"][0]["token"], idempotency_key="confirmed-source")["response"]
    with _callback(turn, answered["response_id"]):
        assert conversation.read_confirmed_action(answered["response_id"])["status"] == "ready"
        composition["id"] = "other"
        assert conversation.read_confirmed_action(answered["response_id"])["status"] != "ready"
    assert owner.interaction_frame("scenario", "recipes", locale="ru")["generation"] == frame["generation"]


@pytest.mark.parametrize("lane", ["prototype", "automation"])
def test_chat_author_can_plan_and_amend_the_exact_change_without_starting_it(workflow_project, monkeypatch, lane):
    owner, _ = workflow_project
    inputs = []
    invoke = BuilderWorkflowService._invoke_prepared_command

    def observe(service, kind, identity, invocation, **kwargs):
        inputs.append(invocation["command"]["input"])
        return invoke(service, kind, identity, invocation, **kwargs)

    monkeypatch.setattr(BuilderWorkflowService, "_invoke_prepared_command", observe)
    component = "scenario:recipes"
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: owner)
    monkeypatch.setattr(dialogue_ingress.compositions, "project_for_component", lambda ref: {"id": "p", "primary_ref": component})
    turn = {"status": "ready", "scope": "application", "application_id": "recipes", "project_ref": component,
            "actor_ref": "user:owner", "webspace_id": "desktop", "thread_id": "prompt-project:" + component,
            "conversation_id": "chat:" + uuid4().hex, "locale": "ru"}
    monkeypatch.setattr(conversation, "current_turn", lambda: turn)
    for index, operation in enumerate(("builder.change.plan", "builder.change.extend")):
        note = f"В карточке виден номер PIER-73{index}"
        turn["source_message_id"] = "note:" + uuid4().hex
        _receiver(monkeypatch, turn, [{"project_ref": "project:p", "name": "Recipes"}], text=note)
        frame = owner.interaction_frame("scenario", "recipes", locale="ru")
        requirement = {"title": "Добавить номер", "lane": lane, "acceptance_criteria": [note, "Сохраняется после открытия"]}
        reply = conversation.prepare_reply(_proposal(turn, frame, operation, note, requirements=[requirement]))
        envelope = reply["response_envelope"]
        action, = envelope["actions"]
        preview = envelope["content"][0]["text"]
        assert note in preview
        assert ("Сохраняется после открытия" in preview) == (index == 0)
        assert action["command"] == (("plan_" + lane + "_change") if index == 0 else ("extend_with_" + lane + "_issues"))
        confirmed = interactions.submit_action_token(action["token"], actor_id=turn["actor_ref"],
                    idempotency_key="apply-" + str(index), metadata={"io_type": "web"},
                    values={"command_input": {"supersedes_change_set_id": "unrelated", "parallel": True}})
        rid = confirmed["response"]["response_id"]
        with _callback(turn, rid):
            receipt = conversation.invoke_confirmed_workflow(rid)
            assert receipt["outcome"]["status"] == "succeeded", receipt
            assert conversation.invoke_confirmed_workflow(rid)["outcome"] == receipt["outcome"]
        current = owner.describe("scenario", "recipes")
        assert len(inputs) == index + 1 and not ({"parallel", "supersedes_change_set_id"} & inputs[-1].keys())
        assert len(current["change"]["issues"]) == index + 1 and not (current.get("automation") or {}).get("current_task_id")
        actual = current["change"]["issues"][-1]
        assert actual["lane"] == lane and actual["acceptance_criteria"] == ([note] if index else requirement["acceptance_criteria"])
        assert turn["source_message_id"] in actual["source_message_ids"]
    # A fresh user turn can ask for precisely the checks already in the current Change.
    # It gets an immediate answer, without another confirmation or new issue.
    turn["source_message_id"] = "note:" + uuid4().hex
    _receiver(monkeypatch, turn, [{"project_ref": "project:p", "name": "Recipes"}], text=note)
    frame = owner.interaction_frame("scenario", "recipes", locale="ru")
    repeated = conversation.prepare_reply(_proposal(turn, frame, "builder.change.extend", note, requirements=[requirement]))
    assert "уже записаны" in repeated["message"] and not repeated.get("response_envelope") and repeated["effects"] == []
    assert len(owner.describe("scenario", "recipes")["change"]["issues"]) == 2


@pytest.mark.parametrize("lane", ["prototype", "automation"])
@pytest.mark.parametrize("combined", [False, True])
def test_chat_plans_a_successor_of_the_published_change(workflow_project, monkeypatch, lane, combined, tmp_path):
    owner, _ = workflow_project
    component = "scenario:recipes"
    previous = "CH-published-recipes"
    prior_issue = {"title": "Published recipe list", "lane": "automation",
                   "acceptance_criteria": ["The saved list opens"]}
    owner.transition("scenario", "recipes", "plan_change_set",
                     metadata={"change_set_id": previous, "request": prior_issue["title"], "issues": [prior_issue]})
    owner.transition("scenario", "recipes", "automation_started",
                     metadata=_confirmed({"task_id": "task.prior", "change_id": "previous-implementation"}))
    owner.transition("scenario", "recipes", "automation_completed",
                     metadata={"task_id": "task.prior", "change_id": "previous-implementation"})
    digest = "sha256:" + "3" * 64
    _prepare_candidate(owner, {"candidate_id": "candidate-prior", "release_digest": "sha256:" + "2" * 64,
                               "package_digest": digest})
    owner.transition("scenario", "recipes", "candidate_accepted",
                     metadata={"candidate_id": "candidate-prior", "candidate_digest": digest})
    published = _publish_candidate(owner, {"candidate_id": "candidate-prior", "candidate_digest": digest,
                                           "version": "0.2.0", "apply_evidence": _apply_evidence()})
    assert published["governed"]["state"] == "published"
    assert not published["workflow_description"]["allowed_commands"]
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: owner)
    monkeypatch.setattr(dialogue_ingress.compositions, "project_for_component",
                        lambda ref: {"id": "p", "primary_ref": component})
    turn = {"status": "ready", "scope": "application", "application_id": "recipes", "project_ref": component,
            "actor_ref": "user:owner", "webspace_id": "desktop", "thread_id": "prompt-project:" + component,
            "conversation_id": "chat:" + uuid4().hex, "locale": "ru", "source_message_id": "note:" + uuid4().hex}
    monkeypatch.setattr(conversation, "current_turn", lambda: turn)
    note = "Запланируй доработку календаря и покупок"
    _receiver(monkeypatch, turn, [{"project_ref": "project:p", "name": "Recipes"}], text=note)
    frame = owner.interaction_frame("scenario", "recipes", locale="ru")
    requirements = [{"title": "Календарь и покупки", "lane": lane,
                     "acceptance_criteria": ["Выбранный день сохранён", "Список сгруппирован по отделам"]}]
    proposal = _proposal(turn, frame, "builder.change.plan", note, requirements=requirements)
    started = []
    if combined:
        from dataclasses import replace
        from adaos.services.builder import discussion, dialogue_decisions
        from adaos.services.builder.work_plans import BuilderWorkPlans
        from test_development_report_service import _application
        plans = BuilderWorkPlans(tmp_path / "workplans", "subnet:publisher")
        plans.applications.save_application(replace(_application(), application_id="recipes", legacy_project_id="p"),
                                            expected_revision=0)
        monkeypatch.setattr(plans, "_basis", lambda *_: {"ref": "implementation_basis:observed", "digest": "observed"})
        monkeypatch.setattr(dialogue_ingress.development_tickets, "_publisher_plans", lambda *_: plans)
        turn.update(user_ref="user:owner", text=note, discussion_context={"complete": True, "messages": []})
        observed = discussion.model_observation(plans.discussion_snapshot("recipes"), turn)
        proposal["proposals"][0]["launch"] = True
        proposal = discussion.prepare_result(plans, turn, observed, proposal)
        def start(choice, app, change_id, review):
            assert not started
            assert owner.describe("scenario", "recipes")["change"]["change_id"] == change_id
            assert review["items"][0]["acceptance_criteria"] == requirements[0]["acceptance_criteria"]
            started.append(change_id)
            return {"status": "dispatched", "attempt_id": "native-builder-job"}
        monkeypatch.setattr(dialogue_decisions, "_start_discussion_change", start)
    response = conversation.prepare_reply(proposal)["response_envelope"]
    action, = response["actions"]
    assert action["command"] == "plan_" + lane + "_change"
    assert note in response["content"][0]["text"]
    assert not started
    if combined:
        assert action["confirmation_required"] and action["risk"] == "isolated_write"
        assert action["value"] == "builder.change.plan_and_start"
        assert action["label"] == "Утвердить и запустить" and action["spoken_label"] == action["label"]
        assert action["label_ref"] == "builder.action.change_plan_and_start"
        assert response["content"][0]["text"].startswith("Утвердить и запустить\n")
        assert "Проект · " in response["content"][0]["text"]
    confirmed = interactions.submit_action_token(action["token"], actor_id=turn["actor_ref"],
                                                  idempotency_key="successor", metadata={"io_type": "web"})
    response_id = confirmed["response"]["response_id"]
    with _callback(turn, response_id):
        receipt = conversation.invoke_confirmed_workflow(response_id)
        assert receipt["outcome"]["status"] == ("dispatched" if combined else "succeeded"), receipt
        assert conversation.invoke_confirmed_workflow(response_id)["outcome"] == receipt["outcome"]
    current = owner.describe("scenario", "recipes")
    assert current["change"]["change_id"] != published["change"]["change_id"]
    assert current["governed"]["instance_id"] != published["governed"]["instance_id"]
    assert current["change"]["issues"][0]["acceptance_criteria"] == requirements[0]["acceptance_criteria"]
    assert current["change"]["issues"][0]["source_message_ids"] == [turn["source_message_id"]]
    assert not current["automation"].get("current_task_id")
    assert any(row["change_id"] == published["change"]["change_id"] and row["status"] == "published"
               for row in current["project"]["changes"])
    if combined:
        assert started == [current["change"]["change_id"]]
        assert not plans.discussion_snapshot("recipes")["items"]
        item, = plans.board("recipes")["tracks"]["development"]["iterations"]
        assert item["conversation"]["dispatch"]["receipt"]["attempt_id"] == "native-builder-job"
        if lane == "prototype":
            # Immutable Builder packages still run their own intake before
            # generating. Exact dispatch replay cannot create derived issues.
            brief = discussion.prototype_execution_brief(requirements, "ru")
            details = {"change_set_id": current["change"]["change_id"], "change_id": "legacy-intake",
                       "request": " ".join(brief.split()),
                       "issues": [{"title": "reparsed", "lane": "prototype", "acceptance_criteria": ["reparsed"]}],
                       "source_message_ids": [response_id, turn["source_message_id"]]}
            replay = owner.transition("scenario", "recipes", "change_issues_added", metadata=details)
            assert replay["duplicate"] and replay["workflow"]["generation"] == current["generation"]
            assert replay["workflow"]["change"]["issues"] == current["change"]["issues"]
            supersede = owner.transition("scenario", "recipes", "plan_change_set", metadata={
                **details, "change_set_id": "new-legacy-plan", "supersedes_change_set_id": current["change"]["change_id"]})
            assert supersede["duplicate"]
            assert not discussion.is_reviewed_prototype_intake_replay(current, {
                **details, "source_message_ids": ["new-author-request"]})

            from adaos.services.builder import discussion_recovery
            app = plans.publisher_application("recipes")
            change_ref = "change:" + current["change"]["change_id"]
            attempt, recovery = discussion_recovery.observe(plans, app, component, change_ref)
            assert attempt["status"] == "submitted" and recovery is None
            folder = owner.project_root("scenario", "recipes") / "llm_jobs"
            folder.mkdir(exist_ok=True)
            receipt_path = folder / "native-builder-job.json"
            terminal = {"schema": "adaos.builder.llm_job_result.v1", "job_id": "native-builder-job",
                        "scenario_id": "other", "status": "failed", "detail": "Missing runtime contracts",
                        "finished_at": 1796806800.0}
            receipt_path.write_text(json.dumps(terminal), encoding="utf-8")
            attempt, recovery = discussion_recovery.observe(plans, app, component, change_ref)
            assert attempt["status"] == "observation_unavailable" and recovery is None
            receipt_path.write_text(json.dumps({**terminal, "scenario_id": "recipes"}), encoding="utf-8")
            attempt, recovery = discussion_recovery.observe(plans, app, component, change_ref)
            assert attempt["status"] == "failed" and recovery["count"] == 1
            turn.update(source_message_id="note:" + uuid4().hex, text="Перенесём согласованный план в реализацию")
            _receiver(monkeypatch, turn, [{"project_ref": "project:p", "name": "Recipes"}], text=turn["text"])
            monkeypatch.setattr(dialogue_ingress.development_tickets, "_publisher_plans", lambda *_: plans)
            frame = owner.interaction_frame("scenario", "recipes", locale="ru")
            frame["actions"].append(discussion_recovery.offered(recovery, frame["generation"], "ru"))
            decision = conversation.prepare_reply(_proposal(turn, frame, discussion_recovery.REPLAN))["response_envelope"]
            assert "Все 1 согласованных требований" in decision["content"][0]["text"]
            assert "Missing runtime contracts" in decision["content"][0]["text"]
            assert decision["actions"][0]["confirmation_required"]
            assert owner.describe("scenario", "recipes")["change"]["status"] != "superseded"
            clicked = interactions.submit_action_token(decision["actions"][0]["token"], actor_id=turn["actor_ref"],
                                                        idempotency_key="replan", metadata={"io_type": "web"})
            with _callback(turn, clicked["response"]["response_id"]):
                result = conversation.invoke_confirmed_workflow(clicked["response"]["response_id"])
                assert result["outcome"]["status"] == "succeeded", result
            assert owner.describe("scenario", "recipes")["change"]["status"] == "superseded"
            restored, = plans.discussion_snapshot("recipes")["items"]
            assert restored["lane"] == "automation"
            assert restored["acceptance_criteria"] == requirements[0]["acceptance_criteria"]
            assert restored["source_message_ids"] == [response_source for response_source in
                item["conversation"]["items"][0]["source_message_ids"]]
            assert started == [current["change"]["change_id"]]


def test_chat_acceptance_check_can_recur_on_a_different_feature_or_lane():
    original = {"title": "Карточка", "lane": "prototype", "acceptance_criteria": ["Виден рейс A-7"]}
    alternate = [{**original, "lane": "automation"}, {**original, "title": "Расписание"},
                 {**original, "acceptance_criteria": ["Виден рейс a-7"]}]
    assert BuilderWorkflowService._additional_plan_requirements({"issues": [original]}, [original, *alternate]) == alternate
    quoted = {**original, "title": original["acceptance_criteria"][0]}
    second = {"title": "Сигнал", "lane": "prototype", "acceptance_criteria": ["Виден FOG-268"]}
    assert BuilderWorkflowService._additional_plan_requirements({"issues": [original]}, [quoted, second]) == [second]
    assert BuilderWorkflowService._additional_plan_requirements({"issues": [{**original, "status": "deferred"}]}, [original]) == [original]


@pytest.mark.parametrize(("review_status", "revision", "introduction"), [
    ("no_revision", None, "Создай первый интерактивный прототип"),
    ("scaffold_only", "001", "Создай первый интерактивный прототип"),
    ("accepted", "004", "Доработай существующий прототип"),
])
def test_reviewed_prototype_plan_uses_the_actual_starting_point(monkeypatch, review_status, revision, introduction):
    from adaos.sdk.builder import prototype, workflow
    from adaos.sdk.developer import prompt_context
    from adaos.services.builder import dialogue_decisions

    monkeypatch.setattr(workflow, "get_state", lambda *_: {"change": {"change_id": "new"}})
    monkeypatch.setattr(workflow, "get_interaction_frame", lambda *a, **k: {
        "context": {"change_ref": "change:new", "prototype_revision": revision},
        "status": {"prototype_review": review_status},
    })
    initialized = []

    def initialize(project_ref, change_ref, actor):
        initialized.append((project_ref, change_ref, actor))
        return "001"

    monkeypatch.setattr(dialogue_decisions, "_initialize_prototype_canvas", initialize)
    monkeypatch.setattr(prompt_context, "get", lambda *_: {"llm_profile": {"model": "model"}})

    def submit(statement, **kwargs):
        assert statement.startswith(introduction)
        assert "- Показывается выбранный день" in statement
        assert "Синхронизация календаря" not in statement
        assert kwargs["expected_ui_revision"] == (revision or "001")
        return {"sdk": {"decision_outcome": {"status": "dispatched", "attempt_id": "job:test"}}}

    monkeypatch.setattr(prototype, "submit_request", submit)
    review = {"items": [
        {"title": "Календарь", "lane": "prototype", "acceptance_criteria": ["Показывается выбранный день"]},
        {"title": "Синхронизация календаря", "lane": "automation", "acceptance_criteria": ["Обновляются события"]},
    ]}
    choice = {"project_ref": "scenario:recipes", "user_ref": "user:owner", "command": "plan_prototype_change",
              "locale": "ru", "webspace_id": "desktop", "conversation_id": "chat:one",
              "thread_id": "prompt-project:scenario:recipes", "response_id": "response:one", "source_message_id": "message:one"}
    assert dialogue_decisions._start_discussion_change(choice, None, "new", review)["status"] == "dispatched"
    assert initialized == ([] if revision else [("scenario:recipes", "change:new", "user:owner")])


def test_trial_return_preserves_the_authors_observation_and_exact_candidate(workflow_project, monkeypatch):
    from adaos.sdk.builder import lifecycle
    from adaos.services.applications import local_release_transition
    owner, _ = workflow_project
    def record(action, **metadata):
        owner.transition("scenario", "recipes", action, metadata=metadata)
    record("plan_change_set", change_set_id="CH-trial-note", request="Показать метку", issues=[
        {"issue_id": "tag", "title": "Метка", "lane": "prototype", "acceptance_criteria": ["Виден рейс"]},
        {"issue_id": "save", "title": "Сохранить", "lane": "automation", "acceptance_criteria": ["Метка сохранена"]}])
    record("stabilize_prototype", confirmed=True, revision="001")
    record("automation_started", confirmed=True, task_id="task.card", change_id="implement.card")
    record("automation_completed", task_id="task.card", change_id="implement.card")
    record("checkpoint_recorded", confirmed=True, change_id="check.card", package_digest="sha256:" + "1" * 64,
           source_revision="b" * 40)
    record("candidate_preparation_started", confirmed=True, activity_attempt_id="trial.card")
    digest = "sha256:" + "3" * 64
    record("candidate_prepared", candidate_id="trial-for-review", release_digest="sha256:" + "2" * 64, package_digest=digest)
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: owner)
    turn = {"status": "ready", "scope": "application", "application_id": "recipes", "project_ref": "scenario:recipes",
            "actor_ref": "user:owner", "webspace_id": "desktop", "thread_id": "prompt-project:scenario:recipes",
            "conversation_id": "chat:" + uuid4().hex, "source_message_id": "note:" + uuid4().hex, "locale": "ru"}
    _receiver(monkeypatch, turn, [{"project_ref": "project:p", "name": "Recipes"}])
    monkeypatch.setattr(dialogue_ingress.compositions, "project_for_component", lambda ref: {"id": "p", "primary_ref": ref})
    monkeypatch.setattr(conversation, "current_turn", lambda: turn)
    frame = owner.interaction_frame("scenario", "recipes", locale="ru")
    note = "После перезапуска у рейса пропала метка NIGHT-731."
    assert conversation.prepare_reply(_proposal(turn, frame, "builder.trial.reject"))["disposition"] == "input_required"
    envelope = conversation.prepare_reply(_proposal(turn, frame, "builder.trial.reject", note))["response_envelope"]
    action, = envelope["actions"]
    assert action["target_ref"]["id"] == "trial-for-review@" + digest and note in envelope["content"][0]["text"]
    submitted = interactions.submit_response(envelope["interaction"]["interaction_id"], actor_id=turn["actor_ref"],
        action_token=action["token"], expected_generation=0, idempotency_key="return-with-feedback")["response"]
    reviewed = []
    def decide(candidate_id, *, accepted, observations):
        assert candidate_id == "trial-for-review" and not accepted
        reviewed.extend(observations)
        return {"candidate": {"candidate_id": candidate_id, "status": "rejected", "package_digest": digest,
                              "trials": [{"observations": observations}]}}
    monkeypatch.setattr(lifecycle.projects, "decide_candidate", decide)
    monkeypatch.setattr(local_release_transition, "reconcile_rejected_local_trial", lambda *args: {})
    def apply(choice):
        from adaos.sdk.builder import workflow
        result = workflow.invoke_interaction_response("scenario", "recipes", submitted, actor=choice["actor_ref"],
            metadata={"expected_candidate_id": "unreviewed", "review_feedback": "replacement input"})
        assert result["decision_receipt"]["receipt_ref"] == "candidate:trial-for-review@" + digest
        return result["decision_receipt"]
    with _callback(turn, submitted["response_id"]):
        assert conversation.handle_confirmed_action(submitted["response_id"], apply)["outcome"]["status"] == "succeeded"
        assert conversation.handle_confirmed_action(submitted["response_id"], apply)["outcome"]["status"] == "succeeded"
    assert [observation["review_feedback"] for observation in reviewed] == [note]
    after = owner.interaction_frame("scenario", "recipes", locale="ru")
    assert after["status"]["delivery"] == "rejected" and after["status"]["review_feedback"] == note


def test_only_the_owner_review_link_is_delivered_and_model_failure_is_visible():
    turn = {"source_message_id": "msg", "locale": "en"}
    binding = {"review_id": "review.one", "project_ref": "scenario:one", "generation": 2}
    review = {**binding, "status": "awaiting_input", "prompt": "Inspect the trial"}
    result = {"source_message_id": "msg", "proposals": [{"disposition": "present_review", "binding": binding}]}
    snapshot = {"view": {"reviews": [review]}, "review_destinations": {"review.one": "https://example.test/review/1"}}
    assert dialogue_choices.present(turn, result, transport="web", review_snapshot=snapshot)["message"].endswith("/review/1")
    review["generation"] += 1
    assert "example.test" not in dialogue_choices.present(turn, result, transport="web", review_snapshot=snapshot)["message"]
    error = {"ok": False, "disposition": "model_unavailable", "reason": "dialogue_rate_limit",
             "message": "Повторите сообщение позже.", "proposals": [], "effects": []}
    reply = conversation.prepare_reply(error)
    assert reply["reason"] == error["reason"] and _tool_result_response(reply)


def test_author_can_open_each_current_review_in_the_application_from_the_original_chat(monkeypatch):
    from adaos.sdk.builder import applications
    turn = {"scope": "application", "application_id": "pier", "source_message_id": "m.pier", "locale": "ru"}
    rows = [{"review_id": f"review.{i}", "generation": 2, "project_ref": "scenario:pier",
             "status": "awaiting_input", "prompt": title} for i, title in enumerate(("Макет", "Trial"), 1)]
    links = {"review.1": "https://example.test/preview/3", "review.2": "https://example.test/trial/7"}
    snapshot = {"view": {"reviews": rows}, "review_destinations": links}
    monkeypatch.setattr(conversation, "current_turn", lambda: turn)
    monkeypatch.setattr(applications, "get_conversation_context", lambda *a: snapshot)
    result = {"disposition": "choose_review", "source_message_id": "m.pier", "message": "Выберите результат",
              "proposals": [], "effects": [], "choices": [dict(row) for row in rows]}
    reply = conversation.prepare_reply(result)
    assert "1. Макет\n" + links["review.1"] in reply["message"]
    assert "2. Trial\n" + links["review.2"] in reply["message"]
    assert not reply["effects"] and "response_envelope" not in reply
    rows[0]["generation"] += 1
    assert links["review.1"] not in conversation.prepare_reply(result)["message"]
    turn["source_message_id"] = "elsewhere"
    assert conversation.prepare_reply(result)["disposition"] == "context_changed"


@pytest.mark.parametrize("missing_route", [False, True])
def test_provider_failure_preserves_funding_guidance_and_an_authorized_review(monkeypatch, missing_route):
    from adaos.sdk.builder import applications
    from adaos.services.root.client import RootHttpError

    frame = {"context": {"project_ref": "scenario:pier"}, "generation": 4, "status": {}, "actions": []}
    row = {"review_id": "review.1", "generation": 2, "project_ref": "scenario:pier", "status": "awaiting_input",
           "prompt": "Pier 1.2 on desktop"}
    url = "https://example.test/review/pier"
    snapshot = {"view": turn_view(frame, reviews=[row]), "context_digest": "snapshot",
                "review_destinations": {"review.1": url}}
    turn = {"scope": "application", "application_id": "pier", "source_message_id": "msg", "locale": "ru"}
    monkeypatch.setattr(conversation, "current_turn", lambda: turn)
    monkeypatch.setattr(applications, "get_conversation_context", lambda *args: snapshot)
    monkeypatch.setattr(conversation, "_dialog_model", lambda _: ("chosen", {}, "project"))
    def offline(*args, **kwargs):
        if missing_route:
            raise RootHttpError("missing route", status_code=404, error_code="llm_viewer_route_unavailable")
        raise TimeoutError("unused details")
    monkeypatch.setattr(conversation, "_root_dialogue", offline)
    with verified_invocation(request_id="msg", idempotency_key="msg", webspace_id="desktop", conversation_actor_id="user:author"):
        result = conversation.respond_in_application("Где проверить результат?", application_id="pier", request_id="msg", locale="ru")
        reply = conversation.prepare_reply(result)
        assert reply["reason"] == ("dialogue_root_upgrade" if missing_route else "dialogue_provider_unavailable")
        assert "chosen" in reply["message"]
        if missing_route:
            assert "обновление" in reply["message"] and "оператором" in reply["message"]
        assert "API" in reply["message"] and "проект" in reply["message"].lower()
        assert row["prompt"] in reply["message"] and url in reply["message"]
        assert not reply["effects"] and not reply["proposals"] and "response_envelope" not in reply
        snapshot["view"]["reviews"][0]["generation"] += 1
        stale = conversation.prepare_reply(result)
        assert stale["reason"] == reply["reason"] and url not in stale["message"] and not stale.get("choices")
        turn["source_message_id"] = "elsewhere"
        assert url not in conversation.prepare_reply(result)["message"]


@pytest.mark.parametrize("event", ["project_withdrawn", "effect_unknown", "still_running", "needs_input"])
def test_callback_returns_the_observed_outcome_without_reapplying(monkeypatch, event):
    ws = "owner-" + uuid4().hex
    thread = "intake:" + ws
    projects = [{"project_ref": "project:pier", "name": "Pier"}]
    frame = dialogue_ingress.intake_frame(ws, thread, projects, "en")
    turn = {"status": "ready", "scope": "projectless", "actor_ref": "user:owner", "webspace_id": ws,
            "thread_id": thread, "conversation_id": "chat:" + ws, "source_message_id": "message:" + ws,
            "locale": "en", "frame": frame, "projects": projects}
    _, apps = _receiver(monkeypatch, turn, projects)
    monkeypatch.setattr(conversation, "current_turn", lambda: turn)
    envelope = conversation.prepare_reply(_proposal(turn, frame, "builder.project.select"))["response_envelope"]
    response = interactions.submit_action_token(envelope["actions"][0]["token"], actor_id="user:owner",
                                                  idempotency_key="select-" + ws)["response"]
    rid = response["response_id"]
    invoked = []
    def select(choice):
        invoked.append(choice["target_ref"]["id"])
        assert conversation.read_confirmed_action(rid)["status"] == "in_progress"
        if event == "effect_unknown":
            raise RuntimeError("interrupted owner callback")
        if event == "needs_input":
            return {"status": "input_required", "reason_code": "project_details_required",
                    "message": "Which pier should the dispatcher see first?"}
        return {"status": "dispatched", "attempt_id": "job.exact"}
    if event == "project_withdrawn":
        apps.clear()
    with _callback(turn, rid):
        first = conversation.handle_confirmed_action(rid, select)["outcome"]
        second = conversation.handle_confirmed_action(rid, select)["outcome"]
    assert first == second
    assert first["status"] == {"project_withdrawn": "rejected", "effect_unknown": "outcome_unknown",
                               "still_running": "dispatched", "needs_input": "input_required"}[event]
    assert invoked == ([] if event == "project_withdrawn" else ["pier"])
    if event == "needs_input":
        question = first["outcome"]["requested_input"]
        address = {"conversation_id": turn["conversation_id"], "webspace_id": ws, "owner": "skill:builder_skill"}
        followup = "message:" + uuid4().hex
        conversation_store.append_message(**address, thread_id=thread, channel_id="builder", role="user",
                                          text="Что от меня нужно?", payload={"id": followup})
        observed = conversation_store.read_topic_action_outcomes(followup, **address, thread_id=thread,
                    channel_id="builder", actor_id="user:owner", user_ref="user:owner", focus_ref="user:owner")
        assert turn_view(frame, run={"recent_actions": observed})["process"]["recent_actions"][0]["requested_input"] == question


@pytest.mark.parametrize(("session_status", "expected"), [
    ("queued", "dispatched"), ("awaiting_input", "input_required"), ("failed", "outcome_unknown")])
def test_workflow_receipt_identifies_a_wait_even_when_the_worker_task_is_still_known(session_status, expected):
    from adaos.sdk.builder.workflow import _decision_receipt
    result = {"invocation": {"command": {"command_id": "retry_automation"}, "invocation_id": "invocation.one",
                              "response_ref": {"id": "response.one"}},
              "session": {"status": session_status, "current_task_id": "task.one"}}
    assert _decision_receipt(result)["status"] == expected


@pytest.mark.parametrize("exact", [True, False])
def test_workflow_receipt_identifies_queued_model_free_finalization(exact):
    from adaos.sdk.builder.workflow import _decision_receipt
    result = {
        "ok": True, "status": "automation_recovery_queued", "model_started": False,
        "invocation": {"command": {"command_id": "retry_automation"}, "invocation_id": "invocation.one",
                       "response_ref": {"id": "response.one"}},
        "session": {"status": "commit_ready", "current_task_id": "task.validated",
                    "finalizing_task_id": "task.validated" if exact else "task.other"},
    }
    receipt = _decision_receipt(result)
    assert receipt["status"] == ("dispatched" if exact else "outcome_unknown")
    if exact:
        assert receipt["attempt_id"] == "task.validated"


def test_catalogue_search_reaches_older_projects_and_asks_about_duplicate_titles():
    def app(n, name):
        return SimpleNamespace(legacy_project_id=n, application_id="app-" + n, display={"title": name})
    portfolio = [app(f"a{i}", f"Редактор {i}") for i in range(50)] + [
        app("old", "Ледовый дозор"), app("island", "Маяк"), app("cape", "Маяк")]
    visible, addressed, ambiguous, total = dialogue_ingress.project_shortlist(portfolio, "Продолжай работу над «Маяк».")
    assert total == 53 and len(visible) == 32
    assert [row["project_ref"] for row in addressed] == ambiguous == ["project:island", "project:cape"]
    frame = dialogue_ingress.intake_frame("desk", "topic", visible, "ru", ambiguous=ambiguous, total=total)
    turn = {"projects": visible, "source_message_id": "msg"}
    reply = conversation.prepare_reply(_proposal(turn, frame, "builder.project.select", target="project:cape"))
    assert reply["disposition"] == "choose_project" and all(ref in reply["message"] for ref in ambiguous)
    assert "response_envelope" not in reply
    visible, addressed, ambiguous, _ = dialogue_ingress.project_shortlist(portfolio, "Второй, с мыса.",
                                                                         previous_answer=reply["message"])
    assert [r["project_ref"] for r in visible[:2]] == ["project:island", "project:cape"]
    assert addressed == visible[:2] and not ambiguous
    visible, addressed, _, _ = dialogue_ingress.project_shortlist(portfolio[:-1], "Второй.", previous_answer=reply["message"])
    assert [r["project_ref"] for r in addressed] == ["project:island"]
    assert all(r["project_ref"] != "project:cape" for r in visible)
    _, exact, _, _ = dialogue_ingress.project_shortlist([app("cape", "Берег"), app("cape-two", "Форт")],
                                                       "Открой (project:cape-two).")
    assert [r["project_ref"] for r in exact] == ["project:cape-two"]
    visible, addressed, ambiguous, _ = dialogue_ingress.project_shortlist(portfolio, "Открой project:cape")
    assert [p["project_ref"] for p in addressed] == ["project:cape"] and not ambiguous
    visible, addressed, _, _ = dialogue_ingress.project_shortlist(portfolio, "Посмотри «Ледовый дозор» как пример.")
    assert visible[0] == addressed[0] and visible[0]["project_ref"] == "project:old"


@pytest.mark.parametrize("channel", ["web", "telegram", "max"])
def test_confirmed_selection_restores_only_that_participants_topic(monkeypatch, channel):
    from adaos.services import conversation_links as links
    from adaos.services.dialog_runtime import transport_focus_scope
    from adaos.services.notifications import endpoints
    from adaos.services.policy.invocation import dialog_source_message_id
    ws, cid = "focus-" + uuid4().hex, "conv-" + uuid4().hex
    meta = {"io_type": channel, "hub_id": "hub", "bot_id": "bot", "user_id": "owner", "chat_id": "private",
            "transport_thread_id": "topic-a", "webspace_id": ws}
    actor = "user:owner" if channel == "web" else f"transport:{channel}:owner"
    focus = transport_focus_scope(ws, meta) or actor
    intake = links.builder_intake_thread(ws, focus)
    thread = "prompt-project:scenario:boats"
    endpoint = SimpleNamespace(personal_dialog_principal=lambda transport, route: "user:owner")
    monkeypatch.setattr(endpoints, "EndpointService", lambda: endpoint)
    projects = [{"project_ref": "project:pier", "name": "Причал"}]
    frame = dialogue_ingress.intake_frame(ws, intake, projects, "ru")
    turn = {"status": "ready", "scope": "projectless", "actor_ref": actor, "focus_ref": focus, "user_ref": "user:owner",
            "principal_route": meta, "webspace_id": ws, "projects": projects, "thread_id": intake, "conversation_id": cid,
            "source_message_id": "source:" + ws, "locale": "ru", "frame": frame}
    _, portfolio = _receiver(monkeypatch, turn, projects)
    monkeypatch.setattr(dialogue_ingress.compositions, "get", lambda project: {
        "components": {"owned": [{"role": "primary", "ref": "scenario:boats"}]}})
    monkeypatch.setattr(dialogue_ingress.compositions, "project_for_component", lambda ref: {"id": "pier", "primary_ref": ref})
    monkeypatch.setattr(conversation, "current_turn", lambda: turn)
    choice = _proposal(turn, frame, "builder.project.select", target="project:pier")
    envelope = conversation.prepare_reply(choice)["response_envelope"]
    action, = envelope["actions"]
    response = interactions.submit_response(envelope["interaction"]["interaction_id"], actor_id=actor,
        action_token=action["token"], expected_generation=0, idempotency_key="my-selection")["response"]
    def ordinary(event="next", sender=actor, route=meta, explicit=None):
        bound = transport_focus_scope(ws, route) or sender
        with verified_invocation(request_id=event, idempotency_key=event, webspace_id=ws, conversation_actor_id=sender,
                                 conversation_focus_ref=bound):
            return dialogue_ingress.route_thread(ws, cid, explicit, route), dialog_source_message_id(ws)
    assert ordinary()[0] == intake
    with _callback(turn, response["response_id"]):
        completed = conversation.select_confirmed_project(response["response_id"])
        assert completed["outcome"]["status"] == "succeeded"
        assert completed["outcome"]["outcome"]["destination_thread_id"] == thread
        assert conversation.select_confirmed_project(response["response_id"])["outcome"] == completed["outcome"]
    actual, source = ordinary()
    assert actual == thread
    assert ordinary(explicit="prompt-project:scenario:other")[0] == "prompt-project:scenario:other"
    assert ordinary(sender="user:another", route={"io_type": "web"})[0] != thread
    if channel != "web":
        assert ordinary(route={**meta, "transport_thread_id": "another-room"})[0] != thread
        endpoint.personal_dialog_principal = lambda transport, route: "user:replacement"
        assert ordinary()[0] != thread
        endpoint.personal_dialog_principal = lambda transport, route: "user:owner"
    account = {"conversation_id": cid, "webspace_id": ws, "owner": links.BUILDER_OWNER, "channel_id": "builder"}
    conversation_store.append_message(**account, thread_id=thread, role="user", text="Где мы?", payload={"id": source})
    assert ordinary(explicit=intake)[0] == thread
    observations = conversation_store.read_topic_action_outcomes(source, thread_id=thread, actor_id=actor,
        user_ref="user:owner", focus_ref=focus, **account)
    assert observations == [{"status": "succeeded", "operation": "builder.project.select", "receipt_ref": "project:pier"}]
    portfolio.clear()
    assert ordinary(event="after-withdrawal")[0] == intake
    assert ordinary(event="stale-link", explicit=thread)[0] == intake


def test_router_restores_the_confirmed_project_before_the_skill_is_dispatched(monkeypatch):
    from adaos.services import conversation_links as links
    from adaos.services.personalization_runtime import current_user_id
    from adaos.domain.personalization_access import ScopeRef, SubjectRef
    from adaos.services.policy.caller import verified_caller

    ctx = get_ctx()
    ws, cid = "desk-" + uuid4().hex, "builder"
    owner = "user:" + current_user_id(ctx)
    thread = "prompt-project:scenario:boats"
    project = "project:pier"
    monkeypatch.setattr(ctx.skill_ctx, "get", lambda: None)
    monkeypatch.setattr(dialogue_ingress.development_tickets, "_publisher_plans", lambda cap: SimpleNamespace(
        publisher_applications=lambda: [SimpleNamespace(legacy_project_id="pier")]))
    monkeypatch.setattr(dialogue_ingress.compositions, "get", lambda _: {"components": {"owned": [{"role": "primary", "ref": "scenario:boats"}]}})
    monkeypatch.setattr(dialogue_ingress.compositions, "project_for_component", lambda ref: {"id": "pier", "primary_ref": ref})
    def selection(**query):
        assert query["actor_id"] == query["user_ref"] == query["focus_ref"]
        return {"source_thread_id": links.builder_intake_thread(ws, query["actor_id"]), "thread_id": thread, "project_ref": project}
    monkeypatch.setattr(conversation_store, "last_confirmed_topic", selection)
    def route(actor):
        event = uuid4().hex
        with verified_invocation(request_id=event, idempotency_key=event, webspace_id=ws, conversation_actor_id=actor, conversation_focus_ref=actor):
            return dialogue_ingress.route_thread(ws, cid, thread, {})
    assert route(owner) == thread
    assert route("user:unrelated") == links.builder_intake_thread(ws, "user:unrelated")
    with verified_caller(SubjectRef("user", current_user_id(ctx)), ScopeRef("skill", "unrelated")):
        assert route(owner) == links.builder_intake_thread(ws, owner)


def test_switch_from_an_active_project_preserves_the_original_change_until_the_owner_receives_a_choice(workflow_project, monkeypatch):
    owner, _ = workflow_project
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: owner)
    frame = owner.interaction_frame("scenario", "recipes", locale="ru")
    ws, thread = "home", "prompt-project:scenario:recipes"
    targets = [{"project_ref": "project:pier", "name": "Причал"}]
    port = dialogue_ingress.intake_frame(ws, thread, targets, "ru", total=41)
    frame["actions"] += [{**row, "expected_generation": frame["generation"]} for row in port["actions"]]
    turn = {"status": "ready", "scope": "application", "application_id": "recipes", "project_ref": "scenario:recipes",
            "actor_ref": "user:owner", "webspace_id": ws, "thread_id": thread, "projects": targets, "portfolio_frame": port,
            "conversation_id": "chat:" + uuid4().hex, "source_message_id": "message:switch", "locale": "ru"}
    monkeypatch.setattr(conversation, "current_turn", lambda: turn)
    result = _proposal(turn, frame, "builder.project.select", target="project:pier")
    action, = conversation.prepare_reply(result)["response_envelope"]["actions"]
    assert action["command"] == "builder.project.select" and action["target_ref"]["id"] == "pier"
    assert owner.interaction_frame("scenario", "recipes")["generation"] == frame["generation"]
    turn["portfolio_frame"] = dialogue_ingress.intake_frame(ws, thread, [], "ru", total=40)
    assert conversation.prepare_reply(result)["disposition"] == "context_changed"
