import json
from pathlib import Path

from jsonschema import Draft202012Validator
from adaos.sdk.developer import ui


def test_bounded_record_selection_is_a_native_webui_contract():
    document = {'schema': 'adaos.webui.v1', 'ui': {'application': {'desktop': {'pageSchema': {
        'id': 'compare', 'initialState': {'cityIds': []},
        'layout': {'version': 2, 'pattern': 'collection', 'density': 'comfortable',
                   'interaction': {'selection': 'multiple'}, 'regions': [
                       {'id': 'main', 'role': 'collection', 'priority': 100,
                        'presentation': {'wide': 'pane', 'compact': 'stack'}},
                   ]},
        'widgets': [{'id': 'cities', 'type': 'ui.table', 'area': 'main',
                     'inputs': {'rowKey': 'id', 'selectedStateKey': 'cityIds',
                                'selectionIndicator': 'checkbox', 'maxSelected': 4,
                                'selectionLimitText': '{count} / {max}',
                                'columns': [{'key': 'name'}]},
                     'dataSource': {'kind': 'static', 'value': []},
                     'actions': [{'on': 'select', 'type': 'mutateState', 'params': {'operations': [
                         {'op': 'toggleArrayItem', 'path': 'cityIds', 'value': '$event.id'},
                     ]}}]}],
    }}}}}
    assert ui.validate_contract(document)['ok']
    result = ui.validate(document)
    assert result['ok'], result


def test_builder_discovers_a_valid_revision_bound_batch_edit_from_the_form_contract():
    abi = Path(__file__).resolve().parents[1] / "src/adaos/abi"
    catalog = json.loads((abi / "ui.capability_catalog.v1.json").read_text(encoding="utf-8"))
    form = next(item for item in catalog["components"] if item["id"] == "ui.form")
    edit = form["manifest"]["editable_batch"]["edit"]
    schema = json.loads((abi / "webui.v1.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/mutateStateActionParams"})
    assert validator.is_valid(edit["params"])
    row = edit["params"]["operations"][0]
    for invalid in ({**row, "match": {}}, {**row, "changes": {"reason.deep": "x"}},
                    {**row, "changes": {"constructor": "x"}}):
        assert not validator.is_valid({"operations": [invalid]})
