"""Actual durable reservation/acceptance boundaries, including process loss."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import multiprocessing
import os
import sqlite3
import time
from uuid import uuid4

import pytest

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.invocation import (
    InvocationAdmissionError, InvocationAttempt, InvocationContractError, InvocationEnvelope, InvocationPrincipal,
    LogicalInvocationTarget, LogicalOperationAddress,
)
from adaos.domain.personalization_access import ScopeRef, SubjectRef
from adaos.services.applications.invocation_attempt import LocalInvocationAttempt
from adaos.services.applications.invocation_execution import verify_current_invocation_access
from adaos.services.applications.member_invocation import (
    MemberExecutionRequest, member_execution_receipt, read_member_execution_receipt,
)
from adaos.services.invocation_journal import InvocationJournal, InvocationResponseBuffer, intent_address
from test_application_invocation_authority import graph, envelope_for
from test_application_registry_navigation import digest
from test_invocation_abi import validate


MEMBER_LINK_REF = "member-link:" + "a" * 32


def fresh(envelope):
    identifier = "inv:" + uuid4().hex
    return replace(envelope, invocation_id=identifier, root_invocation_id=identifier,
                   created_at=time.time(), control=replace(envelope.control, deadline_at=time.time() + 60))


def member_envelope(graph):
    return replace(fresh(envelope_for(graph)), logical_target=LogicalInvocationTarget(
        LogicalOperationAddress("group:worker", "capability:worker", "read", "requirement:worker"),
        digest("binding"), digest("route"), "node:member", "instance:worker", "activation:worker", 1, 2, 3,
    ))


def member_attempt(envelope):
    return InvocationAttempt("attempt:" + uuid4().hex, envelope.invocation_id, 1, envelope.executor_node_ref,
                             envelope.binding.provider.runtime_root_ref, time.time())


def test_keyless_member_attempt_is_settled_only_on_its_accepted_connection(graph, tmp_path):
    envelope = member_envelope(graph)
    envelope = replace(envelope, control=replace(envelope.control, idempotency_key=None))
    journal = InvocationJournal(tmp_path)
    attempt = member_attempt(envelope)
    assert journal.reserve(envelope, attempt, envelope.digest).owner
    assert journal.current(envelope.invocation_id).attempt == attempt
    journal.record_member_dispatch(envelope, attempt.attempt_id, member_link_ref=MEMBER_LINK_REF)
    with pytest.raises(InvocationAdmissionError, match="current_member_dispatch_required"):
        journal.accept_member_dispatch(envelope, attempt.attempt_id, member_link_ref="member-link:" + "b" * 32)
    result_digest = digest("member-result")
    with pytest.raises(InvocationAdmissionError, match="attempt_acceptance_missing"):
        journal.settle_member_dispatch(envelope, attempt.attempt_id, member_link_ref=MEMBER_LINK_REF,
                                       outcome="completed", result_digest=result_digest)
    journal.accept_member_dispatch(envelope, attempt.attempt_id, member_link_ref=MEMBER_LINK_REF)
    finished = journal.settle_member_dispatch(envelope, attempt.attempt_id, member_link_ref=MEMBER_LINK_REF,
                                              outcome="completed", result_digest=result_digest)
    assert finished.dispatched_at <= finished.accepted_at <= finished.finished_at
    assert journal.current(envelope.invocation_id).attempt == finished
    assert not journal.reserve(envelope, member_attempt(envelope), envelope.digest).owner


def test_member_execution_wire_binds_arguments_and_terminal_result_to_the_attempt(graph):
    arguments = {"value": "fixture"}
    envelope = replace(member_envelope(graph), input_digest=canonical_payload_digest(arguments))
    attempt = member_attempt(envelope)
    request = MemberExecutionRequest(envelope, attempt.attempt_id, arguments, mutating=True)
    assert MemberExecutionRequest.from_mapping(request.to_dict()) == request
    with pytest.raises(InvocationAdmissionError, match="invalid_member_execution_binding"):
        MemberExecutionRequest.from_mapping({**request.to_dict(), "arguments": {"value": "different"}})
    result = {"value": "fixture"}
    completed = replace(attempt, outcome="completed", accepted_at=attempt.started_at, finished_at=time.time(),
                        result_digest=canonical_payload_digest({"result": result}))
    receipt = member_execution_receipt(request, completed, result=result)
    assert read_member_execution_receipt(receipt, request) == (completed, result, None)
    with pytest.raises(InvocationAdmissionError, match="member_execution_receipt_mismatch"):
        read_member_execution_receipt({**receipt, "result": {"value": "different"}}, request)


def test_reconcile_only_reads_the_bound_receivers_verified_terminal_outcome(graph, tmp_path):
    envelope = member_envelope(graph)
    attempt = member_attempt(envelope)
    origin = InvocationJournal(tmp_path / "origin")
    receiver = InvocationJournal(tmp_path / "receiver")
    for journal in (origin, receiver):
        assert journal.reserve(envelope, attempt, envelope.digest).owner
    origin.record_member_dispatch(envelope, attempt.attempt_id, member_link_ref=MEMBER_LINK_REF)
    origin.accept_member_dispatch(envelope, attempt.attempt_id, member_link_ref=MEMBER_LINK_REF)
    accepted = replace(attempt, outcome="accepted", accepted_at=time.time())
    receiver.accept(envelope, accepted)
    result_digest = digest("member-outcome")
    receiver.finish(envelope, replace(accepted, outcome="completed", finished_at=time.time(), result_digest=result_digest),
                    verified_member_result=result_digest)
    origin.settle_member_dispatch(envelope, attempt.attempt_id, member_link_ref=MEMBER_LINK_REF,
                                  outcome="outcome_unknown", failure_code="outcome_unknown")

    receiver = InvocationJournal(tmp_path / "receiver")
    origin = InvocationJournal(tmp_path / "origin")
    target = origin.member_reconciliation_target(envelope.principal, envelope.effective_scope, key=envelope.control.idempotency_key)
    assert target.observation.attempt.outcome == "outcome_unknown"
    assert origin.member_reconciliation_target(envelope.principal, ScopeRef("webspace", "other"),
                                               invocation_id=envelope.invocation_id) is None
    assert receiver.member_terminal_outcome(envelope.invocation_id, attempt.attempt_id, envelope.digest,
                                            admitted_by="node:other", executor_node_ref=envelope.executor_node_ref) is None
    retained = receiver.member_terminal_outcome(envelope.invocation_id, attempt.attempt_id, envelope.digest,
                                                admitted_by=envelope.admitted_by, executor_node_ref=envelope.executor_node_ref)
    reconciled, changed = origin.reconcile_member_outcome(envelope.principal, envelope.effective_scope, target, retained)
    assert changed and reconciled.attempt.outcome == "completed" and reconciled.attempt.result_digest == result_digest
    assert reconciled.attempt.member_link_ref == MEMBER_LINK_REF
    assert origin.reconcile_member_outcome(envelope.principal, envelope.effective_scope, target, retained) == (reconciled, False)
    assert not origin.reserve(envelope, member_attempt(envelope), envelope.digest).owner
    with sqlite3.connect(origin.path) as db:
        assert [row[0] for row in db.execute("SELECT phase FROM invocation_attempt_events ORDER BY sequence")] == [
            "reserved", "dispatched", "accepted", "terminal", "reconciled",
        ]


def test_member_completion_without_a_verified_output_remains_unqualified(graph, tmp_path):
    envelope = member_envelope(graph)
    attempt = member_attempt(envelope)
    journal = InvocationJournal(tmp_path)
    assert journal.reserve(envelope, attempt, envelope.digest).owner
    accepted = replace(attempt, outcome="accepted", accepted_at=time.time())
    journal.accept(envelope, accepted)
    journal.finish(envelope, replace(accepted, outcome="completed", finished_at=time.time(), result_digest=digest("old-result")))
    assert journal.member_terminal_outcome(envelope.invocation_id, attempt.attempt_id, envelope.digest,
                                           admitted_by=envelope.admitted_by, executor_node_ref=envelope.executor_node_ref) is None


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


def _crash_after_member_dispatch(state, connection):
    with connection:
        connection.send(True)
        envelope = connection.recv()
    journal = InvocationJournal(state)
    attempt = member_attempt(envelope)
    if not journal.reserve(envelope, attempt, digest("member-intent")).owner:
        os._exit(90)
    journal.record_member_dispatch(envelope, attempt.attempt_id, member_link_ref=MEMBER_LINK_REF)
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


def test_hub_admission_and_member_attempt_keep_different_nodes_in_one_envelope(graph, tmp_path):
    envelope = member_envelope(graph)
    private = envelope.to_dict()
    assert private["admission"] == {"admitted_by": "node:one", "executor_node_ref": "node:member"}
    validate("envelope", private)
    assert InvocationEnvelope.from_mapping(private) == envelope
    assert InvocationEnvelope.from_mapping(private).digest == envelope.digest
    private["admission"].pop("executor_node_ref")
    with pytest.raises(InvocationContractError, match="executor.*mismatch"):
        InvocationEnvelope.from_mapping(private)

    journal = InvocationJournal(tmp_path)
    with pytest.raises(InvocationAdmissionError, match="member_execution_required"):
        LocalInvocationAttempt(envelope, journal=journal)
    with pytest.raises(InvocationAdmissionError, match="member_execution_required"):
        verify_current_invocation_access(None, envelope)
    reservation = journal.reserve(envelope, member_attempt(envelope), digest("member-intent"))
    assert reservation.owner
    assert journal.current(envelope.invocation_id).attempt.node_ref == "node:member"
    assert "admitted_by" not in reservation.observation.invocation


def test_journal_rejects_mismatched_attempt_writes_before_mutating_its_current_row(graph, tmp_path):
    envelope = fresh(envelope_for(graph))
    journal = InvocationJournal(tmp_path)
    attempt = LocalInvocationAttempt(envelope, journal=journal)
    planned = attempt.snapshot()
    with pytest.raises(InvocationAdmissionError, match="durable_reservation_invalid"):
        journal.reserve(envelope, replace(planned, node_ref="node:different"), digest("request"))
    assert journal.current(envelope.invocation_id) is None
    assert journal.reserve(envelope, planned, digest("request")).owner

    accepted = replace(planned, accepted_at=time.time(), outcome="accepted")
    for changed in (replace(accepted, runtime_root_ref="trial:elsewhere"), replace(accepted, ordinal=2),
                    replace(accepted, started_at=planned.started_at - 1)):
        with pytest.raises(InvocationAdmissionError, match="invocation_acceptance_invalid"):
            journal.accept(envelope, changed)
        assert journal.current(envelope.invocation_id).attempt == planned
    journal.accept(envelope, accepted)
    terminal = replace(accepted, finished_at=time.time(), outcome="completed", result_digest=digest("actual result"))
    with pytest.raises(InvocationAdmissionError, match="invocation_terminal_invalid"):
        journal.finish(envelope, replace(terminal, node_ref="node:different"))
    assert journal.current(envelope.invocation_id).attempt == accepted
    assert journal.finish(envelope, terminal) == terminal


def test_member_dispatch_survives_origin_process_loss_without_claiming_acceptance(graph, tmp_path):
    factory = multiprocessing.get_context("spawn")
    parent, child = factory.Pipe()
    process = factory.Process(target=_crash_after_member_dispatch, args=(tmp_path, child))
    with parent, child:
        try:
            process.start()
            child.close()
            # Start the invocation deadline after the child has imported the
            # test graph, so the dispatch proof measures the real operation.
            assert parent.poll(60), "member dispatch qualification process did not start"
            assert parent.recv() is True
            envelope = member_envelope(graph)
            parent.send(envelope)
            process.join(20)
            assert not process.is_alive(), "member dispatch qualification process did not terminate"
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
    assert process.exitcode == 23

    expired = envelope.control.deadline_at + 1
    journal = InvocationJournal(tmp_path, now=lambda: expired)
    current = journal.current(envelope.invocation_id)
    assert current.attempt.dispatched_at is not None
    assert current.attempt.accepted_at is None
    public = current.projection(now=expired)
    validate("result", public)
    assert public["status"] == "outcome_unknown" and public["attempt"]["accepted"] is False
    assert public["re_admission_possible"] is False
    assert journal.cancel_unaccepted(envelope.principal, envelope.effective_scope, envelope.invocation_id) == current

    retry = replace(fresh(envelope), control=replace(envelope.control, deadline_at=expired + 60))
    repeated = journal.reserve(retry, member_attempt(retry), digest("member-intent"))
    assert not repeated.owner
    assert repeated.observation == current
    terminal = replace(current.attempt, outcome="outcome_unknown", finished_at=expired, failure_code="outcome_unknown")
    validate("attempt", terminal.to_dict())
    assert journal.finish(envelope, terminal, reason="member_acknowledgement_unavailable") == terminal
    assert not journal.reserve(retry, member_attempt(retry), digest("member-intent")).owner


def test_member_dispatch_can_be_recorded_once_and_unconfirmed_delivery_cannot_fail_as_unsent(graph, tmp_path):
    journal = InvocationJournal(tmp_path)
    local = fresh(envelope_for(graph))
    local_attempt, local_receipt = reserve(journal, local)
    assert local_receipt.owner
    with pytest.raises(InvocationAdmissionError, match="member_dispatch_requires_member_target"):
        journal.record_member_dispatch(local, local_attempt.snapshot().attempt_id, member_link_ref=MEMBER_LINK_REF)

    envelope = member_envelope(graph)
    envelope = replace(envelope, control=replace(envelope.control, idempotency_key="member-only"))
    attempt = member_attempt(envelope)
    assert journal.reserve(envelope, attempt, digest("member-intent")).owner
    dispatched = journal.record_member_dispatch(envelope, attempt.attempt_id, member_link_ref=MEMBER_LINK_REF)
    assert journal.require_current_member_dispatch(envelope.invocation_id, attempt.attempt_id, envelope.digest,
        executor_node_ref=envelope.executor_node_ref, member_link_ref=MEMBER_LINK_REF) == envelope
    with pytest.raises(InvocationAdmissionError, match="current_member_dispatch_required"):
        journal.require_current_member_dispatch(envelope.invocation_id, attempt.attempt_id, envelope.digest,
            executor_node_ref=envelope.executor_node_ref, member_link_ref="member-link:" + "b" * 32)
    with pytest.raises(InvocationAdmissionError, match="member_attempt_already_dispatched"):
        journal.record_member_dispatch(envelope, attempt.attempt_id, member_link_ref=MEMBER_LINK_REF)
    with pytest.raises(InvocationAdmissionError, match="invocation_terminal_invalid"):
        journal.finish(envelope, replace(dispatched, outcome="failed", finished_at=time.time(),
                                        failure_code="execution_failed"))
    assert journal.current(envelope.invocation_id).attempt == dispatched
