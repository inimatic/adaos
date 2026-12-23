"""Model-free ABI witnesses for independent workbench references."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from adaos.services.ui_capabilities import validate_webui_capabilities
from adaos.services.ui_widget_inputs import flatten_widgets
from adaos.services.webui_contract import validate_webui_contract


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "src/adaos/integrations/adaos-client/src/app/testing/fixtures/composable-workspaces"


@pytest.mark.parametrize("name", ["builder", "pm"])
def test_model_free_reference_is_admitted_ordinary_webui_without_owner_effects(name):
    document = json.loads((FIXTURES / f"{name}.webui.json").read_text(encoding="utf-8"))
    schema = json.loads((ROOT / "src/adaos/abi/webui.v1.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(document)
    validation = validate_webui_capabilities(document)
    assert validation["ok"], validation["findings"]
    assert not validate_webui_contract(document)
    page = document["ui"]["application"]["desktop"]["pageSchema"]
    assert page["meta"]["builder"]["data_mode"] == "fixture"
    for widget in flatten_widgets(page["widgets"]):
        assert not widget.get("dataSource") or widget["dataSource"]["kind"] == "static"
        assert all(action["type"] == "updateState" for action in widget.get("actions", []))
    assert any(widget["type"] == "ui.chat" for widget in page["widgets"])
    assert any(widget["type"] == "feedback.taskProgress" for widget in flatten_widgets(page["widgets"]))


def test_drive_composition_reference_uses_admitted_native_components_and_local_state():
    reference = Path(__file__).parent / "fixtures/composable_workspaces/drive.reference.webui.json"
    document = json.loads(reference.read_text(encoding="utf-8"))
    schema = json.loads((ROOT / "src/adaos/abi/webui.v1.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(document)
    validation = validate_webui_capabilities(document)
    assert validation["ok"], validation["findings"]
    assert not validate_webui_contract(document)

    application = document["ui"]["application"]
    page = application["desktop"]["pageSchema"]
    assert page["layout"]["appearance"] == "framed"
    assert page["layout"]["compactPeers"]["regionIds"] == ["left", "right"]
    native_actions = {"updateState", "mutateState", "navigateModal", "closeModal"}
    for surface in [page, *(modal["schema"] for modal in application["modals"].values())]:
        for widget in flatten_widgets(surface["widgets"]):
            assert not widget.get("dataSource") or widget["dataSource"]["kind"] == "static"
            assert {action["type"] for action in widget.get("actions", [])} <= native_actions
