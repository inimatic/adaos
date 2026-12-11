from pathlib import Path
import json

from jsonschema import Draft202012Validator

from adaos.services.ui_widget_inputs import input_contracts, widget_input_findings


SIZE = {"minPx": 280, "preferredPx": 420, "maxPx": 800, "remember": True, "preferenceMode": "scoped"}


def test_exact_preview_accepts_only_one_bounded_geometry_contract():
    validator = Draft202012Validator(input_contracts()["visual.workspacePreview"])
    assert validator.is_valid({})
    assert validator.is_valid({"minHeight": 420})
    assert validator.is_valid({"viewportSize": SIZE})
    assert not validator.is_valid({"minHeight": 420, "viewportSize": SIZE})
    assert not validator.is_valid({"viewportSize": {**SIZE, "remember": False}})
    assert not validator.is_valid({"viewportSize": {**SIZE, "maxPx": 1200}})
    assert not validator.is_valid({"viewportSize": {**SIZE, "address": "arbitrary"}})


def test_geometry_requires_increasing_limits_and_never_makes_static_preview_ready():
    widget = {"id": "preview", "type": "visual.workspacePreview", "area": "main",
              "inputs": {"viewportSize": SIZE}, "dataSource": {"kind": "static", "literal": True,
              "value": {"schema": "adaos.ui.workspace_preview.v1", "source_webspace_id": "fixture", "status": "not_selected"}}}
    assert widget_input_findings({"widgets": [widget]}) == []
    for invalid in ({**SIZE, "preferredPx": 820}, {**SIZE, "minPx": 420, "maxPx": 420},
                    {**SIZE, "preferredPx": True}):
        assert widget_input_findings({"widgets": [{**widget, "inputs": {"viewportSize": invalid}}]})
    assert widget_input_findings({"widgets": [{**widget, "dataSource": {**widget["dataSource"],
        "value": {**widget["dataSource"]["value"], "status": "ready"}}}]})


def test_scoped_region_preference_requires_explicit_adjustability_and_memory():
    abi = Path(__file__).resolve().parents[1] / "src/adaos/abi/webui.v1.schema.json"
    definitions = json.loads(abi.read_text("utf-8"))["$defs"]
    validator = Draft202012Validator(definitions["layoutRegionSize"])
    assert validator.is_valid({"minPx": 280, "preferredPx": 360, "maxPx": 680})
    assert validator.is_valid({"resizable": True, "remember": True})
    assert validator.is_valid({"minPx": 280, "preferredPx": 360, "maxPx": 680, "resizable": True, "remember": True, "preferenceMode": "scoped"})
    assert not validator.is_valid({"preferenceMode": "scoped"})
    assert not validator.is_valid({"resizable": True, "remember": False, "preferenceMode": "scoped"})


def test_scoped_geometry_admission_is_also_checked_for_layout_variants():
    # Every normal secondary body pane can opt in; there is no product ID.
    size = {"minPx": 280, "preferredPx": 360, "maxPx": 680, "resizable": True, "remember": True, "preferenceMode": "scoped"}
    secondary = {"id": "dialogue", "role": "inspector", "size": size, "presentation": {"wide": "pane", "compact": "stack"}}
    issues = []
    from adaos.services.webui_layout import scoped_geometry_findings
    scoped_geometry_findings({"pattern": "workbench", "regions": [secondary]}, report=lambda *args: issues.append(args))
    assert not issues
    scoped_geometry_findings({"pattern": "workbench", "regions": [{**secondary, "role": "status"}]}, report=lambda *args: issues.append(args), path=".variants[0]")
    assert issues[0][0] == "ui.layout.scoped_geometry_invalid"
