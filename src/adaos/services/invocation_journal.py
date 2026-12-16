"""Durable local mutation acceptance, not an Application or policy registry.

The journal is the owner of invocation reservations and attempt evidence.
Its transactional acceptance precedes handler effects. Result *metadata*
survives a process loss; arbitrary result bodies remain in their data plane
or a small process-local response buffer, never in this authority journal.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Callable, Iterator, Mapping
from uuid import uuid4

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.invocation import InvocationAdmissionError, InvocationAttempt, InvocationEnvelope, InvocationPrincipal
from adaos.domain.personalization_access import ScopeRef
from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.skill.tool_contract import side_effects_are_read_only


JOURNAL_SCHEMA = "adaos.invocation.local_journal.v1"
RESULT_SCHEMA = "adaos.invocation.result.v1"
_TERMINAL = {"completed", "failed", "cancelled", "outcome_unknown"}
_DEFINITE_TERMINAL = _TERMINAL - {"outcome_unknown"}
_MAX_EVENTS = 300_000
_MAX_ENVELOPE_BYTES = 64 * 1024
_INITIALIZE_LOCK = threading.RLock()


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def intent_actor(principal: InvocationPrincipal) -> str:
    # Desktop session is a verified transport/holder for a human subject.
    # Renewing it (or moving between local owner and Desktop transport)
    # must not make an accepted human intent executable again. Preserve
    # distinct service/delegated actors; the original actual actor/session
    # remains in the immutable private envelope.
    if principal.actor.kind == "session" and principal.subject.kind == "user" and principal.session_ref:
        return principal.subject.ref()
    return principal.actor.ref()


def intent_address(principal: InvocationPrincipal, scope: ScopeRef, key: str) -> str:
    return canonical_payload_digest({
        "schema": "adaos.invocation.intent_address.v1",
        "actor": intent_actor(principal), "subject": principal.subject.ref(),
        "scope": scope.to_dict(), "key": key,
    })


def _envelope_intent_address(envelope: InvocationEnvelope) -> str:
    key = envelope.control.idempotency_key
    if key:
        return intent_address(envelope.principal, envelope.effective_scope, key)
    if envelope.executor_node_ref == envelope.admitted_by or not side_effects_are_read_only(envelope.effect):
        raise InvocationAdmissionError("authority_invalid", "durable_reservation_invalid")
    return canonical_payload_digest({"schema": "adaos.invocation.member_intent.v1", "id": envelope.invocation_id})


def _attempt(raw: str) -> InvocationAttempt:
    return InvocationAttempt.from_mapping(json.loads(raw))


def _attempt_matches(envelope: InvocationEnvelope, attempt: InvocationAttempt) -> bool:
    return (
        attempt.invocation_id == envelope.invocation_id
        and attempt.runtime_root_ref == envelope.binding.provider.runtime_root_ref
        and attempt.node_ref == envelope.executor_node_ref
        and (attempt.dispatched_at is None or envelope.executor_node_ref != envelope.admitted_by)
    )


@dataclass(frozen=True, slots=True)
class InvocationObservation:
    invocation: Mapping[str, Any]
    attempt: InvocationAttempt
    deadline_at: float
    supersedes_invocation_id: str | None
    failure_reason: str | None

    def projection(self, *, now: float | None = None, response_retained: bool = False) -> dict[str, Any]:
        observed = time.time() if now is None else now
        outcome = self.attempt.outcome
        may_have_executed = self.attempt.dispatched_at is not None or self.attempt.accepted_at is not None
        # A crashed accepted worker may leave no terminal event. This is
        # observational uncertainty, not fabricated cancellation/completion.
        status = (
            "outcome_unknown" if outcome in {"started", "accepted"} and may_have_executed and observed >= self.deadline_at
            else "in_progress" if outcome in {"started", "accepted"} else outcome
        )
        return {
            "schema": RESULT_SCHEMA, "invocation": dict(self.invocation),
            "attempt": self.attempt.projection(), "status": status,
            "deadline_at": self.deadline_at,
            "failure_reason": self.failure_reason,
            "result_digest": self.attempt.result_digest,
            "timing": {
                "started_at": self.attempt.started_at,
                **({"dispatched_at": self.attempt.dispatched_at} if self.attempt.dispatched_at is not None else {}),
                "accepted_at": self.attempt.accepted_at,
                "finished_at": self.attempt.finished_at,
            },
            "result_payload_retained": bool(response_retained and status == "completed"),
            "re_admission_possible": not may_have_executed and (
                outcome in _TERMINAL or observed >= self.deadline_at
            ),
            "supersedes_invocation_id": self.supersedes_invocation_id,
        }


@dataclass(frozen=True, slots=True)
class InvocationReservation:
    owner: bool
    observation: InvocationObservation


@dataclass(frozen=True, slots=True)
class MemberReconciliationTarget:
    observation: InvocationObservation
    envelope_digest: str
    admitted_by: str


@dataclass(frozen=True, slots=True)
class MemberTerminalOutcome:
    attempt: InvocationAttempt
    failure_reason: str | None


class InvocationJournal:
    """One local, bounded, append-only evidence journal with current indexes."""

    def __init__(self, state_dir: Path, *, max_events: int = _MAX_EVENTS, now=time.time):
        self.path = Path(state_dir).absolute() / "invocations/journal.sqlite3"
        self.marker = self.path.with_name("journal-identity.json")
        self.max_events = max_events
        self.now = now

    def _initialize(self, db: sqlite3.Connection) -> None:
        with _INITIALIZE_LOCK:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='invocation_journal_meta'"
            ).fetchone()
            if not exists:
                if self.marker.exists():
                    raise InvocationAdmissionError("binding_unavailable", "invocation_journal_missing")
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("BEGIN IMMEDIATE")
                try:
                    db.execute("""CREATE TABLE IF NOT EXISTS invocation_journal_meta(
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1), schema TEXT NOT NULL, epoch TEXT NOT NULL)""")
                    db.execute("INSERT OR IGNORE INTO invocation_journal_meta VALUES(1,?,?)",
                               (JOURNAL_SCHEMA, uuid4().hex))
                    db.execute("""CREATE TABLE IF NOT EXISTS invocation_records(
                        invocation_id TEXT PRIMARY KEY, actor_ref TEXT NOT NULL, subject_ref TEXT NOT NULL,
                        scope_ref TEXT NOT NULL, intent_address TEXT NOT NULL, envelope_digest TEXT NOT NULL,
                        envelope_json TEXT NOT NULL, projection_json TEXT NOT NULL, attempt_json TEXT NOT NULL,
                        deadline_at REAL NOT NULL, supersedes_invocation_id TEXT, failure_reason TEXT)""")
                    db.execute("""CREATE TABLE IF NOT EXISTS invocation_intents(
                        address TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, invocation_id TEXT NOT NULL
                        REFERENCES invocation_records(invocation_id))""")
                    db.execute("""CREATE TABLE IF NOT EXISTS invocation_attempt_events(
                        sequence INTEGER PRIMARY KEY AUTOINCREMENT, invocation_id TEXT NOT NULL
                        REFERENCES invocation_records(invocation_id), attempt_id TEXT NOT NULL,
                        phase TEXT NOT NULL, attempt_json TEXT NOT NULL, failure_reason TEXT)""")
                    db.execute("""CREATE INDEX IF NOT EXISTS invocation_attempt_events_identity
                        ON invocation_attempt_events(invocation_id,sequence)""")
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
            row = db.execute("SELECT schema,epoch FROM invocation_journal_meta WHERE singleton=1").fetchone()
            if row is None or row["schema"] != JOURNAL_SCHEMA:
                raise InvocationAdmissionError("binding_unavailable", "invocation_journal_schema_unavailable")
            identity = {"schema": JOURNAL_SCHEMA, "epoch": row["epoch"]}
            if self.marker.exists():
                if json.loads(self.marker.read_bytes()) != identity:
                    raise InvocationAdmissionError("binding_unavailable", "invocation_journal_identity_changed")
            else:
                atomic_write_json(self.marker, identity)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        try:
            if not self.path.exists() and self.marker.exists():
                raise InvocationAdmissionError("binding_unavailable", "invocation_journal_missing")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, isolation_level=None, timeout=1.0)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA synchronous=FULL")
                self._initialize(db)
                db.execute("BEGIN IMMEDIATE")
                try:
                    yield db
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
        except InvocationAdmissionError:
            raise
        except (OSError, sqlite3.DatabaseError, ValueError, TypeError, KeyError) as exc:
            raise InvocationAdmissionError("binding_unavailable", "invocation_journal_write_unavailable") from exc

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection | None]:
        try:
            if not self.path.is_file():
                if self.marker.exists():
                    raise InvocationAdmissionError("binding_unavailable", "invocation_journal_missing")
                yield None
                return
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=1.0)) as db:
                db.row_factory = sqlite3.Row
                row = db.execute("SELECT schema,epoch FROM invocation_journal_meta WHERE singleton=1").fetchone()
                if row is None or row["schema"] != JOURNAL_SCHEMA:
                    raise InvocationAdmissionError("binding_unavailable", "invocation_journal_schema_unavailable")
                if self.marker.exists() and json.loads(self.marker.read_bytes()) != {
                    "schema": JOURNAL_SCHEMA, "epoch": row["epoch"],
                }:
                    raise InvocationAdmissionError("binding_unavailable", "invocation_journal_identity_changed")
                yield db
        except InvocationAdmissionError:
            raise
        except (OSError, sqlite3.DatabaseError, ValueError, TypeError, KeyError) as exc:
            raise InvocationAdmissionError("binding_unavailable", "invocation_journal_read_unavailable") from exc

    @staticmethod
    def _row(db: sqlite3.Connection, invocation_id: str) -> sqlite3.Row | None:
        return db.execute("SELECT * FROM invocation_records WHERE invocation_id=?", (invocation_id,)).fetchone()

    def _scoped_row(self, db: sqlite3.Connection, principal: InvocationPrincipal, scope: ScopeRef,
                    invocation_id: str | None, key: str | None) -> sqlite3.Row | None:
        if (invocation_id is None) == (key is None):
            raise ValueError("one invocation observation selector required")
        if key is not None:
            current = db.execute("SELECT invocation_id FROM invocation_intents WHERE address=?",
                                 (intent_address(principal, scope, key),)).fetchone()
            invocation_id = current["invocation_id"] if current else ""
        row = self._row(db, invocation_id or "")
        if row is None or (row["actor_ref"], row["subject_ref"], row["scope_ref"]) != (
            intent_actor(principal), principal.subject.ref(), scope.ref(),
        ):
            return None
        return row

    @staticmethod
    def _observation(row: sqlite3.Row, envelope: InvocationEnvelope | None = None) -> InvocationObservation:
        if envelope is None:
            envelope = InvocationEnvelope.from_mapping(json.loads(row["envelope_json"]))
        attempt = _attempt(row["attempt_json"])
        projection = envelope.projection()
        if (
            envelope.digest != row["envelope_digest"] or envelope.invocation_id != row["invocation_id"]
            or not _attempt_matches(envelope, attempt)
            or json.loads(row["projection_json"]) != projection
            or envelope.control.deadline_at != row["deadline_at"]
            or row["actor_ref"] != intent_actor(envelope.principal)
            or row["subject_ref"] != envelope.principal.subject.ref()
            or row["scope_ref"] != envelope.effective_scope.ref()
            or row["intent_address"] != _envelope_intent_address(envelope)
        ):
            raise InvocationAdmissionError("authority_invalid", "invocation_journal_inconsistent")
        reason = row["failure_reason"]
        if reason is not None and not re.fullmatch(r"[a-z0-9_]{1,96}", reason):
            raise InvocationAdmissionError("authority_invalid", "invocation_failure_reason_invalid")
        return InvocationObservation(projection, attempt, float(row["deadline_at"]),
                                     row["supersedes_invocation_id"], reason)

    @staticmethod
    def _event(db: sqlite3.Connection, attempt: InvocationAttempt, phase: str, reason: str | None = None) -> None:
        db.execute("""INSERT INTO invocation_attempt_events
            (invocation_id,attempt_id,phase,attempt_json,failure_reason) VALUES(?,?,?,?,?)""",
            (attempt.invocation_id, attempt.attempt_id, phase, _json(attempt.to_dict()), reason))

    @classmethod
    def _update(cls, db: sqlite3.Connection, attempt: InvocationAttempt, phase: str, reason: str | None = None) -> None:
        if reason is not None and not re.fullmatch(r"[a-z0-9_]{1,96}", reason):
            # A failure code is observation metadata, not an exception body.
            reason = "invocation_failure"
        db.execute("UPDATE invocation_records SET attempt_json=?,failure_reason=? WHERE invocation_id=?",
                   (_json(attempt.to_dict()), reason, attempt.invocation_id))
        cls._event(db, attempt, phase, reason)

    def reserve(
        self, envelope: InvocationEnvelope, attempt: InvocationAttempt, fingerprint: str, *,
        fingerprint_on_previous_executor: Callable[[InvocationEnvelope], str] | None = None,
    ) -> InvocationReservation:
        deadline = envelope.control.deadline_at
        if (deadline is None or not _attempt_matches(envelope, attempt)
                or attempt.outcome != "started" or attempt.dispatched_at is not None):
            raise InvocationAdmissionError("authority_invalid", "durable_reservation_invalid")
        address = _envelope_intent_address(envelope)
        encoded = _json(envelope.to_dict())
        if len(encoded.encode("utf-8")) > _MAX_ENVELOPE_BYTES:
            raise InvocationAdmissionError("authority_invalid", "invocation_envelope_bounds")
        with self._write() as db:
            current = db.execute("SELECT fingerprint,invocation_id FROM invocation_intents WHERE address=?", (address,)).fetchone()
            supersedes = None
            if current is not None:
                row = self._row(db, current["invocation_id"])
                if row is None:
                    raise InvocationAdmissionError("authority_invalid", "invocation_journal_inconsistent")
                original = InvocationEnvelope.from_mapping(json.loads(row["envelope_json"]))
                observation = self._observation(row, original)
                if current["fingerprint"] != fingerprint and (
                    fingerprint_on_previous_executor is None or envelope.logical_target is None or original.logical_target is None
                    or current["fingerprint"] != fingerprint_on_previous_executor(original)
                ):
                    raise InvocationAdmissionError("idempotency_conflict", "admitted_operation_changed")
                previous = observation.attempt
                # The dispatch record preserves ambiguous delivery across
                # waiters, deadlines and Core restarts.
                if (previous.outcome == "started" and previous.dispatched_at is None
                        and self.now() >= observation.deadline_at):
                    previous = replace(previous, outcome="cancelled",
                                       finished_at=max(self.now(), previous.started_at), failure_code="deadline_exceeded")
                    self._update(db, previous, "terminal", "reservation_expired_before_acceptance")
                if (previous.invocation_id == envelope.invocation_id
                        or previous.accepted_at is not None or previous.dispatched_at is not None
                        or previous.outcome not in _TERMINAL):
                    return InvocationReservation(False, observation)
                supersedes = previous.invocation_id
            if self.now() >= deadline:
                raise InvocationAdmissionError("deadline_exceeded", "deadline_before_reservation")
            high = db.execute("SELECT coalesce(max(sequence),0) FROM invocation_attempt_events").fetchone()[0]
            if high >= self.max_events:
                # Never evict an accepted intent merely to admit more effects.
                raise InvocationAdmissionError("binding_unavailable", "invocation_journal_capacity")
            db.execute("""INSERT INTO invocation_records VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)""",
                (envelope.invocation_id, intent_actor(envelope.principal), envelope.principal.subject.ref(),
                 envelope.effective_scope.ref(), address, envelope.digest, encoded, _json(envelope.projection()),
                 _json(attempt.to_dict()), deadline, supersedes))
            db.execute("""INSERT INTO invocation_intents VALUES(?,?,?)
                ON CONFLICT(address) DO UPDATE SET invocation_id=excluded.invocation_id""",
                (address, fingerprint, envelope.invocation_id))
            self._event(db, attempt, "reserved")
            return InvocationReservation(True, InvocationObservation(envelope.projection(), attempt, deadline, supersedes, None))

    def _unaccepted_reservation(self, db: sqlite3.Connection, envelope: InvocationEnvelope,
                                attempt_id: str) -> InvocationAttempt:
        row = self._row(db, envelope.invocation_id)
        if row is None or row["envelope_digest"] != envelope.digest:
            raise InvocationAdmissionError("authority_invalid", "invocation_reservation_missing")
        prior = self._observation(row).attempt
        current = db.execute("SELECT invocation_id FROM invocation_intents WHERE address=?",
                             (row["intent_address"],)).fetchone()
        if (prior.attempt_id != attempt_id or prior.outcome != "started"
                or current is None or current["invocation_id"] != envelope.invocation_id):
            raise InvocationAdmissionError("cancelled", "invocation_reservation_retired")
        return prior

    def record_member_dispatch(self, envelope: InvocationEnvelope, attempt_id: str, *,
                               member_link_ref: str) -> InvocationAttempt:
        """Persist the member send boundary before delivery can become uncertain."""
        if envelope.executor_node_ref == envelope.admitted_by:
            raise InvocationAdmissionError("authority_invalid", "member_dispatch_requires_member_target")
        with self._write() as db:
            prior = self._unaccepted_reservation(db, envelope, attempt_id)
            if prior.dispatched_at is not None:
                raise InvocationAdmissionError("authority_invalid", "member_attempt_already_dispatched")
            now = self.now()
            deadline = envelope.control.deadline_at
            if deadline is None or now >= deadline:
                raise InvocationAdmissionError("deadline_exceeded", "deadline_before_dispatch")
            updated = replace(prior, dispatched_at=now, member_link_ref=member_link_ref)
            self._update(db, updated, "dispatched")
            return updated

    def require_current_member_dispatch(self, invocation_id: str, attempt_id: str, envelope_digest: str, *,
                                        executor_node_ref: str, member_link_ref: str) -> InvocationEnvelope:
        """Resolve one private dispatched intent for its authenticated peer."""
        with self._read() as db:
            row = self._row(db, invocation_id) if db is not None else None
            if row is not None and row["envelope_digest"] == envelope_digest:
                envelope = InvocationEnvelope.from_mapping(json.loads(row["envelope_json"]))
                observed = self._observation(row, envelope)
                attempt = observed.attempt
                if (envelope.executor_node_ref == executor_node_ref and attempt.attempt_id == attempt_id
                        and attempt.outcome == "started" and attempt.dispatched_at is not None
                        and attempt.member_link_ref == member_link_ref and self.now() < observed.deadline_at):
                    active = db.execute("SELECT invocation_id FROM invocation_intents WHERE address=?",
                                        (row["intent_address"],)).fetchone()
                    if active is not None and active["invocation_id"] == invocation_id:
                        return envelope
        raise InvocationAdmissionError("not_authorized", "current_member_dispatch_required")

    def accept(self, envelope: InvocationEnvelope, attempt: InvocationAttempt) -> None:
        with self._write() as db:
            prior = self._unaccepted_reservation(db, envelope, attempt.attempt_id)
            deadline = envelope.control.deadline_at
            if deadline is None or self.now() >= deadline:
                raise InvocationAdmissionError("deadline_exceeded", "deadline_before_acceptance")
            if (attempt.outcome != "accepted"
                    or replace(attempt, accepted_at=None, outcome="started") != prior):
                raise InvocationAdmissionError("authority_invalid", "invocation_acceptance_invalid")
            self._update(db, attempt, "accepted")

    def accept_member_dispatch(self, envelope: InvocationEnvelope, attempt_id: str, *, member_link_ref: str) -> None:
        """Record the receiver's acceptance on the exact dispatched connection."""
        with self._write() as db:
            prior = self._unaccepted_reservation(db, envelope, attempt_id)
            if prior.dispatched_at is None or prior.member_link_ref != member_link_ref:
                raise InvocationAdmissionError("not_authorized", "current_member_dispatch_required")
            now = max(self.now(), prior.dispatched_at)
            if envelope.control.deadline_at is None or now >= envelope.control.deadline_at:
                raise InvocationAdmissionError("deadline_exceeded", "deadline_before_acceptance")
            self._update(db, replace(prior, accepted_at=now, outcome="accepted"), "accepted")

    def settle_member_dispatch(
        self, envelope: InvocationEnvelope, attempt_id: str, *, member_link_ref: str,
        outcome: str, failure_code: str | None = None, result_digest: str | None = None, reason: str | None = None,
    ) -> InvocationAttempt:
        """Apply a bound receiver's terminal reply or record uncertain delivery."""
        with self._write() as db:
            row = self._row(db, envelope.invocation_id)
            if row is None or row["envelope_digest"] != envelope.digest:
                raise InvocationAdmissionError("authority_invalid", "invocation_reservation_missing")
            prior = self._observation(row).attempt
            if (prior.attempt_id != attempt_id or prior.dispatched_at is None
                    or prior.member_link_ref != member_link_ref or outcome not in _TERMINAL):
                raise InvocationAdmissionError("authority_invalid", "member_dispatch_settlement_invalid")
            if prior.outcome in _TERMINAL:
                return prior
            if outcome == "completed" and prior.accepted_at is None:
                raise InvocationAdmissionError("authority_invalid", "attempt_acceptance_missing")
            finished = replace(prior, finished_at=max(self.now(), prior.accepted_at or prior.dispatched_at),
                               outcome=outcome, failure_code=failure_code, result_digest=result_digest)
            self._update(db, finished, "terminal", reason)
            return finished

    def finish(
        self, envelope: InvocationEnvelope, attempt: InvocationAttempt, *, reason: str | None = None,
        verified_member_result: str | None = None,
    ) -> InvocationAttempt:
        with self._write() as db:
            row = self._row(db, envelope.invocation_id)
            if row is None or row["envelope_digest"] != envelope.digest:
                raise InvocationAdmissionError("authority_invalid", "invocation_reservation_missing")
            prior = self._observation(row).attempt
            if prior.attempt_id != attempt.attempt_id:
                raise InvocationAdmissionError("authority_invalid", "invocation_attempt_mismatch")
            if prior.outcome in _TERMINAL:
                return prior
            if (prior.accepted_at != attempt.accepted_at or attempt.outcome not in _TERMINAL
                    or (prior.dispatched_at is not None and prior.accepted_at is None
                        and attempt.outcome != "outcome_unknown")
                    or replace(attempt, finished_at=None, outcome=prior.outcome,
                               failure_code=None, result_digest=None) != prior):
                raise InvocationAdmissionError("authority_invalid", "invocation_terminal_invalid")
            phase = "terminal"
            if verified_member_result is not None:
                if (envelope.executor_node_ref == envelope.admitted_by or prior.dispatched_at is not None
                        or attempt.outcome != "completed" or attempt.result_digest != verified_member_result):
                    raise InvocationAdmissionError("authority_invalid", "member_result_validation_invalid")
                phase = "member_result_verified"
            self._update(db, attempt, phase, reason)
            return attempt

    def current(self, invocation_id: str) -> InvocationObservation | None:
        """Private receiver/replay observation; not a public auth boundary."""
        with self._read() as db:
            row = self._row(db, invocation_id) if db is not None else None
            return self._observation(row) if row is not None else None

    def continuation_parent(self, invocation_id: str, envelope_digest: str) -> InvocationEnvelope:
        """Resolve private evidence from a committed continuation registration."""
        with self._read() as db:
            row = self._row(db, invocation_id) if db is not None else None
            if row is not None and row["envelope_digest"] == envelope_digest:
                envelope = InvocationEnvelope.from_mapping(json.loads(row["envelope_json"]))
                observation = self._observation(row, envelope)
                if observation.attempt.accepted_at is not None and observation.attempt.outcome in {
                    "accepted", "completed", "outcome_unknown",
                }:
                    return envelope
        raise InvocationAdmissionError("authority_invalid", "continuation_parent_unavailable")

    def has_intent(self, principal: InvocationPrincipal, scope: ScopeRef, key: str) -> bool:
        with self._read() as db:
            return db is not None and db.execute(
                "SELECT 1 FROM invocation_intents WHERE address=?", (intent_address(principal, scope, key),),
            ).fetchone() is not None

    def observe(self, principal: InvocationPrincipal, scope: ScopeRef, *,
                invocation_id: str | None = None, key: str | None = None) -> InvocationObservation | None:
        if (invocation_id is None) == (key is None):
            raise ValueError("one invocation observation selector required")
        with self._read() as db:
            row = self._scoped_row(db, principal, scope, invocation_id, key) if db is not None else None
            return self._observation(row) if row is not None else None

    def project_result(self, observation: InvocationObservation) -> dict[str, Any]:
        retained = invocation_responses.retains(self, observation.attempt.invocation_id)
        return observation.projection(response_retained=retained)

    def member_reconciliation_target(
        self, principal: InvocationPrincipal, scope: ScopeRef, *, invocation_id: str | None = None, key: str | None = None,
    ) -> MemberReconciliationTarget | None:
        with self._read() as db:
            row = self._scoped_row(db, principal, scope, invocation_id, key) if db is not None else None
            if row is None:
                return None
            envelope = InvocationEnvelope.from_mapping(json.loads(row["envelope_json"]))
            return MemberReconciliationTarget(self._observation(row, envelope), envelope.digest, envelope.admitted_by)

    def member_terminal_outcome(
        self, invocation_id: str, attempt_id: str, envelope_digest: str, *, admitted_by: str, executor_node_ref: str,
    ) -> MemberTerminalOutcome | None:
        """Find one terminal receiver record for its authenticated origin."""
        with self._read() as db:
            row = self._row(db, invocation_id) if db is not None else None
            if row is None or row["envelope_digest"] != envelope_digest or admitted_by == executor_node_ref:
                return None
            envelope = InvocationEnvelope.from_mapping(json.loads(row["envelope_json"]))
            observed = self._observation(row, envelope)
            attempt = observed.attempt
            if (envelope.admitted_by != admitted_by or envelope.executor_node_ref != executor_node_ref
                    or attempt.attempt_id != attempt_id or attempt.dispatched_at is not None
                    or attempt.outcome not in _DEFINITE_TERMINAL):
                return None
            if attempt.outcome == "completed":
                terminal = db.execute("""SELECT phase,attempt_json FROM invocation_attempt_events
                    WHERE invocation_id=? ORDER BY sequence DESC LIMIT 1""", (invocation_id,)).fetchone()
                if terminal is None or terminal["phase"] != "member_result_verified" or terminal["attempt_json"] != row["attempt_json"]:
                    return None
            return MemberTerminalOutcome(attempt, observed.failure_reason)

    def reconcile_member_outcome(
        self, principal: InvocationPrincipal, scope: ScopeRef, target: MemberReconciliationTarget, received: MemberTerminalOutcome,
    ) -> tuple[InvocationObservation | None, bool]:
        """Resolve one ambiguous dispatched attempt without re-admitting its intent."""
        invocation_id = target.observation.attempt.invocation_id
        with self._write() as db:
            row = self._scoped_row(db, principal, scope, invocation_id, None)
            if row is None:
                return None, False
            observed = self._observation(row)
            prior = observed.attempt
            terminal = received.attempt
            if (row["envelope_digest"] != target.envelope_digest or prior.attempt_id != target.observation.attempt.attempt_id
                    or terminal.invocation_id != invocation_id or terminal.attempt_id != prior.attempt_id
                    or terminal.ordinal != prior.ordinal or terminal.node_ref != prior.node_ref
                    or terminal.runtime_root_ref != prior.runtime_root_ref or terminal.dispatched_at is not None
                    or prior.dispatched_at is None or terminal.outcome not in _DEFINITE_TERMINAL):
                raise InvocationAdmissionError("authority_invalid", "member_outcome_attempt_mismatch")
            if prior.outcome != "outcome_unknown" and (prior.outcome in _TERMINAL or self.now() < observed.deadline_at):
                return observed, False
            if (prior.accepted_at is not None and terminal.accepted_at is None
                    or terminal.outcome == "completed" and prior.accepted_at is None):
                raise InvocationAdmissionError("authority_invalid", "member_outcome_acceptance_mismatch")
            reconciled = replace(prior, outcome=terminal.outcome, failure_code=terminal.failure_code,
                                 result_digest=terminal.result_digest,
                                 finished_at=max(self.now(), prior.finished_at or prior.accepted_at or prior.dispatched_at))
            self._update(db, reconciled, "reconciled", received.failure_reason)
            return self._observation(self._row(db, invocation_id)), True

    def cancel_unaccepted(self, principal: InvocationPrincipal, scope: ScopeRef, invocation_id: str) -> InvocationObservation | None:
        """Cancel one queued reservation; cannot assert accepted effects stopped."""
        if not self.path.is_file():
            return self.observe(principal, scope, invocation_id=invocation_id)
        with self._write() as db:
            row = self._row(db, invocation_id)
            if row is None or (row["actor_ref"], row["subject_ref"], row["scope_ref"]) != (
                intent_actor(principal), principal.subject.ref(), scope.ref(),
            ):
                return None
            attempt = self._observation(row).attempt
            if attempt.outcome == "started" and attempt.dispatched_at is None:
                cancelled = replace(attempt, outcome="cancelled", failure_code="cancelled",
                                    finished_at=max(self.now(), attempt.started_at))
                self._update(db, cancelled, "terminal", "cancelled_before_acceptance")
                return self._observation(self._row(db, invocation_id))
            return self._observation(row)


class InvocationResponseBuffer:
    """Bounded process-local delivery buffer, not a replay authority."""

    def __init__(self, *, max_bytes: int = 8 * 1024 * 1024, max_item_bytes: int = 256 * 1024, ttl_s: float = 180):
        self.max_bytes, self.max_item_bytes, self.ttl_s = max_bytes, max_item_bytes, ttl_s
        self._entries: OrderedDict[tuple[str, str], tuple[float, bytes]] = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()
        self._active: set[tuple[str, str]] = set()

    def _key(self, journal: InvocationJournal, invocation_id: str) -> tuple[str, str]:
        return str(journal.path), invocation_id

    def active(self, journal: InvocationJournal, invocation_id: str, value: bool | None = None) -> bool:
        key = self._key(journal, invocation_id)
        with self._lock:
            if value is True:
                self._active.add(key)
            elif value is False:
                self._active.discard(key)
            return key in self._active

    def put(self, journal: InvocationJournal, invocation_id: str, response: Mapping[str, Any]) -> None:
        try:
            raw = _json(response).encode("utf-8")
        except (ValueError, TypeError, OverflowError):
            # Completion metadata is sufficient to prevent re-execution.
            # A non-bufferable body remains the current delivery's concern.
            return
        if len(raw) > self.max_item_bytes or len(raw) > self.max_bytes:
            return
        key = self._key(journal, invocation_id)
        with self._lock:
            previous = self._entries.pop(key, None)
            if previous is not None:
                self._size -= len(previous[1])
            self._entries[key] = (time.monotonic() + self.ttl_s, raw)
            self._size += len(raw)
            while self._entries and (self._size > self.max_bytes or len(self._entries) > 128):
                _, (_, removed) = self._entries.popitem(last=False)
                self._size -= len(removed)

    def get(self, journal: InvocationJournal, invocation_id: str) -> dict[str, Any] | None:
        key = self._key(journal, invocation_id)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry[0] <= time.monotonic():
                self._entries.pop(key, None)
                self._size -= len(entry[1])
                return None
            raw = entry[1]
        # The cached body is immutable; never hold the cross-request lock
        # while decoding a potentially large result.
        return json.loads(raw)

    def retains(self, journal: InvocationJournal, invocation_id: str) -> bool:
        key = self._key(journal, invocation_id)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return False
            if entry[0] <= time.monotonic():
                self._entries.pop(key, None)
                self._size -= len(entry[1])
                return False
            return True


invocation_responses = InvocationResponseBuffer()
