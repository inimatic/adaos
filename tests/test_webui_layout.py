from __future__ import annotations

import pytest

from adaos.services.webui_layout import LAYOUT_PATTERNS, layout_v2_findings


def _region(region_id: str, role: str, *, compact: str = "stack") -> dict:
    return {
        "id": region_id,
        "role": role,
        "presentation": {"wide": "pane", "compact": compact},
    }


@pytest.mark.parametrize("pattern", sorted(LAYOUT_PATTERNS))
def test_every_layout_pattern_has_a_conformant_minimal_shape(pattern: str) -> None:
    regions = [_region("main", "main")]
    if pattern == "collection":
        regions = [_region("items", "collection")]
    elif pattern == "collection-detail":
        regions = [
            _region("items", "collection"),
            _region("details", "detail", compact="sheet"),
        ]
    page = {
        "id": "example",
        "layout": {
            "version": 2,
            "pattern": pattern,
            "density": "comfortable",
            "regions": regions,
        },
        "widgets": [],
    }

    assert layout_v2_findings(page, schema_path="$.page") == []


def test_layout_findings_reject_ambiguous_and_unreachable_regions() -> None:
    page = {
        "id": "broken",
        "layout": {
            "version": 2,
            "pattern": "collection-detail",
            "density": "comfortable",
            "regions": [
                _region("items", "collection"),
                _region("items", "main"),
                _region("details", "detail", compact="hidden"),
            ],
        },
        "widgets": [{"id": "missing", "type": "static.text", "area": "other"}],
    }

    codes = {
        item["code"] for item in layout_v2_findings(page, schema_path="$.page")
    }
    assert codes == {
        "ui.layout.region_id_duplicate",
        "ui.layout.required_region_hidden",
        "ui.layout.primary_region_invalid",
        "ui.layout.widget_region_missing",
    }


def _peer_page() -> dict:
    return {
        "id": "workspace",
        "layout": {"version": 2, "pattern": "workbench", "density": "comfortable",
                   "regions": [{**_region("result", "main"), "label": "Result"},
                               {**_region("dialogue", "detail"), "label": "Dialogue"},
                               _region("commands", "commands")],
                   "compactPeers": {"id": "work-area", "regionIds": ["result", "dialogue"], "defaultRegionId": "result"}},
        "widgets": [{"id": area, "type": "static.markdown", "area": area} for area in ("result", "dialogue", "commands")],
    }


def test_compact_peers_keep_all_declared_content_reachable():
    assert not layout_v2_findings(_peer_page(), schema_path="$.page")


@pytest.mark.parametrize("fault,expected", [
    ("missing", "ui.layout.compact_peer_unreachable"),
    ("default", "ui.layout.compact_peer_default_unknown"),
    ("duplicate", "ui.layout.compact_peers_invalid"),
    ("band", "ui.layout.compact_peer_not_body"),
    ("label", "ui.layout.compact_peer_label_missing"),
    ("disclosure", "ui.layout.compact_peer_not_body"),
    ("pattern", "ui.layout.compact_peers_pattern"),
])
def test_compact_peer_declaration_rejects_lossy_or_unreachable_members(fault, expected):
    page = _peer_page()
    layout = page["layout"]
    peers = layout["compactPeers"]
    if fault == "missing": peers["regionIds"][1] = "absent"
    elif fault == "default": peers["defaultRegionId"] = "absent"
    elif fault == "duplicate": peers["regionIds"][1] = "result"
    elif fault == "band": peers["regionIds"][1] = "commands"
    elif fault == "label": layout["regions"][1].pop("label")
    elif fault == "disclosure": layout["regions"][1]["presentation"]["compact"] = "drawer"
    elif fault == "pattern": layout["pattern"] = "dashboard"
    assert expected in {row["code"] for row in layout_v2_findings(page, schema_path="$.page")}


def test_compact_peer_variants_are_checked_independently_of_base_layout():
    page = _peer_page()
    page["layout"]["variants"] = [{"id": "alternate", "when": "$state.mode === 'alternate'",
        "pattern": "workbench", "density": "compact", "regions": [page["layout"]["regions"][0]],
        "compactPeers": page["layout"]["compactPeers"]}]
    assert any(row["code"] == "ui.layout.compact_peer_unreachable" and ".variants[0]" in row["path"]
               for row in layout_v2_findings(page, schema_path="$.page"))
