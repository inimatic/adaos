"""Supervisor-owned process group for the independent realtime workers.

The launcher, not a Core slot or one worker, owns the process group.
An abnormal primary transport exit can be recovered without destroying the
RTC peer worker; an intentional primary shutdown retires the entire group.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from adaos.services.runtime_paths import current_base_dir


def _child_lifetime_options() -> dict:
    """Bind children to this launcher, including an ungraceful parent exit."""
    if os.name == "nt":
        # Use the native Windows Job Object (no optional pywin32 dependency).
        # Assign the launcher before spawning any child, so there is no race
        # between creation and containment. The non-inherited job handle lives
        # until this process exits; KILL_ON_JOB_CLOSE also handles TerminateProcess.
        import ctypes
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IOCounters(ctypes.Structure):
            _fields_ = [
                (name, ctypes.c_ulonglong)
                for name in (
                    "ReadOperationCount",
                    "WriteOperationCount",
                    "OtherOperationCount",
                    "ReadTransferCount",
                    "WriteTransferCount",
                    "OtherTransferCount",
                )
            ]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimits),
                ("IoInfo", IOCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel.SetInformationJobObject.restype = wintypes.BOOL
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        job = kernel.CreateJobObjectW(None, None)
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
        if not job or not kernel.SetInformationJobObject(
            job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            raise OSError("sidecar process containment unavailable")
        if not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
            raise OSError("sidecar process containment admission failed")
        # Deliberately use the OS handle lifetime, not a Python context manager:
        # closing it before exit would kill this launcher too.
        return {}
    if sys.platform.startswith("linux"):
        import ctypes

        parent = os.getpid()
        libc = ctypes.CDLL(None, use_errno=True)

        def bind_parent():
            if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0 or os.getppid() != parent:
                os._exit(75)

        # This launcher is intentionally single-threaded before subprocess
        # creation. The child immediately binds its lifetime and execs.
        return {"preexec_fn": bind_parent}
    raise RuntimeError("sidecar companion lifecycle requires Windows or Linux")


def _write_control_secret(path: Path, *, generation: str, token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / ("rtc-control-" + uuid.uuid4().hex + ".next")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(
                {"generation": generation, "token": token},
                handle,
                separators=(",", ":"),
            )
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def _stop(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    with contextlib.suppress(OSError):
        process.terminate()
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            process.wait(timeout=2)


def main(command: list[str]) -> int:
    if not command:
        raise ValueError("sidecar_main_command_required")
    env = os.environ.copy()
    child_options = _child_lifetime_options()
    generation = uuid.uuid4().hex
    env["ADAOS_REALTIME_LAUNCH_GENERATION"] = generation
    token = secrets.token_urlsafe(48)
    state_dir = current_base_dir() / "state" / "realtime"
    path = state_dir / "rtc-control.json"
    rtc_enabled = str(env.get("ADAOS_REALTIME_RTC_OWNER") or "").lower() == "sidecar"
    root_route_enabled = str(env.get("ADAOS_REALTIME_ROOT_ROUTE_V1") or "") == "1"
    workers = {}
    if rtc_enabled:
        _write_control_secret(path, generation=generation, token=token)
        workers["rtc"] = (
            "adaos.services.realtime_rtc",
            {**env, "ADAOS_REALTIME_RTC_CONTROL_TOKEN": token},
        )
    if root_route_enabled:
        workers["root_route"] = ("adaos.services.realtime_root_route", env)
    stopping = False

    def on_signal(_number, _frame):
        nonlocal stopping
        stopping = True

    for signal_name in ("SIGINT", "SIGTERM"):
        signal.signal(getattr(signal, signal_name), on_signal)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, on_signal)
    primary = None
    children: dict[str, subprocess.Popen] = {}
    delays = {name: 1.0 for name in workers}
    next_start = {name: 0.0 for name in workers}
    started = {name: 0.0 for name in workers}
    primary_recovery_started: float | None = None
    primary_restart_at = 0.0
    primary_failures = 0
    primary_started = 0.0
    last_observation = 0.0

    def observe():
        from adaos.services.artifact_pipeline.storage import atomic_write_json

        atomic_write_json(
            state_dir / "launcher.json",
            {
                "schema": "adaos.realtime.launcher.v1",
                "pid": os.getpid(),
                "launch_generation": generation,
                "observed_at": time.time(),
                "primary_pid": primary.pid
                if primary is not None and primary.poll() is None
                else None,
                "primary_recovery_started_at": primary_recovery_started,
                "workers": {
                    name: child.pid
                    for name, child in children.items()
                    if child.poll() is None
                },
            },
        )

    try:
        while not stopping:
            now = time.monotonic()
            if primary is not None and primary.poll() is not None:
                code = int(primary.returncode)
                if code == 0:
                    return 0  # explicit primary shutdown retires this group
                primary_failures = (
                    1 if now - primary_started >= 30 else primary_failures + 1
                )
                if primary_failures >= 4:
                    return code
                primary = None
                primary_recovery_started = primary_recovery_started or time.time()
                primary_restart_at = now + min(4.0, 2 ** (primary_failures - 1))
            if primary is None and now >= primary_restart_at:
                primary = subprocess.Popen(
                    command, env=env, stdin=subprocess.DEVNULL, **child_options
                )
                primary_started = now
            if (
                primary is not None
                and primary.poll() is None
                and now - primary_started >= 5.0
            ):
                primary_recovery_started = None
            for name, (module, worker_env) in workers.items():
                child = children.get(name)
                if child is not None and child.poll() is not None:
                    delays[name] = (
                        1.0
                        if now - started[name] > 30.0
                        else min(delays[name] * 2, 30.0)
                    )
                    next_start[name] = now + delays[name]
                    children.pop(name, None)
                if name not in children and now >= next_start[name]:
                    try:
                        children[name] = subprocess.Popen(
                            [sys.executable, "-m", module],
                            env=worker_env,
                            stdin=subprocess.DEVNULL,
                            **child_options,
                        )
                        started[name] = now
                    except OSError:
                        next_start[name] = now + delays[name]
                        delays[name] = min(delays[name] * 2, 30.0)
            if now - last_observation >= 1.0:
                observe()
                last_observation = now
            time.sleep(0.25)
        return int(primary.poll() or 0) if primary is not None else 0
    finally:
        for child in children.values():
            _stop(child)
        _stop(primary)
        try:
            # Do not remove another launcher's subsequently installed secret.
            value = json.loads(path.read_text(encoding="utf-8"))
            if rtc_enabled and value.get("generation") == generation:
                path.unlink()
        except (OSError, ValueError, AttributeError):
            pass


if __name__ == "__main__":
    from adaos.services.process_resource_policy import ensure_protected_process_priority

    ensure_protected_process_priority("sidecar_companion")
    raise SystemExit(main(sys.argv[1:]))
