from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from adaos.services.builder.activity_order_revision import (
    derive_order_revision, exact_order_captions, parse_order_request, plan_order_request,
)
from adaos.services.builder.semantic_admission import SemanticAdmissionService
from adaos.services.builder.semantic_graph import SemanticGraphService, _read
from adaos.services.builder.semantic_proposer import SemanticProposer
from adaos.services.builder.semantic_prototype import validate_semantic_prototype
from adaos.services.builder.semantic_options import present_verbatim_review
from adaos.services.builder.workflow import BuilderWorkflowError
from adaos.services.pending_action_review import validate_review
from test_activity_semantic_evolution import reference
from test_builder_copy_refinement import choose
from test_builder_immutable_semantic_edits import source_bytes
from test_builder_prototype_publications import prepare_for_workflow, workflow_target  # noqa: F401


@pytest.fixture
def activity_owner(workflow_target):
    _, brief, _proof, _project, initial, index, op = reference("pm")
    workflow, root, planned = workflow_target
    store, previous = prepare_for_workflow(workflow, initial["semantic_document"], brief=brief)
    workflow.commit_prepared_prototype("scenario", root.name, previous["publication_ref"], expected_generation=planned["generation"])
    graph = SemanticGraphService(workflow)
    service = SemanticAdmissionService(graph)
    source = previous["compiled"]["semantic_document"]
    moment = source["layout"]["activity"]["moments"][index]
    labels = exact_order_captions(source, op["expected"])
    moving, stays = op["member_refs"]
    return workflow, root, store, previous, service, moment, op, labels, {
        "project_ref": "scenario:" + root.name, "expected_revision": previous["seed"]["revision"],
        "conversation_id": "activity.review.order", "thread_id": "prompt-project:scenario:" + root.name,
        "webspace_id": "desktop", "locale": "ru", "principal_scope": ["user:author"],
        "instruction": f'Move panel "{labels["en"][moving]}" before "{labels["en"][stays]}" in "{moment["label"]["en"]}" in English',
        "source_message_id": "m.presentation.order",
    }


def test_reviewed_member_order_derives_only_new_interface_brief_and_preserves_old_copy(activity_owner):
    _, _, _, prior, _service, moment, operation, labels, address = activity_owner
    source, brief = prior["compiled"]["semantic_document"], prior["brief"]
    parsed = parse_order_request(address["instruction"])
    assert plan_order_request(source, parsed)["ops"] == [operation]
    assert parse_order_request("Move panel without an exact name")["kind"] == "clarification"
    assert parse_order_request("Can we discuss panel arrangement?") is None
    assert plan_order_request(source, {**parsed, "move": "Unknown panel"})["status"] == "clarification_required"
    assert plan_order_request(source, {**parsed, "locale": "ru"})["status"] == "clarification_required"
    wrong_role = copy.deepcopy(source)
    owned = next(row for row in wrong_role["layout"]["activity"]["moments"] if row["id"] == moment["id"])
    owned["supporting_refs"].append(owned["focal_refs"].pop())
    assert plan_order_request(wrong_role, parsed)["status"] == "clarification_required"
    unnamed = copy.deepcopy(source)
    next(group for group in unnamed["layout"]["workspace"]["groups"]
         if "group:" + group["id"] in operation["expected"])["title"] = None
    assert plan_order_request(unnamed, parsed)["status"] == "clarification_required"
    new = derive_order_revision(source, brief, operation)
    assert new.layout_receipt["captions"] == labels
    assert {key for key in source if new.document[key] != source[key]} == {"layout", "brief_ref", "brief_digest"}
    expected = copy.deepcopy(brief)
    expected.update(brief_id=new.brief["brief_id"], digest=new.brief["digest"])
    expected["interface_context"]["layout"] = new.document["layout"]
    assert new.brief == expected
    with pytest.raises(BuilderWorkflowError, match="accepted Prototype interface context"):
        validate_semantic_prototype(new.document, brief=brief)
    assert validate_semantic_prototype(new.document, brief=new.brief) == new.document


def test_an_exact_human_decision_and_reviewed_inverse_create_two_real_successors(activity_owner, monkeypatch, tmp_path):
    workflow, root, store, original, service, _moment, operation, labels, address = activity_owner
    source = original["compiled"]["semantic_document"]
    source_files = source_bytes(root)
    before_process = workflow.lifecycle_state("scenario", root.name)
    desired = derive_order_revision(source, original["brief"], operation)
    decision = present_verbatim_review(service, **address)
    assert decision == present_verbatim_review(service, **address)
    assert decision["status"] == "review_ready"
    option_set, interaction = (decision[name] for name in ("option_set", "interaction"))
    assert "Сейчас: " + " → ".join(labels["ru"][ref] for ref in operation["expected"]) in interaction["prompt"]
    assert "После: " + " → ".join(labels["ru"][ref] for ref in operation["member_refs"]) in interaction["prompt"]
    meta = interaction["metadata"]
    review_address = {key: meta[key] for key in ("project_ref", "admission_id", "option_set_id")}
    read = service.read_option_review(**review_address)
    validate_review(read)
    [effect] = read["alternatives"]
    assert effect["facts"] == [{"kind": "presentation_order", "subject_ref": operation["ref"],
                                "property": "focal_refs", "captions": labels, "before": operation["expected"],
                                "after": operation["member_refs"]}]
    bad = copy.deepcopy(read)
    bad["alternatives"][0]["facts"][0]["captions"]["ru"][operation["expected"][0]] = " "
    from jsonschema import ValidationError
    with pytest.raises(ValidationError, match="same named members"):
        validate_review(bad)
    _, path = service._location(address["project_ref"], meta["admission_id"])
    retained = _read(path)
    assert retained["write_masks"] == [{"ref": operation["ref"], "properties": ["focal_refs"]}]
    request = retained["option_set"]["requests"][effect["choice_id"]]
    with pytest.raises(BuilderWorkflowError, match="does not match its Core-issued admission"):
        service.graph.apply(request)
    with pytest.raises(BuilderWorkflowError, match="exact trusted human decision"):
        service.apply_option_selection(**review_address, option_id=effect["choice_id"], response_id="fake",
                                       operation_digest=effect["effect_digest"])
    with pytest.raises(BuilderWorkflowError, match="does not admit a model proposal"):
        SemanticProposer(service).propose(project_ref=address["project_ref"], admission_id=meta["admission_id"], model="gpt-5")
    assert not _read(path).get("option_selection")
    assert workflow._committed_prototype_publication("scenario", root.name) == original

    adopted = choose(service, interaction, effect["choice_id"])
    assert adopted["status"] == "succeeded"
    outcome = adopted["outcome"]
    next_value = store.load(outcome["publication_ref"])
    assert next_value["seed"]["previous_publication_ref"] == original["publication_ref"]
    assert next_value["document"] == desired.document and next_value["brief"] == desired.brief
    assert next_value["compiled"]["locale_dictionaries"] == original["compiled"]["locale_dictionaries"]
    assert next_value["compiled"]["prototype_resources"] == original["compiled"]["prototype_resources"]
    assert next_value["seed"].get("source_scope") == original["seed"].get("source_scope")
    assert source_bytes(root) == source_files and store.load(original["publication_ref"]) == original
    assert workflow.lifecycle_state("scenario", root.name)["delivery"] == before_process["delivery"]
    inspected = service.graph.inspect(project_ref=address["project_ref"])
    assert inspected["status"] == "verified" and inspected["write_count"] == 1
    contract = Path(__file__).resolve().parents[1] / "src/adaos/abi/builder.semantic_inspector.v1.schema.json"
    Draft202012Validator(json.loads(contract.read_text(encoding="utf-8"))).validate(inspected)
    assert inspected["transaction"]["design_revision"]["decision"]["response_id"] == adopted["response_id"]
    assert inspected["transaction"]["design_revision"]["brief_digest"] == next_value["brief"]["digest"]
    # An already observed effect must not require a working compiler or
    # reducer (nor run them on a previous tool's retry).
    from adaos.services.builder import activity_order_revision, publication_semantic_edits, semantic_admission
    with monkeypatch.context() as unavailable_reducer:
        def unexpected(*_a, **_kw):
            pytest.fail("the already committed authored effect was recomputed")

        unavailable_reducer.setattr(publication_semantic_edits, "reduce_graph", unexpected)
        unavailable_reducer.setattr(activity_order_revision, "reduce_graph", unexpected)
        unavailable_reducer.setattr(semantic_admission, "compiler_digest", unexpected)
        repeated = service.graph.apply(request)
        assert repeated["replayed"] is True and repeated["publication_ref"] == outcome["publication_ref"]

    # A hypothetical later Prototype acceptance uses this authored order;
    # no Automation run starts merely because a different view was accepted.
    from adaos.services.builder.automation_sources import capture_automation_sources
    from adaos.services.skill_factory_sources import materialize_source_snapshot
    snapshot = capture_automation_sources(workflow=workflow, object_type="scenario", object_id=root.name,
        acceptance={"decision": "accepted", "revision": outcome["revision"], "webui_digest": outcome["artifact_digest"]},
        state_dir=workflow.state_dir, artifacts=[("scenario", root.name, root)], attachments=[], created_at="test")
    workspace = tmp_path / "order-later-handoff"
    materialize_source_snapshot(state_dir=workflow.state_dir, reference=snapshot, workspace=workspace)
    staged = workspace / "scenarios" / root.name
    assert json.loads((staged / "semantic.webui.json").read_text(encoding="utf-8")) == next_value["document"]
    assert json.loads((staged / "webui.json").read_text(encoding="utf-8")) == next_value["compiled"]["webui"]
    assert source_bytes(root) == source_files
    assert workflow.lifecycle_state("scenario", root.name)["automation"] == before_process["automation"]

    restored = present_verbatim_review(service, **{**address, "instruction": "Undo the last semantic change",
        "source_message_id": "m.presentation.order.reverse", "expected_revision": outcome["revision"]})
    [inverse] = restored["option_set"]["options"]
    reversal = choose(service, restored["interaction"], inverse["option_id"])
    newest = store.load(reversal["outcome"]["publication_ref"])
    assert newest["seed"]["previous_publication_ref"] == next_value["publication_ref"]
    assert newest["document"] == source and newest["brief"] == original["brief"]
