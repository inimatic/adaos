import copy
import json
from pathlib import Path

import pytest
from jsonschema import ValidationError

from adaos.e2e.component_contract_conformance import load_slice
from adaos.services.ui_component_contracts import (
    component_registration_types, contract_impact, load_component_contract,
    project_component_contract, validate_component_contract, component_contract_scope, component_contract_findings,
    lowering_receipt,
    project_workspace_component_contract, component_family_projections,
)
from adaos.services.builder.semantic_prototype import compile_semantic_prototype

ROOT = Path(__file__).resolve().parents[1]


def test_generated_client_registration_types_have_one_source():
    expected = component_registration_types()
    assert (ROOT / "src/adaos/integrations/adaos-client/src/app/runtime/component-contract.generated.ts").read_text(encoding="utf-8") == expected
    assert "readonly ContractQueryControl[]" in expected and "Record<ContractWidgetType" in expected


def test_list_metadata_abi_and_renderer_types_are_derived_from_the_owned_contract():
    from adaos.services.root_mcp.descriptor_search import get_descriptor_item
    from adaos.services.ui_component_contracts import runtime_list_metadata_shape, choice_value_label_texts_shape
    declaration=load_component_contract()
    schema=json.loads((ROOT/'src/adaos/abi/webui.v1.schema.json').read_text(encoding='utf8'))
    runtime=runtime_list_metadata_shape()
    assert schema['$defs']['listInputs']['properties']['meta']['items']==runtime
    assert schema['$defs']['choiceValueLabelTexts']==choice_value_label_texts_shape()
    # Runtime-only caption specs are typed, but cannot rebase the already
    # qualified model-facing component family or add a semantic data port.
    assert runtime['properties'].pop('valueLabelI18n')==choice_value_label_texts_shape()
    assert runtime==declaration['input_shapes']['ContractListMetadata']
    projection=project_component_contract()
    assert projection['validation_index']['ui.list']['input_shapes']['meta']==declaration['input_shapes']['ContractListMetadata']
    assert 'ContractListMetadata' in component_registration_types()
    unit=next(row for row in projection['retrieval_units'] if row['id']=='ui.list')
    descriptor=get_descriptor_item(**unit['locator'])
    assert descriptor['item']['component_contract']['content']['input_shapes']['meta']==declaration['input_shapes']['ContractListMetadata']


def test_mappings_retain_required_composition_and_alternatives():
    projection = project_component_contract()
    mappings = {row["id"]: row for row in projection["mappings"]}
    assert mappings["collection.query"]["required"] == ["ui.table", "ui.queryToolbar"]
    assert mappings["editor.commands"]["source_roles"] == ["editor", "command"]
    assert mappings["editor.surface"]["alternatives"] == ["inline", "modal", "side_sheet"]
    assert all("tool_id" not in row for row in projection["mappings"])


@pytest.mark.parametrize("fault", ["required", "relation", "dependency", "schema"])
def test_malformed_or_incomplete_declarations_are_rejected(fault):
    value = load_component_contract()
    if fault == "required": value["mappings"][0]["required"] = []
    elif fault == "relation": value["mappings"][0]["alternatives"] = ["ui.form"]
    elif fault == "dependency": value["components"][0]["dependencies"] = ["missing"]
    else: value["components"][0]["unknown"] = True
    with pytest.raises((ValueError, ValidationError)):
        validate_component_contract(value)


def test_real_existing_relational_slice_compiles_with_scope_and_query():
    document, _ = load_slice(ROOT)
    result = compile_semantic_prototype(document, project_ref="project:contract-test")
    assert result["validation"]["ok"]
    page = result["webui"]["ui"]["application"]["desktop"]["pageSchema"]
    table = next(widget for widget in page["widgets"] if widget["id"] == "records-list")
    assert table["dataSource"]["query"]["filters"]["team_id"] == "team-1"
    assert table["dataSource"]["query"]["filters"]["state"].startswith("$state.")
    assert len(result["source_map"]["field:name"]) >= 2
    assert result["component_contract"] == project_component_contract()["provenance"]


def test_change_has_dependency_impact_without_rebasing_active_runs():
    previous = load_component_contract()
    current = copy.deepcopy(previous)
    current["version"] = "1.0.1"
    current["components"][0]["effects"].append("selection.changed")
    impact = contract_impact(previous, current)
    assert impact["affected_units"] == ["ui.queryToolbar", "ui.table"]
    assert impact["active_runs"] == "retain_pinned_snapshot"
    assert impact["requires_new_admission"]


def test_scoped_contract_evolution_rebuilds_real_compiler_catalog_and_descriptor():
    from adaos.services.ui_capabilities import ui_capability_catalog
    from adaos.services.root_mcp.descriptor_search import get_descriptor_item
    from adaos.services.builder.semantic_admission import compiler_digest
    document, _ = load_slice(ROOT)
    previous = load_component_contract()
    baseline = compile_semantic_prototype(document, project_ref="project:contract-evolution")
    fingerprint = compiler_digest()
    current = copy.deepcopy(previous)
    current["version"] = "2.0.0"
    current["input_shapes"]["ContractTableColumn"]["properties"]["label"]["maxLength"] = 24
    with component_contract_scope(current) as snapshot:
        assert compiler_digest() != fingerprint
        assert "component.projection_snapshot_incompatible" in {finding["code"] for finding in component_contract_findings(baseline["webui"])}
        rebuilt = compile_semantic_prototype(document, project_ref="project:contract-evolution")
        assert rebuilt["component_contract"]["version"] == "2.0.0"
        assert not component_contract_findings(rebuilt["webui"])
        assert rebuilt["semantic_document"] == baseline["semantic_document"]
        assert rebuilt["prototype_resources"] == baseline["prototype_resources"]
        catalog = ui_capability_catalog()
        assert catalog["component_contracts"] == [snapshot["provenance"], project_workspace_component_contract()["provenance"]]
        actual = get_descriptor_item(**snapshot["retrieval_units"][0]["locator"])
        assert actual["item"]["component_contract"] == snapshot["retrieval_units"][0]
        assert component_registration_types(current) != component_registration_types(previous)
    assert load_component_contract() == previous and compiler_digest() == fingerprint


def test_workspace_family_projects_typed_surface_contracts_with_distinct_provenance():
    from adaos.services.root_mcp.descriptor_search import get_descriptor_item
    from adaos.services.ui_capabilities import ui_capability_catalog
    base, workspace = component_family_projections()
    assert not set(base['validation_index']).intersection(workspace['validation_index'])
    assert workspace['provenance']['semantic_surface_grammar_digest'].startswith('sha256:')
    catalog = ui_capability_catalog()
    assert catalog['component_contracts'] == [base['provenance'], workspace['provenance']]
    for capability, surface in workspace['semantic_surfaces'].items():
        receipt = get_descriptor_item(descriptor_id='ui_capability_catalog', item_id=capability,
            expected_source_digest=workspace['provenance']['source_digest'])
        contract = receipt['item']['semantic_surface_contract']
        assert contract['grammar_digest'] == surface['grammar_digest']
        assert contract['binding_modes'] == ['fixture']
        assert contract['provenance'] == workspace['provenance']
    assert 'ui.list' in base['validation_index']  # cross-family use, not a second owner


@pytest.mark.parametrize("key,value", [("discovery_policy", {"known_locator": "Read directly with new authority"}), ("projection_version", "2")])
def test_global_dependencies_affect_every_unit_and_require_admission(key, value):
    previous = load_component_contract()
    current = copy.deepcopy(previous)
    current["version"] = "1.0.1"
    if isinstance(value, dict):
        current[key].update(value)
    else:
        current[key] = value
    impact = contract_impact(previous, current)
    assert impact["global_dependencies"] == [key]
    assert impact["affected_units"] == sorted(item["id"] for item in current["components"])
    assert impact["requires_new_admission"] and impact["fixtures"]


@pytest.mark.parametrize("fault", ["missing", "operation", "identity", "opener", "opener_route", "button", "target", "fixed", "missing_input", "unexpected_input", "wrong_input_expression", "duplicate", "authority", "record_identity", "record_missing", "record_expression"])
def test_lowering_requires_individual_command_and_composition_coverage(fault):
    document, _ = load_slice(ROOT)
    webui = compile_semantic_prototype(document, project_ref="project:lowering")['webui']
    form = next(item for modal in webui['ui']['application']['modals'].values() for item in modal['schema']['widgets'] if item['id'] == 'record-editor')
    complete = next(action for action in form['actions'] if action['id'] == 'complete')
    if fault == "missing": form['actions'].remove(complete)
    elif fault == "operation": complete['params']['operation_id'] = 'delete'
    elif fault == "identity": complete['params']['context']['prototype_command_id'] = 'save'
    elif fault == "button": form['inputs']['buttons'] = [button for button in form['inputs']['buttons'] if button['id'] != 'complete']
    elif fault == "target": complete['target'] = 'prototype.another.records'
    elif fault == "fixed": complete['params']['payload']['state'] = 'open'
    elif fault == "missing_input": next(action for action in form['actions'] if action['id'] == 'save')['params']['payload'].pop('name')
    elif fault == "unexpected_input": complete['params']['payload']['name'] = '$event.values.name'
    elif fault == "wrong_input_expression": complete['params']['payload']['review_note'] = 'Forged review'
    elif fault == "duplicate": form['actions'].append(copy.deepcopy(complete))
    elif fault == "authority": complete['params']['actor'] = {'role': 'owner'}
    elif fault == "record_identity": complete['params']['record_id'] = 'record-2'
    elif fault == "record_missing": complete['params'].pop('record_id')
    elif fault == "record_expression": complete['params']['record_id'] = '$event.values.id'
    elif fault == 'opener_route':
        table = next(item for item in webui['ui']['application']['desktop']['pageSchema']['widgets'] if item['id'] == 'records-list')
        next(action for action in table['actions'] if action.get('on') == 'click:edit' and action['type'] == 'navigateModal')['params']['route'] = 'missing'
    else:
        table = next(item for item in webui['ui']['application']['desktop']['pageSchema']['widgets'] if item['id'] == 'records-list')
        table['actions'] = [action for action in table['actions'] if action.get('on') != 'click:edit']
    with pytest.raises(ValueError, match="command_realization_missing"):
        lowering_receipt(document, webui)


@pytest.mark.parametrize('obligation', ['inputs', 'fixed_effects', 'guard', 'confirmation'])
def test_editor_entry_point_cannot_erase_source_command_obligations(obligation):
    from adaos.services.ui_component_contracts import CommandCompositionGap
    document, _ = load_slice(ROOT)
    source = next(command for command in document['commands'] if command['id'] == 'edit')
    if obligation == 'inputs': source['input_field_refs'].remove('review_note')
    elif obligation == 'fixed_effects': source['fixed_values']['state'] = 'done'
    elif obligation == 'guard': source['guard'] = {'when': {'field_ref': 'state', 'operator': 'equals', 'value': 'open'}, 'require_nonempty': ['review_note']}
    else: source['confirmation'] = {'key': 'confirm.edit', 'en': 'Confirm edit?', 'ru': 'Подтвердить?'}
    with pytest.raises(CommandCompositionGap) as rejected:
        compile_semantic_prototype(document, project_ref='project:composition-obligations')
    assert rejected.value.findings[0]['code'] == 'component.command_composition_incompatible'


def test_equal_fixed_effect_composition_preserves_runtime_effect(tmp_path):
    from adaos.sdk.developer.prototypes import derive_resource_specs
    from adaos.services.resources.prototype import PrototypeResourceService
    document, _ = load_slice(ROOT)
    for command in document['commands']:
        if command['id'] in {'edit', 'save'}:
            command['fixed_values']['state'] = 'done'
    compiled = compile_semantic_prototype(document, project_ref='project:composition-runtime')
    provider = PrototypeResourceService(tmp_path)
    specs = derive_resource_specs(compiled['webui'], compiled['prototype_resources'])
    for spec in specs:
        provider.materialize({'schema': 'adaos.builder.prototype_resource.v1', 'project_ref': 'project:composition-runtime',
            'change_id': 'composition', 'revision': '001', 'webui_digest': compiled['semantic_digest'], **spec})
    record = provider.operate(specs[0]['resource_definition']['resource_type'], 'update', record_id='record-1',
        payload={'name': 'First task', 'state': 'done', 'team_id': 'team-1', 'review_note': ''}, command_id='save')['record']
    assert record['state'] == 'done'
