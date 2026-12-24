"""Qualify the browsing shape through the same provider and compiler contracts."""

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError

from adaos.services.builder.errors import BuilderWorkflowError
from adaos.services.builder.prototype_publications import PrototypePublications
from adaos.services.builder.semantic_graph_model import semantic_document_to_graph, semantic_graph_to_document
from adaos.services.builder.semantic_prototype import (
    compile_semantic_prototype_candidate,
    semantic_prototype_candidate_contract,
)
from adaos.services.builder.semantic_workspace import workspace_exploration_provider_contract
from adaos.services.builder.workspace_browsing import shortcut_findings
from adaos.services.builder_intent import compile_prototype_brief
from adaos.services.ui_widget_inputs import flatten_widgets


@pytest.fixture
def candidate():
    fixture = Path(__file__).parent / "fixtures" / "composable_workspaces" / "drive.browsing.candidate.json"
    value = json.loads(fixture.read_bytes())
    value["requirement_bindings"] = [{"requirement_ref": "residual:01", "semantic_refs": [{"kind": "view", "id": "left_files"}]}]
    return value


@pytest.fixture
def brief():
    return compile_prototype_brief("Place the primary pane on the left.")


def test_drive_browsing_candidate_expresses_the_reference_structure(candidate, brief, tmp_path):
    wire = workspace_exploration_provider_contract(brief=brief, locales=("en",), review_details=True)
    Draft202012Validator(wire).validate(candidate)
    result = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref="fixture:drive-browser")
    document = result["semantic_document"]
    graph = semantic_document_to_graph(document)
    assert semantic_graph_to_document(graph) == document

    app = result["webui"]["ui"]["application"]
    page = app["desktop"]["pageSchema"]
    regions = {item["id"]: item for item in page["layout"]["regions"]}
    assert [regions[key]["placement"] for key in ("toolbar", "context", "commands", "transfers")] == [
        {"band": "top", "order": 10}, {"band": "bottom", "order": 10},
        {"band": "bottom", "order": 20}, {"band": "bottom", "order": 30},
    ]
    peers = page["layout"]["compactPeers"]
    assert peers["regionIds"] == ["left", "right"]
    assert peers["activeStateKey"] != peers["revealStateKey"]
    assert all(regions[name]["size"]["resizable"] and regions[name]["size"]["remember"] for name in peers["regionIds"])
    assert all("size" not in regions[name] or "resizable" not in regions[name]["size"]
               for name in ("toolbar", "context", "commands", "transfers"))

    widgets = {item["id"]: item for item in flatten_widgets(page["widgets"])}
    left, right = widgets["left_files"], widgets["right_files"]
    assert [column["label"].strip() for column in left["inputs"]["columns"]] == ["", "Name", "Size", "Date"]
    assert left["inputs"]["columns"][0]["kind"] == "icon"
    assert not left["inputs"].get("buttons") and not right["inputs"].get("buttons")
    assert left["inputs"]["selectedStateKey"] != right["inputs"]["selectedStateKey"]
    assert widgets["workspace-browser-queue"]["area"] == "transfers"
    assert widgets["workspace-browser-left-summary"]["area"] == "context"

    footer = widgets["workspace-browser-controls-shortcuts"]
    assert {item["id"]: item["shortcut"] for item in footer["inputs"]["buttons"] if "shortcut" in item} == {
        "rename": "F2", "preview": "F3", "copy": "F5", "new_folder": "F7",
    }
    menu = widgets["workspace-browser-controls-desktop_menu"]
    rename_button = next(item for item in footer["actions"] if item["on"] == "click:rename")
    rename_menu = next(item for item in menu["actions"] if item["on"] == "select:file:rename")
    for key in ("type", "params", "enabledIf"):
        assert rename_button[key] == rename_menu[key]
    copy = next(item for item in footer["actions"] if item["on"] == "click:copy")
    for action, expected in ((rename_button, {"source", "record"}), (copy, {"source", "destination", "count"})):
        params = action["params"]
        details = next(item for item in app["modals"][params["modalId"]]["schema"]["widgets"] if item["type"] == "item.details")
        bindings = details["dataSource"]["value"]
        assert set(bindings) == expected
        assert all(value.startswith("$state.") and value != "$state." + key for key, value in bindings.items())
        assert {value.removeprefix("$state.") for value in bindings.values()} == params["statePatch"].keys()
    assert len(result["source_map"]["operation:rename"]) == 3
    assert result["prototype_resources"] == []
    assert page["meta"]["builder"]["prototype_record_schemas"] == {}
    published = PrototypePublications(tmp_path).prepare(
        document, brief=brief, project_ref="scenario:drive_browsing_witness", change_id="drive-browser",
        revision="001", base_revision=None, previous_publication_ref=None,
    )
    assert published["resource_specs"] == []
    published_page = published["compiled"]["webui"]["ui"]["application"]["desktop"]["pageSchema"]
    assert published_page["initialState"]["workspace_browser_locations"] == page["initialState"]["workspace_browser_locations"]


def test_navigation_only_workspace_matches_provider_and_compiler(candidate, brief):
    browsing = candidate["layout"]["workspace"]["browsing"]
    browsing.update(operations=[], command_bars=[])
    provider = workspace_exploration_provider_contract(brief=brief, locales=("en",), review_details=True)
    Draft202012Validator(provider).validate(candidate)
    result = compile_semantic_prototype_candidate(candidate, brief=brief)
    page = result["webui"]["ui"]["application"]["desktop"]["pageSchema"]
    widgets = {widget["id"] for widget in flatten_widgets(page["widgets"])}
    assert {"left_files", "right_files"} <= widgets
    assert not any(widget.startswith("workspace-browser-controls-") for widget in widgets)


def test_operation_review_body_has_a_separate_budget_from_its_label(candidate, brief):
    browsing = candidate["layout"]["workspace"]["browsing"]
    rename = next(operation for operation in browsing["operations"] if operation["id"] == "rename")
    description = (
        "Check the selected file and confirm its new name. "
        "The name must be unique in the current folder. "
        "The prototype shows the change in this dialog for review. "
        "It leaves the fixture data intact."
    )
    assert len(description) > 160
    rename["description"] = {"en": description}
    provider = Draft202012Validator(workspace_exploration_provider_contract(
        brief=brief, locales=("en",), review_details=True,
    ))
    provider.validate(candidate)
    result = compile_semantic_prototype_candidate(candidate, brief=brief)
    modals = result["webui"]["ui"]["application"]["modals"]
    assert any(widget["inputs"].get("description") == description
               for modal in modals.values() for widget in flatten_widgets(modal["schema"]["widgets"]))

    rename["label"] = {"en": description}
    with pytest.raises(ValidationError):
        Draft202012Validator(semantic_prototype_candidate_contract(version="v2")).validate(candidate)


@pytest.mark.parametrize("fault, message", [
    ("region", "Use a bottom band"),
    ("target", "preview requires one of"),
    ("shortcut", "Shortcut F2 has overlapping invocations"),
    ("hierarchy", "acyclic hierarchy"),
])
def test_browsing_rejects_ambiguous_or_unreachable_behavior(candidate, brief, fault, message):
    browsing = candidate["layout"]["workspace"]["browsing"]
    if fault == "region":
        next(region for region in candidate["layout"]["regions"] if region["id"] == "transfers")["placement"] = None
    elif fault == "target":
        next(operation for operation in browsing["operations"] if operation["id"] == "preview")["target"] = "marked_records"
    elif fault == "shortcut":
        browsing["command_bars"][-1]["buttons"][1]["shortcut"] = "F2"
    else:
        browsing["locations"][0]["parent_ref"] = browsing["locations"][0]["id"]

    with pytest.raises(BuilderWorkflowError, match=message):
        compile_semantic_prototype_candidate(candidate, brief=brief)


def test_shortcut_requirement_checks_the_actual_operation_binding(candidate, brief):
    document = compile_semantic_prototype_candidate(candidate, brief=brief)["semantic_document"]
    brief = {"task_contract": {"requirements": [{"id": "rename", "statement": "F2 Rename", "verification_family": "runtime"}]}}
    binding = {"requirement_ref": "rename", "semantic_refs": ["operation:rename"]}
    document["requirement_bindings"] = [binding]
    assert shortcut_findings(document, brief) == []
    binding["semantic_refs"] = ["operation:preview", "command_bar:shortcuts"]
    assert [item["code"] for item in shortcut_findings(document, brief)] == ["semantic.shortcut_invocation_missing"]
