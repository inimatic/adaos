from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Callable

from adaos.sdk import access
from adaos.sdk.data.context import use_current_skill
from adaos.sdk.data.projections import ProjectionSlot, get_projection_runtime

from .store import Store


_SKILL = "meeting_transcription_skill"
_QUEUE = ProjectionSlot("meeting_transcription.processing", min_interval_s=0.25, demand="always")
_log = logging.getLogger(__name__)
_lock = Lock()
_publishers: dict[Path, QueuePublisher] = {}


class QueuePublisher:
    def __init__(self, store: Store, snapshot: Callable[[Store], list[dict]]):
        self.store = store
        self.snapshot = snapshot
        self.addresses: set[str] = set()
        self.changed = Event()
        self.stopped = Event()
        self.thread = Thread(target=self._publish, daemon=True, name="meeting-queue-projection")
        store.on_commit = self.changed.set
        self.thread.start()

    def _publish(self) -> None:
        # A detached writer cannot signal this process's threading.Event.
        # Compare data_version on one idle connection, without a read transaction.
        with closing(sqlite3.connect(self.store.database, isolation_level=None)) as observer:
            self._observe(observer)

    def _observe(self, observer) -> None:
        failures = set()
        read_failed = False
        version = None
        while not self.stopped.is_set():
            signalled = self.changed.wait(timeout=1)
            self.changed.clear()
            if self.stopped.is_set():
                break
            with _lock:
                addresses = tuple(self.addresses)
            try:
                current = observer.execute("PRAGMA data_version").fetchone()[0]
                if not signalled and version == current and not read_failed and not failures:
                    continue
                version = current
                items = self.snapshot(self.store)
                with use_current_skill(_SKILL):
                    runtime = get_projection_runtime(_SKILL)
                    for address in addresses:
                        observation = runtime.set_if_changed_sync(_QUEUE, {"items": items}, webspace_id=address)
                        if observation.written or observation.reason == "unchanged":
                            failures.discard(address)
                        elif observation.error and address not in failures:
                            _log.warning("Could not publish meeting queue to %s: %s", address, observation.error)
                            failures.add(address)
                read_failed = False
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                if not read_failed:
                    _log.exception("Could not observe meeting queue")
                    read_failed = True
            self.stopped.wait(0.25)


def observe_queue(store: Store, snapshot: Callable[[Store], list[dict]]) -> None:
    address = str((access.invocation() or {}).get("webspace_id") or "")
    if not address or access.caller() is None:
        return
    with _lock:
        publisher = _publishers.get(store.root)
        if publisher is None:
            publisher = QueuePublisher(store, snapshot)
            _publishers[store.root] = publisher
        publisher.addresses.add(address)
        publisher.changed.set()


def stop_observing(root: Path, timeout: float) -> bool:
    with _lock:
        publisher = _publishers.get(root)
        if publisher is None:
            return True
        publisher.store.on_commit = None
        publisher.stopped.set()
        publisher.changed.set()
    publisher.thread.join(timeout=timeout)
    if publisher.thread.is_alive():
        return False
    with _lock:
        if _publishers.get(root) is publisher:
            del _publishers[root]
    return True
