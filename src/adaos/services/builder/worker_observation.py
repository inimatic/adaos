"""Bounded observations of the existing per-session and per-task owners.

Neither the detached launch record nor the persisted task-local status alone
certifies the activity of a process. A settled nested task also does not imply
that Builder has finished orchestration, activation or publication.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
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
        return {"state": observe_process_owner(value).state, "launch_state": value["status"]}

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
        launch = _read_owner_record(
            state_dir / "builder" / "automation_workers" / session_id / "launch.json", project_launch,
        )
    if addressable(task_id, task_token):
        task = _read_owner_record(
            state_dir / "skill_factory" / "local_runs" / task_id / "runtime" / "state.json", project_task,
        )
    return {"session_launch": launch, "task_owner": task}
