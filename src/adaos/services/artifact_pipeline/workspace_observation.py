"""Current, immutable read port of the existing WorkspaceLock owner.

Only decoding of content-identical, verified bytes is reusable. Each read
actually opens the authoritative file. Neither a stat timestamp, a TTL nor
the prior decoded value can authorize delivery from a changed or absent
WorkspaceLock.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path
import stat
from types import MappingProxyType
from typing import Mapping

from adaos.domain.artifact_release import (
    ArtifactPackageRef, DependencyBinding, WorkspaceLock, WorkspaceSlot, sha256_digest,
)


_MAX_BYTES = 8 * 1024 * 1024
_CACHEABLE_BYTES = 1024 * 1024
_CACHEABLE_LARGE_BYTES = 4 * 1024 * 1024


class WorkspaceLockObservationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class WorkspaceLockObservation:
    source_digest: str
    lock_digest: str
    revision: int
    project_slots: Mapping[str, WorkspaceSlot | None]
    packages: Mapping[str, ArtifactPackageRef]
    bindings_by_consumer: Mapping[str, tuple[DependencyBinding, ...]]


def _decode(raw: bytes) -> WorkspaceLockObservation:
    document = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(document, Mapping):
        raise WorkspaceLockObservationError("WorkspaceLock must be an object")
    lock = WorkspaceLock.from_mapping(document)
    # WorkspaceLock.from_mapping verified the canonical digest. Retain
    # only its immutable physical-delivery facts, not mutable CBS details.
    digest = document.get("lock_digest")
    if not isinstance(digest, str):
        raise WorkspaceLockObservationError("WorkspaceLock digest is missing")
    project_slots: dict[str, WorkspaceSlot | None] = {}
    for slot in lock.slots:
        project_slots[slot.project_id] = None if slot.project_id in project_slots else slot
    bindings_by_consumer: dict[str, list[DependencyBinding]] = {}
    for binding in lock.bindings:
        bindings_by_consumer.setdefault(binding.consumer, []).append(binding)
    return WorkspaceLockObservation(
        sha256_digest(raw), digest, lock.lock_revision, MappingProxyType(project_slots),
        MappingProxyType({package.key: package for package in lock.components}),
        MappingProxyType({consumer: tuple(sorted(bindings, key=lambda item: item.dependency))
                          for consumer, bindings in bindings_by_consumer.items()}),
    )


# Bytes are the key, not a path, revision or allow decision. Keep one
# larger verified Workspace separately from the smaller Trial snapshots.
_decode_identical = lru_cache(maxsize=16)(_decode)
_decode_large_identical = lru_cache(maxsize=1)(_decode)


def observe_workspace_lock(path: Path) -> WorkspaceLockObservation | None:
    source = Path(path)
    try:
        try:
            observed = source.stat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(observed.st_mode) or observed.st_size > _MAX_BYTES:
            raise WorkspaceLockObservationError("WorkspaceLock read bounds")
        with source.open("rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise WorkspaceLockObservationError("WorkspaceLock read bounds")
        if len(raw) <= _CACHEABLE_BYTES:
            return _decode_identical(raw)
        if len(raw) <= _CACHEABLE_LARGE_BYTES:
            return _decode_large_identical(raw)
        return _decode(raw)
    except WorkspaceLockObservationError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise WorkspaceLockObservationError("cannot verify current WorkspaceLock") from exc
