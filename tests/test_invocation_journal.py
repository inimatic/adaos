"""Actual durable reservation/acceptance boundaries, including process loss."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import multiprocessing
import os
import sqlite3
import time
from uuid import uuid4

import pytest

from adaos.domain.invocation import InvocationAdmissionError, InvocationPrincipal
from adaos.domain.personalization_access import ScopeRef, SubjectRef
from adaos.services.applications.invocation_attempt import LocalInvocationAttempt
from adaos.services.invocation_journal import InvocationJournal, InvocationResponseBuffer, intent_address
from test_application_invocation_authority import graph, envelope_for
from test_application_registry_navigation import digest


def fresh(envelope):
    identifier = "inv:" + uuid4().hex
    return replace(envelope, invocation_id=identifier, root_invocation_id=identifier,
                   created_at=time.time(), control=replace(envelope.control, deadline_at=time.time() + 60))


def reserve(journal, envelope, fingerprint=None):
    attempt = LocalInvocationAttempt(envelope, journal=journal)
    receipt = journal.reserve(envelope, attempt.snapshot(), fingerprint or digest("logical-intent"))
    return attempt, receipt


def _crash_at_boundary(state, envelope, accept):
    journal = InvocationJournal(state)
    attempt, reservation = reserve(journal, envelope)
    if not reservation.owner:
        os._exit(90)
    if accept:
        attempt.accept()
    os._exit(23)


def test_completed_metadata_survives_process_response_loss_without_storing_payload(graph, tmp_path):
    envelope = fresh(envelope_for(graph))
    journal = InvocationJournal(tmp_path)
    attempt, reservation = reserve(journal, envelope)
    assert reservation.owner
    attempt.accept()
    result = {"private_content": "not-in-authority-journal"}
    result_digest = digest(str(result))
    terminal = attempt.finish("completed", result_digest=result_digest)
    memory = InvocationResponseBuffer(max_bytes=1000)
    memory.put(journal, envelope.invocation_id, result)
    assert memory.get(journal, envelope.invocation_id) == result
    # A new process/buffer has only the durable result digest and status.
    restarted = InvocationJournal(tmp_path)
    empty_memory = InvocationResponseBuffer()
    repeated, existing = reserve(restarted, fresh(envelope))
    assert not existing.owner and existing.observation.attempt == terminal
    observed = restarted.observe(envelope.principal, envelope.effective_scope, key=envelope.control.idempotency_key)
    public = observed.projection(response_retained=empty_memory.retains(restarted, envelope.invocation_id))
    assert public["status"] == "completed" and public["result_digest"] == result_digest
    assert public["result_payload_retained"] is False and public["re_admission_possible"] is False
    assert "principal" not in public and "grant_ref" not in str(public)
    assert "private_content" not in str(public)
    assert b"not-in-authority-journal" not in journal.path.read_bytes()
    with pytest.raises(InvocationAdmissionError, match="admitted_operation_changed"):
        reserve(restarted, fresh(envelope), digest("different-input"))


@pytest.mark.parametrize("accepted", [False, True])
def test_real_process_crash_preserves_acceptance_and_fences_preaccept_recovery(graph, tmp_path, accepted):
    envelope = fresh(envelope_for(graph))
    process = multiprocessing.get_context("spawn").Process(
        target=_crash_at_boundary, args=(tmp_path, envelope, accepted),
    )
    process.start()
    process.join(20)
    if process.is_alive():
        process.terminate()
        process.join(5)
        pytest.fail("journal crash qualification process did not terminate")
    assert process.exitcode == 23
    journal = InvocationJournal(tmp_path)
    _, observation = reserve(journal, fresh(envelope))
    assert not observation.owner
    actual = observation.observation
    assert (actual.attempt.accepted_at is not None) is accepted
    after_deadline = actual.projection(now=actual.deadline_at + 1)
    if accepted:
        assert after_deadline["status"] == "outcome_unknown"
        refused = journal.cancel_unaccepted(envelope.principal, envelope.effective_scope, envelope.invocation_id)
        assert refused.attempt.outcome == "accepted"
        # Even a new caller after the original deadline cannot repeat it.
        future = InvocationJournal(tmp_path, now=lambda: actual.deadline_at + 1)
        next_envelope = replace(fresh(envelope), control=replace(envelope.control, deadline_at=actual.deadline_at + 120))
        _, still_existing = reserve(future, next_envelope)
        assert not still_existing.owner
    else:
        assert after_deadline["re_admission_possible"] is True
        cancelled = journal.cancel_unaccepted(envelope.principal, envelope.effective_scope, envelope.invocation_id)
        assert cancelled.attempt.outcome == "cancelled"
        assert cancelled.attempt.accepted_at is None
        with pytest.raises(InvocationAdmissionError, match="reservation_retired"):
            journal.accept(envelope, replace(actual.attempt, accepted_at=time.time(), outcome="accepted"))
        new_envelope = fresh(envelope)
        retry, second = reserve(journal, new_envelope)
        assert second.owner and second.observation.supersedes_invocation_id == envelope.invocation_id
        retry.accept()
        assert journal.current(new_envelope.invocation_id).attempt.outcome == "accepted"
        assert journal.current(envelope.invocation_id).attempt.outcome == "cancelled"


def test_one_concurrent_reservation_and_no_accepted_tombstone_eviction(graph, tmp_path):
    envelope = fresh(envelope_for(graph))
    journal = InvocationJournal(tmp_path, max_events=2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda item: reserve(journal, item), [envelope, fresh(envelope)]))
    owners = [item for item in results if item[1].owner]
    assert len(owners) == 1
    attempt, first = owners[0]
    attempt.accept()
    attempt.finish("completed", result_digest=digest("result"))
    assert not reserve(journal, fresh(envelope))[1].owner
    other = fresh(envelope)
    other = replace(other, control=replace(other.control, idempotency_key="different-logical-intent"))
    with pytest.raises(InvocationAdmissionError, match="journal_capacity"):
        reserve(journal, other)


def test_observation_is_subject_scope_bound_and_human_session_renewal_is_not_a_new_intent(graph, tmp_path):
    envelope = fresh(envelope_for(graph))
    user = envelope.principal.subject
    session_one = InvocationPrincipal(SubjectRef("session", "one"), user, "session:one")
    session_two = InvocationPrincipal(SubjectRef("session", "two"), user, "session:two")
    envelope = replace(envelope, principal=session_one)
    journal = InvocationJournal(tmp_path)
    attempt, reserved = reserve(journal, envelope)
    attempt.accept()
    key = envelope.control.idempotency_key
    assert intent_address(session_one, envelope.effective_scope, key) == intent_address(session_two, envelope.effective_scope, key)
    renewed = replace(fresh(envelope), principal=session_two)
    assert not reserve(journal, renewed)[1].owner
    assert journal.observe(session_two, envelope.effective_scope, invocation_id=envelope.invocation_id) is not None
    other = InvocationPrincipal(SubjectRef("session", "other"), SubjectRef("user", "other"), "session:other")
    assert journal.observe(other, envelope.effective_scope, invocation_id=envelope.invocation_id) is None
    assert journal.observe(session_two, ScopeRef("webspace", "other"), key=key) is None


def test_missing_initialized_journal_cannot_silently_reset_intents(graph, tmp_path):
    envelope = fresh(envelope_for(graph))
    journal = InvocationJournal(tmp_path)
    attempt, _ = reserve(journal, envelope)
    attempt.accept()
    attempt.finish("completed", result_digest=digest("result"))
    assert journal.marker.is_file()
    journal.path.unlink()
    with pytest.raises(InvocationAdmissionError, match="invocation_journal_missing"):
        reserve(InvocationJournal(tmp_path), fresh(envelope))
    assert not journal.path.is_file()


def test_acceptance_persistence_consuming_deadline_does_not_authorize_late_handler(graph, tmp_path, monkeypatch):
    envelope = fresh(envelope_for(graph))
    envelope = replace(envelope, control=replace(envelope.control, deadline_at=time.time() + 2))
    journal = InvocationJournal(tmp_path)
    attempt, _ = reserve(journal, envelope)
    actual = journal.accept

    def delayed_commit_result(*args, **kwargs):
        actual(*args, **kwargs)
        time.sleep(max(0, envelope.control.deadline_at - time.time()) + 0.02)

    monkeypatch.setattr(journal, "accept", delayed_commit_result)
    with pytest.raises(InvocationAdmissionError, match="deadline_after_acceptance_fence"):
        attempt.accept()
    assert attempt.accepted() is True
    assert journal.current(envelope.invocation_id).attempt.outcome == "accepted"


def test_inconsistent_private_envelope_or_projection_is_not_a_receipt(graph, tmp_path):
    envelope = fresh(envelope_for(graph))
    journal = InvocationJournal(tmp_path)
    attempt, _ = reserve(journal, envelope)
    # Simulate a damaged decoded projection. A status read or actual
    # acceptance must verify the private immutable record, never use it
    # as a new grant or return the inconsistent projection.
    with sqlite3.connect(journal.path) as db:
        db.execute("UPDATE invocation_records SET projection_json='{}' WHERE invocation_id=?",
                   (envelope.invocation_id,))
    with pytest.raises(InvocationAdmissionError, match="journal_inconsistent"):
        journal.current(envelope.invocation_id)
    with pytest.raises(InvocationAdmissionError, match="journal_inconsistent"):
        attempt.accept()
    assert not attempt.accepted()
