"""Bounded observations of Core startup and Application navigation preparation.

This is not runtime authority or a liveness lease. A phase marker never
extends the absolute startup deadline, nor admits traffic to a writer.
"""
from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
import sys
import time
from typing import Any

_SCHEMA = "adaos.runtime.boot-progress.v1"
_PHASES = {"entrypoint", "context", "api_start", "boot_sequence", "ready", "failed", "cancelled"}
_REGISTRY_SCHEMA = "adaos.runtime.application-registry-preparation.v1"
_REGISTRY_FILE = "application-registry-preparation.json"
_REGISTRY_PHASES = {"preparing", "ready", "deferred", "failed", "cancelled"}
_RETRYABLE_REGISTRY_REASONS = {
    "authority_changed_during_rebuild", "installation_source_changed_during_rebuild",
    "selection_authority_unavailable", "external_definition_changed_during_recovery",
}
_MAX_OBSERVATION_BYTES = 4096


def _read_observation(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_OBSERVATION_BYTES + 1)
        if len(raw) <= _MAX_OBSERVATION_BYTES:
            value = json.loads(raw)
            if isinstance(value, dict):
                return value
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _managed_runtime() -> tuple[Path, str, str] | None:
    instance = str(os.getenv("ADAOS_RUNTIME_INSTANCE_ID") or "").strip()
    base = str(os.getenv("ADAOS_BASE_DIR") or "").strip()
    role = str(os.getenv("ADAOS_RUNTIME_TRANSITION_ROLE") or "active").strip().lower()
    if (not instance or not base or role not in {"active", "candidate"}
            or str(os.getenv("ADAOS_SUPERVISOR_ENABLED") or "").lower() not in {"1", "true", "yes", "on"}):
        return None
    return Path(base).expanduser() / "state", instance, role


def _write_observation(path: Path, value: dict[str, Any]) -> None:
    launcher_pid = _runtime_launcher_pid()
    if launcher_pid is not None:
        value["launcher_pid"] = launcher_pid
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(value), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        # The supervisor still knows when the process was launched. This
        # diagnostic write must never make boot depend on its state volume.
        pass
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _runtime_launcher_pid() -> int | None:
    # A Windows virtual environment uses a launcher process feeding the same
    # command line to the actual Python interpreter. Supervisor owns the launcher.
    return os.getppid() if os.name == "nt" and sys.prefix != sys.base_prefix else None


def _matches_managed_process(value: Mapping[str, Any], managed_pid: int | None) -> bool:
    pid, launcher_pid = value.get("pid"), value.get("launcher_pid")
    return type(pid) is int and pid > 0 and (
        managed_pid is None or pid == managed_pid
        or (type(launcher_pid) is int and launcher_pid == managed_pid)
    )


def publish_runtime_boot_phase(phase: str) -> None:
    runtime = _managed_runtime()
    if runtime is None or phase not in _PHASES:
        return
    state_dir, instance, role = runtime
    path = state_dir / "supervisor" / f"boot-progress-{role}.json"
    pid = os.getpid()
    observed_at = time.time()
    previous = _read_observation(path)
    phases = previous.get("phases") if (
        previous.get("schema") == _SCHEMA and previous.get("runtime_instance_id") == instance
        and previous.get("transition_role") == role and previous.get("pid") == pid
    ) else None
    history = {}
    if isinstance(phases, dict):
        history = {key: at for key, at in phases.items() if key in _PHASES and _valid_timestamp(at, 0, observed_at)}
    history.setdefault(phase, observed_at)
    _write_observation(path, {
        "schema": _SCHEMA, "runtime_instance_id": instance, "transition_role": role,
        "pid": pid, "phase": phase, "observed_at": observed_at, "phases": history,
    })


def _valid_timestamp(value: Any, earliest: float, latest: float) -> bool:
    return type(value) in (int, float) and earliest <= value <= latest


def read_runtime_boot_progress(state_dir: Path, *, instance: str | None,
                               role: str = "active", start_at: float | None,
                               pid: int | None = None, include_history: bool = False) -> dict[str, Any] | None:
    if (not instance or not _valid_timestamp(start_at, 0, time.time() + 1)
            or role not in {"active", "candidate"}):
        return None
    value = _read_observation(state_dir / "supervisor" / f"boot-progress-{role}.json")
    observed = value.get("observed_at")
    phase = value.get("phase")
    if (value.get("schema") != _SCHEMA or value.get("runtime_instance_id") != instance
            or value.get("transition_role") != role or not isinstance(phase, str) or phase not in _PHASES
            or not _matches_managed_process(value, pid)
            or not _valid_timestamp(observed, start_at - 2, time.time() + 1)):
        return None
    result = {key: value[key] for key in ("phase", "observed_at", "pid")}
    phases = value.get("phases")
    if include_history and isinstance(phases, dict):
        result["phases"] = {key: at for key, at in phases.items() if key in _PHASES
                            and _valid_timestamp(at, start_at - 2, observed)}
    return result


@contextmanager
def observe_application_registry_preparation(state_dir: Path) -> Iterator[None]:
    """Record one navigation rebuild held by the native Application writer."""
    runtime = _managed_runtime()
    if runtime is None or runtime[2] != "active":
        yield
        return
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized

    managed_state, instance, _ = runtime
    try:
        same_state = state_dir.resolve() == managed_state.resolve()
    except (OSError, RuntimeError):
        same_state = False
    if not same_state or not runtime_shared_state_write_authorized():
        yield
        return

    path = managed_state / "supervisor" / _REGISTRY_FILE
    started_at = time.time()

    def publish(phase: str) -> None:
        _write_observation(path, {
            "schema": _REGISTRY_SCHEMA, "runtime_instance_id": instance, "transition_role": "active",
            "pid": os.getpid(), "phase": phase, "started_at": started_at, "observed_at": time.time(),
        })

    publish("preparing")
    try:
        yield
    except Exception as exc:
        reason = getattr(exc, "reason_code", None)
        if reason == "rebuild_cancelled":
            publish("cancelled")
        elif isinstance(reason, str) and reason in _RETRYABLE_REGISTRY_REASONS:
            publish("deferred")
        else:
            publish("failed")
        raise
    else:
        publish("ready")


def read_application_registry_preparation(state_dir: Path, *, instance: str | None, start_at: float | None,
                                          pid: int | None) -> dict[str, Any] | None:
    now = time.time()
    if not instance or not _valid_timestamp(start_at, 0, now + 1) or type(pid) is not int or pid <= 0:
        return None
    value = _read_observation(state_dir / "supervisor" / _REGISTRY_FILE)
    started, observed = value.get("started_at"), value.get("observed_at")
    phase = value.get("phase")
    if (value.get("schema") != _REGISTRY_SCHEMA or value.get("runtime_instance_id") != instance
            or value.get("transition_role") != "active" or not _matches_managed_process(value, pid)
            or not isinstance(phase, str) or phase not in _REGISTRY_PHASES
            or not _valid_timestamp(observed, start_at - 2, now + 1)
            or not _valid_timestamp(started, start_at - 2, observed)):
        return None
    return {key: value[key] for key in ("phase", "started_at", "observed_at")}


def read_active_runtime_preparation(state_dir: Path, runtime: Mapping[str, Any], *,
                                    include_history: bool = False) -> dict[str, Any] | None:
    """Project diagnostic observations for the active managed process."""
    instance, pid, start_at = runtime.get("runtime_instance_id"), runtime.get("managed_pid"), runtime.get("last_start_at")
    if (runtime.get("transition_role") != "active" or runtime.get("managed_alive") is not True
            or runtime.get("stopping") is True or runtime.get("desired_running") is not True
            or not isinstance(instance, str) or not instance or type(pid) is not int or pid <= 0):
        return None
    result: dict[str, Any] = {"instance_id": instance}
    boot = read_runtime_boot_progress(state_dir, instance=instance, start_at=start_at, pid=pid,
                                      include_history=include_history)
    if boot is not None:
        result["core"] = {key: boot[key] for key in ("phase", "observed_at")}
        if include_history and boot.get("phases"):
            result["core"]["phases"] = boot["phases"]
    registry = read_application_registry_preparation(state_dir, instance=instance, start_at=start_at, pid=pid)
    if registry is not None:
        result["application_registry"] = registry
    return result if len(result) > 1 else None
