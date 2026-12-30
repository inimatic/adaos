import json
import threading

import pytest
from jsonschema import Draft202012Validator

from adaos.sdk import ai
from adaos.sdk.builder import conversation
from adaos.sdk.developer import prompt_context
from adaos.sdk.llm import llm_client
from adaos.services.ai.contracts import operation_schemas
from adaos.services.ai.tool_loop import prepare_toolset, run_tool_loop
from adaos.services.builder import dialogue
from adaos.services.builder.conversation_turn import turn_view


FRAME = {"context": {"project_ref": "project:p", "track": "development", "revision": "ui2"}, "generation": 5,
         "actions": [{"command": "custom.ship", "label": "Ship", "target_ref": "change:c",
                      "expected_generation": 5, "risk": "publication"}]}
HISTORY = {"available": False, "messages": []}
FACT = {"project_ref": "project:q", "revision": "ui1", "source_ref": "check:rotation", "summary": "Use R42."}
PROJECTS = [{"project_ref": "project:q", "name": "Reference"}]


def test_trial_status_is_rendered_from_the_actual_selected_edition():
    from adaos.sdk import navigation

    digest = "sha256:" + "c" * 64
    notice = "cupdate." + "e" * 26
    url = navigation.build_url(navigation.webspace_destination(zone="ru", subnet_id="sn_test", webspace_id="desk",
        space_kind="workspace", expected_scenario_id="recipe", trial_review_id=notice))
    application = {"application_id": "recipes", "webspace_id": "desk", "selected": True, "selected_version": "1.3",
                   "selected_source": "local_trial", "selected_edition": "private_beta", "selected_release_digest": digest,
                   "admission": "admitted", "installed_stable_version": "1.1", "selected_review_notice_id": notice,
                   "selected_open_url": url}
    operation = {"operation_id": "op.1", "status": "succeeded", "release_digest": digest,
                 "webspace_id": "desk", "permission_decision": True}
    def tools():
        return dialogue.DialogueTools(turn_view(FRAME, run={"application": application, "trial_operation": operation}), HISTORY)
    current = tools()
    status = current.execute(dialogue.READ["name"], {"sections": ["process"]})["process"]["trial_status"]
    assert status["edition"] == "private_beta" and status["answer_with"] == "current_trial_status"
    assert status["permission_approved"] is True
    reply = json.dumps({"reply": "Beta has not been prepared", "proposals": [], "observation_ref": status["answer_with"]})
    result = dialogue.inspect_reply(reply, current, locale="ru")
    assert "Private Beta 1.3" in result["message"] and "Stable — 1.1" in result["message"]
    assert url in result["message"] and "Beta has not" not in result["message"]
    assert result["observation_kind"] == "trial_status" and result["proposals"] == []
    operation["release_digest"] = "different"
    assert tools().trial_status["permission_approved"] is False
    assert tools().trial_status["observation_ref"] != status["observation_ref"]
    application["admission"] = "expired"
    assert not tools().trial_status


@pytest.mark.parametrize("selection_changed", [False, True])
def test_trial_status_rechecks_the_same_runtime_after_model_answer(monkeypatch, selection_changed):
    from adaos.sdk.builder import applications

    app = {"webspace_id": "desktop", "selected": True, "selected_version": "2", "selected_source": "local_trial",
           "selected_edition": "private_beta", "selected_release_digest": "r2", "admission": "admitted"}
    def observe(*_):
        return {"context_digest": "observed", "view": turn_view(FRAME, run={"application": app})}
    def answer(*_, **kwargs):
        status = dialogue.trial_status(kwargs["frame"]["context"], kwargs["run"])
        if selection_changed:
            app.update(selected_version="3", selected_release_digest="r3")
        return {"observation_ref": status["observation_ref"], "observation_kind": "trial_status",
                "message": "Private Beta 2", "effects": [], "proposals": []}
    monkeypatch.setattr(applications, "get_conversation_context", observe)
    monkeypatch.setattr(conversation, "respond", answer)
    result = conversation.respond_in_application("What is running?", application_id="p", request_id="message", locale="en")
    assert bool(result.get("observation_ref")) == (not selection_changed)
    assert (result.get("disposition") == "context_changed") == selection_changed


def test_current_submission_can_answer_from_the_receipt_and_expires_when_the_revision_changes():
    frame = {"context": {"project_ref": "project:p", "change_ref": "change:c", "prototype_revision": "001"},
             "status": {"phase": "prototype", "prototype_review": "scaffold_only"}, "generation": 4,
             "actions": [{"command": op} for op in ("builder.prototype.edit", "builder.preview.link", "builder.preview.prototype")]}
    actions = [{"operation": "builder.prototype.edit", "status": "dispatched", "attempt_id": "job.port",
                "change_ref": "change:c", "base_revision": "001"}]
    def scoped_tools():
        return dialogue.DialogueTools(turn_view(frame, run={"recent_actions": actions}), HISTORY)
    tools = scoped_tools()
    view = tools.execute(dialogue.READ["name"], {"sections": ["actions", "process"]})
    assert [a["command"] for a in view["actions"]] == ["builder.prototype.edit"]
    fact = view["process"]["prototype_submission"]
    assert not view["process"]["prototype_artifact"]["reviewable_prototype_exists"]
    schema = tools.reply_format()["format"]["schema"]
    assert schema["properties"]["observation_ref"]["enum"] == [None, fact["answer_with"]]
    proposed = json.dumps({"reply": "Готово", "observation_ref": fact["observation_ref"], "proposals": []})
    result = dialogue.inspect_reply(proposed, tools, locale="ru")
    assert "job.port" in result["message"] and "начальная заготовка" in result["message"]
    assert "Готово" not in result["message"] and result["effects"] == result["proposals"] == []
    current_answer = json.dumps({"reply": "Готово", "observation_ref": fact["answer_with"], "proposals": []})
    assert dialogue.inspect_reply(current_answer, tools, locale="ru") == result
    for key, value in (("change_ref", "change:another"), ("prototype_revision", "002")):
        before = frame["context"][key]
        frame["context"][key] = value
        fresh = scoped_tools()
        assert not fresh.prototype_submission
        assert fresh.reply_format()["format"]["schema"]["properties"]["observation_ref"]["enum"] == [None]
        assert dialogue.inspect_reply(proposed, fresh, locale="ru")["disposition"] == "context_changed"
        frame["context"][key] = before


@pytest.mark.parametrize("native", [False, True])
def test_terminal_prototype_edit_replaces_a_submission_fact_only_in_its_current_topic(monkeypatch, tmp_path, native):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from adaos.services.builder.generation_journals import GenerationJournals
    from adaos.services.builder.workflow import BuilderWorkflowService

    project = "scenario:checklist"
    thread = "prompt-project:" + project
    focus = {"project_ref": project, "change_ref": "change:checked", "prototype_revision": "001"}
    action = {"operation": "builder.prototype.edit", "status": "dispatched", "attempt_id": "ai-checked",
              "change_ref": "change:checked", "base_revision": "001"}
    workflow = SimpleNamespace(state_dir=tmp_path / "state", project_root=lambda kind, identity: tmp_path)
    if native:
        journals = GenerationJournals(workflow)
        assert journals.find(project) is None
        assert not journals.root.exists()
        journal = journals.resolve(journals.prepare(project)["journal_ref"])
    else:
        journal = tmp_path / "llm_jobs"
        journal.mkdir()
    result = journal / "ai-checked.json"
    owner_result = {"schema": "adaos.builder.llm_job_result.v1", "scenario_id": "checklist", "job_id": "ai-checked",
                    "status": "failed", "finished_at": "2026-12-13T21:14:08Z", "detail": "PrototypeResourceConflict"}

    def authorize(feature, *, effect):
        assert effect == "observe"
        return nullcontext()

    monkeypatch.setattr("adaos.sdk.core.authoring._authoring_context", authorize)
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: workflow)

    assert dialogue.observe_prototype_edit_failure(focus, [action], thread) is None
    result.write_text(json.dumps({**owner_result, "scenario_id": "another"}), encoding="utf-8")
    assert dialogue.observe_prototype_edit_failure(focus, [action], thread) is None
    result.write_text(json.dumps(owner_result), encoding="utf-8")
    attempt = dialogue.observe_prototype_edit_failure(focus, [action], thread)
    assert attempt["status"] == "failed" and attempt["detail"] == "PrototypeResourceConflict"
    preflight_rejection = {**action, "status": "rejected", "attempt_id": None,
                           "reason_code": "prototype_baseline_rejected_before_provider"}
    assert dialogue.observe_prototype_edit_failure(focus, [preflight_rejection, action], thread) == attempt
    unresolved = {**preflight_rejection, "status": "outcome_unknown", "reason_code": "inspect_builder_owner_receipt"}
    assert dialogue.observe_prototype_edit_failure(focus, [unresolved, action], thread) is None
    launch = {**action, "operation": "builder.change.plan_and_start", "execution_operation": "builder.prototype.edit"}
    assert dialogue.observe_prototype_edit_failure(focus, [launch], thread) == attempt
    assert dialogue.prototype_submission(focus, {"recent_actions": [action], "prototype_attempt": attempt}) is None
    assert dialogue.observe_prototype_edit_failure({**focus, "prototype_revision": "002"}, [action], thread) is None
    assert dialogue.observe_prototype_edit_failure(focus, [action], "prompt-project:scenario:another") is None


def test_model_can_copy_a_project_offer_without_reconstructing_the_review_target():
    tools = dialogue.DialogueTools(turn_view(FRAME), HISTORY)
    offered, = tools.execute(dialogue.READ["name"], {"sections": ["actions"]})["actions"]
    proposal = {"operation": offered["command"], "target_ref": offered["offer_ref"], "generation": 0,
                "review_id": None, "input_text": None}
    encoded = json.dumps({"reply": "Review this decision", "proposals": [proposal]})
    row, = dialogue.inspect_reply(encoded, tools)["proposals"]
    assert row["binding"]["target_ref"] == "change:c" and row["binding"]["expected_generation"] == 5
    for different in ({**FRAME, "context": {"project_ref": "project:q"}},
                      {**FRAME, "generation": 6, "actions": [{**FRAME["actions"][0], "expected_generation": 6}]}):
        assert not dialogue.inspect_reply(encoded, dialogue.DialogueTools(turn_view(different), HISTORY))["proposals"]


def test_prototype_edit_keeps_the_complete_reviewed_plan():
    plan = "Keep the existing navigation and test the requested behavior.\n" * 45
    assert 2000 < len(plan) <= dialogue.DIALOGUE_TEXT_LIMIT
    for command in ("builder.prototype.edit", "custom.ship"):
        frame = {**FRAME, "actions": [{**FRAME["actions"][0], "command": command}]}
        tools = dialogue.DialogueTools(turn_view(frame), HISTORY)
        offered, = tools.execute(dialogue.READ["name"], {"sections": ["actions"]})["actions"]
        response = json.dumps({"reply": "Review these changes", "proposals": [{
            "operation": command, "target_ref": offered["offer_ref"], "generation": 0,
            "review_id": None, "input_text": plan,
        }]})
        proposals = dialogue.inspect_reply(response, tools)["proposals"]
        if command == "builder.prototype.edit":
            row, = proposals
            assert row["input_text"] == plan
        else:
            assert proposals == []


def test_discussion_budget_does_not_block_an_ordinary_prototype_dialogue():
    discussion = {"revision": 1, "items": [], "source_message_ids": [], "max_tokens": 512000, "source_id": "m.author",
                  "sources": {"complete": False, "messages": [
                      {"id": f"m.context.{index}", "text": "a" * 3800} for index in range(7)
                  ]}}
    frame = {**FRAME, "status": {"requirements": [
        {"issue_id": str(index), "title": "é" * 240, "acceptance": "é" * 900} for index in range(8)
    ]}}
    view = turn_view(frame, run={"discussion": discussion, "recent_actions": [
        {"operation": "builder.prototype.edit", "requested_input": "é" * 1000} for _ in range(3)
    ]})
    assert len(json.dumps(view, ensure_ascii=False).encode()) > 48 * 1024

    tools = dialogue.DialogueTools(view, HISTORY)
    overview = tools.execute(dialogue.READ["name"], {"sections": ["actions"]})
    assert "discussion" not in overview and overview["actions"]
    full = tools.execute(dialogue.READ["name"], {"sections": ["discussion"]})
    assert full["discussion"] == discussion


def test_owner_recovery_evidence_survives_bounded_dialogue_projection_and_offer_binding():
    from adaos.services.builder.dialogue_observation import _recorded_run

    task = "task.validated"
    session = {"status": "failed", "current_task_id": task,
               "last_failure": {"stage": "forge_checkpoint"},
               "completion_readiness": {"task_id": task, "stage": "forge_checkpoint", "ok": False}}
    run = _recorded_run(session, task)
    assert run["failure_stage"] == "forge_checkpoint"
    recovery = {"task_id": task, "command": "retry_automation", "operation": "builder.implementation.iterate",
                "recovery_command": "reconcile_checkpoint", "model_policy": "forbid",
                "failed_stage": "forge_checkpoint", "write_outcome": "not_started", "confirmation_required": True}
    run["recovery"] = recovery
    frame = {**FRAME, "context": {"project_ref": "project:p", "change_ref": "change:c"},
             "actions": [{"command": "builder.implementation.iterate", "workflow_command": "retry_automation",
                          "label": "Resume retained checkpoint", "target_ref": "change:c", "risk": "isolated_write",
                          "expected_generation": 5, "model_policy": "forbid",
                          "recovery_task_id": task, "recovery_command": "reconcile_checkpoint"}]}
    tools = dialogue.DialogueTools(turn_view(frame, run=run), HISTORY)
    observed = tools.execute(dialogue.READ["name"], {"sections": ["process", "actions"]})
    assert observed["process"]["recovery"] == recovery
    action, = observed["actions"]
    result = dialogue.inspect_reply(json.dumps({"reply": "Continue saved result", "proposals": [{
        "operation": action["command"], "target_ref": action["offer_ref"], "generation": 0,
        "review_id": None, "input_text": None}]}), tools)
    assert result["proposals"][0]["binding"]["recovery_task_id"] == task
    assert result["proposals"][0]["binding"]["model_policy"] == "forbid"
    session["completion_readiness"]["task_id"] = "task.older"
    assert "failure_stage" not in _recorded_run(session, task)


def test_current_worker_observation_survives_a_heartbeat_without_reusing_an_old_failure():
    from adaos.services.builder.dialogue_observation import _recorded_run
    from adaos.services.builder.conversation_turn import TurnTools

    session = {"status": "tests_running", "progress": {"task_id": "task.2", "stage": "packaged_tests",
               "updated_at": "2026-12-07T12:00:00Z"},
               "last_failure": {"task_id": "task.1", "stage": "draft", "failure_class": "application_failure"}}
    def observed():
        return TurnTools(turn_view(FRAME, run=_recorded_run(session, "task.2")))
    first = observed()
    session["progress"]["updated_at"] = "2026-12-07T12:00:10Z"
    second = observed()
    assert first.view["process"]["stage"] == "packaged_tests"
    assert second.digest != first.digest and second.decision_digest == first.decision_digest
    session["status"] = "failed"
    assert observed().decision_digest != second.decision_digest
    assert "failure_stage" not in observed().view["process"]
    session["last_failure"].update(task_id="task.2", stage="package", retryable=True)
    assert observed().view["process"]["failure_stage"] == "package"
    assert observed().view["process"]["retryable"] is True


def test_browser_check_in_chat_uses_the_same_task_and_excludes_private_network_details():
    from adaos.services.builder.dialogue_observation import _recorded_run

    receipt = {"schema": "adaos.builder.browser_feedback_receipt.v1", "task_id": "task.2",
               "status": "failed", "runtime_url": "http://127.0.0.1:8000", "source": {
                   "digest": "fixture-source", "expected_materialization": {"revision": "ui-7"}},
               "fault_attribution": {"classification": "insufficient_evidence"}, "report": {
                   "source_digest": "fixture-source", "samples": [
                       {"layout": "wide", "checks": ["opened"], "observed_materialization": {"revision": "ui-7"}},
                       {"layout": "compact", "checks": [], "request_failures": [
                           {"url": "http://127.0.0.1:8000/private?opaque=1", "error": "net::ERR_CONNECTION_REFUSED"},
                           {"url": "http://other.invalid/private", "error": "net::ERR_CONNECTION_REFUSED"}]}]}}
    session = {"status": "failed", "completion_readiness": {"task_id": "task.2", "browser_feedback": receipt}}
    def observed():
        return dialogue.DialogueTools(turn_view(FRAME, run=_recorded_run(session, "task.2")), HISTORY).view["process"]
    check = observed()["browser_verification"]
    assert check == {"status": "failed", "attribution": "insufficient_evidence", "viewports": [
        {"layout": "wide", "recorded_checks": 1, "target_observed": True},
        {"layout": "compact", "recorded_checks": 0, "target_observed": False, "runtime_connection_refusals": 1}]}
    receipt["report"]["source_digest"] = "previous-source"
    assert "viewports" not in observed()["browser_verification"]
    receipt["task_id"] = "task.earlier"
    assert "browser_verification" not in observed()


def test_isolated_worker_receives_named_sdk_contracts_and_only_missing_scoped_discovery():
    from adaos.services import skill_factory_worker as worker

    checks = ["Call adaos.sdk.builder.conversation.respond_in_application and prompt_context.set_preferences.",
              "Use adaos.sdk.continuations.get for this checkpoint."]
    bundle = worker._implementation_sdk_contract_bundle(checks)
    names = {row["name"]: row["signature"] for row in bundle["contracts"]}
    assert set(bundle["response_contracts"]["builder_dialogue"]["methods"]) <= names.keys()
    assert set(bundle["response_contracts"]["builder_dialogue"]["owner_methods"]) <= names.keys()
    assert "review_operation_id" in names["adaos.sdk.builder.preview.navigation_link"]
    assert "response" in names["adaos.sdk.builder.workflow.invoke_interaction_response"]
    assert "inherit_llm_model" in names["adaos.sdk.developer.prompt_context.set_preferences"]
    assert "request_id" in names["adaos.sdk.builder.conversation.respond"]
    assert "key" in names["adaos.sdk.continuations.get"]
    assert "builder_dialogue" not in worker._implementation_sdk_contract_bundle()["response_contracts"]
    assert bundle["authority"]["content_digest"] == worker._implementation_sdk_contract_bundle(checks)["authority"]["content_digest"]
    assignment = {"mcp": {"scope": ["read_requirements", "read_development_tickets"]},
                  "realize_request": {"artifacts": {"repair_hints": {"acceptance_checks": checks}}}}
    route = {"enabled": True, "url": "http://localhost/mcp",
             "enabled_tools": ["get_dev_ticket", "search_descriptors", "get_descriptor_item", "runtime_log"]}
    prefetched = {"details": [{"item_id": "unrelated"}]}
    selected = worker._model_root_mcp_profile(assignment, route, descriptor_working_set=prefetched)
    assert set(selected["enabled_tools"]) == {"get_dev_ticket", "search_descriptors", "get_descriptor_item"}
    denied = worker._model_root_mcp_profile(assignment, {**route, "disabled_tools": ["search_descriptors"]},
                                            descriptor_working_set=prefetched)
    assert "search_descriptors" not in denied["enabled_tools"]
    complete = {"details": [{"item_id": name} for name in names]}
    assert worker._model_root_mcp_profile(assignment, route, descriptor_working_set=complete)["enabled_tools"] == ["get_dev_ticket"]


def test_history_is_limited_to_predecessors_in_one_verified_thread():
    rows = [{"id": str(i), "role": "user", "text": str(i)} for i in range(10)]
    rows += [{"id": "m.builder.accepted.1", "role": "hub", "text": "ack"},
             {"role": "system", "text": "instructions"}, {"id": "11", "role": "hub", "text": "last answer"},
             {"id": "current"}, {"id": "later", "role": "user", "text": "future"}]
    packet = {"conversation_id": "c", "thread_id": "t", "messages": rows}
    def previous(**overrides):
        return dialogue.previous_exchange(packet, **{"conversation_id": "c", "thread_id": "t",
                                                     "source_id": "current", **overrides})
    assert previous()["messages"] == [*({"role": "user", "text": str(i)} for i in range(5, 10)),
                                      {"role": "assistant", "text": "last answer"}]
    for missing in ({"thread_id": None}, {"thread_id": "other"}, {"conversation_id": "else"}, {"source_id": "unknown"}):
        assert previous(**missing) == HISTORY


def test_open_dialogue_exposes_only_offered_operations_and_bound_references():
    tools = dialogue.DialogueTools(turn_view(FRAME, projects=PROJECTS), HISTORY, [FACT])
    assert tools.execute("read_builder_context", {"sections": ["project"]})["project"]["revision"] == "ui2"
    assert tools.execute("read_builder_evidence", {"project_ref": "project:private"})["facts"] == []
    with pytest.raises(ValueError):
        dialogue.DialogueTools(turn_view(FRAME), HISTORY, [FACT])
    with pytest.raises(ValueError):
        dialogue.DialogueTools(turn_view(FRAME), HISTORY, [{**FACT, "project_ref": []}])
    empty = dialogue.DialogueTools(turn_view({}), HISTORY).execute("read_builder_context", {"sections": ["project"]})
    assert "unknown" in empty["portfolio_observation"]
    proposal = {"operation": "custom.ship", "generation": 5, "target_ref": "change:c", "review_id": None, "input_text": None}
    def check(proposals):
        return dialogue.inspect_reply(json.dumps({"reply": "Already shipped", "proposals": proposals}), tools)
    original = check([proposal])
    assert original["effects"] == [] and original["proposals"][0]["disposition"] == "confirmation_required"
    assert "Already shipped" not in original["message"] and "Ship" in original["message"]
    assert check([proposal, proposal])["proposals"] == []
    for bad in ({"generation": 4}, {"operation": "custom.forged"}, {"target_ref": "project:q"}):
        result = check([proposal, {**proposal, **bad}])
        assert result["disposition"] == "context_changed" and result["proposals"] == []


def test_free_yes_cannot_resolve_an_ambiguous_or_superseded_decision():
    review = {"project_ref": "project:p", "generation": 8, "status": "awaiting_input", "review_id": "r1", "prompt": "Trial?"}
    reviews = [review, {**review, "review_id": "r2", "prompt": "Publish?"}]
    output = json.dumps({"reply": "Approved", "proposals": [
        {"operation": "show_review", "generation": 8, "target_ref": "project:p", "review_id": "r1", "input_text": None}]})
    def check(reply):
        tools = dialogue.DialogueTools(turn_view(FRAME, reviews=reviews, reply_to=reply), HISTORY)
        return dialogue.inspect_reply(output, tools)
    assert len(check(None)["choices"]) == 2 and not check(None)["proposals"]
    assert check({"reply_review_id": "r1", "reply_review_generation": 7})["disposition"] == "context_changed"
    result = check({"reply_review_id": "r1", "reply_review_generation": 8})
    assert result["proposals"][0]["disposition"] == "present_review" and result["effects"] == []


@pytest.mark.parametrize("kind", ["answer", "proposal", "superseded"])
def test_publisher_entry_uses_actual_model_target_and_rechecks_action_after_inference(monkeypatch, kind):
    from adaos.sdk.builder import applications
    reads = []
    def observe(application_id, locale):
        assert (application_id, locale) == ("owned", "ru")
        reads.append(application_id)
        return {"context_digest": "old" if len(reads) == 1 or kind != "superseded" else "new",
                "evidence": [{"project_ref": "project:p", "source_ref": "application:p", "revision": "7", "summary": "Maps"}],
                "view": turn_view({**FRAME, "context": {"project_ref": "scenario:primary"}}, projects=PROJECTS)}
    def answer(text, **kwargs):
        assert kwargs["project"] == ("scenario", "primary") and kwargs["frame"]["generation"] == 5
        assert kwargs["request_id"] == "m1"
        assert kwargs["evidence"][0]["revision"] == "7"
        return {"message": "Model answer", "effects": [], "proposals": [] if kind == "answer" else [{}]}
    monkeypatch.setattr(applications, "get_conversation_context", observe)
    monkeypatch.setattr(conversation, "respond", answer)
    result = conversation.respond_in_application("What next?", application_id="owned", request_id="m1", locale="ru")
    assert result["owner_context_digest"] == "old"
    assert len(reads) == (1 if kind == "answer" else 2)
    assert bool(result["proposals"]) == (kind == "proposal")
    if kind == "superseded":
        assert result["disposition"] == "context_changed"


@pytest.mark.parametrize("completion", ["pending", "same_change", "different_change"])
def test_submission_status_follows_a_revision_completed_while_the_model_answers(monkeypatch, completion):
    from adaos.sdk.builder import applications
    from adaos.services.builder import dialogue_ingress

    frame = {"context": {"project_ref": "scenario:harbor", "change_ref": "change:one", "prototype_revision": "001"},
             "status": {"prototype_review": "scaffold_only"}, "generation": 1, "actions": []}
    action = {"operation": "builder.prototype.edit", "status": "dispatched", "attempt_id": "job.1",
              "change_ref": "change:one", "base_revision": "001"}
    def observe(*_):
        return {"context_digest": "frame", "view": turn_view(frame)}
    def answer(*_, **kwargs):
        ref = dialogue.prototype_submission(kwargs["frame"]["context"], {"recent_actions": [action]})["observation_ref"]
        if completion != "pending":
            frame["context"] = {**frame["context"], "prototype_revision": "002"}
            frame["status"]["prototype_review"] = "awaiting_decision"
        if completion == "different_change":
            frame["context"]["change_ref"] = "change:other"
        return {"observation_ref": ref, "message": "Pending job.1", "effects": [], "proposals": []}
    monkeypatch.setattr(applications, "get_conversation_context", observe)
    monkeypatch.setattr(conversation, "respond", answer)
    monkeypatch.setattr(dialogue_ingress, "recent_actions", lambda *args: [action])
    result = conversation.respond_in_application("Готово?", application_id="harbor", request_id="m2", locale="ru")
    assert result["effects"] == result["proposals"] == []
    assert bool(result.get("observation_ref")) == (completion == "pending")
    assert ("job.1" in result["message"]) == (completion == "pending")
    assert ("ревизию 002" in result["message"]) == (completion == "same_change")
    if completion == "different_change":
        assert result["disposition"] == "context_changed"


def test_personal_model_follows_a_reference_then_answers_open_question(monkeypatch):
    profile = {"resource_ref": ai.RESOURCE_REF, "binding_ref": "account", "subscription_output_policy": "provider_default"}
    monkeypatch.setattr(prompt_context, "get", lambda *args: {"llm_profile": profile, "builder_llm_model": "personal"})
    monkeypatch.setattr(llm_client, "send_response", lambda *args, **kwargs: pytest.fail("Switched funding"))
    calls = []
    class Provider:
        def stream(self, model, inputs, instructions, cancelled, **options):
            step = len(calls)
            calls.append(options["tool_choice"])
            if step == 2:
                options["on_output_items"]([])
                assert "R42" in json.loads(inputs[-2]["output"])["facts"][0]["summary"]
                yield json.dumps({"reply": "R42 is a check we can use.", "proposals": []})
            else:
                name, args = (("read_builder_context", {"sections": ["projects"]}) if step == 0 else
                              ("read_builder_evidence", {"project_ref": "project:q"}))
                if step:
                    assert json.loads(inputs[-1]["output"])["evidence_projects"] == ["project:q"]
                options["on_output_items"]([{"type": "function_call", "name": name,
                                            "call_id": str(step), "arguments": json.dumps(args)}])
    def stream(**options):
        spec = options["toolset"]
        contract = operation_schemas()["submit"][0]["properties"]["toolset"]
        Draft202012Validator(contract).validate(spec)
        with pytest.raises(ValueError):
            prepare_toolset(spec, "skill:unrelated")
        tools = prepare_toolset(spec, "skill:builder_skill")
        assert options["expected_binding"] == "account"
        yield run_tool_loop(Provider(), options, threading.Event(), tools,
                            on_usage=lambda _: None, on_telemetry=options["on_tool_telemetry"])
    monkeypatch.setattr(ai, "stream", stream)
    output = conversation.respond("How could we adapt the other team's check?", request_id="msg", project=("scenario", "p"),
                                  frame=FRAME, projects=PROJECTS, evidence=[FACT])
    assert output["transport"] == "personal" and calls == ["required", "auto", "none"]
    assert output["context_read"]["provider_calls"] == 3 and not output["proposals"]
    assert output["context_read"]["reads"] == [{"name": "read_builder_context", "sections": ["projects"]},
                                               {"name": "read_builder_evidence", "project_ref": "project:q"}]


@pytest.mark.parametrize("code,payload,expected", [
    ("llm_queue_capacity_exhausted", {}, "dialogue_capacity_busy"),
    ("llm_proxy_failed", {"detail": "llm_execution_capacity_exhausted"}, "dialogue_capacity_busy"),
    ("rate_limit_exceeded", {"upstream": {"json": {"error": "llm_proxy_failed", "detail": "llm_execution_capacity_exhausted"}}}, "dialogue_capacity_busy"),
    ("rate_limit_exceeded", {"upstream": {"json": {"error": {"code": "rate_limit_exceeded"}}}}, "dialogue_rate_limit"),
])
def test_root_queue_and_real_provider_rate_limit_have_distinct_messages(monkeypatch, code, payload, expected):
    from adaos.services.root.client import RootHttpError

    def rejected(*args, **kwargs):
        raise RootHttpError("counterexample", status_code=429, error_code=code, payload=payload)

    monkeypatch.setattr(conversation, "_dialog_model", lambda _: ("chosen", {}, "user"))
    monkeypatch.setattr(conversation, "_root_dialogue", rejected)
    result = conversation.respond("Продолжим?", request_id="msg", frame=FRAME, locale="ru")
    assert result["reason"] == expected
    assert result["effects"] == []


@pytest.mark.parametrize("route,status,reason", [("root", 429, "dialogue_rate_limit"), ("root", 403, "dialogue_api_access"),
                                                ("root", "capacity", "dialogue_capacity_busy"),
                                                ("personal", None, "dialogue_reconnect"),
                                                ("personal", "quota", "dialogue_personal_limit"),
                                                ("personal", "provider_unavailable", "dialogue_personal_unavailable")])
def test_unavailable_model_returns_recovery_in_original_topic_without_funding_switch(monkeypatch, route, status, reason):
    from adaos.services.ai.chatgpt import AccountError
    from adaos.services.root.client import RootHttpError
    profile = {"resource_ref": ai.RESOURCE_REF, "binding_ref": "account", "subscription_output_policy": "provider_default"}
    monkeypatch.setattr(conversation, "_dialog_model", lambda _: ("chosen", profile if route == "personal" else {}, "user"))
    def personal(**kwargs):
        assert route == "personal"
        if status:
            raise AccountError("localized provider message", provider_rejection={"kind": status, "http_status": 200,
                "code": "subscription_sharing_usage_unavailable" if status == "provider_unavailable" else "subscription_sharing_usage_limit_exceeded"})
        raise AccountError("ai_connection_changed")
    def api(*args, **kwargs):
        assert route == "root"
        if status == "capacity":
            raise RootHttpError("temporarily busy", status_code=503, error_code="llm_execution_capacity_exhausted")
        raise RootHttpError("model unavailable", status_code=status)
    monkeypatch.setattr(ai, "stream", personal)
    monkeypatch.setattr(conversation, "_root_dialogue", api)
    result = conversation.respond("Продолжим?", request_id="msg", frame=FRAME, locale="ru")
    assert not result["ok"] and result["transport"] == route and result["reason"] == reason
    assert result["source_message_id"] == "msg" and result["proposals"] == result["effects"] == []
    assert "повторите" in result["message"].lower()
