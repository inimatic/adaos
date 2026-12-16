from __future__ import annotations

import copy
import json
from contextlib import nullcontext

import pytest
from jsonschema import Draft202012Validator

from adaos.services import conversation_store
from adaos.services.builder import attended_semantic_edit as handler
from adaos.services.builder.attended_activity_order_scope import discover_order_suggestion_scope, parse_order_suggestion
from adaos.services.builder.semantic_admission import PROPOSAL_SCHEMA, SemanticAdmissionService
from test_activity_semantic_evolution import reference
from test_builder_activity_order_review import activity_owner  # noqa: F401
from test_builder_copy_refinement import choose
from test_builder_prototype_publications import workflow_target  # noqa: F401


@pytest.mark.parametrize(("statement", "title", "role"), [
    ('Предложи порядок основных панелей в «Обзор независимых результатов»: сначала дай сравнить прогресс.',
     'Обзор независимых результатов', 'focal'),
    ('Suggest a better order for the supporting panels in "Review": prioritize clarity.',
     'Review', 'supporting'),
])
def test_readable_order_suggestion_requires_a_named_moment_and_one_explicit_role(statement, title, role):
    match = parse_order_suggestion(statement)
    assert match == {"status": "parsed", "kind": "order_suggestion", "title": title,
                     "role": role, "output_mode": "bounded_ops"}
    assert parse_order_suggestion("Can you explain my process?") is None
    assert parse_order_suggestion('Suggest an order for panels in "Review"')["reason"] == "activity_order_suggestion_scope"


def test_only_the_selected_existing_named_role_is_discoverable_from_the_current_prototype():
    _, _, _, _, initial, index, op = reference("pm")
    document = initial["semantic_document"]
    moment = document["layout"]["activity"]["moments"][index]
    request = parse_order_suggestion(f'Предложи порядок основных панелей в «{moment["label"]["ru"]}»')
    assert discover_order_suggestion_scope(document, request) == {
        "status": "scoped", "write_refs": [op["ref"]], "write_properties": {op["ref"]: ["focal_refs"]},
        "order_scope": {"ref": op["ref"], "role": "focal"},
    }
    assert discover_order_suggestion_scope(document, {**request, "title": "Missing"})["reason"] == "activity_order_suggestion_scope"
    assert discover_order_suggestion_scope(document, {**request, "role": "supporting"})["reason"] == "activity_order_suggestion_too_few"
    anonymous = copy.deepcopy(document)
    next(group for group in anonymous["layout"]["workspace"]["groups"]
         if "group:" + group["id"] in op["expected"])["title"] = None
    assert discover_order_suggestion_scope(anonymous, request)["reason"] == "activity_order_names_unavailable"


@pytest.mark.parametrize("reply_kind", ["proposed", "same_order", "different_member"])
def test_scoped_model_order_is_one_bounded_proposal_and_only_the_author_can_apply(activity_owner, monkeypatch, reply_kind):
    from adaos.sdk import access
    from adaos.sdk.builder import conversation
    from adaos.services.builder.personal_prototype import PersonalPrototypeJobs

    workflow, root, store, prior, service, moment, op, labels, address = activity_owner
    project = address["project_ref"]
    source_id = "m.semantic.order.model." + reply_kind
    text = f'Предложи порядок основных панелей в «{moment["label"]["ru"]}»: сначала покажи наблюдения.'
    turn = {"scope": "application", "status": "ready", "actor_ref": "user:author", "user_ref": "user:author",
            "project_ref": project, "thread_id": address["thread_id"], "webspace_id": address["webspace_id"],
            "conversation_id": address["conversation_id"], "source_message_id": source_id,
            "ingress_route_id": "voice_chat", "locale": "ru", "text": text}
    focus = {"project_ref": project, "prototype_revision": prior["seed"]["revision"]}
    submitted = []
    monkeypatch.setattr(SemanticAdmissionService, "from_context", lambda: service)
    monkeypatch.setattr(handler, "router_topic_context", lambda **_: nullcontext())
    monkeypatch.setattr(access, "require", lambda permission: permission == "workspace.write")
    monkeypatch.setattr(conversation, "_dialog_model", lambda *_: ("gpt-5", {
        "resource_ref": "ai-resource:personal-chatgpt", "binding_ref": "bound-order-witness",
        "subscription_output_policy": "provider_default",
    }, "user"))

    output_members = (op["member_refs"] if reply_kind == "proposed" else op["expected"] if reply_kind == "same_order"
                      else [op["member_refs"][0], "surface:not-a-member"])
    answer = {"schema": PROPOSAL_SCHEMA, "status": "proposed", "message": "Untrusted prose cannot confirm this",
              "ops": [{"kind": "activity.moment.members.reorder", "ref": op["ref"], "role": "focal",
                       "member_refs": output_members}]}

    def submit(self, **job):
        assert job["ai_expected_binding"] == "bound-order-witness" and job["tools"] == []
        assert job["provider_max_attempts"] == 1
        data = json.loads(next(item["content"] for item in job["messages"] if item["role"] == "user"))
        assert data["request"] == text and "semantic_document" not in data and "records" not in data["context"]
        assert data["admitted_scope"] == {"max_ops": 1, "operation_kinds": [op["kind"]],
                                          "write_masks": [{"ref": op["ref"], "properties": ["focal_refs"]}]}
        [selected] = data["context"]["targets"]
        assert selected["ref"] == op["ref"] and selected["values"]["focal_refs"] == op["expected"]
        assert selected["captions"] == labels
        validator = Draft202012Validator(job["text"]["format"]["schema"])
        assert validator.is_valid(answer) == (reply_kind != "different_member")
        forged = copy.deepcopy(answer)
        forged["ops"][0]["role"] = "supporting"
        assert not validator.is_valid(forged)
        submitted.append(job["request_id"])
        return {"job_id": "job.exact-order-suggestion"}

    monkeypatch.setattr(PersonalPrototypeJobs, "submit", submit)
    monkeypatch.setattr(PersonalPrototypeJobs, "wait", lambda self, job_id, **_kw: {
        "job_id": job_id, "status": "completed", "output_text": json.dumps(answer, ensure_ascii=False)})

    missing = {**turn, "text": 'Предложи порядок основных панелей в «Несуществующий экран»'}
    assert handler.maybe_review_native_edit(missing, focus)["reason"] == "activity_order_suggestion_scope"
    assert not submitted
    reply = handler.maybe_review_native_edit(turn, focus)
    assert len(submitted) == 1 and reply["model_calls"] == 1
    assert workflow._committed_prototype_publication("scenario", root.name) == prior
    if reply_kind != "proposed":
        assert reply["disposition"] == "input_required" and not reply["effects"]
        assert not conversation_store.list_interactions(conversation_id=address["conversation_id"])
        assert handler.maybe_review_native_edit(turn, focus)["disposition"] == "input_required"
        assert len(submitted) == 1
        return
    assert reply["disposition"] == "semantic_review_ready" and not reply["response_envelope"]["actions"]
    identifier = reply["response_envelope"]["interaction"]["interaction_id"]
    assert handler.maybe_review_native_edit(turn, focus)["response_envelope"]["interaction"]["interaction_id"] == identifier
    assert len(submitted) == 1
    interaction = conversation_store.get_interaction(identifier)
    assert "Изменится только порядок панелей" in interaction["prompt"] and "Untrusted prose" not in interaction["prompt"]
    meta = interaction["metadata"]
    option_set = service.read_model_decision(project_ref=project, admission_id=meta["admission_id"])
    [effect] = option_set["options"]
    assert option_set["review_mode"] == "model_proposal"
    [typed] = service.read_option_review(project_ref=project, admission_id=meta["admission_id"],
                                         option_set_id=meta["option_set_id"])["alternatives"]
    assert typed["facts"][0]["after"] == op["member_refs"]
    adopted = choose(service, interaction, effect["option_id"])
    assert adopted["status"] == "succeeded"
    successor = store.load(adopted["outcome"]["publication_ref"])
    assert successor["seed"]["previous_publication_ref"] == prior["publication_ref"]
    assert successor["brief"]["operations"] == prior["brief"]["operations"]
    assert successor["document"]["layout"]["activity"]["moments"][0]["focal_refs"] == op["member_refs"]
