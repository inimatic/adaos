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
    ArtifactPackageRef, DependencyBinding, WorkspaceLock, WorkspaceSlot, canonical_payload_digest, sha256_digest,
)


_MAX_BYTES = 8 * 1024 * 1024
_CACHEABLE_BYTES = 1024 * 1024
_CACHEABLE_LARGE_BYTES = 4 * 1024 * 1024


class WorkspaceLockObservationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class WorkspaceLockObservation:
    source_digest: str | None
    lock_digest: str
    revision: int
    project_slots: Mapping[str, WorkspaceSlot | None]
    packages: Mapping[str, ArtifactPackageRef]
    bindings_by_consumer: Mapping[str, tuple[DependencyBinding, ...]]
    native_slots_by_release: Mapping[str, WorkspaceSlot | None]
    cbs_resolution: tuple[str, str] | None
    binding_instance_digests: Mapping[str, str | None] | None
    slots_by_id: Mapping[str, WorkspaceSlot]
    updated_at: str


def workspace_lock_observation_for_model(
    lock: WorkspaceLock, *, source_digest: str | None = None, lock_digest: str | None = None,
) -> WorkspaceLockObservation:
    """Prepare immutable facts from a native model that has already been validated."""
    project_slots: dict[str, WorkspaceSlot | None] = {}
    for slot in lock.slots:
        project_slots[slot.project_id] = None if slot.project_id in project_slots else slot
    bindings_by_consumer: dict[str, list[DependencyBinding]] = {}
    for binding in lock.bindings:
        bindings_by_consumer.setdefault(binding.consumer, []).append(binding)

    cbs_resolution = None
    binding_digests = None
    if lock.cbs is not None:
        cbs_resolution = (lock.cbs["application_resolution_ref"], lock.cbs["application_resolution_digest"])
        instances = lock.cbs["binding_instances"]
        if all(isinstance(item.get("ref"), str) for item in instances):
            by_ref: dict[str, str | None] = {}
            for item in instances:
                ref = item["ref"]
                by_ref[ref] = None if ref in by_ref else canonical_payload_digest(item)
            binding_digests = MappingProxyType(by_ref)

    return WorkspaceLockObservation(
        source_digest, lock_digest or lock.to_dict()["lock_digest"], lock.lock_revision,
        MappingProxyType(project_slots), MappingProxyType({package.key: package for package in lock.components}),
        MappingProxyType({consumer: tuple(sorted(bindings, key=lambda item: item.dependency))
                          for consumer, bindings in bindings_by_consumer.items()}),
        MappingProxyType(lock.project_slots_by_release()), cbs_resolution, binding_digests,
        MappingProxyType({slot.slot_id: slot for slot in lock.slots}), lock.updated_at,
    )


def _decode(raw: bytes) -> WorkspaceLockObservation:
    document = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(document, Mapping):
        raise WorkspaceLockObservationError("WorkspaceLock must be an object")
    lock = WorkspaceLock.from_mapping(document)
    # WorkspaceLock.from_mapping verified the canonical digest. The read
    # view keeps immutable binding witnesses without sharing native lists.
    digest = document.get("lock_digest")
    if not isinstance(digest, str):
        raise WorkspaceLockObservationError("WorkspaceLock digest is missing")
    return workspace_lock_observation_for_model(lock, source_digest=sha256_digest(raw), lock_digest=digest.strip().lower())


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
