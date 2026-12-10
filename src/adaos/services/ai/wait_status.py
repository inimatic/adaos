"""Content-free transitions from an admitted inference job."""

from __future__ import annotations

import logging


def display_reason(record):
    reason = record.get("wait_reason") if record.get("status") == "queued" else None
    if (
        reason == "provider"
        and record.get("funding_source") == "personal_subscription"
        and record.get("resume_action") == "verify_personal_access"
    ):
        return "provider_verification"
    return (
        reason
        if reason in ("subscription", "provider", "service_demand")
        else "processing"
    )


def admission_observer(consume):
    """Deliver only changes of state for an identified, durable job."""
    previous = None

    def observe(record):
        nonlocal previous
        job_id = record.get("job_id")
        status = record.get("status")
        if (
            not isinstance(job_id, str)
            or not job_id
            or status not in ("queued", "running")
        ):
            return
        reason = display_reason(record)
        marker = (job_id, status, reason)
        if previous == marker:
            return
        try:
            consume(job_id, reason)
            previous = marker
        except Exception:
            logging.getLogger(__name__).debug(
                "Inference wait projection unavailable", exc_info=True
            )

    return observe
