"""Read-only process-instance observation, distinct from work/effect authority."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import math
from typing import Any, Literal

import psutil


ProcessOwnerState = Literal["live", "exited", "replaced", "unavailable", "unqualified"]


@dataclass(frozen=True, slots=True)
class ProcessOwnerObservation:
    state: ProcessOwnerState
    process: psutil.Process | None = field(default=None, repr=False, compare=False)


def observe_process_owner(value: Any) -> ProcessOwnerObservation:
    """Check the native PID/create-time pair without granting work or recovery.

    A live process is not evidence that a domain operation is making progress.
    Missing identity and an unreadable OS observation are not proven exit.
    """
    if not isinstance(value, Mapping):
        return ProcessOwnerObservation("unqualified")
    try:
        pid = int(value.get("pid") or 0)
        expected = float(value.get("create_time"))
        if pid <= 0 or not math.isfinite(expected) or expected <= 0:
            return ProcessOwnerObservation("unqualified")
    except (ValueError, TypeError, OverflowError):
        return ProcessOwnerObservation("unqualified")
    try:
        process = psutil.Process(pid)
        if not abs(float(process.create_time()) - expected) <= 0.001:
            return ProcessOwnerObservation("replaced")
        if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
            return ProcessOwnerObservation("exited")
        return ProcessOwnerObservation("live", process)
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return ProcessOwnerObservation("exited")
    except (psutil.Error, OSError):
        return ProcessOwnerObservation("unavailable")
