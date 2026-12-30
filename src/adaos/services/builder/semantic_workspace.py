"""Bounded semantic workbench composition over the ordinary WebUI ABI.

Only local presentation is constructed here. Existing view and capability
surface owners, data sources, commands and their source refs are preserved.
"""
from __future__ import annotations

import copy
import hashlib
from collections.abc import Mapping
from typing import Any

from .workflow import BuilderWorkflowError


WORKSPACE_DEFINITIONS = (
    "workspaceId", "workspaceText", "workspaceComposition", "workspaceModeSwitcher",
    "workspaceMode", "workspaceGroup", "workspaceMember", "workspaceCompactPeers",
    "workspacePeerMember",
)
BROWSING_DEFINITIONS = (
    "workspaceBrowsing", "workspaceBrowsingPane", "workspaceLocation", "workspaceOperation",
    "workspaceOperationDescription", "workspaceCommandBar", "workspaceCommandButton", "workspaceCommandMenu",
)
STRUCTURAL_GROUP_LAYOUTS = ("stack", "row", "grid")
STRUCTURAL_GROUP_PROFILE = "1.10.0"
NESTED_WORKSPACE_PROFILE = "1.11.0"
MAX_WORKSPACE_GROUP_DEPTH = 6
_FLAT_MEMBER_PATTERN = r"^(view|surface):[A-Za-z][A-Za-z0-9_.-]*$"


def has_untitled_workspace_groups(workspace: Any) -> bool:
    groups = workspace.get("groups") if isinstance(workspace, Mapping) else None
    return isinstance(groups, list) and any(
        isinstance(group, Mapping) and "title" in group and group["title"] is None for group in groups
    )


def has_nested_workspace_groups(workspace: Any) -> bool:
    groups = workspace.get("groups") if isinstance(workspace, Mapping) else None
    return isinstance(groups, list) and any(
        str(member.get("ref") or "").startswith("group:")
        for group in groups if isinstance(group, Mapping) and isinstance(group.get("members"), list)
        for member in group["members"] if isinstance(member, Mapping)
    )


def workspace_member_definition(definitions: Mapping[str, Any], *, nested: bool) -> dict[str, Any]:
    member = copy.deepcopy(definitions["workspaceMember"])
    if not nested:
        member["properties"]["ref"]["pattern"] = _FLAT_MEMBER_PATTERN
    return member


def workspace_group_definition(definitions: Mapping[str, Any], *, untitled: bool) -> dict[str, Any]:
    """Project the exact labeled grammar for retained declarations and wires."""
    group = copy.deepcopy(definitions["workspaceGroup"])
    if not untitled:
        group.pop("allOf", None)
        group["properties"]["title"] = {"$ref": "#/$defs/workspaceText"}
    return group


def retained_workspace_definitions(definitions: Mapping[str, Any], *, untitled: bool, nested: bool = False) -> dict[str, Any]:
    shapes = {key: copy.deepcopy(definitions[key]) for key in WORKSPACE_DEFINITIONS}
    shapes["workspaceComposition"]["properties"].pop("browsing", None)
    shapes["workspaceGroup"] = workspace_group_definition(definitions, untitled=untitled)
    shapes["workspaceMember"] = workspace_member_definition(definitions, nested=nested)
    return shapes


def workspace_provider_profile(contract: dict[str, Any], brief: Mapping[str, Any] | None, locales: list[str],
                               *, candidate_workspace: bool = False, candidate_untitled_groups: bool = False,
                               candidate_nested_groups: bool = False, strict: bool = True) -> None:
    """Expose this additive grammar only for an accepted workspace design.

    Existing provider requests retain their exact smaller layout vocabulary.
    The raw/canonical schemas still admit the model-free reference witnesses.
    """
    layout = ((brief or {}).get("interface_context") or {}).get("layout") or {}
    if not candidate_workspace and not isinstance(layout.get("workspace"), Mapping):
        contract["$defs"]["layout"]["properties"].pop("workspace", None)
        for name in (*WORKSPACE_DEFINITIONS, *BROWSING_DEFINITIONS):
            contract["$defs"].pop(name, None)
        for name in ("semanticRef", "coverageTarget"):
            schema = contract["$defs"][name]
            if name == "coverageTarget":
                schema = schema["anyOf"][0]
            kinds = schema["properties"]["kind"]["enum"]
            schema["properties"]["kind"]["enum"] = [kind for kind in kinds if kind not in {"group", "mode", "operation", "command_bar"}]
        return
    contract["$defs"]["layout"]["required"].append("workspace")
    # An accepted explicit design is not interchangeable with a shorthand
    # legacy layout. Keep the provider's objects closed and fully specified.
    contract["properties"]["layout"] = {"$ref": "#/$defs/layout"}
    # Layout labels belong to the reviewed design. The general output locale
    # policy may admit more languages for new surface text, but cannot force a
    # model to translate or discard exact accepted labels to satisfy its wire
    # grammar. Specialize their closed shapes from those reviewed slots.
    composition = layout.get("workspace") or {}
    nested = candidate_nested_groups or has_nested_workspace_groups(composition)
    contract["$defs"]["workspaceMember"] = workspace_member_definition(contract["$defs"], nested=nested)
    if strict:
        workspace_schema = contract["$defs"]["workspaceComposition"]
        if composition.get("browsing"):
            workspace_schema["required"].append("browsing")
        else:
            workspace_schema["properties"].pop("browsing", None)
        definitions = contract["$defs"]
        browser = definitions["workspaceBrowsing"]
        with_chrome = copy.deepcopy(browser)
        with_chrome["required"].append("pane_chrome")
        browser["properties"].pop("pane_chrome")
        definitions["workspaceBrowsing"] = {"anyOf": [browser, with_chrome]}
        operation = definitions["workspaceOperation"]
        opener = copy.deepcopy(operation)
        opener["required"].append("view_ref")
        opener["properties"]["operation"]["enum"] = ["open_view"]
        operation["properties"].pop("view_ref")
        operation["properties"]["operation"]["enum"].remove("open_view")
        definitions["workspaceOperation"] = {"anyOf": [operation, opener]}
    # Local schema can use if/then. Strict providers keep the historic
    # labeled syntax unless this exact admitted/local source uses absence.
    group = workspace_group_definition(contract["$defs"], untitled=False)
    group["description"] = (
        "Group whole views and surfaces within one region. Every group needs a body member. "
        "Put a single self-contained view in body, including a banner or readiness card. "
        "Header and footer slots frame actual body content."
    )
    if nested:
        group["description"] += (
            " Use group:<id> for another declared group in this region. A child has one parent, "
            f"and a branch has at most {MAX_WORKSPACE_GROUP_DEPTH} groups."
        )
    contract["$defs"]["workspaceGroup"] = group
    if candidate_untitled_groups or has_untitled_workspace_groups(composition):
        structural = copy.deepcopy(group)
        structural["properties"].update(title={"type": "null"},
            layout={"type": "string", "enum": list(STRUCTURAL_GROUP_LAYOUTS)})
        contract["$defs"]["workspaceGroup"] = {"anyOf": [group, structural]}
    labels = [mode["label"] for mode in (composition.get("mode_switcher") or {}).get("modes", [])]
    labels += [group["title"] for group in composition.get("groups", []) if group.get("title") is not None]
    labels += [member["label"] for member in (composition.get("compact_peers") or {}).get("members", [])]
    from .interface_locales import INTERFACE_LOCALES

    signatures = sorted({tuple(code for code in INTERFACE_LOCALES if code in label) for label in labels})
    signatures = signatures or [tuple(locales)]
    for name in ("workspaceText", "workspaceOperationDescription"):
        definition = contract["$defs"][name]
        branches = [
            {"type": "object", "additionalProperties": False, "required": list(signature),
             "properties": {locale: definition["properties"][locale] for locale in signature}}
            for signature in signatures
        ]
        localized = branches[0] if len(branches) == 1 else {"anyOf": branches}
        if description := definition.get("description"):
            localized["description"] = description
        contract["$defs"][name] = localized


def workspace_exploration_provider_contract(*, brief, locales, requirement_mode="explicit", related_record_preconditions=False,
                                            review_details=False, retained_workspace: Mapping[str, Any] | None = None):
    """Offer workspace composition and preserve its kind during an ordinary edit."""
    from .semantic_prototype import semantic_prototype_candidate_contract, semantic_prototype_provider_contract

    options = dict(version="v2", brief=brief, locales=locales, requirement_mode=requirement_mode,
                   related_record_preconditions=related_record_preconditions, review_details=review_details)
    ordinary = semantic_prototype_provider_contract(**options)
    layout_options = ordinary["properties"]["layout"].get("anyOf")
    if layout_options is None:
        # A reviewed workspace already has a pinned closed layout shape.
        return ordinary

    nested = retained_workspace is None or has_nested_workspace_groups(retained_workspace)
    contract = semantic_prototype_provider_contract(
        **options, _workspace_candidate=True, _workspace_candidate_untitled=True, _workspace_candidate_nested=nested,
    )
    definitions = contract["$defs"]
    workspace_layout = definitions["layout"]
    workspace_layout["properties"]["pattern"] = {"type": "string", "enum": ["workbench", "split"]}
    definitions["layout"] = ordinary["$defs"]["layout"]
    definitions["exploredWorkspaceLayout"] = workspace_layout
    explored_layout = {"$ref": "#/$defs/exploredWorkspaceLayout"}
    contract["properties"]["layout"] = explored_layout if retained_workspace else {
        "anyOf": [*layout_options, explored_layout],
    }
    canonical = semantic_prototype_candidate_contract(version="v2")["$defs"]
    definitions["workspaceId"].update(canonical["workspaceId"])
    member_ref = definitions["workspaceMember"]["properties"]["ref"]
    member_ref.update(workspace_member_definition(canonical, nested=nested)["properties"]["ref"])
    member_ref["description"] = (
        "Use the owning namespace and ID, for example view:review or surface:criteria. "
        "Reference an inline member declared in this group's exact region."
        + (" A child group is addressed as group:<id>." if nested else "")
    )

    groups = []
    for group in definitions["workspaceGroup"]["anyOf"]:
        properties = group["properties"]
        layouts = properties["layout"]["enum"]
        simple = [layout for layout in layouts if layout not in {"grid", "disclosure"}]
        for choices in (simple, ["grid"] if "grid" in layouts else [], ["disclosure"] if "disclosure" in layouts else []):
            if not choices:
                continue
            variant = copy.deepcopy(group)
            variant["properties"].update(
                layout={"type": "string", "enum": choices},
                columns={**properties["columns"], "type": "integer"} if choices == ["grid"] else {"type": "null"},
                expanded={"type": "boolean"} if choices == ["disclosure"] else {"type": "null"},
            )
            groups.append(variant)
    definitions["workspaceGroup"] = {"anyOf": groups}

    composition = definitions["workspaceComposition"]
    # Each branch keeps the same closed object. The smaller ordinary layout
    # carries no workspace key when the design needs no extra composition.
    members = (
        ("groups", {**composition["properties"]["groups"], "minItems": 1}),
        ("mode_switcher", {"$ref": "#/$defs/workspaceModeSwitcher"}),
        ("compact_peers", {"$ref": "#/$defs/workspaceCompactPeers"}),
    )
    variants = []
    retains_browser = bool((retained_workspace or {}).get("browsing"))
    if not retains_browser:
        for member, schema in members:
            alternative = copy.deepcopy(composition)
            alternative["properties"][member] = schema
            variants.append(alternative)
    if not retained_workspace or retains_browser:
        browsing = copy.deepcopy(composition)
        browsing["required"].append("browsing")
        browsing["properties"].update(browsing={"$ref": "#/$defs/workspaceBrowsing"},
                                      compact_peers={"$ref": "#/$defs/workspaceCompactPeers"})
        variants.append(browsing)
    definitions["workspaceComposition"] = variants[0] if retains_browser else {"anyOf": variants}
    return contract


class WorkspaceGroupTopologyError(BuilderWorkflowError):
    def __init__(self, code: str, ref: str, message: str):
        super().__init__(message)
        self.code = code
        self.ref = ref


def _workspace_group_order(groups: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Return children before parents while keeping the order of flat groups."""
    by_ref = {f"group:{group['id']}": group for group in groups}
    visiting: set[str] = set()
    depths: dict[str, int] = {}
    ordered: list[Mapping[str, Any]] = []

    def visit(ref: str) -> int:
        if ref in visiting:
            raise WorkspaceGroupTopologyError("group_cycle", ref, "Workspace groups cannot contain a cycle")
        if ref in depths:
            return depths[ref]
        visiting.add(ref)
        group = by_ref[ref]
        depth = 1 + max((visit(member["ref"]) for member in group["members"] if member["ref"] in by_ref), default=0)
        visiting.remove(ref)
        if depth > MAX_WORKSPACE_GROUP_DEPTH:
            raise WorkspaceGroupTopologyError(
                "group_depth", ref, f"A workspace branch can contain at most {MAX_WORKSPACE_GROUP_DEPTH} groups"
            )
        depths[ref] = depth
        ordered.append(group)
        return depth

    for ref in by_ref:
        visit(ref)
    return ordered


def workspace_layout_findings(layout: Mapping[str, Any], owners: Mapping[str, Mapping[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Validate exact region/membership references, including each mode.

    The accepted Brief design can be checked before source owners exist;
    canonical admission must additionally supply their exact identities.
    """
    workspace = layout.get("workspace")
    if not isinstance(workspace, Mapping):
        return []
    findings: list[dict[str, Any]] = []

    def report(code: str, path: str, detail: str, refs: list[str] | None = None) -> None:
        findings.append({"code": "semantic.workspace_" + code, "path": "$.layout.workspace" + path,
                         "detail": detail, "semantic_refs": refs or []})

    regions = {region["id"]: region for region in layout.get("regions") or []}
    if not regions or layout.get("pattern") not in {"workbench", "split"}:
        report("layout_required", "", "Workspace composition needs explicit workbench/split regions")
        return findings
    switcher, groups, peers = workspace["mode_switcher"], workspace["groups"], workspace["compact_peers"]
    if not switcher and not groups and not peers:
        report("empty", "", "An empty composition adds no admitted presentation")
    mode_regions: list[tuple[str, set[str]]] = [("base", set(regions))]
    if switcher:
        nav_ref = switcher["region_ref"]
        if regions.get(nav_ref, {}).get("role") != "toolbar":
            report("navigation_region_invalid", ".mode_switcher.region_ref", "Mode controls need an existing toolbar region")
        mode_ids = [mode["id"] for mode in switcher["modes"]]
        if len(set(mode_ids)) != len(mode_ids) or switcher["initial_mode"] not in mode_ids:
            report("mode_identity_invalid", ".mode_switcher", "Mode IDs must be unique, with an existing initial mode")
        mode_regions = []
        covered: set[str] = set()
        for index, mode in enumerate(switcher["modes"]):
            active = set(mode["region_refs"])
            at = f".mode_switcher.modes[{index}]"
            covered.update(active)
            mode_regions.append((mode["id"], active))
            if active - regions.keys() or nav_ref not in active:
                report("mode_region_unreachable", at + ".region_refs", "Every mode must reference declared regions and retain the mode toolbar", [f"mode:{mode['id']}"])
            primary = {ref for ref in active if regions.get(ref, {}).get("role") in {"main", "collection"}}
            if len(primary) != 1 or (owners is not None and not any(owner.get("region_role") in primary for owner in owners.values())):
                report("mode_primary_missing", at + ".region_refs", "Every mode needs one populated primary region", [f"mode:{mode['id']}"])
        if set(regions) - covered:
            report("region_never_reachable", ".mode_switcher.modes", f"Regions never reachable: {sorted(set(regions) - covered)}")
    group_ids: set[str] = set()
    group_regions = {f"group:{group['id']}": group["region_ref"] for group in groups}
    grouped: set[str] = set()
    for index, group in enumerate(groups):
        at = f".groups[{index}]"
        ref = f"group:{group['id']}"
        if group["id"] in group_ids or group["region_ref"] not in regions:
            report("group_identity_invalid", at, "Groups require a unique ID and declared region", [ref])
        group_ids.add(group["id"])
        title = group.get("title")
        if title is None and group["layout"] not in STRUCTURAL_GROUP_LAYOUTS:
            report("group_title_required", at + ".title", "A section or disclosure needs a visible localized heading", [ref])
        elif isinstance(title, Mapping) and (not title or any(
                not isinstance(text, str) or not text.strip() for text in title.values())):
            report("group_title_blank", at + ".title", "Use a meaningful localized title or explicit null for a structural group", [ref])
        if (group["layout"] == "grid") != (group["columns"] is not None):
            report("group_columns_invalid", at + ".columns", "Only grid groups declare a column count", [ref])
        if (group["layout"] == "disclosure") != (group["expanded"] is not None):
            report("group_expansion_invalid", at + ".expanded", "Only disclosure groups declare initial expansion", [ref])
        if not any(member["slot"] == "body" for member in group["members"]):
            report("group_body_missing", at + ".members", "A group needs at least one body member", [ref])
        for member_index, member in enumerate(group["members"]):
            member_ref = member["ref"]
            member_path = at + f".members[{member_index}].ref"
            if member_ref in grouped:
                report("member_duplicate", member_path, "A realization belongs to at most one group", [ref, member_ref])
            grouped.add(member_ref)
            if member_ref.startswith("group:"):
                if group_regions.get(member_ref) != group["region_ref"]:
                    report("member_unresolved", member_path, "Child group must be declared in the same region", [ref, member_ref])
            elif owners is not None:
                owner = owners.get(member_ref)
                if owner is None or owner.get("region_role") != group["region_ref"]:
                    report("member_unresolved", member_path, "Group member must resolve to a surface/view in the same region", [ref, member_ref])
                elif member_ref.startswith("view:") and (owner.get("surface") not in {None, "inline"} or owner.get("section")):
                    report("member_composition_conflict", member_path, "Modal/section view ownership cannot be moved into a workspace group", [ref, member_ref])
    if has_nested_workspace_groups(workspace):
        try:
            _workspace_group_order(groups)
        except WorkspaceGroupTopologyError as exc:
            report(exc.code, ".groups", str(exc), [exc.ref])
    if peers:
        members = [member["region_ref"] for member in peers["members"]]
        default = peers["default_region_ref"]
        if len(set(members)) != len(members) or default not in members:
            report("peer_identity_invalid", ".compact_peers", "Peer identities must be unique with a valid default")
        for index, member in enumerate(members):
            region = regions.get(member, {})
            if (region.get("role") not in {"main", "collection", "detail", "inspector", "utility"}
                    or (region.get("placement") or {}).get("band", "body") != "body"
                    or region.get("wide") != "pane" or region.get("compact") != "stack"):
                report("peer_region_invalid", f".compact_peers.members[{index}]", "Peer members must be body panes/compact stacks, not bands or disclosures")
            if owners is not None and not any(owner.get("region_role") == member for owner in owners.values()):
                report("peer_region_empty", f".compact_peers.members[{index}]", "Each peer must own content")
        for mode_id, active in mode_regions:
            available = active.intersection(members)
            if (len(available) < 2 or default not in available
                    or not any(regions.get(ref, {}).get("role") in {"main", "collection"} for ref in available)):
                report("peer_mode_unreachable", ".compact_peers", f"Mode {mode_id!r} needs two reachable peers including the default and primary region")
    return findings


def workspace_refs(layout: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    workspace = layout.get("workspace") or {}
    browsing = workspace.get("browsing") or {}
    return {
        "group": {group["id"]: group["id"] for group in workspace.get("groups") or []},
        "mode": {mode["id"]: mode["id"] for mode in (workspace.get("mode_switcher") or {}).get("modes") or []},
        "operation": {item["id"]: item["id"] for item in browsing.get("operations") or []},
        "command_bar": {item["id"]: item["id"] for item in browsing.get("command_bars") or []},
    }


def workspace_semantic_refs(layout: Mapping[str, Any]) -> set[str]:
    return {f"{kind}:{identity}" for kind, entries in workspace_refs(layout).items() for identity in entries}


def normalize_workspace_members(layout: Any, view_ids: Mapping[str, str], surface_ids: Mapping[str, str]) -> None:
    if not isinstance(layout, dict):
        return
    for group in (layout.get("workspace") or {}).get("groups") or []:
        for member in group["members"]:
            kind, _, identity = member["ref"].partition(":")
            if kind == "group":
                continue
            identifiers = view_ids if kind == "view" else surface_ids
            member["ref"] = kind + ":" + identifiers.get(identity, identity)


def workspace_member_widget_id(ref: str) -> str:
    kind, _, identity = ref.partition(":")
    return "workspace-group-" + identity if kind == "group" else identity


def compile_workspace_layout(document: Mapping[str, Any], webui: dict[str, Any], source_map: dict[str, list[str]],
                             dictionaries: dict[str, dict[str, str]], *, localize: Any) -> None:
    if not document["layout"].get("workspace"):
        return
    from .workspace_browsing import compile_browsing

    navigation = compile_browsing(document, webui, source_map, dictionaries, localize=localize)
    page = webui["ui"]["application"]["desktop"]["pageSchema"]
    compile_workspace_page(document, page, source_map, dictionaries, localize=localize,
                           prefix="ui.application.desktop.pageSchema", **navigation)


def compile_workspace_page(document: Mapping[str, Any], page: dict[str, Any], source_map: dict[str, list[str]],
                           dictionaries: dict[str, dict[str, str]], *, localize: Any, prefix: str,
                           active_peer_state_key: str | None = None,
                           reveal_peer_state_key: str | None = None) -> None:
    """Lower the same owned composition into a desktop page or schema modal."""
    workspace = document["layout"].get("workspace")
    if not workspace:
        return
    widgets = page["widgets"]

    def text(value, key):
        return localize({"key": f"workspace.{document['document_id']}.{key}", **value}, dictionaries)

    def widget_path(identifier):
        return prefix + ".widgets.@" + identifier

    def all_ids(items):
        return {identifier for item in items for identifier in [item["id"], *all_ids(item.get("children") or [])]}

    for group in _workspace_group_order(workspace["groups"]):
        group_id = "workspace-group-" + group["id"]
        if group_id in all_ids(widgets):
            raise BuilderWorkflowError(f"Workspace group collides with widget {group_id!r}")
        by_id = {item["id"]: item for item in widgets}
        child_ids: list[str] = []
        children: list[dict[str, Any]] = []
        for member in group["members"]:
            identity = workspace_member_widget_id(member["ref"])
            # A view can have an owned toolbar or explicit open command. Keep
            # those realizations with their view, rather than dropping them.
            owned = {identity}
            if member["ref"].startswith("view:"):
                owned.update({"queries-" + identity, "open-" + identity})
            if identity not in by_id:
                raise BuilderWorkflowError(f"Workspace member {member['ref']!r} has no inline realization")
            for widget in widgets:
                if widget["id"] not in owned:
                    continue
                if widget["area"] != group["region_ref"] or widget["id"] in child_ids:
                    raise BuilderWorkflowError(f"Workspace member {member['ref']!r} has incompatible region or ownership")
                child_ids.append(widget["id"])
                children.append({**widget, "slot": member["slot"]})
        index = min(i for i, widget in enumerate(widgets) if widget["id"] in child_ids)
        inputs = {"layout": group["layout"], "gap": group["gap"]}
        if group["columns"] is not None:
            inputs["columns"] = group["columns"]
        if group["expanded"] is not None:
            key = "workspace_group_" + hashlib.sha256(group["id"].encode()).hexdigest()[:16]
            if key in page["initialState"]:
                raise BuilderWorkflowError("Workspace group state key collides with existing local state")
            page["initialState"][key] = group["expanded"]
            inputs.update(expanded=group["expanded"], expandedStateKey=key)
        parent = {"id": group_id, "type": "layout.group", "area": group["region_ref"]}
        if group["title"] is not None:
            title, title_i18n = text(group["title"], "group." + group["id"])
            parent.update(title=title, title_i18n=title_i18n)
        parent.update(inputs=inputs, children=children)
        widgets[:] = [widget for widget in widgets if widget["id"] not in child_ids]
        widgets.insert(index, parent)
        for child_id in child_ids:
            old = widget_path(child_id)
            new = widget_path(group_id) + ".children.@" + child_id
            for references in source_map.values():
                references[:] = [new + ref[len(old):] if ref == old or ref.startswith(old + ".") else ref for ref in references]
        source_map["group:" + group["id"]] = [widget_path(group_id)] + [widget_path(group_id) + ".children.@" + child for child in child_ids]

    layout = page["layout"]
    peers = workspace["compact_peers"]
    if peers:
        labels = {member["region_ref"]: member["label"] for member in peers["members"]}
        for region in layout["regions"]:
            if region["id"] in labels:
                label, localized = text(labels[region["id"]], "peer." + region["id"])
                region.update(label=label, label_i18n=localized)
        layout["compactPeers"] = {"id": peers["id"], "regionIds": list(labels), "defaultRegionId": peers["default_region_ref"]}
        if active_peer_state_key:
            if (page.get("initialState") or {}).get(active_peer_state_key) not in labels:
                raise BuilderWorkflowError("Active peer state must start at a member of its compact peer group")
            layout["compactPeers"]["activeStateKey"] = active_peer_state_key
        if reveal_peer_state_key:
            if (reveal_peer_state_key == active_peer_state_key
                    or (page.get("initialState") or {}).get(reveal_peer_state_key) != ""):
                raise BuilderWorkflowError("Compact peer reveal state must be separate and initially empty")
            layout["compactPeers"]["revealStateKey"] = reveal_peer_state_key
        source_map["peer:" + peers["id"]] = [prefix + ".layout.compactPeers"]

    switcher = workspace["mode_switcher"]
    if not switcher:
        return
    key, identifier = "workspace_mode", "workspace-mode-switcher"
    if key in page["initialState"] or identifier in all_ids(widgets):
        raise BuilderWorkflowError("Workspace mode identity collides with an existing realization")
    page["initialState"][key] = switcher["initial_mode"]
    buttons, actions, variants = [], [], []
    for mode in switcher["modes"]:
        mode_id = mode["id"]
        label, localized = text(mode["label"], "mode." + mode_id)
        buttons.append({"id": mode_id, "label": label, "label_i18n": localized})
        actions.append({"id": "mode-" + mode_id, "on": "click:" + mode_id,
                        "type": "updateState", "params": {key: mode_id}})
        active = set(mode["region_refs"])
        variant = {name: copy.deepcopy(value) for name, value in layout.items() if name not in {"version", "variants", "regions", "compactPeers"}}
        variant.update(id=mode_id, regions=[copy.deepcopy(region) for region in layout["regions"] if region["id"] in active])
        if mode_id == switcher["initial_mode"]:
            variant["default"] = True
        else:
            variant["when"] = f"$state.{key} === '{mode_id}'"
        if peers:
            variant["compactPeers"] = {**layout["compactPeers"], "regionIds": [item for item in layout["compactPeers"]["regionIds"] if item in active]}
        variants.append(variant)
        source_map["mode:" + mode_id] = [prefix + ".layout.variants.@" + mode_id,
            widget_path(identifier) + ".inputs.buttons.@" + mode_id,
            widget_path(identifier) + ".actions.@mode-" + mode_id]
    layout["variants"] = variants
    widgets.insert(0, {"id": identifier, "type": "ui.actions", "area": switcher["region_ref"],
                       "inputs": {"variant": "tabs", "selectedStateKey": key, "buttons": buttons}, "actions": actions})
