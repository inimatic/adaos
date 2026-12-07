"""Final Python-owner checkpoint for the explicitly reserved offline handoff.

The absence of a listener, a supervisor stop request, and a snapshot file are
not a checkpoint receipt. The retiring writer must freeze its room's store
operations and verify a readback against the actual live document. There is
no receipt on a forced stop, a failed replay, or an in-flight store mutation.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import hashlib
import json
from pathlib import Path
from threading import RLock
from typing import Any

from adaos.services.yjs.sidecar_authority import (
    SidecarYjsAuthorityError,
    sidecar_authority_eligible,
)

_lock = RLock()
_active: dict[str, int] = {}
_frozen: set[str] = set()
_checkpoint_room: ContextVar[str | None] = ContextVar(
    "authority_checkpoint_room", default=None
)


def track_store_operation(room_for_call, *, checkpoint_backup: bool = False):
    """Count complete store mutations (including asynchronous disk writes)."""

    def decorate(function):
        @wraps(function)
        async def guarded(*args, **kwargs):
            room = str(room_for_call(*args, **kwargs) or "").strip() or "default"
            if not sidecar_authority_eligible(room):
                return await function(*args, **kwargs)
            with _lock:
                if room in _frozen and not (
                    checkpoint_backup
                    and kwargs.get("expected_checkpoint") is not None
                    and _checkpoint_room.get() == room
                ):
                    raise SidecarYjsAuthorityError("python_room_checkpoint_frozen")
                _active[room] = _active.get(room, 0) + 1
            try:
                return await function(*args, **kwargs)
            finally:
                with _lock:
                    remaining = _active[room] - 1
                    if remaining:
                        _active[room] = remaining
                    else:
                        _active.pop(room, None)

        return guarded

    return decorate


def python_room_frozen(room: str) -> bool:
    with _lock:
        return room in _frozen


def freeze_for_checkpoint(room: str) -> bool:
    """Only a quiescent room can be sealed. The freeze lasts until process exit."""
    with _lock:
        if room in _frozen or _active.get(room):
            return False
        _frozen.add(room)
        return True


@contextmanager
def final_checkpoint_backup(room: str):
    token = _checkpoint_room.set(room)
    try:
        yield
    finally:
        _checkpoint_room.reset(token)


def read_record(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            value = json.loads(handle.read(64 << 10))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def snapshot_digest(path: Path) -> str:
    with path.open("rb") as handle:
        snapshot = handle.read((64 << 20) + 1)
    if not snapshot or len(snapshot) > 64 << 20:
        raise SidecarYjsAuthorityError("checkpoint_snapshot_size")
    return "sha256:" + hashlib.sha256(snapshot).hexdigest()


def retiring_reservation(room: str) -> dict[str, Any] | None:
    from adaos.services.runtime_identity import (
        runtime_instance_id,
        runtime_shared_state_write_authorized,
    )
    from adaos.services.runtime_paths import (
        current_authority_state_dir,
        current_state_dir,
    )

    if (
        not sidecar_authority_eligible(room)
        or not runtime_shared_state_write_authorized()
    ):
        return None
    if current_state_dir().resolve() != current_authority_state_dir().resolve():
        # Trial-local state must never become the node's authority source.
        return None
    guard = read_record(
        current_authority_state_dir() / "supervisor" / "yjs-authority-handoff.json"
    )
    if (
        guard.get("schema") != "adaos.yjs.authority.offline-reservation.v1"
        or guard.get("state") != "draining"
        or guard.get("webspace_id") != room
        or guard.get("source_owner") != "python"
        or guard.get("source_runtime_instance_id") != runtime_instance_id()
        or not guard.get("reservation_id")
    ):
        return None
    return guard


def write_checkpoint_receipt(room: str, reservation: dict[str, Any]) -> None:
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from adaos.services.runtime_paths import current_authority_state_dir
    from adaos.services.yjs.store import ystore_path_for_webspace

    current = retiring_reservation(room)
    if current != reservation or not python_room_frozen(room):
        raise SidecarYjsAuthorityError("checkpoint_reservation_changed")
    path = ystore_path_for_webspace(room)
    root = current_authority_state_dir()
    if path.resolve() != (root / "ystores" / (room + ".ysnap")).resolve():
        raise SidecarYjsAuthorityError("checkpoint_snapshot_scope")
    atomic_write_json(
        root / "supervisor" / "yjs-authority-checkpoint.json",
        {
            "schema": "adaos.yjs.authority.checkpoint.v1",
            "reservation_id": reservation["reservation_id"],
            "webspace_id": room,
            "source_generation": reservation["source_generation"],
            "source_runtime_instance_id": reservation["source_runtime_instance_id"],
            "snapshot_sha256": snapshot_digest(path),
        },
    )


def verify_checkpoint_receipt(root: Path, reservation: dict[str, Any]) -> str:
    receipt = read_record(root / "supervisor" / "yjs-authority-checkpoint.json")
    room = reservation["webspace_id"]
    if (
        receipt.get("schema") != "adaos.yjs.authority.checkpoint.v1"
        or any(
            receipt.get(key) != reservation.get(key)
            for key in (
                "reservation_id",
                "webspace_id",
                "source_generation",
                "source_runtime_instance_id",
            )
        )
        or not receipt.get("snapshot_sha256")
    ):
        raise SidecarYjsAuthorityError("python_checkpoint_receipt_missing")
    digest = snapshot_digest(root / "ystores" / (room + ".ysnap"))
    if receipt["snapshot_sha256"] != digest:
        raise SidecarYjsAuthorityError("python_checkpoint_changed")
    return digest
