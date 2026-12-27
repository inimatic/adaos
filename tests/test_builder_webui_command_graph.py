import copy

import pytest

from adaos.sdk.builder import semantic_ui
from adaos.services.builder.errors import BuilderWorkflowError


def _webui():
    toolbar = {
        "id": "toolbar", "type": "ui.actions", "visibleIf": "$state.view === 'main'",
        "inputs": {"buttons": [{"id": name, "label": name} for name in ("sources", "about", "save")]},
        "actions": [
            {"on": "click:sources", "type": "updateState", "params": {"view": "sources"}},
            {"on": "click:about", "type": "updateState", "params": {"view": "about"}},
            {"on": "click:save", "type": "callSkill", "tool": "notes.save", "params": {"id": "$state.id"}},
        ],
    }
    return {"ui": {"application": {"desktop": {"pageSchema": {"widgets": [toolbar]}}}}}


def _toolbar(webui):
    return webui["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0]


MENU = {"widget_ref": "widget:toolbar", "members": ["button:toolbar:sources", "button:toolbar:about"],
        "id": "project", "labels": {"en": "Project", "ru": "Проект"}}


def test_imported_menu_changes_invocation_only_and_preserves_other_commands():
    original = _webui()
    before = copy.deepcopy(original)
    graph = semantic_ui.import_webui_commands(original)
    assert semantic_ui.preview_webui_command_menu(original, graph) == before
    candidate = semantic_ui.preview_webui_command_menu(original, graph, menu=MENU)
    toolbar = _toolbar(candidate)
    assert [button["id"] for button in toolbar["inputs"]["buttons"]] == ["project", "save"]
    assert toolbar["inputs"]["buttons"][0]["options"] == _toolbar(before)["inputs"]["buttons"][:2]
    assert toolbar["actions"] == [
        {**_toolbar(before)["actions"][0], "on": "select:project:sources"},
        {**_toolbar(before)["actions"][1], "on": "select:project:about"},
        _toolbar(before)["actions"][2],
    ]
    assert toolbar["visibleIf"] == _toolbar(before)["visibleIf"]
    assert original == before


def test_import_checks_the_source_and_rejects_an_event_dependent_action():
    original = _webui()
    graph = semantic_ui.import_webui_commands(original)
    _toolbar(original)["actions"][0]["params"]["view"] = "$event.value"
    with pytest.raises(BuilderWorkflowError, match="differs from its WebUI source"):
        semantic_ui.preview_webui_command_menu(original, graph, menu=MENU)
    with pytest.raises(BuilderWorkflowError, match="requires a separate review"):
        semantic_ui.preview_webui_command_menu(original, semantic_ui.import_webui_commands(original), menu=MENU)
