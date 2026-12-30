"""Exercise the native composition of an exact result and its next decision."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from adaos.e2e.composable_workspace_conformance import (
    native_reference_candidate,
    native_workspace_generation_inputs,
    workspace_analytics_reference,
    workspace_preview_reference,
    workspace_result_review_reference,
)
from adaos.services.builder.semantic_graph_model import semantic_document_to_graph, semantic_graph_to_document
from adaos.services.builder.semantic_prototype import (
    SemanticPrototypeValidationError,
    compile_semantic_prototype_candidate,
    validate_semantic_prototype,
)
from adaos.services.ui_component_contracts import component_context_for_workspace
from adaos.services.ui_widget_inputs import flatten_widgets


FIXTURES = Path(__file__).parent / "fixtures/composable_workspaces"


@pytest.fixture
def review_reference():
    candidate, brief = (json.loads((FIXTURES / f"pm.{name}.json").read_text(encoding="utf-8"))
                        for name in ("candidate", "brief"))
    return workspace_result_review_reference(*workspace_analytics_reference(*workspace_preview_reference(candidate, brief, "pm")))


def test_native_builder_routes_each_revision_to_its_declared_viewer_and_decision(review_reference, tmp_path):
    candidate, brief = review_reference
    prepared, _, _, submissions = native_workspace_generation_inputs(brief, journal_dir=tmp_path)
    assert submissions == 1 and prepared["interpretation_receipt"]["provider_calls"] == 0
    approved = prepared["prototype_brief"]
    context = component_context_for_workspace(approved)
    assert context["pin"]["family_sources"][1]["version"] == "1.12.0"
    assert {"ui.list", "layout.group", "feedback.taskProgress", "visual.workspacePreview"} <= set(context["required_ids"])
    result = compile_semantic_prototype_candidate(native_reference_candidate(candidate, prepared), brief=approved)
    document = result["semantic_document"]
    graph = semantic_document_to_graph(document, brief=approved)
    assert semantic_graph_to_document(graph, brief=approved) == document
    edges = {(edge["source"], edge["relation"], edge["target"]) for edge in graph["edges"] if edge["dependency"]}
    assert {("surface:executors", "result_viewer.result_ref", "surface:pm-preview-slot"),
            ("surface:executors", "result_viewer.result_ref", "surface:site-edition-prior"),
            ("surface:executors", "result_viewer.decision_ref", "surface:pm-next")} <= edges

    page = result["webui"]["ui"]["application"]["desktop"]["pageSchema"]
    widgets = {widget["id"]: widget for widget in flatten_widgets(page["widgets"])}
    collection = widgets["executors-collection"]
    cursor = collection["inputs"]["selectedStateKey"]
    assert collection["inputs"]["revisionKey"] == "revision"
    assert page["initialState"][cursor] == "executor-site"
    assert collection["actions"] == [{"on": "select", "type": "updateState", "params": {cursor: "$event.id"}}]
    items = {row["id"]: row for row in collection["dataSource"]["value"]}
    assert items["executor-site"]["revision"] == "02"
    assert items["executor-site-prior"]["revision"] == "01"
    assert items["executor-app"]["current"] is True and items["executor-site"]["current"] is False
    assert items["executor-video"]["disabled"] is True
    assert widgets["site-edition-prior"]["visibleIf"] == f"$state.{cursor} === 'executor-site-prior'"
    assert widgets["site-edition-current"]["visibleIf"] == widgets["pm-next"]["visibleIf"] == f"$state.{cursor} === 'executor-site'"
    assert widgets["pm-preview-slot"]["visibleIf"] == f"$state.{cursor} === 'executor-app'"
    assert "next_action" not in widgets["pm-next"]["dataSource"]["value"]
    assert "actions" not in widgets["pm-next"]
    assert all(result["source_map"]["surface:" + identity][0].endswith(".@executors.children.@" + identity)
               for identity in ("pm-next", "pm-preview-slot", "site-edition-current"))


@pytest.mark.parametrize(("fault", "code"), [
    ("duplicate_target", "semantic.result_target_duplicated"),
    ("wrong_target", "semantic.result_target_invalid"),
    ("no_body", "semantic.result_body_required"),
    ("missing_revision", "semantic.result_revision_required"),
    ("missing_question", "semantic.surface_decision_question_required"),
])
def test_result_review_refuses_ambiguous_revision_and_decision_associations(review_reference, fault, code):
    candidate, brief = review_reference
    document = copy.deepcopy(compile_semantic_prototype_candidate(candidate, brief=brief)["semantic_document"])
    surfaces = {surface["id"]: surface for surface in document["capability_surfaces"]}
    current, previous, *_ = surfaces["executors"]["fixture"]["items"]
    if fault == "duplicate_target":
        previous["result_ref"] = current["result_ref"]
    elif fault == "wrong_target":
        current["decision_ref"] = "surface:pm-operation"
    elif fault == "no_body":
        current["result_ref"] = None
    elif fault == "missing_revision":
        current["revision"] = " "
    else:
        surfaces["pm-next"]["fixture"]["question"] = None
    with pytest.raises(SemanticPrototypeValidationError) as failure:
        validate_semantic_prototype(document, brief=brief)
    assert code in {item["code"] for item in failure.value.findings}
