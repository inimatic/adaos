from __future__ import annotations

import copy
import time
from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace

import pytest

from adaos.services import conversation_interactions as interactions, conversation_links, conversation_store
from adaos.services.builder import attended_semantic_edit as handler, semantic_options
from adaos.services.builder.attended_copy_refinement import parse_copy_refinement
from adaos.services.builder.semantic_admission import SemanticAdmissionService
from adaos.services.builder.semantic_graph import SemanticGraphService, _read
from adaos.services.builder.workflow import BuilderWorkflowError
from adaos.services.resources.prototype import PrototypeResourceService
from test_builder_immutable_semantic_edits import edit_request, seed, source_bytes
from test_builder_prototype_publications import document, edit_stock, stock, workflow_target  # noqa: F401


@pytest.mark.parametrize(("statement", "expected"), [
    ("  Уточнение: Каталог приборов  ", {"status": "exact_text", "text": "Каталог приборов"}),
    ('Refinement: Equipment: "both locations"', {"status": "exact_text", "text": 'Equipment: "both locations"'}),
    ("Уточнение: ", {"status": "clarification_required"}),
    ("Refinement: A\nB", {"status": "clarification_required"}),
    ("Refinement: " + "A" * 241, {"status": "clarification_required"}),
    ("Можете уточнить, как это работает?", None),
])
def test_refinement_compiles_only_explicit_limited_literal_copy(statement, expected):
    assert parse_copy_refinement(statement) == expected


@pytest.fixture
def author_lane(workflow_target, document, monkeypatch):
    from adaos.sdk import access
    from adaos.services.builder.semantic_proposer import SemanticProposer

    workflow, root, store, before, ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    service = SemanticAdmissionService(graph)
    view, rename = edit_request(graph, root, before)
    monkeypatch.setattr(SemanticAdmissionService, "from_context", lambda: service)
    monkeypatch.setattr(access, "require", lambda permission: permission == "workspace.write")
    monkeypatch.setattr(handler, "router_topic_context", lambda **_: nullcontext())
    monkeypatch.setattr(SemanticProposer, "propose", lambda *_a, **_kw: pytest.fail("A human supplied exact wording"))
    project = rename["project_ref"]
    focus = {"project_ref": project, "prototype_revision": rename["source_revision"]}
    turn = {"scope": "application", "status": "ready", "actor_ref": "user:author", "user_ref": "user:author",
            "project_ref": project, "thread_id": "prompt-project:" + project, "webspace_id": "desktop",
            "conversation_id": "native.copy.refinement", "ingress_route_id": "voice_chat", "locale": "ru"}
    return workflow, root, store, before, ready, service, view, rename, focus, turn


def ledger_turn(turn, source, text, *, ts=None, verified_ref=None, **changes):
    value = {**turn, "source_message_id": source, "text": text, **changes}
    stored = conversation_store.append_message(
        **{key: value[key] for key in ("conversation_id", "thread_id", "webspace_id", "text")},
        actor_id="agent:builder_skill:builder", payload={"id": source}, ts=ts,
        meta={"verified_user_ref": value["actor_ref"] if verified_ref is None else verified_ref},
        channel_id=conversation_links.BUILDER_CHANNEL_ID, owner=conversation_links.BUILDER_OWNER,
        role="user", route_id="voice_chat")
    assert stored["id"] == source
    return value


def review(result):
    assert result["disposition"] == "semantic_review_ready" and not result["effects"] and result["model_calls"] == 0
    identifier = result["response_envelope"]["interaction"]["interaction_id"]
    return conversation_store.get_interaction(identifier)


def choose(service, interaction, action_id):
    choice = next(row for row in interactions.negotiate_presentation(
        interaction, interactions.standard_capability_profile("web"))["actions"] if row["action_id"] == action_id)
    response = interactions.submit_action_token(
        choice["token"], actor_id="user:author", idempotency_key=f"{interaction['interaction_id']}:{action_id}")
    return semantic_options.execute_response(service, interaction["interaction_id"], response["response"]["response_id"])


def test_refinement_uses_only_the_authors_exact_refused_slot_and_keeps_real_records(author_lane):
    workflow, root, store, before, ready, service, view, rename, focus, turn = author_lane
    record = PrototypeResourceService(state_dir=workflow.state_dir)
    edit_stock(record, ready, "Record saved independently of copy refinement")
    preserved_records = record.snapshot(stock(ready))["records"]
    preserved_files = source_bytes(root)
    original = ledger_turn(turn, "m.refinement.origin", rename["source_request"]["instruction"])
    old = review(handler.maybe_review_native_edit(original, focus))
    assert "Уточнение:" in old["prompt"]
    assert old["metadata"]["copy_origin_message_id"] == original["source_message_id"]
    early = ledger_turn(turn, "m.refinement.before.click", "Уточнение: Equipment catalog", ts=time.time() - 3)
    assert handler.maybe_review_native_edit(early, focus)["reason"] == "copy_refinement_unavailable"
    refused = choose(service, old, "refine")
    assert refused["status"] == "cancelled" and refused["outcome"]["reason_code"] == "semantic_option_refinement_requested"
    assert isinstance(refused["outcome"]["refinement_ready_epoch"], float)
    assert handler.maybe_review_native_edit(early, focus)["reason"] == "copy_refinement_unavailable"
    response_epoch = datetime.fromisoformat(conversation_store.get_interaction_response(refused["response_id"])["created_at"]).timestamp()
    before_closure = ledger_turn(turn, "m.refinement.in.same.second", "Уточнение: Too early",
                                  ts=(response_epoch + refused["outcome"]["refinement_ready_epoch"]) / 2)
    assert handler.maybe_review_native_edit(before_closure, focus)["reason"] == "copy_refinement_answer_too_early"
    wrong_actor = ledger_turn(turn, "m.refinement.unrelated", "Уточнение: Wrong", actor_ref="user:other", user_ref="user:other")
    unproved_author = ledger_turn(turn, "m.refinement.no.author", "Уточнение: Not attributed", verified_ref="")
    wrong_space = ledger_turn(turn, "m.refinement.other.space", "Уточнение: Wrong", webspace_id="separate")
    wrong_conversation = ledger_turn(turn, "m.refinement.other.conversation", "Уточнение: Wrong", conversation_id="other")
    for rejected in (wrong_actor, unproved_author, wrong_space, wrong_conversation):
        assert handler.maybe_review_native_edit(rejected, focus)["reason"] == "copy_refinement_unavailable"
    empty = ledger_turn(turn, "m.refinement.empty", "Уточнение:")
    assert handler.maybe_review_native_edit(empty, focus)["reason"] == "copy_refinement_expected"
    unchanged = ledger_turn(turn, "m.refinement.no.change", "Уточнение: " + view["title"]["en"])
    assert handler.maybe_review_native_edit(unchanged, focus)["disposition"] == "no_change"
    author_text = 'Equipment: both locations'
    reply = ledger_turn(turn, "m.refinement.exact.reply", "Уточнение: " + author_text)
    assert handler.maybe_review_native_edit({**reply, "text": "Уточнение: forged text"}, focus)["reason"] == "copy_refinement_unavailable"
    successor = review(handler.maybe_review_native_edit(reply, focus))
    assert review(handler.maybe_review_native_edit(reply, focus))["interaction_id"] == successor["interaction_id"]
    late = ledger_turn(turn, "m.refinement.already", "Уточнение: No second proposal")
    assert handler.maybe_review_native_edit(late, focus)["reason"] == "copy_refinement_already_replied"

    assert workflow._committed_prototype_publication("scenario", root.name) == before
    target = "view:" + view["id"]
    metadata = successor["metadata"]
    review_data = service.read_option_review(project_ref=turn["project_ref"], admission_id=metadata["admission_id"],
                                             option_set_id=metadata["option_set_id"])
    [effect] = review_data["alternatives"]
    assert effect["facts"] == [{"kind": "localized_text", "subject_ref": target, "property": "title.en",
                               "language": "en", "before": view["title"]["en"], "after": author_text}]
    _, path = service._location(turn["project_ref"], metadata["admission_id"])
    admission = _read(path)
    assert admission["write_masks"] == [{"ref": target, "properties": ["title.en"]}]
    assert admission["option_set"]["descriptor"]["evidence_refs"] == [
        "message:" + reply["source_message_id"], "interaction-response:" + refused["response_id"]]
    with pytest.raises(BuilderWorkflowError, match="only produce a human decision"):
        service.prepare(project_ref=turn["project_ref"], admission_id=metadata["admission_id"], proposal={
            "schema": "adaos.builder.semantic_op_proposal.v1", "status": "proposed", "message": "",
            "ops": [{"kind": "label.set", "ref": target, "locale": "en", "text": author_text}]})
    old_action = next(action for action in old["actions"] if action["action_id"] != "refine")
    old_metadata = old["metadata"]
    with pytest.raises(BuilderWorkflowError, match="closed for refinement"):
        service.apply_option_selection(project_ref=turn["project_ref"], admission_id=old_metadata["admission_id"],
            option_set_id=old_metadata["option_set_id"], option_id=old_action["action_id"],
            operation_digest=old_action["semantics"]["effect_ref"]["digest"], response_id="not-the-refinement")
    committed = choose(service, successor, effect["choice_id"])
    assert committed["status"] == "succeeded"
    result = store.load(committed["outcome"]["publication_ref"])
    expected = copy.deepcopy(before["compiled"]["semantic_document"])
    next(item for item in expected["views"] if item["id"] == view["id"])["title"]["en"] = author_text
    assert result["document"] == expected and result["brief"] == before["brief"]
    assert result["seed"]["previous_publication_ref"] == before["publication_ref"]
    assert store.load(before["publication_ref"]) == before
    assert record.snapshot(stock(store.ready(result["publication_ref"])["materialization"]))["records"] == preserved_records
    assert source_bytes(root) == preserved_files


def test_refinement_is_not_rebased_after_another_accepted_edit(author_lane):
    workflow, root, _store, before, _ready, service, _view, rename, focus, turn = author_lane
    original = ledger_turn(turn, "m.refinement.origin", rename["source_request"]["instruction"])
    old = review(handler.maybe_review_native_edit(original, focus))
    assert choose(service, old, "refine")["status"] == "cancelled"
    other_owner_edit = service.graph.apply(rename)
    head = workflow._committed_prototype_publication("scenario", root.name)
    assert head["publication_ref"] == other_owner_edit["publication_ref"] != before["publication_ref"]
    later = ledger_turn(turn, "m.refinement.stale", "Уточнение: Other title")
    current_focus = {**focus, "prototype_revision": other_owner_edit["revision"]}
    result = handler.maybe_review_native_edit(later, current_focus)
    assert result["reason"] == "copy_refinement_unavailable" and not result["model_calls"]
    assert workflow._committed_prototype_publication("scenario", root.name) == head


def test_refinement_does_not_skip_the_latest_decision_or_reopen_an_expired_one(author_lane, monkeypatch):
    from adaos.services.builder import semantic_admission

    workflow, root, _store, before, _ready, service, _view, rename, focus, turn = author_lane
    old_turn = ledger_turn(turn, "m.refinement.origin", rename["source_request"]["instruction"])
    old = review(handler.maybe_review_native_edit(old_turn, focus))
    assert choose(service, old, "refine")["status"] == "cancelled"
    expiry = datetime.fromisoformat(old["expires_at"]).timestamp()
    after_expiry = ledger_turn(turn, "m.refinement.expired", "Уточнение: Expired proposal")
    with monkeypatch.context() as frozen_clock:
        frozen_clock.setattr(semantic_admission, "time", SimpleNamespace(time=lambda: expiry))
        assert handler.maybe_review_native_edit(after_expiry, focus)["reason"] == "copy_refinement_unavailable"
    exact = ledger_turn(turn, "m.refinement.newer", rename["source_request"]["instruction"].replace("Live equipment", "Another copy"))
    plain = semantic_options.present_verbatim_review(service, project_ref=turn["project_ref"], instruction=exact["text"],
        source_message_id=exact["source_message_id"], expected_revision=focus["prototype_revision"],
        principal_scope=["user:author"], locale="en",
        **{key: turn[key] for key in ("conversation_id", "webspace_id", "thread_id")})["interaction"]
    assert "copy_origin_message_id" not in plain["metadata"]
    assert choose(service, plain, "refine")["status"] == "cancelled"
    after_other = ledger_turn(turn, "m.refinement.changed.request", "Уточнение: Never pick the older question")
    assert handler.maybe_review_native_edit(after_other, focus)["reason"] == "copy_refinement_unavailable"
    assert workflow._committed_prototype_publication("scenario", root.name) == before


def test_refinement_repeats_only_the_same_turn_after_preparation_is_interrupted(author_lane, monkeypatch):
    workflow, root, _store, before, _ready, service, _view, rename, focus, turn = author_lane
    old = review(handler.maybe_review_native_edit(
        ledger_turn(turn, "m.refinement.origin", rename["source_request"]["instruction"]), focus))
    choose(service, old, "refine")
    reply = ledger_turn(turn, "m.refinement.exact.reply", "Уточнение: Retained replacement")
    with monkeypatch.context() as interrupted:
        def cut(*_a, **_kw):
            raise BuilderWorkflowError("Synthetic cut after receiving exact author reply")

        interrupted.setattr(SemanticAdmissionService, "_frozen_options", cut)
        assert handler.maybe_review_native_edit(reply, focus)["reason"] == "semantic_edit_unavailable"
    changed = ledger_turn(turn, "m.refinement.changed.reply", "Уточнение: Different attempt")
    assert handler.maybe_review_native_edit(changed, focus)["reason"] == "copy_refinement_already_replied"
    continued = review(handler.maybe_review_native_edit(reply, focus))
    assert review(handler.maybe_review_native_edit(reply, focus))["interaction_id"] == continued["interaction_id"]
    assert workflow._committed_prototype_publication("scenario", root.name) == before
