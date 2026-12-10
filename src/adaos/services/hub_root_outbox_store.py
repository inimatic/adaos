from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from adaos.services.artifact_pipeline.storage import atomic_write_json, read_atomic_json
from adaos.services.runtime_paths import current_state_dir

_LOCK = threading.RLock()
OutboxItem = tuple[str, bytes, dict[str, Any] | None]


def _base_state_dir() -> Path:
    return current_state_dir()


def _outbox_root() -> Path:
    root = _base_state_dir() / "hub_root_outboxes"
    root.mkdir(parents=True, exist_ok=True)
    return root


def outbox_store_path(name: str) -> Path:
    key = str(name or "").strip().lower() or "default"
    return _outbox_root() / f"{key}.json"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    atomic_write_json(path, payload)


def load_outbox_items(name: str) -> deque[tuple[str, bytes, dict[str, Any] | None]]:
    path = outbox_store_path(name)
    with _LOCK:
        try:
            payload = read_atomic_json(path)
        except FileNotFoundError:
            return deque()
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise ValueError("outbox_store_corrupt: explicit recovery required") from exc
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ValueError("outbox_store_corrupt: items must be a list")
    result: deque[tuple[str, bytes, dict[str, Any] | None]] = deque()
    for raw in items:
        if not isinstance(raw, dict):
            raise ValueError("outbox_store_corrupt: invalid item")
        subject = str(raw.get("subject") or "").strip()
        data_b64 = raw.get("data_b64")
        if not subject or not isinstance(data_b64, str):
            raise ValueError("outbox_store_corrupt: missing subject or payload")
        try:
            data = base64.b64decode(data_b64.encode("ascii"), validate=True)
        except Exception:
            raise ValueError("outbox_store_corrupt: invalid payload encoding") from None
        meta = raw.get("meta")
        if meta is not None and not isinstance(meta, dict):
            raise ValueError("outbox_store_corrupt: invalid metadata")
        result.append((subject, data, dict(meta) if isinstance(meta, dict) else None))
    return result


def save_outbox_items(name: str, items: Any) -> int:
    path = outbox_store_path(name)
    serialized: list[dict[str, Any]] = []
    for item in list(items or []):
        if not isinstance(item, tuple):
            raise ValueError("outbox item must be a tuple")
        if len(item) < 2:
            raise ValueError("outbox item must contain subject and payload")
        subject = str(item[0] or "").strip()
        data = bytes(item[1] or b"")
        meta = item[2] if len(item) >= 3 and isinstance(item[2], dict) else None
        if not subject:
            raise ValueError("outbox subject is required")
        serialized.append(
            {
                "subject": subject,
                "data_b64": base64.b64encode(data).decode("ascii"),
                "meta": dict(meta) if isinstance(meta, dict) else None,
            }
        )
    payload = {"items": serialized, "updated_at": time.time()}
    with _LOCK:
        # A failed startup read must never turn retained messages into an empty
        # queue on the next save. Preserve corrupt bytes for explicit recovery.
        load_outbox_items(name)
        _write_json(path, payload)
    return len(serialized)


class AsyncOutboxSnapshotWriter:
    """Single owner-loop queue, with one ordered, durable disk writer.

    The queue and generation counters belong to the calling asyncio loop.
    Only plain immutable snapshots cross into the worker. Concurrent producers
    coalesce into the latest generation; cancellation of a waiter cannot allow
    a newer write to overtake an in-progress atomic replacement.
    """

    def __init__(self, name: str, *, authorized: Callable[[], bool]) -> None:
        self.name = name
        self.items: deque[OutboxItem] = deque()
        self.path: Path | None = None
        self.persisted_size = 0
        self.last_error: str | None = None
        self._authorized = authorized
        self._loop = asyncio.get_running_loop()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"adaos-outbox-{name}")
        self._revision = 0
        self._persisted_revision = 0
        self._persisted_items: tuple[OutboxItem, ...] = ()
        self._progress = asyncio.Event()
        self._writer: asyncio.Task[None] | None = None
        self._closed = False

    @classmethod
    async def open(cls, name: str, *, authorized: Callable[[], bool]) -> AsyncOutboxSnapshotWriter:
        result = cls(name, authorized=authorized)
        try:
            result.path, result.items = await result._loop.run_in_executor(result._executor, result._load)
            result.persisted_size = len(result.items)
            result._persisted_items = tuple(result.items)
        except asyncio.CancelledError:
            result._executor.shutdown(wait=False)
            raise
        except Exception:
            result.last_error = "load_failed:explicit_recovery_required"
        return result

    def _load(self) -> tuple[Path, deque[OutboxItem]]:
        return outbox_store_path(self.name), load_outbox_items(self.name)

    @property
    def dirty(self) -> bool:
        return self._revision != self._persisted_revision

    def append(self, item: OutboxItem, *, max_size: int) -> int:
        if self._closed or not self._authorized():
            raise RuntimeError("outbox writer is not authorized")
        dropped = 0
        while max_size > 0 and len(self.items) >= max_size:
            self.items.popleft()
            dropped += 1
        self.items.append(item)
        self._revision += 1
        return dropped

    def acknowledge(self, batch: tuple[OutboxItem, ...]) -> None:
        # The overflow policy can evict an in-flight item while the transport
        # awaits I/O. Never remove its (possibly equal-valued) successor.
        for item in batch:
            if self.items and self.items[0] is item:
                self.items.popleft()
                self._revision += 1

    def durable_batch(self, limit: int) -> tuple[OutboxItem, ...]:
        durable = {id(item) for item in self._persisted_items}
        batch: list[OutboxItem] = []
        for item in self.items:
            if len(batch) >= limit or id(item) not in durable:
                break
            batch.append(item)
        return tuple(batch)

    def _save(self, snapshot: tuple[OutboxItem, ...]) -> int:
        if not self._authorized():
            raise RuntimeError("outbox writer lost shared-state authority")
        return save_outbox_items(self.name, snapshot)

    def _notify_progress(self) -> None:
        progress = self._progress
        self._progress = asyncio.Event()
        progress.set()

    async def _write_pending(self) -> None:
        try:
            while self.dirty:
                revision = self._revision
                snapshot = tuple(self.items)
                self.persisted_size = await self._loop.run_in_executor(self._executor, self._save, snapshot)
                self._persisted_revision = revision
                self._persisted_items = snapshot
                self.last_error = None
                self._notify_progress()
        except Exception:
            self.last_error = "persist_failed"
            raise
        finally:
            self._notify_progress()

    async def persist(self) -> None:
        # Wait only for the caller's generation, not for an arbitrarily busy
        # producer stream to become quiescent.
        target = self._revision
        while self._persisted_revision < target:
            if self._writer is None or self._writer.done():
                self._writer = self._loop.create_task(self._write_pending(), name=f"adaos-outbox-write-{self.name}")
                # A canceled last waiter must not turn a subsequent disk failure
                # into an unobserved Task exception.
                self._writer.add_done_callback(lambda task: None if task.cancelled() else task.exception())
            writer = self._writer
            await self._progress.wait()
            if writer.done() and self._persisted_revision < target:
                writer.result()

    async def close(self) -> None:
        self._closed = True
        try:
            await self.persist()
        finally:
            self._executor.shutdown(wait=False)


__all__ = [
    "AsyncOutboxSnapshotWriter",
    "OutboxItem",
    "load_outbox_items",
    "outbox_store_path",
    "save_outbox_items",
]
