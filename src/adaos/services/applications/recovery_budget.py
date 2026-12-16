"""Capacity admission for the node-owned Application recovery role."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import stat
import threading
from uuid import uuid4

import psutil

from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.node_maintenance.storage import read, volume

MIN_FREE_BYTES = 8 * 1024**3
MAX_ENTRIES = 200_000
_active = threading.local()


def plain(path: Path):
    info = path.lstat()
    if _linked(info):
        raise ValueError("Linked recovery data requires owner review")
    return info


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def tree_entries(root: Path):
    """Inventory metadata only, without following reparse points or mounts."""
    try:
        owner = plain(root)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(owner.st_mode):
        raise ValueError("Recovery inventory requires a directory")
    pending = [root]
    count = 0
    while pending:
        with os.scandir(pending.pop()) as children:
            for entry in children:
                path = Path(entry.path)
                # Windows DirEntry.stat omits inode and volume identity.
                info = path.lstat() if os.name == "nt" else entry.stat(follow_symlinks=False)
                count += 1
                if count > MAX_ENTRIES or info.st_dev != owner.st_dev:
                    raise ValueError("Recovery inventory exceeds its admitted storage bounds")
                if _linked(info):
                    raise ValueError("Linked recovery data requires owner review")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif not stat.S_ISREG(info.st_mode):
                    raise ValueError("Unsupported recovery storage entry")
                yield path, info


def tree_bytes(root: Path) -> int:
    return sum(info.st_size for _, info in tree_entries(root) if stat.S_ISREG(info.st_mode))


class RecoveryCapacityError(ValueError):
    """Capacity was declined before the admitted write."""

    def __init__(self, required, available):
        self.required_bytes, self.available_bytes = required, available
        super().__init__(f"Application recovery requires {required} additional bytes. "
                         f"Available after quota, volume reserve and other operations: {available} bytes")


def _process_matches(record):
    try:
        return psutil.Process(record["pid"]).create_time() == record["started"]
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


@contextmanager
def reserve_recovery(storage, target: Path, estimated_bytes: int):
    """Reserve expected growth across processes and recheck each actual write."""
    if not Path(target).absolute().is_relative_to(storage.logical_root):
        yield
        return
    if type(estimated_bytes) is not int or estimated_bytes < 0:
        raise ValueError("Invalid recovery allocation estimate")
    path = storage.state / "application-recovery-reservations.json"
    lock = path.with_suffix(".lock")
    roots = getattr(_active, "roots", {})
    existing = roots.get(storage.private)
    token = existing or uuid4().hex
    with mutation_lock(lock, timeout_s=2):
        physical, placement = storage._placement()
        active = {key: record for key, record in read(path, {}).items() if _process_matches(record)}
        disk = volume(physical)
        others = sum(record["bytes"] for key, record in active.items()
                     if key != token and record["volume_id"] == disk["id"])
        quota = placement.get("quota_bytes")
        available = max(0, disk["free_bytes"] - MIN_FREE_BYTES - others)
        if quota is not None:
            available = min(available, max(0, quota - tree_bytes(physical) - others))
        if estimated_bytes > available:
            raise RecoveryCapacityError(estimated_bytes, available)
        previous = active.get(token)
        if not previous or estimated_bytes > previous["bytes"]:
            active[token] = {"pid": os.getpid(), "started": psutil.Process().create_time(),
                             "bytes": estimated_bytes, "volume_id": disk["id"]}
            atomic_write_json(path, active)
    _active.roots = {**roots, storage.private: token}
    try:
        yield
    finally:
        _active.roots = roots
        if existing is None:
            with mutation_lock(lock, timeout_s=2):
                active = read(path, {})
                active.pop(token, None)
                atomic_write_json(path, active)
