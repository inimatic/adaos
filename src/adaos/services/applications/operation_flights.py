"""Coalesce concurrent work on one exact Application runtime identity."""

from __future__ import annotations

from contextlib import contextmanager
import threading


@contextmanager
def keyed_operation_flight(key, *, guard, entries):
    """Only active work and waiters own an entry; the map lock protects no I/O."""
    with guard:
        entry = entries.setdefault(key, [threading.RLock(), 0])
        entry[1] += 1
    try:
        with entry[0]:
            yield
    finally:
        with guard:
            entry[1] -= 1
            if entry[1] == 0 and entries.get(key) is entry:
                del entries[key]
