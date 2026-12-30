"""Compile a paired browser over explicit Prototype fixture data."""

from __future__ import annotations

import copy
import re

from adaos.services.webui_layout import region_band

from .errors import BuilderWorkflowError


OPERATION_TARGETS = {
    "preview": {"current_record"},
    "select_all": {"active_location"},
    "clear_selection": {"marked_records"},
    "open_view": {"workspace", "active_location"},
    "review": {"workspace", "current_record", "active_location", "marked_records"},
    "enqueue": {"marked_records_to_peer"},
    "toggle_queue": {"workspace"},
}
_PREFIX = "workspace-browser-"
_ACTIVE = "workspace_browser_active"
_REVEAL = "workspace_browser_reveal"
_LOCATIONS = "workspace_browser_locations"
_JOBS = "workspace_browser_jobs"
_QUEUE_OPEN = "workspace_browser_queue_open"
_REVIEW = "workspace_browser_review_"
_RESERVED_KEYS = {"constructor", "prototype", "__proto__"}


def browsing_authoring_context():
    return {
        "applies_when": "Use layout.workspace.browsing for two independently navigable tables with a current record, marked rows, and shared commands. Keep ordinary collections for simple lists and CRUD.",
        "placement": "A command bar's band states where it must appear. For a menu above both panes use top. For a context strip, key bar or transfers below both panes use bottom and assign order. Match region_ref to an effective band. The utility role alone remains in body.",
        "panes": "Name two existing table views of one local fixture resource owned by this browser. Set selection to multiple, checkbox, select, and scope=view. Use one mixed table per pane. Builder supplies a draggable divider on desktop and a pane switch on compact screens. The pane declarations bind initial locations, the resource field binds each entry to a location, and the optional child location field enables opening folders. Give other views and record relationships their own resources.",
        "pane_chrome": "Use pane_chrome.show_titles=false to omit the table headings and their spacing. pane_chrome.navigation=inline places the source picker beside clickable source-relative breadcrumbs. Choosing the current source returns to its root. Inline navigation has no separate Up button.",
        "detail_fields": "Use description_field_ref for optional compact metadata in the selected-record summary. It accepts a short text or choice field, or null. Put file contents and other long text in preview_field_refs.",
        "location_fixtures": "A root location has parent_ref=null. A folder entry can reference a direct child location. A regular entry uses null for that field. Keep icon metadata in the resource and opt into the table name field's leading_icon decoration. Registered table glyphs include folder-outline, document-text-outline, grid-outline, archive-outline, image-outline, film-outline, and musical-notes-outline.",
        "commands": "A navigation-only workspace can leave operations and command_bars empty. Declare an operation once with its target, then reference its ID from command bars. A menu item and a button can invoke that same operation. Put shortcut on the button invocation. Each key can appear at most once per viewport. Bind a keyboard behavior to the operation, and bind a menu or bar layout to its command_bar.",
        "invocation_example": {
            "operation": {"id": "inspect", "label": {"en": "Preview"}, "operation": "preview",
                          "target": "current_record", "description": None},
            "region_placement": {"region_id": "footer", "placement": {"band": "bottom", "order": 20}},
            "command_bar": {"id": "keys", "region_ref": "footer", "band": "bottom", "visibility": "all",
                            "buttons": [{"operation_ref": "inspect", "shortcut": "F3"}], "menus": []},
        },
        "operation_targets": {kind: sorted(targets) for kind, targets in OPERATION_TARGETS.items()},
        "effects": "preview reads current_record and temporarily replaces the opposite pane on wide screens. On compact screens it opens a dialog over the listing and returns to the selected pane when dismissed. select_all marks the entries in the active location. clear_selection clears marked records. open_view uses view_ref (view:<id> or section:<id>) to open a declared create editor, a collection in settings, or the whole settings section. To expose one editor from a menu and a shortcut, reference that same operation twice. Use an actual view for an editor or list and review for a contextual mock review. enqueue confirms marked records to the peer location and records a simulated transfer. toggle_queue toggles the queue.",
    }


def browsing_declaration(document):
    return (document.get("layout", {}).get("workspace") or {}).get("browsing")


def normalize_browsing(candidate, view_ids, field_refs_by_resource):
    if not isinstance(candidate.get("layout"), dict) or not (browsing := browsing_declaration(candidate)):
        return
    resources = {view["id"]: view["resource_ref"] for view in candidate["views"]}
    first = browsing["panes"][0]["view_ref"]
    fields = field_refs_by_resource.get(resources.get(first), {})
    for pane in browsing["panes"]:
        ref = pane["view_ref"]
        pane["view_ref"] = view_ids.get(ref, ref)
    for key in ("entry_location_field_ref", "entry_child_location_field_ref", "name_field_ref", "description_field_ref"):
        if ref := browsing[key]:
            browsing[key] = fields.get(ref, ref)
    browsing["preview_field_refs"] = [fields.get(ref, ref) for ref in browsing["preview_field_refs"]]
    for operation in browsing["operations"]:
        kind, _, ref = operation.get("view_ref", "").partition(":")
        if kind == "view":
            operation["view_ref"] = "view:" + view_ids.get(ref, ref)


def browsing_findings(document):
    browsing = browsing_declaration(document)
    if not browsing:
        return []
    findings = []

    def report(path, detail):
        findings.append({"code": "semantic.workspace_browsing_invalid", "path": "$.layout.workspace.browsing" + path,
                         "detail": detail})

    layout = document["layout"]
    workspace = layout["workspace"]
    peers = workspace.get("compact_peers") or {}
    views = {view["id"]: view for view in document["views"]}
    resources = {resource["id"]: resource for resource in document["resources"]}
    panes = [views.get(pane["view_ref"], {}) for pane in browsing["panes"]]
    peer_regions = {item["region_ref"] for item in peers.get("members") or []}
    regions = {item["id"]: item for item in layout.get("regions") or []}
    if (len(peer_regions) != 2 or {pane.get("region_role") for pane in panes} != peer_regions
            or any(pane.get("role") != "collection" or pane.get("presentation") != "table"
                   or pane.get("compact_presentation")
                   or (pane.get("selection") or {}).get("mode") != "multiple"
                   or (pane.get("selection") or {}).get("indicator") != "checkbox"
                   or (pane.get("selection") or {}).get("row_activation") != "select"
                   or (pane.get("selection") or {}).get("scope") != "view" for pane in panes)):
        report(".panes", "Each compact peer needs one table with view-scoped multiple, checkbox selection and select row activation.")
    selected_resources = {pane.get("resource_ref") for pane in panes}
    if len(selected_resources) != 1 or None in selected_resources:
        report(".panes", "Both panes must browse the same fixture resource.")
    pane_ids = {pane.get("id") for pane in panes}
    other_owners = {view["id"] for view in views.values() if view.get("resource_ref") in selected_resources} - pane_ids
    related = any(related.get(key) in selected_resources for related in document.get("relationships") or []
                  for key in ("from_resource_ref", "to_resource_ref"))
    if other_owners or related:
        report(".panes", "The local fixture resource belongs to the two browser tables. Use separate resources for other views and record relationships.")
    for index, pane in enumerate(panes):
        if any(pane.get(key) for key in ("query_controls", "scope_filters", "filter", "selection_filter", "preview_actions", "section")):
            report(f".panes[{index}]", "Pane filtering and visibility are owned by the declared locations and preview.")
    if any(views.get(command["view_ref"], {}).get("resource_ref") in selected_resources for command in document["commands"]):
        report(".operations", "Fixture browsers demonstrate actions through contextual reviews or a simulated queue.")

    locations = {row["id"]: row for row in browsing["locations"]}
    if len(locations) != len(browsing["locations"]) or _RESERVED_KEYS.intersection(locations):
        report(".locations", "Location IDs must be unique and usable as local fixture keys.")
    for index, row in enumerate(browsing["locations"]):
        visited = {row["id"]}
        parent = row["parent_ref"]
        while parent is not None:
            if parent not in locations or parent in visited:
                report(f".locations[{index}].parent_ref", "Location parents must exist and form an acyclic hierarchy.")
                break
            visited.add(parent)
            parent = locations[parent]["parent_ref"]

    resource = resources.get(next(iter(selected_resources)), {}) if len(selected_resources) == 1 else {}
    fields = {field["id"]: field for field in resource.get("fields", [])}
    location_field, child_field, name_field, description_field = (
        browsing[key] for key in ("entry_location_field_ref", "entry_child_location_field_ref",
                                  "name_field_ref", "description_field_ref")
    )
    for key, ref in (("entry_location_field_ref", location_field), ("entry_child_location_field_ref", child_field),
                     ("name_field_ref", name_field), ("description_field_ref", description_field)):
        if ref is not None and fields.get(ref, {}).get("value_type") not in {"short_text", "choice"}:
            report("." + key, "Use a short text or choice field of the pane resource.")
    if set(browsing["preview_field_refs"]) - fields.keys() or len(set(browsing["preview_field_refs"])) != len(browsing["preview_field_refs"]):
        report(".preview_field_refs", "Preview fields must be unique fields of the pane resource.")
    entries = {row["id"]: row for row in resource.get("records", [])}
    for row in entries.values():
        parent, child = row.get(location_field), row.get(child_field) if child_field else None
        if not isinstance(parent, str) or parent not in locations:
            report(".entry_location_field_ref", f"Fixture entry {row['id']!r} must belong to a declared location.")
        if child is not None and (not isinstance(child, str) or locations.get(child, {}).get("parent_ref") != parent):
            report(".entry_child_location_field_ref", f"Fixture entry {row['id']!r} must open a direct child location.")
    for index, (pane, view) in enumerate(zip(browsing["panes"], panes, strict=True)):
        initial = pane["initial_location_ref"]
        if initial not in locations:
            report(f".panes[{index}].initial_location_ref", "The initial location must exist.")
        selected = view.get("initial_selection_id")
        if selected and entries.get(selected, {}).get(location_field) != initial:
            report(f".panes[{index}]", "The initially marked record must be in the pane's initial location.")

    operations = {item["id"]: item for item in browsing["operations"]}
    if len(operations) != len(browsing["operations"]):
        report(".operations", "Operation IDs must be unique.")
    for index, operation in enumerate(browsing["operations"]):
        kind = operation["operation"]
        at = f".operations[{index}]"
        if operation["target"] not in OPERATION_TARGETS[kind]:
            report(at + ".target", f"{kind} requires one of {sorted(OPERATION_TARGETS[kind])}.")
        if kind in {"enqueue", "toggle_queue"} and not browsing["queue_region_ref"]:
            report(at, "Queue operations require a declared queue region.")
        if kind == "preview" and not browsing["preview_field_refs"]:
            report(at, "Preview needs fields to show in the adjacent pane.")
        if kind == "open_view":
            namespace, _, ref = operation.get("view_ref", "").partition(":")
            view = views.get(ref, {})
            if namespace == "section" and operation["target"] == "workspace":
                allowed = any((item.get("section") or {}).get("id") == ref
                              and item["section"]["kind"] == "settings" for item in views.values())
            elif namespace == "view" and operation["target"] == "active_location":
                allowed = view.get("role") == "editor" and view.get("surface") in {"modal", "side_sheet"} and any(
                    command.get("view_ref") == ref and command.get("kind") == "create" for command in document["commands"]
                )
            else:
                allowed = (namespace == "view" and view.get("role") == "collection"
                           and (view.get("section") or {}).get("kind") == "settings")
            if not allowed:
                report(at + ".view_ref", "Open a declared create editor for the active location, or a settings collection or section for the workspace.")
        elif "view_ref" in operation:
            report(at + ".view_ref", "Only open_view accepts a view reference.")

    for name in ("summary_region_ref", "queue_region_ref"):
        ref = browsing[name]
        if ref is not None and region_band(regions.get(ref, {})) != "bottom":
            report("." + name, "Use a bottom band beneath the paired panes.")
    invoked, bar_ids, shortcuts = set(), set(), set()
    for index, bar in enumerate(browsing["command_bars"]):
        at = f".command_bars[{index}]"
        button_refs = [button["operation_ref"] for button in bar["buttons"]]
        menu_ids = [menu["id"] for menu in bar["menus"]]
        targets = set(button_refs)
        for menu in bar["menus"]:
            targets.update(menu["operation_refs"])
            if len(set(menu["operation_refs"])) != len(menu["operation_refs"]):
                report(at + ".menus", "A menu must invoke each operation at most once.")
        if (bar["id"] in bar_ids or bar["region_ref"] not in regions or bar["region_ref"] in peer_regions
                or not targets or targets - operations.keys()):
            report(at, "A unique command bar in a declared band must bind existing operations.")
        if region_band(regions.get(bar["region_ref"], {})) != bar["band"]:
            report(at + ".band", f"The referenced region must occupy the bar's {bar['band']} band.")
        if len(set(button_refs + menu_ids)) != len(button_refs + menu_ids):
            report(at, "Button operation IDs and menu IDs must be unique within the bar.")
        bar_ids.add(bar["id"])
        invoked.update(targets)
        for button in bar["buttons"]:
            if key := button["shortcut"]:
                displays = {"wide", "compact"} if bar["visibility"] == "all" else {bar["visibility"]}
                bindings = {(display, key) for display in displays}
                if bindings & shortcuts:
                    report(at + ".buttons", f"Shortcut {key} has overlapping invocations.")
                shortcuts.update(bindings)
    if operations.keys() - invoked:
        report(".operations", "Every operation needs at least one reachable invocation in a command bar.")
    return findings


def shortcut_findings(document, brief):
    browsing = browsing_declaration(document)
    if not browsing or not brief:
        return []
    shortcuts = {}
    for bar in browsing["command_bars"]:
        for button in bar["buttons"]:
            if key := button["shortcut"]:
                shortcuts.setdefault(f"operation:{button['operation_ref']}", set()).add(key)
                shortcuts.setdefault(f"command_bar:{bar['id']}", set()).add(key)
    bindings = {binding["requirement_ref"]: binding["semantic_refs"] for binding in document["requirement_bindings"]}
    findings = []
    for requirement in (brief.get("task_contract") or {}).get("requirements", []):
        refs = bindings.get(requirement["id"], [])
        if not refs or requirement.get("verification_family") not in {"runtime", "layout"}:
            continue
        keys = set(re.findall(r"\bF(?:1[012]|[2-9])\b", requirement.get("statement", "")))
        applicable_refs = [ref for ref in refs if requirement["verification_family"] != "runtime" or ref.startswith("operation:")]
        available = set().union(*(shortcuts.get(ref, set()) for ref in applicable_refs))
        if missing := keys - available:
            findings.append({"code": "semantic.shortcut_invocation_missing", "path": "$.requirement_bindings",
                             "requirement_ref": requirement["id"], "semantic_refs": refs,
                             "detail": f"The bound operation or command bar lacks actual invocations for {sorted(missing)}."})
    return findings


def _expr(operator, *args):
    return {"kind": "expression", "op": operator, "args": list(args)}


def _state(key):
    return "$state." + key


def _pane_keys(ordinal, region, selected):
    prefix = f"workspace_browser_pane_{ordinal}"
    return {"region": region, "selected": selected, "location": prefix + "_location",
            "current": prefix + "_current", "count": prefix + "_count"}


def _locations(browsing, records, text, *, select_all=False):
    values = {}
    for row in browsing["locations"]:
        label, localized = text(row["label"], "location." + row["id"])
        values[row["id"]] = {"id": row["id"], "parent": row["parent_ref"], "label": label,
                             "label_i18n": localized, "entries": []}
    for record in records:
        values[record[browsing["entry_location_field_ref"]]]["entries"].append(copy.deepcopy(record))
    for value in values.values():
        crumbs = []
        location = value
        while location is not None:
            crumbs.append({key: location[key] for key in ("id", "label", "label_i18n")})
            location = values.get(location["parent"])
        value["crumbs"] = list(reversed(crumbs))
        value["path"] = " / ".join(crumb["label"] for crumb in value["crumbs"])
        value["root"] = value["crumbs"][0]["id"]
        value["root_label"] = value["crumbs"][0]["label"]
        value["count"] = len(value["entries"])
        if select_all:
            value["entry_ids"] = [entry["id"] for entry in value["entries"]]
        if (browsing.get("pane_chrome") or {}).get("navigation") == "inline":
            value["source_relative_crumbs"] = value["crumbs"][1:]
    return values


def _group(identifier, area, layout="row", **inputs):
    return {"id": _PREFIX + identifier, "type": "layout.group", "area": area,
            "inputs": {"layout": layout, "gap": "xs", **inputs}}


def _bar(identifier, area, buttons, actions):
    return {"id": _PREFIX + identifier, "type": "input.commandBar", "area": area,
            "inputs": {"variant": "autoOverflow", "size": "small", "appearance": "quiet", "buttons": buttons},
            "actions": actions}


def _action(event, effect, params, guard=None):
    return {"on": event, "type": effect, "params": params, **({"enabledIf": guard} if guard else {})}


def _navigate(pane, target):
    return {pane["location"]: target, pane["selected"]: [],
            pane["current"]: None, pane["count"]: 0, _ACTIVE: pane["region"], _REVEAL: ""}


def _pane_chrome(widget, pane, browsing, locations, text):
    region, location = pane["region"], _state(pane["location"])
    visible = f"$state.{_REVEAL} !== {region!r}"
    chrome = browsing.get("pane_chrome") or {}
    inline = chrome.get("navigation") == "inline"
    if chrome.get("show_titles") is False:
        widget.pop("title", None)
        widget.pop("title_i18n", None)
    widget.update(dataSource={"kind": "static", "value": location + ".entries"}, visibleIf=visible)
    widget["inputs"]["paginate"] = False
    replaced_actions = [item for item in widget.get("actions", []) if item["on"] not in {"select", "activate"}]
    replaced_actions.append(_action("select", "updateState", {
        pane["selected"]: "$event.selectedIds", pane["count"]: _expr("count", "$event.selectedIds"),
        pane["current"]: "$event", _ACTIVE: region,
    }))
    if child := browsing["entry_child_location_field_ref"]:
        replaced_actions.append(_action("activate", "updateState", _navigate(pane, f"$state.{_LOCATIONS}.$event.{child}"),
                                        f"$event.{child} != null"))
    widget["actions"] = replaced_actions

    buttons = [
        {"id": "location", "label": location + ".root_label", "icon": "folder-open-outline",
         "options": [{key: value[key] for key in ("id", "label", "label_i18n")}
                     for value in locations.values() if value["parent"] is None],
         "selectedStateKey": pane["location"] + ".root", "overflow": "never"},
    ]
    actions = [_action(f"select:location:{item['id']}", "updateState", _navigate(pane, f"$state.{_LOCATIONS}.{item['id']}"))
               for item in locations.values() if item["parent"] is None]
    if not inline:
        parent_label, parent_i18n = text({"en": "Up", "ru": "Вверх"}, "parent_location")
        parent = location
        for item in locations.values():
            if item["parent"] is not None:
                parent = _expr("if", _expr("equals", location + ".id", item["id"]),
                               f"$state.{_LOCATIONS}.{item['parent']}", parent)
        up_guard = f"{location}.parent !== null"
        buttons.append({"id": "up", "label": parent_label, "label_i18n": parent_i18n, "icon": "arrow-up-outline",
                        "enabledIf": up_guard, "overflow": "never"})
        actions.append(_action("click:up", "updateState", _navigate(pane, parent), up_guard))
    locations_bar = _bar(region + "-locations", region, buttons, actions)
    locations_bar["visibleIf"] = visible
    path = {"id": _PREFIX + region + "-path", "type": "navigation.breadcrumbs", "area": region,
            "title": "Location", "visibleIf": visible, "dataSource": {
                "kind": "static", "value": location + (".source_relative_crumbs" if inline else ".crumbs")},
            "actions": [_action("click", "updateState", _navigate(pane, f"$state.{_LOCATIONS}.$event.id"))]}
    status = _group(region + "-count", region, "stack", surface="plain", descriptionPlacement="header",
                    description_i18n={"translations": {"en": "Items {total} · Selected {selected}",
                                                        "ru": "Объектов {total} · Выбрано {selected}"},
                                      "dataParams": {"total": {"source": "state", "path": pane["location"] + ".count", "fallback": 0},
                                                     "selected": {"source": "state", "path": pane["count"], "fallback": 0}}})
    status["visibleIf"] = visible
    navigation = [locations_bar, path]
    if inline:
        group = _group(region + "-navigation", region)
        group.update(visibleIf=visible, children=navigation)
        navigation = [group]
    return navigation, status


def _guard(operation, panes):
    target = operation["target"]
    if target in {"workspace", "active_location"}:
        return None
    key, predicate = ("current", "!== null") if target == "current_record" else ("count", "> 0")
    return " || ".join(f"($state.{_ACTIVE} === {pane['region']!r} && {_state(pane[key])} {predicate})" for pane in panes)


def _active_value(panes, key, suffix="", *, peer=False):
    left, right = panes
    values = (right, left) if peer else (left, right)
    return _expr("if", _expr("equals", _state(_ACTIVE), left["region"]),
                 _state(values[0][key]) + suffix, _state(values[1][key]) + suffix)


def _view_modal(app, views, reference):
    namespace, _, identifier = reference.partition(":")
    modals = app["modals"]
    if namespace == "section":
        return {"id": "settings-" + identifier}
    view = views[identifier]
    if view["role"] == "editor":
        modal_id = "editor-" + identifier
        form = next(widget for widget in modals[modal_id]["schema"]["widgets"] if widget["id"] == identifier)
        return {"id": modal_id, "selection_key": form["inputs"]["selectedStateKey"]}
    settings = modals["settings-" + view["section"]["id"]]
    widgets = [widget for widget in settings["schema"]["widgets"] if widget["id"] in {identifier, "queries-" + identifier}]
    collection = next((widget for widget in widgets if widget["id"] == identifier), None)
    if collection is None:
        raise BuilderWorkflowError(f"Workspace operation has no compiled settings view {identifier!r}")
    modal_id = _PREFIX + "view-" + identifier
    modals[modal_id] = {"title": collection["title"], "title_i18n": collection["title_i18n"], "size": "md",
                        "schema": {"id": modal_id, "layout": copy.deepcopy(settings["schema"]["layout"]),
                                   "widgets": copy.deepcopy(widgets)}}
    return {"id": modal_id}


def _retain_unbound_settings(widgets, bound_sections):
    settings = next((widget for widget in widgets if widget["id"] == "prototype-settings"), None)
    if settings is None:
        return
    settings["inputs"]["buttons"] = [button for button in settings["inputs"]["buttons"] if button["id"] not in bound_sections]
    settings["actions"] = [action for action in settings["actions"] if action["params"]["modalId"] not in {
        "settings-" + identifier for identifier in bound_sections}]
    if not settings["inputs"]["buttons"]:
        widgets.remove(settings)


def _review_modal(identifier, label, label_i18n, operation, text):
    target = operation["target"]
    visible = {
        "workspace": (), "current_record": ("record", "source"), "active_location": ("source",),
        "marked_records": ("source", "count"), "marked_records_to_peer": ("source", "destination", "count"),
    }[target]
    labels = {"record": "Current record", "source": "Location", "destination": "Destination", "count": "Selected"}
    title = {"id": identifier + "-context", "type": "item.details", "area": "main",
             "inputs": {"fields": [{"id": key, "label": labels[key]} for key in visible]},
             "dataSource": {"kind": "static", "value": {key: _state(_REVIEW + key) for key in visible}}}
    note = operation["description"] or {"en": "Prototype review", "ru": "Просмотр прототипа"}
    description, localized = text(note, "review." + operation["id"])
    content = _group(identifier + "-description", "main", "stack", description=description, description_i18n=localized)
    close, close_i18n = text({"en": "Close", "ru": "Закрыть"}, "close")
    buttons = [{"id": "close", "label": close, "label_i18n": close_i18n}]
    actions = [_action("click:close", "closeModal", {})]
    if operation["operation"] == "enqueue":
        add, add_i18n = text({"en": "Queue demonstration", "ru": "В демонстрационную очередь"}, "enqueue")
        buttons.insert(0, {"id": "queue", "label": add, "label_i18n": add_i18n})
        actions.insert(0, _action("click:queue", "closeModal", {"role": "select", "data": {
            "jobs": [{"job": label, "destination": _state(_REVIEW + "destination"), "status": "Queued · Prototype"}], "open": True,
        }}))
    layout = {"version": 2, "pattern": "document", "density": "compact", "contentWidth": "reading", "scroll": "page",
              "regions": [{"id": "main", "role": "main", "priority": 100, "scroll": "none",
                           "presentation": {"wide": "pane", "compact": "stack"}}]}
    return {"title": label, "title_i18n": label_i18n, "size": "md", "schema": {"id": identifier, "layout": layout,
        "widgets": [content, *([title] if visible else []), _bar(identifier + "-buttons", "main", buttons, actions)]}}


def _invocation(event, operation, panes, name_field, modal, guard):
    kind, target = operation["operation"], operation["target"]
    if kind == "preview":
        left, right = panes
        partner = _expr("if", _expr("equals", _state(_ACTIVE), left["region"]), right["region"], left["region"])
        return _action(event, "updateState", {_REVEAL: _expr("if", _expr("equals", _state(_REVEAL), ""), partner, "")}, guard)
    if kind in {"select_all", "clear_selection"}:
        params = {}
        for pane in panes:
            active = _expr("equals", _state(_ACTIVE), pane["region"])
            location = _state(pane["location"])
            selected = location + ".entry_ids" if kind == "select_all" else []
            count = location + ".count" if kind == "select_all" else 0
            params[pane["selected"]] = _expr("if", active, selected, _state(pane["selected"]))
            params[pane["count"]] = _expr("if", active, count, _state(pane["count"]))
        return _action(event, "updateState", params, guard)
    if kind == "toggle_queue":
        return _action(event, "mutateState", {"operations": [{"op": "toggle", "path": _QUEUE_OPEN}]})
    if kind == "open_view":
        params = {"modalId": modal["id"]}
        if selection_key := modal.get("selection_key"):
            params["statePatch"] = {selection_key: "", _REVIEW + "source": _active_value(panes, "location", ".path")}
        return _action(event, "navigateModal", params, guard)
    fields = {}
    if target != "workspace":
        fields["source"] = _active_value(panes, "location", ".path")
    if target == "current_record":
        fields["record"] = _active_value(panes, "current", "." + name_field)
    if target in {"marked_records", "marked_records_to_peer"}:
        fields["count"] = _active_value(panes, "count")
    if target == "marked_records_to_peer":
        fields["destination"] = _active_value(panes, "location", ".path", peer=True)
    params = {"modalId": modal["id"], "statePatch": {_REVIEW + key: value for key, value in fields.items()}}
    if kind == "enqueue":
        params["resultBindings"] = {_JOBS: "jobs", _QUEUE_OPEN: "open"}
    return _action(event, "navigateModal", params, guard)


def _description_params(translations, **params):
    return {"translations": translations, "dataParams": {key: {"source": "state", "path": value,
                                                                "fallback": "—"} for key, value in params.items()}}


def compile_browsing(document, webui, source_map, dictionaries, *, localize):
    browsing = browsing_declaration(document)
    if not browsing:
        return {}
    app = webui["ui"]["application"]
    page = app["desktop"]["pageSchema"]
    widgets = page["widgets"]
    views = {item["id"]: item for item in document["views"]}
    tables = [next(widget for widget in widgets if widget["id"] == pane["view_ref"]) for pane in browsing["panes"]]
    pane_areas = {table["area"] for table in tables}
    # Layout regions are ordered by the renderer. Both peers can own the
    # divider so the behavior survives changes in order or primary role.
    for region in page["layout"]["regions"]:
        if region["id"] in pane_areas:
            size = region.setdefault("size", {})
            size.setdefault("grow", 1)
            size.setdefault("maxPx", 2400)
            size.update(resizable=True, remember=True)
    resource = next(item for item in document["resources"] if item["id"] == views[tables[0]["id"]]["resource_ref"])
    fields = {field["id"]: field for field in resource["fields"]}
    name_field = browsing["name_field_ref"]
    operations = {item["id"]: item for item in browsing["operations"]}
    effects = {operation["operation"] for operation in operations.values()}
    prefix = "ui.application.desktop.pageSchema.widgets.@"

    def text(localized, key):
        return localize({"key": f"workspace.browsing.{document['document_id']}.{key}", **localized}, dictionaries)

    locations = _locations(browsing, resource["records"], text, select_all="select_all" in effects)
    source_map[f"resource:{resource['id']}"] = ["ui.application.desktop.pageSchema.initialState." + _LOCATIONS]
    panes = [_pane_keys(index, table["area"], table["inputs"]["selectedStateKey"]) for index, table in enumerate(tables)]
    state = page["initialState"]
    state.update({_LOCATIONS: locations, _ACTIVE: document["layout"]["workspace"]["compact_peers"]["default_region_ref"],
                  _REVEAL: ""})
    for index, (pane, table, owner) in enumerate(zip(panes, tables, browsing["panes"], strict=True)):
        first = locations[owner["initial_location_ref"]]
        selected = state[pane["selected"]]
        state.update({pane["location"]: first, pane["count"]: len(selected),
                      pane["current"]: next((row for row in first["entries"] if row["id"] in selected), None)})
        navigation, count = _pane_chrome(table, pane, browsing, locations, text)
        position = widgets.index(table)
        widgets[position:position + 1] = [*navigation, table, count]
        source_map.setdefault(f"view:{table['id']}", []).extend(prefix + item["id"] for item in (*navigation, count))
        if "preview" in effects:
            close, close_i18n = text({"en": "Close preview", "ru": "Закрыть предпросмотр"}, "close_preview")
            preview = {"id": _PREFIX + pane["region"] + "-preview", "type": "item.details", "area": pane["region"],
                       "dataSource": {"kind": "static", "value": _state(panes[1 - index]["current"])},
                       "inputs": {"presentation": "reading", "fields": []}}
            for ref in dict.fromkeys((name_field, *browsing["preview_field_refs"])):
                label, i18n = text(fields[ref]["label"], "preview." + ref)
                preview["inputs"]["fields"].append({"id": ref, "label": label, "label_i18n": i18n,
                                                      **({"kind": "markdown"} if fields[ref].get("display_format") == "markdown" else {})})
            header = _bar(pane["region"] + "-preview-header", pane["region"],
                          [{"id": "close", "label": close, "label_i18n": close_i18n, "icon": "close-outline"}],
                          [_action("click:close", "updateState", {_REVEAL: ""})])
            panel = _group(pane["region"] + "-preview-panel", pane["region"], "stack")
            panel.update(visibleIf=f"$state.{_REVEAL} === {pane['region']!r}", children=[header, preview])
            widgets.append(panel)
            source_map[f"view:{table['id']}"].append(prefix + panel["id"])

    if region := browsing["summary_region_ref"]:
        for index, pane in enumerate(panes):
            summary_labels = {"en": "{name}", "ru": "{name}"}
            summary_fields = {"name": pane["current"] + "." + name_field}
            if detail := browsing["description_field_ref"]:
                summary_labels = {"en": "{name} · {detail}", "ru": "{name} · {detail}"}
                summary_fields["detail"] = pane["current"] + "." + detail
            current = _group(pane["region"] + "-current", region, "stack", descriptionPlacement="header",
                             description_i18n=_description_params(summary_labels, **summary_fields))
            destination = _group(pane["region"] + "-destination", region, "stack", descriptionPlacement="header",
                                 description_i18n=_description_params({"en": "Destination · {path}", "ru": "Назначение · {path}"},
                                                                       path=panes[1 - index]["location"] + ".path"))
            summary = _group(pane["region"] + "-summary", region, justify="space-between")
            summary.update(visibleIf=f"$state.{_ACTIVE} === {pane['region']!r}", children=[current, destination])
            widgets.append(summary)

    if effects.intersection({"enqueue", "toggle_queue"}) and (region := browsing["queue_region_ref"]):
        state.update({_JOBS: [], _QUEUE_OPEN: False})
        queue = {"id": _PREFIX + "queue", "type": "ui.table", "area": region, "visibleIf": _state(_QUEUE_OPEN),
                 "dataSource": {"kind": "static", "value": _state(_JOBS)}, "inputs": {
                     "rowDensity": "compact", "paginate": False, "emptyText": "No active transfers",
                     "columns": [{"key": key, "label": label} for key, label in (("job", "Operation"), ("destination", "Destination"), ("status", "Status"))],
                 }}
    else:
        queue = None

    labels = {identity: text(operation["label"], "operation." + identity) for identity, operation in operations.items()}
    modals = {}
    settings_operations = {}
    for identity, operation in operations.items():
        if operation["operation"] in {"review", "enqueue"}:
            identifier = _PREFIX + "review-" + identity
            app.setdefault("modals", {})[identifier] = _review_modal(identifier, *labels[identity], operation, text)
            modals[identity] = {"id": identifier}
        elif operation["operation"] == "open_view":
            reference = operation["view_ref"]
            modals[identity] = _view_modal(app, views, reference)
            if reference.startswith("section:"):
                settings_operations[identity] = reference.removeprefix("section:")
    section_views = {section: set() for section in settings_operations.values()}
    for bar in browsing["command_bars"]:
        buttons, actions = [], []
        widget = _bar("controls-" + bar["id"], bar["region_ref"], buttons, actions)

        def append_invocation(controls, identity, event, shortcut=None):
            operation = operations[identity]
            label, localized = labels[identity]
            guard = _guard(operation, panes)
            control = {"id": identity, "label": label, "label_i18n": localized}
            if shortcut:
                control.update(shortcut=shortcut, overflow="never")
            if guard:
                control["enabledIf"] = guard
            controls.append(control)
            actions.append(_invocation(event, operation, panes, name_field, modals.get(identity), guard))
            source_map.setdefault(f"operation:{identity}", []).append(prefix + widget["id"])
            if identity in settings_operations:
                displays = ("wide", "compact") if bar["visibility"] == "all" else (bar["visibility"],)
                section_views[settings_operations[identity]].update(displays)

        for menu in bar["menus"]:
            label, localized = text(menu["label"], "menu." + bar["id"] + "." + menu["id"])
            options = []
            for ref in menu["operation_refs"]:
                append_invocation(options, ref, f"select:{menu['id']}:{ref}")
            buttons.append({"id": menu["id"], "label": label, "label_i18n": localized, "options": options})
        for button in bar["buttons"]:
            ref = button["operation_ref"]
            append_invocation(buttons, ref, f"click:{ref}", button["shortcut"])
        if bar["visibility"] != "all":
            widget["visibleAt"] = bar["visibility"]
        widgets.append(widget)
        source_map[f"command_bar:{bar['id']}"] = [prefix + widget["id"]]
    if bound_sections := {section for section, displays in section_views.items() if displays == {"wide", "compact"}}:
        _retain_unbound_settings(widgets, bound_sections)
    if queue:
        widgets.append(queue)
    return {"active_peer_state_key": _ACTIVE, "reveal_peer_state_key": _REVEAL}
