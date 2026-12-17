"""Passive resource observations on the node hosting Core."""

from __future__ import annotations

import csv
import os
import shutil
import subprocess
import time
from threading import Lock
from typing import Any

import psutil


_gpu_lock = Lock()
_gpu_snapshot: tuple[float, list[dict[str, Any]] | None] = (0, None)
_cpu_lock = Lock()
_cpu_times = psutil.cpu_times()
_cpu_snapshot: tuple[float, dict[str, int | float]] = (0, {})


def cpu_capacity() -> dict[str, int | float]:
    global _cpu_snapshot, _cpu_times
    with _cpu_lock:
        now = time.monotonic()
        expires, snapshot = _cpu_snapshot
        if expires > now:
            return dict(snapshot)
        try:
            cores = len(psutil.Process().cpu_affinity())
        except (AttributeError, NotImplementedError, psutil.Error):
            cores = psutil.cpu_count() or 1
        observed = psutil.cpu_times()
        total = sum(observed) - sum(_cpu_times)
        # Linux includes guest counters in user and nice time.
        for field in ("guest", "guest_nice"):
            total -= getattr(observed, field, 0) - getattr(_cpu_times, field, 0)
        idle = observed.idle - _cpu_times.idle + getattr(observed, "iowait", 0) - getattr(_cpu_times, "iowait", 0)
        usage = 100 * (1 - idle / total) if total > 0 else float(snapshot.get("usage_percent", 0))
        _cpu_times = observed
        snapshot = {
            "logical_cores": cores,
            "usage_percent": min(100, max(0, round(usage, 1))),
            "available_memory_bytes": psutil.virtual_memory().available,
        }
        _cpu_snapshot = (now + 1, snapshot)
        return dict(snapshot)


def _query_gpu() -> list[dict[str, Any]] | None:
    executable = shutil.which("nvidia-smi")
    if executable is None:
        return None
    try:
        result = subprocess.run(
            [executable, "--query-gpu=index,name,memory.total,memory.used,utilization.gpu",
             "--format=csv,noheader,nounits"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=2, check=True,
            text=True, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    def number(value: str) -> int | None:
        return int(value) if value.isascii() and value.isdecimal() else None

    samples = []
    for row in csv.reader(result.stdout.splitlines(), skipinitialspace=True):
        if len(row) != 5:
            continue
        index, model, total, used, utilization = (value.strip() for value in row)
        if index.isdecimal() and model:
            samples.append({
                "id": f"nvidia:{index}", "model": model, "kind": "gpu",
                "memory_total_mib": number(total), "memory_used_mib": number(used),
                "usage_percent": number(utilization),
            })
    return samples


def gpu_observations() -> list[dict[str, Any]] | None:
    global _gpu_snapshot
    now = time.monotonic()
    with _gpu_lock:
        expires, samples = _gpu_snapshot
        if expires <= now:
            samples = _query_gpu()
            _gpu_snapshot = (time.monotonic() + 15, samples)
        return [dict(sample) for sample in samples] if samples is not None else None
