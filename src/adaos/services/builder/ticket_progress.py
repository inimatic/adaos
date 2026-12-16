"""Addressed, passive observation of the work linked to one Development Ticket."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, TYPE_CHECKING

from adaos.services.runtime_paths import current_authority_state_dir

if TYPE_CHECKING:
    from adaos.services.development_tickets import DevelopmentTicketService


WORK_PROGRESS_SCHEMA = "adaos.development.ticket_work_progress.v1"
_OBSERVATION_STATES = ("no_work", "current", "retained", "superseded", "unavailable", "changing")
_STATUS_FIELDS = ("status", "phase", "error", "failure_stage", "updated_at")
_CURRENT_FLAGS = ("busy", "terminal", "retryable")
_PROGRESS_FIELDS = ("status", "message", "updated_at", "stage")
_RECOVERY_COMMANDS = ("recover_validated_result", "reconcile_checkpoint")


def _attempt(ticket: Mapping[str, Any]) -> Mapping[str, Any] | None:
    refs = ticket.get("builder_refs")
    if not isinstance(refs, list):
        return None
    return next((ref for ref in reversed(refs) if isinstance(ref, Mapping)
                 and isinstance(ref.get("automation_session_id"), str) and ref["automation_session_id"]
                 and isinstance(ref.get("automation_task_id"), str) and ref["automation_task_id"]), None)


def _text_fields(value: Mapping[str, Any], fields: tuple[str, ...]) -> dict[str, str]:
    return {key: value[key][:2048 if key in {"error", "message"} else 256]
            for key in fields if isinstance(value.get(key), str)}


def _project_attempt(value: Any, session_id: str, task_id: str, *, current: bool) -> dict[str, Any] | None:
    if (not isinstance(value, Mapping) or not value
            or value.get("session_id") not in (None, session_id)
            or value.get("task_id") not in (None, task_id)):
        return None
    result: dict[str, Any] = {"session_id": session_id, "task_id": task_id,
                              **_text_fields(value, _STATUS_FIELDS)}
    if current:
        result.update({key: value[key] for key in _CURRENT_FLAGS if type(value.get(key)) is bool})
    progress = value.get("progress")
    if isinstance(progress, Mapping) and progress.get("task_id") in (None, task_id):
        result["progress"] = {"task_id": task_id, **_text_fields(progress, _PROGRESS_FIELDS)}
    recovery = value.get("recovery")
    if isinstance(recovery, Mapping):
        details: dict[str, Any] = _text_fields(recovery, ("reason",))
        if current and recovery.get("preserved_task_id") == task_id:
            details["preserved_task_id"] = task_id
            if recovery.get("recovery_command") in _RECOVERY_COMMANDS:
                details["recovery_command"] = recovery["recovery_command"]
                details.update({key: recovery[key] for key in ("requires_user_action", "model_rerun_required")
                                if type(recovery.get(key)) is bool})
        if details:
            result["recovery"] = details
    return result


def _base(ticket: Mapping[str, Any], state: str, reason: str | None = None) -> dict[str, Any]:
    return {"ok": True, "schema": WORK_PROGRESS_SCHEMA, "ticket_id": ticket["ticket_id"],
            "revision": ticket.get("revision"), "status": ticket.get("status"),
            "observation_state": state, "automation": None,
            **({"reason": reason} if reason else {})}


def project_ticket_work_progress(state_dir: Path, ticket: Mapping[str, Any]) -> dict[str, Any]:
    """Observe persisted attempt state, optionally joined to native liveness.

    A retained/superseded attempt is historical evidence, never an actionable
    current recovery offer. Current actions still enter the owning command.
    """
    ref = _attempt(ticket)
    if ref is None:
        return _base(ticket, "no_work")
    session_id, task_id = ref["automation_session_id"], ref["automation_task_id"]
    result = _base(ticket, "unavailable", "invalid_automation_ref")
    result["attempt"] = {"session_id": session_id, "task_id": task_id}
    saved = _project_attempt(ref.get("automation"), session_id, task_id, current=False)
    parts = session_id.split(".", 2)
    if len(parts) == 3 and parts[0] == "automation" and parts[1] in {"scenario", "skill"}:
        from adaos.services.builder.automation import observe_saved_automation_status

        observed = observe_saved_automation_status(state_dir, parts[1], parts[2], review_permission=True)
        if observed.state == "current":
            automation = observed.payload["automation"]
            links = automation.get("links") or {}
            others = links.get("development_ticket_ids") if isinstance(links, Mapping) else None
            matches = (automation.get("session_id") == session_id and automation.get("task_id") == task_id
                       and isinstance(links, Mapping)
                       and (links.get("development_ticket_id") == ticket["ticket_id"]
                            or isinstance(others, (list, tuple)) and ticket["ticket_id"] in others))
            if matches:
                projected = _project_attempt(automation, session_id, task_id, current=True)
                workers = None
                if projected is not None and projected.get("busy") is True:
                    from adaos.services.builder.worker_observation import observe_builder_workers

                    workers = observe_builder_workers(state_dir, session_id, task_id)
                if workers is None or observed.source_is_current():
                    result.update(observation_state="current", automation=projected)
                    if workers is not None:
                        result["workers"] = workers
                    result.pop("reason", None)
                    return result
                result.update(observation_state="changing", reason="automation_session_changed")
            else:
                result.update(observation_state="superseded", reason="linked_attempt_not_current")
        elif observed.state == "changing":
            result.update(observation_state="changing", reason=observed.reason)
        else:
            result.update(observation_state="retained" if saved is not None else "unavailable", reason=observed.reason)
    result["automation"] = saved
    return result


def observe_ticket_work_progress(service: DevelopmentTicketService, ticket_id: str) -> dict[str, Any] | None:
    """One bounded joined observation of the native ticket and current worker."""
    state_dir = Path(service.state_dir or current_authority_state_dir())
    ticket = service.get_ticket(ticket_id)
    for _ in range(2):
        if ticket is None:
            return None
        result = project_ticket_work_progress(state_dir, ticket)
        revision = service.get_ticket_revision(ticket_id)
        if revision is None:
            return None
        # Every owner change to a ticket, including its attempt links,
        # advances this native revision. No second detail hydration is needed.
        if revision == ticket.get("revision"):
            return result
        ticket = service.get_ticket(ticket_id)
    if ticket is None:
        return None
    return _base(ticket, "changing", "ticket_changed_during_observation")


def work_progress_schema() -> dict[str, Any]:
    """One result shape for machine consumers; no private recovery payload."""
    from adaos.services.builder.worker_observation import WORKER_OBSERVATION_STATES, LAUNCH_STATES, LOCAL_TASK_STATES

    def object_schema(properties, required=()):
        return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}

    def strings(fields):
        return {key: {"type": "string", "maxLength": 2048 if key in {"error", "message"} else 256} for key in fields}

    identities = {key: {"type": "string"} for key in ("session_id", "task_id")}
    automation = object_schema({**identities, **strings(_STATUS_FIELDS),
        **{key: {"type": "boolean"} for key in _CURRENT_FLAGS},
        "progress": object_schema({"task_id": {"type": "string"}, **strings(_PROGRESS_FIELDS)}, ("task_id",)),
        "recovery": object_schema({**strings(("reason",)),
            "preserved_task_id": {"type": "string"}, "recovery_command": {"enum": list(_RECOVERY_COMMANDS)},
            "requires_user_action": {"type": "boolean"}, "model_rerun_required": {"type": "boolean"}}),
    }, ("session_id", "task_id"))
    worker_state = {"enum": list(WORKER_OBSERVATION_STATES)}
    workers = object_schema({
        "session_launch": object_schema({"state": worker_state, "launch_state": {"enum": list(LAUNCH_STATES)}}, ("state",)),
        "task_owner": object_schema({"state": worker_state, "task_state": {"enum": list(LOCAL_TASK_STATES)}}, ("state",)),
    }, ("session_launch", "task_owner"))
    return object_schema({
        "ok": {"const": True}, "schema": {"const": WORK_PROGRESS_SCHEMA},
        "ticket_id": {"type": "string"}, "revision": {"type": ["integer", "null"], "minimum": 1},
        "status": {"type": ["string", "null"]}, "observation_state": {"enum": list(_OBSERVATION_STATES)},
        "reason": {"type": "string"}, "automation": {"anyOf": [automation, {"type": "null"}]},
        "workers": workers,
        "attempt": object_schema(identities, ("session_id", "task_id")),
    }, ("ok", "schema", "ticket_id", "revision", "status", "observation_state", "automation"))
