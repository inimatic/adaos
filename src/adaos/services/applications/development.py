from __future__ import annotations

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from .publication_attempts import PublicationReviewRequired, reviewed_publication, observed_recovered_adoption
from .registry_owner_operations import (
    OperationSource, OwnerOperationQuery, PreparedOperationSource, observe_operation_source,
    owner_operation_summary, read_owner_operation_records, read_owner_operations,
)


def utc_now() -> str:
    # Admissions in the same second must keep their order. Operation IDs are
    # intent hashes and cannot distinguish an earlier request from a later one.
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


# These bounded adapters reconcile exact remote receipts before resuming their
# retained intent. Other authoring actions keep their own recovery boundaries.
RECOVERABLE_PUBLICATION_ACTIONS = frozenset({
    "promote_stable", "publish_trial", "publish_prerelease", "publish_stable_source", "publish_to_registry",
})

QUEUED_PUBLICATION_TARGETS = {"publish_prerelease": "candidate_id", "publish_to_registry": "release_digest"}


def is_checkpoint_trial(action: str, intent: Mapping[str, Any]) -> bool:
    """Both frozen-source and accepted Automation Trials have a durable basis."""
    return action == "create_trial" and any(
        isinstance(intent.get(key), Mapping) and bool(intent[key])
        for key in ("source_checkpoint", "workflow_basis")
    )


class ApplicationDevelopmentError(RuntimeError):
    pass


class ApplicationDevelopmentOutcomeUnknown(ApplicationDevelopmentError):
    pass


_PUBLICATION_PROGRESS: ContextVar[Callable[[str], None] | None] = ContextVar(
    "application_publication_progress", default=None,
)


def publication_stage(stage: str) -> None:
    report = _PUBLICATION_PROGRESS.get()
    if report:
        report(stage)


def _publication_preflight_rejection(error):
    from adaos.services.artifact_pipeline.source_validation import SourceValidationEnvironmentChanged, SourceValidationTimeout, SourceValidationUnavailable
    from adaos.services.capability_binding_state.default_distribution import DefaultDistributionPreflightError
    from adaos.services.artifact_pipeline.publication import TrialPermissionReviewRequired
    from .publication_readiness import PublicationPreconditionFailed
    cause = error
    for _ in range(8):
        if isinstance(cause, (SourceValidationUnavailable, SourceValidationTimeout)):
            cause = PublicationPreconditionFailed("CandidateTestEnvironmentChanged" if isinstance(cause, SourceValidationEnvironmentChanged)
                                                 else "CandidateTestExecutionUnavailable")
        if isinstance(cause, PublicationPreconditionFailed):
            result = {"ok": False, "status": "blocked", "error": {"code": cause.code, "message": str(cause)}}
            if ticket_id := cause.evidence.get("development_ticket_id"):
                result["development_ticket_id"] = ticket_id
            return result
        if isinstance(cause, (DefaultDistributionPreflightError, TrialPermissionReviewRequired)):
            result = {'ok': False, 'status': 'qualification_required', 'message': str(cause),
                    'error': {'code': cause.code, 'message': str(cause),
                    'requirements': list(cause.requirements)[:16]},
                    'recovery': {'action': 'prepare_verified_candidate', 'requires_user_review': True}}
            if isinstance(cause, TrialPermissionReviewRequired) and cause.review:
                result['error'].update(review=cause.review, requirements=list(cause.requirements))
            return result
        cause = cause.__cause__
        if cause is None:
            break
    return None


class ApplicationDevelopmentCoordinator:
    """Core idempotency boundary around bounded authoring/lifecycle adapters."""

    _CAPABILITIES = {
        "create": "applications.develop",
        "update_metadata": "applications.develop",
        "delete": "applications.develop",
        "materialize": "applications.develop",
        "preview": "applications.develop",
        "create_trial": "applications.develop",
        "decide_trial": "applications.develop",
        "publish_trial": "applications.publish",
        "publish_prerelease": "applications.publish",
        "promote_stable": "applications.publish",
        "publish_to_registry": "applications.publish",
        "publish_stable_source": "applications.publish",
    }

    def __init__(self, state_dir: Path, *, require_addressed: bool = False) -> None:
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.require_addressed = require_addressed
        self._queue_snapshot = {}

    @property
    def root_path(self) -> Path:
        return self.state_dir / "applications" / "development_operations"

    @property
    def root(self) -> Path:
        path = self.root_path
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def lock_path(self) -> Path:
        return self.root / ".mutation.lock"

    @property
    def operation_directory(self) -> Path:
        return self.root_path / "operations"

    @staticmethod
    def _identity(value: str, field: str) -> str:
        token = str(value or "").strip()
        if not token:
            raise ApplicationDevelopmentError(f"{field} is required")
        return token

    def _path(self, operation_id: str) -> Path:
        digest = hashlib.sha256(operation_id.encode("utf-8")).hexdigest()
        return self.operation_directory / f"{digest}.json"

    def _idempotency_path(self, idempotency_key: str) -> Path:
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
        return self.root_path / "idempotency" / f"{digest}.json"

    def _persist(self, path: Path, operation: Mapping[str, Any]) -> None:
        # Append through the existing Core operation-event owner before effects
        # can observe this revision. The current operation remains recovery
        # authority; the bounded event is an immutable progress projection.
        from adaos.services.application_registry_projection import ApplicationRegistryProjection
        from .store import ApplicationStore
        if path != self._path(str(operation["operation_id"])):
            raise ApplicationDevelopmentError("Application development operation identity mismatch")
        projection = ApplicationRegistryProjection(self.state_dir).navigation
        intent = projection.begin_owner_operation("authoring", operation)
        ApplicationStore(self.state_dir).record_development_progress(operation)
        atomic_write_json(path, dict(operation))
        projection.finish_owner_operation(intent, "authoring", operation)

    def _execution_lease(self, operation_id: str):
        identity = hashlib.sha256(self._identity(operation_id, "operation_id").encode()).hexdigest()
        return mutation_lock(self.root_path / "execution-leases" / f"{identity}.lock", timeout_s=.25)

    @contextmanager
    def _observe_progress(self, operation: dict):
        source_trial = is_checkpoint_trial(operation["action"], operation["intent"])
        if not (source_trial or operation.get("queued_for_core")):
            yield
            return
        from adaos.services.artifact_pipeline.source_validation import observe_source_test_suites

        def report(stage: str, suite: dict | None = None) -> None:
            if operation.get("stage") == stage and operation.get("test_suite") == suite:
                return
            with mutation_lock(self.lock_path, timeout_s=30.0):
                current = self.get(operation["operation_id"])
                current.update(stage=stage, revision=current["revision"] + 1, updated_at=utc_now())
                if suite:
                    current["test_suite"] = suite
                else:
                    current.pop("test_suite", None)
                if stage == "publishing":
                    current["effects_started"] = True
                self._persist(self._path(current["operation_id"]), current)
                operation.clear()
                operation.update(current)

        def report_suite(ref: str, index: int, total: int) -> None:
            if operation.get("stage") == "testing":
                report("testing", {"ref": ref, "index": index, "total": total})

        token = _PUBLICATION_PROGRESS.set(report)
        try:
            with observe_source_test_suites(report_suite):
                yield
        finally:
            _PUBLICATION_PROGRESS.reset(token)

    @staticmethod
    def _read(path: Path, *, source: bytes | None = None) -> dict[str, Any]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8") if source is None else source.decode("utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ApplicationDevelopmentError("Application development operation is unreadable") from exc
        if not isinstance(payload, dict) or payload.get("schema") != "adaos.application.development_operation.v1":
            raise ApplicationDevelopmentError("Application development operation is invalid")
        return payload

    def get(self, operation_id: str) -> dict[str, Any]:
        path = self._path(self._identity(operation_id, "operation_id"))
        if not path.is_file():
            raise FileNotFoundError(f"Application development operation not found: {operation_id}")
        operation = self._read(path)
        if operation.get("operation_id") != operation_id:
            raise ApplicationDevelopmentError("Application development operation identity mismatch")
        return operation

    def _indexed(self, query: OwnerOperationQuery, *, hydrate: bool) -> list[dict[str, Any]] | None:
        return read_owner_operations(self.state_dir, "authoring", self, query, hydrate=hydrate,
                                     require_addressed=self.require_addressed)

    def observe_operation_sources(self, prepared: Mapping[str, PreparedOperationSource]) -> Iterator[OperationSource]:
        def summarize(path: Path, source: bytes) -> dict[str, Any]:
            value = self._read(path, source=source)
            if path != self._path(value["operation_id"]):
                raise ApplicationDevelopmentError("Application development operation identity mismatch")
            return owner_operation_summary("authoring", value)

        prepared_paths = {self._path(operation_id): witness for operation_id, witness in prepared.items()}

        def observe(path: Path) -> OperationSource:
            return observe_operation_source(path, prepared_paths.get(path), summarize)

        paths = self.operation_directory.glob("*.json")
        batch_size = 16
        batch = tuple(islice(paths, batch_size))
        if len(batch) < batch_size:
            yield from map(observe, batch)
            return
        # Bound outstanding source reads so cancellation retires one small
        # batch before releasing the preparation scope.
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="application-authoring-recovery") as readers:
            while batch:
                yield from readers.map(observe, batch)
                batch = tuple(islice(paths, batch_size))

    def list(self, application_id: str | None = None, *, actions: tuple[str, ...] | None = None,
             statuses: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        query = OwnerOperationQuery(application_ids=None if application_id is None else (application_id,),
                                    actions=actions, statuses=statuses)
        current = self._indexed(query, hydrate=True)
        if current is not None:
            return current
        from .registry_navigation import record_application_inventory_fallback

        record_application_inventory_fallback(self.state_dir, "authoring_operation")
        parent = self.operation_directory
        values = [self._read(path) for path in parent.glob("*.json")] if parent.is_dir() else []
        values = [item for item in values if query.matches(item)]
        return sorted(values, key=lambda item: (item["created_at"], item["operation_id"]), reverse=True)

    def recent_history(self, application_id: str, *, limit: int) -> tuple[list[dict[str, Any]], int]:
        query = OwnerOperationQuery(application_ids=(application_id,), recent_limit=limit)
        current = read_owner_operation_records(self.state_dir, "authoring", self, query, hydrate=True,
                                                require_addressed=self.require_addressed)
        if current is not None:
            return current
        values = sorted(self.list(application_id), key=lambda item: (item["updated_at"], item["operation_id"]), reverse=True)
        return values[:limit], len(values)

    def summaries(self, application_id: str | None = None, *,
                  actions: tuple[str, ...] | None = None, statuses: tuple[str, ...] | None = None,
                  subnet_ref: str | None = None, application_ids: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        if application_id is not None:
            if application_ids is not None:
                raise ValueError("choose a single Application or a set of Applications")
            application_ids = (application_id,)
        query = OwnerOperationQuery(application_ids=application_ids,
                                    actions=actions, statuses=statuses, subnet_ref=subnet_ref)
        current = self._indexed(query, hydrate=False)
        if current is not None:
            return [self._public_summary(item) for item in current]
        return [item for item in self._legacy_summaries() if query.matches(item)]

    def _legacy_summaries(self) -> list[dict[str, Any]]:
        """Read catalog facts without deserializing retained build/Trial results.

        These disposable projections are bound to the authority file's stat.
        Old installations populate each entry once; any operation write makes
        it stale immediately. Recovery always reads the original journal.
        """
        from .registry_navigation import record_application_inventory_fallback

        record_application_inventory_fallback(self.state_dir, "authoring_operation")
        parent = self.root_path / "operations"
        try:
            entries = os.scandir(parent)
        except FileNotFoundError:
            return []
        with entries:
            return [self._summary(Path(entry.path), entry.stat()) for entry in entries
                    if entry.name.endswith(".json") and entry.is_file()]

    @staticmethod
    def _public_summary(operation: Mapping[str, Any]) -> dict[str, Any]:
        summary = {key: operation.get(key) for key in (
            "operation_id", "application_id", "action", "status", "subnet_ref", "created_at", "updated_at",
            "queued_for_core")}
        summary["intent"] = {"source_webspace_id": (operation.get("intent") or {}).get("source_webspace_id")}
        return summary

    def _summary(self, path: Path, observed_stat: os.stat_result | None = None) -> dict[str, Any]:
        from .read_cache import stat_bound_projection

        def project():
            return self._public_summary(self._read(path))

        return stat_bound_projection(path, self.root_path / "summary-cache" / path.name, project,
                                     observed_stat=observed_stat)

    def queued_publications(self) -> list[dict[str, Any]]:
        """Rediscover writes from every producer, including operations retained across restart."""
        current = self._indexed(OwnerOperationQuery(statuses=("planned", "applying"), queued=True), hydrate=False)
        if current is not None:
            self._queue_snapshot.clear()
            # Worker still reopens the exact operation under its execution
            # lease and checks queued_only before replaying its retained intent.
            return [{"created_at": row["created_at"], "operation_id": row["operation_id"]}
                    for row in reversed(current)]
        from .registry_navigation import record_application_inventory_fallback

        record_application_inventory_fallback(self.state_dir, "authoring_operation")
        try:
            entries = os.scandir(self.root_path / "operations")
        except FileNotFoundError:
            self._queue_snapshot.clear()
            return []
        observed = {}
        queued = []
        with entries:
            for entry in entries:
                if not entry.name.endswith(".json") or not entry.is_file():
                    continue
                try:
                    stat = entry.stat()
                    signature = stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino
                    prior = self._queue_snapshot.get(entry.name)
                    if prior is not None and prior[0] == signature:
                        item = prior[1]
                    else:
                        row = self._summary(Path(entry.path))
                        item = ((row["created_at"], row["operation_id"])
                                if row.get("queued_for_core") and row["status"] in {"planned", "applying"} else None)
                except FileNotFoundError:
                    continue
                observed[entry.name] = (signature, item)
                if item is not None:
                    queued.append(item)
        self._queue_snapshot = observed
        return [{"created_at": created, "operation_id": identity} for created, identity in sorted(queued)]

    def publication_summaries(self, application_id: str | None = None, *,
                              application_ids: tuple[str, ...] | None = None,
                              subnet_ref: str | None = None) -> list[dict[str, Any]]:
        """Exact release notes without loading unrelated retained build results."""
        from .read_cache import stat_bound_projection
        if application_id is not None and application_ids is not None:
            raise ValueError("choose one publication summary scope")
        query = OwnerOperationQuery(application_ids=application_ids if application_id is None else (application_id,),
                                    statuses=("succeeded",), actions=("publish_to_registry", "publish_stable_source"),
                                    subnet_ref=subnet_ref)

        def project(operation):
            result = {key: operation.get(key) for key in (
                'operation_id', 'application_id', 'action', 'status', 'subnet_ref', 'updated_at')}
            intent = operation.get('intent') or {}
            result['intent'] = {key: intent[key][:20_000] for key in ('release_digest', 'release_notes')
                                if isinstance(intent.get(key), str)}
            return result

        current = self._indexed(query, hydrate=True)
        if current is not None:
            return [project(operation) for operation in current]
        values = []
        for summary in self._legacy_summaries():
            if not query.matches(summary):
                continue
            path = self._path(summary['operation_id'])
            values.append(stat_bound_projection(path, self.root_path / 'publication-summary-cache' / path.name,
                                                lambda: project(self._read(path))))
        return values

    def source_trial_summaries(self, scopes: set[tuple[str, str]], *, subnet_id: str):
        """Recover exact completed Trials for unresolved local review notices."""
        from .read_cache import stat_bound_projection
        from .source_trial_review import completed_checkpoint

        applications = {app for app, _ in scopes}
        query = OwnerOperationQuery(application_ids=tuple(sorted(applications)), actions=("create_trial",),
                                    statuses=("succeeded",), subnet_ref="subnet:" + subnet_id)
        current = self._indexed(query, hydrate=True)
        if current is not None:
            for operation in current:
                facts = completed_checkpoint(operation)
                if (facts and facts["subnet_id"] == subnet_id
                        and (facts["application_id"], facts["activation_target"]["webspace_id"]) in scopes):
                    yield facts
            return
        for summary in self._legacy_summaries():
            if not query.matches(summary):
                continue
            path = self._path(summary["operation_id"])
            # Both explicit Project checkpoints and frozen Automation bases
            # are completed source Trials. Retire the old empty projections.
            facts = stat_bound_projection(path, self.root_path / "source-review-cache-v2" / path.name,
                                          lambda: completed_checkpoint(self._read(path)))
            if (facts and facts["subnet_id"] == subnet_id
                    and (facts["application_id"], facts["activation_target"]["webspace_id"]) in scopes):
                yield facts

    def find_idempotency(self, key: str) -> dict[str, Any] | None:
        path = self._idempotency_path(self._identity(key, "idempotency_key"))
        if not path.is_file():
            return None
        return self.get(str(json.loads(path.read_text(encoding="utf-8"))["operation_id"]))

    def execute(
        self,
        action: str,
        application_id: str,
        *,
        actor_ref: str,
        subnet_ref: str,
        capability: str,
        expected_revision: int,
        idempotency_key: str,
        intent: Mapping[str, Any],
        callback: Callable[[], Mapping[str, Any]],
        queue: bool = False,
    ) -> dict[str, Any]:
        action_id = self._identity(action, "action").lower()
        required = self._CAPABILITIES.get(action_id)
        if required is None:
            raise ApplicationDevelopmentError("unsupported Application development action")
        if queue and (action_id not in QUEUED_PUBLICATION_TARGETS or not intent.get(QUEUED_PUBLICATION_TARGETS[action_id])):
            raise ApplicationDevelopmentError("A confirmed publication with an exact release target is required.")
        actor = self._identity(actor_ref, "actor_ref")
        subnet = self._identity(subnet_ref, "subnet_ref").lower()
        application = self._identity(application_id, "application_id")
        if not subnet.startswith("subnet:"):
            raise ApplicationDevelopmentError("subnet_ref must use subnet:<id>")
        if capability != required:
            raise ApplicationDevelopmentError(f"{required} capability is required")
        if isinstance(expected_revision, bool) or int(expected_revision) < 0:
            raise ApplicationDevelopmentError("expected_revision must be a non-negative integer")
        key = self._identity(idempotency_key, "idempotency_key")
        bounded_intent = dict(intent)
        if action_id == "promote_stable" and bounded_intent.get("candidate_id"):
            # Capture the actual owner cut once at this admitted authoring
            # boundary. A transport replay retains the original intent
            # (including a pre-header journal), never a newly observed cut.
            retained = self.find_idempotency(key)
            generated = {"expected_channel", "expected_selections"}
            if retained is not None:
                previous = dict(retained.get("intent") or {})
                if (bounded_intent == previous
                        or bounded_intent == {k: v for k, v in previous.items() if k not in generated}):
                    bounded_intent = previous
            else:
                from .store import ApplicationStore
                cut = ApplicationStore(self.state_dir).read_application_runtime_channel(application)
                observed = {"expected_channel": cut.review_payload(),
                            "expected_selections": [item.to_dict() for item in sorted(
                                cut.placements, key=lambda item: item.webspace_id)]}
                if any(k in bounded_intent and bounded_intent[k] != v for k, v in observed.items()):
                    raise ApplicationDevelopmentError("Reviewed Application channel changed")
                bounded_intent.update(observed)
        intent_digest = canonical_payload_digest(bounded_intent)
        identity = hashlib.sha256(
            f"{action_id}\x1f{application}\x1f{key}\x1f{intent_digest}".encode("utf-8")
        ).hexdigest()[:32]
        operation_id = f"appdevop.{identity}"
        path = self._path(operation_id)
        index_path = self._idempotency_path(key)
        with mutation_lock(self.lock_path, timeout_s=30.0):
            if index_path.is_file():
                index = json.loads(index_path.read_text(encoding="utf-8"))
                existing = self.get(str(index.get("operation_id") or ""))
                expected_identity = {
                    "application_id": application,
                    "action": action_id,
                    "actor_ref": actor,
                    "subnet_ref": subnet,
                    "capability": capability,
                    "expected_revision": int(expected_revision),
                    "intent_digest": intent_digest,
                }
                if index.get("idempotency_key") != key or any(existing.get(field) != value for field, value in expected_identity.items()):
                    raise ApplicationDevelopmentError(
                        "idempotency key names another development authority or intent"
                    )
                # Older Core versions stopped before capturing the immutable
                # release/package for the owner's decision. An exact owner
                # retry can qualify its saved source again to recover that PA.
                prior_error = (existing.get("result") or {}).get("error") or {}
                if (is_checkpoint_trial(action_id, intent) and existing["status"] == "failed"
                        and intent.get("permission_decision") is None
                        and prior_error.get("code") == "trial_permission_approval_required"
                        and not prior_error.get("review") and not existing.get("queued_for_core")):
                    existing.update(status="planned", stage="queued", queued_for_core=True, effects_started=False,
                                    revision=existing["revision"] + 1, updated_at=utc_now(), recovery_reason=None, result={})
                    self._persist(path, existing)
                if existing.get("queued_for_core") or existing["status"] in {"succeeded", "failed"}:
                    return existing
                raise ApplicationDevelopmentOutcomeUnknown(
                    "development operation requires reconciliation before retry"
                )
            now = utc_now()
            operation = {
                "schema": "adaos.application.development_operation.v1",
                "operation_id": operation_id,
                "application_id": application,
                "action": action_id,
                "status": "planned",
                "actor_ref": actor,
                "subnet_ref": subnet,
                "capability": capability,
                "expected_revision": int(expected_revision),
                "idempotency_key": key,
                "intent_digest": intent_digest,
                "intent": bounded_intent,
                "result": {},
                "recovery_reason": None,
                "revision": 1,
                "created_at": now,
                "updated_at": now,
            }
            if action_id == "promote_stable" and bounded_intent.get("candidate_id"):
                operation["recovered_adoption_digest"] = observed_recovered_adoption(
                    self.state_dir, application, str(bounded_intent["candidate_id"]))
            if queue:
                target_key = QUEUED_PUBLICATION_TARGETS[action_id]
                for prior in self.list(application, actions=(action_id,), statuses=("planned", "applying")):
                    if prior["intent"].get(target_key) == bounded_intent[target_key]:
                        if all(prior.get(field) == operation.get(field) for field in (
                                "actor_ref", "subnet_ref", "capability", "intent_digest", "expected_revision")):
                            atomic_write_json(index_path, {"schema": "adaos.application.development_idempotency.v1",
                                "idempotency_key": key, "operation_id": prior["operation_id"], "intent_digest": intent_digest})
                            return prior
                        raise ApplicationDevelopmentError("A publication of this release is already in progress.")
                operation.update(queued_for_core=True, stage="queued", effects_started=False)
            self._persist(path, operation)
            atomic_write_json(
                index_path,
                {
                    "schema": "adaos.application.development_idempotency.v1",
                    "idempotency_key": key,
                    "operation_id": operation_id,
                    "intent_digest": intent_digest,
                },
            )
            if queue:
                return operation
            operation.update(status="applying", revision=2, updated_at=utc_now())
            self._persist(path, operation)
        try:
            source_trial = is_checkpoint_trial(action_id, bounded_intent)
            lease = self._execution_lease(operation_id) if source_trial else nullcontext()
            with lease, self._observe_progress(operation), reviewed_publication(operation):
                result = dict(callback())
        except PublicationReviewRequired as exc:
            result = exc.result()
        except Exception as exc:
            rejection = _publication_preflight_rejection(exc)
            if rejection:
                from .source_trial_review import prepare_ticket
                prepare_ticket(self.state_dir, operation, rejection)
            with mutation_lock(self.lock_path, timeout_s=30.0):
                operation.update(
                    status="failed" if rejection else "unknown",
                    recovery_reason=rejection['error']['code'] if rejection else f"outcome_unknown:{type(exc).__name__}:{exc}"[:1000],
                    revision=operation["revision"] + 1,
                    updated_at=utc_now(),
                )
                if rejection:
                    operation['result'] = rejection
                    if rejection.get('recovery', {}).get('action') == 'review_trial_permissions':
                        operation['stage'] = 'awaiting_permission'
                self._persist(path, operation)
            if rejection:
                from .source_trial_review import deliver_request
                deliver_request(self.state_dir, rejection)
                return operation
            raise
        terminal = "succeeded" if bool(result.get("ok", True)) and not result.get("error") else "failed"
        with mutation_lock(self.lock_path, timeout_s=30.0):
            operation.update(
                status=terminal,
                result=result,
                recovery_reason=None if terminal == "succeeded" else str(result.get("error") or result.get("status") or "adapter_rejected"),
                revision=operation["revision"] + 1,
                updated_at=utc_now(),
            )
            self._persist(path, operation)
        return operation

    def reconcile(
        self,
        operation_id: str,
        *,
        observer: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    ) -> dict[str, Any]:
        operation = self.get(operation_id)
        if operation["status"] not in {"applying", "unknown"}:
            return operation
        observed = dict(observer(operation))
        status = str(observed.get("status") or "unknown")
        if status not in {"succeeded", "failed", "unknown"}:
            status = "unknown"
        with mutation_lock(self.lock_path, timeout_s=30.0):
            current = self.get(operation_id)
            current.update(
                status=status,
                result=observed,
                recovery_reason=None if status != "unknown" else str(observed.get("reason") or "observer_inconclusive"),
                revision=int(current["revision"]) + 1,
                updated_at=utc_now(),
            )
            self._persist(self._path(operation_id), current)
        return current

    def recover(
        self,
        operation_id: str,
        *,
        actor_ref: str,
        subnet_ref: str,
        capability: str,
        callback: Callable[[Mapping[str, Any]], Mapping[str, Any]],
        queued_only: bool = False,
    ) -> dict[str, Any]:
        """Retry one stored intent after its bounded adapter outcome became unknown."""
        with self._execution_lease(operation_id):
            return self._recover(operation_id, actor_ref=actor_ref, subnet_ref=subnet_ref,
                capability=capability, callback=callback, queued_only=queued_only)

    def apply_source_trial_permission(self, ticket_id: str) -> dict[str, Any]:
        """Queue the original frozen Trial only for its recorded package decision."""
        from adaos.services.development_tickets import DevelopmentTicketService
        ticket = DevelopmentTicketService(state_dir=self.state_dir).get_ticket(ticket_id)
        if not ticket:
            raise ApplicationDevelopmentError("The source Trial permission ticket is unavailable")
        metadata = ticket["metadata"]
        operation_id = metadata["source_trial_operation_id"]
        decision = metadata.get("publication_permission_decision") or {}
        with mutation_lock(self.lock_path, timeout_s=30.0):
            operation = self.get(operation_id)
            if operation.get("source_trial_permission") == decision and decision:
                return operation
            result = operation.get("result") or {}
            error = result.get("error") or {}
            review = error.get("review") or {}
            action_id = str(decision.get("approval_id") or "").removeprefix("pending-action:")
            if (not is_checkpoint_trial(operation["action"], operation["intent"])
                    or operation["status"] != "failed" or error.get("code") != "trial_permission_approval_required"
                    or result.get("development_ticket_id") != ticket["ticket_id"]
                    or decision.get("actor") != operation["actor_ref"] or type(decision.get("approved")) is not bool
                    or sorted(metadata.get("declared_permissions") or []) != sorted(error.get("requirements") or [])
                    or decision.get("task_id") != operation_id or decision.get("package_digest") != review.get("package_digest")
                    or not any(ref.get("id") == action_id and ref.get("status") == "responded"
                               and ref.get("package_digest") == review.get("package_digest") and ref.get("task_id") == operation_id
                               for ref in ticket.get("pending_action_refs", ()))):
                raise ApplicationDevelopmentError("The permission decision does not match the blocked source Trial")
            operation["source_trial_permission"] = dict(decision)
            if decision["approved"]:
                operation["source_trial_review"] = {"reviewed_release_digest": review["release_digest"],
                                                    "reviewed_permissions": sorted(error["requirements"])}
                operation.update(queued_for_core=True, status="planned", stage="queued", effects_started=False,
                                 recovery_reason=None, result={})
            else:
                operation.update(stage="permission_denied", recovery_reason="trial_permission_refused",
                                 result={"ok": False, "status": "permission_denied", "development_ticket_id": ticket["ticket_id"]})
            operation.update(revision=operation["revision"] + 1, updated_at=utc_now())
            self._persist(self._path(operation_id), operation)
            return operation

    def queue_publication_recovery(self, operation_id: str, *, actor_ref: str,
                                   subnet_ref: str, capability: str) -> dict[str, Any]:
        if capability != "applications.recover":
            raise ApplicationDevelopmentError("applications.recover capability is required")
        with mutation_lock(self.lock_path, timeout_s=30.0):
            operation = self.get(operation_id)
            if (operation["action"] not in QUEUED_PUBLICATION_TARGETS or operation["actor_ref"] != actor_ref
                    or operation["subnet_ref"] != subnet_ref):
                raise ApplicationDevelopmentError("The original publication confirmation is required.")
            if operation["status"] == "succeeded" or (operation.get("queued_for_core")
                    and operation["status"] in {"planned", "applying"}):
                return operation
            legacy = not operation.get("queued_for_core") and operation["status"] in {"planned", "applying"}
            if legacy and (datetime.now(timezone.utc) - datetime.fromisoformat(operation["updated_at"])).total_seconds() < 300:
                return operation
            result = operation.get("result") or {}
            if not legacy and operation["status"] != "unknown" and not (
                    operation["status"] == "failed" and result.get("status") == "blocked"):
                return operation
            latest = next((record for record in self.list(operation["application_id"])
                           if record["action"] == operation["action"]), None)
            if not latest or latest["operation_id"] != operation_id:
                raise ApplicationDevelopmentError("A newer publication request exists. Open that operation.")
            before_effects = str(operation.get("recovery_reason") or "")
            effects_started = operation.get("effects_started", not (
                "SourceValidationUnavailable:" in before_effects
                or "passed Application Final Verification for publication is required" in before_effects))
            operation.pop("test_suite", None)
            operation.update(queued_for_core=True, status="planned", stage="queued", result={},
                effects_started=effects_started,
                recovery_reason=None, revision=operation["revision"] + 1, updated_at=utc_now())
            self._persist(self._path(operation_id), operation)
            return operation

    def _recover(self, operation_id: str, *, actor_ref: str, subnet_ref: str, capability: str,
                 callback: Callable[[Mapping[str, Any]], Mapping[str, Any]], queued_only: bool = False) -> dict[str, Any]:
        actor = self._identity(actor_ref, "actor_ref")
        subnet = self._identity(subnet_ref, "subnet_ref").lower()
        if capability != "applications.recover":
            raise ApplicationDevelopmentError("applications.recover capability is required")
        with mutation_lock(self.lock_path, timeout_s=30.0):
            operation = self.get(self._identity(operation_id, "operation_id"))
            if operation["actor_ref"] != actor or operation["subnet_ref"] != subnet:
                raise ApplicationDevelopmentError(
                    "only the original actor and publisher subnet may recover this operation"
                )
            if queued_only and (not operation.get("queued_for_core") or operation["status"] not in {"planned", "applying"}):
                return operation
            if operation.get("test_recheck_pending"):
                newer = any(row["application_id"] == operation["application_id"] and row["action"] == operation["action"]
                            and row["operation_id"] != operation_id and row["created_at"] >= operation["created_at"]
                            for row in self.summaries(operation["application_id"], actions=(operation["action"],)))
                operation.pop("test_recheck_pending")
                if newer:
                    operation.update(status="failed", recovery_reason="PublicationSuperseded", result={
                        "ok": False, "status": "superseded", "error": {"code": "PublicationSuperseded"}},
                        revision=operation["revision"] + 1, updated_at=utc_now())
                    self._persist(self._path(operation_id), operation)
                    return operation
            if operation["status"] not in {"applying", "unknown"} and not (
                    operation.get("queued_for_core") and operation["status"] == "planned"):
                return operation
            # Queued adapters hold the cross-process execution lock throughout
            # replay. Acquiring it after a restart proves the worker released it.
            if operation["status"] == "applying" and not operation.get("queued_for_core"):
                try:
                    updated_at = datetime.fromisoformat(
                        str(operation["updated_at"]).replace("Z", "+00:00")
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    raise ApplicationDevelopmentError(
                        "applying operation has an invalid recovery timestamp"
                    ) from exc
                age_seconds = (datetime.now(timezone.utc) - updated_at).total_seconds()
                if age_seconds < 300:
                    raise ApplicationDevelopmentOutcomeUnknown(
                        "development operation is still within its active recovery lease"
                    )
            operation.update(
                status="applying",
                recovery_reason="recovery_in_progress",
                recovery_attempt=int(operation.get("recovery_attempt") or 0) + 1,
                revision=int(operation["revision"]) + 1,
                updated_at=utc_now(),
            )
            self._persist(self._path(operation_id), operation)
        try:
            with self._observe_progress(operation), reviewed_publication(operation):
                result = dict(callback(operation))
        except PublicationReviewRequired as exc:
            result = exc.result()
        except Exception as exc:
            rejection = _publication_preflight_rejection(exc) if (not operation.get("effects_started")
                or operation["action"] == "publish_to_registry" and operation.get("stage") == "testing") else None
            if rejection:
                from .source_trial_review import prepare_ticket
                prepare_ticket(self.state_dir, operation, rejection)
            with mutation_lock(self.lock_path, timeout_s=30.0):
                current = self.get(operation_id)
                if (rejection and rejection["error"]["code"] == "CandidateTestEnvironmentChanged"
                        and current.get("action") == "publish_prerelease" and current.get("queued_for_core")
                        and current.get("effects_started") is False and current.get("stage") == "testing"
                        and not current.get("test_recheck_count")):
                    current.pop("test_suite", None)
                    current.update(status="planned", stage="queued", result={}, recovery_reason="CandidateTestEnvironmentChanged",
                                   test_recheck_pending=True, test_recheck_count=1,
                                   revision=current["revision"] + 1, updated_at=utc_now())
                    self._persist(self._path(operation_id), current)
                    return current
                current.update(
                    status="failed" if rejection else "unknown",
                    recovery_reason=rejection['error']['code'] if rejection else f"recovery_outcome_unknown:{type(exc).__name__}:{exc}"[:1000],
                    revision=int(current["revision"]) + 1,
                    updated_at=utc_now(),
                )
                if rejection:
                    current['result'] = rejection
                    if rejection.get('recovery', {}).get('action') == 'review_trial_permissions':
                        current['stage'] = 'awaiting_permission'
                self._persist(self._path(operation_id), current)
            if rejection:
                from .source_trial_review import deliver_request
                deliver_request(self.state_dir, rejection)
                return current
            raise
        terminal = "succeeded" if bool(result.get("ok", True)) and not result.get("error") else "failed"
        with mutation_lock(self.lock_path, timeout_s=30.0):
            current = self.get(operation_id)
            current.update(
                status=terminal,
                result=result,
                recovery_reason=(
                    None
                    if terminal == "succeeded"
                    else str(result.get("error") or result.get("status") or "adapter_rejected")
                ),
                revision=int(current["revision"]) + 1,
                updated_at=utc_now(),
            )
            self._persist(self._path(operation_id), current)
        return current


__all__ = [
    "ApplicationDevelopmentCoordinator",
    "ApplicationDevelopmentError",
    "ApplicationDevelopmentOutcomeUnknown",
]
