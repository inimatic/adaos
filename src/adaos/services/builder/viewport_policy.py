"""Supported CSS viewport sizes for authoring and reviewing AdaOS layouts."""

from __future__ import annotations

from typing import Any


WORKSPACE_VIEWPORTS = (
    # id, representative width, admitted width range, gutter, region gap
    ("compact", 390, (240, 799), 12, 6),
    ("medium", 900, (800, 1079), 12, 8),
    ("wide", 1440, (1080, 10000), 16, 8),
)
REVIEW_HEIGHT = (240, 10000)


def workspace_design_viewports() -> list[dict[str, Any]]:
    return [
        {"id": key, "viewport_width_px": width, "shell_reserved_px": 0, "page_gutter_px": gutter,
         "usable_width_px": width - 2 * gutter, "region_gap_px": gap}
        for key, width, _, gutter, gap in WORKSPACE_VIEWPORTS
    ]


def workspace_review_policy() -> dict[str, Any]:
    return {"schema": "adaos.builder.prototype_viewport_policy.v1",
            "min_height_px": REVIEW_HEIGHT[0], "max_height_px": REVIEW_HEIGHT[1],
            "profiles": [{"id": key, "width_px": width, "min_width_px": limits[0], "max_width_px": limits[1]}
                         for key, width, limits, _, _ in WORKSPACE_VIEWPORTS]}


def review_viewport_profile(width: Any, height: Any) -> str | None:
    if type(width) is not int or type(height) is not int or not REVIEW_HEIGHT[0] <= height <= REVIEW_HEIGHT[1]:
        return None
    return next((key for key, _, limits, _, _ in WORKSPACE_VIEWPORTS if limits[0] <= width <= limits[1]), None)
