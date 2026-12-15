"""Private evidence and offline retirement of an addressed invalid registry snapshot."""

from __future__ import annotations

from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any, TYPE_CHECKING
from uuid import uuid4

from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock, read_atomic_json, replace_with_retry, sync_directory
from adaos.services.mutation_lock import MutationLockTimeout
from adaos.services.node_maintenance.migration import producer_admission
from adaos.services.realtime_runtime_binding import confirmed_operator_stop

if TYPE_CHECKING:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection


_SCHEMA = "adaos.application.registry_snapshot_capture.v1"
_REPLACEMENT_SCHEMA = "adaos.application.registry_snapshot_replacement.v1"
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_CHUNK_BYTES = 1024 * 1024
_RECEIPT_BYTES = 16 * 1024
_MIN_FREE_BYTES = 8 * 1024**3


def _plain_evidence_entry(path: Path) -> os.stat_result:
    info = path.lstat()
    reparse_point = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & reparse_point:
        raise ValueError("Linked recovery data requires owner review")
    return info


def _file_identity(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        info = _plain_evidence_entry(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Registry snapshot evidence requires a regular file")
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


def _capture_file(source: Path, destination: Path, size: int) -> dict[str, Any]:
    digest = hashlib.sha256()
    remaining = size
    with source.open("rb") as reader, destination.open("xb") as writer:
        while remaining:
            data = reader.read(min(_CHUNK_BYTES, remaining))
            if not data:
                raise ValueError("Registry snapshot changed during capture")
            digest.update(data)
            writer.write(data)
            remaining -= len(data)
        if reader.read(1):
            raise ValueError("Registry snapshot changed during capture")
        writer.flush()
        os.fsync(writer.fileno())
    return {"file_name": destination.name, "size_bytes": size, "content_digest": "sha256:" + digest.hexdigest()}


def _file_record(path: Path) -> dict[str, Any] | None:
    identity = _file_identity(path)
    if identity is None:
        return None
    with path.open("rb") as stream:
        digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
    if _file_identity(path) != identity:
        raise ValueError("Registry snapshot file changed during verification")
    return {"file_name": path.name, "size_bytes": identity[-1], "content_digest": digest}


def _retained_receipt(destination: Path, record_id: str, expected_names: tuple[str, ...]) -> dict[str, Any]:
    if not stat.S_ISDIR(_plain_evidence_entry(destination).st_mode):
        raise ValueError("Invalid registry snapshot evidence directory")
    receipt = destination / "receipt.json"
    identity = _file_identity(receipt)
    if identity is None or identity[-1] > _RECEIPT_BYTES:
        raise ValueError("Registry snapshot evidence receipt is unavailable")
    value = read_atomic_json(receipt)
    if (not isinstance(value, dict) or value.get("schema") != _SCHEMA or value.get("status") != "retained"
            or value.get("record_id") != record_id or not isinstance(value.get("files"), list)
            or not 1 <= len(value["files"]) <= len(expected_names)):
        raise ValueError("Registry snapshot evidence receipt is invalid")
    for index, file in enumerate(value["files"]):
        if not isinstance(file, dict) or file.get("file_name") != expected_names[index]:
            raise ValueError("Registry snapshot evidence receipt is invalid")
        captured = destination / expected_names[index]
        if _file_record(captured) != file:
            raise ValueError("Retained registry snapshot evidence is incomplete or has changed")
    return value | {"recovery_path": str(destination)}


def _capture_path(state: Path, record_id: str) -> Path:
    return state / "private_recovery" / "application-registry-snapshots" / record_id.removeprefix("sha256:")


def preserve_invalid_registry_snapshot(registry: ApplicationRegistryProjection, record_id: str) -> dict[str, Any]:
    """Capture the exact diagnosed invalid main file and its WAL, when present."""
    if not _DIGEST.fullmatch(record_id):
        raise ValueError("An exact registry snapshot failure digest is required")
    database = registry.db_path
    sources = (database, database.with_name(database.name + "-wal"))
    names = tuple(path.name for path in sources)
    destination = _capture_path(registry.state_dir, record_id)
    with producer_admission(destination), mutation_lock(registry.lock_path):
        if destination.exists() or destination.is_symlink():
            return _retained_receipt(destination, record_id, names)
        identities = tuple(_file_identity(path) for path in sources)
        if identities[0] is None:
            raise ValueError("Registry snapshot database is absent")
        trust = registry.snapshot_trust_state()
        evidence = trust.get("snapshot_failure_evidence") or {}
        if (trust.get("projection_status") != "invalid" or evidence.get("status") != "retained"
                or evidence.get("record_id") != record_id):
            raise ValueError("Registry snapshot failure has changed or is no longer current")
        if tuple(_file_identity(path) for path in sources) != identities:
            raise ValueError("Registry snapshot changed during diagnosis")

        destination.parent.mkdir(parents=True, exist_ok=True)
        required = sum(info[-1] for info in identities if info is not None) + _RECEIPT_BYTES
        if shutil.disk_usage(destination.parent).free - required < _MIN_FREE_BYTES:
            raise ValueError("Registry snapshot capture would exceed the recovery volume reserve")
        staging = destination.parent / f".capture-{uuid4().hex}"
        staging.mkdir(mode=0o700)
        try:
            files = [
                _capture_file(source, staging / source.name, info[-1])
                for source, info in zip(sources, identities, strict=True) if info is not None
            ]
            if tuple(_file_identity(path) for path in sources) != identities:
                raise ValueError("Registry snapshot changed during capture")
            result = {"schema": _SCHEMA, "status": "retained", "record_id": record_id,
                      "reason": trust["reason"], "files": files}
            atomic_write_json(staging / "receipt.json", result)
            replace_with_retry(staging, destination)
        finally:
            if staging.exists():
                for name in (*names, "receipt.json"):
                    (staging / name).unlink(missing_ok=True)
                staging.rmdir()
        return result | {"recovery_path": str(destination)}


def _replacement_marker(state: Path) -> Path:
    return state / "applications" / "snapshot-replacement.pending.json"


def registry_snapshot_replacement_pending(state: Path) -> bool:
    marker = _replacement_marker(state)
    return marker.exists() or marker.is_symlink()


def _replacement_record(path: Path, record_id: str, *, status: str) -> dict[str, Any] | None:
    identity = _file_identity(path)
    if identity is None:
        return None
    if identity[-1] > _RECEIPT_BYTES:
        raise ValueError("Registry snapshot replacement receipt is invalid")
    value = read_atomic_json(path)
    if (not isinstance(value, dict) or value.get("schema") != _REPLACEMENT_SCHEMA
            or value.get("status") != status or value.get("record_id") != record_id):
        raise ValueError("Registry snapshot replacement requires its exact retained intent")
    return value


def replace_invalid_registry_snapshot(
    registry: ApplicationRegistryProjection, record_id: str, *, node_id: str, subnet_id: str,
) -> dict[str, Any]:
    """Keep the verified raw capture and retire the corrupt derived database offline."""
    if not _DIGEST.fullmatch(record_id):
        raise ValueError("An exact registry snapshot failure digest is required")
    state = registry.state_dir
    with ExitStack() as lease:
        try:
            lease.enter_context(mutation_lock(state / "supervisor" / "owner.lock", timeout_s=0.1))
        except MutationLockTimeout as exc:
            raise ValueError("Registry replacement requires the Supervisor and Core to be stopped") from exc
        if not confirmed_operator_stop(state, node_id, subnet_id):
            raise ValueError("Registry replacement requires a confirmed full-node stop")
        with producer_admission(_capture_path(state, record_id)):
            return _replace_under_stopped_supervisor(registry, record_id)


def _replace_under_stopped_supervisor(registry: ApplicationRegistryProjection, record_id: str) -> dict[str, Any]:
    database = registry.db_path
    wal = database.with_name(database.name + "-wal")
    shm = database.with_name(database.name + "-shm")
    rollback_journal = database.with_name(database.name + "-journal")
    marker = _replacement_marker(registry.state_dir)
    with mutation_lock(registry.lock_path):
        if _file_identity(rollback_journal) is not None:
            raise ValueError("Registry replacement requires a WAL snapshot without a rollback journal")
        pending = _replacement_record(marker, record_id, status="pending")
        resuming = pending is not None
        captured = preserve_invalid_registry_snapshot(registry, record_id)
        capture_dir = Path(captured["recovery_path"])
        receipt_path = capture_dir / "replacement.json"
        terminal = _replacement_record(receipt_path, record_id, status="rebuild_required")
        if terminal is not None and terminal.get("files") != captured["files"]:
            raise ValueError("Retained registry snapshot does not match the replacement receipt")
        if terminal is not None and pending is None:
            return terminal | {"recovery_path": str(capture_dir)}

        # The authoritative release, installation, access and channel records
        # remain in their native owners. This database can be rebuilt from them.
        protected = {record["file_name"]: record for record in captured["files"]}
        if pending is None:
            trust = registry.snapshot_trust_state()
            evidence = trust.get("snapshot_failure_evidence") or {}
            if trust.get("projection_status") != "invalid" or evidence.get("record_id") != record_id:
                raise ValueError("Registry snapshot failure has changed or is no longer current")
            pending = {"schema": _REPLACEMENT_SCHEMA, "status": "pending", "record_id": record_id,
                       "files": captured["files"], "shm": _file_record(shm)}
        elif pending.get("files") != captured["files"]:
            raise ValueError("Retained registry snapshot does not match the replacement intent")

        files = (shm, wal, database)
        staging = registry.root / f".snapshot-replacement-{record_id.removeprefix('sha256:')}"
        if staging.exists() or staging.is_symlink():
            if not resuming or not stat.S_ISDIR(_plain_evidence_entry(staging).st_mode):
                raise ValueError("Registry snapshot replacement staging is unavailable")
        verified = []
        for path in files:
            current = _file_record(path)
            expected = pending.get("shm") if path == shm else protected.get(path.name)
            if current != expected and not (resuming and current is None):
                raise ValueError("Registry snapshot files changed before replacement")
            parked = staging / path.name
            previous = _file_record(parked)
            if previous is not None and (not resuming or current is not None or previous != expected):
                raise ValueError("Parked registry snapshot does not match the replacement intent")
            verified.append((path, parked, current))
        if not resuming:
            atomic_write_json(marker, pending)
        staging.mkdir(mode=0o700, exist_ok=True)
        for path, parked, current in verified:
            if current is not None:
                replace_with_retry(path, parked)
        if any(_file_identity(path) is not None for path in (*files, rollback_journal)):
            raise ValueError("Registry snapshot files reappeared during replacement")
        for _, parked, _ in verified:
            parked.unlink(missing_ok=True)
        staging.rmdir()
        result = {"schema": _REPLACEMENT_SCHEMA, "status": "rebuild_required", "record_id": record_id,
                  "files": captured["files"]}
        atomic_write_json(receipt_path, result)
        marker.unlink()
        sync_directory(marker.parent)
        return result | {"recovery_path": str(capture_dir)}
