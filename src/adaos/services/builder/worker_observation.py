"""Bounded observations of the existing per-session and per-task owners.

Neither the detached launch record nor the persisted task-local status alone
certifies the activity of a process. A settled nested task also does not imply
that Builder has finished orchestration, activation or publication.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import math
from pathlib import Path
from typing import Any, Callable

from adaos.services.artifact_pipeline.storage import atomic_json_file_identity
from adaos.services.process_owner import observe_process_owner


WORKER_OBSERVATION_STATES = (
    "live", "exited", "replaced", "unavailable", "unqualified",
    "not_observed", "changing", "settled",
)
LAUNCH_STATES = ("starting", "booting", "ready", "failed")
LOCAL_TASK_STATES = ("in_progress", "completed", "cancelled", "failed")
_RECORD_MAX_BYTES = 64 * 1024


def _read_owner_record(path: Path, project: Callable[[Mapping[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    for _ in range(2):
        try:
            before = atomic_json_file_identity(path)
        except FileNotFoundError:
            return {"state": "not_observed"}
        except OSError:
            return {"state": "unavailable"}
        try:
            if before[-1] > _RECORD_MAX_BYTES:
                raise ValueError("owner record too large")
            with path.open("rb") as stream:
                raw = stream.read(_RECORD_MAX_BYTES + 1)
            if len(raw) > _RECORD_MAX_BYTES:
                raise ValueError("owner record too large")
            value = json.loads(raw)
            result = project(value) if isinstance(value, Mapping) else {"state": "unqualified"}
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            result = {"state": "unavailable"}
        try:
            if before == atomic_json_file_identity(path):
                return result
        except OSError:
            pass
    return {"state": "changing"}


def observe_builder_workers(state_dir: Path, session_id: str, task_id: str) -> dict[str, Any]:
    """Exact addresses only; no DEV discovery, process search or owner writes."""
    from adaos.services.builder.automation import _safe_token as session_token
    from adaos.services.skill_factory_worker import LOCAL_SESSION_SCHEMA, _safe_token as task_token

    def addressable(value: str, normalize: Callable[..., str]) -> bool:
        return bool(isinstance(value, str) and 0 < len(value) <= 256 and normalize(value, fallback="") == value)

    def project_launch(value: Mapping[str, Any]) -> dict[str, Any]:
        if (value.get("schema") != "adaos.builder.automation_worker_launch.v1"
                or value.get("session_id") != session_id or value.get("status") not in LAUNCH_STATES):
            return {"state": "unqualified"}
        launch_state = value["status"]
        worker_pid = value.get("worker_pid")
        create_time = value.get("worker_create_time")
        identity = value.get("core_identity")
        if (launch_state == "booting" and type(worker_pid) is int and worker_pid > 0
                and type(create_time) is float and math.isfinite(create_time) and create_time > 0
                and isinstance(identity, Mapping) and identity):
            def project_ready(ready: Mapping[str, Any]) -> dict[str, Any]:
                if (ready.get("schema") == "adaos.builder.automation_worker_ready.v1"
                        and ready.get("status") == "ready" and ready.get("session_id") == session_id
                        and ready.get("pid") == worker_pid and ready.get("create_time") == create_time
                        and ready.get("core_identity") == identity):
                    return {"launch_state": "ready"}
                return {}

            # A ready handshake records this worker's phase. The launcher's
            # current liveness still comes from its own process instance.
            launch_state = _read_owner_record(worker_root / "ready.json", project_ready).get("launch_state", launch_state)
        return {"state": observe_process_owner(value).state, "launch_state": launch_state}

    def project_task(value: Mapping[str, Any]) -> dict[str, Any]:
        if (value.get("schema") != LOCAL_SESSION_SCHEMA
                or value.get("task_id") not in (None, task_id)
                or value.get("status") not in LOCAL_TASK_STATES):
            return {"state": "unqualified"}
        status = value["status"]
        return {"state": "settled" if status != "in_progress" else observe_process_owner(value.get("owner")).state,
                "task_state": status}

    launch = {"state": "unqualified"}
    task = {"state": "unqualified"}
    if addressable(session_id, session_token):
        worker_root = state_dir / "builder" / "automation_workers" / session_id
        launch = _read_owner_record(worker_root / "launch.json", project_launch)
    if addressable(task_id, task_token):
        task = _read_owner_record(
            state_dir / "skill_factory" / "local_runs" / task_id / "runtime" / "state.json", project_task,
        )
    return {"session_launch": launch, "task_owner": task}
