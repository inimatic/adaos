"""Thread-safe local acceptance observation, separate from immutable authority."""
from __future__ import annotations

from dataclasses import replace
from threading import Lock
import time
from uuid import uuid4

from adaos.domain.invocation import InvocationAdmissionError, InvocationAttempt, InvocationEnvelope


class LocalInvocationAttempt:
    """An executing worker and its waiting HTTP caller share acceptance only.

    Cancelling a waiter before acceptance prevents a later queued worker from
    beginning effects. Cancellation after acceptance cannot assert that an
    already-running handler stopped. That is an outcome-unknown receipt.
    """

    def __init__(self, envelope: InvocationEnvelope):
        self.envelope = envelope
        self._lock = Lock()
        self._cancel_requested = False
        self._attempt = InvocationAttempt(
            attempt_id="attempt:" + uuid4().hex, invocation_id=envelope.invocation_id,
            ordinal=1, node_ref=envelope.admitted_by,
            runtime_root_ref=envelope.binding.provider.runtime_root_ref, started_at=time.time(),
        )

    def accept(self) -> None:
        with self._lock:
            if self._cancel_requested or self._attempt.finished_at is not None:
                raise InvocationAdmissionError("cancelled", "attempt_cancelled_before_acceptance")
            if self._attempt.accepted_at is not None:
                raise InvocationAdmissionError("authority_invalid", "attempt_already_accepted")
            now = time.time()
            deadline = self.envelope.control.deadline_at
            if deadline is not None and now >= deadline:
                raise InvocationAdmissionError("deadline_exceeded", "deadline_before_acceptance")
            self._attempt = replace(self._attempt, accepted_at=now, outcome="accepted")

    def cancel(self) -> bool:
        """Request cancellation; return whether effects may already have begun."""
        with self._lock:
            self._cancel_requested = True
            return self._attempt.accepted_at is not None

    def accepted(self) -> bool:
        with self._lock:
            return self._attempt.accepted_at is not None

    def finish(self, outcome: str, *, failure_code: str | None = None, result_digest: str | None = None) -> InvocationAttempt:
        with self._lock:
            if self._attempt.finished_at is None:
                self._attempt = replace(
                    self._attempt, outcome=outcome, finished_at=time.time(),
                    failure_code=failure_code, result_digest=result_digest,
                )
            return self._attempt

    def snapshot(self) -> InvocationAttempt:
        with self._lock:
            return self._attempt
