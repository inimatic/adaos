"""Compose revision selection and inspection from declared workspace surfaces."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


RESULT_BODY_CAPABILITIES = frozenset({"visual.workspacePreview", "static.markdown", "item.details"})


def result_items(surface: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if surface.get("capability_ref") == "visual.resultViewer":
        return surface["fixture"]["items"]
    return []


def result_child_refs(item: Mapping[str, Any]) -> list[str]:
    return [item[key] for key in ("decision_ref", "result_ref") if item[key] is not None]


def result_selected(cursor: str, item: Mapping[str, Any]) -> str:
    return f"$state.{cursor} === '{item['id']}'" if item["eligible"] else "false"


def result_viewer_findings(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    surfaces = document.get("capability_surfaces") or []
    by_ref = {f"surface:{surface['id']}": surface for surface in surfaces}
    workspace = document["layout"].get("workspace") or {}
    owned = {member["ref"] for group in workspace.get("groups", []) for member in group["members"]}
    findings = []

    def report(code, path, detail, refs):
        findings.append({"code": "semantic.result_" + code, "path": path, "detail": detail, "semantic_refs": refs})

    for index, surface in enumerate(surfaces):
        viewer_ref = f"surface:{surface['id']}"
        for ordinal, item in enumerate(result_items(surface)):
            path = f"$.capability_surfaces[{index}].fixture.items[{ordinal}]"
            if not item["revision"].strip():
                report("revision_required", path + ".revision", "A result requires a visible revision label", [viewer_ref])
            if item["result_ref"] is None and (item["eligible"] or item["decision_ref"] is not None):
                report("body_required", path + ".result_ref", "A selectable revision or next decision requires a declared result", [viewer_ref])
            for key, allowed in (("result_ref", RESULT_BODY_CAPABILITIES), ("decision_ref", {"feedback.nextDecision"})):
                ref = item[key]
                if ref is None:
                    continue
                owner = by_ref.get(ref) or {}
                if owner.get("capability_ref") not in allowed or owner.get("region_role") != surface["region_role"]:
                    report("target_invalid", path + "." + key, "Use a declared compatible surface in the viewer's region", [viewer_ref, ref])
                if ref in owned:
                    report("target_duplicated", path + "." + key, "Each result or decision surface has one presentation owner", [viewer_ref, ref])
                owned.add(ref)
    return findings


def normalize_result_refs(surfaces, surface_ids) -> None:
    for surface in surfaces:
        for item in result_items(surface):
            for key in ("result_ref", "decision_ref"):
                if ref := item[key]:
                    identity = ref.removeprefix("surface:")
                    item[key] = "surface:" + surface_ids.get(identity, identity)


def compile_result_viewers(document, widgets, source_map) -> None:
    """Keep the original renderer and its exact source address for every result."""
    by_id = {widget["id"]: widget for widget in widgets}
    moved = set()
    prefix = "ui.application.desktop.pageSchema.widgets.@"
    for surface in document.get("capability_surfaces") or []:
        items = result_items(surface)
        if not items:
            continue
        identity = surface["id"]
        viewer = by_id[identity]
        cursor = viewer["children"][0]["inputs"]["selectedStateKey"]
        for item in items:
            for ref in result_child_refs(item):
                child_id = ref.removeprefix("surface:")
                child = {**by_id[child_id], "slot": "body", "visibleIf": result_selected(cursor, item)}
                viewer["children"].append(child)
                moved.add(child_id)
                old = prefix + child_id
                new = prefix + identity + ".children.@" + child_id
                for locators in source_map.values():
                    locators[:] = [new + path[len(old):] if path == old or path.startswith(old + ".") else path for path in locators]
    if moved:
        widgets[:] = [widget for widget in widgets if widget["id"] not in moved]
