import json
import threading

import pytest

from adaos.sdk.builder import conversation
from adaos.services.ai.tool_loop import prepare_toolset, run_tool_loop
from adaos.services.builder.conversation_turn import READ, TOOLSET, TurnTools, inspect_proposal, turn_view


FRAME = {"context": {"project_ref": "project:p", "secret": "excluded"},
         "generation": 3, "actions": [{"command": "builder.publication.begin", "risk": "publication",
                                       "expected_generation": 3, "token": "excluded"}]}


def act(kind="command", **changes):
    row = {"kind": kind, "command": "builder.publication.begin" if kind == "command" else None,
           "target_ref": "project:p", "reference_refs": [], "new_title": None, "review_id": None,
           "message": "Review the proposed operation", **changes}
    return json.dumps({"acts": [row]})


def test_authorized_read_is_bounded_and_projection_has_no_credentials():
    view = turn_view(FRAME, reviews=[{"review_id": "trial", "action_token": "excluded"}])
    tools = prepare_toolset({"id": TOOLSET, "view": view}, "skill:builder_skill")
    response = tools.execute(READ["name"], {"sections": ["actions", "reviews"]})
    assert response["context_digest"] == tools.digest and "excluded" not in json.dumps(response)
    with pytest.raises(ValueError):
        prepare_toolset({"id": TOOLSET, "view": view}, "skill:other")
    with pytest.raises(ValueError):
        turn_view(FRAME, projects=[{"name": "p"}] * 33)


def test_process_read_names_only_the_focused_project():
    current = {"project_ref": "project:p", "name": "Атлас К-208"}
    other = {"project_ref": "project:q", "name": "Another project"}

    def read(projects):
        tools = TurnTools(turn_view(FRAME, projects=projects))
        return tools.execute(READ["name"], {"sections": ["process"]})

    response = read([other, current])
    assert response["project"]["name"] == current["name"]
    assert "projects" not in response
    assert "name" not in read([other])["project"]
    assert "name" not in read([current, {**current, "name": "A different name"}])["project"]


def test_clock_generations_and_unknown_references_cannot_be_promoted():
    classify = lambda view, text: inspect_proposal(text, TurnTools(view))["acts"][0]["disposition"]
    assert classify(turn_view(FRAME), act()) == "confirmation_required"
    assert classify(turn_view({**FRAME, "generation": 4}), act()) == "action_unavailable"
    assert classify(turn_view(FRAME), act(target_ref="project:foreign")) == "clarification_required"
    assert classify(turn_view(FRAME), act(command="invented")) == "action_unavailable"
    review = {"review_id": "trial", "project_ref": "project:p", "generation": 2, "status": "awaiting_input"}
    reply = act("review", review_id="trial")
    assert classify(turn_view(FRAME, reviews=[review]), reply) == "present_review"
    assert classify(turn_view(FRAME, reviews=[review, {**review, "review_id": "other"}]), reply) == "clarification_required"
    assert classify(turn_view(FRAME, reviews=[review], reply_to={"reply_review_id": "trial",
                                                                 "reply_review_generation": 1}), reply) == "review_superseded"
    assert classify(turn_view(FRAME, reviews=[{**review, "status": "superseded"}]), reply) == "clarification_required"

    tools = TurnTools(turn_view(FRAME, reviews=[review, {**review, "review_id": "other"}]))
    original = act("review", target_ref="trial", review_id="trial", message="You have accepted the Trial.")
    row, = inspect_proposal(original, tools, locale="ru")["acts"]
    assert row["act"]["kind"] == "clarify" and row["act"]["review_id"] is None
    assert row["act"]["message"] == "Выберите вопрос, на который отвечаете."
    assert [r["review_id"] for r in row["choices"]] == ["trial", "other"]
    question, = inspect_proposal(act("clarify"), tools)["acts"]
    assert question["choices"] == row["choices"]


def test_read_only_plan_edits_do_not_expire_an_unrelated_workflow_choice():
    track = {"track": "maintenance", "revision": 0, "draft_cards": [], "iterations": []}
    old = TurnTools(turn_view(FRAME, run={"planning": [track]}))
    revised = TurnTools(turn_view(FRAME, run={"planning": [{**track, "revision": 1, "draft_goal": "Verify the fix"}]}))
    assert old.digest != revised.digest
    assert old.decision_digest == revised.decision_digest


def test_identically_named_commands_cannot_select_an_arbitrary_operation():
    action = FRAME["actions"][0]
    tools = TurnTools(turn_view({**FRAME, "actions": [
        {**action, "target_ref": "candidate:a"}, {**action, "target_ref": "candidate:b"}]}))
    result, = inspect_proposal(act(message="Publication has started."), tools)["acts"]
    assert result["disposition"] == "action_unavailable" and result["binding"] is None
    assert result["act"]["message"] == "Read the current process status and available actions."


def test_current_work_and_an_addressed_review_keep_their_own_references():
    current = {"review_id": "trial:a", "project_ref": "project:p", "generation": 2, "status": "awaiting_input"}
    run = {"run_id": "run:p", "status": "paused", "checkpoint": "cp:7", "last_result": "CHECK-20"}
    tools = TurnTools(turn_view(FRAME, run=run, reviews=[current, {**current, "review_id": "trial:b"}],
                                reply_to={"reply_review_id": "trial:a", "reply_review_generation": 2}))
    assert tools.execute(READ["name"], {"sections": ["reviews"]})["addressed_review"] == current
    result = inspect_proposal(act("explain", target_ref="run:p"), tools)
    assert result["observed_run"] == run and result["acts"][0]["act"]["target_ref"] == "project:p"
    review, = inspect_proposal(act("review", target_ref="trial:a", review_id="trial:a"), tools)["acts"]
    assert review["disposition"] == "present_review" and review["binding"]["generation"] == 2
    plan, = inspect_proposal(act("plan", message="I started the work."), tools)["acts"]
    assert plan["act"]["message"] == "The proposed plan is ready to review."
    assert plan["proposal"] == {"text": "I started the work."} and plan["binding"] is None


def test_model_cannot_pick_between_two_owner_matches():
    rows = [{"project_ref": "project:p", "name": "Beacon East"}, {"project_ref": "project:q", "name": "Beacon West"}]
    selection = act("select")
    for matches, expected in (([], "clarification_required"), (["project:p"], "planning_proposal"),
                              (["project:p", "project:q"], "clarification_required")):
        tools = TurnTools(turn_view({}, projects=rows, project_matches=matches))
        assert inspect_proposal(selection, tools)["acts"][0]["disposition"] == expected


def test_publisher_mcp_read_uses_primary_component_and_filtered_frame(monkeypatch):
    from types import SimpleNamespace
    from adaos.sdk import development_tickets
    from adaos.sdk.builder import workflow
    from adaos.sdk.developer import compositions
    from adaos.services.root_mcp import applications_plane

    def lookup(app_id):
        assert app_id == "owned"
        return SimpleNamespace(application_id=app_id, legacy_project_id="owner-source", revision=7,
                               display={"title": "Atlas", "summary": "Summarises maps.", "private_note": "excluded"})
    monkeypatch.setattr(development_tickets, "_publisher_plans",
                        lambda capability: SimpleNamespace(publisher_application=lookup, publisher_applications=lambda: [lookup("owned")],
                                                           conversation_tracks=lambda _: []))
    monkeypatch.setattr(compositions, "get", lambda project: {"components": {"owned": [
        {"role": "dependency", "ref": "skill:unrelated"}, {"role": "primary", "ref": "scenario:primary"}]}})
    def frame(kind, identity, locale):
        assert (kind, identity, locale) == ("scenario", "primary", "ru")
        return {**FRAME, "context": {**FRAME["context"], "project_ref": "scenario:primary"}}
    monkeypatch.setattr(workflow, "get_interaction_frame", frame)
    result = applications_plane.handlers()["applications.development.conversation_context"](
        {"application_id": "owned", "locale": "ru"}, dry_run=True)
    assert result["project_id"] == "owner-source" and result["view"]["project"]["generation"] == 3
    tools = TurnTools(result["view"])
    assert result["context_digest"] == tools.digest
    assert tools.execute(READ["name"], {"sections": ["project"]})["project"]["name"] == "Atlas"
    assert result["evidence"] == [{"project_ref": "scenario:primary", "source_ref": "application:owned",
                                   "revision": "7", "summary": "Summarises maps."}]
    assert "excluded" not in json.dumps(result)


def test_publisher_read_correlates_task_checkpoint_dependency_and_visible_trial(monkeypatch):
    from types import SimpleNamespace
    from adaos.services.builder import dialogue_observation
    from adaos.services.builder.automation import BuilderAutomationService
    from adaos.services.component_updates import ComponentUpdateService
    from adaos.sdk import access
    from adaos.sdk.data import pending_actions

    app = SimpleNamespace(application_id="atlas", legacy_project_id="atlas-src", display={"title": "Atlas"}, revision=7)
    other = SimpleNamespace(application_id="maps", legacy_project_id="maps-src",
                            display={"title": "Maps", "summary": "A reference map."}, revision=3)
    ticket = {"owner_area": "core", "revision": 2, "summary": "Export the missing contract", "status": "accepted"}
    plans = SimpleNamespace(state_dir=None, publisher_applications=lambda: [other, app], tickets=SimpleNamespace(get_ticket=lambda key: ticket),
                            conversation_tracks=lambda _: [])
    frame = {"generation": 4, "context": {"project_ref": "scenario:atlas", "change_ref": "change:one"},
             "status": {"workflow_state": "automation_waiting", "reason": "generic source message"}}
    ready = {"task_id": "t1", "outcome": "waiting_for_core", "core_ticket_ids": ["dt.core"],
             "vcs_checkpoints": [{"kind": "scenarios", "name": "atlas", "ok": True, "commit": "abc"}]}
    session = {"object_type": "scenario", "object_id": "atlas", "change_set_id": "one",
               "current_task_id": "t1", "status": "waiting_for_core", "completion_readiness": ready}
    monkeypatch.setattr(BuilderAutomationService, "from_context", lambda: SimpleNamespace(get_session=lambda *_: session))
    def observe():
        return dialogue_observation.observe(plans, app, frame, "scenario", "atlas")
    observation = observe()
    view = observation["view"]
    assert view["process"]["run_id"] == "t1" and view["process"]["checkpoint"] == "abc"
    assert view["process"]["status"] == "waiting_for_core" and "dt.core" in view["process"]["reason"]
    assert "Export the missing contract" in view["process"]["last_result"]
    assert [row["project_ref"] for row in view["projects"]] == ["scenario:atlas", "project:maps-src"]
    assert [row["source_ref"] for row in observation["evidence"]] == ["dt.core", "application:maps"]
    session["current_task_id"] = "t2"
    assert "last_result" not in observe()["view"]["process"] and "dt.core" not in str(observe()["evidence"])
    session.update(current_task_id="t1", change_set_id="previous")
    assert "run_id" not in observe()["view"]["process"]
    session.update(status="completed", change_set_id="one")
    ready.update(outcome="completed", core_ticket_ids=[], aprobation={"trial": {"status": "trial", "candidate_id": "c1"}})
    monkeypatch.setattr(access, "caller", lambda: {"kind": "user", "id": "owner"})
    review = {"application_id": "atlas", "change_set_id": "one", "notice_id": "cupdate." + "a" * 26, "title": "Atlas", "version": "2",
              "target": {"webspace_id": "desk", "subnet_id": "sn_atlas", "zone": "ru", "scenario_id": "atlas"}}
    def reviews(self, app_id, *, reviewer_ref, candidate_id, change_set_id):
        assert (app_id, reviewer_ref, candidate_id, change_set_id) == ("atlas", "user:owner", "c1", "one")
        return [review] if review["change_set_id"] == change_set_id else []
    monkeypatch.setattr(ComponentUpdateService, "conversation_reviews", reviews)
    def decision(**kwargs):
        assert kwargs["owners"] == ["core:builder-review"] and kwargs["conversation_id"] == "builder-review:" + review["notice_id"]
        return {"items": [{"interaction_id": "d1", "generation": 6, "status": "awaiting_input", "prompt": "Review"},
                          {"interaction_id": "old", "generation": 5, "status": "completed", "prompt": "Obsolete"}]}
    monkeypatch.setattr(pending_actions, "list_pending_interactions", decision)
    assert observe()["view"]["reviews"] == [{"review_id": "d1", "generation": 6, "project_ref": "scenario:atlas",
                                             "prompt": "Atlas 2\nReview", "status": "awaiting_input", "version": "2", "webspace_id": "desk"}]
    review["change_set_id"] = "old"
    assert observe()["view"]["reviews"] == []


def test_personal_transport_runs_same_scoped_read_and_never_uses_root(monkeypatch):
    from adaos.sdk import ai
    from adaos.sdk.developer import prompt_context
    from adaos.sdk.llm import llm_client
    from adaos.services.ai.chatgpt import AccountError

    calls = []
    class Personal:
        def stream(self, model, inputs, instructions, cancelled, **options):
            assert model == "test" and options["expected_binding"] == "account"
            calls.append(inputs)
            if len(calls) == 1:
                options["on_output_items"]([{"type": "function_call", "name": READ["name"], "call_id": "c1",
                                            "arguments": json.dumps({"sections": ["actions"]})}])
            else:
                assert json.loads(inputs[-2]["output"])["actions"][0]["command"] == "builder.publication.begin"
                yield act()
    def stream(**options):
        tools = prepare_toolset(options["toolset"], "skill:builder_skill")
        yield run_tool_loop(Personal(), options, threading.Event(), tools, on_usage=lambda _: None, on_telemetry=lambda _: None)
    monkeypatch.setattr(prompt_context, "get", lambda *_: {"builder_llm_model": "test", "llm_profile": {
        "resource_ref": ai.RESOURCE_REF, "binding_ref": "account", "subscription_output_policy": "provider_default"}})
    monkeypatch.setattr(llm_client, "send_response", lambda *a, **k: pytest.fail("Unexpected API call"))
    monkeypatch.setattr(ai, "stream", stream)
    args = {"frame": FRAME, "project": ("scenario", "p"), "request_id": "turn-1"}
    result = conversation.interpret_turn("Publish it", **args)
    assert len(calls) == 2 and result["transport"] == "personal" and result["effects"] == []
    assert result["acts"][0]["disposition"] == "confirmation_required"
    def disconnected(**kwargs):
        raise AccountError("ai_connection_changed")
    monkeypatch.setattr(ai, "stream", disconnected)
    with pytest.raises(AccountError, match="connection_changed"):
        conversation.interpret_turn("Publish it", **args)
