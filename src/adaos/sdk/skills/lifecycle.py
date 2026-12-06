"""Cooperative shutdown for an owned service process using its private stdin pipe."""
from __future__ import annotations

import os
import threading


__all__ = ["supervisor_stop_event"]

_lock = threading.Lock()
_owner: tuple[int, threading.Event] | None = None


def supervisor_stop_event() -> threading.Event:
    """Set on supervisor stop or loss. The service owns checkpointing and exit."""
    global _owner
    if os.environ.get("ADAOS_SERVICE_STOP_CHANNEL") != "stdin-eof-v1":
        raise RuntimeError("The supervised service must declare service.stop_channel: stdin-eof-v1")
    with _lock:
        if _owner is not None and _owner[0] == os.getpid():
            return _owner[1]
        stopped = threading.Event()

        def watch():
            try:
                # This channel carries no commands or untrusted payload. Only EOF has meaning.
                while os.read(0, 1):
                    pass
            finally:
                stopped.set()

        threading.Thread(target=watch, name="adaos-service-stop", daemon=True).start()
        _owner = (os.getpid(), stopped)
        return stopped
