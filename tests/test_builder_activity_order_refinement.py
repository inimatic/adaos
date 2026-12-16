from __future__ import annotations

import copy
import json
from contextlib import nullcontext
from datetime import datetime

import pytest

from adaos.services import conversation_store
from adaos.services.builder import attended_semantic_edit as handler, semantic_options
from adaos.services.builder.activity_order_revision import (
    derive_order_revision, exact_order_captions, parse_order_refinement,
)
from adaos.services.builder.semantic_admission import PROPOSAL_SCHEMA, SemanticAdmissionService
from adaos.services.builder.semantic_graph import SemanticGraphService, _read
from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate
from adaos.services.builder.task_spec import seal
from adaos.services.builder.workflow import BuilderWorkflowError
from test_activity_semantic_evolution import reference
from test_builder_copy_refinement import choose, ledger_turn, review
from test_builder_immutable_semantic_edits import source_bytes
from test_builder_prototype_publications import prepare_for_workflow, workflow_target  # noqa: F401


@pytest.mark.parametrize(("statement", "expected"), [
    ('Уточнение порядка: «Проверки» перед «Задачи»', {"status": "exact_pair", "move": "Проверки", "before": "Задачи", "locale": None}),
    ('Order refinement: "Status. Notes" before "Results" in English.',
     {"status": "exact_pair", "move": "Status. Notes", "before": "Results", "locale": "en"}),
    ('Order refinement: "Notes" before "Results" in "another activity"', {"status": "clarification_required"}),
    ('Order refinement: "Notes" before "\nResults"', {"status": "clarification_required"}),
    ("Уточнение: Личный текст", None),
    ("Can you clarify the order of the panels?", None),
])
def test_order_reply_reuses_scope_instead_of_accepting_another_activity(statement, expected):
    assert parse_order_refinement(statement) == expected


@pytest.fixture
def order_lane(workflow_target, monkeypatch):
    from adaos.sdk import access
    from adaos.sdk.builder import conversation
    from adaos.services.builder.personal_prototype import PersonalPrototypeJobs

    candidate, brief, _proof, project_name, _initial, index, proof_op = reference("pm")
    # This synthetic source has three existing measured panels, so the
    # author's permutation can differ from both current and suggested order.
    moment = candidate["layout"]["activity"]["moments"][index]
    moment["focal_refs"].append(moment["supporting_refs"].pop())
    brief = seal({**brief, "interface_context": {**brief["interface_context"], "layout": candidate["layout"]}},
                 id_key="brief_id", prefix="brief:")
    compiled = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref=project_name)
    workflow, root, planned = workflow_target
    store, original = prepare_for_workflow(workflow, compiled["semantic_document"], brief=brief)
    workflow.commit_prepared_prototype("scenario", root.name, original["publication_ref"], expected_generation=planned["generation"])

    source = original["compiled"]["semantic_document"]
    before = list(moment["focal_refs"])
    a, b, c = before
    captions = exact_order_captions(source, before)
    operation = {**proof_op, "expected": before, "member_refs": [c, a, b]}
    answer = {"schema": PROPOSAL_SCHEMA, "status": "proposed", "message": "",
              "ops": [{"kind": operation["kind"], "ref": operation["ref"], "role": "focal", "member_refs": [b, a, c]}]}
    calls = []

    def submit(self, **job):
        calls.append(job["request_id"])
        return {"job_id": "job.initial-order"}

    service = SemanticAdmissionService(SemanticGraphService(workflow))
    monkeypatch.setattr(SemanticAdmissionService, "from_context", lambda: service)
    monkeypatch.setattr(handler, "router_topic_context", lambda **_: nullcontext())
    monkeypatch.setattr(access, "require", lambda permission: permission == "workspace.write")
    monkeypatch.setattr(conversation, "_dialog_model", lambda *_: ("gpt-5", {
        "resource_ref": "ai-resource:personal-chatgpt", "binding_ref": "closed-order-refinement",
        "subscription_output_policy": "provider_default",
    }, "user"))
    monkeypatch.setattr(PersonalPrototypeJobs, "submit", submit)
    monkeypatch.setattr(PersonalPrototypeJobs, "wait", lambda self, job_id, **_kw: {
        "job_id": job_id, "status": "completed", "output_text": json.dumps(answer, ensure_ascii=False)})

    project = "scenario:" + root.name
    focus = {"project_ref": project, "prototype_revision": original["seed"]["revision"]}
    turn = {"scope": "application", "status": "ready", "actor_ref": "user:author", "user_ref": "user:author",
            "project_ref": project, "thread_id": "prompt-project:" + project, "webspace_id": "desktop",
            "conversation_id": "native.order.refinement", "ingress_route_id": "voice_chat", "locale": "ru"}
    request = ledger_turn(turn, "m.order.model.origin", f'Предложи порядок основных панелей в «{moment["label"]["ru"]}».')
    result = handler.maybe_review_native_edit(request, focus)
    assert result["disposition"] == "semantic_review_ready" and result["model_calls"] == 1 and len(calls) == 1
    interaction = conversation_store.get_interaction(result["response_envelope"]["interaction"]["interaction_id"])
    assert interaction["metadata"]["order_origin_message_id"] == request["source_message_id"]
    assert "Уточнение порядка:" in interaction["prompt"]
    return workflow, root, store, service, original, focus, turn, captions, operation, interaction, calls


def _reply(captions, moving, anchor, locale="ru"):
    names = captions[locale]
    return f'Уточнение порядка: «{names[moving]}» перед «{names[anchor]}»'


def test_closed_model_suggestion_accepts_only_the_verified_authors_distinct_order(order_lane):
    workflow, root, store, service, original, focus, turn, captions, operation, pending, calls = order_lane
    a, b, c = operation["expected"]
    wanted = _reply(captions, c, a)
    early = ledger_turn(turn, "m.order.too.early", wanted)
    assert handler.maybe_review_native_edit(early, focus)["reason"] == "activity_order_refinement_unavailable"
    refused = choose(service, pending, "refine")
    assert refused["status"] == "cancelled"
    response_epoch = datetime.fromisoformat(conversation_store.get_interaction_response(refused["response_id"])["created_at"]).timestamp()
    before_closure = ledger_turn(turn, "m.order.same.second", wanted,
                                 ts=(response_epoch + refused["outcome"]["refinement_ready_epoch"]) / 2)
    assert handler.maybe_review_native_edit(before_closure, focus)["reason"] == "activity_order_refinement_answer_too_early"
    for source, text, changes, reason in [
        ("bad.actor", wanted, {"actor_ref": "user:other", "user_ref": "user:other"}, "activity_order_refinement_unavailable"),
        ("bad.space", wanted, {"webspace_id": "other"}, "activity_order_refinement_unavailable"),
        ("bad.copy", "Уточнение: Текст вместо порядка", {}, "copy_refinement_unavailable"),
        ("unknown", 'Уточнение порядка: «Чужая панель» перед «Другая»', {}, "activity_order_refinement_needs_exact_panels"),
        ("mixed", f'Уточнение порядка: «{captions["ru"][c]}» перед «{captions["en"][a]}»', {}, "activity_order_refinement_needs_exact_panels"),
        ("same", _reply(captions, a, b), {}, None),
    ]:
        rejected = handler.maybe_review_native_edit(ledger_turn(turn, "m.order." + source, text, **changes), focus)
        assert not rejected["model_calls"] and not rejected["effects"]
        if reason is None:
            assert rejected["disposition"] == "no_change"
        else:
            assert rejected["reason"] == reason
    before_files = source_bytes(root)
    before_process = workflow.lifecycle_state("scenario", root.name)
    author = ledger_turn(turn, "m.order.author.reply", wanted)
    successor = review(handler.maybe_review_native_edit(author, focus))
    assert review(handler.maybe_review_native_edit(author, focus))["interaction_id"] == successor["interaction_id"]
    stale_second = ledger_turn(turn, "m.order.another.reply", _reply(captions, b, a))
    assert handler.maybe_review_native_edit(stale_second, focus)["reason"] == "activity_order_refinement_already_replied"
    assert "Изменится только порядок панелей" in successor["prompt"] and len(calls) == 1
    assert workflow._committed_prototype_publication("scenario", root.name) == original

    address = {key: successor["metadata"][key] for key in ("project_ref", "admission_id", "option_set_id")}
    [effect] = service.read_option_review(**address)["alternatives"]
    assert effect["facts"] == [{"kind": "presentation_order", "subject_ref": operation["ref"], "property": "focal_refs",
                                "captions": captions, "before": operation["expected"], "after": operation["member_refs"]}]
    _, path = service._location(turn["project_ref"], address["admission_id"])
    retained = _read(path)["option_set"]["descriptor"]
    assert retained["evidence_refs"] == ["message:" + author["source_message_id"],
                                         "interaction-response:" + refused["response_id"]]
    old_meta = {key: pending["metadata"][key] for key in address}
    old_action = next(action for action in pending["actions"] if action["action_id"] != "refine")
    with pytest.raises(BuilderWorkflowError, match="closed for refinement"):
        service.apply_option_selection(**old_meta, option_id=old_action["action_id"], response_id=refused["response_id"],
                                       operation_digest=old_action["semantics"]["effect_ref"]["digest"])
    with pytest.raises(BuilderWorkflowError, match="exact trusted human decision"):
        service.apply_option_selection(**address, option_id=effect["choice_id"], response_id=refused["response_id"],
                                       operation_digest=effect["effect_digest"])
    committed = choose(service, successor, effect["choice_id"])
    assert committed["status"] == "succeeded"
    assert semantic_options.execute_response(service, successor["interaction_id"], committed["response_id"]) == committed
    result = store.load(committed["outcome"]["publication_ref"])
    wanted_revision = derive_order_revision(original["compiled"]["semantic_document"], original["brief"], operation)
    assert result["seed"]["previous_publication_ref"] == original["publication_ref"]
    assert result["document"] == wanted_revision.document and result["brief"] == wanted_revision.brief
    assert result["compiled"]["locale_dictionaries"] == original["compiled"]["locale_dictionaries"]
    assert result["compiled"]["prototype_resources"] == original["compiled"]["prototype_resources"]
    assert store.load(original["publication_ref"]) == original and source_bytes(root) == before_files
    after_process = workflow.lifecycle_state("scenario", root.name)
    assert all(after_process[key] == before_process[key] for key in ("delivery", "automation"))


def test_order_reply_cannot_reopen_an_older_review_after_the_authors_new_decision(order_lane):
    workflow, root, _store, service, original, focus, turn, captions, operation, pending, calls = order_lane
    choose(service, pending, "refine")
    a, _, c = operation["expected"]
    moment = original["compiled"]["semantic_document"]["layout"]["activity"]["moments"][0]
    other = ledger_turn(turn, "m.order.newer.origin",
        f'Move panel "{captions["en"][c]}" before "{captions["en"][a]}" in "{moment["label"]["en"]}" in English')
    decision = semantic_options.present_verbatim_review(service, project_ref=turn["project_ref"], instruction=other["text"],
        source_message_id=other["source_message_id"], expected_revision=focus["prototype_revision"],
        principal_scope=["user:author"], locale="ru", **{key: turn[key] for key in ("conversation_id", "webspace_id", "thread_id")})
    assert "order_origin_message_id" not in decision["interaction"]["metadata"]
    choose(service, decision["interaction"], "refine")
    reply = ledger_turn(turn, "m.order.refinement.latest.only", _reply(captions, c, a))
    unavailable = handler.maybe_review_native_edit(reply, focus)
    assert unavailable["reason"] == "activity_order_refinement_unavailable" and not unavailable["model_calls"]
    assert len(calls) == 1 and workflow._committed_prototype_publication("scenario", root.name) == original


def test_order_reply_resumes_only_the_exact_turn_after_a_preparation_cut(order_lane, monkeypatch):
    workflow, root, _store, service, original, focus, turn, captions, operation, pending, calls = order_lane
    choose(service, pending, "refine")
    a, b, c = operation["expected"]
    reply = ledger_turn(turn, "m.order.preparation.exact", _reply(captions, c, a))
    with monkeypatch.context() as interrupted:
        def cut(*_a, **_kw):
            raise BuilderWorkflowError("Synthetic cut after retaining the exact reply")

        interrupted.setattr(SemanticAdmissionService, "_frozen_options", cut)
        assert handler.maybe_review_native_edit(reply, focus)["reason"] == "semantic_edit_unavailable"
    competing = ledger_turn(turn, "m.order.preparation.competing", _reply(captions, b, a))
    assert handler.maybe_review_native_edit(competing, focus)["reason"] == "activity_order_refinement_already_replied"
    successor = review(handler.maybe_review_native_edit(reply, focus))
    assert review(handler.maybe_review_native_edit(reply, focus))["interaction_id"] == successor["interaction_id"]
    assert len(calls) == 1 and workflow._committed_prototype_publication("scenario", root.name) == original


def test_order_refinement_cannot_rebase_onto_a_new_immutable_edition(order_lane):
    workflow, root, _store, service, original, focus, turn, captions, operation, pending, calls = order_lane
    choose(service, pending, "refine")
    a, b, c = operation["expected"]
    moment = original["compiled"]["semantic_document"]["layout"]["activity"]["moments"][0]
    distinct = ledger_turn(turn, "m.order.other.topic",
        f'Move panel "{captions["en"][b]}" before "{captions["en"][a]}" in "{moment["label"]["en"]}"',
        conversation_id="native.order.separate")
    new_review = review(handler.maybe_review_native_edit(distinct, focus))
    adopt = next(action for action in new_review["actions"] if action["action_id"] != "refine")
    changed = choose(service, new_review, adopt["action_id"])
    assert changed["status"] == "succeeded"
    head = workflow._committed_prototype_publication("scenario", root.name)
    assert head["publication_ref"] == changed["outcome"]["publication_ref"] != original["publication_ref"]
    late = ledger_turn(turn, "m.order.refinement.stale", _reply(captions, c, a))
    denied = handler.maybe_review_native_edit(late, {**focus, "prototype_revision": changed["outcome"]["revision"]})
    assert denied["reason"] == "activity_order_refinement_unavailable" and not denied["model_calls"]
    assert len(calls) == 1 and workflow._committed_prototype_publication("scenario", root.name) == head
