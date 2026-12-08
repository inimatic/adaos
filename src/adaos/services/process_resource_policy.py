"""OS resource baseline for the protected node control and transport processes.

Dedicated executors cannot protect a service scheduled below its background
work. Keep the service at the ordinary OS priority (never HIGH/REALTIME);
deferrable work belongs to the separate runtime work admission policy.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from typing import Any

import psutil

WINDOWS_TASK_PRIORITY = 4
LINUX_SERVICE_PRIORITY = ("Nice=0", "IOSchedulingClass=best-effort", "IOSchedulingPriority=4")
_LOG = logging.getLogger("adaos.runtime.resource_policy")


def protected_creationflags() -> int:
    """Explicit CPU baseline even when launched from a below-normal parent."""
    return int(getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0)) if os.name == "nt" else 0


def _windows_normal_memory_priority() -> int:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel.GetProcessInformation.restype = wintypes.BOOL
    kernel.SetProcessInformation.argtypes = kernel.GetProcessInformation.argtypes
    kernel.SetProcessInformation.restype = wintypes.BOOL
    handle = kernel.GetCurrentProcess()
    # ProcessMemoryPriority (0), MEMORY_PRIORITY_INFORMATION (ULONG).
    value = wintypes.ULONG()
    if not kernel.GetProcessInformation(handle, 0, ctypes.byref(value), ctypes.sizeof(value)):
        raise ctypes.WinError(ctypes.get_last_error())
    if value.value != 5:  # MEMORY_PRIORITY_NORMAL
        value.value = 5
        if not kernel.SetProcessInformation(handle, 0, ctypes.byref(value), ctypes.sizeof(value)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel.GetProcessInformation(handle, 0, ctypes.byref(value), ctypes.sizeof(value)):
            raise ctypes.WinError(ctypes.get_last_error())
    return int(value.value)


def ensure_protected_process_priority(role: str) -> dict[str, Any]:
    """Normalize only this dedicated service process; report denied changes.

    Task registration/systemd supply the baseline on every OS start. This
    additionally covers an explicit dev launch or restart from an old wrapper.
    Unprivileged Linux processes cannot necessarily undo an inherited positive
    nice value: report that fact instead of requiring elevated privileges.
    """
    observed: dict[str, Any] = {"role": role, "errors": []}
    errors = observed["errors"]
    if os.name == "nt":
        cpu_target = psutil.NORMAL_PRIORITY_CLASS
    else:
        cpu_target = 0
    proc = psutil.Process()
    try:
        if proc.nice() != cpu_target:
            proc.nice(cpu_target)
        observed["cpu_priority"] = int(proc.nice())
        if observed["cpu_priority"] != int(cpu_target):
            errors.append("cpu_priority_not_normal")
    except (OSError, psutil.Error) as exc:
        errors.append("cpu_priority:" + type(exc).__name__)

    if os.name == "nt":
        try:
            if proc.ionice() != psutil.IOPRIO_NORMAL:
                proc.ionice(psutil.IOPRIO_NORMAL)
            observed["io_priority"] = int(proc.ionice())
            if observed["io_priority"] != int(psutil.IOPRIO_NORMAL):
                errors.append("io_priority_not_normal")
        except (OSError, psutil.Error, AttributeError) as exc:
            errors.append("io_priority:" + type(exc).__name__)
        try:
            observed["memory_priority"] = _windows_normal_memory_priority()
            if observed["memory_priority"] != 5:
                errors.append("memory_priority_not_normal")
        except (OSError, AttributeError) as exc:
            errors.append("memory_priority:" + type(exc).__name__)
    elif sys.platform.startswith("linux"):
        try:
            current = proc.ionice()
            if current.ioclass != psutil.IOPRIO_CLASS_BE or current.value != 4:
                proc.ionice(psutil.IOPRIO_CLASS_BE, value=4)
            current = proc.ionice()
            observed["io_priority"] = (int(current.ioclass), int(current.value))
            if observed["io_priority"] != (int(psutil.IOPRIO_CLASS_BE), 4):
                errors.append("io_priority_not_normal")
        except (OSError, psutil.Error, AttributeError) as exc:
            errors.append("io_priority:" + type(exc).__name__)
    observed["ok"] = not errors
    if errors:
        _LOG.warning("protected process resource baseline incomplete: %s", observed)
    else:
        _LOG.info("protected process resource baseline: %s", observed)
    return observed
