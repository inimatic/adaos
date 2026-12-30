"""Cross-layer, model-free workbench composition and retained-source controls."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from adaos.e2e.component_contract_conformance import load_slice
from adaos.services.builder.semantic_graph_model import semantic_document_to_graph, semantic_graph_to_document
from adaos.services.builder.semantic_prototype import (
    compile_semantic_prototype, compile_semantic_prototype_candidate, semantic_prototype_provider_contract, validate_semantic_prototype,
    SemanticPrototypeValidationError,
)
from adaos.services.builder.workflow import BuilderWorkflowError
from adaos.services.builder.semantic_workspace import WORKSPACE_DEFINITIONS, workspace_exploration_provider_contract
from adaos.services.builder_intent import _validated_interface_context
from adaos.services.ui_component_contracts import project_workspace_component_contract, component_contract_findings
from adaos.services.ui_widget_inputs import flatten_widgets


ROOT = Path(__file__).resolve().parents[1]


def region(identity, role, width=None, grow=0, compact="stack"):
    return {"id": identity, "role": role, "priority": 100 if role in {"main", "collection"} else 50,
            "scroll": "region" if role not in {"toolbar", "commands"} else "none",
            "wide": "pane", "compact": compact, "min_px": width, "preferred_px": width, "max_px": None, "grow": grow}


def workspace_document():
    document, _ = load_slice(ROOT)
    document["capability_surfaces"] = [{"id": "review-site", "capability_ref": "visual.sitePreview",
        "region_role": "inspector", "title": {"key": "review.site", "en": "Preview", "ru": "Просмотр"},
        "site_id": "reference-site", "route": "/", "min_height_px": 320, "remember_viewport": False}]
    document["layout"] = {
        "pattern": "workbench", "density": "comfortable", "content_width": "fluid", "scroll": "regions",
        "regions": [region("toolbar", "toolbar"), region("primary", "collection", 360, 1),
                    region("supporting", "detail", 320), region("inspector", "inspector", 280, compact="sheet")],
        "workspace": {
            "mode_switcher": {"region_ref": "toolbar", "initial_mode": "basic", "modes": [
                {"id": "basic", "label": {"en": "Basic", "ru": "Основное"}, "region_refs": ["toolbar", "primary", "supporting"]},
                {"id": "pro", "label": {"en": "Pro", "ru": "Профессиональный"}, "region_refs": ["toolbar", "primary", "supporting", "inspector"]},
            ]},
            "compact_peers": {"id": "work-area", "default_region_ref": "primary", "members": [
                {"region_ref": "primary", "label": {"en": "Result", "ru": "Результат"}},
                {"region_ref": "supporting", "label": {"en": "Details", "ru": "Подробнее"}},
            ]},
            "groups": [{"id": "records", "region_ref": "primary", "title": {"en": "Records", "ru": "Записи"},
                "layout": "section", "gap": "sm", "columns": None, "expanded": None,
                "members": [{"ref": "view:records-list", "slot": "body"}]}],
        },
    }
    document["requirement_bindings"].append({"requirement_ref": "design:workspace", "semantic_refs": ["group:records", "mode:pro"]})
    return document


@pytest.mark.parametrize("density", ["comfortable", "compact"])
def test_semantic_workspace_lowers_groups_modes_and_peers_without_losing_resource_commands(density):
    source = workspace_document()
    source["layout"]["density"] = density
    inspector = next(region for region in source["layout"]["regions"] if region["id"] == "inspector")
    inspector["placement"] = {"band": "bottom", "order": 30}
    inspector["compact"] = "stack"
    document = validate_semantic_prototype(source)
    compiled = compile_semantic_prototype(document, project_ref="project:workspace-test")
    assert compiled["validation"]["ok"]
    page = compiled["webui"]["ui"]["application"]["desktop"]["pageSchema"]
    assert page["initialState"]["workspace_mode"] == "basic"
    variants = {item["id"]: item for item in page["layout"]["variants"]}
    assert variants["basic"]["default"] is True
    assert variants["pro"]["when"] == "$state.workspace_mode === 'pro'"
    assert {item["id"] for item in variants["pro"]["regions"]} - {item["id"] for item in variants["basic"]["regions"]} == {"inspector"}
    compiled_inspector = next(region for region in variants["pro"]["regions"] if region["id"] == "inspector")
    assert compiled_inspector["role"] == "inspector"
    assert compiled_inspector["placement"] == inspector["placement"]
    assert variants["basic"]["compactPeers"]["regionIds"] == ["primary", "supporting"]
    group = next(widget for widget in page["widgets"] if widget["id"] == "workspace-group-records")
    assert [widget["id"] for widget in group["children"]] == ["queries-records-list", "records-list"]
    assert all(widget["slot"] == "body" for widget in group["children"])
    table = group["children"][1]
    assert table["inputs"].get("rowDensity", "comfortable") == density
    assert table["dataSource"]["query"]["filters"]["team_id"] == "team-1"
    assert any(action["on"].startswith("click:") for action in table["actions"])
    assert "layout.group" == group["type"]
    assert any(".widgets.@workspace-group-records.children.@records-list" in ref for ref in compiled["source_map"]["view:records-list"])
    assert compiled["source_map"]["mode:pro"][0].endswith(".layout.variants.@pro")
    assert any("workspace-group-records" in ref for ref in compiled["requirement_runtime_map"]["design:workspace"])
    assert any(row["mapping_id"] == "collection.query" for row in compiled["contract_lowering"]["relations"])
    # No raw dispatcher or second workflow: existing owner commands/materialized
    # modal and data identities are retained; only the mode actions are new.
    mode = next(widget for widget in page["widgets"] if widget["id"] == "workspace-mode-switcher")
    assert all(action["type"] == "updateState" and set(action["params"]) == {"workspace_mode"} for action in mode["actions"])


def test_workspace_graph_is_lossless_and_owns_explicit_membership_dependencies():
    document = validate_semantic_prototype(workspace_document())
    graph = semantic_document_to_graph(document)
    assert semantic_graph_to_document(graph) == document
    relations = {(edge["source"], edge["relation"], edge["target"]) for edge in graph["edges"]}
    assert ("group:records", "group.member", "view:records-list") in relations
    assert ("mode:pro", "mode.region", "region:inspector") in relations
    assert ("peer:work-area", "peer.default_region", "region:primary") in relations


def nested_workspace_document():
    document = workspace_document()
    groups = document["layout"]["workspace"]["groups"]
    groups.insert(0, {**groups[0], "id": "records-frame", "title": None, "layout": "stack",
                      "members": [{"ref": "group:records", "slot": "body"}]})
    return document


def test_nested_group_keeps_resource_ownership_and_the_full_source_path():
    document = validate_semantic_prototype(nested_workspace_document())
    graph = semantic_document_to_graph(document)
    assert semantic_graph_to_document(graph) == document
    assert any(edge["source"] == "group:records-frame" and edge["relation"] == "group.member"
               and edge["target"] == "group:records" and edge["dependency"] for edge in graph["edges"])

    compiled = compile_semantic_prototype(document, project_ref="project:workspace-test")
    page = compiled["webui"]["ui"]["application"]["desktop"]["pageSchema"]
    assert page["meta"]["builder"]["workspace_component_contract"]["version"] == "1.11.0"
    outer = next(widget for widget in page["widgets"] if widget["id"] == "workspace-group-records-frame")
    (inner,) = outer["children"]
    assert inner["id"] == "workspace-group-records" and inner["slot"] == "body"
    toolbar, collection = inner["children"]
    assert toolbar["id"] == "queries-records-list"
    assert collection["dataSource"]["query"]["filters"]["team_id"] == "team-1"
    assert any(action["on"].startswith("click:") for action in collection["actions"])
    assert any(ref.endswith(".widgets.@workspace-group-records-frame.children.@workspace-group-records.children.@records-list")
               for ref in compiled["source_map"]["view:records-list"])


@pytest.mark.parametrize("fault,code", [
    ("self", "group_cycle"), ("cycle", "group_cycle"), ("cross_region", "member_unresolved"),
    ("missing", "member_unresolved"), ("two_parents", "member_duplicate"), ("too_deep", "group_depth"),
])
def test_nested_groups_require_one_acyclic_parent_in_the_same_region(fault, code):
    document = nested_workspace_document()
    groups = document["layout"]["workspace"]["groups"]
    parent, child = groups
    if fault == "self":
        parent["members"] = [{"ref": "group:records-frame", "slot": "body"}]
    elif fault == "cycle":
        child["members"].append({"ref": "group:records-frame", "slot": "body"})
    elif fault == "cross_region":
        parent["region_ref"] = "supporting"
    elif fault == "missing":
        parent["members"][0]["ref"] = "group:unknown"
    elif fault == "two_parents":
        groups.append({**parent, "id": "another-frame"})
    elif fault == "too_deep":
        from adaos.services.builder.semantic_workspace import MAX_WORKSPACE_GROUP_DEPTH

        for depth in range(MAX_WORKSPACE_GROUP_DEPTH - 1):
            outer = {**parent, "id": f"frame-{depth}", "members": [{"ref": f"group:{parent['id']}", "slot": "body"}]}
            groups.insert(0, outer)
            parent = outer
    with pytest.raises(SemanticPrototypeValidationError) as exc:
        validate_semantic_prototype(document)
    assert any(row["code"] == "semantic.workspace_" + code for row in exc.value.findings)


def test_multiple_selection_lowers_to_view_local_table_state():
    document = workspace_document()
    view = next(item for item in document["views"] if item["id"] == "records-list")
    view["selection"] = {"mode": "multiple", "indicator": "checkbox", "row_activation": "select"}
    compiled = compile_semantic_prototype(validate_semantic_prototype(document), project_ref="project:workspace-test")
    assert compiled["validation"]["ok"]
    page = compiled["webui"]["ui"]["application"]["desktop"]["pageSchema"]
    table = next(widget for widget in flatten_widgets(page["widgets"]) if widget["id"] == "records-list")
    selected_key = table["inputs"]["selectedStateKey"]
    assert page["initialState"][selected_key] == []
    assert page["layout"]["interaction"]["selection"] == "multiple"
    assert table["inputs"]["selectionBehavior"] == "modifiers"
    assert [action["params"] for action in table["actions"] if action["on"] == "select"] == [
        {selected_key: "$event.selectedIds"}
    ]


@pytest.mark.parametrize("fault,code", [
    ("duplicate_member", "member_duplicate"), ("wrong_region", "member_unresolved"),
    ("modal_member", "member_composition_conflict"), ("missing_toolbar", "mode_region_unreachable"),
    ("unreachable", "region_never_reachable"), ("unknown_mode", "mode_identity_invalid"),
    ("bad_peers", "peer_identity_invalid"), ("peer_band", "peer_region_invalid"),
    ("columns", "group_columns_invalid"),
])
def test_workspace_semantic_admission_rejects_lossy_composition(fault, code):
    document = workspace_document()
    workspace = document["layout"]["workspace"]
    group = workspace["groups"][0]
    if fault == "duplicate_member": group["members"].append(copy.deepcopy(group["members"][0]))
    elif fault == "wrong_region": group["region_ref"] = "inspector"
    elif fault == "modal_member":
        editor = next(view for view in document["views"] if view["id"] == "record-editor")
        group["region_ref"] = editor["region_role"]
        group["members"] = [{"ref": "view:record-editor", "slot": "body"}]
    elif fault == "missing_toolbar": workspace["mode_switcher"]["modes"][0]["region_refs"].remove("toolbar")
    elif fault == "unreachable": workspace["mode_switcher"]["modes"][1]["region_refs"].remove("inspector")
    elif fault == "unknown_mode": workspace["mode_switcher"]["initial_mode"] = "absent"
    elif fault == "bad_peers": workspace["compact_peers"]["default_region_ref"] = "absent"
    elif fault == "peer_band":
        peer = next(region for region in document["layout"]["regions"] if region["id"] == "supporting")
        peer["placement"] = {"band": "bottom", "order": 20}
    elif fault == "columns": group["columns"] = 2
    with pytest.raises(SemanticPrototypeValidationError) as exc:
        validate_semantic_prototype(document)
    assert any(row["code"] == "semantic.workspace_" + code for row in exc.value.findings)


def test_workspace_provider_profile_is_opt_in_and_the_three_wire_shapes_match():
    legacy = semantic_prototype_provider_contract(version="v2")
    assert "workspace" not in legacy["$defs"]["layout"]["properties"]
    assert not set(WORKSPACE_DEFINITIONS).intersection(legacy["$defs"])
    document = workspace_document()
    accepted = {"schema": "adaos.builder.interface_context.v1", "authority": "accepted_design_contract",
                "surface": "workspace", "viewports": [{"id": "wide", "viewport_width_px": 1440,
                    "shell_reserved_px": 0, "page_gutter_px": 16, "usable_width_px": 1408, "region_gap_px": 8}],
                "layout": document["layout"], "initial_selection": None, "capability_refs": ["visual.sitePreview"], "acceptance": []}
    assert _validated_interface_context(accepted) == accepted
    localized = copy.deepcopy(accepted)
    localized["layout"]["workspace"]["groups"][0]["title"] = {"fr": "Dossiers"}
    assert _validated_interface_context(localized) == localized
    provider = semantic_prototype_provider_contract(version="v2", brief={"interface_context": accepted})
    assert "workspace" in provider["$defs"]["layout"]["required"]
    assert provider["$defs"]["workspaceText"]["required"] == ["en", "ru"]
    schemas = [json.loads((ROOT / "src/adaos/abi" / name).read_text(encoding="utf-8")) for name in
               ("webui.semantic.v2.schema.json", "builder.semantic_prototype_candidate.v2.schema.json", "builder.prototype_brief.v1.schema.json")]
    for name in WORKSPACE_DEFINITIONS:
        expected = schemas[0]["$defs"][name]
        assert schemas[1]["$defs"][name] == expected
        assert json.loads(json.dumps(schemas[2]["$defs"][name]).replace("#/$defs/interfaceId", "#/$defs/id")) == expected
    placements = [schema["$defs"][name]["properties"]["placement"] for schema, name in
                  zip(schemas, ("layoutRegion", "layoutRegion", "interfaceRegion"), strict=True)]
    assert placements[0] == placements[1] == placements[2]
    wire_region = provider["$defs"]["layoutRegion"]
    assert "placement" in wire_region["required"]
    assert wire_region["properties"]["placement"]["properties"]["band"]["enum"] == ["top", "body", "bottom"]
    for schema in schemas:
        Draft202012Validator.check_schema(schema)


def test_exploration_accepts_an_ordinary_layout_or_a_real_workspace():
    provider = workspace_exploration_provider_contract(brief={}, locales=("en", "ru"))
    Draft202012Validator.check_schema(provider)
    validator = Draft202012Validator({"$defs": provider["$defs"], **provider["properties"]["layout"]})
    layout = workspace_document()["layout"]
    for region in layout["regions"]:
        region["placement"] = None
    workspace = layout["workspace"]
    assert validator.is_valid("flow")
    assert validator.is_valid(layout)
    nested = nested_workspace_document()["layout"]
    nested["regions"] = layout["regions"]
    assert validator.is_valid(nested)
    assert validator.is_valid({key: value for key, value in layout.items() if key != "workspace"})
    assert not validator.is_valid({**layout, "pattern": "flow"})
    assert not validator.is_valid({**layout, "workspace": {"groups": [], "mode_switcher": None, "compact_peers": None}})
    group = workspace["groups"][0]
    group["expanded"] = True
    assert not validator.is_valid(layout)
    group["layout"] = "disclosure"
    assert validator.is_valid(layout)
    group.update(layout="grid", expanded=None)
    assert not validator.is_valid(layout)
    group["columns"] = 2
    assert validator.is_valid(layout)
    group.update(layout="section", columns=None)
    for key in ("groups", "mode_switcher", "compact_peers"):
        composition = {"groups": [], "mode_switcher": None, "compact_peers": None}
        composition[key] = workspace[key]
        assert validator.is_valid({**layout, "workspace": composition})
    layout["workspace"]["groups"][0]["members"][0]["ref"] = "review"
    assert not validator.is_valid(layout)
    bad_group_id = workspace_document()["layout"]
    bad_group_id["regions"] = layout["regions"]
    bad_group_id["workspace"]["groups"][0]["id"] = "launchQueue"
    assert not validator.is_valid(bad_group_id)


def reference(name):
    root = ROOT / 'tests/fixtures/composable_workspaces'
    return (json.loads((root / f'{name}.candidate.json').read_text(encoding='utf-8')),
            json.loads((root / f'{name}.brief.json').read_text(encoding='utf-8')))


@pytest.mark.parametrize('name', ['builder', 'pm'])
def test_functional_only_workspace_compiles_through_ordinary_candidate_graph_and_webui(name):
    candidate, brief = reference(name)
    compiled = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref=f'fixture:cw-{name}')
    document = compiled['semantic_document']
    assert not document['resources'] and not document['views'] and not document['commands']
    assert compiled['prototype_resources'] == []
    assert compiled['representative_state_checks'] == []
    assert len(compiled['representative_surface_checks']) == 7
    assert all(check['binding_mode'] == 'fixture' and check['observable_runtime_refs'] for check in compiled['representative_surface_checks'])
    graph = semantic_document_to_graph(document, brief=brief)
    assert semantic_graph_to_document(graph, brief=brief) == document
    again = compile_semantic_prototype(document, brief=brief, project_ref=f'fixture:cw-{name}')
    assert again['webui'] == compiled['webui'] and again['source_map'] == compiled['source_map']
    retained = ROOT / 'tests/fixtures/composable_workspaces' / f'{name}.semantic.webui.json'
    assert json.loads(retained.read_text(encoding='utf-8')) == document
    fixture = ROOT / 'src/adaos/integrations/adaos-client/src/app/testing/fixtures/composable-workspaces' / f'{name}.compiled.webui.json'
    assert json.loads(fixture.read_text(encoding='utf-8')) == compiled['webui']
    assert compiled['validation']['ok'] and not component_contract_findings(compiled['webui'])
    page = compiled['webui']['ui']['application']['desktop']['pageSchema']
    assert page['meta']['builder']['workspace_component_contract'] == project_workspace_component_contract('1.1.0')['provenance']
    widgets = flatten_widgets(page['widgets'])
    assert all(action['type'] == 'updateState' for widget in widgets for action in widget.get('actions', []))
    assert all(widget['dataSource']['literal'] is True for widget in widgets if 'dataSource' in widget)
    assert any(widget['type'] == 'ui.chat' and not widget.get('actions') for widget in widgets)
    assert all(widget['dataSource']['value']['can_cancel'] is False for widget in widgets if widget['type'] == 'feedback.taskProgress')
    assert any(widget['type'] == 'item.details' and widget['inputs']['selectionMatch'] == 'exact' for widget in widgets)
    relations = compiled['contract_lowering']['workspace_family']['relations']
    assert {'workspace.conversation', 'workspace.operation', 'workspace.inspection', 'workspace.summary',
            'workspace.metric', 'workspace.group', 'workspace.mode', 'workspace.compact_peers'} <= {row['mapping_id'] for row in relations}


@pytest.mark.parametrize('fault', ['real_binding', 'wrong_contract', 'raw_inputs', 'unknown_capability', 'bad_proof', 'invalid_progress', 'duplicate_item'])
def test_functional_surface_candidate_rejects_unadmitted_binding_effect_or_invalid_fixture(fault):
    candidate, brief = reference('builder')
    operation = next(item for item in candidate['capability_surfaces'] if item['capability_ref'] == 'feedback.taskProgress')
    inspection = next(item for item in candidate['capability_surfaces'] if item['capability_ref'] == 'ui.list')
    if fault == 'real_binding': operation['binding_mode'] = 'real'
    elif fault == 'wrong_contract': operation['binding_contract'] = 'unknown.contract'
    elif fault == 'raw_inputs': operation['dataSource'] = {'kind': 'skill', 'name': 'invented.owner'}
    elif fault == 'unknown_capability': operation['capability_ref'] = 'ui.unadmitted'
    elif fault == 'bad_proof': operation['proof']['status'] = 'completed'
    elif fault == 'invalid_progress': operation['fixture']['progress']['completed'] = 4
    elif fault == 'duplicate_item': inspection['fixture']['items'].append(copy.deepcopy(inspection['fixture']['items'][0]))
    with pytest.raises(BuilderWorkflowError):
        compile_semantic_prototype_candidate(candidate, brief=brief, project_ref='fixture:cw-negative')


def test_surface_profile_prunes_unadmitted_families_and_keeps_fixture_text_literal():
    candidate, brief = reference('builder')
    provider = semantic_prototype_provider_contract(version='v2', brief=brief)
    surfaces = {item['$ref'].split('/')[-1] for item in provider['$defs']['capabilitySurface']['anyOf']}
    assert 'sitePreviewSurface' not in surfaces and 'workspaceConversationSurface' in surfaces
    legacy = semantic_prototype_provider_contract(version='v2')
    assert legacy['$defs']['capabilitySurface'] == {'$ref': '#/$defs/sitePreviewSurface'}
    assert 'workspaceConversationFixture' not in legacy['$defs']
    chat = next(item for item in candidate['capability_surfaces'] if item['capability_ref'] == 'ui.chat')
    chat['fixture']['messages'][0]['text'] = {'en': '$state.unrelated', 'ru': '$state.unrelated'}
    result = compile_semantic_prototype_candidate(candidate, brief=brief)
    page = result['webui']['ui']['application']['desktop']['pageSchema']
    widget = next(widget for widget in page['widgets'] if widget['id'] == chat['id'])
    assert widget['dataSource']['literal'] is True
    assert widget['dataSource']['value']['messages'][0]['text'] == '$state.unrelated'


def test_workspace_family_receipt_rejects_mismatched_component_source():
    candidate, brief = reference('pm')
    result = compile_semantic_prototype_candidate(candidate, brief=brief)
    page = result['webui']['ui']['application']['desktop']['pageSchema']
    page['meta']['builder']['workspace_component_contract']['source_digest'] = 'sha256:' + '0' * 64
    assert 'component.workspace_snapshot_incompatible' in {row['code'] for row in component_contract_findings(result['webui'])}


@pytest.mark.parametrize("name",["builder","pm"])
def test_exact_preview_fixture_surface_lowers_through_selected_family_without_owner_address(name):
    from adaos.e2e.composable_workspace_conformance import workspace_preview_reference
    from adaos.services.ui_component_contracts import component_context_for_workspace
    candidate,brief=reference(name)
    assert component_context_for_workspace(brief)["pin"]["family_sources"][1]["version"]=="1.1.0"
    candidate,brief=workspace_preview_reference(candidate,brief,name)
    context=component_context_for_workspace(brief)
    assert context["pin"]["family_sources"][1]["version"]=="1.2.0"
    assert "visual.workspacePreview" in context["required_ids"]
    provider=semantic_prototype_provider_contract(version="v2",brief=brief)
    assert "workspacePreviewSurface" in provider["$defs"]
    Draft202012Validator.check_schema(provider)
    compiled=compile_semantic_prototype_candidate(candidate,brief=brief,project_ref=f"fixture:preview-{name}")
    page=compiled["webui"]["ui"]["application"]["desktop"]["pageSchema"]
    assert page["meta"]["builder"]["workspace_component_contract"]==project_workspace_component_contract("1.2.0")["provenance"]
    widget=next(row for row in flatten_widgets(page["widgets"]) if row["id"]==f"{name}-preview-slot")
    assert widget["type"]=="visual.workspacePreview" and not widget.get("actions")
    assert widget["dataSource"]=={"kind":"static","literal":True,"value":{"schema":"adaos.ui.workspace_preview.v1","source_webspace_id":"fixture","status":"not_selected"}}
    assert compiled["contract_lowering"]["workspace_family"]["source"]["version"]=="1.2.0"
    assert compiled["source_map"][f"surface:{name}-preview-slot"][0].endswith("@"+widget["id"])
    document=compiled["semantic_document"]
    graph=semantic_document_to_graph(document,brief=brief)
    assert semantic_graph_to_document(graph,brief=brief)==document
    assert compile_semantic_prototype(document,brief=brief,project_ref=f"fixture:preview-{name}")["webui"]==compiled["webui"]
    assert not component_contract_findings(compiled["webui"])


def test_native_builder_composes_a_typed_chart_alongside_nested_owner_surfaces(tmp_path):
    from adaos.e2e.composable_workspace_conformance import (
        native_reference_candidate, native_workspace_generation_inputs, workspace_analytics_reference, workspace_preview_reference,
    )
    from adaos.services.root_mcp.descriptor_search import get_descriptor_item
    from adaos.services.ui_component_contracts import component_context_for_workspace

    source, brief = reference("pm")
    source, brief = workspace_analytics_reference(*workspace_preview_reference(source, brief, "pm"))
    prepared, _, wire, submissions = native_workspace_generation_inputs(brief, journal_dir=tmp_path)
    assert submissions == 1 and prepared["interpretation_receipt"]["provider_calls"] == 0
    assert prepared["prototype_brief"]["interface_context"] == brief["interface_context"]
    Draft202012Validator.check_schema(wire["format"]["schema"])
    context = component_context_for_workspace(prepared["prototype_brief"])
    assert context["pin"]["family_sources"][1]["version"] == "1.11.0"
    assert "visual.metricChart" in context["required_ids"]
    unit = next(unit for unit in context["snapshot"]["retrieval_units"] if unit["id"] == "visual.metricChart")
    assert get_descriptor_item(**unit["locator"])["item"]["component_contract"] == unit
    stale_locator = {**unit["locator"], "expected_source_digest": "sha256:" + "0" * 64}
    with pytest.raises(ValueError, match="descriptor.contract_snapshot_incompatible"):
        get_descriptor_item(**stale_locator)

    candidate = native_reference_candidate(source, prepared)
    result = compile_semantic_prototype_candidate(candidate, brief=prepared["prototype_brief"])
    page = result["webui"]["ui"]["application"]["desktop"]["pageSchema"]
    chart = next(widget for widget in flatten_widgets(page["widgets"]) if widget["id"] == "example-trend")
    assert chart["type"] == "visual.metricChart" and chart["inputs"]["connectGaps"] is False
    data = chart["dataSource"]
    assert data["kind"] == "static" and data["literal"] is True
    series = data["value"]
    assert series["points"] == [{"x": "01", "y": 8}, {"x": "02", "y": None}, {"x": "03", "y": 12}]
    assert series["title"] == "Measurements"
    assert result["locale_dictionaries"]["ru"][series["title_i18n"]["key"]] == "Измерения"
    assert "fixture" in chart["title"] and "actions" not in chart
    proofs = {check["surface_ref"]: check for check in result["representative_surface_checks"]}
    assert len(proofs) == 9
    assert proofs["example-trend"]["observable_runtime_refs"][0].endswith(
        "@workspace-group-results.children.@workspace-group-analytics.children.@example-trend")
    assert proofs["pm-preview-slot"]["observable_runtime_refs"][0].endswith(
        "@workspace-group-results.children.@workspace-group-owner-work.children.@pm-preview-slot")
    assert any(row["mapping_id"] == "workspace.metric_series" for row in result["contract_lowering"]["workspace_family"]["relations"])
    assert not component_contract_findings(result["webui"])


@pytest.mark.parametrize("fault", ["live_binding", "duplicate_slot", "blank_slot", "false_proof", "renderer_only"])
def test_chart_requires_an_explicit_typed_fixture_and_consistent_observations(fault):
    from adaos.e2e.composable_workspace_conformance import workspace_analytics_reference
    from adaos.services.builder_intent import capture_intent, compile_prototype_brief

    candidate, brief = workspace_analytics_reference(*reference("pm"))
    chart = candidate["capability_surfaces"][-1]
    if fault == "live_binding":
        chart["binding_mode"] = "live"
    elif fault == "duplicate_slot":
        chart["fixture"]["points"][1]["x"] = " 01 "
    elif fault == "blank_slot":
        chart["fixture"]["points"][1]["x"] = " "
    elif fault == "false_proof":
        chart["proof"]["observed_count"] = 3
    elif fault == "renderer_only":
        interface = brief["interface_context"]
        interface["functional_surface_refs"].remove("visual.metricChart")
        brief = compile_prototype_brief(capture_intent(brief["problem"]["value"]), interface_context=interface)
    with pytest.raises(BuilderWorkflowError):
        compile_semantic_prototype_candidate(candidate, brief=brief)


@pytest.mark.parametrize("name", ["builder", "pm"])
@pytest.mark.parametrize("preview", [False, True])
def test_workspace_derived_provider_schema_has_explicit_scalar_discriminator_types(name, preview):
    # The strict provider rejected the formerly valid JSON Schema shorthand
    # at /properties/kind on a real native schema request (HTTP 400).
    from adaos.e2e.composable_workspace_conformance import native_reference_candidate, workspace_preview_reference
    candidate, brief = reference(name)
    if preview:
        candidate, brief = workspace_preview_reference(candidate, brief, name)
    provider = semantic_prototype_provider_contract(version="v2", brief=brief)

    def visit(node):
        if "enum" in node or "const" in node:
            assert "type" in node
        for key in ("$defs", "properties"):
            for value in node.get(key, {}).values():
                visit(value)
        for key in ("anyOf", "oneOf", "allOf"):
            for value in node.get(key, []):
                visit(value)
        if isinstance(node.get("items"), dict):
            visit(node["items"])

    visit(provider)
    assert provider["$defs"]["workspaceConversationProof"]["properties"]["kind"] == {
        "const": "conversation_history", "type": "string"}
    assert provider["$defs"]["layout"]["properties"]["pattern"]["type"] == "string"
    # No changes to canonical source or literal admissibility.
    projected = native_reference_candidate(candidate, {"prototype_brief": brief,
        "output_locales": ["en", "ru"], "provider_output_schema": provider})
    projected["capability_surfaces"][0]["proof"]["kind"] = "invented"
    assert not Draft202012Validator(provider).is_valid(projected)


def test_functional_only_representative_state_has_a_distinct_checked_surface_not_fake_crud():
    from adaos.services.builder.task_spec import seal
    candidate, brief = reference("builder")
    brief["representative_states"] = {"state": "known", "value": ["Verification running"],
        "evidence": ["reviewed-interface-fixture"], "confidence": 1.0}
    brief = seal(brief, id_key="brief_id", prefix="brief:")
    candidate["requirement_bindings"].append({"requirement_ref": "representative_state:01",
        "semantic_refs": [{"kind": "surface", "id": "builder-operation"}]})
    compiled = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref="fixture:cw-state")
    assert compiled["semantic_document"]["representative_states"] == []
    assert compiled["semantic_document"]["resources"] == []
    assert any("builder-operation" in path for path in compiled["requirement_runtime_map"]["representative_state:01"])
    # A summary can disclose unavailability, but it is not an independently
    # checked state proof. No fallback to a convenient narrative or duplicate.
    bad = copy.deepcopy(candidate)
    bad["requirement_bindings"][-1]["semantic_refs"][0]["id"] = "builder-next"
    with pytest.raises(BuilderWorkflowError, match="one explicit state proof"):
        compile_semantic_prototype_candidate(bad, brief=brief)
    duplicate_brief = copy.deepcopy(brief)
    duplicate_brief["representative_states"]["value"].append("Independent approval waiting")
    duplicate_brief = seal(duplicate_brief, id_key="brief_id", prefix="brief:")
    duplicate = copy.deepcopy(candidate)
    duplicate["requirement_bindings"].append({"requirement_ref": "representative_state:02",
        "semantic_refs": [{"kind": "surface", "id": "builder-operation"}]})
    with pytest.raises(BuilderWorkflowError, match="each accepted state needs independent proof"):
        compile_semantic_prototype_candidate(duplicate, brief=duplicate_brief)
    wrong = copy.deepcopy(candidate)
    next(row for row in wrong["capability_surfaces"] if row["id"] == "builder-operation")["proof"]["status"] = "completed"
    with pytest.raises(BuilderWorkflowError):
        compile_semantic_prototype_candidate(wrong, brief=brief)


@pytest.mark.parametrize("fault",["ready","address","proof","unadmitted"])
def test_preview_fixture_cannot_claim_ready_owner_or_different_proof(fault):
    from adaos.e2e.composable_workspace_conformance import workspace_preview_reference
    candidate,old_brief=reference("builder")
    candidate,brief=workspace_preview_reference(candidate,old_brief,"builder")
    preview=candidate["capability_surfaces"][-1]
    if fault=="ready":preview["fixture"]["status"]="ready"
    elif fault=="address":preview["fixture"]["destination"]={"webspace_id":"desktop-dev"}
    elif fault=="proof":preview["proof"]["status"]="denied"
    else:brief=old_brief
    with pytest.raises(BuilderWorkflowError):
        compile_semantic_prototype_candidate(candidate,brief=brief)
