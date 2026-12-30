"""Import existing action controls and compile a bounded menu proposal."""

from __future__ import annotations

import copy
import re
from collections import Counter
from collections.abc import Mapping

from jsonschema import Draft202012Validator

from adaos.services.builder_context import digest

from .errors import BuilderWorkflowError
from .semantic_ui import _walk
from .ui_patch_validation import _target, describe_patch_target

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_BUTTON_FIELDS = {"id", "label", "label_i18n", "icon"}


def _action_controls(webui):
    return [node for node in _walk(webui) if node.get("type") == "ui.actions" and isinstance(node.get("id"), str)]


def import_commands(webui):
    """Observe command declarations and their exact source addresses."""
    controls = _action_controls(webui)
    identities = Counter(widget["id"] for widget in controls)
    groups = []
    for widget in controls:
        identity = widget["id"]
        inputs = widget.get("inputs")
        if identities[identity] != 1 or not _ID.fullmatch(identity) or not isinstance(inputs, dict):
            continue
        rows, actions = inputs.get("buttons"), widget.get("actions", [])
        if not isinstance(rows, list) or not isinstance(actions, list):
            continue
        buttons = [row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)]
        if len(buttons) != len(rows) or len({button["id"] for button in buttons}) != len(buttons):
            continue
        groups.append({
            "ref": "widget:" + identity,
            "commands": [{
                "ref": f"button:{identity}:{button['id']}",
                "control": copy.deepcopy(button),
                "actions": [
                    copy.deepcopy(action) for action in actions
                    if isinstance(action, dict) and str(action.get("on", "")).split(":")[1:2] == [button["id"]]
                ],
            } for button in buttons],
        })
    return {"schema": "adaos.builder.webui_command_graph.v1", "source_digest": digest(webui), "groups": groups}


def _local_transition(action):
    params = action.get("params")
    return (set(action) == {"on", "type", "params"} and action["type"] == "updateState"
            and isinstance(params, dict) and bool(params)
            and all(value is None or type(value) in (bool, int, float)
                    or isinstance(value, str) and "$" not in value for value in params.values()))


def compile_presentation(webui, graph, *, menu=None):
    """Project an imported graph onto its exact source, with one optional local edit."""
    if graph != import_commands(webui):
        raise BuilderWorkflowError("The command graph differs from its WebUI source")
    candidate = copy.deepcopy(webui)
    if menu is None:
        return candidate
    if not isinstance(menu, Mapping) or set(menu) != {"widget_ref", "id", "labels", "members"}:
        raise BuilderWorkflowError("The menu needs an exact control, identity, labels and members")

    widget_ref = menu["widget_ref"]
    group = next((row for row in graph["groups"] if row["ref"] == widget_ref), None)
    if group is None:
        raise BuilderWorkflowError("The menu needs one addressed action control")
    menu_id, labels, members = menu["id"], menu["labels"], menu["members"]
    if (not isinstance(menu_id, str) or not _ID.fullmatch(menu_id)
            or not isinstance(labels, dict) or not labels or not labels.keys() <= {"en", "ru"}
            or any(not isinstance(text, str) or not text.strip() or len(text) > 160 for text in labels.values())
            or not isinstance(members, list) or not 2 <= len(members) <= 8
            or any(not isinstance(ref, str) for ref in members) or len(set(members)) != len(members)):
        raise BuilderWorkflowError("The menu needs localized labels and distinct existing command references")

    commands = {entry["ref"]: (index, entry) for index, entry in enumerate(group["commands"])}
    if not set(members) <= commands.keys():
        raise BuilderWorkflowError("All menu members must belong to the same action control")
    indexes = [commands[ref][0] for ref in members]
    if indexes != list(range(indexes[0], indexes[0] + len(indexes))):
        raise BuilderWorkflowError("Menu members must be adjacent and keep their original order")
    widget = _target(candidate, widget_ref)
    if widget["type"] != "ui.actions" or any(row["id"] == menu_id for row in widget["inputs"]["buttons"]):
        raise BuilderWorkflowError("The menu identity conflicts with an existing control")
    if any(not isinstance(action, dict) or not isinstance(action.get("on"), str)
           for action in widget.get("actions", [])):
        raise BuilderWorkflowError("The menu control contains an unresolved event handler")
    if any(action["on"].split(":")[1:2] == [menu_id] for action in widget.get("actions", [])):
        raise BuilderWorkflowError("The menu identity already has an event handler")

    options = []
    triggers = {}
    for ref in members:
        command = commands[ref][1]
        control, actions = command["control"], command["actions"]
        click = "click:" + control["id"]
        if (not _ID.fullmatch(control["id"]) or not set(control) <= _BUTTON_FIELDS
                or not actions or any(action["on"] != click or not _local_transition(action) for action in actions)):
            raise BuilderWorkflowError(f"Command {ref} requires a separate review of its invocation and controls")
        options.append(copy.deepcopy(control))
        triggers[click] = f"select:{menu_id}:{control['id']}"
    widget["inputs"]["buttons"][indexes[0]:indexes[-1] + 1] = [{
        "id": menu_id, "label": labels.get("en") or labels["ru"], "label_i18n": {"translations": copy.deepcopy(labels)},
        "displaySelectedLabel": False, "overflow": "never", "options": options,
    }]
    contract = describe_patch_target(webui, widget_ref, ["inputs", "buttons"], expected_digest=graph["source_digest"])
    if not contract["ok"] or not Draft202012Validator(contract["property_schema"]).is_valid(widget["inputs"]["buttons"]):
        raise BuilderWorkflowError("The menu does not satisfy the action control input contract")
    for action in widget.get("actions", []):
        if action["on"] in triggers:
            action["on"] = triggers[action["on"]]
    return candidate
