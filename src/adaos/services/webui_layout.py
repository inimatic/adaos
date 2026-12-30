from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


LAYOUT_VERSION = 2
LAYOUT_PATTERNS = frozenset(
    {
        "document",
        "collection",
        "collection-detail",
        "master-detail",
        "dashboard",
        "board",
        "task-flow",
        "settings",
        "workbench",
    }
)
LAYOUT_REGION_ROLES = frozenset(
    {
        "navigation",
        "toolbar",
        "collection",
        "main",
        "detail",
        "inspector",
        "utility",
        "status",
        "commands",
    }
)
LAYOUT_PRESENTATIONS = frozenset(
    {"pane", "stack", "drawer", "sheet", "route", "overflow", "hidden"}
)


def region_band(region: Mapping[str, Any]) -> str:
    placement = region.get("placement") or {}
    if placement.get("band"):
        return placement["band"]
    return {"toolbar": "top", "status": "bottom", "commands": "bottom"}.get(region.get("role"), "body")


def placement_findings(config: Mapping[str, Any], *, report, path: str = "") -> None:
    """The split renderer supports ordered bands without changing region roles."""
    for index, region in enumerate(config.get("regions") or []):
        if not isinstance(region, Mapping) or "placement" not in region:
            continue
        value = region["placement"]
        at = f"{path}.regions[{index}].placement"
        if (not isinstance(value, Mapping) or set(value) != {"band", "order"}
                or value.get("band") not in {"top", "body", "bottom"}
                or type(value.get("order")) is not int or not 0 <= value["order"] <= 100):
            report("ui.layout.placement_invalid", at, "Placement needs a supported band and an order from 0 to 100")
            continue
        if config.get("pattern") not in {"workbench", "master-detail", "collection-detail"}:
            report("ui.layout.placement_pattern", at, "Independent placement requires a split/workbench renderer")
        if region.get("role") in {"main", "collection"} and value["band"] != "body":
            report("ui.layout.placement_primary", at, "Primary content remains a body pane")
        presentation = region.get("presentation") or {}
        if value["band"] != "body" and isinstance(presentation, Mapping) and presentation.get("compact") not in {"pane", "stack"}:
            report("ui.layout.placement_band_presentation", at, "Bands must remain directly visible on compact viewports")


def scoped_geometry_findings(config: Mapping[str, Any], *, report, path: str = "") -> None:
    """An explicit preference belongs to a bounded, adjustable body pane."""
    for index, region in enumerate(config.get("regions") or []):
        if not isinstance(region, Mapping) or not isinstance(region.get("size"), Mapping):
            continue
        size = region["size"]
        if "preferenceMode" not in size:
            continue
        values = [size.get(key) for key in ("minPx", "preferredPx", "maxPx")]
        placement = region.get("placement") or {}
        presentation = region.get("presentation") or {}
        role = region.get("role")
        if (size.get("preferenceMode") != "scoped" or size.get("resizable") is not True or size.get("remember") is not True
                or not all(type(value) is int for value in values) or not 160 <= values[0] < values[2] <= 2400
                or not values[0] <= values[1] <= min(values[2], 1600)
                or config.get("pattern") not in {"workbench", "master-detail", "collection-detail"}
                or role in {"main", "collection", "toolbar", "status", "commands"}
                or not isinstance(placement, Mapping) or placement.get("band", "body") != "body"
                or not isinstance(presentation, Mapping) or presentation.get("wide") != "pane"):
            report("ui.layout.scoped_geometry_invalid", f"{path}.regions[{index}].size",
                   "Scoped geometry requires an explicitly bounded resizable remembered secondary body pane.")


def compact_peer_findings(config: Mapping[str, Any], widgets: list[Any], *, report, path: str = "") -> None:
    """Check the cross-references of an explicitly opted-in compact group.

    A group can hide only existing body peers and never a toolbar/status/
    command band. Legacy layouts without the declaration retain their behavior.
    """
    if "compactPeers" not in config:
        return
    prefix = path + ".compactPeers"
    peers = config.get("compactPeers")
    if not isinstance(peers, Mapping):
        report("ui.layout.compact_peers_invalid", prefix, "Compact peers must be an object")
        return
    if not isinstance(peers.get("id"), str) or not peers["id"].strip():
        report("ui.layout.compact_peers_invalid", prefix + ".id", "Compact peers need a stable nonempty identity")
    if config.get("pattern") not in {"workbench", "master-detail", "collection-detail"}:
        report("ui.layout.compact_peers_pattern", prefix, "Compact peers require a shared split/workbench layout")
    members = peers.get("regionIds")
    if (not isinstance(members, list) or not 2 <= len(members) <= 8
            or any(not isinstance(member, str) or not member for member in members)
            or len(set(members)) != len(members)):
        report("ui.layout.compact_peers_invalid", prefix + ".regionIds", "Declare 2–8 distinct region identities")
        return
    if peers.get("defaultRegionId") not in members:
        report("ui.layout.compact_peer_default_unknown", prefix + ".defaultRegionId", "Default must be a group member")
    regions = {region.get("id"): region for region in config.get("regions") or []
               if isinstance(region, Mapping) and isinstance(region.get("id"), str)}
    populated = {widget.get("area") for widget in widgets
                 if isinstance(widget, Mapping) and isinstance(widget.get("area"), str)}
    has_primary = False
    for index, member in enumerate(members):
        region = regions.get(member)
        at = f"{prefix}.regionIds[{index}]"
        if region is None or member not in populated:
            report("ui.layout.compact_peer_unreachable", at, f"Compact peer {member!r} must be a populated region of this layout")
            continue
        role = region.get("role")
        has_primary |= role in {"main", "collection"}
        presentation = region.get("presentation") if isinstance(region.get("presentation"), Mapping) else {}
        placement = region.get("placement") if isinstance(region.get("placement"), Mapping) else {}
        if (role not in {"main", "collection", "detail", "inspector", "utility"}
                or placement.get("band", "body") != "body"
                or presentation.get("wide") != "pane" or presentation.get("compact") != "stack"):
            report("ui.layout.compact_peer_not_body", at, "Peer members must be wide panes/compact stacks in the body, not bands or disclosures")
        if not region.get("label") and not region.get("label_i18n"):
            report("ui.layout.compact_peer_label_missing", at, "Compact peer navigation requires a declared label")
    if not has_primary:
        report("ui.layout.compact_peer_primary_missing", prefix, "Compact peers must include the primary content region")


def layout_v2_findings(
    page: Mapping[str, Any], *, schema_path: str
) -> list[dict[str, Any]]:
    layout = page.get("layout") if isinstance(page.get("layout"), Mapping) else {}
    findings: list[dict[str, Any]] = []

    def report(code: str, path: str, message: str) -> None:
        findings.append(
            {
                "code": code,
                "severity": "error",
                "path": f"{schema_path}.layout{path}",
                "message": message,
            }
        )

    if layout.get("version") != LAYOUT_VERSION:
        report(
            "ui.layout.version_unsupported",
            ".version",
            f"Layout version must be {LAYOUT_VERSION!r}",
        )
    pattern = str(layout.get("pattern") or "").strip()
    if pattern not in LAYOUT_PATTERNS:
        report(
            "ui.layout.pattern_unsupported",
            ".pattern",
            f"Unsupported layout pattern {pattern!r}",
        )

    regions = layout.get("regions")
    if not isinstance(regions, Sequence) or isinstance(regions, (str, bytes)):
        report("ui.layout.regions_missing", ".regions", "Layout regions are required")
        return findings

    ids: set[str] = set()
    roles: list[str] = []
    for index, value in enumerate(regions):
        if not isinstance(value, Mapping):
            report(
                "ui.layout.region_invalid",
                f".regions[{index}]",
                "Layout region must be an object",
            )
            continue
        region_id = str(value.get("id") or "").strip()
        role = str(value.get("role") or "").strip()
        if not region_id:
            report(
                "ui.layout.region_id_missing",
                f".regions[{index}].id",
                "Layout region id is required",
            )
        elif region_id in ids:
            report(
                "ui.layout.region_id_duplicate",
                f".regions[{index}].id",
                f"Layout region id {region_id!r} is duplicated",
            )
        else:
            ids.add(region_id)
        if role not in LAYOUT_REGION_ROLES:
            report(
                "ui.layout.region_role_unsupported",
                f".regions[{index}].role",
                f"Unsupported layout region role {role!r}",
            )
        else:
            roles.append(role)
        presentation = value.get("presentation")
        if not isinstance(presentation, Mapping):
            report(
                "ui.layout.region_presentation_missing",
                f".regions[{index}].presentation",
                "Wide and compact region presentation are required",
            )
            continue
        for viewport in ("wide", "compact"):
            mode = str(presentation.get(viewport) or "").strip()
            if mode not in LAYOUT_PRESENTATIONS:
                report(
                    "ui.layout.region_presentation_unsupported",
                    f".regions[{index}].presentation.{viewport}",
                    f"Unsupported {viewport} presentation {mode!r}",
                )
        if presentation.get("compact") == "hidden" and value.get("optional") is not True:
            report(
                "ui.layout.required_region_hidden",
                f".regions[{index}].presentation.compact",
                "Only an optional region may be hidden on compact viewports",
            )
        size = value.get("size")
        if isinstance(size, Mapping):
            minimum = size.get("minPx")
            preferred = size.get("preferredPx")
            maximum = size.get("maxPx")
            ordered = [item for item in (minimum, preferred, maximum) if isinstance(item, (int, float))]
            if ordered != sorted(ordered):
                report(
                    "ui.layout.region_size_order_invalid",
                    f".regions[{index}].size",
                    "Region size must satisfy minPx <= preferredPx <= maxPx",
                )

    if len([role for role in roles if role == "navigation"]) > 1:
        report(
            "ui.layout.navigation_ambiguous",
            ".regions",
            "At most one navigation region is allowed",
        )
    if len([role for role in roles if role in {"main", "collection"}]) != 1:
        report(
            "ui.layout.primary_region_invalid",
            ".regions",
            "Exactly one main or collection region is required",
        )
    if pattern == "collection" and "collection" not in roles:
        report(
            "ui.layout.collection_region_missing",
            ".regions",
            "Collection pattern requires a collection region",
        )
    if pattern == "collection-detail" and not {"collection", "detail"}.issubset(roles):
        report(
            "ui.layout.collection_detail_regions_missing",
            ".regions",
            "Collection-detail pattern requires collection and detail regions",
        )

    reachable_ids = set(ids)
    for variant in layout.get("variants") or []:
        if not isinstance(variant, Mapping):
            continue
        reachable_ids.update(
            str(region.get("id") or "").strip()
            for region in variant.get("regions") or []
            if isinstance(region, Mapping)
        )
    widgets = page.get("widgets") if isinstance(page.get("widgets"), list) else []
    placement_findings(layout, report=report)
    scoped_geometry_findings(layout, report=report)
    compact_peer_findings(layout, widgets, report=report)
    for index, variant in enumerate(layout.get("variants") or []):
        if isinstance(variant, Mapping):
            placement_findings(variant, report=report, path=f".variants[{index}]")
            scoped_geometry_findings(variant, report=report, path=f".variants[{index}]")
            compact_peer_findings(variant, widgets, report=report, path=f".variants[{index}]")
    for index, widget in enumerate(widgets):
        if not isinstance(widget, Mapping):
            continue
        area = str(widget.get("area") or "").strip()
        if area not in reachable_ids:
            findings.append(
                {
                    "code": "ui.layout.widget_region_missing",
                    "severity": "error",
                    "path": f"{schema_path}.widgets[{index}].area",
                    "message": f"Widget targets unknown layout region {area!r}",
                }
            )
    return findings
