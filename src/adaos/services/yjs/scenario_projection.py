"""Storage for generated scenario branches in a shared Webspace document."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import math
import time
import uuid
from collections.abc import Mapping
from typing import Any

import y_py as Y

from adaos.services.applications.presentation import (
    SHARED_WORKSPACE_LAYOUT_BRANCHES,
    shared_workspace_launcher_catalog,
    shared_workspace_launcher_ids,
)
from adaos.services.yjs.json_merge import set_map_value_if_changed


from adaos.services.yjs_projection_codec import (
    POINTER_KEY, PROJECTED_BRANCHES, PROJECTIONS_KEY,
    _COMPRESSED_PREFIX, _MAX_DECODED_BYTES, _projection_branch_bytes,
    active_projection, decode_projection_branch, effective_branch, effective_branch_target,
)

_MAX_RETAINED_BYTES = 8 * 1024 * 1024
_SHARED_SCOPE_PREFIX = "shared-workspace.v1:"


def set_effective_branch(doc: Any, txn: Any, root: str, key: str, value: Any) -> bool:
    target, name = effective_branch_target(doc, root, key)
    if target is None:
        return False
    redact_layout = SHARED_WORKSPACE_LAYOUT_BRANCHES.get(f"{root}.{key}")
    if redact_layout is not None and isinstance(value, Mapping):
        catalog = effective_branch(doc, "data", "catalog")
        if isinstance(catalog, (Mapping, Y.YMap)) and catalog.get("applicationLaunchers") == "principal":
            apps = catalog.get("apps")
            if isinstance(apps, Y.YArray):
                apps = json.loads(apps.to_json())
            value = redact_layout(value, shared_workspace_launcher_ids({"apps": apps}))
    if name == key:
        changed, _ = set_map_value_if_changed(target, txn, name, value)
        return changed
    if not write_projection_branch(target, txn, name, value):
        return False
    notify_projection_write(doc, txn, target)
    return True


def _plain_branch(value: Any) -> Any:
    return json.loads(value.to_json()) if isinstance(value, Y.YMap) else value


def protect_shared_workspace_launcher_catalogs(doc: Any, txn: Any) -> None:
    """Apply the current launcher and Layout export to generated branches before sync."""
    data, ui = doc.get_map("data"), doc.get_map("ui")
    direct = _plain_branch(data.get("catalog"))
    direct_refs = frozenset()
    if isinstance(direct, Mapping):
        catalog = shared_workspace_launcher_catalog(direct)
        direct_refs = shared_workspace_launcher_ids(catalog)
        if catalog != direct:
            data.pop(txn, "catalog")
            set_map_value_if_changed(data, txn, "catalog", catalog)
    elif direct is not None:
        data.pop(txn, "catalog")
    for path, redact in SHARED_WORKSPACE_LAYOUT_BRANCHES.items():
        root, key = path.split(".", 1)
        target = data if root == "data" else ui
        value = _plain_branch(target.get(key))
        if isinstance(value, Mapping):
            shared = redact(value, direct_refs)
            if shared != value:
                # Replace the whole legacy subtree so removed map keys are
                # absent even from the wire encoding of the first sync.
                target.pop(txn, key)
                set_map_value_if_changed(target, txn, key, shared)
        elif value is not None:
            target.pop(txn, key)
    projections = ui.get(PROJECTIONS_KEY)
    if not isinstance(projections, Y.YMap):
        return
    _, active = active_projection(ui)
    active_scenario = ui.get("current_scenario") if active is not None else None
    for scenario_id, node in projections.items():
        if not isinstance(node, Y.YMap):
            continue
        changed = False
        retained = _plain_branch(decode_projection_branch(node.get("data.catalog")))
        retained_refs = frozenset()
        if isinstance(retained, Mapping):
            catalog = shared_workspace_launcher_catalog(retained)
            retained_refs = shared_workspace_launcher_ids(catalog)
            if catalog != retained:
                changed = write_projection_branch(node, txn, "data.catalog", catalog)
        elif "data.catalog" in node.keys():
            # A catalog that cannot be read within the projection decoder's
            # limits cannot be qualified for the shared first sync.
            node.pop(txn, "data.catalog")
            changed = True
        for path, redact in SHARED_WORKSPACE_LAYOUT_BRANCHES.items():
            if path not in node.keys():
                continue
            existing = _plain_branch(decode_projection_branch(node.get(path)))
            if isinstance(existing, Mapping):
                shared = redact(existing, retained_refs)
                if shared != existing and write_projection_branch(node, txn, path, shared):
                    changed = True
            else:
                node.pop(txn, path)
                changed = True
        if not changed:
            continue
        if scenario_id == active_scenario:
            notify_projection_write(doc, txn, node)
        else:
            _save_projection_size(node, txn)


def has_effective_branch(doc: Any, root: str, key: str) -> bool:
    target, name = effective_branch_target(doc, root, key)
    if target is None:
        return False
    return target.get(name) is not None if name == key else name in target.keys()


def effective_map_snapshot(doc: Any, root: str) -> dict[str, Any]:
    node = doc.get_map(root)
    values = {key: value for key, value in node.items() if root != "ui" or key not in {PROJECTIONS_KEY, POINTER_KEY}}
    selected, projection = active_projection(doc.get_map("ui"))
    if selected:
        for path in PROJECTED_BRANCHES:
            branch_root, key = path.split(".")
            if branch_root == root:
                values.pop(key, None)
                if projection is not None and path in projection.keys():
                    values[key] = decode_projection_branch(projection.get(path))
    return values


def projection_can_be_retained(identity: Mapping[str, Any]) -> bool:
    # Retained nodes are part of a document shared with every Webspace peer.
    # Do not retain projections with a user, role or private data binding.
    return identity.get("user_id") in (None, "guest") and not (identity.get("roles") or identity.get("data_binding"))


def projection_scope(
    identity: Mapping[str, Any], source_mode: str, *,
    shared_context: Mapping[str, Any] | None = None, current_shared_cut: str | None = None,
) -> str | None:
    context = shared_context
    # The common scope is separate from the target's exact identity. Sharing
    # it never makes a different Application/release/payload reusable.
    if (
        current_shared_cut and isinstance(context, Mapping)
        and context.get("schema") == "adaos.shared_projection_context.v1"
        and context.get("cut") == current_shared_cut
        and isinstance(context.get("fingerprint"), str) and context["fingerprint"]
        and "valid_until" in context
        and all(context.get(key) == identity.get(identity_key) for key, identity_key in (
            ("identity_key_hash", "key_hash"), ("webspace_id", "webspace_id"),
            ("scenario_id", "scenario_id"), ("application_id", "application_id"),
            ("release_digest", "application_release_digest"),
        ))
        and str(source_mode).lower() == "workspace"
        and identity.get("schema") == "adaos.materialization.identity.v1" and identity.get("key_hash")
        and identity.get("user_id") == "guest" and projection_can_be_retained(identity)
        and identity.get("application_id") and identity.get("application_release_digest")
        and not identity.get("revision") and identity.get("policy_fingerprint")
    ):
        until = context.get("valid_until")
        if until is None or (type(until) in (int, float) and math.isfinite(until) and time.time() < until):
            payload = json.dumps([
                identity.get("webspace_id"), source_mode,
                identity["policy_fingerprint"], current_shared_cut, context["fingerprint"], until,
            ], separators=(",", ":")).encode("utf-8")
            return _SHARED_SCOPE_PREFIX + hashlib.sha256(payload).hexdigest()
    if not identity.get("policy_fingerprint") and not identity.get("dependencies_fingerprint"):
        # Room repair can supply the active payload without rediscovering the
        # whole dependency graph. Drop other nodes when a new scope is known.
        return None
    return json.dumps([
        source_mode, identity.get("policy_fingerprint"), identity.get("dependencies_fingerprint"),
    ], separators=(",", ":"))


def is_shared_projection_scope(scope: Any) -> bool:
    return isinstance(scope, str) and scope.startswith(_SHARED_SCOPE_PREFIX)


def open_projection(
    ui: Any, txn: Any, scenario_id: str, scope: str | None, *, retain: bool = True,
) -> tuple[Y.YMap, Y.YMap]:
    projections = ui.get(PROJECTIONS_KEY)
    if not isinstance(projections, Y.YMap):
        ui.set(txn, PROJECTIONS_KEY, Y.YMap({}))
        projections = ui.get(PROJECTIONS_KEY)
    for key in list(projections.keys()):
        node = projections.get(key)
        if not isinstance(node, Y.YMap):
            projections.pop(txn, key)
            continue
        existing_scope = node.get("scope")
        private = node.get("private") is True
        if (
            (key != scenario_id and (not retain or private or existing_scope is None))
            or (key == scenario_id and private == retain)
            or (scope is not None and existing_scope != scope)
            # Repair with no shared owner witness must not preserve the
            # formerly qualified cross-Application resident branches.
            or (scope is None and is_shared_projection_scope(existing_scope))
        ):
            projections.pop(txn, key)
    node = projections.get(scenario_id)
    if not isinstance(node, Y.YMap):
        projections.set(txn, scenario_id, Y.YMap({"scope": scope, "seeded_at": time.time(), "private": not retain}))
        node = projections.get(scenario_id)
    return projections, node


def retained_projection_matches(
    node: Y.YMap, payload_hash: str, branches: Mapping[str, Any],
    *, prepared: Mapping[str, Any] | None = None,
) -> bool:
    """Verify the resident branches against the freshly admitted payload."""
    if node.get("private") or node.get("payload_hash") != payload_hash:
        return False
    keys = set(node.keys())
    for path in PROJECTED_BRANCHES:
        if path not in branches or path not in keys:
            return False
        existing, expected = node.get(path), branches[path]
        if isinstance(existing, str) and existing.startswith(_COMPRESSED_PREFIX):
            # The request-local worker verified the exact canonical content
            # of this compressed value (or produced it). Compare the actual
            # resident value again on its owner; a changed value is not
            # certified by the earlier observation.
            if prepared is not None:
                if existing != prepared[path]:
                    return False
            elif _projection_branch_bytes(existing) != _encode_branch(expected):
                return False
        elif existing != expected:
            return False
    return True


def _encode_branch(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def _projection_branch_wire_value(value: Any, existing: Any) -> Any:
    plain = _encode_branch(value)
    # Retaining exact canonical content does not require recompressing it on
    # the YDoc owner loop. Qualify the actual stored bytes, not a payload hash
    # or an unverified compression marker; malformed/changed content is
    # still replaced by the ordinary encoder below.
    if (1024 < len(plain) <= _MAX_DECODED_BYTES
            and isinstance(existing, str) and len(existing) < len(plain) and existing.startswith(_COMPRESSED_PREFIX)
            and _projection_branch_bytes(existing) == plain):
        return existing
    if 1024 < len(plain) <= _MAX_DECODED_BYTES:
        packed = base64.b64encode(gzip.compress(plain, compresslevel=1, mtime=0)).decode("ascii")
        if len(packed) + len(_COMPRESSED_PREFIX) < len(plain):
            value = _COMPRESSED_PREFIX + packed
    return value


def observe_resident_projection_encodings(doc: Any, scenario_id: str) -> dict[str, str]:
    """Capture only plain strings on the actual YDoc owner, not native maps."""
    projections = doc.get_map("ui").get(PROJECTIONS_KEY)
    node = projections.get(scenario_id) if isinstance(projections, Y.YMap) else None
    if not isinstance(node, Y.YMap):
        return {}
    values: dict[str, str] = {}
    for path in PROJECTED_BRANCHES:
        value = node.get(path)
        if isinstance(value, str) and value.startswith(_COMPRESSED_PREFIX):
            values[path] = value
    return values


def prepare_projection_branch_values(
    branches: Mapping[str, Any], resident_encodings: Mapping[str, str],
) -> dict[str, Any]:
    """Encode one actual detached materialization off the owner loop.

    The result is request-local wire data, not a cache or a publication
    witness. Previously compressed bytes are used only after their bounded
    decoded content equals the desired canonical bytes.
    """
    return {path: _projection_branch_wire_value(branches[path], resident_encodings.get(path))
            for path in PROJECTED_BRANCHES}


def write_prepared_projection_branch(node: Y.YMap, txn: Any, path: str, value: Any) -> bool:
    existing = node.get(path)
    if existing == value:
        return False
    node.set(txn, path, value)
    return True


def write_projection_branch(node: Y.YMap, txn: Any, path: str, value: Any) -> bool:
    existing = node.get(path)
    value = _projection_branch_wire_value(value, existing)
    if existing == value:
        return False
    node.set(txn, path, value)
    return True


def _save_projection_size(node: Y.YMap, txn: Any) -> None:
    size = 0
    for path in PROJECTED_BRANCHES:
        branch = node.get(path)
        size += len(branch) if isinstance(branch, str) else len(json.dumps(branch, default=str))
    if node.get("bytes") != size:
        node.set(txn, "bytes", size)


def _numeric_metadata(node: Y.YMap, key: str) -> int | float:
    value = node.get(key)
    return value if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0 else 0


def commit_projection(
    doc: Any, txn: Any, scenario_id: str, projections: Y.YMap, node: Y.YMap,
    projection_hash: str,
) -> None:
    _save_projection_size(node, txn)
    if node.get("payload_hash") != projection_hash:
        node.set(txn, "payload_hash", projection_hash)
    resident = [(key, projections.get(key)) for key in projections.keys()]
    size = sum(_numeric_metadata(entry, "bytes") for _, entry in resident)
    if size > _MAX_RETAINED_BYTES:
        for key, entry in sorted(resident, key=lambda item: _numeric_metadata(item[1], "seeded_at")):
            if key == scenario_id:
                continue
            size -= _numeric_metadata(entry, "bytes")
            projections.pop(txn, key)
            if size <= _MAX_RETAINED_BYTES:
                break

    ui = doc.get_map("ui")
    previous_pointer = ui.get(POINTER_KEY)
    pointer = {"scenario_id": scenario_id, "payload_hash": projection_hash}
    if previous_pointer != pointer:
        ui.set(txn, POINTER_KEY, pointer)
    if previous_pointer is None:
        for path in PROJECTED_BRANCHES:
            root, key = path.split(".")
            target = doc.get_map(root)
            if key in target.keys():
                target.pop(txn, key)


def migrate_effective_branches(doc: Any) -> bool:
    """Move a persisted flat projection into the selected scenario on load."""
    ui = doc.get_map("ui")
    if ui.get(POINTER_KEY) is not None or ui.get("application") is None:
        return False
    scenario = str(ui.get("current_scenario") or "")
    branches = {}
    for path in PROJECTED_BRANCHES:
        root, key = path.split(".")
        value = doc.get_map(root).get(key)
        if value is not None:
            branches[path] = json.loads(value.to_json()) if isinstance(value, (Y.YMap, Y.YArray, Y.YText)) else value
    runtime = doc.get_map("runtime")
    contract = runtime.get("materialization")
    if not isinstance(contract, Mapping):
        environment = runtime.get("environment")
        contract = environment.get("materialization") if isinstance(environment, Mapping) else None
    identity = contract.get("identity") if isinstance(contract, Mapping) else None
    retain = not isinstance(identity, Mapping) or projection_can_be_retained(identity)
    payload_hash = contract.get("payload_hash") if isinstance(contract, Mapping) else None
    if not isinstance(payload_hash, str) or not payload_hash:
        serialized = json.dumps(branches, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        payload_hash = hashlib.sha256(serialized.encode("ascii")).hexdigest()
    with doc.begin_transaction() as txn:
        projections, node = open_projection(ui, txn, scenario, None, retain=retain)
        for path, value in branches.items():
            write_projection_branch(node, txn, path, value)
        commit_projection(doc, txn, scenario, projections, node, payload_hash)
    return True


def notify_projection_write(doc: Any, txn: Any, target: Y.YMap) -> None:
    _save_projection_size(target, txn)
    ui = doc.get_map("ui")
    pointer = dict(ui.get(POINTER_KEY))
    pointer["edit"] = uuid.uuid4().hex
    ui.set(txn, POINTER_KEY, pointer)
