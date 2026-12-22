"""Lower reading, status and decision affordances onto exact Details projections."""

from __future__ import annotations

import copy
from collections.abc import Mapping


DETAIL_PROPERTIES = ("detail_presentation", "initially_open", "decision_after_field_ref", "supporting_field_refs")
REVIEW_PRESENTATION_GUIDANCE = (
    "Bring the exact material, its status and the decision together. Use reading for long evidence, "
    "status for a short observation and an internationalizable record_title where identity helps. "
    "Use details_action for an existing record, with one primary decision. An activated details view reads "
    "the exact record from its source collection's permanent scope. When the first useful screen needs that "
    "material, initially_open can show one exact initial record. When people decide from the result itself, "
    "put the decision immediately after the material field using decision_after_field_ref. Use supporting_field_refs "
    "to make secondary explanations available after the decision. Keep essential evidence outside the disclosure. "
    "On compact screens give the current material and decision room. Higher priority puts an implicitly ordered "
    "inline region earlier in the compact stack. Use the existing status and disclosure "
    "presentations to avoid repeating project context. Keep the declared editor, the related precondition "
    "and all stored effects in the same command. Core derives action visibility from the exact selected record "
    "and the stored related precondition."
)


def uses_detail_choices(document):
    return any(isinstance(view, Mapping) and any(key in view for key in DETAIL_PROPERTIES)
               for view in document.get("views") or []) or any(
        isinstance(command, Mapping) and isinstance(command.get("exposure"), Mapping)
        and command["exposure"].get("placement") == "details_action" for command in document.get("commands") or []
    )


def detail_choice_provider_profile(contract, *, enabled, strict):
    definitions = contract["$defs"]
    view = definitions["view"]
    exposure = definitions["commandExposure"]
    details = copy.deepcopy(exposure)
    exposure["properties"]["placement"]["enum"].remove("details_action")
    for key in ("details_view_ref", "primary"):
        exposure["properties"].pop(key)
    if not enabled:
        for key in DETAIL_PROPERTIES:
            view["properties"].pop(key)
        return
    details["properties"].pop("collection_view_ref")
    if "collection_view_ref" in details["required"]:
        details["required"].remove("collection_view_ref")
    details["properties"]["placement"] = {"type": "string", "enum": ["details_action"]}
    details["properties"]["presentation"] = {"type": "string", "enum": ["button"]}
    details["required"].append("details_view_ref")
    if strict:
        details["required"].append("primary")
    details["description"] = (
        "Expose the existing record command beside the evidence in a same-resource details view. "
        "Name a details view opened by a collection. The editor remains the command owner. "
        "Use button presentation and choose only one primary decision per details view."
    )
    definitions["commandExposure"] = {"anyOf": [exposure, details]}


def detail_choice_findings(document):
    views = {view["id"]: view for view in document["views"]}
    resource_fields = {
        resource["id"]: {field["id"]: field for field in resource["fields"]}
        for resource in document["resources"]
    }
    decision_views = _decision_views(document)
    primary_details = set()
    findings = []
    initial_view = None
    for view in views.values():
        if selection := view.get("draft_selection_field_ref"):
            field = resource_fields.get(view["resource_ref"], {}).get(selection, {})
            selected_update = any(command["view_ref"] == view["id"] and command["kind"] == "update"
                                  and selection in command["input_field_refs"]
                                  and selection not in command.get("fixed_values", {}) for command in document["commands"])
            if (view["role"] != "editor" or selection not in view["field_refs"] or not field.get("editable")
                    or field.get("value_type") != "long_text" or not selected_update):
                findings.append({
                    "code": "semantic.draft_selection_invalid",
                    "path": f"$.views.@{view['id']}.draft_selection_field_ref",
                    "detail": "Select an editable long-text field in an editor with a selected-record update.",
                })
        if view.get("detail_presentation") is not None and view["role"] != "details":
            findings.append({"code": "semantic.details_presentation_invalid", "path": f"$.views.@{view['id']}.detail_presentation",
                             "detail": "Reading and status presentations apply to a single-record details view."})
        if view.get("initially_open"):
            source = views.get(view.get("activation_source_view_ref"), {})
            if initial_view or view["role"] != "details" or not source.get("initial_selection_id"):
                findings.append({"code": "semantic.details_initial_view_invalid", "path": f"$.views.@{view['id']}.initially_open",
                                 "detail": "Open one details view initially. Its activating collection needs an explicit initial record."})
            else:
                initial_view = view["id"]
        anchor = view.get("decision_after_field_ref")
        if anchor:
            if view.get("detail_presentation") != "reading" or view["id"] not in decision_views or anchor not in view["field_refs"]:
                findings.append({"code": "semantic.details_action_anchor_invalid",
                                 "path": f"$.views.@{view['id']}.decision_after_field_ref",
                                 "detail": "Anchor the decisions to an existing visible field of the reading view that owns them."})
        supporting = set(view.get("supporting_field_refs") or ())
        if supporting and (view.get("detail_presentation") != "reading" or view["role"] != "details"
                           or not supporting < set(view["field_refs"]) or anchor in supporting):
            findings.append({"code": "semantic.details_supporting_fields_invalid",
                             "path": f"$.views.@{view['id']}.supporting_field_refs",
                             "detail": "Use a proper subset of the reading fields outside the decision anchor."})
    for command in document["commands"]:
        exposure = command.get("exposure") or {}
        if exposure.get("placement") != "details_action":
            if "details_view_ref" not in exposure and "primary" not in exposure:
                continue
            detail = "Only a details_action exposure takes details_view_ref or primary."
        else:
            editor = views.get(command["view_ref"], {})
            details_ref = exposure.get("details_view_ref")
            details = views.get(details_ref, {})
            source = views.get(details.get("activation_source_view_ref"), {})
            if command["kind"] == "create" or exposure.get("presentation") != "button" or exposure.get("collection_view_ref") is not None:
                detail = "Use a named button on a selected record, with its owner supplied by the details view."
            elif (details.get("role") != "details" or details.get("resource_ref") != editor.get("resource_ref")
                  or not source or editor.get("surface") not in {"modal", "side_sheet"}):
                detail = "Name an activated same-resource details view and a modal or side sheet editor."
            elif any(item["field_ref"] == "id" for item in source.get("scope_filters") or []):
                detail = "The review collection scope must leave id to the exact selected record."
            elif exposure.get("primary") and details_ref in primary_details:
                detail = "Choose one primary decision for this details view."
            else:
                if exposure.get("primary"):
                    primary_details.add(details_ref)
                continue
        findings.append({"code": "semantic.details_action_invalid", "path": f"$.commands.@{command['id']}.exposure",
                         "detail": detail})
    return findings


def _decision_views(document):
    return {command["exposure"].get("details_view_ref") for command in document["commands"]
            if (command.get("exposure") or {}).get("placement") == "details_action"}


def compile_detail_choices(document, webui, source_map):
    page = webui["ui"]["application"]["desktop"]["pageSchema"]
    widgets = {widget["id"]: widget for widget in page["widgets"]}
    views = {view["id"]: view for view in document["views"]}
    field_kinds = {resource["id"]: {field["id"]: field["value_type"] for field in resource["fields"]}
                   for resource in document["resources"]}
    decision_views = _decision_views(document)
    for view_id, view in views.items():
        if view["role"] != "details":
            continue
        widget = widgets[view_id]
        ref = f"ui.application.desktop.pageSchema.widgets.@{view_id}"
        if presentation := view.get("detail_presentation"):
            key, value = ("statusStrip", True) if presentation == "status" else ("presentation", "reading")
            widget["inputs"][key] = value
            source_map[f"view:{view_id}"].append(f"{ref}.inputs.{key}")
        if presentation == "reading":
            for entry in widget["inputs"]["fields"]:
                if field_kinds[view["resource_ref"]][entry["id"]] in {"long_text", "attachment"}:
                    entry["layout"] = "wide"
        if supporting := view.get("supporting_field_refs"):
            widget["inputs"]["supportingFields"] = list(supporting)
            source_map[f"view:{view_id}"].append(f"{ref}.inputs.supportingFields")
        if view_id not in decision_views:
            continue
        source = views[view["activation_source_view_ref"]]
        widget["inputs"].update(selectionMatch="exact", selectedStateKey=widget["selectedStateKey"],
                                showReadState=True, readStatePresentation="attention")
        if anchor := view.get("decision_after_field_ref"):
            widget["inputs"]["actionsAfterField"] = anchor
            source_map.setdefault(f"field:{anchor}", []).append(f"{ref}.inputs.actionsAfterField")
        for scope in source.get("scope_filters") or []:
            field = scope["field_ref"]
            widget["dataSource"]["query"]["filters"][field] = copy.deepcopy(scope["value"])
            source_map.setdefault(f"field:{field}", []).append(f"{ref}.dataSource.query.filters.{field}")


def bind_detail_editor(editor, selection):
    previous = editor["inputs"]["selectedStateKey"]
    editor["inputs"]["selectedStateKey"] = selection
    editor["dataSource"]["query"]["filters"]["id"] = f"$state.{selection}"
    for action in editor["actions"]:
        params = action.get("params") or {}
        if params.get("record_id") == f"$state.{previous}":
            params["record_id"] = f"$state.{selection}"


def compile_detail_opener(widget, command, form_button, *, selection, modal_id, source_map):
    from adaos.services.resources.prototype import COMMAND_AVAILABILITY_FIELD

    command_id = command["id"]
    event = f"click:{command_id}"
    actions = widget.setdefault("actions", [])
    actions.extend([
        {"id": command_id, "on": event, "type": "updateState",
         "label": form_button["label"], "label_i18n": copy.deepcopy(form_button["label_i18n"]),
         "variant": "primary" if command["exposure"].get("primary") else "secondary",
         "recordAvailabilityKey": f"{COMMAND_AVAILABILITY_FIELD}.{command_id}",
         "params": {selection: "$event.record.id"}},
        {"on": event, "type": "navigateModal", "params": {"modalId": modal_id}},
    ])
    source_map.setdefault(f"command:{command_id}", []).append(
        f"ui.application.desktop.pageSchema.widgets.@{widget['id']}.actions.@{command_id}"
    )
