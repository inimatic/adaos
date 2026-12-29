"""Thread-safe local acceptance observation, separate from immutable authority."""
from __future__ import annotations

from dataclasses import replace
from threading import Lock
import time
from typing import Callable
from uuid import uuid4

from adaos.domain.application_access import ApplicationAccessGrant
from adaos.domain.invocation import InvocationAdmissionError, InvocationAttempt, InvocationControl, InvocationEnvelope
from adaos.services.invocation_journal import InvocationJournal
from adaos.services.subnet.peer_clock import authority_time


class LocalInvocationAttempt:
    """An executing worker and its waiting HTTP caller share acceptance only.

    Cancelling a waiter before acceptance prevents a later queued worker from
    beginning effects. Cancellation after acceptance cannot assert that an
    already-running handler stopped. That is an outcome-unknown receipt.
    """

    def __init__(self, envelope: InvocationEnvelope, *, journal: InvocationJournal | None = None):
        if envelope.executor_node_ref != envelope.admitted_by:
            raise InvocationAdmissionError("binding_unavailable", "member_execution_required")
        self._initialize(envelope, "attempt:" + uuid4().hex, journal)

    def _initialize(self, envelope: InvocationEnvelope, attempt_id: str, journal: InvocationJournal | None) -> None:
        self.envelope = envelope
        self.journal = journal
        self._lock = Lock()
        self._cancel_requested = False
        self._validated_member_result: str | None = None
        self._attempt = InvocationAttempt(
            attempt_id=attempt_id, invocation_id=envelope.invocation_id,
            ordinal=1, node_ref=envelope.executor_node_ref,
            runtime_root_ref=envelope.binding.provider.runtime_root_ref, started_at=self._now(),
        )

    def _now(self) -> float:
        return time.time()

    def accept(self) -> None:
        with self._lock:
            if self._cancel_requested or self._attempt.finished_at is not None:
                raise InvocationAdmissionError("cancelled", "attempt_cancelled_before_acceptance")
            if self._attempt.accepted_at is not None:
                raise InvocationAdmissionError("authority_invalid", "attempt_already_accepted")
            now = self._now()
            deadline = self.envelope.control.deadline_at
            if deadline is not None and now >= deadline:
                raise InvocationAdmissionError("deadline_exceeded", "deadline_before_acceptance")
            accepted = replace(self._attempt, accepted_at=now, outcome="accepted")
            if self.journal is not None:
                # The durable compare-and-set *precedes* any actual handler
                # effect. A cancelled/reclaimed reservation cannot execute.
                self.journal.accept(self.envelope, accepted)
            self._attempt = accepted
            if deadline is not None and self._now() >= deadline:
                # Persistence itself can consume the remaining budget. The
                # durable reservation is now conservatively accepted, but
                # the handler must not begin after its deadline.
                raise InvocationAdmissionError("deadline_exceeded", "deadline_after_acceptance_fence")

    def cancel(self) -> bool:
        """Request cancellation; return whether effects may already have begun."""
        with self._lock:
            self._cancel_requested = True
            return self._attempt.accepted_at is not None

    def accepted(self) -> bool:
        with self._lock:
            return self._attempt.accepted_at is not None

    def finish(self, outcome: str, *, failure_code: str | None = None, result_digest: str | None = None,
               reason: str | None = None, persist: bool = True) -> InvocationAttempt:
        with self._lock:
            if self._attempt.finished_at is None:
                terminal = replace(
                    self._attempt, outcome=outcome, finished_at=self._now(),
                    failure_code=failure_code, result_digest=result_digest,
                )
                if persist and self.journal is not None:
                    verified_result = self._validated_member_result if outcome == "completed" else None
                    if (outcome == "completed" and self.envelope.executor_node_ref != self.envelope.admitted_by
                            and verified_result is None):
                        raise InvocationAdmissionError("execution_failed", "member_result_not_validated")
                    terminal = self.journal.finish(
                        self.envelope, terminal, reason=reason,
                        **({"verified_member_result": verified_result} if verified_result is not None else {}),
                    )
                self._attempt = terminal
            return self._attempt

    def snapshot(self) -> InvocationAttempt:
        with self._lock:
            return self._attempt


class ContinuationInvocationAttempt(LocalInvocationAttempt):
    """A leased Core dispatch of the same accepted, local operation."""

    def __init__(self, parent: InvocationEnvelope, *, intent_key: str, deadline_at: float,
                 journal: InvocationJournal, verify_lease: Callable[[], None]):
        if parent.logical_target is not None or parent.approval_ref is not None or parent.effect != "local_write":
            raise InvocationAdmissionError("authority_invalid", "continuation_parent_ineligible")
        envelope = replace(
            parent, invocation_id="inv:" + uuid4().hex, parent_invocation_id=parent.invocation_id,
            created_at=time.time(), control=InvocationControl(parent.control.request_id, intent_key, deadline_at),
        )
        super().__init__(envelope, journal=journal)
        self.original_control = parent.control
        self.verify_lease = verify_lease

    def accept(self) -> None:
        self.verify_lease()
        super().accept()


class MemberInvocationAttempt(LocalInvocationAttempt):
    """Receiver CAS and the live original policy check for this exact attempt."""

    def __init__(self, envelope: InvocationEnvelope, *, attempt_id: str, journal: InvocationJournal,
                 verify_authority: Callable[[bool], ApplicationAccessGrant]):
        if envelope.executor_node_ref == envelope.admitted_by:
            raise InvocationAdmissionError("authority_invalid", "member_execution_requires_member_target")
        self._initialize(envelope, attempt_id, journal)
        self._verify_authority = verify_authority
        self._effect_authorized = False

    def _now(self) -> float:
        return authority_time()

    def verify_access(self) -> ApplicationAccessGrant:
        with self._lock:
            if self._cancel_requested:
                raise InvocationAdmissionError("cancelled", "member_attempt_cancelled")
            accepted = self._attempt.accepted_at is not None
        grant = self._verify_authority(accepted)
        if accepted:
            with self._lock:
                if self._cancel_requested:
                    raise InvocationAdmissionError("cancelled", "member_attempt_cancelled")
                self._effect_authorized = True
        return grant

    def effect_authorized(self) -> bool:
        with self._lock:
            return self._effect_authorized

    def validate_result(self, result_digest: str) -> None:
        with self._lock:
            if not self._effect_authorized or self._validated_member_result is not None:
                raise InvocationAdmissionError("authority_invalid", "member_result_validation_invalid")
            self._validated_member_result = result_digest
