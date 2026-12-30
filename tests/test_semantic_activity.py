"""Purpose-first semantic activity, native admission and exact local projection."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from adaos.e2e.activity_experience_conformance import (
    activity_reference, reviewed_activity_native_task, native_activity_oracle, parameterized_activity_reference,
)
from adaos.e2e.composable_workspace_conformance import native_reference_candidate, native_workspace_generation_inputs
from adaos.services.builder.semantic_activity import ACTIVITY_DEFINITIONS
from adaos.services.builder.semantic_graph_model import semantic_document_to_graph, semantic_graph_to_document, semantic_graph_dependency_closure
from adaos.services.builder.semantic_prototype import (
    compile_semantic_prototype, compile_semantic_prototype_candidate, semantic_prototype_provider_contract,
    validate_semantic_prototype, SemanticPrototypeValidationError,
)
from adaos.services.builder.workflow import BuilderWorkflowError
from adaos.services.ui_component_contracts import component_context_for_workspace, component_contract_findings
from adaos.services.ui_widget_inputs import flatten_widgets, widget_input_findings
from adaos.services.webui_layout import layout_v2_findings


ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT / "src/adaos/integrations/adaos-client/src/app/testing/fixtures/activity-experience"


@pytest.fixture(scope="module", params=["builder", "pm"])
def compiled(request):
    name = request.param
    candidate, brief = activity_reference(ROOT, name)
    return name, candidate, brief, compile_semantic_prototype_candidate(
        candidate, brief=brief, project_ref=f"fixture:activity-{name}")


def page_of(result):
    return result["webui"]["ui"]["application"]["desktop"]["pageSchema"]


def test_activity_schema_and_provenance_are_opt_in():
    schemas = [json.loads((ROOT / "src/adaos/abi" / name).read_text(encoding="utf-8")) for name in
        ("webui.semantic.v2.schema.json", "builder.semantic_prototype_candidate.v2.schema.json", "builder.prototype_brief.v1.schema.json")]
    for schema in schemas:
        Draft202012Validator.check_schema(schema)
    for name in ACTIVITY_DEFINITIONS:
        assert all(schema["$defs"][name] == schemas[0]["$defs"][name] for schema in schemas)
    legacy = semantic_prototype_provider_contract(version="v2")
    assert "activity" not in legacy["$defs"]["layout"]["properties"]
    assert not set(ACTIVITY_DEFINITIONS) & legacy["$defs"].keys()
    assert "activity" not in legacy["$defs"]["semanticRef"]["properties"]["kind"]["enum"]
    assert "moment" not in legacy["$defs"]["semanticRef"]["properties"]["kind"]["enum"]
    candidate, brief = activity_reference(ROOT, "builder")
    provider = semantic_prototype_provider_contract(version="v2", brief=brief)
    assert "activity" in provider["$defs"]["layout"]["required"]
    assert "activity" in provider["$defs"]["semanticRef"]["properties"]["kind"]["enum"]
    assert component_context_for_workspace(brief)["pin"]["family_sources"][1]["version"] == "1.3.0"
    assert "geometry" not in provider["$defs"]["activityExperience"]["properties"]
    assert "activityGeometry" not in provider["$defs"]


def adjustable_activity():
    from adaos.services.builder_intent import capture_intent, compile_prototype_brief
    candidate, previous = parameterized_activity_reference(ROOT, "builder")
    candidate["layout"]["activity"]["geometry"] = {"region_refs": ["dialogue"], "viewport_refs": ["surface:preview-slot"]}
    interface = copy.deepcopy(previous["interface_context"])
    interface["layout"] = copy.deepcopy(candidate["layout"])
    return candidate, compile_prototype_brief(capture_intent(previous["problem"]["value"]), interface_context=interface)


def test_adjustable_activity_profile_lowers_bounded_stable_presentation_without_owner_effects(tmp_path):
    candidate, brief = adjustable_activity()
    provider = semantic_prototype_provider_contract(version="v2", brief=brief)
    assert "activityGeometry" in provider["$defs"]
    assert "geometry" in provider["$defs"]["activityExperience"]["required"]
    assert component_context_for_workspace(brief)["pin"]["family_sources"][1]["version"] == "1.5.0"
    prepared, _, wire, _ = native_workspace_generation_inputs(brief, journal_dir=tmp_path)
    strict = native_reference_candidate(candidate, prepared)
    Draft202012Validator(wire["format"]["schema"]).validate(strict)
    result = compile_semantic_prototype_candidate(strict, brief=prepared["prototype_brief"])
    doc, page = result["semantic_document"], page_of(result)
    assert result["validation"]["ok"] and not component_contract_findings(result["webui"])
    for config in [page["layout"], *page["layout"]["variants"]]:
        for region in config["regions"]:
            if region["id"] == "dialogue":
                assert region["size"] == {"minPx": 280, "preferredPx": 360, "maxPx": 440, "grow": 0,
                                          "resizable": True, "remember": True, "preferenceMode": "scoped"}
    preview = next(row for row in flatten_widgets(page["widgets"]) if row["id"] == "preview-slot")
    assert preview["inputs"] == {"viewportSize": {"minPx": 280, "preferredPx": 420, "maxPx": 960,
                                                    "remember": True, "preferenceMode": "scoped"}}
    assert preview["dataSource"]["value"]["status"] == "not_selected" and not preview.get("actions")
    assert not result["automation_requirements"]
    family = result["contract_lowering"]["workspace_family"]
    assert family["source"]["version"] == "1.5.0"
    relation = next(row for row in family["relations"] if row["mapping_id"] == "workspace.activity_geometry")
    assert "geometry.preference_only" in relation["observable_obligations"]
    graph = semantic_document_to_graph(doc, brief=prepared["prototype_brief"])
    assert semantic_graph_to_document(graph, brief=prepared["prototype_brief"]) == doc
    edges = {(row["source"], row["relation"], row["target"]) for row in graph["edges"]}
    assert ("activity:create-app", "activity.geometry_region", "region:dialogue") in edges
    assert ("activity:create-app", "activity.geometry_viewport", "surface:preview-slot") in edges


@pytest.mark.parametrize("geometry", [
    {"region_refs": [], "viewport_refs": []},
    {"region_refs": ["toolbar"], "viewport_refs": []},
    {"region_refs": ["nonexistent"], "viewport_refs": []},
    {"region_refs": [], "viewport_refs": ["surface:sample-menu"]},
])
def test_geometry_cannot_invent_authority_or_resize_non_body_content(geometry):
    candidate, brief = adjustable_activity()
    doc = compile_semantic_prototype_candidate(candidate, brief=brief)["semantic_document"]
    doc["layout"]["activity"]["geometry"] = geometry
    with pytest.raises(SemanticPrototypeValidationError) as exc:
        validate_semantic_prototype(doc)
    assert any(row["code"].startswith("semantic.activity_geometry") for row in exc.value.findings)


def test_activity_graph_is_lossless_and_maps_purpose_not_duplicate_owners(compiled):
    name, _, brief, result = compiled
    document = result["semantic_document"]
    activity = document["layout"]["activity"]
    graph = semantic_document_to_graph(document, brief=brief)
    assert semantic_graph_to_document(graph, brief=brief) == document
    edges = {(edge["source"], edge["relation"], edge["target"]) for edge in graph["edges"]}
    assert (f"activity:{activity['id']}", "activity.companion", activity["companion_ref"]) in edges
    for moment in activity["moments"]:
        for ref in moment["focal_refs"]:
            assert (f"moment:{moment['id']}", "moment.member", ref) in edges
        assert result["source_map"]["moment:" + moment["id"]]
        assert "activity:" + activity["id"] in semantic_graph_dependency_closure(graph, ["moment:" + moment["id"]])
    assert result["source_map"]["activity:" + activity["id"]]
    assert result["validation"]["ok"] and not component_contract_findings(result["webui"])
    assert result["contract_lowering"]["workspace_family"]["source"]["version"] == "1.3.0"
    assert "workspace.activity_" + activity["kind"] in {
        row["mapping_id"] for row in result["contract_lowering"]["workspace_family"]["relations"]}
    assert compile_semantic_prototype(document, brief=brief, project_ref=f"fixture:activity-{name}")["webui"] == result["webui"]
    assert json.loads((CLIENT / f"{name}.compiled.webui.json").read_text(encoding="utf-8")) == result["webui"]
    assert json.loads((CLIENT / f"{name}.compiled.locales.json").read_text(encoding="utf-8")) == result["locale_dictionaries"]


def test_activity_preserves_companion_and_existing_surfaces(compiled):
    _, _, _, result = compiled
    document, page = result["semantic_document"], page_of(result)
    activity = document["layout"]["activity"]
    widgets = flatten_widgets(page["widgets"])
    by_id = {widget["id"]: widget for widget in widgets}
    assert len(by_id) == len(widgets)
    for surface in document["capability_surfaces"]:
        assert surface["id"] in by_id
        assert result["source_map"]["surface:" + surface["id"]]
    assert all(action["type"] == "updateState" for widget in widgets for action in widget.get("actions", []))
    root = "activity-" + activity["id"]
    assert by_id[root + "-goal"]["inputs"]["headingLevel"] == 1
    assert by_id[root + "-companion"]["children"][0]["id"] == activity["companion_ref"].partition(":")[2]
    assert "visibleIf" not in by_id[root + "-companion"]
    for projection in [page["layout"], *page["layout"]["variants"]]:
        regions = {region["id"]: region for region in projection["regions"]}
        assert regions["toolbar"]["placement"] == {"band": "top", "order": 0}
        assert regions["result"]["placement"] == {"band": "body", "order": 10}
        if "dialogue" in regions:
            assert regions["dialogue"]["placement"] == {"band": "body", "order": 0}
    if activity["kind"] == "journey":
        step = by_id[root + "-steps"]
        assert step["inputs"]["variant"] == "steps"
        cursor = step["inputs"]["selectedStateKey"]
        assert page["initialState"][cursor] == "prototype"
        assert [(r["id"], r["current"], r["completed"], r["disabled"]) for r in step["dataSource"]["value"]] == [
            ("idea", False, True, False), ("prototype", True, False, False),
            ("build", False, False, True), ("try", False, False, True), ("release", False, False, True)]
        assert step["actions"][0]["params"] == {cursor: "$event.id"}
        assert by_id[root + "-prototype-decision"]["inputs"]["surface"] == "emphasized"
        assert by_id[root + "-build-focal"]["visibleIf"] == "false"
        assert by_id[root + "-idea-return"]["actions"][0]["params"] == {cursor: "prototype"}
    else:
        assert root + "-steps" not in by_id
        assert by_id["pm-operation"]["dataSource"]["value"]["id"] != by_id["pm-site-operation"]["dataSource"]["value"]["id"]
        assert not any("activity_" in key for key in page["initialState"])


@pytest.mark.parametrize("fault,code", [
    ("missing_state", "observation_incomplete"), ("disabled_current", "inspection_unreachable"),
    ("duplicate", "moment_identity_invalid"), ("unknown", "member_unresolved"),
    ("unassigned", "member_unassigned"), ("reuse", "member_conflict"), ("dialogue", "companion_invalid"),
])
def test_activity_rejects_missing_owner_or_ambiguous_inspection(fault, code):
    candidate, brief = activity_reference(ROOT, "builder")
    document = compile_semantic_prototype_candidate(candidate, brief=brief)["semantic_document"]
    activity = document["layout"]["activity"]
    moments, observation = activity["moments"], activity["observation"]
    if fault == "missing_state":
        observation["states"].pop()
    elif fault == "disabled_current":
        observation["states"][1]["eligible"] = False
    elif fault == "duplicate":
        moments[1]["id"] = moments[0]["id"]
    elif fault == "unknown":
        moments[0]["focal_refs"][0] = "surface:absent"
    elif fault == "unassigned":
        moments[0]["focal_refs"].pop()
    elif fault == "reuse":
        moments[1]["supporting_refs"].append(moments[0]["focal_refs"][0])
    elif fault == "dialogue":
        activity["companion_ref"] = "surface:builder-pro"
    with pytest.raises(SemanticPrototypeValidationError) as exc:
        validate_semantic_prototype(document)
    assert any(row["code"] == "semantic.activity_" + code for row in exc.value.findings)


def test_noncurrent_decision_has_no_visible_realization_even_when_locally_inspected():
    candidate, brief = activity_reference(ROOT, "builder")
    design = candidate["layout"]["activity"]
    design["moments"][0]["decision"] = copy.deepcopy(design["moments"][1]["decision"])
    from adaos.services.builder_intent import compile_prototype_brief
    interface = copy.deepcopy(brief["interface_context"])
    interface["layout"] = candidate["layout"]
    reviewed = compile_prototype_brief(brief["problem"]["value"], interface_context=interface)
    result = compile_semantic_prototype_candidate(candidate, brief=reviewed)
    by_id = {item["id"]: item for item in flatten_widgets(page_of(result)["widgets"])}
    assert by_id["activity-create-app-idea-decision"]["visibleIf"] == "false"


@pytest.mark.parametrize("name", ["builder", "pm"])
def test_native_admission_retains_exact_activity_design_without_model_calls(name, tmp_path):
    candidate, brief = activity_reference(ROOT, name)
    prepared, messages, wire, submissions = native_workspace_generation_inputs(brief, journal_dir=tmp_path)
    assert submissions == 1  # fixture interpretation only
    assert prepared["prototype_brief"]["interface_context"]["layout"] == candidate["layout"]
    strict = native_reference_candidate(candidate, prepared)
    Draft202012Validator(wire["format"]["schema"]).validate(strict)
    result = compile_semantic_prototype_candidate(strict, brief=prepared["prototype_brief"])
    assert result["validation"]["ok"]
    # The strict provider fills optional placement fields with null. Canonical
    # admission retains the reviewed layout and omits those transport defaults.
    assert result["semantic_document"]["layout"] == candidate["layout"]
    assert any('"activity"' in message["content"] for message in messages)


@pytest.mark.parametrize("name", ["builder", "pm"])
def test_native_qualification_has_closed_reviewed_design_and_independent_oracle(name):
    candidate, _ = activity_reference(ROOT, name)
    intent, brief = reviewed_activity_native_task(ROOT, name, "scenario:cw_native_" + name)
    assert "English and Russian fixture-only" in intent["statement"]
    assert brief["interface_context"]["layout"] == candidate["layout"]
    assert brief["interface_context"]["functional_only"] is True
    assert all(len(row["statement"]) <= 500 for row in brief["interface_context"]["acceptance"])
    provider = semantic_prototype_provider_contract(version="v2", brief=brief)
    assert "activity" in provider["$defs"]["layout"]["required"]
    # The independent oracle does not accept a different activity or infer
    # owner effect authority from decorative labels.
    document = compile_semantic_prototype_candidate(candidate, brief=activity_reference(ROOT, name)[1])["semantic_document"]
    altered = copy.deepcopy(document)
    altered["layout"]["activity"]["goal"]["en"] = "Changed goal"
    with pytest.raises(ValueError, match="changed the reviewed activity"):
        native_activity_oracle(ROOT, name, {"semantic_document": altered}, brief)
    altered = copy.deepcopy(document)
    altered["capability_gaps"] = ["unresolved"]
    with pytest.raises(ValueError, match="effect authority"):
        native_activity_oracle(ROOT, name, {"semantic_document": altered}, brief)


@pytest.mark.parametrize("name", ["builder", "pm"])
def test_parameterized_copy_has_exact_data_dependencies_and_no_automation(name, tmp_path):
    candidate, brief = parameterized_activity_reference(ROOT, name)
    prepared, _, wire, submissions = native_workspace_generation_inputs(brief, journal_dir=tmp_path)
    strict = native_reference_candidate(candidate, prepared)
    Draft202012Validator(wire["format"]["schema"]).validate(strict)
    result = compile_semantic_prototype_candidate(strict, brief=prepared["prototype_brief"])
    doc = result["semantic_document"]
    assert submissions == 1 and result["validation"]["ok"]
    assert result["contract_lowering"]["workspace_family"]["source"]["version"] == "1.4.0"
    assert not result["automation_requirements"] and not doc["automation_requirements"]
    graph = semantic_document_to_graph(doc, brief=prepared["prototype_brief"])
    assert semantic_graph_to_document(graph, brief=prepared["prototype_brief"]) == doc
    assert len([edge for edge in graph["edges"] if edge["relation"] == "activity.copy_parameter"]) == 2
    page = page_of(result)
    identifier = "activity-create-app-prototype-heading" if name == "builder" else "activity-first-user-launch-heading"
    spec = next(row for row in page["widgets"] if row["id"] == identifier)["inputs"]["description_i18n"]
    assert set(spec["translations"]) == {"en","ru"} and len(spec["dataParams"]) == 2
    assert all(row["source"] == "literal" and "translations" in row["value"] for row in spec["dataParams"].values())
    raw = json.loads((ROOT / "src/adaos/abi/webui.v1.schema.json").read_text("utf-8"))
    Draft202012Validator(raw).validate(result["webui"])
    # Changing the contextual value is a data/source edit, not a new
    # functional job. The interface message identity and template stay exact.
    edited = copy.deepcopy(strict)
    target = "sample-menu" if name == "builder" else "pm-operation"
    surface = next(row for row in edited["capability_surfaces"] if row["id"] == target)
    surface["title"] = {"en": "Another reviewed sample", "ru": "Другой пример"}
    updated = compile_semantic_prototype_candidate(edited, brief=prepared["prototype_brief"])
    other = next(row for row in page_of(updated)["widgets"] if row["id"] == identifier)["inputs"]["description_i18n"]
    assert spec["key"] == other["key"] and spec["translations"] == other["translations"]
    assert spec["dataParams"] != other["dataParams"]
    assert updated["automation_requirements"] == result["automation_requirements"]


@pytest.mark.parametrize("fault", ["unused", "missing_locale_parameter", "duplicate", "absent_source", "bad_field"])
def test_parameterized_copy_rejects_ambiguous_or_invented_sources(fault):
    candidate, brief = parameterized_activity_reference(ROOT, "builder")
    doc = compile_semantic_prototype_candidate(candidate, brief=brief)["semantic_document"]
    message = doc["layout"]["activity"]["moments"][1]["guidance"]
    if fault == "unused":
        message["parameters"].append({"name":"unused","surface_ref":"surface:sample-menu","field":"title"})
    elif fault == "missing_locale_parameter":
        message["translations"]["ru"] = "Только {result}"
    elif fault == "duplicate":
        message["parameters"].append(copy.deepcopy(message["parameters"][0]))
    elif fault == "absent_source":
        message["parameters"][0]["surface_ref"] = "surface:invented-service"
    elif fault == "bad_field":
        message["parameters"][0]["field"] = "fixture.value"
    with pytest.raises(SemanticPrototypeValidationError) as exc:
        validate_semantic_prototype(doc)
    assert any(row["code"] == "semantic.activity_copy_binding_invalid" for row in exc.value.findings)


def test_automation_handoff_separates_accepted_copy_dependencies_from_functional_obligations(tmp_path):
    from adaos.services.builder.semantic_activity import accepted_presentation_copy_handoff
    from adaos.services.resources.prototype import prototype_webui_digest
    from adaos.services.skill_factory_worker import LocalSkillFactoryWorker

    candidate, brief = parameterized_activity_reference(ROOT, "builder")
    result = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref="scenario:copy_fixture")
    acceptance = {
        "decision": "accepted", "revision": "001", "webui_digest": prototype_webui_digest(result["webui"]),
        "admitted_meaning": {"semantic_digest": result["semantic_digest"],
                             "publication_ref": "prototype-publication:" + "a" * 24},
        "automation_requirements": [],
    }
    receipt = accepted_presentation_copy_handoff(result["semantic_document"], acceptance)
    assert receipt["automation_requirement_refs"] == []
    assert len(receipt["message_sources"]) == 2
    assert receipt["message_sources"][0]["parameters"] == [
        {"name": "result", "surface_ref": "surface:sample-menu", "field": "title", "binding_mode": "fixture"},
        {"name": "secondary", "surface_ref": "surface:sample-shopping", "field": "title", "binding_mode": "fixture"},
    ]
    changed = copy.deepcopy(result["semantic_document"])
    changed["layout"]["activity"]["moments"][1]["guidance"]["translations"]["ru"] = "Другой текст"
    with pytest.raises(ValueError, match="exact semantic source digest"):
        accepted_presentation_copy_handoff(changed, acceptance)
    with pytest.raises(ValueError, match="Automation obligations differ"):
        accepted_presentation_copy_handoff(result["semantic_document"], {
            **acceptance, "automation_requirements": [{"requirement_ref": "invented-from-caption"}],
        })
    assert accepted_presentation_copy_handoff(result["semantic_document"], {**acceptance, "decision": "rejected"}) is None

    workspace = tmp_path / "workspace"
    source = workspace / "scenarios" / "copy_fixture"
    source.mkdir(parents=True)
    (source / "webui.json").write_text(json.dumps(result["webui"], ensure_ascii=False), encoding="utf-8")
    (source / "semantic.webui.json").write_text(json.dumps(result["semantic_document"], ensure_ascii=False), encoding="utf-8")
    assignment = {"task_id": "task.copy-fixture", "target": {"type": "scenario", "id": "copy_fixture"},
                  "forge": {"sparse_paths": ["scenarios/copy_fixture/"]},
                  "realize_request": {"artifacts": {"implementation_brief": "Preserve the accepted presentation.",
                                               "prototype_acceptance": acceptance}}}
    worker = LocalSkillFactoryWorker(state_dir=tmp_path / "state", repo_root=ROOT,
        dev_skills_root=tmp_path / "dev/skills", dev_scenarios_root=tmp_path / "dev/scenarios")
    packet = worker._build_packet(assignment, workspace, tmp_path / "input")
    stored = Path(packet["presentation_copy_handoff_ref"])
    assert json.loads(stored.read_text("utf-8")) == receipt
    assert stored.parent == (tmp_path / "input").resolve()
    prompt = (tmp_path / "input/task.md").read_text(encoding="utf-8")
    assert "presentation-copy-dependencies.json" in prompt
    assert "A fixture parameter is not an obligation" in prompt
    (source / "semantic.webui.json").write_text(json.dumps(changed, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="exact semantic source digest"):
        worker._build_packet(assignment, workspace, tmp_path / "stale-input")


def test_raw_steps_are_bounded_to_local_inspection_and_bands_do_not_hide_peers(compiled):
    name, _, _, result = compiled
    page = copy.deepcopy(page_of(result))
    if name == "builder":
        step = next(item for item in page["widgets"] if item["type"] == "ui.list")
        broken = copy.deepcopy(step)
        broken["dataSource"]["value"][0]["id"] = broken["dataSource"]["value"][1]["id"]
        assert any("Literal steps" in row["message"] for row in widget_input_findings({"widgets": [broken]}))
        broken = copy.deepcopy(step)
        del broken["dataSource"]["value"][1]["disabled"]
        assert any("Literal steps" in row["message"] for row in widget_input_findings({"widgets": [broken]}))
        step["actions"][0]["type"] = "callTool"
        assert any("Steps may only" in row["message"] for row in widget_input_findings(page))
    dialogue = next(row for row in page["layout"]["regions"] if row["id"] == "dialogue")
    dialogue["placement"] = {"band": "top", "order": 0}
    assert any(row["code"] == "ui.layout.compact_peer_not_body" for row in layout_v2_findings(page, schema_path="$"))


def test_recipe_preview_is_an_ordinary_local_webui_fixture_not_an_owner_effect():
    from adaos.e2e.activity_experience_conformance import recipe_preview_reference
    from adaos.services.ui_capabilities import validate_webui_capabilities
    webui = recipe_preview_reference()
    schema = json.loads((ROOT / "src/adaos/abi/webui.v1.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(webui)
    assert validate_webui_capabilities(webui)["ok"]
    page = webui["ui"]["application"]["desktop"]["pageSchema"]
    assert all(action["type"] == "updateState" for widget in flatten_widgets(page["widgets"]) for action in widget.get("actions", []))


@pytest.mark.parametrize("via_child_group", [False, True])
def test_historical_view_cannot_silently_attach_an_existing_mutable_resource_command(via_child_group):
    from adaos.services.builder.semantic_activity import activity_layout_findings
    candidate, _ = activity_reference(ROOT, "builder")
    layout = copy.deepcopy(candidate["layout"])
    historical = "view:historical"
    if via_child_group:
        workspace = layout.setdefault("workspace", {"groups": [], "mode_switcher": None, "compact_peers": None})
        frame = {"region_ref": "result", "title": None, "layout": "stack", "gap": "sm", "columns": None, "expanded": None}
        workspace["groups"].extend([
            {**frame, "id": "past-work", "members": [{"ref": "group:past-detail", "slot": "body"}]},
            {**frame, "id": "past-detail", "members": [{"ref": historical, "slot": "body"}]},
        ])
        historical = "group:past-work"
    layout["activity"]["moments"][0]["focal_refs"].append(historical)
    owners = {f"surface:{row['id']}": row for row in candidate["capability_surfaces"]}
    owners.update({"view:historical": {"region_role": "result", "resource_ref": "records"},
                   "view:editor": {"region_role": "result", "resource_ref": "records", "surface": "modal"}})
    findings = activity_layout_findings(layout, owners, [{"view_ref": "editor"}])
    assert any(row["code"] == "semantic.activity_historical_mutation_ambiguous" for row in findings)
    layout["regions"][0]["compact"] = "hidden"
    assert any(row["code"] == "semantic.activity_region_unreachable" for row in activity_layout_findings(layout))
