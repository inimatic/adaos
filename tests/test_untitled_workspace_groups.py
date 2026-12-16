"""A structural group has an explicit absent title, not a meaningless translation."""
from __future__ import annotations

import copy

import pytest
from jsonschema import Draft202012Validator

from adaos.services.builder.activity_design_proposal import PROFILE_AUTO, PROFILE_V4, PROFILE_V5, proposal_contract
from adaos.services.builder.generation_profiles import profile_metadata
from adaos.services.builder.semantic_graph_model import semantic_document_to_graph, semantic_graph_to_document
from adaos.services.builder.semantic_prototype import (
    compile_semantic_prototype,
    semantic_prototype_provider_contract,
    validate_semantic_prototype,
)
from adaos.services.builder.semantic_surfaces import document_workspace_contract
from adaos.services.builder.semantic_workspace import workspace_layout_findings
from adaos.services.builder.task_interpretation import admit_interpretation, interpretation_contract
from adaos.services.builder.task_spec import seal
from adaos.services.builder.workflow import BuilderWorkflowError
from adaos.services.ui_component_contracts import component_context_for_workspace, component_contract_findings, project_workspace_component_contract
from adaos.services.ui_widget_inputs import widget_input_findings
from test_activity_design_proposal import prepared, tr
from test_semantic_workspace import workspace_document


def source_package(layout="stack", title=None):
    intent, _seed, task, base, design = prepared()
    design["activity"]["moments"][0].update(advice=None, focal_refs=["group:inventory"])
    design["groups"] = [{"id": "inventory", "title": title, "layout": layout,
                         "columns": 2 if layout == "grid" else None,
                         "expanded": False if layout == "disclosure" else None,
                         "surface_ids": ["readiness-summary"]}]
    return intent, task, base, design


@pytest.mark.parametrize("layout", ["stack", "row", "grid"])
def test_v5_authoring_distinguishes_structural_grouping_from_an_essential_label(layout):
    intent, task, base, design = source_package(layout)
    v4 = seal({**task, "activity_design_profile": PROFILE_V4})
    v5 = seal({**task, "activity_design_profile": PROFILE_V5})
    assert profile_metadata("s2-inline-activity-observation-v5")["builder_activity_design_profile"] == PROFILE_V5
    assert profile_metadata(None) == {}
    assert not Draft202012Validator(proposal_contract(v4)).is_valid(design)
    assert Draft202012Validator(proposal_contract(v5)).is_valid(design)
    for strict in (False, True):
        contract = interpretation_contract(task=v5, provider=strict)
        expected = copy.deepcopy({**base, "activity_design": design})
        if strict:
            for requirement in expected["requirements"]:
                requirement["reaffirms"] = []
        Draft202012Validator(contract).validate(expected)
    post, brief = admit_interpretation(v5, {**base, "activity_design": design}, intent)
    adopted = brief["interface_context"]["layout"]["workspace"]["groups"][0]
    assert adopted["id"] == "inventory" and adopted["layout"] == layout and adopted["title"] is None
    assert adopted["members"] == [{"ref": "surface:readiness-summary", "slot": "body"}]
    assert post["reviewed_interface_context"] == brief["interface_context"]
    named = copy.deepcopy(design)
    named["groups"][0]["title"] = tr("Readiness", "Готовность")
    _, prior = admit_interpretation(v5, {**base, "activity_design": named}, intent)
    new_task, named_task = (copy.deepcopy(value["task_contract"]) for value in (brief, prior))
    assert new_task.pop("proposal_digest") != named_task.pop("proposal_digest")
    assert new_task == named_task
    assert brief["operations"] == prior["operations"] == []
    assert "layout" not in semantic_prototype_provider_contract(version="v2", brief=brief)["properties"]
    assert component_context_for_workspace(brief)["pin"]["family_sources"][1]["version"] == "1.10.0"
    assert component_context_for_workspace(prior)["pin"]["family_sources"][1]["version"] != "1.10.0"
    auto = proposal_contract(seal({**task, "activity_design_profile": PROFILE_AUTO}))
    assert not Draft202012Validator(auto).is_valid({"kind": "observation", "proposal": design})


@pytest.mark.parametrize(("layout", "title"), [
    ("section", None), ("disclosure", None), ("stack", tr("", "")), ("row", tr("   ", "   ")),
])
def test_untitled_is_not_a_blank_label_or_an_accessibility_fallback(layout, title):
    _intent, task, _base, design = source_package(layout, title)
    v5 = seal({**task, "activity_design_profile": PROFILE_V5})
    assert not Draft202012Validator(proposal_contract(v5)).is_valid(design)
    doc = workspace_document()
    group = doc["layout"]["workspace"]["groups"][0]
    group.update(title=title, layout=layout, expanded=True if layout == "disclosure" else None)
    with pytest.raises(BuilderWorkflowError):
        validate_semantic_prototype(doc)
    assert any("group_title" in row["code"] for row in workspace_layout_findings(doc["layout"]))


def test_structural_workspace_group_has_no_fake_caption_or_locale_key_and_keeps_every_owner():
    doc = workspace_document()
    group = doc["layout"]["workspace"]["groups"][0]
    group["layout"] = "stack"
    initial = compile_semantic_prototype(doc, project_ref="project:structural-workspace")
    group["title"] = None
    upgraded = compile_semantic_prototype(doc, project_ref="project:structural-workspace")
    assert upgraded["semantic_document"]["layout"]["workspace"]["groups"][0]["title"] is None
    graph = semantic_document_to_graph(upgraded["semantic_document"])
    assert semantic_graph_to_document(graph) == upgraded["semantic_document"]
    provenance = upgraded["webui"]["ui"]["application"]["desktop"]["pageSchema"]["meta"]["builder"]["workspace_component_contract"]
    assert provenance == project_workspace_component_contract("1.10.0")["provenance"]
    assert document_workspace_contract(upgraded["semantic_document"])["version"] == provenance["version"]

    def rendered_group(value):
        page = value["webui"]["ui"]["application"]["desktop"]["pageSchema"]
        return next(row for row in page["widgets"] if row["id"] == "workspace-group-records")

    before, after = rendered_group(initial), rendered_group(upgraded)
    key = before["title_i18n"]["key"]
    assert "title" not in after and "title_i18n" not in after and "actions" not in after
    assert after == {name: value for name, value in before.items() if name not in ("title", "title_i18n")}
    assert all(upgraded["locale_dictionaries"][locale] == {
        k: v for k, v in values.items() if k != key} for locale, values in initial["locale_dictionaries"].items())
    assert upgraded["source_map"] == initial["source_map"]
    assert upgraded["prototype_resources"] == initial["prototype_resources"]
    assert upgraded["semantic_document"]["commands"] == initial["semantic_document"]["commands"]
    assert not widget_input_findings(upgraded["webui"]) and not component_contract_findings(upgraded["webui"])


def test_retained_advice_grammar_does_not_inherit_the_new_authoring_port():
    retained = project_workspace_component_contract("1.9.0")
    structural = project_workspace_component_contract("1.10.0")
    assert project_workspace_component_contract("1.1.0")["provenance"]["workspace_composition_grammar_digest"] == (
        "sha256:54437de1adbf3cc227313c26e02be2743bc2c473a9a275021a754e213937e798"
    )
    assert retained["provenance"]["workspace_composition_grammar_digest"] == (
        "sha256:f516c57a7b7589fc31fcfa785a31ab1d11d2f2a5394ed95da1d274b2df9f4b0f"
    )
    assert structural["provenance"]["workspace_composition_grammar_digest"] != retained["provenance"]["workspace_composition_grammar_digest"]
    for profile in (retained, structural):
        assert profile["validation_index"]["layout.group"]["properties"] == retained["validation_index"]["layout.group"]["properties"]
