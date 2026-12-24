"""Bind a fresh Stable cutover to a reviewed Core intent after verified recovery."""

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import hashlib
from pathlib import Path
from typing import Any, Mapping

from adaos.domain.application import utc_now
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from .recovery_storage import ApplicationRecoveryStorage
from .runtime_channel import RuntimeChannelConflict
from .runtime_transition import ApplicationRuntimeTransition


_REVIEW: ContextVar[dict | None] = ContextVar("application_publication_review", default=None)
_SCHEMA = "adaos.application.stable_adoption_attempt.v1"


def reviewed_genesis_base_admission(state_dir: Path, candidate, stable) -> dict | None:
    """Bridge a legacy unpublished base only to the baseline actually confirmed by Core."""
    from .store import ApplicationStore
    from adaos.services.artifact_pipeline.candidates import GENESIS_RELEASE_DIGEST
    review = _REVIEW.get()
    source = candidate.verification_source_ref or candidate.source_ref
    if (not review or stable is None or candidate.base_release_digest != GENESIS_RELEASE_DIGEST
            or source.forge != 'content-addressed-dev'
            or candidate.status not in {'accepted', 'stale'}
            or candidate.status == 'stale' and candidate.stale_reason != 'base_release_moved'):
        return None
    store = ApplicationStore(state_dir)
    try:
        op = store.get_operation(review['operation_id'])
        app = store.get_application(op.application_id)
        installation = store.get_installation(op.application_id)
    except FileNotFoundError:
        return None
    digest = stable.release_digest or stable.computed_digest()
    if (op.status not in {'applying', 'reconciling'} or op.plan.get('action') != 'promote_stable'
            or canonical_payload_digest(op.plan) != op.plan_digest
            or op.result.get('confirmation') != {'confirmed': True, 'plan_digest': op.plan_digest,
                'actor_ref': op.actor_ref, 'subnet_ref': op.subnet_ref}
            or app.publisher_ref != op.subnet_ref or app.legacy_project_id != candidate.project_id
            or op.plan.get('candidate_id') != candidate.candidate_id
            or op.plan.get('candidate_digest') != candidate.digest
            or op.plan.get('release_digest') != candidate.release_digest
            or op.plan.get('stable_release_digest') != digest
            or installation.status != 'active' or installation.installed_release_digest != digest
            or not any(t.status == 'accepted' and t.candidate_digest == candidate.digest for t in candidate.trials)):
        return None
    return {'schema': 'adaos.artifact.reviewed_genesis_base_admission.v1',
        'operation_id': op.operation_id, 'plan_digest': op.plan_digest,
        'candidate_digest': candidate.digest, 'release_digest': candidate.release_digest,
        'original_base_digest': candidate.base_release_digest,
        'reviewed_base_digest': digest, 'reviewed_base_source_revision': stable.source_ref.revision}


class PublicationReviewRequired(RuntimeChannelConflict):
    def result(self):
        return {"ok": False, "status": "blocked", "error": "cancelled_publication_requires_new_review",
            "message": str(self)}


def observed_recovered_adoption(state_dir: Path, application_id: str, candidate_id: str) -> str | None:
    from .runtime_channel import ApplicationRuntimeChannel
    runner = ApplicationRuntimeTransition(ApplicationRuntimeChannel(state_dir, application_id))
    record = runner.current(f"application-stable:{application_id}:{candidate_id}")
    return canonical_payload_digest(record) if record and record.get("aborted") else None


@contextmanager
def reviewed_publication(operation: Mapping[str, Any]):
    """Called only after Core admits the stored publisher/actor/intent."""
    intent = operation.get("intent") or operation.get("plan") or {}
    review = None
    if operation.get("action") == "promote_stable" and intent.get("candidate_id"):
        review = {"operation_id": operation["operation_id"], "application_id": operation["application_id"],
            "candidate_id": intent["candidate_id"], "actor_ref": operation["actor_ref"],
            "recovery_digest": operation.get("recovered_adoption_digest", intent.get("recovered_adoption_digest")),
            "expected_channel": intent.get("expected_channel"),
            "expected_selections": intent.get("expected_selections")}
    token = _REVIEW.set(review)
    try:
        yield
    finally:
        _REVIEW.reset(token)


def current_publication_channel_review(application_id: str, candidate_id: str):
    """Carry the Core review to the native data owner, not a new admission."""
    review = _REVIEW.get()
    if review is None or review.get("expected_channel") is None:
        return None
    if (review["application_id"], review["candidate_id"]) != (application_id, candidate_id):
        raise RuntimeChannelConflict("Publication review belongs to another Candidate")
    from adaos.domain.application import RuntimeSelection
    from .runtime_channel import RuntimeChannelSnapshot
    return RuntimeChannelSnapshot.from_review(application_id,
        tuple(RuntimeSelection.from_mapping(item) for item in review["expected_selections"]),
        review["expected_channel"])


class StableAdoptionAttempts:
    def __init__(self, lifecycle):
        self.lifecycle = lifecycle
        self.storage = ApplicationRecoveryStorage(lifecycle.private)
        self.root = lifecycle.recovery / "stable-attempts"
        self.base = f"application-stable:{lifecycle.application_id}:{lifecycle.candidate_id}"
        self.runner = ApplicationRuntimeTransition(lifecycle.channel)

    def _identity(self):
        value = self.lifecycle
        return {"schema": _SCHEMA, "application_id": value.application_id,
            "candidate_id": value.candidate_id, "release_digest": value.release_digest,
            "contract_digest": value._contract(), "base_operation_id": self.base}

    def _recovered(self, record):
        recovery = (record or {}).get("recovery") or {}
        steps = (recovery.get("intent") or {}).get("steps") or []
        receipts = recovery.get("receipts") or {}
        intent = (record or {}).get("intent") or {}
        target = intent.get("target") or {}
        from .runtime_transition import reviewed_source_channel
        try:
            source = reviewed_source_channel(self.lifecycle.application_id, intent).selected_edition
        except (KeyError, ValueError, RuntimeChannelConflict):
            source = None
        if (not record or not record.get("aborted") or record.get("completed")
                or recovery.get("running_step") or not steps
                or any((receipts.get(step) or {}).get("ok") is not True for step in steps)
                or intent.get("contract_digest") != self.lifecycle._contract()
                or target.get("release_digest") != self.lifecycle.release_digest
                or target.get("runtime_root_ref") != "workspace" or source is None
                or source.source != "local_trial" or source.runtime_root_ref != f"trial:{self.lifecycle.candidate_id}"
                or source.release_digest != self.lifecycle.release_digest
                or (recovery.get("intent") or {}).get("source") != intent.get("expected")
                or (recovery.get("intent") or {}).get("source_channel") != intent.get("expected_channel")
                or record.get("fingerprint") != canonical_payload_digest(intent).removeprefix("sha256:")):
            raise RuntimeChannelConflict("Finish verification of the previous Stable recovery before a new Finalize")

    def _read(self, path: Path):
        binding = self.storage.replay_document(path)
        if binding is None:
            return None
        digest = binding.get("binding_digest")
        unsigned = {key: value for key, value in binding.items() if key != "binding_digest"}
        area = binding.get("area")
        expected_operation = self.base
        if area is not None:
            if area != hashlib.sha256(str(binding.get("review_id") or "").encode()).hexdigest():
                raise RuntimeChannelConflict("Stable attempt identity changed")
            expected_operation += ":attempt:" + area
        if (digest != canonical_payload_digest(unsigned)
                or any(binding.get(key) != value for key, value in self._identity().items())
                or binding.get("operation_id") != expected_operation):
            raise RuntimeChannelConflict("Retained Stable attempt binding changed")
        if binding.get("previous_operation_id"):
            previous = self.runner.get(binding["previous_operation_id"])
            self._recovered(previous)
            if canonical_payload_digest(previous) != binding.get("recovery_digest"):
                raise RuntimeChannelConflict("Previous Stable recovery evidence changed")
        return binding

    def current(self):
        return self._read(self.root / "current.json")

    def _retired_preflight(self, binding):
        from .publication_readiness import STABLE_DATA_PREFLIGHT_FAILURES
        from .store import ApplicationStore

        review_id = binding.get("review_id")
        if not isinstance(review_id, str) or not review_id.startswith("applifecycle."):
            return False
        try:
            operation = ApplicationStore(self.lifecycle.state).get_operation(review_id)
        except FileNotFoundError:
            return False
        plan = operation.plan
        execution = operation.result.get("execution") or {}
        failure = execution.get("failure") or {}
        return (operation.application_id == binding["application_id"]
                and operation.status == "failed"
                and operation.recovery_reason == "PublicationPreflightRejected"
                and plan.get("action") == "promote_stable"
                and plan.get("candidate_id") == binding["candidate_id"]
                and plan.get("release_digest") == binding["release_digest"]
                and operation.actor_ref == binding.get("actor_ref")
                and canonical_payload_digest(plan) == operation.plan_digest
                and operation.result.get("confirmation") == {"confirmed": True, "plan_digest": operation.plan_digest,
                    "actor_ref": operation.actor_ref, "subnet_ref": operation.subnet_ref}
                and execution.get("effects_started") is False
                and failure.get("stage") == "preflight"
                and (execution.get("observed_no_cutover") is True
                     or failure.get("code") in STABLE_DATA_PREFLIGHT_FAILURES | {"SelectedTrialChanged"}))

    def select(self):
        review = _REVIEW.get()
        point = self.lifecycle.recovery
        archived = point.parent == self.storage.logical_root and self.storage.rotation_record(point.name).get("history")
        lock = nullcontext() if archived else mutation_lock(self.root / ".selection.lock", timeout_s=30)
        with lock:
            current = self.current()
            if review is None:
                if current and current.get("area"):
                    raise RuntimeChannelConflict("Recover this Stable attempt through its original Core operation")
                return current
            if any(review[key] != getattr(self.lifecycle, key) for key in ("application_id", "candidate_id")):
                raise RuntimeChannelConflict("Publication review belongs to another Candidate")
            review_path = self.root / "reviews" / (hashlib.sha256(review["operation_id"].encode()).hexdigest() + ".json")
            retained = self._read(review_path)
            if retained:
                if retained["review_id"] != review["operation_id"]:
                    raise RuntimeChannelConflict("Publication review identity changed")
                return retained
            operation_id = current["operation_id"] if current else self.base
            previous = self.runner.get(operation_id)
            if archived:
                if previous and previous.get("completed"):
                    return current
                raise RuntimeChannelConflict("The recovery payload of this Candidate was retired")
            if previous and (previous.get("aborted") or previous.get("recovery")):
                self._recovered(previous)
                if review["recovery_digest"] != canonical_payload_digest(previous):
                    raise PublicationReviewRequired("The cancelled publication requires a new reviewed Finalize")
                area = hashlib.sha256(review["operation_id"].encode()).hexdigest()
                binding = {**self._identity(), "operation_id": self.base + ":attempt:" + area,
                    "area": area, "previous_operation_id": operation_id,
                    "recovery_digest": canonical_payload_digest(previous)}
            elif current:
                binding = dict(current)
                if current["review_id"] != review["operation_id"]:
                    if previous and previous.get("completed"):
                        return current
                    if previous or not self._retired_preflight(current):
                        raise RuntimeChannelConflict("Another reviewed publication owns the current Stable attempt")
                    area = hashlib.sha256(review["operation_id"].encode()).hexdigest()
                    binding.update(area=area, operation_id=self.base + ":attempt:" + area)
            else:
                binding = {**self._identity(), "operation_id": self.base, "area": None}
            if previous is None:
                reviewed = current_publication_channel_review(self.lifecycle.application_id, self.lifecycle.candidate_id)
                if reviewed is not None:
                    actual = self.lifecycle.channel.read_snapshot()
                    if actual is None or not actual.matches_review(reviewed.placements, reviewed.review_payload()):
                        raise RuntimeChannelConflict("Reviewed Application channel changed before data cutover")
            if binding.get("review_id") != review["operation_id"]:
                binding.update(review_id=review["operation_id"], actor_ref=review["actor_ref"], created_at=utc_now())
            binding.pop("binding_digest", None)
            binding["binding_digest"] = canonical_payload_digest(binding)
            atomic_write_json(self.root / "current.json", binding)
            atomic_write_json(review_path, binding)
            return binding
