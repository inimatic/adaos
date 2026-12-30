"""Bounded, read-only progress over the Core cutover journal; no data or effects."""
from __future__ import annotations

import os
import re
from collections import Counter
from datetime import datetime, timezone
from threading import Lock
from typing import Any, Mapping

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.application_operation_projection import operation_task_status
from .lifecycle_contract import INSTALL_ACCESS_REVIEW_MESSAGE, INSTALL_ACCESS_REVIEW_REASON
from .publication_readiness import (
    PublicationPreconditionFailed, STABLE_DATA_PREFLIGHT_FAILURES, STABLE_PREFLIGHT_CHECKS, TEST_QUALIFICATION_BLOCKERS,
)

_ACTIVE: Counter[tuple[str, str]] = Counter()
_LOCK = Lock()


def install_access_review_reason(operation: Mapping[str, Any]) -> str | None:
    if operation.get("status") != "succeeded":
        return None
    if operation.get("install_access_reason") == INSTALL_ACCESS_REVIEW_REASON:
        return INSTALL_ACCESS_REVIEW_REASON
    outcome = (operation.get("result") or {}).get("install_access")
    if (isinstance(outcome, Mapping) and outcome.get("status") == "review_required"
            and outcome.get("reason") == INSTALL_ACCESS_REVIEW_REASON):
        return INSTALL_ACCESS_REVIEW_REASON
    return None


def transition_worker(operation_id: str, worker_id: str, delta: int) -> None:
    with _LOCK:
        key = (operation_id, worker_id)
        _ACTIVE[key] += delta
        if _ACTIVE[key] <= 0:
            del _ACTIVE[key]


def observe_transition(record: Mapping[str, Any]) -> dict[str, Any]:
    from .data_lifecycle import stable_preparation_only

    progress = record.get("progress") or {}
    intent = record.get("intent") or {}
    steps = list(intent.get("steps") or [])
    receipts = record.get("receipts") or {}
    state = "recovery_required"
    if record.get("aborted"):
        state = "cancelled"
    elif record.get("completed"):
        state = "succeeded"
    elif progress.get("state") == "applying" and progress.get("worker_pid") == os.getpid():
        with _LOCK:
            if _ACTIVE.get((str(record.get("operation_id")), str(progress.get("worker_id"))), 0):
                state = "applying"
    # An interrupted or legacy journal is not evidence of a live worker.
    # Another process may own it: report uncertainty, never start a new effect.
    return {
        "schema": "adaos.application.runtime_transition_progress.v1",
        "operation_id": record.get("operation_id"),
        "review_operation_id": (intent.get("publication_review") or {}).get("review_id"),
        "target_release_digest": (intent.get("target") or {}).get("release_digest"),
        "status": state,
        "phase": record.get("running_step") or state,
        "completed_steps": [step for step in steps if step in receipts],
        "steps": steps,
        "total_steps": len(steps),
        "updated_at": progress.get("updated_at"),
        "failure": progress.get("failure"),
        "runtime_fenced": state not in {"succeeded", "cancelled"},
        "preparation_only": stable_preparation_only(record),
        "retry_allowed": False,
        "next_action": "wait" if state == "applying" else (
            "review_exact_recovery" if state == "recovery_required" else "none"),
    }


def operation_task(operation: Mapping[str, Any], transition: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Adapt existing journal facts to the shared task-progress presentation ABI."""
    result = operation.get("result") or {}
    receipt = result.get("execution") or {}
    status = operation.get("status")
    execution = operation.get("execution_status") or receipt.get("status")
    check = operation.get("preflight_check") or receipt.get("preflight_check")
    preflight = receipt.get("effects_started") is False or operation.get("execution_effects_started") is False
    task_status = operation_task_status(operation)
    task = {"id": operation["operation_id"], "revision": operation.get("revision", 0),
            "status": task_status, "can_cancel": status == "planned" and task_status == "input_required"}
    for field in ("started_at", "updated_at"):
        if operation.get(field) and task_status != "input_required":
            task[field] = operation[field]
    if task_status == "input_required":
        plan = operation.get("plan") or operation.get("review") or {}
        if plan.get("conflicts"):
            task["error"] = "Execution is blocked by the listed component conflicts. The operation has not started."
        elif plan.get("can_apply") is False:
            task["error"] = "This plan cannot be applied. The operation has not started."
        else:
            task["message"] = "Waiting for confirmation. The operation has not started."
        return task
    failure = operation.get("execution_failure") or receipt.get("failure") or {}
    if status == "cancelled" and execution == "cancelled":
        task["message"] = "Stable acceptance stopped before adoption. The retained Beta can be reviewed again."
        if failure.get("code") in PublicationPreconditionFailed.MESSAGES:
            task["error"] = PublicationPreconditionFailed.MESSAGES[failure["code"]]
        elif failure:
            task["error"] = "Stable data preparation stopped. The installed data and settings are intact."
    elif failure.get("code") == "RecoveryRelocationInProgress":
        task["message" if execution == "retrying" else "error"] = (
            "Application recovery relocation is in progress. "
            + ("Waiting for storage admission; retrying automatically. " if execution == "retrying" else
               "The retained acceptance can continue after storage admission reopens. ")
            + ("No application data was changed." if failure.get("stage") == "preflight" else
               "Completed steps and the original decision are retained."))
    elif failure.get("code") == "WorkspaceSlotPackageConflict":
        task["error"] = (
            f"Stable acceptance is blocked: {failure['project_id']} uses "
            f"{failure['component_ref']} {failure['active_version']}, but this Beta requires "
            f"{failure.get('candidate_version') or 'an unavailable package'}. "
            "Align the dependency before accepting Stable. " + (
                "No application data was changed." if failure.get('stage') == 'preflight' else
                "Completed steps are retained."))
    elif (operation.get("recovery_reason") == "PublicationPreflightRejected"
          and failure.get("code") == "FinalizationBlocked" and status == "failed"):
        if check in STABLE_PREFLIGHT_CHECKS:
            task["error"] = ("Core could not complete the Stable preflight. Open this operation for its failed check "
                             "and use the operation ID to locate the Core log. Review the retained Beta after repair.")
        else:
            task["error"] = ("The previous Stable acceptance stopped before data adoption or Stable publication. "
                             "The retained Beta can be reviewed again.")
    elif (failure.get("stage") == "preflight" and failure.get("code") != "SharedSkillConflict"
            or failure.get("code") in TEST_QUALIFICATION_BLOCKERS):
        field = "message" if execution == "retrying" else "error"
        task[field] = (
            PublicationPreconditionFailed.MESSAGES.get(failure.get("code"),
                "Publication prerequisites could not be verified. No application data was changed.")
            + (" Retrying automatically." if execution == "retrying" else ""))
        if failure.get("reason_code") == "LegacyUploadPath":
            task[field] = ("Files remain in the legacy upload directory. Verify their origin and retain verified "
                           "uploads in the Core upload inbox before reviewing Stable again.")
        if _test_ticket_action(operation):
            task[field] += " Open Dev tickets for this application to follow the Builder task."
        if status == "unknown" and failure.get("stage") != "preflight":
            task[field] += (" Completed steps and data are retained. Continue the exact Stable operation "
                            "after correcting the blocker and before replacing the Beta.")
    elif failure.get("code") == "SharedSkillConflict":
        conflicts = failure.get("conflicts") or []
        providers = "; ".join(f"{item['skill']}" + (f" (Beta requires {item['candidate_version']}; active {item['active_version']})"
                              if item.get('candidate_version') and item.get('active_version') else '') +
                              f" ({', '.join(item['active_consumers'])})"
                              for item in conflicts)
        task["error"] = ("Stable acceptance is blocked by a shared dependency: " + providers +
            ". This Beta requires a different package from the one used by other applications. "
            "Prepare a compatible Beta before accepting it. " + (
                "Completed steps are retained." if transition and transition.get('completed_steps') else
                "No application data was moved."))
    elif failure.get("code") == "StableDataDiverged":
        task["error"] = ("Stable data changed after Beta started, and those changes are absent from its original snapshot. "
            "Acceptance stopped to protect the newer Stable data. Both data branches are retained; "
            "choose how to align them before accepting Stable.")
    elif failure.get("code") == "CommittedStablePublicationUnverified":
        task["error"] = PublicationPreconditionFailed.MESSAGES[failure["code"]]
    elif failure.get("code") == "SourceCheckpointUnavailable":
        task["message" if execution == "retrying" else "error"] = (
            "The release service could not save the source checkpoint. Retrying automatically; completed steps will not be repeated."
            if execution == "retrying" else
            "The release service could not save the source checkpoint. Automatic retries have stopped; completed steps are retained.")
    elif failure.get("code") == "ReleaseServiceUnavailable":
        task["message" if execution == "retrying" else "error"] = (
            "Connection to the release service was interrupted. Retrying automatically; completed steps will not be repeated."
            if execution == "retrying" else
            "The release service is unavailable. Automatic retries have stopped; completed data and settings changes are retained.")
    elif execution == "blocked" and transition and transition.get("preparation_only"):
        task["error"] = "Stable data preparation stopped. Core is verifying the retained Beta selection."
    elif execution == "blocked":
        task["error"] = ("The release service rejected the Stable verification request. The transition has stopped; completed steps are retained."
            if failure.get("code") == "ReleaseServiceRejected" else
            "Stable acceptance has stopped. Completed data and settings changes are retained; the exact operation needs diagnosis.")
    elif status == "unknown":
        task["message"] = "The outcome is unknown. Check this operation before retrying or recovering it."
    elif status == "failed":
        from .execution_outcome import execution_error
        error = operation.get("error") or execution_error(result) or {}
        task["error"] = error.get("message") or "The operation could not be completed."
    elif install_access_review_reason(operation):
        task["message"] = INSTALL_ACCESS_REVIEW_MESSAGE
    if failure.get("code") in STABLE_DATA_PREFLIGHT_FAILURES and failure.get("component_ref"):
        field = "error" if task.get("error") else "message"
        explanation = task.get(field) or PublicationPreconditionFailed.MESSAGES[failure["code"]]
        component = str(failure["component_ref"])[:160]
        database = str(failure.get("database") or "")[:160]
        target = f"{component} / {database}" if database else component
        side = {"beta": "Beta", "previous_stable": "the previous Stable", "target_stable": "the Stable destination"}
        location = side.get(failure.get("runtime_side"))
        task[field] = f"{explanation} Affected data belongs to {target}" + (f" in {location}." if location else ".")
    if preflight and task_status == "failed" and check in STABLE_PREFLIGHT_CHECKS and task.get("error"):
        task["error"] += " This attempt stopped before changing application data or channels."
    finalize = (operation.get("action") or (operation.get("plan") or {}).get("action")) == "promote_stable"
    if finalize and not transition and (preflight or execution == "queued"):
        if check in STABLE_PREFLIGHT_CHECKS:
            index = list(STABLE_PREFLIGHT_CHECKS).index(check)
            task["stage_id"] = check
            task["progress"] = {"completed": index, "total": len(STABLE_PREFLIGHT_CHECKS)}
            task["stages"] = [
                {"id": step, "label": label,
                 "status": "completed" if i < index else task_status if i == index and task_status in {"running", "failed"}
                 else "pending"}
                for i, (step, label) in enumerate(STABLE_PREFLIGHT_CHECKS.items())
            ]
        elif task_status in {"queued", "running"}:
            task["stage_id"] = "check_stable_inputs"
        if task_status in {"queued", "running"}:
            task.setdefault("message", "Checking packages and data while the selected Beta can run.")
    elif finalize and not transition and task_status in {"queued", "running"} and (
        receipt.get("effects_started") is True or operation.get("execution_effects_started") is True
    ):
        task["stage_id"] = "prepare_stable_release"
        task.setdefault("message", "Preparing the exact release and its source checkpoint for Stable cutover.")
    if execution == "retrying" and (retry_at := operation.get("retry_at") or receipt.get("retry_at")):
        try:
            retry_time = datetime.fromisoformat(retry_at).astimezone(timezone.utc)
        except (TypeError, ValueError):
            pass
        else:
            message = task.get("message", "Core will retry the same confirmed operation.")
            task["message"] = f"{message} Next attempt at {retry_time:%Y-%m-%d %H:%M UTC}."
    if transition:
        completed = list(transition.get("completed_steps") or [])
        total = int(transition.get("total_steps") or 0)
        if total:
            task["progress"] = {"completed": len(completed), "total": total}
        task["stage_id"] = transition.get("phase") or ""
        if task_status in {"queued", "running"} and task["stage_id"] == "confirm_stable_channel":
            task.setdefault("message", "Stable is selected. Core is confirming the Application channel and refreshing its view.")
        elif task_status == "running" and transition.get("preparation_only"):
            task.setdefault("message", "Verifying data and staging consistent copies for the cutover.")
        labels = {"prepare_stable_data": "Verify and stage Stable data", "protect_and_adopt_data": "Adopt staged data",
                  "adopt_configuration": "Apply configuration",
                  "publish_verify": "Publish and verify Stable", "confirm_stable_channel": "Confirm Stable channel"}
        steps = list(transition.get("steps") or completed)
        task["stages"] = [{"id": step, "label": labels.get(step, step.replace("_", " ")),
            "status": "completed" if step in completed else "running" if step == task["stage_id"]
                and task["status"] == "running" else "failed" if step == task["stage_id"]
                and execution == "blocked" else "pending"} for step in steps]
    return task


def runtime_transition_task(transition: Mapping[str, Any]) -> dict[str, Any]:
    """Show the exact cutover when it has no matching user-facing operation."""
    applying = transition.get("status") == "applying"
    task = operation_task({
        "operation_id": transition["operation_id"],
        "status": "applying" if applying else "unknown",
        "updated_at": transition.get("updated_at"),
    }, transition)
    task["message"] = (
        "The Application transition is in progress."
        if applying else "Review the recorded transition before starting recovery."
    )
    return task


def _test_ticket_action(operation: Mapping[str, Any]) -> dict[str, str] | None:
    receipt = (operation.get("result") or {}).get("execution") or {}
    failure = operation.get("execution_failure") or receipt.get("failure") or {}
    ticket_id = failure.get("development_ticket_id")
    if (operation.get("status") in {"failed", "unknown"}
            and failure.get("code") in TEST_QUALIFICATION_BLOCKERS and isinstance(ticket_id, str)
            and re.fullmatch(r"dticket\.[A-Za-z0-9_-]{1,100}", ticket_id)):
        return {"type": "open_dev_ticket", "ticket_id": ticket_id}
    return None


def _exact_finalization_recovery_action(operation: Mapping[str, Any]) -> dict[str, str] | None:
    receipt = (operation.get("result") or {}).get("execution") or {}
    operation_id = operation.get("operation_id")
    plan_digest = operation.get("plan_digest")
    key = operation.get("idempotency_key")
    plan = operation.get("plan") or {}
    # Only the already confirmed exact lifecycle intent may be recovered.
    # An active worker, unconfirmed review, or unrelated failure is not a CTA.
    if (operation.get("status") == "unknown" and receipt.get("status") == "blocked"
            and isinstance(operation_id, str) and re.fullmatch(r"applifecycle\.[0-9a-f]{32}", operation_id)
            and isinstance(plan_digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", plan_digest)
            and isinstance(key, str) and key.strip()
            and operation.get("actor_ref") and operation.get("subnet_ref")
            and plan.get("schema") == "adaos.application.lifecycle_plan.v1"
            and plan.get("action") == "promote_stable"
            and canonical_payload_digest(plan) == plan_digest
            and (operation.get("result") or {}).get("confirmation") == {
                "confirmed": True, "plan_digest": plan_digest,
                "actor_ref": operation["actor_ref"], "subnet_ref": operation["subnet_ref"]}):
        return {"type": "recover_lifecycle", "operation_id": operation_id,
                "plan_digest": plan_digest, "idempotency_key": key}
    return None


def operation_task_action(operation: Mapping[str, Any]) -> dict[str, str] | None:
    """Compatibility projection for consumers that offer a single next action."""
    return _test_ticket_action(operation) or _exact_finalization_recovery_action(operation)


def operation_task_action_fields(operation: Mapping[str, Any]) -> dict[str, Any]:
    """Keep diagnosis and exact continuation available together, outside the task ABI.

    A test ticket can explain a blocked, partially applied acceptance, but does
    not retire its journal or authorize another Candidate. The original exact
    recovery command must remain available after the ticket's work is done.
    Never infer recovery authority from a compact UI projection or ticket id.
    """
    actions = [action for action in (_test_ticket_action(operation), _exact_finalization_recovery_action(operation))
               if action is not None]
    if not actions:
        return {}
    return {"next_action": actions[0], **({"next_actions": actions} if len(actions) > 1 else {})}


def observed_finalization_task(operation: Any, state: Any) -> dict[str, Any]:
    """Read one Finalize intent, independently of later Application operations."""
    import hashlib
    from .runtime_channel import ApplicationRuntimeChannel
    from .runtime_transition import ApplicationRuntimeTransition

    execution = operation.result.get('execution') or {}
    projection = {'operation_id': operation.operation_id, 'status': operation.status,
        'action': 'promote_stable', 'retry_at': execution.get('retry_at'),
        'execution_effects_started': execution.get('effects_started'),
        'preflight_check': execution.get('preflight_check'),
        'revision': operation.revision, 'started_at': execution.get('started_at') or operation.created_at,
        'updated_at': operation.updated_at, 'execution_status': execution.get('status'),
        'execution_failure': execution.get('failure'), 'recovery_reason': operation.recovery_reason}
    progress = None
    candidate_id, release_digest = operation.plan.get('candidate_id'), operation.plan.get('release_digest')
    if candidate_id and release_digest and execution.get('effects_started') is not False:
        base = f"application-stable:{operation.application_id}:{candidate_id}"
        attempt = base + ':attempt:' + hashlib.sha256(operation.operation_id.encode()).hexdigest()
        runner = ApplicationRuntimeTransition(ApplicationRuntimeChannel(state, operation.application_id))
        record = runner.get(attempt) or runner.get(base)
        intent = (record or {}).get('intent') or {}
        target = intent.get('target') or {}
        review = intent.get('publication_review') or {}
        if (record and target.get('release_digest') == release_digest
                and (review.get('review_id') == operation.operation_id
                     or not review and record.get('operation_id') == base and _matches_original_cutover(record, operation))):
            progress = observe_transition(record)
            if progress['total_steps']:
                progress['steps'].append('confirm_stable_channel')
                progress['total_steps'] += 1
                if operation.status == 'succeeded':
                    progress['completed_steps'].append('confirm_stable_channel')
                if progress['status'] == 'succeeded':
                    progress['phase'] = 'confirm_stable_channel'
    return operation_task(projection, progress)


def _matches_original_cutover(record: Mapping[str, Any], operation: Any) -> bool:
    """Match old base journals by the exact reviewed selections and creation time."""
    intent = record['intent']
    target = intent['target']
    expected = operation.plan.get('expected_selections') or []
    if (not expected or intent.get('expected') != sorted(expected, key=lambda item: item['webspace_id'])
            or target.get('application_id') != operation.application_id
            or (target.get('source'), target.get('runtime_root_ref')) != ('stable_installation', 'workspace')
            or record.get('fingerprint') != canonical_payload_digest(intent).removeprefix('sha256:')
            or operation.plan.get('recovered_adoption_digest') == canonical_payload_digest(record)):
        return False
    try:
        recorded_at = datetime.fromisoformat(target['updated_at'])
        started_at = datetime.fromisoformat(operation.created_at).replace(microsecond=0)
        updated_at = datetime.fromisoformat(operation.updated_at)
        return started_at <= recorded_at and (operation.status in {'applying', 'reconciling'} or recorded_at <= updated_at)
    except (KeyError, ValueError, TypeError):
        return False
