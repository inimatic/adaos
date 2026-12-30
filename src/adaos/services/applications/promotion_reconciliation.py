"""Rejoin completed local publication receipts to their installed Application.

No publication, activation, data adoption or new acceptance takes place here.
The existing completed promotion is authority; channels are its CAS projection.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from packaging.version import Version

from adaos.domain.artifact_release import WorkspaceLock
from adaos.services.artifact_pipeline.candidates import CandidateStore
from adaos.services.artifact_pipeline.publication import PROMOTION_OPERATION_SCHEMA
from adaos.services.artifact_pipeline.storage import mutation_lock, MutationLockTimeout
from .registry_navigation import NavigationProjectionUnavailable
from .store import ApplicationStore

_LOG = logging.getLogger(__name__)


def _has_unresolved_current_operation(store, application_id, release_digest, promotion, *, completing=None):
    """Fence live work while ignoring uncertainty superseded by this promotion.

    An older ``unknown`` operation for another exact release cannot still own
    the installed Workspace after a later promotion has completed and all of
    its receipts have been verified.  Treating that historical journal as
    live forever prevents the completed receipt from repairing its channel
    projection.  Applying/reconciling work, ambiguous journals and work for
    the current release remain hard fences.
    """
    unresolved = store.list_operations(
        application_id, statuses={'applying', 'unknown', 'reconciling'})
    completed_at = promotion.get('updated_at')
    try:
        completed_at = datetime.fromisoformat(completed_at) if completed_at else None
    except (TypeError, ValueError):
        completed_at = None
    for operation in unresolved:
        if completing is not None and operation == completing:
            continue  # Its exact committed cutover is being observed under its operation lease.
        if operation.status != 'unknown':
            return True
        target_digest = operation.plan.get('release_digest')
        if not target_digest or target_digest == release_digest or completed_at is None:
            return True
        try:
            operation_at = datetime.fromisoformat(operation.updated_at)
        except (TypeError, ValueError):
            return True
        if operation_at >= completed_at:
            return True
    return False


def completed_promotion(state, candidate):
    """Require exact Stable and Workspace receipts, never a loose status bit."""
    candidates = CandidateStore(Path(state) / 'artifact_pipeline/candidates')
    path = Path(state) / 'artifact_pipeline/promotions' / (candidates.path(candidate.candidate_id).stem + '.json')
    if not path.is_file():
        return None
    record = json.loads(path.read_text(encoding='utf8'))
    if (record.get('schema') != PROMOTION_OPERATION_SCHEMA or record.get('status') != 'completed'
            or record.get('phase') != 'completed'
            or record.get('candidate_id') != candidate.candidate_id
            or record.get('project_id') != candidate.project_id
            or record.get('release_digest') != candidate.release_digest):
        return None
    receipts = record.get('receipts') or {}
    pointer = (receipts.get('channel_moved') or {}).get('pointer') or {}
    activation = receipts.get('workspace_activated') or {}
    binding = record.get('attestation_binding') or {}
    attestations = binding.get('attestation_set') or {}
    if (pointer.get('channel') != 'stable' or pointer.get('project_id') != candidate.project_id
            or pointer.get('release_digest') != candidate.release_digest or not activation.get('workspace_lock')):
        return None
    if (binding.get('status') != 'completed' or attestations.get('project_id') != candidate.project_id
            or attestations.get('release_digest') != candidate.release_digest):
        return None
    lock = WorkspaceLock.from_mapping(activation['workspace_lock'])
    if (activation.get('lock_digest') != lock.to_dict()['lock_digest']
            or not any(s.project_id == candidate.project_id and s.release_digest == candidate.release_digest for s in lock.slots)):
        return None
    return record


def _reconcile_completed_workspace_promotions(owner, *, limit=2, application_id=None, completing=None):
    owner = getattr(owner, 'authority_context', None) or owner
    state, workspace = Path(owner.paths.state_dir()), Path(owner.paths.workspace_dir())
    store = ApplicationStore(state)
    if completing is not None and (application_id != completing.application_id
            or completing.plan.get('action') != 'promote_stable'):
        raise ValueError('Completed publication must belong to the exact Application acceptance')
    config = getattr(owner, 'config', None)
    subnet = str(getattr(config, 'subnet_id_value', None) or getattr(config, 'subnet_id', None) or '')
    if not subnet:
        return []
    publisher = subnet if subnet.startswith('subnet:') else 'subnet:' + subnet
    require_addressed = bool(getattr(owner, 'application_registry_profile_required', False))
    lock_path = workspace / '.adaos/workspace.lock.json'
    if not lock_path.is_file():
        return []
    if application_id is None:
        try:
            candidates = store._navigation_projection().workspace_promotion_candidates(publisher)
        except NavigationProjectionUnavailable as exc:
            _LOG.info('Completed publication projection deferred reason=%s', exc.reason_code)
            return []
        if candidates == () or (candidates is None and require_addressed):
            return []
    else:
        candidates = (application_id,)

    results = []
    # Serialize with the existing publication writer, not a second delivery lock.
    with mutation_lock(workspace / '.adaos/.workspace-writer.lock', timeout_s=.25):
        if not lock_path.is_file():
            return results
        lock = WorkspaceLock.from_mapping(json.loads(lock_path.read_text(encoding='utf8')))
        if candidates is None:
            editions = {item.application_id: item for item in store.list_selected_runtime_editions()}
            installations = store.list_installations()
        else:
            editions = None
            installations = []
            for candidate_id in candidates:
                try:
                    installations.append(store.get_installation(candidate_id))
                except FileNotFoundError:
                    continue
        for installed in installations:
            if installed.status != 'active':
                continue
            app = store.get_application(installed.application_id)
            if app.publisher_ref != publisher:
                continue
            digest = installed.installed_release_digest
            channels = store.get_channels(app.application_id).get('channels') or {}
            if channels.get('stable') == digest:
                continue
            if completing is None and channels.get('prerelease') not in {None, digest}:
                continue
            if completing is not None and (digest != completing.plan['release_digest']
                    or channels.get('stable') != completing.plan['stable_release_digest']):
                continue
            try:
                if editions is None:
                    current = store.read_application_runtime_channel(
                        app.application_id, require_addressed=require_addressed,
                    ).selected_edition
                else:
                    current = editions.get(app.application_id)
                if current is None or (current.source, current.runtime_root_ref, current.release_digest) != (
                    'stable_installation', 'workspace', digest,
                ):
                    continue
                if not any(s.project_id == app.legacy_project_id and s.release_digest == digest for s in lock.slots):
                    continue
                release = store.get_release(app.application_id, digest)
                if channels.get('stable'):
                    previous = store.get_release(app.application_id, channels['stable'])
                    if Version(previous.project_release.version) >= Version(release.project_release.version):
                        continue  # An intentionally selected older Workspace never rolls back the channel.
                candidate = CandidateStore(state / 'artifact_pipeline/candidates').load(release.accepted_candidate_id)
                if candidate.status != 'accepted' or candidate.project_id != app.legacy_project_id or candidate.release_digest != digest:
                    continue
                if completing is not None and candidate.candidate_id != completing.plan['candidate_id']:
                    continue
                record = completed_promotion(state, candidate)
                if record is None:
                    continue
                if _has_unresolved_current_operation(store, app.application_id, digest, record, completing=completing):
                    continue
                # Normal installation reconciliation verifies the current exact
                # component/dependency closure and preserves local data.
                from .service import ApplicationService
                ApplicationService(store).reconcile_workspace_installation(app.application_id, digest, lock)
                with mutation_lock(store.lock_path, timeout_s=30):
                    if _has_unresolved_current_operation(store, app.application_id, digest, record, completing=completing):
                        continue
                    current_installation = store.get_installation(app.application_id)
                    if current_installation.status != 'active' or current_installation.installed_release_digest != digest:
                        continue
                    from .runtime_channel import ApplicationRuntimeChannel
                    channel = ApplicationRuntimeChannel(state, app.application_id)
                    with channel.execution("workspace", digest,
                                           expected_edition=(current.revision, current.source)):
                        store.set_channel(app.application_id, 'stable', digest, expected_release_digest=channels.get('stable'))
                # The existing lease observer emits channel-revision changes.
                results.append({'application_id': app.application_id, 'candidate_id': candidate.candidate_id,
                                'release_digest': digest, 'status': 'reconciled'})
            except (OSError, ValueError, KeyError, RuntimeError):
                _LOG.warning('Completed publication projection could not reconcile application=%s', app.application_id, exc_info=True)
            if len(results) >= limit:
                break
    return results


def reconcile_completed_workspace_promotions(owner, *, limit=2, application_id=None, completing=None):
    try:
        return _reconcile_completed_workspace_promotions(owner, limit=limit, application_id=application_id,
                                                         completing=completing)
    except MutationLockTimeout:
        if completing is not None:
            raise
        return []  # A foreground publication owns the same writer; observe on the next cadence.
