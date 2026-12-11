"""Closed input and read-only meaning of the decision summary renderer."""
from __future__ import annotations

import copy
import json
from pathlib import Path

from jsonschema import Draft202012Validator

from adaos.services.ui_widget_inputs import widget_input_findings


def test_summary_list_requires_explicit_readable_rows_and_no_effects():
    defs = json.loads((Path(__file__).resolve().parents[1] / "src/adaos/abi/webui.v1.schema.json").read_text("utf-8"))["$defs"]
    validator = Draft202012Validator({"$ref": "#/$defs/widgetConfig", "$defs": defs})
    widget = {"id": "review-criteria", "type": "ui.list", "area": "main", "inputs": {
        "variant": "summary", "itemIdKey": "id", "titleKey": "title", "subtitleKey": "description", "badgeKey": "status_label",
        "numbered": True, "emptyText": "Nothing to review", "emptyText_i18n": {"translations": {"en": "Nothing to review", "ru": "Нет критериев"}}},
        "dataSource": {"kind": "static", "literal": True, "value": [
            {"id": "a", "title": "Check the result", "description": "An exact criterion", "status_label": "Not yet verified"}]}}
    validator.validate(widget)
    assert not widget_input_findings({"widgets": [widget]})
    for patch in ({"selectedStateKey": "selected"}, {"buttons": [{"id": "approve"}]}, {"pagination": True}):
        wrong = {**widget, "inputs": {**widget["inputs"], **patch}}
        assert not validator.is_valid(wrong)
        assert widget_input_findings({"widgets": [wrong]})
    assert widget_input_findings({"widgets": [{**widget, "actions": [{"on": "select", "type": "updateState", "params": {"checked": True}}]}]})
    duplicate = copy.deepcopy(widget)
    duplicate["dataSource"]["value"].append(copy.deepcopy(widget["dataSource"]["value"][0]))
    assert widget_input_findings({"widgets": [duplicate]})
    malformed = copy.deepcopy(widget)
    malformed["dataSource"]["value"][0]["description"] = {"undisclosed": "data"}
    assert widget_input_findings({"widgets": [malformed]})
    empty = {**widget, "dataSource": {"kind": "static", "literal": True, "value": []}}
    assert not widget_input_findings({"widgets": [empty]})


def test_field_stack_is_an_optional_read_only_projection_not_status_strip():
    defs = json.loads((Path(__file__).resolve().parents[1] / "src/adaos/abi/webui.v1.schema.json").read_text("utf-8"))["$defs"]
    validator = Draft202012Validator({"$ref": "#/$defs/widgetConfig", "$defs": defs})
    widget = {"id": "idea", "type": "item.details", "area": "main", "inputs": {
        "fieldStack": True, "fields": [{"key": "purpose", "label": "Purpose"}]},
        "dataSource": {"kind": "static", "value": "$state.idea"}}
    validator.validate(widget)
    assert not widget_input_findings({"widgets": [widget]})
    for patch in ({"fieldStack": False}, {"statusStrip": True}):
        wrong = {**widget, "inputs": {**widget["inputs"], **patch}}
        assert not validator.is_valid(wrong)
        assert widget_input_findings({"widgets": [wrong]})
