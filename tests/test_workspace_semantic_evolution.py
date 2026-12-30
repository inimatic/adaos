"""Checked workspace evolution: local surface transactions and reviewed topology.

Pure layout candidates never bypass the accepted Brief's exact design.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from adaos.sdk.builder import semantic_ui as sdk
from adaos.services.builder import semantic_graph as graph
from adaos.services.builder.semantic_admission import SemanticAdmissionService, PROPOSAL_SCHEMA
from adaos.services.builder.semantic_proposer import provider_contract
from adaos.services.builder.semantic_prototype import (
    compile_semantic_prototype, compile_semantic_prototype_candidate, validate_semantic_prototype,
)
from adaos.services.builder.workflow import BuilderWorkflowError, BuilderWorkflowService
from adaos.services.builder_intent import capture_intent, compile_prototype_brief
from adaos.services.ui_widget_inputs import flatten_widgets


FIXTURES = Path(__file__).parent / "fixtures/composable_workspaces"
ABI = Path(__file__).resolve().parents[1] / "src/adaos/abi"
REF = "surface:editions"
PROJECT = "scenario:cw_builder"
PROPERTY = graph.INSPECTION_PROPERTY
KIND = graph.INSPECTION_SELECTION


def fixture(kind, name="builder"):
    return json.loads((FIXTURES / f"{name}.{kind}.json").read_text(encoding="utf8"))


def inspection(document):
    return graph.inspection_surface(document, REF)


def selection(expected="artifact-work-r2", value="artifact-old-r1", **extra):
    return {"seq": 1, "kind": KIND, "ref": REF, "expected": expected, "value": value, **extra}


def test_local_selection_replay_preserves_fixture_records_and_accepted_layout():
    document = fixture("semantic.webui")
    reduced = sdk.replay(document, [selection()], write_refs=[REF])
    after = reduced["semantic_document"]
    expected = copy.deepcopy(document)
    inspection(expected)["fixture"]["initial_selection_ref"] = "artifact-old-r1"
    inspection(expected)["proof"]["selected_ref"] = "artifact-old-r1"
    assert after == expected
    assert reduced["graph_diff"]["write_refs"] == [REF]
    assert reduced["write_set"][0]["derived_properties"] == ["proof.selected_ref"]
    assert sdk.replay(after, reduced["inverse_ops"], write_refs=[REF])["semantic_document"] == document
    compiled = compile_semantic_prototype(after, brief=fixture("brief"), project_ref="project:cw_builder")
    page = compiled["webui"]["ui"]["application"]["desktop"]["pageSchema"]
    widgets = flatten_widgets(page["widgets"])
    detail = next(widget for widget in widgets if widget["id"] == "editions-inspection")
    key = detail["inputs"]["selectedStateKey"]
    assert page["initialState"][key] == "artifact-old-r1"
    assert detail["inputs"]["selectionMatch"] == "exact"


@pytest.mark.parametrize("op,refs,error", [
    (selection(expected="artifact-old-r1"), [REF], "precondition"),
    (selection(value="artifact-future-r3"), [REF], "eligible exact"),
    (selection(value="made-up-id"), [REF], "eligible exact"),
    (selection(), ["surface:builder-dialogue"], "outside"),
    (selection(ref="surface:builder-dialogue"), ["surface:builder-dialogue"], "fixture inspection"),
])
def test_inspection_edit_does_not_change_owner_or_accept_an_ineligible_default(op, refs, error):
    with pytest.raises(BuilderWorkflowError, match=error):
        sdk.replay(fixture("semantic.webui"), [op], write_refs=refs)


def test_empty_local_selection_and_surface_title_are_bounded_changes():
    document = fixture("semantic.webui")
    ops = [selection(value=None), {"seq": 2, "kind": "label.set", "ref": REF,
         "locale": "en", "expected": "Editions", "text": "Revisions to inspect"}]
    result = sdk.replay(document, ops, write_refs=[REF])
    after = result["semantic_document"]
    assert inspection(after)["fixture"]["initial_selection_ref"] is None
    assert inspection(after)["proof"]["selected_ref"] is None
    assert inspection(after)["title"]["en"] == "Revisions to inspect"
    assert inspection(after)["title"]["ru"] == inspection(document)["title"]["ru"]
    assert result["graph_diff"]["write_refs"] == [REF]
    assert sdk.replay(after, result["inverse_ops"], write_refs=[REF])["semantic_document"] == document


def workspace_ops(document):
    workspace = document["layout"]["workspace"]
    group = workspace["groups"][0]
    members = [item["ref"] for item in group["members"]]
    basic = workspace["mode_switcher"]["modes"][0]
    return [
        {"seq": 1, "kind": "workspace.group.members.reorder", "ref": "group:" + group["id"],
         "expected": members, "member_refs": list(reversed(members))},
        {"seq": 2, "kind": "workspace.mode.regions.set", "ref": "mode:" + basic["id"],
         "expected": basic["region_refs"], "region_refs": [*basic["region_refs"], "inspector"]},
        {"seq": 3, "kind": "workspace.initial_mode.set", "ref": "workspace:" + document["document_id"],
         "expected": "basic", "value": "pro"},
    ]


def test_workspace_topology_replay_is_reversible_and_requires_a_reviewed_design_revision():
    before = fixture("semantic.webui")
    ops = workspace_ops(before)
    refs = [op["ref"] for op in ops]
    result = sdk.replay(before, ops, write_refs=refs)
    after = result["semantic_document"]
    assert set(result["graph_diff"]["write_refs"]) == set(refs)
    for key in before:
        if key != "layout":
            assert after[key] == before[key]
    group = after["layout"]["workspace"]["groups"][0]
    assert [member["ref"] for member in group["members"]] == ops[0]["member_refs"]
    assert {member["ref"]: member["slot"] for member in group["members"]} == {
        member["ref"]: member["slot"] for member in before["layout"]["workspace"]["groups"][0]["members"]}
    assert sdk.replay(after, result["inverse_ops"], write_refs=refs)["semantic_document"] == before
    with pytest.raises(BuilderWorkflowError, match="accepted Prototype interface context"):
        validate_semantic_prototype(after, brief=fixture("brief"))

    # Normal full-candidate path acknowledges a changed accepted design,
    # rather than treating the pure replay as authority to publish an edit.
    old_brief = fixture("brief")
    intent = capture_intent(old_brief["problem"]["value"])
    interface = copy.deepcopy(old_brief["interface_context"])
    interface["layout"] = copy.deepcopy(after["layout"])
    reviewed = compile_prototype_brief(intent, interface_context=interface)
    candidate = fixture("candidate")
    # The provider candidate identifies the accepted Brief by exact ref/digest.
    candidate["layout"] = interface["layout"]
    if "brief_ref" in candidate:
        candidate["brief_ref"] = reviewed["brief_id"]
    if "brief_digest" in candidate:
        candidate["brief_digest"] = reviewed["digest"]
    compiled = compile_semantic_prototype_candidate(candidate, brief=reviewed, project_ref="project:cw_builder")
    assert compiled["semantic_document"]["layout"] == after["layout"]
    assert compiled["semantic_document"]["capability_surfaces"] == before["capability_surfaces"]


def test_nested_group_reorder_preserves_slots_and_is_reversible():
    from adaos.e2e.composable_workspace_conformance import workspace_analytics_reference

    candidate, brief = workspace_analytics_reference(fixture("candidate", "pm"), fixture("brief", "pm"))
    before = compile_semantic_prototype_candidate(candidate, brief=brief)["semantic_document"]
    group = before["layout"]["workspace"]["groups"][0]
    group["members"][1]["slot"] = "footer"
    ref = f"group:{group['id']}"
    members = [member["ref"] for member in group["members"]]
    op = {"seq": 1, "kind": "workspace.group.members.reorder", "ref": ref,
          "expected": members, "member_refs": members[::-1]}
    refs = [ref]
    result = sdk.replay(before, [op], write_refs=refs)
    after = result["semantic_document"]
    assert result["graph_diff"]["write_refs"] == refs
    assert after["layout"]["workspace"]["groups"][0]["members"] == group["members"][::-1]
    assert after["capability_surfaces"] == before["capability_surfaces"]
    assert sdk.replay(after, result["inverse_ops"], write_refs=refs)["semantic_document"] == before


@pytest.mark.parametrize("fault,error", [
    ("member_invention", "preserve exactly"),
    ("mode_toolbar", "toolbar"),
    ("unknown_mode", "initial mode"),
    ("out_of_scope", "outside"),
])
def test_pure_workspace_edits_fail_closed(fault, error):
    doc = fixture("semantic.webui")
    ops = workspace_ops(doc)
    if fault == "member_invention":
        op = {**ops[0], "member_refs": [*ops[0]["member_refs"][:-1], "surface:unbound"]}
    elif fault == "mode_toolbar":
        op = {**ops[1], "region_refs": [region for region in ops[1]["region_refs"] if region != "toolbar"]}
    elif fault == "unknown_mode":
        op = {**ops[2], "value": "missing"}
    else:
        op = ops[0]
    with pytest.raises(BuilderWorkflowError, match=error):
        sdk.replay(doc, [{**op, "seq": 1}], write_refs=[op["ref"]] if fault != "out_of_scope" else [REF])


@pytest.fixture
def workspace_project(tmp_path):
    skills = tmp_path / "skills"
    root = tmp_path / "scenarios" / "cw_builder"
    root.mkdir(parents=True)
    skills.mkdir()
    document = fixture("semantic.webui")
    compiled = compile_semantic_prototype(document, brief=fixture("brief"), project_ref="project:cw_builder")
    values = {"semantic.webui.json": document, "webui.json": compiled["webui"],
              "scenario.json": {"id": root.name, "version": "0.1.0", "ui": {"manifest": "webui.json"}}}
    for name, value in values.items():
        (root / name).write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")
    (root / "scenario.yaml").write_text("id: cw_builder\nversion: 0.1.0\n", encoding="utf8")
    (root / "ui_revisions").mkdir()
    (root / "ui_revisions/001.json").write_text("{}", encoding="utf8")
    (root / "ui_revisions/current.txt").write_text("001\n", encoding="utf8")
    for locale, messages in compiled["locale_dictionaries"].items():
        path = root / f"assets/i18n/{locale}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(messages, ensure_ascii=False), encoding="utf8")
    workflow = BuilderWorkflowService(skills, root.parent, state_dir=tmp_path / "state")
    workflow.transition("scenario", root.name, "plan_change_set", metadata={
        "change_set_id": "workspace-change", "request": "Inspect a different retained fixture edition",
        "issues": [{"issue_id": "presentation", "title": "Local inspection default", "lane": "prototype",
                    "acceptance_criteria": ["The owner observations remain unchanged."]}]})
    return graph.SemanticGraphService(workflow), workflow, root, document


def begin(service, message="source-1"):
    return service.begin(project_ref=PROJECT, instruction="Use the other retained fixture as the initial inspection.",
        source_message_id=message, write_refs=[REF], write_properties={REF: [PROPERTY]},
        operation_kinds=[KIND])


def proposal(value="artifact-old-r1"):
    return {"schema": PROPOSAL_SCHEMA, "status": "proposed", "message": "",
            "ops": [{"kind": KIND, "ref": REF, "value": value}]}


def test_persistent_surface_transaction_derives_proof_scope_and_preserves_replay(workspace_project):
    graph_service, workflow, root, before = workspace_project
    service = SemanticAdmissionService(graph_service)
    with pytest.raises(BuilderWorkflowError, match="unsupported or unknown"):
        service.begin(project_ref=PROJECT, instruction="Select another", source_message_id="unscoped",
            write_refs=[REF], operation_kinds=[KIND])
    packet = begin(service)
    assert packet["write_masks"] == [{"ref": REF, "properties": [PROPERTY]}]
    target = packet["context"]["targets"][0]
    assert target["values"] == {PROPERTY: "artifact-work-r2"}
    assert target["allowed_values"][PROPERTY] == [None, "artifact-old-r1", "artifact-work-r2"]
    assert set(packet["authoring_discovery"]["required_closure"]) == {"ui.list", "ui.actions", "item.details", "layout.group"}
    schema = provider_contract(packet)
    Draft202012Validator(schema).validate(proposal())
    assert not Draft202012Validator(schema).is_valid(proposal("artifact-future-r3"))
    with pytest.raises(BuilderWorkflowError, match="eligible exact"):
        service.prepare(project_ref=PROJECT, admission_id=packet["admission_id"], proposal=proposal("artifact-future-r3"))
    prepared = service.prepare(project_ref=PROJECT, admission_id=packet["admission_id"], proposal=proposal())
    request = prepared["request"]
    assert request["ops"][0]["expected"] == "artifact-work-r2"
    result = graph_service.apply(request)
    assert result["revision"] == "002"
    assert graph_service.apply(request)["replayed"] is True
    after = json.loads((root / "semantic.webui.json").read_text(encoding="utf8"))
    assert inspection(after)["fixture"]["items"] == inspection(before)["fixture"]["items"]
    assert after["layout"] == before["layout"]
    assert result["semantic_graph_diff"]["write_refs"] == [REF]
    assert sdk.replay(after, result["inverse_ops"], write_refs=[REF])["semantic_document"] == before
    packet = graph_service.inspect(project_ref=PROJECT)
    Draft202012Validator(json.loads((ABI / "builder.semantic_inspector.v1.schema.json").read_text(encoding="utf8"))).validate(packet)
    assert packet["status"] == "verified" and packet["write_set"][0]["derived_properties"] == ["proof.selected_ref"]
    assert workflow.current_prototype_revision("scenario", "cw_builder") == "002"


def test_direct_transactions_cannot_bypass_design_or_fixture_admission(workspace_project):
    graph_service, workflow, root, document = workspace_project
    projection = workflow.describe("scenario", "cw_builder")
    base = {"schema": graph.SCHEMA, "project_ref": PROJECT, "change_id": "workspace-change",
            "source_revision": "001", "base_hash": graph.digest(document),
            "expected_generation": projection["generation"], "transaction_id": "direct-edit"}
    pure = workspace_ops(document)[0]
    with pytest.raises(BuilderWorkflowError, match="reviewed accepted design"):
        graph_service.apply({**base, "write_refs": [pure["ref"]], "ops": [pure]})
    with pytest.raises(BuilderWorkflowError, match="Core-issued property admission"):
        graph_service.apply({**base, "write_refs": [REF], "ops": [selection()]})
    assert (root / "ui_revisions/current.txt").read_text(encoding="utf8").strip() == "001"
