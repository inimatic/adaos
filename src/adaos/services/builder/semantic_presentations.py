"""Domain-neutral view presentation adapters for the semantic compiler."""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping

from adaos.services.ui_component_contracts import semantic_realization_choices

from .semantic_details import DETAIL_PROPERTIES
from .workflow import BuilderWorkflowError


EXTENDED_PRESENTATIONS = frozenset({"board", "tree", "chart", "accordion"})
OPTION_PRESENTATIONS = EXTENDED_PRESENTATIONS | {"list"}
VIEW_EXTRAS = frozenset({"surface", "media", "presentation_options", "compact_presentation", "field_display", "section", "scope_filters", "selection", "initial_selection_id", "selection_filter", "activation_source_view_ref", "preview_actions", "record_title", "draft_selection_field_ref", *DETAIL_PROPERTIES})


def apply_table_presentation(widget: dict, presentation: str, *, state_key: str | None = None) -> None:
    """Lower a presentation choice onto the same collection, bindings and actions."""
    choice = semantic_realization_choices()["mappings"]["collection.table.presentation"]
    if widget.get("type") != "ui.table":
        raise BuilderWorkflowError("table presentation requires a table collection")
    if presentation not in choice["alternatives"]:
        raise BuilderWorkflowError(f"unsupported table presentation: {presentation}")
    inputs = widget.setdefault("inputs", {})
    inputs["collectionPresentation"] = presentation
    if state_key is None:
        inputs.pop("collectionPresentationStateKey", None)
    else:
        inputs["collectionPresentationStateKey"] = state_key


def apply_list_presentation(widget: dict, presentation: str, *, state_key: str | None = None) -> None:
    """Use ui.list's display control without replacing the widget or its actions."""
    if widget.get("type") != "ui.list" or presentation not in {"list", "cards"}:
        raise BuilderWorkflowError(f"unsupported list presentation: {presentation}")
    inputs = widget.setdefault("inputs", {})
    collection = widget.get("collection")
    target = collection if isinstance(collection, dict) else inputs
    target["display" if target is collection else "variant"] = presentation
    inputs.pop("displayModeStateKey", None)
    if state_key is None:
        target.pop("displayModeStateKey", None)
    else:
        target["displayModeStateKey"] = state_key


def legacy_view(view: Mapping) -> dict:
    """Reuse v1 resource/command lowering without claiming its list is the final view."""
    result = {key: copy.deepcopy(value) for key, value in view.items()
              if key not in VIEW_EXTRAS and key != "resource_ref"}
    if result.get("presentation") in EXTENDED_PRESENTATIONS:
        result["presentation"] = "list"
    return result


def view_extras(view: Mapping) -> dict:
    result = {key: copy.deepcopy(view[key]) for key in VIEW_EXTRAS if key in view}
    if view.get("presentation") in EXTENDED_PRESENTATIONS:
        result["presentation"] = view["presentation"]
    return result


def presentation_findings(document: Mapping) -> list[dict]:
    resources = {resource["id"]: resource for resource in document["resources"]}
    findings = []
    for index, view in enumerate(document["views"]):
        def reject(detail: str) -> None:
            findings.append({"code": "semantic.presentation_invalid", "path": f"$.views[{index}]", "detail": detail})
        fields = {field["id"]: field for field in resources[view["resource_ref"]]["fields"]}
        visible = view["field_refs"]
        presentation = view.get("presentation")
        compact_presentation = view.get("compact_presentation")
        options = view.get("presentation_options") or {}
        if compact_presentation is not None and (
            view["role"] != "collection"
            or presentation != "table"
            or compact_presentation != "cards"
        ):
            reject("compact_presentation=cards requires a table collection")
        if options and view['role'] != 'collection':
            reject("Record details/editor views require presentation_options=null; use a collection for grouped records")
        elif options and presentation not in OPTION_PRESENTATIONS:
            reject("presentation_options require list, board, tree, chart or accordion")
        if view.get("field_display") and (view["role"] != "collection" or presentation not in {"list", "table", "cards", "accordion"}):
            reject("field_display requires a list, table, cards or accordion collection")
        display_refs = [entry["field_ref"] for entry in view.get("field_display") or []]
        if len(display_refs) != len(set(display_refs)) or any(ref not in visible for ref in display_refs):
            reject("field_display must reference unique visible fields")
        table_displays = [entry["table"] for entry in view.get("field_display") or [] if "table" in entry]
        if table_displays and presentation != "table":
            reject("Table field presentation requires a table collection")
        icons = [item["leading_icon"] for item in table_displays if item["leading_icon"] is not None]
        icon_fields = [icon["icon_field_ref"] for icon in icons]
        if len(set(icon_fields)) != len(icon_fields) or set(icon_fields).intersection(visible):
            reject("Leading icon fields must be distinct and omitted from visible columns")
        for icon in icons:
            for ref in icon.values():
                if ref is not None and (fields.get(ref, {}).get("value_type") != "short_text"
                                        or fields[ref].get("editable")):
                    reject(f"Table icon decoration requires an owned read-only short text field: {ref}")
            if any(not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", str(value))
                   for record in resources[view["resource_ref"]]["records"]
                   if (value := record.get(icon["icon_field_ref"])) is not None):
                reject("Leading icon fixture names must be icon tokens")
        if presentation == "list" and options:
            order = options.get("order_field_ref")
            if not options.get("draggable") or not order or order not in fields:
                reject("Reorderable lists require draggable=true and a declared order_field_ref")
            elif order not in visible:
                reject("A reorderable list must include order_field_ref in field_refs")
            elif fields[order]["value_type"] != "number" or not fields[order].get("editable"):
                reject("A reorderable list requires an editable numeric order field")
            elif any(options.get(key) for key in ("group_field_ref", "parent_field_ref", "value_field_ref")):
                reject("A reorderable list uses only order_field_ref")
            elif (
                view.get("query_controls")
                or view.get("scope_filters")
                or view.get("filter")
                or view.get("selection_filter")
            ):
                reject("A reorderable list cannot be filtered because hidden records make rank movement ambiguous")
        if presentation not in EXTENDED_PRESENTATIONS:
            continue
        if presentation in {'tree', 'chart'} and view.get('media'):
            reject('Tree and chart media need a companion details or card view')
        if view["role"] != "collection":
            reject("Extended presentations require collection role")
            continue
        group, parent, value = (options.get(key) for key in ("group_field_ref", "parent_field_ref", "value_field_ref"))
        required = {"board": [group], "tree": [parent], "chart": [group, value], "accordion": [group]}[presentation]
        if any(not ref or ref not in fields for ref in required):
            reject(f"{presentation} requires declared presentation field references")
            continue
        if presentation in {"board", "accordion", "chart"} and any(ref not in visible for ref in required):
            reject("Grouping and plotted values must be included in field_refs")
        if presentation == "board":
            field = fields[group]
            if field["value_type"] != "choice" or any(not isinstance(option["value"], str) for option in field.get("options") or []):
                reject("Board lanes require a string choice field")
            if options.get("draggable") and not field.get("editable"):
                reject("A draggable board requires an editable lane field")
            if len(visible) > 10:
                reject('Board supports a title, lane and up to eight card fields; use details for additional fields')
        elif options.get("draggable"):
            reject("Only board lane movement is currently executable; other dragging needs a capability gap")
        if presentation == "chart":
            if (view.get('selection') or {}).get('mode') == 'single' or view.get('initial_selection_id'):
                reject('Charts do not select records; use a companion selectable collection')
            if fields[value]["value_type"] != "number":
                reject("Chart value_field_ref must be numeric")
            if set(visible) != {group, value}:
                reject("A chart renders only its x and y fields; place additional fields in a companion view")
        if presentation == "tree":
            parent_field = fields[parent]
            # Relationship lowering supplies live selectors as string choices.
            string_choice = parent_field["value_type"] == "choice" and all(
                isinstance(option["value"], str) for option in parent_field.get("options") or []
            )
            if parent_field["value_type"] != "short_text" and not string_choice:
                reject("Tree parent ids require string record references")
            if len([ref for ref in visible if ref != parent]) > 3:
                reject("Tree renders a title, subtitle and value; use a details view for additional fields")
    return findings


def _compile_table_columns(view: Mapping, inputs: dict, source_map: dict, root: str) -> None:
    presentations = {entry["field_ref"]: entry["table"] for entry in view.get("field_display") or [] if "table" in entry}
    if not presentations:
        return
    path = root + ".inputs.columns."
    columns, moved, icon_refs = [], {}, []
    for index, column in enumerate(inputs["columns"]):
        presentation = presentations.get(column["key"])
        if presentation:
            if presentation["width_px"] is not None:
                column["width"] = f"{presentation['width_px']}px"
            if presentation["compact_visibility"] is not None:
                column["compactVisibility"] = presentation["compact_visibility"]
            column["sortable"] = presentation["sortable"]
            if icon := presentation["leading_icon"]:
                icon_column = {"label": " ", "width": "26px", "kind": "icon"}
                if column.get("compactVisibility"):
                    icon_column["compactVisibility"] = column["compactVisibility"]
                for semantic_key, runtime_key in (("icon_field_ref", "key"), ("tooltip_field_ref", "tooltipKey"),
                                                  ("tone_field_ref", "iconToneKey")):
                    if field := icon[semantic_key]:
                        icon_column[runtime_key] = field
                        icon_refs.append((field, f"{path}{len(columns)}.{runtime_key}"))
                columns.append(icon_column)
        moved[str(index)] = str(len(columns))
        columns.append(column)
    for refs in source_map.values():
        for index, ref in enumerate(refs):
            if ref.startswith(path):
                column, separator, suffix = ref[len(path):].partition(".")
                if column in moved:
                    refs[index] = path + moved[column] + separator + suffix
    for field, ref in icon_refs:
        source_map.setdefault(f"field:{field}", []).append(ref)
    inputs["columns"] = columns


def compile_presentations(document: Mapping, webui: dict, source_map: dict) -> None:
    findings = presentation_findings(document)
    if findings:
        raise BuilderWorkflowError("; ".join(item["detail"] for item in findings))
    page = webui["ui"]["application"]["desktop"]["pageSchema"]
    widgets = {widget["id"]: widget for widget in page["widgets"]}
    fields = {resource["id"]: {field["id"]: field for field in resource["fields"]} for resource in document["resources"]}
    for view in document["views"]:
        if view["role"] != "collection":
            continue
        widget = widgets[view["id"]]
        inputs = widget["inputs"]
        root = f"ui.application.desktop.pageSchema.widgets.@{view['id']}"
        refs = view["field_refs"]
        presentation = view.get("presentation")
        compact_presentation = view.get("compact_presentation")
        options = view.get("presentation_options") or {}
        if presentation == "list" and options.get("draggable"):
            order = options["order_field_ref"]
            inputs.update(
                reorder={"enabled": True, "orderKey": order, "axis": "vertical"},
                sort={"key": order, "direction": "asc", "numeric": True},
            )
            widget["actions"].append({
                "on": "move", "type": "resourceOperation",
                "target": widget["dataSource"]["resourceType"],
                "params": {
                    "operation_id": "update",
                    "record_id": "$event.id",
                    "expected_revision": "$event.revision",
                    "payload": "$event.patch",
                },
            })
        if presentation == "table" and compact_presentation == "cards":
            inputs["compactPresentation"] = "cards"
        group, parent, value = (options.get(key) for key in ("group_field_ref", "parent_field_ref", "value_field_ref"))
        resource_fields = fields[view["resource_ref"]]
        if presentation in EXTENDED_PRESENTATIONS:
            field_paths = {}
            title_key = inputs.get("titleKey", refs[0])
            if presentation == "board":
                field = resource_fields[group]
                # Labels are already localized in the v1 display dictionary.
                prefix = next((item.get("valueI18nPrefix") for item in inputs["meta"] if item["key"] == group), None)
                lanes = [{"id": item["value"], "label": next(text for locale, text in item["label"].items() if locale != "key"),
                          **({"label_i18n": {"key": f"{prefix}{item['value']}"}} if prefix else {})} for item in field["options"]]
                new_inputs = {"laneKey": group, "itemIdKey": "id", "titleKey": title_key,
                              "lanes": lanes, "dragDrop": bool(options.get("draggable")), "reorderWithinLane": False, "cardFields": []}
                for key in ('selectedStateKey', 'selectionMode', 'selectionIndicator', 'rowActivation'):
                    if key in inputs:
                        new_inputs[key] = copy.deepcopy(inputs[key])
                field_paths[title_key] = root + ".inputs.titleKey"
                field_paths[group] = root + ".inputs.laneKey"
                for ref in refs:
                    if ref in {title_key, group}:
                        continue
                    meta = next(item for item in inputs["meta"] if item["key"] == ref)
                    new_inputs["cardFields"].append({key: copy.deepcopy(item) for key, item in meta.items()
                        if key in {"key", "label", "label_i18n", "valueLabels", "valueI18nPrefix",
                                   "optionsDataSource", "optionValuePath", "optionLabelPaths"}} | {"presentation": "text"})
                    field_paths[ref] = root + f".inputs.cardFields.{len(new_inputs['cardFields']) - 1}.key"
                widget.update(type="collection.board", inputs=new_inputs)
                if inputs.get('imageKey'):
                    new_inputs['imageKey'] = inputs['imageKey']
                if options.get("draggable"):
                    widget["actions"].append({"on": "move", "type": "resourceOperation",
                        "target": widget["dataSource"]["resourceType"], "params": {
                        "operation_id": "update",
                        "record_id": "$event.id", "expected_revision": "$event.revision", "payload": "$event.patch",
                    }})
            elif presentation == "chart":
                widget.update(type="visual.metricChart", inputs={"pointsKey": "items", "xKey": group, "yKey": value,
                                                                 "showSummary": True})
                widget.pop("actions", None)
                field_paths = {group: root + ".inputs.xKey", value: root + ".inputs.yKey"}
            elif presentation == "tree":
                visible = [ref for ref in refs if ref != parent]
                selection = next((key for action in widget.get('actions', [])
                                  if action.get('on') == 'select' and action.get('type') == 'updateState'
                                  for key, expression in action.get('params', {}).items() if expression == '$event.id'), None)
                new_inputs = {"parentIdKey": parent, "idKey": "id", "hideRoot": True,
                              "selectionMode": "all", "wrapTitles": True}
                if selection:
                    new_inputs['selectedStateKey'] = selection
                for ref, key in zip(visible, ("titleKey", "subtitleKey", "valueKey")):
                    new_inputs[key] = ref
                    field_paths[ref] = root + ".inputs." + key
                field_paths[parent] = root + ".inputs.parentIdKey"
                widget.update(type="collection.tree", inputs=new_inputs)
            else:
                inputs.update(variant="cards", groupBy=group, groupDisplay="accordion")
            if field_paths:
                replacements = {
                    old: new for ref, new in field_paths.items()
                    for old in source_map.get(f"field:{ref}", []) if old.startswith(root + ".inputs.")
                }
                if inputs.get('emptyState'):
                    replacements[root + '.inputs.emptyState'] = root + '.inputs.emptyText'
                for paths in source_map.values():
                    paths[:] = list(dict.fromkeys(
                        replacements.get(path, path) for path in paths
                        if path in replacements or not path.startswith(root + ".inputs.")
                    ))
                for ref, path in field_paths.items():
                    paths = source_map.setdefault(f"field:{ref}", [])
                    if path not in paths:
                        paths.append(path)
            if presentation != 'accordion' and inputs.get('emptyState'):
                empty = inputs['emptyState']
                widget['inputs'].update(emptyText=empty['title'], emptyText_i18n=empty['title_i18n'])
        for display in view.get("field_display") or []:
            inputs = widget["inputs"]
            ref = display["field_ref"]
            if widget["type"] == "ui.table":
                target = next(column for column in inputs["columns"] if column["key"] == ref)
            elif inputs.get("titleKey") == ref:
                inputs.update(titleOverflow=display["overflow"], titleAlign=display["align"])
                continue
            else:
                target = next(meta for meta in inputs["meta"] if meta["key"] == ref)
            target.update(overflow=display["overflow"], align=display["align"])
        if widget["type"] == "ui.table":
            _compile_table_columns(view, widget["inputs"], source_map, root)
