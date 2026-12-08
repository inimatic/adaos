"""Content-free transitions from an admitted inference job."""

from __future__ import annotations

import logging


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
        reason = record.get("wait_reason") if status == "queued" else None
        if reason not in ("subscription", "provider", "service_demand"):
            reason = "processing"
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
