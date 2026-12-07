"""Node-local shared admission for Core and detached deferrable workers.

The active Core publishes only an ephemeral resource observation. OS-held
slots survive the loss of any individual launcher and are released by the
kernel when their actual worker exits. No persisted PID counter can leak a
permit or let a replacement Core forget an already running workload.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Any, BinaryIO

import psutil
from adaos.services.mutation_lock import mutation_lock


_FRESH_SECONDS = 4.0


def observation_path(state_dir: Path) -> Path:
    return Path(state_dir) / "runtime-admission" / "observation.json"


def _supervisor_owns_instance(state_dir: Path, instance: str, *, ready: bool = False) -> bool:
    try:
        value = json.loads((Path(state_dir) / "supervisor/runtime.json").read_text(encoding="utf-8"))
        if value.get("runtime_instance_id") != instance:
            return False
        if not ready:
            return True
        if (Path(state_dir) / "supervisor/operator-stop.json").exists():
            return False
        if not (value.get("desired_running") and value.get("managed_alive")
                and not value.get("stopping") and value.get("runtime_state") == "ready"):
            return False
        sidecar = value.get("sidecar") or {}
        process = sidecar.get("process") or {}
        # Preserve recovery capacity when the required local transport is
        # replacing its listener. An intentional disabled profile and a WAN
        # outage alone are not reasons to freeze healthy local work forever.
        return not sidecar.get("enabled") or bool(process.get("managed_alive") and process.get("listener_running"))
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def publish_observation(state_dir: Path, *, state: str, limit: int,
                        runtime_instance_id: str, creation_time: float, supervised: bool = False) -> bool:
    path = observation_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".observation-{os.getpid()}.json")
    payload = {"schema": "adaos.runtime_shared_admission.v1", "state": state,
               "limit": limit, "runtime_instance_id": runtime_instance_id,
               "pid": os.getpid(), "create_time": creation_time,
               "observed_monotonic": time.monotonic(), "supervised": supervised}
    # This is a renewable observation, not a durable task or authorization
    # journal. The sampler never fsyncs or waits for a busy disk here.
    with mutation_lock(path.parent / "observation.lock", timeout_s=0.1):
        if supervised and not _supervisor_owns_instance(state_dir, runtime_instance_id):
            return False
        if supervised and state == "normal" and not _supervisor_owns_instance(
                state_dir, runtime_instance_id, ready=True):
            payload["state"] = "node_not_ready"
        try:
            temporary.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return True


def _read_ready_observation(state_dir: Path, *, require_supervisor: bool = False,
                            expected_instance: str | None = None) -> dict[str, Any] | None:
    try:
        value = json.loads(observation_path(state_dir).read_text(encoding="utf-8"))
        age = time.monotonic() - float(value["observed_monotonic"])
        if (value["schema"] != "adaos.runtime_shared_admission.v1"
                or value["state"] != "normal" or not 0 <= age <= _FRESH_SECONDS
                or value["limit"] not in (1, 2) or not value["runtime_instance_id"]):
            return None
        if (require_supervisor and value.get("supervised") is not True
                or expected_instance is not None and value["runtime_instance_id"] != expected_instance):
            return None
        if value.get("supervised") and not _supervisor_owns_instance(
                state_dir, value["runtime_instance_id"], ready=True):
            return None
        owner = psutil.Process(int(value["pid"]))
        if (not owner.is_running() or owner.status() == psutil.STATUS_ZOMBIE
                or abs(owner.create_time() - float(value["create_time"])) > 0.001):
            return None
        return value
    except (OSError, ValueError, KeyError, TypeError, psutil.Error):
        return None


def _try_lock(path: Path) -> BinaryIO | None:
    handle = None
    try:
        handle = path.open("a+b")
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError:
        if handle is not None:
            handle.close()
        return None


class SharedWorkLease:
    def __init__(self, handles: list[BinaryIO]) -> None:
        self._handles = handles

    def release(self) -> None:
        handles, self._handles = self._handles, []
        # Closing a handle releases this exact OS-owned slot; no caller can
        # remove a lock file, release another worker, or recycle its PID.
        for handle in handles:
            handle.close()


def try_acquire_shared_work(state_dir: Path, *, require_supervisor: bool = False,
                            expected_instance: str | None = None) -> SharedWorkLease | None:
    ready = _read_ready_observation(state_dir, require_supervisor=require_supervisor,
                                    expected_instance=expected_instance)
    if ready is None:
        return None
    root = observation_path(state_dir).parent
    handles = []
    for index in range(2):
        handle = _try_lock(root / f"slot-{index}.lock")
        if handle is not None:
            handles.append(handle)
            if ready["limit"] == 2:
                break
    lease = SharedWorkLease(handles)
    # A limit of one reserves both slots. An already admitted worker from
    # the former limit of two may finish, but cannot be overlapped by new work.
    required = 2 if ready["limit"] == 1 else 1
    current = _read_ready_observation(state_dir, require_supervisor=require_supervisor,
                                      expected_instance=expected_instance)
    if (len(handles) != required or current is None
            or current["runtime_instance_id"] != ready["runtime_instance_id"]
            or current["limit"] != ready["limit"]):
        lease.release()
        return None
    return lease
