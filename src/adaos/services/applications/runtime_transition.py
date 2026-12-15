"""Durable fail-closed cutover journal for admitted Application lifecycle effects.

Effects must be idempotent by their supplied operation key. Their receipts contain
identities/checksums only, never business records, settings values or credentials.
The journal does not claim to drain workers that bypass native execution leases.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
import hashlib
import json
import os
import uuid
from typing import Any

from adaos.domain.application import RuntimeSelection, SelectedRuntimeEdition, utc_now
from adaos.services.artifact_pipeline.storage import mutation_lock
from .runtime_channel import (
    ApplicationRuntimeChannel, RuntimeChannelConflict, RuntimeChannelSnapshot,
    decode_runtime_target,
)


@dataclass(frozen=True)
class TransitionStep:
    step_id: str
    apply: Callable[[str], Mapping[str, Any]]


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def reviewed_source_channel(application_id: str, intent: Mapping) -> RuntimeChannelSnapshot:
    """Decode retained source identity, not a fresh execution/admission result."""
    values = tuple(RuntimeSelection.from_mapping(item) for item in intent["expected"])
    review = intent.get("expected_channel")
    return (RuntimeChannelSnapshot.from_review(application_id, values, review)
            if review is not None else RuntimeChannelSnapshot.from_legacy(application_id, values))


def _project_target(values: Sequence[RuntimeSelection],
                    target: RuntimeSelection | SelectedRuntimeEdition) -> tuple[RuntimeSelection, ...]:
    """Replace real placements; only an actual placement target may add one."""
    target_webspace = target.webspace_id if isinstance(target, RuntimeSelection) else None
    projected = tuple(replace(item, source=target.source, release_digest=target.release_digest,
                    runtime_root_ref=target.runtime_root_ref, revision=item.revision + 1,
                    updated_at=target.updated_at) for item in values if item.webspace_id != target_webspace)
    return (*projected, target) if isinstance(target, RuntimeSelection) else projected


class ApplicationRuntimeTransition:
    def __init__(self, channel: ApplicationRuntimeChannel):
        self.channel = channel

    def get(self, operation_id: str) -> dict[str, Any] | None:
        """Read exact transition evidence without initializing or admitting runtime."""
        if not self.channel.path.is_file():
            return None
        with self.channel._connection() as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='transitions'").fetchone():
                return None
            row = connection.execute("SELECT document FROM transitions WHERE operation_id=?", (operation_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def run(self, operation_id: str, *, contract_digest: str,
            expected: Sequence[RuntimeSelection], target: RuntimeSelection | SelectedRuntimeEdition,
            steps: Sequence[TransitionStep], publication_review: Mapping | None = None,
            expected_channel: Mapping | None = None, source_guard: Callable = nullcontext) -> dict[str, Any]:
        from .transition_observation import transition_worker
        worker_id = uuid.uuid4().hex
        transition_worker(operation_id, worker_id, 1)
        try:
            return self._run(operation_id, contract_digest=contract_digest, expected=expected,
                target=target, steps=steps, worker_id=worker_id, publication_review=publication_review,
                expected_channel=expected_channel, source_guard=source_guard)
        finally:
            transition_worker(operation_id, worker_id, -1)

    def _run(self, operation_id: str, *, contract_digest: str,
             expected: Sequence[RuntimeSelection], target: RuntimeSelection | SelectedRuntimeEdition,
             steps: Sequence[TransitionStep], worker_id: str, publication_review: Mapping | None = None,
             expected_channel: Mapping | None = None, source_guard: Callable = nullcontext) -> dict[str, Any]:
        """Resume exact immutable intent; commit channel and completion together.

        Caller supplies already admitted/verified effects. A failed/unknown effect
        leaves a persistent fence. Recovery replays the same operation, not a new
        candidate, and must reconcile an effect whose receipt was not committed.
        """
        if (not operation_id or not contract_digest.startswith("sha256:")
                or len(contract_digest) != 71 or any(c not in "0123456789abcdef" for c in contract_digest[7:]) or not steps
                or any(not step.step_id for step in steps)
                or len({step.step_id for step in steps}) != len(steps)):
            raise ValueError("Exact transition identity, contract digest and unique steps are required")
        values = tuple(expected)
        self.channel._validate(values)
        if isinstance(target, SelectedRuntimeEdition):
            if expected_channel is None:
                raise RuntimeChannelConflict("A logical target requires an exact reviewed channel")
            source = RuntimeChannelSnapshot.from_review(self.channel.application_id, values, expected_channel)
            expected_target_revision = source.edition_revision + int(
                source.selected_edition is None or not source.selected_edition.matches(target))
        else:
            current = next((item for item in values if item.webspace_id == target.webspace_id), None)
            expected_target_revision = (current.revision if current else 0) + 1
        if target.application_id != self.channel.application_id or target.revision != expected_target_revision:
            raise ValueError("Target identity/revision does not match the reviewed selection")
        intent = {"contract_digest": contract_digest,
                  "expected": sorted([item.to_dict() for item in values], key=lambda item: item["webspace_id"]),
                  "target": target.to_dict(), "steps": [step.step_id for step in steps]}
        if publication_review is not None:
            intent["publication_review"] = dict(publication_review)
        if expected_channel is not None:
            intent["expected_channel"] = dict(expected_channel)
        with mutation_lock(self.channel.path.with_suffix(".transition.lock")), source_guard():
            record = self._begin(operation_id, intent, values)
            fingerprint = record["fingerprint"]
            if record.get("aborted") or record.get("recovery"):
                raise RuntimeChannelConflict("Transition was cancelled or is recovering; do not resume its effects")
            if record["completed"]:
                return record
            for step in steps:
                if step.step_id in record["receipts"]:
                    continue
                # Persist the attempted step before invoking code: lost acknowledgements
                # must be reconciled by the same effect key after process recovery.
                record["running_step"] = step.step_id
                record["progress"] = {"state": "applying", "worker_pid": os.getpid(), "worker_id": worker_id, "updated_at": utc_now()}
                self._write(operation_id, record)
                key = hashlib.sha256(_json([self.channel.application_id, operation_id, fingerprint, step.step_id]).encode("utf-8")).hexdigest()
                try:
                    receipt = dict(step.apply(key))
                    if receipt.get("ok") is not True:
                        raise RuntimeChannelConflict("Transition effect is not verified; runtime remains fenced")
                    if len(_json(receipt).encode("utf-8")) > 65536:
                        raise ValueError("Transition receipt exceeds the metadata bound")
                except BaseException as exc:
                    record["progress"] = {"state": "recovery_required", "updated_at": utc_now(),
                        "failure": {"code": "TransitionStepFailed", "exception_type": type(exc).__name__}}
                    self._write(operation_id, record)
                    raise
                record["receipts"][step.step_id] = receipt
                record["running_step"] = None
                self._write(operation_id, record)
            projected = _project_target(values, target)
            with self.channel._connection() as connection:
                connection.execute("BEGIN EXCLUSIVE")
                actual = self.channel._decode_snapshot(connection.execute("SELECT document FROM channel WHERE id=1").fetchone()[0])
                if not actual.matches_review(values, record["intent"].get("expected_channel"), retained_fence=True):
                    raise RuntimeChannelConflict("Channel changed during fenced transition")
                committed = actual.with_edition(target, projected)
                record["completed"] = True
                record["completed_channel"] = committed.review_payload()
                record["progress"] = {"state": "succeeded", "updated_at": utc_now()}
                connection.execute("UPDATE transitions SET completed=1, document=? WHERE operation_id=?", (_json(record), operation_id))
                self.channel._commit_snapshot(connection, committed)
            return record

    def current(self, operation_id: str) -> dict[str, Any] | None:
        """Follow reviewed replacements; retain each cancelled journal in history."""
        current = self.get(operation_id)
        if current is None:
            return None
        prefix = operation_id + ":attempt:"
        with self.channel._connection() as connection:
            records = [json.loads(row[0]) for row in connection.execute(
                "SELECT document FROM transitions WHERE substr(operation_id,1,?)=?", (len(prefix), prefix))]
        while current.get("aborted"):
            children = [record for record in records
                if (record.get("intent", {}).get("publication_review") or {}).get("previous_operation_id") == current["operation_id"]
                and record["intent"].get("contract_digest") == current["intent"].get("contract_digest")
                and record["intent"].get("target", {}).get("release_digest") == current["intent"].get("target", {}).get("release_digest")]
            if not children:
                break
            if len(children) != 1:
                raise RuntimeChannelConflict("Stable recovery has conflicting reviewed attempts")
            current = children[0]
            records.remove(current)
        return current

    def abort(self, operation_id: str, *, contract_digest: str,
              steps: Sequence[TransitionStep], source_guard: Callable = nullcontext) -> dict[str, Any]:
        """Recover only an unfinished operation to its unchanged source channel.

        The admitted coordinator must verify/restore source data, configuration
        and code before acknowledging recovery. A failed recovery retains the
        fence and exact replay intent. Aborted is never successful completion.
        """
        if not steps or any(not step.step_id for step in steps) or len({step.step_id for step in steps}) != len(steps):
            raise ValueError("Recovery requires unique verified steps")
        # Match publication's order: Application transition, then source writer.
        with mutation_lock(self.channel.path.with_suffix(".transition.lock")), source_guard():
            record = self.get(operation_id)
            if not record or record["intent"]["contract_digest"] != contract_digest:
                raise RuntimeChannelConflict("Recovery requires the exact retained transition contract")
            if record["completed"]:
                raise RuntimeChannelConflict("Completed transition requires a separate reviewed channel change")
            intent = {"steps": [step.step_id for step in steps], "source": record["intent"]["expected"]}
            review = record["intent"].get("expected_channel")
            if review is not None:
                intent["source_channel"] = review
            recovery = record.get("recovery")
            if recovery and recovery["intent"] != intent:
                raise RuntimeChannelConflict("Retained recovery intent changed")
            if record.get("aborted"):
                return record
            source = tuple(RuntimeSelection.from_mapping(item) for item in intent["source"])
            actual = self.channel.read_snapshot()
            if actual is None or not actual.matches_review(source, review, retained_fence=True):
                raise RuntimeChannelConflict("Recovery source channel changed")
            if recovery is None:
                recovery = {"intent": intent, "receipts": {}, "running_step": None}
                record["recovery"] = recovery
                self._write(operation_id, record)
            for step in steps:
                # Recheck the final verifier after every recovery interruption,
                # even if its previous acknowledgement survived the crash.
                if step.step_id in recovery["receipts"] and step is not steps[-1]:
                    continue
                recovery["running_step"] = step.step_id
                self._write(operation_id, record)
                key = hashlib.sha256(_json([operation_id, record["fingerprint"], "abort", step.step_id]).encode("utf-8")).hexdigest()
                receipt = dict(step.apply(key))
                if receipt.get("ok") is not True or len(_json(receipt).encode("utf-8")) > 65536:
                    raise RuntimeChannelConflict("Recovery is not verified; runtime remains fenced")
                recovery["receipts"][step.step_id] = receipt
                recovery["running_step"] = None
                self._write(operation_id, record)
            with self.channel._connection() as connection:
                connection.execute("BEGIN EXCLUSIVE")
                actual = self.channel._decode_snapshot(connection.execute("SELECT document FROM channel WHERE id=1").fetchone()[0])
                if not actual.matches_review(source, review, retained_fence=True):
                    raise RuntimeChannelConflict("Recovery source channel changed")
                record["aborted"] = True
                recovery["completed_at"] = utc_now()
                recovery["observed_channel"] = actual.review_payload()
                connection.execute("UPDATE transitions SET document=? WHERE operation_id=? AND completed=0", (_json(record), operation_id))
                self.channel._commit_snapshot(connection, actual, write_document=False)
            return record

    def reject_completed(self, operation_id: str, *, contract_digest: str,
                         steps: Sequence[TransitionStep],
                         source_guard: Callable = nullcontext,
                         restore_source: bool = True,
                         expected_current: Sequence[RuntimeSelection] | None = None,
                         expected_current_channel: Mapping | None = None,
                         restored_source: RuntimeSelection | SelectedRuntimeEdition | None = None) -> dict[str, Any]:
        """Compensate a completed Beta selection without reversing Beta data.

        The original Stable data was only snapshotted during Beta preparation,
        so rejection restores the retained source channel and deactivates Beta
        configuration while leaving isolated Beta data available for diagnosis.
        An unpublished Application has an empty source channel.
        """
        if not steps or any(not step.step_id for step in steps) or len({step.step_id for step in steps}) != len(steps):
            raise ValueError("Beta rejection requires unique verified steps")
        with mutation_lock(self.channel.path.with_suffix(".transition.lock")), source_guard():
            origin = self.get(operation_id)
            if not origin or origin["intent"]["contract_digest"] != contract_digest:
                raise RuntimeChannelConflict("Beta rejection requires the exact retained transition contract")
            if not origin["completed"] or origin.get("aborted"):
                raise RuntimeChannelConflict("Only a completed Beta selection can be rejected")
            source = reviewed_source_channel(self.channel.application_id, origin["intent"])
            expected = source.placements
            target = decode_runtime_target(origin["intent"]["target"])
            selected = _project_target(expected, target)
            if expected_current is None and expected_current_channel is None:
                # A direct origin-based rejection can reuse its own exact
                # retained completion witness, not reconstruct a fresh
                # review from a placement list that might have undergone ABA.
                expected_current_channel = origin.get("completed_channel")
            if expected_current is not None:
                selected = tuple(expected_current)
                self.channel._validate(selected)
            if expected_current_channel is not None:
                reviewed = RuntimeChannelSnapshot.from_review(self.channel.application_id, selected, expected_current_channel)
                if reviewed.selected_edition is None or not reviewed.selected_edition.matches(target):
                    raise RuntimeChannelConflict("Retire only the exact current Candidate channel")
            elif not selected or any((item.source, item.runtime_root_ref, item.release_digest) != (
                    target.source, target.runtime_root_ref, target.release_digest) for item in selected):
                raise RuntimeChannelConflict("Retire only the exact current Candidate channel")
            active_by_webspace = {item.webspace_id: item for item in selected}
            restored_target = source.selected_edition if restore_source else None
            restored = tuple(
                replace(item, revision=active_by_webspace[item.webspace_id].revision + 1,
                        updated_at=target.updated_at)
                for item in expected
            ) if expected_current is None and restored_target is not None else ()
            if expected_current is not None and restored_target is not None:
                restored = tuple(replace(item, source=restored_target.source, release_digest=restored_target.release_digest,
                    runtime_root_ref=restored_target.runtime_root_ref, revision=item.revision + 1,
                    updated_at=target.updated_at) for item in selected)
            if restored_source is not None:
                if restored_source.application_id != self.channel.application_id:
                    raise RuntimeChannelConflict("Restored source belongs to another Application")
                restored_target = restored_source
                restored = tuple(replace(item, source=restored_source.source,
                    release_digest=restored_source.release_digest, runtime_root_ref=restored_source.runtime_root_ref,
                    revision=item.revision + 1, updated_at=target.updated_at) for item in selected)
            rejection_id = operation_id + (":rejected" if restore_source else ":retired")
            if restored_source is not None:
                rejection_id = operation_id + ":restore:" + hashlib.sha256(
                    _json([restored_source.source, restored_source.release_digest, restored_source.runtime_root_ref]).encode()).hexdigest()[:16]
            intent = {
                "contract_digest": contract_digest,
                "source_operation_id": operation_id,
                "expected": [item.to_dict() for item in selected],
                "restored": [item.to_dict() for item in restored],
                "steps": [step.step_id for step in steps],
            }
            if expected_current_channel is not None:
                intent["expected_channel"] = dict(expected_current_channel)

            def bind_restore(snapshot):
                if snapshot.selected_edition is None or not snapshot.selected_edition.matches(target):
                    raise RuntimeChannelConflict("Retire only the exact current Candidate channel")
                intent["restored_edition"] = (SelectedRuntimeEdition(
                    restored_target.application_id, restored_target.source, restored_target.release_digest,
                    restored_target.runtime_root_ref, snapshot.edition_revision + int(
                        not snapshot.selected_edition.matches(restored_target)), target.updated_at,
                ).to_dict() if restored_target is not None else None)

            record = self._begin(rejection_id, intent, selected,
                                 schema="adaos.application.runtime_rejection.v1", bind_restore=bind_restore)
            fingerprint = record["fingerprint"]
            if record["completed"]:
                return record
            for step in steps:
                if step.step_id in record["receipts"]:
                    continue
                record["running_step"] = step.step_id
                self._write(rejection_id, record)
                key = hashlib.sha256(_json([rejection_id, fingerprint, step.step_id]).encode("utf-8")).hexdigest()
                receipt = dict(step.apply(key))
                if receipt.get("ok") is not True or len(_json(receipt).encode("utf-8")) > 65536:
                    raise RuntimeChannelConflict("Beta rejection is not verified; runtime remains fenced")
                record["receipts"][step.step_id] = receipt
                record["running_step"] = None
                self._write(rejection_id, record)
            with self.channel._connection() as connection:
                connection.execute("BEGIN EXCLUSIVE")
                actual = self.channel._decode_snapshot(connection.execute("SELECT document FROM channel WHERE id=1").fetchone()[0])
                if not actual.matches_review(selected, record["intent"].get("expected_channel"), retained_fence=True):
                    raise RuntimeChannelConflict("Application channel changed during Beta rejection")
                committed = actual.with_edition(restored_target, restored)
                record["completed"] = True
                record["completed_channel"] = committed.review_payload()
                connection.execute("UPDATE transitions SET completed=1, document=? WHERE operation_id=?", (_json(record), rejection_id))
                self.channel._commit_snapshot(connection, committed)
            return record

    def _begin(self, operation_id, intent, expected, *, schema="adaos.application.runtime_transition.v1",
               bind_restore=None):
        with self.channel._connection() as connection:
            self.channel._initialize_reviewed(connection, expected, intent.get("expected_channel"))
            connection.execute("BEGIN EXCLUSIVE")
            connection.execute("CREATE TABLE IF NOT EXISTS transitions (operation_id TEXT PRIMARY KEY, completed INTEGER NOT NULL, document TEXT NOT NULL)")
            # Prepare the addressed channel under its existing owner write.
            # Execution checks the pending subset without walking its history.
            connection.execute(
                "CREATE INDEX IF NOT EXISTS transitions_pending ON transitions (completed) WHERE completed=0"
            )
            row = connection.execute("SELECT document FROM transitions WHERE operation_id=?", (operation_id,)).fetchone()
            if row:
                record = json.loads(row[0])
                # Compatibility callers can resume the exact header captured
                # by their original journal. Old retained journals have no
                # header: do not alter their fingerprint or effect keys.
                if "expected_channel" not in intent and "expected_channel" in record["intent"]:
                    intent["expected_channel"] = record["intent"]["expected_channel"]
                if bind_restore is not None and "restored_edition" in record["intent"]:
                    bind_restore(RuntimeChannelSnapshot.from_review(self.channel.application_id, expected,
                                                                  intent["expected_channel"]))
                fingerprint = hashlib.sha256(_json(intent).encode("utf-8")).hexdigest()
                if record["fingerprint"] != fingerprint:
                    raise RuntimeChannelConflict("Transition operation was reused with different intent")
                if not record.get("completed") and not record.get("aborted"):
                    actual = self.channel._decode_snapshot(connection.execute("SELECT document FROM channel WHERE id=1").fetchone()[0])
                    if not actual.matches_review(expected, intent.get("expected_channel"), retained_fence=True):
                        raise RuntimeChannelConflict("Channel changed before transition recovery")
                connection.commit()
                return record
            self.channel._assert_available(connection)
            actual = self.channel._decode_snapshot(connection.execute("SELECT document FROM channel WHERE id=1").fetchone()[0])
            if not actual.matches_review(expected, intent.get("expected_channel")):
                raise RuntimeChannelConflict("Channel changed before transition; review the current release")
            intent["expected_channel"] = actual.review_payload()
            if bind_restore is not None:
                bind_restore(actual)
            fingerprint = hashlib.sha256(_json(intent).encode("utf-8")).hexdigest()
            record = {"schema": schema, "operation_id": operation_id,
                      "fingerprint": fingerprint, "intent": intent, "completed": False,
                      "receipts": {}, "running_step": None}
            connection.execute("INSERT INTO transitions VALUES (?, 0, ?)", (operation_id, _json(record)))
            self.channel._commit_snapshot(connection, actual, write_document=False)
            return record

    def retire_reviewed(self, operation_id: str, *, contract_digest: str,
                        expected: Sequence[RuntimeSelection], steps: Sequence[TransitionStep],
                        expected_channel: Mapping | None = None) -> dict:
        """Fence before aggregate uninstall effects; keep the fence on doubt.

        Recovery receives the same reviewed steps. A step with an unknown
        external outcome must observe its receipt, never blindly replay it.
        """
        values = tuple(expected)
        self.channel._validate(values)
        if not steps or not contract_digest.startswith("sha256:"):
            raise ValueError("Exact retirement contract and effects required")
        intent = {"contract_digest": contract_digest, "expected": [s.to_dict() for s in values],
                  "restored": [], "steps": [s.step_id for s in steps]}
        if expected_channel is not None:
            intent["expected_channel"] = dict(expected_channel)
        with mutation_lock(self.channel.path.with_suffix(".transition.lock")):
            record = self._begin(operation_id, intent, values)
            fingerprint = record["fingerprint"]
            if record.get("completed"):
                return record
            for step in steps:
                if step.step_id in record["receipts"]:
                    continue
                record["running_step"] = step.step_id
                self._write(operation_id, record)
                receipt = dict(step.apply(hashlib.sha256(_json([operation_id, fingerprint, step.step_id]).encode()).hexdigest()))
                if receipt.get("ok") is not True or len(_json(receipt).encode()) > 65536:
                    raise RuntimeChannelConflict("Retirement effect not verified; runtime remains fenced")
                record["receipts"][step.step_id] = receipt
                record["running_step"] = None
                self._write(operation_id, record)
            with self.channel._connection() as db:
                db.execute("BEGIN EXCLUSIVE")
                actual = self.channel._decode_snapshot(db.execute("SELECT document FROM channel WHERE id=1").fetchone()[0])
                if not actual.matches_review(values, record["intent"].get("expected_channel"), retained_fence=True):
                    raise RuntimeChannelConflict("Channel changed during retirement")
                committed = actual.with_edition(None, ())
                record["completed"] = True
                record["completed_channel"] = committed.review_payload()
                db.execute("UPDATE transitions SET completed=1,document=? WHERE operation_id=?", (_json(record), operation_id))
                self.channel._commit_snapshot(db, committed)
            return record

    def _write(self, operation_id, record):
        with self.channel._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute("UPDATE transitions SET document=? WHERE operation_id=? AND completed=0", (_json(record), operation_id))
            if cursor.rowcount != 1:
                raise RuntimeChannelConflict("Transition journal changed")
            connection.commit()
