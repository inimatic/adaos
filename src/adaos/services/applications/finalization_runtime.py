"""Continue confirmed Finalize intents in the existing Core lifecycle journal."""
from datetime import datetime, timezone
import logging

from adaos.services.mutation_lock import MutationLockTimeout
from adaos.services.runtime_lifecycle import admit_runtime_work, is_draining
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.root.client import RootHttpError
from .lifecycle_operations import ApplicationLifecycleOperations, PLAN_SCHEMA
from .registry_navigation import NavigationProjectionUnavailable

_LOG = logging.getLogger(__name__)


def _release_service_failure(error: Exception) -> RootHttpError | None:
    from adaos.services.artifact_pipeline.attestations import ArtifactAttestationVerificationError

    # Attestation fetches wrap Root errors. A local signature or binding
    # rejection has no Root HTTP cause and stays a verification failure.
    failure = error.__cause__ if isinstance(error, ArtifactAttestationVerificationError) else error
    return failure if isinstance(failure, RootHttpError) else None


def retryable_finalization_error(error: Exception) -> bool:
    """Retry transport/storage interruptions, never a rejected business decision."""
    from .publication_readiness import PublicationPreconditionFailed
    from .recovery_budget import RecoveryCapacityError
    if isinstance(error, RecoveryCapacityError):
        return True
    if isinstance(error, PublicationPreconditionFailed):
        # The accepted storage relocation owns the writer fence. Keep the exact
        # publication decision and observe admission again after its cutover.
        # Other precondition failures still require their own disposition.
        return error.code == 'RecoveryRelocationInProgress'
    release_service_failure = _release_service_failure(error)
    if release_service_failure is not None:
        # Root wraps httpx transport errors (including a lost response) with
        # status 0. Resume the same durable intent, never submit a new effect.
        return release_service_failure.status_code in {0, 408, 429, 500, 502, 503, 504}
    if isinstance(error, (TimeoutError, ConnectionError, OSError)):
        return True
    # HTTP adapters retain their own exception types. Authentication, policy and
    # malformed-response errors are deliberately outside this transport set.
    return type(error).__module__.split('.')[0] in {'requests', 'httpx'} and type(error).__name__ in {
        'ConnectError', 'ConnectTimeout', 'ReadTimeout', 'WriteTimeout', 'PoolTimeout',
        'ConnectionError', 'Timeout', 'TimeoutException'}


def finalization_failure(error: Exception) -> dict:
    """Retain bounded diagnostic facts, never upstream bodies or credentials."""
    from adaos.services.artifact_pipeline.activation import SharedSkillConflict, WorkspaceSlotPackageConflict
    from .data_lifecycle import StableDataDiverged
    from .publication_readiness import PublicationPreconditionFailed
    from .recovery_budget import RecoveryCapacityError
    cause = error
    for _ in range(8):
        if isinstance(cause, RecoveryCapacityError):
            return {"code": "RecoveryCapacityDeferred", "required_bytes": cause.required_bytes,
                    "available_bytes": cause.available_bytes}
        if isinstance(cause, PublicationPreconditionFailed):
            return {'code': cause.code, **cause.evidence}
        if isinstance(cause, StableDataDiverged):
            return {'code': 'StableDataDiverged', 'component_ref': cause.component_ref,
                    'database': cause.database}
        if isinstance(cause, SharedSkillConflict):
            return {'code': 'SharedSkillConflict', 'conflicts': list(cause.conflicts)[:16]}
        if isinstance(cause, WorkspaceSlotPackageConflict):
            return {'code': 'WorkspaceSlotPackageConflict', **cause.conflict}
        cause = cause.__cause__
        if cause is None:
            break
    release_service_failure = _release_service_failure(error)
    if release_service_failure is not None:
        status_code = release_service_failure.status_code
        if release_service_failure.error_code == 'draft_store_failed' and status_code >= 500:
            return {'code': 'SourceCheckpointUnavailable', 'status_code': status_code}
        return {'code': 'ReleaseServiceUnavailable' if retryable_finalization_error(error)
                else 'ReleaseServiceFailed' if status_code >= 500
                else 'ReleaseServiceRejected', 'status_code': status_code}
    return {'code': 'FinalizationInterrupted' if retryable_finalization_error(error)
            else 'FinalizationBlocked'}


def reconcile_finalizations(owner, *, limit: int = 2, now: datetime | None = None) -> list[dict]:
    if is_draining():
        return []
    operations = ApplicationLifecycleOperations(owner)
    from .publication_followup import reconcile_test_followups

    budget = max(1, min(limit, 10))
    require_addressed = bool(getattr(operations.owner, "application_registry_profile_required", False))
    results = []
    try:
        results = reconcile_test_followups(operations, limit=budget, require_addressed=require_addressed)
        if len(results) >= budget:
            return results
        pending = operations.store.list_operations(statuses={'applying', 'reconciling', 'unknown'},
            actions={'promote_stable'}, require_addressed=require_addressed)
    except NavigationProjectionUnavailable as exc:
        if not require_addressed:
            raise
        _LOG.info('Application finalization observation deferred reason=%s', exc.reason_code)
        return results
    observed = now or datetime.now(timezone.utc)
    for op in pending:
        confirmation = op.result.get('confirmation') or {}
        execution = op.result.get('execution') or {}
        if (op.plan.get('schema') != PLAN_SCHEMA or op.plan.get('action') != 'promote_stable'
                or canonical_payload_digest(op.plan) != op.plan_digest
                or op.status not in {'applying', 'reconciling', 'unknown'}
                or confirmation != {'confirmed': True, 'plan_digest': op.plan_digest,
                    'actor_ref': op.actor_ref, 'subnet_ref': op.subnet_ref}):
            continue
        try:
            if op.status == 'unknown' and (execution.get('status') != 'retrying'
                    or datetime.fromisoformat(execution['retry_at']) > observed):
                # Observation may close an already recovered historical fence;
                # it must never rerun a blocked publication effect.
                import hashlib
                from .finalization_recovery import settle_recovered_finalization
                from adaos.services.artifact_pipeline.storage import mutation_lock
                token = hashlib.sha256(op.application_id.encode()).hexdigest()
                with mutation_lock(operations.store.root / 'operation-leases' / f'{token}.lock', timeout_s=.25):
                    settled = settle_recovered_finalization(operations, operations.store.get_operation(op.operation_id))
                if settled is None:
                    continue
                results.append({'operation_id': op.operation_id, 'status': settled.status})
                if len(results) >= budget:
                    break
                continue
            with admit_runtime_work("applications.finalization", op.operation_id) as admitted:
                if not admitted:
                    continue
                result = operations.apply(op.operation_id, plan_digest=op.plan_digest,
                    actor_ref=op.actor_ref, subnet_ref=op.subnet_ref,
                    capability='applications.publish', recover=True)
            results.append({'operation_id': op.operation_id, 'status': result['status']})
            if result['status'] == 'succeeded':
                try:
                    from adaos.services.builder.stable_acceptance import reconcile_stable_acceptance
                    from adaos.services.builder.workflow import BuilderWorkflowService

                    reconcile_stable_acceptance(BuilderWorkflowService.from_context(), operations.store, op.application_id)
                except (OSError, ValueError, RuntimeError, KeyError):
                    _LOG.warning('Stable acceptance is committed; Builder projection deferred operation=%s',
                                 op.operation_id, exc_info=True)
        except MutationLockTimeout:
            continue  # The foreground or another Core slot still owns this intent.
        except Exception:
            _LOG.warning('Confirmed Finalize could not complete operation=%s', op.operation_id, exc_info=True)
            results.append({'operation_id': op.operation_id, 'status': 'pending'})
        if len(results) >= budget:
            break
    return results
