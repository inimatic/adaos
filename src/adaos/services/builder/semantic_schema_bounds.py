"""Shared strict-provider omission bounds; the full Core schemas stay authoritative."""
from __future__ import annotations

from typing import Any

PROVIDER_OMITTED_ASSERTIONS = frozenset({
    "minItems", "maxItems", "minLength", "maxLength", "minimum", "maximum", "pattern", "uniqueItems",
})


def provider_schema_bounds(schema: Any, pointer: str = "#") -> dict[str, Any]:
    """Retain the exact constraints that strict provider dialects can omit."""
    constraints: dict[str, Any] = {}

    def collect(node: Any, path: str) -> None:
        if not isinstance(node, dict):
            return
        bounds = {key: value for key, value in node.items() if key in PROVIDER_OMITTED_ASSERTIONS}
        if bounds:
            constraints[path] = bounds
        for key, value in node.items():
            if isinstance(value, dict):
                collect(value, f"{path}/{key}")
            elif isinstance(value, list):
                for index, branch in enumerate(value):
                    collect(branch, f"{path}/{key}/{index}")

    collect(schema, pointer)
    return constraints
