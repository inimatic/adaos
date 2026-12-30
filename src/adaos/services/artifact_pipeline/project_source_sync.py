"""Core-owned, restartable complete-Project source synchronization.

The existing checkpoint-intent owner retains source independently of packages.
Transport reads are proof reads from the remote retention ref, never Redis HEAD.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path
import re
from typing import Any, Protocol
from uuid import uuid4

import yaml
from jsonschema import Draft202012Validator

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.authoring_source_policy import (
    LOCAL_AUTHORING_STATE_DIRS, LOCAL_AUTHORING_STATE_FILES, WORKER_CONTEXT_ATTACHMENT_DIRS,
)
from adaos.services.development_source_admission import (
    SourceAdmissionError, assert_project_ownership, project_owned_refs, source_write_admission, ownership_inventory,
)
from .source_snapshots import SourceSnapshot, SourceSnapshotError
from .storage import atomic_write_bytes, atomic_write_json, mutation_lock


class SourceSyncError(RuntimeError):
    code = "project_source_sync_failed"


class SourceTransport(Protocol):
    def status(self, scope: dict) -> dict: ...
    def read(self, scope: dict, operation_id: str, revision: str | None = None) -> dict | None: ...
    def write(self, request: dict) -> dict: ...


_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
_SHA = re.compile(r"^[a-f0-9]{40}(?:[a-f0-9]{24})?$")
_SKIP = {'.git', '.venv', '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache',
         'node_modules', '.runtime', '.tmp', '.adaos', 'ui_revisions', *LOCAL_AUTHORING_STATE_DIRS,
         *WORKER_CONTEXT_ATTACHMENT_DIRS}
_EPHEMERAL = {'.DS_Store', '.mutation.lock', *LOCAL_AUTHORING_STATE_FILES}
_SOURCE_WRITER_RELEASED_STATES = {'remote_confirmed', 'rejected', 'deferred'}
SOURCE_STORAGE_RESERVE_REQUIRED = 'source_storage_reserve_required'


def _is_ephemeral_source(relative: Path) -> bool:
    return (any(part in _SKIP for part in relative.parts[:-1])
            or relative.name in _EPHEMERAL or relative.suffix in {'.pyc', '.pyo'})


def project_component_source(snapshot: SourceSnapshot) -> SourceSnapshot:
    """Apply the Project's transient-file policy to a retained component.

    Historical component checkpoints can retain Builder working metadata.
    Comparing a Project capture with that checkpoint uses the same source boundary;
    tests, application code and resources still compare byte for byte.
    """
    return SourceSnapshot(tuple((name, raw) for name, raw in snapshot.entries
                                if not _is_ephemeral_source(Path(name))))


def _token(value: str) -> str:
    if not _ID.fullmatch(value):
        raise SourceSyncError("Invalid source operation identity")
    return value


def capture_project(workspace: Path, project_id: str) -> SourceSnapshot:
    """Hold all participating Project files together, including tests/resources."""
    return _capture_project(workspace, project_id, admit_ownership=True)


def _private_context_artifacts(workspace: Path, scopes: set[tuple[str, str]]) -> tuple[set[Path], dict[Path, bytes]]:
    """Exclude declared private Builder inputs, retaining runtime resources.

    Development Sessions retain these inputs independently. Unlisted files,
    unmanaged resources and publishable groups remain part of source.
    """
    schema = json.loads((Path(__file__).resolve().parents[2] / 'abi/skill.artifact_group.v1.schema.json').read_text(encoding='utf-8'))
    validator = Draft202012Validator(schema)
    excluded: set[Path] = set()
    guards: dict[Path, bytes] = {}
    for kind, name in scopes:
        if kind != 'skills':
            continue
        root = workspace / kind / name / 'artifacts'
        if (not root.is_dir() or root.is_symlink()
                or getattr(root.lstat(), 'st_file_attributes', 0) & 0x400):
            continue
        for manifest in root.glob('*/manifest.yaml'):
            if (not manifest.is_file() or manifest.is_symlink() or manifest.parent.is_symlink()
                    or getattr(manifest.parent.lstat(), 'st_file_attributes', 0) & 0x400):
                continue  # Normal source capture still rejects these links.
            raw = manifest.read_bytes()
            value = yaml.safe_load(raw)
            if not isinstance(value, dict) or value.get('schema') != 'adaos.skill.artifact_group.v1':
                continue
            if (not validator.is_valid(value) or value['skill_ref'] != f'skill:{name}'
                    or value['group_id'] != manifest.parent.name
                    or value['digest'] != canonical_payload_digest({k: v for k, v in value.items() if k != 'digest'})):
                raise SourceSyncError('Managed source artifact manifest is invalid')
            items = value['items']
            if not items or any(item['publication'] != 'private' for item in items):
                continue
            guards[manifest] = raw
            excluded.add(manifest.relative_to(workspace))
            for item in items:
                excluded.add((manifest.parent / item['path']).relative_to(workspace))
    return excluded, guards


def _capture_project(workspace: Path, project_id: str, *, admit_ownership: bool) -> SourceSnapshot:
    """Historical capture is restricted to the Core ownership recovery owner."""
    workspace = Path(workspace).resolve()
    project_id = _token(project_id)
    manifest = workspace / 'projects' / project_id / 'project.yaml'
    definition = yaml.safe_load(manifest.read_text(encoding='utf-8-sig'))
    if not isinstance(definition, dict) or definition.get('id') != project_id:
        raise SourceAdmissionError('Project folder and manifest identity disagree')
    if admit_ownership:
        assert_project_ownership(workspace / 'projects', definition)
    scopes = {('projects', project_id)}
    scopes.update((kind + 's', name) for ref in project_owned_refs(definition)
                  for kind, name in [ref.split(':')])
    for parts in scopes:
        root = workspace.joinpath(*parts)
        if not root.is_dir() or root.is_symlink() or getattr(root.lstat(), 'st_file_attributes', 0) & 0x400:
            raise SourceSyncError(f"Owned source is unavailable: {'/'.join(parts)}")
    private_context, context_guards = _private_context_artifacts(workspace, scopes)

    def skip(relative: Path) -> bool:
        parts = relative.parts
        # The capture walker probes directories using a synthetic final filename.
        if relative.name == '.source-probe':
            directory = tuple(parts[:-1])
            selected = any(directory == scope[:len(directory)] or directory[:2] == scope for scope in scopes)
        else:
            selected = len(parts) >= 3 and tuple(parts[:2]) in scopes
        return (not selected or relative in private_context
                or _is_ephemeral_source(Path(*parts[2:])))

    snapshot = SourceSnapshot.capture(workspace, skip=skip)
    if any(not path.is_file() or path.read_bytes() != raw for path, raw in context_guards.items()):
        raise SourceSyncError('Source artifact publication changed during capture')
    captured = yaml.safe_load(dict(snapshot.entries)[f'projects/{project_id}/project.yaml'])
    if captured != definition:
        raise SourceSyncError("Project composition changed during source capture")
    return snapshot


class ProjectSourceSync:
    def __init__(self, *, state_root: Path, workspace: Path, subnet_id: str, node_id: str,
                 transport: SourceTransport):
        self.root = Path(state_root) / 'checkpoint-intents' / 'projects'
        self.workspace = Path(workspace).resolve()
        self.subnet = _token(subnet_id)
        self.node = _token(node_id)
        self.transport = transport

    def _scope(self, project_id: str, change_id: str) -> dict:
        return {'project_id': _token(project_id), 'change_id': _token(change_id),
                'subnet_id': self.subnet, 'node_id': self.node}

    def _read_json(self, path: Path) -> dict:
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(value, dict):
                raise SourceSyncError('Invalid retained source intent')
            return value
        except FileNotFoundError:
            return {}

    def _binding(self, scope: dict, remote: dict) -> dict:
        path = self.root / scope['project_id'] / 'binding.json'
        expected = {'project_id': scope['project_id'], 'subnet_id': self.subnet, 'node_id': self.node,
                    'workspace': str(self.workspace), 'repository': remote['repository'], 'target': remote['target']}
        current = self._read_json(path)
        if current:
            if any(current.get(k) != v for k, v in expected.items()):
                raise SourceSyncError('Project source repository/context binding changed')
            return current
        current = {**expected, 'context_generation': uuid4().hex}
        atomic_write_json(path, current)
        return current

    def _paths(self, scope: dict, operation_id: str) -> tuple[Path, Path]:
        folder = self.root / scope['project_id'] / 'operations' / _token(operation_id)
        return folder / 'intent.json', folder / 'source.zip'

    def _change_heads(self, project_id: str) -> dict:
        index = self.root / project_id / 'change-heads.json'
        if index.is_file():
            return self._read_json(index)
        operations = index.parent / 'operations'
        if not operations.is_dir():
            return {}
        # Older stores kept a single Project head. The confirmed intents still
        # identify each Change and its sequence, including changes now offline.
        heads = {}
        for path in operations.glob('*/intent.json'):
            intent = self._read_json(path)
            if intent.get('state') != 'remote_confirmed':
                continue
            request = intent['request']
            if (request['project_id'], request['subnet_id'], request['node_id']) != (project_id, self.subnet, self.node):
                raise SourceSyncError('Confirmed source belongs to another publisher or Project')
            change = _token(request['change_id'])
            if intent['sequence'] > heads.get(change, {}).get('sequence', 0):
                heads[change] = {'sequence': intent['sequence'], 'operation_id': request['operation_id']}
        atomic_write_json(index, heads)
        return heads

    def _confirmation(self, scope: dict) -> dict:
        project = scope['project_id']
        latest = self._read_json(self.root / project / 'confirmed.json')
        head = self._change_heads(project).get(scope['change_id'])
        if not head or (head['operation_id'] == latest.get('operation_id') and latest.get('change_id') == scope['change_id']):
            return latest
        path, _ = self._paths(scope, head['operation_id'])
        intent = self._read_json(path)
        receipt = intent.get('receipt') or {}
        if (intent.get('state') != 'remote_confirmed' or intent.get('sequence') != head['sequence']
                or receipt.get('operation_id') != head['operation_id']
                or any(receipt.get(key) != value for key, value in scope.items())):
            raise SourceSyncError('Change source head differs from its retained operation')
        return {**receipt, 'local_sequence': head['sequence']}

    def _verified_snapshot(self, intent: dict, response: dict) -> SourceSnapshot:
        for key, expected in intent['request'].items():
            if key != 'archive_b64' and response.get(key) != expected:
                raise SourceSyncError(f'Remote source marker differs: {key}')
        if response.get('state') != 'remote_confirmed' or not _SHA.fullmatch(str(response.get('commit') or '')):
            raise SourceSyncError('Remote source commit is unverified')
        request = intent['request']
        expected_path = f"subnets/{request['subnet_id']}/nodes/{request['node_id']}/projects/{request['project_id']}/source"
        if response.get('stored_path') != expected_path:
            raise SourceSyncError('Remote source path differs from Project binding')
        tree = str(response.get('tree') or '')
        if not _SHA.fullmatch(tree):
            raise SourceSyncError('Remote source tree is unverified')
        snapshot = SourceSnapshot.from_archive(base64.b64decode(response['archive_b64'], validate=True))
        if snapshot.digest != intent['snapshot_digest'] or snapshot.tree(tree) != tree or response.get('inventory') != snapshot.inventory:
            raise SourceSyncError('Remote full-Project source proof differs from retained snapshot')
        if intent.get('commit') and intent['commit'] != response['commit']:
            raise SourceSyncError('Source receipt commit changed')
        return snapshot

    def _reconcile(self, intent: dict, intent_path: Path) -> dict:
        request = intent['request']
        scope = {k: request[k] for k in ('project_id', 'change_id', 'subnet_id', 'node_id')}
        response = self.transport.read(scope, request['operation_id'], intent.get('commit'))
        if response is None:
            if intent.get('state') == 'remote_confirmed':
                raise SourceSyncError('Previously confirmed remote source retention ref disappeared')
            return intent
        self._verified_snapshot(intent, response)
        receipt = {k: v for k, v in response.items() if k != 'archive_b64'}
        result = {**intent, 'state': 'remote_confirmed', 'commit': receipt['commit'], 'receipt': receipt}
        atomic_write_json(intent_path, result)
        heads = self._change_heads(scope['project_id'])
        if intent['sequence'] > heads.get(scope['change_id'], {}).get('sequence', 0):
            heads[scope['change_id']] = {'sequence': intent['sequence'], 'operation_id': request['operation_id']}
            atomic_write_json(self.root / scope['project_id'] / 'change-heads.json', heads)
        confirmed_path = self.root / scope['project_id'] / 'confirmed.json'
        previous = self._read_json(confirmed_path)
        if int(intent['sequence']) >= int(previous.get('local_sequence', 0)):
            atomic_write_json(confirmed_path, {**receipt, 'local_sequence': intent['sequence']})
        return result

    def checkpoint(self, project_id: str, change_id: str, *, operation_id: str) -> dict:
        return self._checkpoint(project_id, change_id, operation_id=operation_id)

    def checkpoint_frozen(self, project_id: str, change_id: str, *, operation_id: str,
                          snapshot: SourceSnapshot, custody: dict | None = None) -> dict:
        """Retain an independently qualified historical generation, never restore DEV.

        Callers own admission of the historical basis. The same serialized writer,
        immutable intent, remote proof read and lost-reply recovery apply here.
        """
        definition = yaml.safe_load(dict(snapshot.entries).get(f'projects/{_token(project_id)}/project.yaml', b''))
        if not isinstance(definition, dict) or definition.get('id') != project_id:
            raise SourceSyncError('Frozen source Project identity differs')
        scopes = {('projects', project_id)} | {
            (kind + 's', name) for ref in project_owned_refs(definition) for kind, name in [ref.split(':')]}
        if any(tuple(Path(name).parts[:2]) not in scopes for name, _ in snapshot.entries):
            raise SourceSyncError('Frozen source contains unowned files')
        return self._checkpoint(project_id, change_id, operation_id=operation_id, snapshot=snapshot, custody=custody)

    def _checkpoint(self, project_id: str, change_id: str, *, operation_id: str,
                    snapshot: SourceSnapshot | None = None, custody: dict | None = None) -> dict:
        scope = self._scope(project_id, change_id)
        # This is a repository-wide gate, including unfinished writes after restart.
        with mutation_lock(self.root.parent / '.writer.lock', timeout_s=120):
            active_path = self.root / 'active.json'
            active = self._read_json(active_path)
            if active:
                previous_path, _ = self._paths(active['scope'], active['operation_id'])
                previous = self._read_json(previous_path)
                if not previous:
                    raise SourceSyncError('Active source operation lost its durable intent')
                previous = self._reconcile(previous, previous_path)
                same = active == {'scope': scope, 'operation_id': operation_id}
                writer_released = previous['state'] in _SOURCE_WRITER_RELEASED_STATES
                if not writer_released and not same:
                    raise SourceSyncError('Previous source outcome requires reconciliation before another write')
                if writer_released:
                    atomic_write_json(active_path, {})
            intent_path, archive_path = self._paths(scope, operation_id)
            intent = self._read_json(intent_path)
            if intent:
                if any(intent['request'].get(k) != v for k, v in scope.items()):
                    raise SourceSyncError('Source operation identity was reused')
                frozen = SourceSnapshot.from_archive(archive_path.read_bytes())
                if frozen.digest != intent['snapshot_digest']:
                    raise SourceSyncError('Retained source snapshot changed')
                if snapshot is not None and snapshot.digest != frozen.digest:
                    raise SourceSyncError('Source operation names another frozen generation')
                if custody != intent['request'].get('custody'):
                    raise SourceSyncError('Source operation names another custody role')
                intent = self._reconcile(intent, intent_path)
                if intent['state'] == 'rejected':
                    raise SourceSyncError('Rejected source operation is retained; use a newly admitted operation')
            else:
                remote = self.transport.status(scope)
                if snapshot is None:
                    with source_write_admission(self.workspace / 'projects'):
                        binding = self._binding(scope, remote)
                        frozen = capture_project(self.workspace, project_id)
                else:
                    binding = self._binding(scope, remote)
                    frozen = snapshot
                request = {**scope, 'operation_id': _token(operation_id), 'repository': binding['repository'],
                           'expected_base': remote['base'], 'expected_head': remote['head'],
                           'expected_writer': remote['writer'], 'snapshot_digest': frozen.digest,
                           'context_generation': binding['context_generation']}
                if custody is not None:
                    request['custody'] = dict(custody)
                sequence_path = self.root / 'sequence.json'
                sequence = int(self._read_json(sequence_path).get('value', 0)) + 1
                atomic_write_json(sequence_path, {'value': sequence})
                intent = {'schema': 'adaos.development.source_intent.v1', 'state': 'prepared', 'sequence': sequence,
                          'request': request, 'snapshot_digest': frozen.digest, 'inventory': frozen.inventory}
                atomic_write_bytes(archive_path, frozen.archive())
                atomic_write_json(intent_path, intent)
            if intent['state'] != 'remote_confirmed':
                atomic_write_json(active_path, {'scope': scope, 'operation_id': operation_id})
                intent = {**intent, 'state': 'sending'}
                intent.pop('defer_code', None)
                atomic_write_json(intent_path, intent)
                request = {**intent['request'], 'archive_b64': base64.b64encode(archive_path.read_bytes()).decode('ascii')}
                try:
                    self.transport.write(request)
                except Exception as exc:
                    # Only typed refusals guaranteed to precede Git mutation can
                    # release the writer. Transport/Git failures stay unknown.
                    code = getattr(exc, 'error_code', None)
                    if getattr(exc, 'status_code', None) != 409:
                        raise
                    if code == SOURCE_STORAGE_RESERVE_REQUIRED:
                        intent = {**intent, 'state': 'deferred', 'defer_code': code}
                    elif code in {
                        'source_base_revision_changed', 'source_remote_diverged',
                        'source_component_owner_transfer_required', 'source_project_context_transfer_required',
                        'source_historical_custody_authority_required', 'source_historical_custody_owner_mismatch',
                    }:
                        intent = {**intent, 'state': 'rejected', 'rejection_code': code}
                    else:
                        raise
                    atomic_write_json(intent_path, intent)
                    atomic_write_json(active_path, {})
                    # Preserve the frozen intent for the next proof read.
                    raise
                # Even a successful reply needs an independent proof read.
                intent = self._reconcile(intent, intent_path)
                if intent['state'] != 'remote_confirmed':
                    raise SourceSyncError('Source delivery remains unverified')
            atomic_write_json(active_path, {})
            return self._projection(scope, intent)

    def _projection(self, scope: dict, intent: dict | None = None) -> dict:
        local_revision = None
        local_diagnostic = None
        try:
            with source_write_admission(self.workspace / 'projects'):
                local_revision = capture_project(self.workspace, scope['project_id']).digest
        except (SourceAdmissionError, SourceSnapshotError, SourceSyncError, OSError, UnicodeError, yaml.YAMLError) as exc:
            # A malformed/ambiguous current DEV must not hide a retained receipt
            # or remote outage. Capture/write admission remains strict.
            local_diagnostic = {'code': getattr(exc, 'code', 'local_source_unverified'), 'detail': str(exc)}
        confirmed = self._confirmation(scope)
        return {'project_id': scope['project_id'], 'local_revision': local_revision,
                'local_availability': 'verified' if local_revision else 'unverified',
                'local_diagnostic': local_diagnostic,
                'captured_revision': (intent or {}).get('snapshot_digest'),
                'confirmed_revision': confirmed.get('snapshot_digest'), 'confirmed': confirmed or None,
                'confirmation_scope': ('change' if confirmed.get('change_id') == scope['change_id'] else
                                       'project' if confirmed else None),
                'integration': confirmed.get('integration'),
                'state': ('local_unverified' if local_revision is None else
                          'synchronized' if confirmed.get('snapshot_digest') == local_revision else 'local_changes'),
                'operation_state': (intent or {}).get('state')}

    def status(self, project_id: str, change_id: str) -> dict:
        scope = self._scope(project_id, change_id)
        with mutation_lock(self.root.parent / '.writer.lock', timeout_s=120):
            active = self._read_json(self.root / 'active.json')
            availability = 'verified'
            observed = None
            divergent = False
            remote_diagnostic = None
            try:
                remote = self.transport.status(scope)
                binding = self._read_json(self.root / project_id / 'binding.json')
                if binding:
                    self._binding(scope, remote)
                if active:
                    path, _ = self._paths(active['scope'], active['operation_id'])
                    observed = self._reconcile(self._read_json(path), path)
                    if observed['state'] in _SOURCE_WRITER_RELEASED_STATES:
                        atomic_write_json(self.root / 'active.json', {})
                        active = {}
                    else:
                        pending_remote = remote if active['scope'] == scope else self.transport.status(active['scope'])
                        expected = observed['request']
                        if any(pending_remote.get(key) != expected['expected_' + key] for key in ('base', 'head', 'writer')):
                            divergent = True
                confirmed = self._confirmation(scope)
                if confirmed:
                    path, _ = self._paths(scope, confirmed['operation_id'])
                    # Receipt belongs to its original Change, not the requested current Change.
                    verified = self._reconcile(self._read_json(path), path)
                    if not active:
                        observed = verified
                    if confirmed.get('change_id') == change_id and remote.get('head') != confirmed['commit']:
                        divergent = True
            except Exception as exc:
                availability = 'unverified'
                http_status = getattr(exc, 'status_code', None)
                error = ('Root source synchronization endpoint is unavailable (HTTP 404)'
                         if http_status == 404 else str(exc))
                remote_diagnostic = {
                    'code': ('source_endpoint_unavailable' if http_status == 404 else
                             getattr(exc, 'error_code', None) or 'remote_source_unverified'),
                    'http_status': http_status, 'detail': error,
                }
            result = self._projection(scope, observed)
            result['remote_availability'] = availability
            result['remote_diagnostic'] = remote_diagnostic
            if active:
                result['pending_operation'] = active
            if divergent:
                result['state'] = 'diverged'
            if availability != 'verified':
                result['state'] = 'reconciling'
                result['diagnostic'] = error
            elif not divergent and active and (observed or {}).get('state') != 'remote_confirmed':
                result['state'] = 'reconciling'
            return result

    def census(self) -> dict:
        """Inventory legacy and synthetic DEV equally; missing proof stays unknown."""
        projects_root = self.workspace / 'projects'
        with source_write_admission(projects_root):
            owners = ownership_inventory(projects_root)
            conflicts = {ref: values for ref, values in owners.items() if len(values) > 1}
            projects = []
            for manifest in sorted(projects_root.glob('*/project.yaml')):
                definition = yaml.safe_load(manifest.read_text(encoding='utf-8-sig'))
                token = _token(str(definition['id']))
                refs = project_owned_refs(definition)
                binding = self._read_json(self.root / token / 'binding.json')
                confirmed = self._read_json(self.root / token / 'confirmed.json')
                ambiguous = [ref for ref in refs if ref in conflicts]
                missing = [ref for ref in refs for kind, name in [ref.split(':')]
                           if not (self.workspace / (kind + 's') / name).is_dir()]
                projects.append({'project_id': token, 'version': str(definition.get('version') or ''),
                    'owned': list(refs), 'ownership_conflicts': ambiguous, 'missing_source': missing,
                    'repository': binding.get('repository'), 'context_generation': binding.get('context_generation'),
                    'confirmed_commit': confirmed.get('commit'), 'retention_ref': confirmed.get('retention_ref'),
                    'source_custody': 'confirmed_receipt_retained' if confirmed else 'unverified_legacy_source',
                    'admission': 'ownership_conflict' if ambiguous else 'missing_source' if missing else 'available'})
            unowned = []
            for kind in ('skill', 'scenario'):
                for manifest in sorted((self.workspace / (kind + 's')).glob(f'*/{kind}.yaml')):
                    ref = f'{kind}:{manifest.parent.name}'
                    if ref not in owners:
                        unowned.append(ref)
            return {'schema': 'adaos.development.source_census.v1', 'workspace': str(self.workspace),
                    'project_count': len(projects), 'projects': projects, 'conflicting_owners': conflicts,
                    'unowned_components': unowned, 'remote_proof': 'receipt_inventory_only_not_fresh_remote_verification'}

    def read_confirmed_snapshot(self, project_id: str, change_id: str, *, operation_id: str) -> tuple[dict, SourceSnapshot]:
        """Read a retained whole-Project generation through the publisher's remote proof."""
        scope = self._scope(project_id, change_id)
        intent_path, _ = self._paths(scope, operation_id)
        intent = self._read_json(intent_path)
        if not intent or intent['state'] != 'remote_confirmed':
            raise SourceSyncError('Restore requires a confirmed source operation')
        if any(intent['request'].get(key) != value for key, value in scope.items()):
            raise SourceSyncError('Confirmed source belongs to another change or publisher')
        response = self.transport.read(scope, operation_id, intent['commit'])
        if not response:
            raise SourceSyncError('Confirmed remote source is unavailable')
        snapshot = self._verified_snapshot(intent, response)
        return {key: value for key, value in response.items() if key != 'archive_b64'}, snapshot

    def restore(self, project_id: str, change_id: str, *, operation_id: str, destination: Path) -> dict:
        """Restore only into a clean destination; applying to active DEV is separate."""
        receipt, snapshot = self.read_confirmed_snapshot(project_id, change_id, operation_id=operation_id)
        snapshot.materialize(Path(destination))
        restored = capture_project(Path(destination), project_id)
        if restored.digest != snapshot.digest:
            raise SourceSyncError('Clean restore inventory differs')
        return {'state': 'restored', 'project_id': project_id, 'commit': receipt['commit'],
                'snapshot_digest': restored.digest, 'inventory': restored.inventory}
