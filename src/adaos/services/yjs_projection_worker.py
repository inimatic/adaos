"""Minimal, read-only subprocess: project selected Yjs branches from bytes."""
from __future__ import annotations

import json
import struct
import sys
from collections.abc import Mapping
from typing import Any

from adaos.services.yjs_projection_codec import effective_branch

_BRANCHES = ("webio", "routing")
_MAX_INPUT = 16 * 1024 * 1024
_MAX_OUTPUT = 2 * 1024 * 1024


def _plain_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    to_json = getattr(value, "to_json", None)
    if callable(to_json):
        plain = json.loads(to_json())
        return plain if isinstance(plain, dict) else {}
    return {}


def _encode_updates(updates: tuple[bytes, ...]) -> bytes:
    if sum(4 + len(update) for update in updates) > _MAX_INPUT:
        raise ValueError("branch_projection_input_budget")
    return b"".join(struct.pack(">I", len(update)) + update for update in updates)


def _project_encoded_updates(encoded: bytes) -> dict[str, Any]:
    """Worker process entry: native lifetime begins and ends in this process."""
    import y_py as Y

    if len(encoded) > _MAX_INPUT:
        raise ValueError("branch_projection_input_budget")
    doc = Y.YDoc()
    cursor = 0
    while cursor < len(encoded):
        if cursor + 4 > len(encoded):
            raise ValueError("invalid_projection_update_frame")
        size = struct.unpack_from(">I", encoded, cursor)[0]
        cursor += 4
        if not size or cursor + size > len(encoded):
            raise ValueError("invalid_projection_update_frame")
        Y.apply_update(doc, encoded[cursor:cursor + size])
        cursor += size
    return {branch: _plain_mapping(effective_branch(doc, "data", branch)) for branch in _BRANCHES}


def _worker_main() -> int:
    try:
        encoded = sys.stdin.buffer.read(_MAX_INPUT + 1)
        result = json.dumps(_project_encoded_updates(encoded), ensure_ascii=False).encode("utf-8")
        if len(result) > _MAX_OUTPUT:
            return 2
        sys.stdout.buffer.write(result)
        return 0
    except BaseException:
        # A damaged/native snapshot must not affect the serving process and
        # no snapshot contents belong in worker error output.
        return 2


if __name__ == "__main__":
    raise SystemExit(_worker_main())
