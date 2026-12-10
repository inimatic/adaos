"""Bounded, non-authoritative diagnostic work, separate from control lanes.

Only plain evidence may be submitted here. This is deliberately not a durable
work queue or a place to move live Yjs objects, permissions, or application
effects. A slow evidence renderer may coalesce/drop diagnostic observations;
it must never make a producer wait for its I/O or CPU work.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
import logging
import threading
from typing import Any


_LOG = logging.getLogger("adaos.diagnostic_work")


class DiagnosticWorkLane:
    def __init__(self, name: str, *, max_pending: int = 4) -> None:
        self._condition = threading.Condition()
        self._pending: OrderedDict[str, tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any]]] = OrderedDict()
        self._max_pending = max(1, int(max_pending))
        self._closed = False
        self._started = False
        self._running = False
        self._coalesced = 0
        self._dropped = 0
        self._completed = 0
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def submit(self, key: str, callback: Callable[..., Any], /, *args: Any, **kwargs: Any) -> bool:
        with self._condition:
            if self._closed:
                return False
            if key in self._pending:
                self._coalesced += 1
            elif len(self._pending) >= self._max_pending:
                self._dropped += 1
                return False
            self._pending[key] = (callback, args, kwargs)
            if not self._started:
                self._started = True
                self._thread.start()
            self._condition.notify()
        return True

    def snapshot(self) -> dict[str, Any]:
        with self._condition:
            return {
                "pending": len(self._pending), "running": self._running,
                "capacity": self._max_pending, "coalesced_total": self._coalesced,
                "dropped_total": self._dropped, "completed_total": self._completed,
                "closed": self._closed,
            }

    def close(self, *, timeout: float = 0.0) -> bool:
        """Stop admission; let the bounded outstanding evidence finish."""
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        if self._started and threading.get_ident() != self._thread.ident:
            self._thread.join(timeout=max(0.0, float(timeout)))
        return not self._thread.is_alive()

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or bool(self._pending))
                if not self._pending:
                    return
                _, (callback, args, kwargs) = self._pending.popitem(last=False)
                self._running = True
            try:
                callback(*args, **kwargs)
            except Exception:
                _LOG.debug("diagnostic evidence work failed", exc_info=True)
            finally:
                with self._condition:
                    self._running = False
                    self._completed += 1
