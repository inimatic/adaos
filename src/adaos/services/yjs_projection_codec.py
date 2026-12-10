"""Side-effect-free scenario projection decoding shared by Core and read workers."""
from __future__ import annotations

import base64
import json
import zlib
from collections.abc import Mapping
from typing import Any

import y_py as Y

PROJECTIONS_KEY = "application_projections"
POINTER_KEY = "active_projection"
PROJECTED_BRANCHES = (
    "ui.application",
    "data.catalog",
    "data.installed",
    "data.desktop",
    "data.webio",
    "data.routing",
    "registry.merged",
)
_MAX_DECODED_BYTES = 16 * 1024 * 1024
_COMPRESSED_PREFIX = "gzip:"


def active_projection(ui: Any) -> tuple[bool, Y.YMap | None]:
    pointer = ui.get(POINTER_KEY)
    if pointer is None:
        return False, None
    scenario = pointer.get("scenario_id") if isinstance(pointer, Mapping) else None
    if not isinstance(scenario, str) or scenario != (ui.get("current_scenario") or ""):
        return True, None
    projections = ui.get(PROJECTIONS_KEY)
    node = projections.get(scenario) if isinstance(projections, Y.YMap) else None
    if not isinstance(node, Y.YMap) or not pointer.get("payload_hash") or node.get("payload_hash") != pointer["payload_hash"]:
        return True, None
    return True, node


def effective_branch(doc: Any, root: str, key: str) -> Any:
    target, name = effective_branch_target(doc, root, key)
    if target is None:
        return None
    value = target.get(name)
    return decode_projection_branch(value) if name != key else value


def effective_branch_target(doc: Any, root: str, key: str) -> tuple[Any, str]:
    path = f"{root}.{key}"
    if path in PROJECTED_BRANCHES:
        selected, node = active_projection(doc.get_map("ui"))
        if selected:
            return node, path
    return doc.get_map(root), key


def _projection_branch_bytes(value: str) -> bytes | None:
    try:
        packed = base64.b64decode(value[len(_COMPRESSED_PREFIX):], validate=True)
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        plain = decoder.decompress(packed, _MAX_DECODED_BYTES + 1)
        if decoder.eof and not decoder.unused_data and len(plain) <= _MAX_DECODED_BYTES:
            return plain
    except (ValueError, zlib.error):
        pass
    return None


def decode_projection_branch(value: Any) -> Any:
    if not isinstance(value, str) or not value.startswith(_COMPRESSED_PREFIX):
        return value
    plain = _projection_branch_bytes(value)
    if plain is not None:
        try:
            return json.loads(plain)
        except ValueError:
            pass
    return None


