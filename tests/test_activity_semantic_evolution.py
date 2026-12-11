"""Authored moment order is reviewable meaning, never a renderer preference."""
from __future__ import annotations

import copy
from pathlib import Path

import pytest

from adaos.e2e.activity_experience_conformance import advisory_activity_reference
from adaos.sdk.builder import semantic_ui
from adaos.services.builder import semantic_graph
from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate, validate_semantic_prototype
from adaos.services.builder.workflow import BuilderWorkflowError
from adaos.services.builder_intent import capture_intent, compile_prototype_brief


ROOT = Path(__file__).resolve().parents[1]


def reference(name):
    candidate, brief, proof = advisory_activity_reference(ROOT, name)
    project = "project:ordered-" + name
    compiled = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref=project)
    document = compiled["semantic_document"]
    activity = document["layout"]["activity"]
    index = next(i for i, row in enumerate(activity["moments"]) if row["id"] == proof["moment"])
    moment = activity["moments"][index]
    old = list(moment["focal_refs"])
    op = {"seq": 1, "kind": semantic_graph.MOMENT_MEMBER_ORDER, "ref": "moment:" + moment["id"],
          "role": "focal", "expected": old, "member_refs": old[::-1]}
    return candidate, brief, proof, project, compiled, index, op


@pytest.mark.parametrize("name", ["builder", "pm"])
def test_review_single_moment_order_without_changing_roles_copy_or_owner(name):
    candidate, brief, proof, project, before, index, op = reference(name)
    document = before["semantic_document"]
    refs = [op["ref"]]
    exact = copy.deepcopy(document)
    exact["layout"]["activity"]["moments"][index]["focal_refs"] = op["member_refs"]
    reduced = semantic_ui.replay(document, [op], write_refs=refs)
    after = reduced["semantic_document"]
    assert after == exact
    assert reduced["graph_diff"]["write_refs"] == refs
    assert {row["ref"] for row in reduced["graph_diff"]["changes"]} == set(refs)
    assert reduced["write_set"] == [{"seq": 1, "kind": op["kind"], "ref": op["ref"], "property": "focal_refs",
                                     "before": op["expected"], "after": op["member_refs"]}]
    inverse = semantic_ui.replay(after, reduced["inverse_ops"], write_refs=refs)
    assert inverse["semantic_document"] == document
    assert semantic_graph.digest(inverse["semantic_document"]) == semantic_graph.digest(document)

    # A pure replay is not authority to replace the exact old accepted design.
    with pytest.raises(BuilderWorkflowError, match="accepted Prototype interface context"):
        validate_semantic_prototype(after, brief=brief)

    interface = copy.deepcopy(brief["interface_context"])
    interface["layout"] = copy.deepcopy(after["layout"])
    reviewed = compile_prototype_brief(capture_intent(brief["problem"]["value"]), interface_context=interface)
    candidate["layout"] = copy.deepcopy(after["layout"])
    if "brief_ref" in candidate:
        candidate["brief_ref"] = reviewed["brief_id"]
    if "brief_digest" in candidate:
        candidate["brief_digest"] = reviewed["digest"]
    next_ui = compile_semantic_prototype_candidate(candidate, brief=reviewed, project_ref=project)
    assert before["locale_dictionaries"] == next_ui["locale_dictionaries"]
    assert next_ui["semantic_document"]["layout"] == after["layout"]
    for key in ("capability_surfaces", "resources", "relationships", "views", "commands", "automation_requirements"):
        assert next_ui["semantic_document"][key] == document[key]

    focal = proof["heading"].removesuffix("-heading") + "-focal"
    def page(compiled):
        return compiled["webui"]["ui"]["application"]["desktop"]["pageSchema"]
    def widgets(compiled):
        return {row["id"]: row for row in page(compiled)["widgets"]}
    old_widgets, new_widgets = widgets(before), widgets(next_ui)
    old_focal, new_focal = old_widgets.pop(focal), new_widgets.pop(focal)
    expected_order = ["workspace-group-" + ref[6:] if ref.startswith("group:") else ref[8:] for ref in op["member_refs"]]
    assert [row["id"] for row in new_focal["children"]] == expected_order
    assert new_focal == {**old_focal, "children": list(reversed(old_focal["children"]))}
    assert old_widgets == new_widgets
    assert page(before)["initialState"] == page(next_ui)["initialState"]


@pytest.mark.parametrize("fault,error", [
    ("stale", "precondition"), ("other_role", "same role"), ("scope", "outside"),
    ("decision", "invalid semantic operation"), ("duplicate", "invalid semantic operation"),
])
def test_moment_order_rejects_stale_unknown_or_cross_role_members(fault, error):
    _, _, _, _, before, _, op = reference("pm")
    refs = [op["ref"]]
    if fault == "stale":
        op["expected"] = list(reversed(op["expected"]))
    elif fault == "other_role":
        op["member_refs"][0] = "surface:pm-metric"  # An actual supporting member is not a focal member.
    elif fault == "scope":
        refs = ["activity:pm-launch"]
    elif fault == "decision":
        op["role"] = "decision"
    else:
        op["member_refs"][0] = op["member_refs"][1]
    with pytest.raises(BuilderWorkflowError, match=error):
        semantic_ui.replay(before["semantic_document"], [op], write_refs=refs)


def test_moment_order_does_not_enter_unreviewed_managed_apply():
    _, _, _, _, before, _, op = reference("builder")
    document = before["semantic_document"]
    request = {"schema": semantic_graph.SCHEMA, "project_ref": "scenario:builder", "change_id": "CH-order",
               "transaction_id": "reviewed-only", "source_revision": "001", "base_hash": semantic_graph.digest(document),
               "expected_generation": 1, "write_refs": [op["ref"]], "ops": [op]}
    # Refusal occurs before the mutable workspace or an admission is touched.
    with pytest.raises(BuilderWorkflowError, match="reviewed accepted design"):
        semantic_graph.SemanticGraphService(None).apply(request)


def test_supporting_order_keeps_primary_work_and_decision_fixed():
    candidate, prior, proof = advisory_activity_reference(ROOT, "pm")
    # A separately reviewed test design starts with two independent supporting
    # observations, while the parallel execution group remains focal.
    moment = candidate["layout"]["activity"]["moments"][0]
    moment["focal_refs"].remove("surface:executors")
    moment["supporting_refs"].append("surface:executors")
    interface = copy.deepcopy(prior["interface_context"])
    interface["layout"] = copy.deepcopy(candidate["layout"])
    brief = compile_prototype_brief(capture_intent(prior["problem"]["value"]), interface_context=interface)
    compiled = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref="project:ordered-supporting")
    source = compiled["semantic_document"]
    old = list(moment["supporting_refs"])
    ref = "moment:" + proof["moment"]
    op = {"seq": 1, "kind": semantic_graph.MOMENT_MEMBER_ORDER, "role": "supporting", "ref": ref,
          "expected": old, "member_refs": old[::-1]}
    replay = semantic_ui.replay(source, [op], write_refs=[ref])
    expected = copy.deepcopy(source)
    expected["layout"]["activity"]["moments"][0]["supporting_refs"] = old[::-1]
    assert replay["semantic_document"] == expected
    assert replay["write_set"][0]["property"] == "supporting_refs"
    assert semantic_ui.replay(expected, replay["inverse_ops"], write_refs=[ref])["semantic_document"] == source
