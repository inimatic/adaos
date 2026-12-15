"""Private byte-for-byte evidence for an addressed invalid registry snapshot."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any, TYPE_CHECKING
from uuid import uuid4

from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock, read_atomic_json, replace_with_retry
from adaos.services.node_maintenance.migration import producer_admission

from .recovery_budget import MIN_FREE_BYTES, plain

if TYPE_CHECKING:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection


_SCHEMA = "adaos.application.registry_snapshot_capture.v1"
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_CHUNK_BYTES = 1024 * 1024
_RECEIPT_BYTES = 16 * 1024


def _file_identity(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        info = plain(path)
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


def _retained_receipt(destination: Path, record_id: str, expected_names: tuple[str, ...]) -> dict[str, Any]:
    if not stat.S_ISDIR(plain(destination).st_mode):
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
        info = _file_identity(captured)
        if info is None or info[-1] != file.get("size_bytes"):
            raise ValueError("Retained registry snapshot evidence is incomplete")
        with captured.open("rb") as stream:
            digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != file.get("content_digest") or _file_identity(captured) != info:
            raise ValueError("Retained registry snapshot evidence has changed")
    return value | {"recovery_path": str(destination)}


def preserve_invalid_registry_snapshot(registry: ApplicationRegistryProjection, record_id: str) -> dict[str, Any]:
    """Capture the exact diagnosed invalid main file and its WAL, when present."""
    if not _DIGEST.fullmatch(record_id):
        raise ValueError("An exact registry snapshot failure digest is required")
    database = registry.db_path
    sources = (database, database.with_name(database.name + "-wal"))
    names = tuple(path.name for path in sources)
    destination = registry.state_dir / "private_recovery" / "application-registry-snapshots" / record_id.removeprefix("sha256:")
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
        if shutil.disk_usage(destination.parent).free - required < MIN_FREE_BYTES:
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
