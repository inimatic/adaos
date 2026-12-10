"""Classify structured environment causes without interpreting provider text."""
from __future__ import annotations

import errno
from collections.abc import Mapping


class BrowserEnvironmentInterruption(RuntimeError):
    """An independently observed dependency failure, not a source repair."""

    def __init__(self, details: dict):
        self.details = details
        super().__init__(details["instruction"])


def browser_environment_interruption(receipt: Mapping) -> dict | None:
    """Only structured errors from the exact observed materialization qualify."""
    source = receipt.get("source") or {}
    identity = source.get("expected_materialization") or {}
    if (receipt.get("ok") is not False or receipt.get("timed_out")
            or source.get("unchanged_during_observation") is not True
            or not identity.get("source_fingerprint")
            or identity.get("revision") != receipt.get("task_id")):
        return None
    targets = set()
    for sample in (receipt.get("report") or {}).get("samples") or []:
        if not isinstance(sample, Mapping) or sample.get("authoritative_data_settled") is not False:
            continue
        materialization = sample.get("observed_materialization") or {}
        if any(materialization.get(key) != value for key, value in identity.items()):
            continue
        for event in sample.get("runtime_debug") or []:
            if not isinstance(event, Mapping) or event.get("kind") != "page_data.load_failure":
                continue
            details = event.get("details") or {}
            error = details.get("error") or {}
            target = details.get("target")
            if (details.get("kind") == "skill" and details.get("webspace_id") == receipt.get("webspace_id")
                    and error.get("tool_error") == "account_not_connected"
                    and isinstance(target, str) and target):
                targets.add(target)
    if not targets:
        return None
    return {"reason": "account_not_connected", "errno": None, "winerror": None,
            "instruction": "Reconnect the external account required by the application before continuing Builder.",
            "targets": sorted(targets)}


def retained_browser_environment_failure(session: Mapping) -> dict | None:
    """Project older generic failures from their exact retained browser receipt."""
    failure = session.get("last_failure") or {}
    readiness = session.get("completion_readiness") or {}
    receipt = readiness.get("browser_feedback") or {}
    task_id = session.get("current_task_id")
    if (session.get("status") != "failed" or not task_id
            or (session.get("task") or {}).get("status") != "completed"
            or readiness.get("task_id") != task_id or receipt.get("task_id") != task_id
            or failure.get("failure_class")
            or failure.get("stage") not in {"browser_feedback", "preview_restoration"}
            or failure.get("message") != "RuntimeError: Browser feedback infrastructure failed; no UI repair was queued"):
        return None
    reason = browser_environment_interruption(receipt)
    if not reason:
        return None
    return {**failure, "stage": "browser_feedback", "failure_class": "environment_interruption",
            "retryable": True, "message": reason["instruction"],
            "details": {"reason": reason["reason"], "targets": reason["targets"],
                        "requires_user_action": True, "preserved_task_id": task_id,
                        "recovery_command": "recover_validated_result", "model_rerun_required": False}}


def environment_interruption(error: BaseException) -> dict | None:
    pending = [error]
    seen: set[int] = set()
    while pending and len(seen) < 64:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, BrowserEnvironmentInterruption):
            return dict(current.details)
        number, windows = getattr(current, "errno", None), getattr(current, "winerror", None)
        reason = instruction = None
        if number in {errno.ENOSPC, getattr(errno, "EDQUOT", -1)} or windows in {39, 112}:
            reason, instruction = "storage_capacity", "Недостаточно места для завершения. Освободите место на диске."
        elif number == errno.EROFS:
            reason, instruction = "storage_read_only", "Хранилище недоступно для записи. Восстановите доступ к нему."
        elif number in {errno.ECONNREFUSED, errno.ENETUNREACH, errno.ETIMEDOUT} or windows == 10061:
            reason, instruction = "runtime_unavailable", "Не удалось связаться с runtime. Восстановите его доступность."
        if reason:
            return {"reason": reason, "instruction": instruction, "errno": number, "winerror": windows}
        # Requests -> urllib3 -> native socket error can span all four links.
        for candidate in (current.__cause__, current.__context__, getattr(current, "reason", None), *current.args):
            if isinstance(candidate, BaseException) and id(candidate) not in seen:
                pending.append(candidate)
    return None


def connection_was_refused(error: BaseException) -> bool:
    details = environment_interruption(error)
    return bool(details and (details["errno"] == errno.ECONNREFUSED or details["winerror"] == 10061))
