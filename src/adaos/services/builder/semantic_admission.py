"""Core-issued, immutable admission for bounded proposals, independent of the model."""
from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from .publication_edit_basis import PublicationEditBasis
from .semantic_graph import (
    INSPECTION_PROPERTY, INSPECTION_SELECTION, MOMENT_MEMBER_ORDER, MOMENT_ADVICE_COPY, SemanticGraphService, _read, _label, _view,
    digest, reduce_graph, verify_baseline, scope_filter, scope_property, scope_values,
    guard_condition, guard_values, inspection_surface, inspection_values, operation_property,
)
from .semantic_inspector import semantic_refs, dependency_refs
from .semantic_ui import _operation_root
from .workflow import BuilderWorkflowError, _LOCK

ADMISSION_SCHEMA = 'adaos.builder.semantic_admission.v1'
PROPOSAL_SCHEMA = 'adaos.builder.semantic_op_proposal.v1'
OPTION_SET_SCHEMA = 'adaos.builder.semantic_option_set.v1'
DEFAULT_SUPPORTED = ('label.set', 'view.fields.reorder', 'view.scope.value.set', 'command.guard.value.set')
SUPPORTED = (*DEFAULT_SUPPORTED, INSPECTION_SELECTION, MOMENT_MEMBER_ORDER, MOMENT_ADVICE_COPY)
_REFINEMENT_REPLIES = {'copy': 'copy_refinement_reply', 'order': 'order_refinement_reply'}


def compiler_digest():
    source = Path(__file__).resolve().parent
    abi = source.parents[1] / 'abi'
    noncompiler = {'semantic_admission.py', 'semantic_proposer.py', 'semantic_inspector.py',
                   'semantic_edit_requests.py', 'semantic_label_requests.py'}
    paths = sorted(path for path in source.glob('semantic_*.py') if path.name not in noncompiler) + [abi / name for name in (
        'webui.semantic.v2.schema.json', 'builder.semantic_graph_change.v1.schema.json',
        'builder.semantic_graph.v1.schema.json', 'builder.semantic_op_proposal.v1.schema.json',
        'builder.semantic_option_set.v1.schema.json')]
    paths.extend(source / name for name in ('task_acceptance.py', 'task_preservation.py', 'task_assertions.py',
        'task_interpretation.py', 'task_spec.py', 'prototype_context.py','task_realization.py', 'prototype_stage.py', 'prototype_contracts.py',
        'source_literals.py', 'source_operators.py', 'source_relations.py', 'source_obligations.py', 'timestamp_labels.py',
        'source_field_bindings.py', 'deterministic_task.py', 'operation_contract.py', 'interpretation_boundary.py',
        'prototype_additive_evolution.py', 'workspace_browsing.py'))
    paths.extend(source / name for name in ('publication_edit_basis.py', 'publication_semantic_edits.py',
                                            'activity_design_proposal.py', 'activity_required_notice.py',
                                            'activity_order_revision.py', 'activity_advice_revision.py'))
    paths.extend(abi / name for name in ('builder.prototype_brief.v1.schema.json', 'builder.task_interpretation.v1.schema.json',
        'builder.semantic_prototype_candidate.v1.schema.json', 'builder.semantic_prototype_candidate.v2.schema.json'))
    paths.extend([abi / 'ui.collection_editor.contract.v1.json', abi / 'ui.collection_editor.contract.v1.5.0.json',
                  abi / 'ui.workspace_observation.contract.v1.json', abi / 'ui.workspace_observation.contract.v1.1.0.json',
                  *(abi / f'ui.workspace_observation.contract.v{version}.json' for version in ('1.2.0','1.4.0','1.5.0','1.6.0','1.7.0','1.8.0','1.9.0','1.10.0','1.11.0','1.12.0')),
                  abi / 'ui.workspace_preview.v1.schema.json',
                  abi / 'ui.component_contract.v1.schema.json', abi / 'ui.choice_value_label_texts.v1.schema.json',
                  abi / 'webui.v1.schema.json', abi / 'ui.task_progress.v1.schema.json',
                  source.parent / 'ui_component_contracts.py'])
    from adaos.services.ui_component_contracts import project_component_contract, project_workspace_component_contract
    from adaos.services.webui_interaction import webui_interaction_policy
    return digest({**{str(path.relative_to(source.parents[1])): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths},
        'selected_component_declaration': project_component_contract()['provenance']['source_digest'],
        'selected_workspace_declaration': project_workspace_component_contract()['provenance'],
        'webui_interaction_policy': webui_interaction_policy()['source_digest']})


def proposal_contract() -> dict[str, Any]:
    return json.loads((Path(__file__).resolve().parents[2] / 'abi/builder.semantic_op_proposal.v1.schema.json').read_text(encoding='utf-8'))


def option_set_contract() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[2] / 'abi/builder.semantic_option_set.v1.schema.json'
    return json.loads(path.read_text(encoding='utf-8'))


@dataclass(slots=True)
class SemanticAdmissionService:
    graph: SemanticGraphService

    @classmethod
    def from_context(cls):
        return cls(SemanticGraphService.from_context())

    def _location(self, project_ref: str, admission_id: str | None = None):
        from .semantic_request_scope import current_target
        if current_target() is not None and current_target() != project_ref:
            raise BuilderWorkflowError('semantic admission target differs from the caller-selected project')
        if not re.fullmatch(r'scenario:[A-Za-z0-9_.-]{1,160}', project_ref):
            raise BuilderWorkflowError('semantic admission requires an exact scenario ref')
        root = self.graph.workflow.project_root('scenario', project_ref.partition(':')[2])
        private = _operation_root(self.graph.workflow, project_ref) / 'admissions'
        if admission_id is None:
            return root, private
        if not re.fullmatch(r'admission-[0-9a-f]{48}', admission_id):
            raise BuilderWorkflowError('invalid semantic admission identity')
        return root, private / (admission_id + '.json')

    def _base(self, project_ref: str):
        root, _private = self._location(project_ref)
        object_id = project_ref.partition(':')[2]
        gate = self.graph.workflow.prototype_edit_context('scenario', object_id)
        if not (gate.get('change') or {}).get('change_id') or not gate['capabilities']['can_edit_prototype']:
            raise BuilderWorkflowError('semantic admission requires an active editable Change')
        published = PublicationEditBasis.current(self.graph.workflow, object_id)
        if published is not None:
            gate = {**gate, 'base_publication_ref': published.publication_ref, 'publication_edit_basis': published}
            return root, gate, published.document, published.webui, published.locale_dictionaries
        document = _read(self.graph._file(root, 'semantic.webui.json'))
        runtime = _read(self.graph._file(root, 'webui.json'))
        baseline = verify_baseline(document, runtime, project_ref='project:' + object_id, runtime_root=root)
        locales = self.graph.verify_locale_assets(root, baseline)
        return root, gate, document, runtime, locales

    def begin(self, *, project_ref: str, instruction: str, source_message_id: str,
              write_refs: Sequence[str] | None = None, write_properties: Mapping[str, Sequence[str]] | None = None,
              operation_kinds: Sequence[str] = DEFAULT_SUPPORTED,
              max_ops: int = 1, expected_publication_ref: str | None = None,
              expected_revision: str | None = None, require_human_decision: bool = False,
              _refines: Mapping[str, Any] | None = None,
              _verbatim_order: Mapping[str, Any] | None = None,
              _verbatim_advice: Mapping[str, Any] | None = None,
              _model_order_scope: Mapping[str, str] | None = None,
              _model_advice_scope: Mapping[str, str] | None = None) -> dict[str, Any]:
        if (not isinstance(instruction, str) or not instruction.strip() or len(instruction) > 1000
                or not isinstance(source_message_id, str) or not source_message_id.strip() or len(source_message_id) > 240):
            raise BuilderWorkflowError('admission requires bounded verbatim user evidence')
        if isinstance(max_ops, bool) or not isinstance(max_ops, int) or not 1 <= max_ops <= 16:
            raise BuilderWorkflowError('invalid admitted operation capacity')
        if type(require_human_decision) is not bool or (require_human_decision and not (
                expected_publication_ref and expected_revision and write_refs and write_properties)):
            raise BuilderWorkflowError('model review requires an exact selected Prototype and property scope')
        kinds = sorted(set(operation_kinds))
        if not kinds or any(kind not in SUPPORTED for kind in kinds):
            raise BuilderWorkflowError('unsupported admission operation family')
        if _model_order_scope is not None and (
                _verbatim_order is not None or not isinstance(_model_order_scope, Mapping)
                or set(_model_order_scope) != {'ref', 'role'}):
            raise BuilderWorkflowError('model presentation order requires an exclusive exact moment scope')
        order_intake = _verbatim_order if _verbatim_order is not None else _model_order_scope
        if (MOMENT_MEMBER_ORDER in kinds or order_intake is not None) and not (
                kinds == [MOMENT_MEMBER_ORDER] and require_human_decision and max_ops == 1
                and order_intake and order_intake.get('role') in {'focal', 'supporting'}
                and (_verbatim_order is None or _verbatim_order.get('kind') == MOMENT_MEMBER_ORDER)
                and write_refs == [order_intake['ref']]
                and write_properties == {order_intake['ref']: [order_intake['role'] + '_refs']}):
            raise BuilderWorkflowError('moment order requires one exact, human-reviewed arrangement')
        order_digest = digest(_verbatim_order) if _verbatim_order is not None else None
        if _model_advice_scope is not None and (_verbatim_advice is not None or not isinstance(_model_advice_scope, Mapping)
                or set(_model_advice_scope) != {'ref', 'locale'}):
            raise BuilderWorkflowError('model tip copy requires an exclusive exact moment and locale')
        advice_intake = _verbatim_advice if _verbatim_advice is not None else _model_advice_scope
        if (MOMENT_ADVICE_COPY in kinds or advice_intake is not None) and not (
                kinds == [MOMENT_ADVICE_COPY] and require_human_decision and max_ops == 1
                and isinstance(advice_intake, Mapping) and advice_intake.get('locale') in {'en', 'ru'}
                and (_verbatim_advice is None or _verbatim_advice.get('kind') == MOMENT_ADVICE_COPY)
                and write_refs == [advice_intake.get('ref')]
                and write_properties == {advice_intake.get('ref'): ['advice.' + advice_intake['locale']]}):
            raise BuilderWorkflowError('tip copy requires one exact, human-reviewed supplemental locale')
        advice_digest = digest(_verbatim_advice) if _verbatim_advice is not None else None
        origin = {'instruction': instruction.strip(), 'source_message_id': source_message_id}
        admission_id = 'admission-' + digest([project_ref, source_message_id])[7:55]
        root, path = self._location(project_ref, admission_id)
        with _LOCK, mutation_lock(path.parent / '.mutation.lock'):
            root, gate, document, runtime, locales = self._base(project_ref)
            publication = gate.get('publication_edit_basis')
            revision = (publication.revision if publication is not None else
                        self.graph.workflow.current_prototype_revision('scenario', gate['object_id']))
            if ((expected_publication_ref is not None and gate.get('base_publication_ref') != expected_publication_ref)
                    or (expected_revision is not None and revision != expected_revision)
                    or (_refines and (gate['change']['change_id'] != _refines['change_id']
                                      or gate['generation'] != _refines['expected_generation']))):
                raise BuilderWorkflowError('Prototype changed before semantic admission; select its exact current source')
            requested_refs = sorted(set(write_refs)) if write_refs is not None else None
            requested_properties = ({ref: sorted(set(props)) for ref, props in write_properties.items()}
                                    if write_properties is not None else None)
            if requested_properties is not None and set(requested_properties) != set(requested_refs or []):
                raise BuilderWorkflowError('property scope requires exactly its explicit semantic refs')
            if path.is_file():
                retained = _read(path)
                if (retained['source_request'] != origin or retained['requested_write_refs'] != requested_refs
                        or retained.get('requested_write_properties') != requested_properties
                        or retained['operation_kinds'] != kinds or retained['max_ops'] != max_ops
                        or retained.get('refines') != _refines
                        or retained.get('verbatim_order_digest') != order_digest
                        or retained.get('verbatim_advice_digest') != advice_digest
                        or retained.get('model_order_scope') != _model_order_scope
                        or retained.get('model_advice_scope') != _model_advice_scope
                        or retained.get('require_human_decision', False) != require_human_decision):
                    raise BuilderWorkflowError('source message identity conflicts with retained semantic admission')
                if retained['change_id'] != gate['change']['change_id']:
                    raise BuilderWorkflowError('semantic admission belongs to another active Change')
                if ((expected_publication_ref is not None and retained.get('base_publication_ref') != expected_publication_ref)
                        or (expected_revision is not None and retained.get('source_revision') != expected_revision)):
                    raise BuilderWorkflowError('source message was already admitted against a different Prototype')
                return self._packet(retained)
            nodes = semantic_refs(document)
            order_captions = None
            if order_intake is not None:
                from .activity_order_revision import derive_order_revision, order_descriptor, reviewable_order
                if publication is None:
                    raise BuilderWorkflowError('moment order requires a selected immutable Prototype')
                if _verbatim_order is not None:
                    derive_order_revision(document, publication.brief, _verbatim_order)
                else:
                    _, order_captions = reviewable_order(document, publication.brief, order_intake['ref'], order_intake['role'])
                nodes.append(order_descriptor(document, order_intake, visible_refs=[node['ref'] for node in nodes]))
            advice_before, advice_parameters = None, None
            if advice_intake is not None:
                from .activity_advice_revision import advice_descriptor, advice_scope_values, derive_advice_revision
                if publication is None:
                    raise BuilderWorkflowError('tip edit requires a selected immutable Prototype')
                advice_before, advice_parameters = advice_scope_values(
                    document, publication.brief, advice_intake['ref'], advice_intake['locale'])
                if _verbatim_advice is not None:
                    derive_advice_revision(document, publication.brief, _verbatim_advice)
                nodes.append(advice_descriptor(document, advice_intake, visible_refs=[node['ref'] for node in nodes]))
            masks = []
            descriptors = []
            for node in nodes:
                if requested_refs is not None and node['ref'] not in requested_refs:
                    continue
                # Expanding the inspector's read inventory never implicitly
                # widens an established label/column write admission.
                if node['kind'] == 'surface' and (requested_properties is None or node['ref'] not in requested_properties):
                    continue
                properties = [value for value in node['supported_writes']
                              if (value == 'field_refs' and 'view.fields.reorder' in kinds)
                              or (value.startswith('scope_filters.') and 'view.scope.value.set' in kinds)
                              or (value == 'guard.when.value' and 'command.guard.value.set' in kinds)
                              or (value == INSPECTION_PROPERTY and INSPECTION_SELECTION in kinds)
                              or (value in {'focal_refs', 'supporting_refs'} and MOMENT_MEMBER_ORDER in kinds)
                              or (value.startswith('advice.') and MOMENT_ADVICE_COPY in kinds)
                              or (value.startswith(('title.', 'label.')) and 'label.set' in kinds)]
                if not properties:
                    continue
                if requested_properties is not None:
                    selected = requested_properties[node['ref']]
                    if not selected or not set(selected) <= set(properties):
                        raise BuilderWorkflowError('requested semantic properties are unsupported')
                    properties = selected
                values = {}
                for prop in properties:
                    if prop == 'guard.when.value':
                        values[prop] = copy.deepcopy(guard_condition(document, node['ref'])['value'])
                    elif prop.startswith('scope_filters.'):
                        values[prop] = copy.deepcopy(scope_filter(document, node['ref'], prop[len('scope_filters.'):-len('.value')])['value'])
                    elif prop == 'field_refs':
                        values[prop] = copy.deepcopy(_view(document, node['ref'])['field_refs'])
                    elif prop == INSPECTION_PROPERTY:
                        values[prop] = inspection_surface(document, node['ref'])['fixture']['initial_selection_ref']
                    elif prop in {'focal_refs', 'supporting_refs'}:
                        from .activity_order_revision import current_order
                        values[prop] = current_order(document, node['ref'], prop.removesuffix('_refs'))
                    elif prop.startswith('advice.'):
                        values[prop] = advice_before
                    else:
                        values[prop] = _label(document, node['ref'])[prop.partition('.')[2]]
                masks.append({'ref': node['ref'], 'properties': properties})
                allowed_values = {prop: copy.deepcopy(scope_values(document, _view(document, node['ref']))[prop[len('scope_filters.'):-len('.value')]])
                    for prop in properties if prop.startswith('scope_filters.')}
                if 'guard.when.value' in properties:
                    allowed_values['guard.when.value'] = guard_values(document, node['ref'])
                if INSPECTION_PROPERTY in properties:
                    allowed_values[INSPECTION_PROPERTY] = inspection_values(document, node['ref'])
                descriptors.append({**node, 'values': values, **({'allowed_values': allowed_values} if allowed_values else {}),
                                    **({'captions': order_captions} if order_captions is not None else {}),
                                    **({'template_parameters': advice_parameters} if advice_parameters is not None else {})})
            if not masks or (requested_refs is not None and {row['ref'] for row in masks} != set(requested_refs)):
                raise BuilderWorkflowError('requested write scope includes unsupported or unknown semantic refs')
            refs = [row['ref'] for row in masks]
            dependency_ids = dependency_refs(nodes, refs)
            record = {'schema': ADMISSION_SCHEMA, 'admission_id': admission_id, 'project_ref': project_ref,
                'change_id': gate['change']['change_id'], 'source_revision': revision,
                'expected_generation': gate['generation'], 'base_hash': digest(document), 'runtime_hash': digest(runtime),
                'locale_hashes': {locale: digest(value) for locale, value in locales.items()},
                'source_request': origin, 'requested_write_refs': requested_refs,
                'requested_write_properties': requested_properties, 'operation_kinds': kinds,
                'max_ops': max_ops, 'write_masks': masks, 'status': 'admitted', 'compiler_digest': compiler_digest(),
                'context': {'schema': 'adaos.builder.semantic_op_context.v1', 'title': document['title'],
                    'operation_kinds': kinds, 'max_ops': max_ops, 'targets': descriptors,
                    'dependency_refs': dependency_ids,
                    'dependencies': [{key: node[key] for key in ('ref', 'kind', 'label_en', 'label_ru', 'dependencies')}
                                     for node in nodes if node['ref'] in dependency_ids and node['ref'] not in refs],
                    'read_scope': 'descriptors_for_existing_labels_table_field_order_and_permanent_scope',
                    'preservation': 'Core validates the complete source, runtime, locales and protected semantics.'}}
            if gate.get('base_publication_ref') is not None:
                record['base_publication_ref'] = gate['base_publication_ref']
            if require_human_decision:
                record['require_human_decision'] = True
            if _refines is not None:
                record['refines'] = copy.deepcopy(dict(_refines))
            if order_digest is not None:
                record['verbatim_order_digest'] = order_digest
            if advice_digest is not None:
                record['verbatim_advice_digest'] = advice_digest
            if _model_order_scope is not None:
                record['model_order_scope'] = copy.deepcopy(dict(_model_order_scope))
            if _model_advice_scope is not None:
                record['model_advice_scope'] = copy.deepcopy(dict(_model_advice_scope))
            record['admission_digest'] = digest(record)
            from adaos.services.ui_component_contracts import component_family_snapshot, project_component_contract
            surface_edit = (any(mask['ref'].startswith('surface:') for mask in masks)
                            or order_intake is not None or advice_intake is not None)
            if surface_edit:
                record['context']['read_scope'] = 'descriptors_for_admitted_fixture_surface_and_existing_properties'
            if order_intake is not None:
                record['context']['read_scope'] = 'one_existing_presentation_role_order_and_visible_captions'
            if advice_intake is not None:
                record['context']['read_scope'] = 'one_existing_supplemental_locale_and_unchanged_typed_parameters'
            from .semantic_surfaces import document_workspace_contract
            record['component_snapshot'] = component_family_snapshot(document_workspace_contract(document)['version']) if surface_edit else project_component_contract()
            from .authoring_discovery import component_authoring_discovery
            record['authoring_discovery'] = component_authoring_discovery(document, masks, record['component_snapshot'],
                editable=gate['capabilities']['can_edit_prototype'])
            record['admission_digest'] = digest({key: value for key, value in record.items() if key != 'admission_digest'})
            atomic_write_json(path, record)
            return self._packet(record)

    @staticmethod
    def _packet(record):
        packet = {key: record[key] for key in ('schema', 'admission_id', 'admission_digest', 'project_ref',
            'change_id', 'source_revision', 'expected_generation', 'base_hash', 'operation_kinds', 'max_ops',
            'write_masks', 'status', 'context', 'compiler_digest')}
        if record.get('base_publication_ref') is not None:
            packet['base_publication_ref'] = record['base_publication_ref']
        if record.get('require_human_decision'):
            packet['require_human_decision'] = True
        # Old immutable admissions retain their original broad facts. Deriving
        # a smaller closure on resume would be a hidden context rebase.
        packet['authoring_discovery'] = record.get('authoring_discovery') or {
            'schema': 'adaos.builder.authoring_discovery.v1', 'status': 'retained_legacy_scope',
            'required_closure': [unit['id'] for unit in record.get('component_snapshot', {}).get('retrieval_units', [])],
            'callable_tools': [], 'binding_availability': {'production': 'not_assessed'}}
        return copy.deepcopy(packet)

    def prepare(self, *, project_ref: str, admission_id: str, proposal: Mapping[str, Any]) -> dict[str, Any]:
        Draft202012Validator(proposal_contract()).validate(proposal)
        root, path = self._location(project_ref, admission_id)
        with _LOCK, mutation_lock(path.parent / '.mutation.lock'):
            retained = _read(path)
            self._verify_admission_digest(retained)
            if retained.get('require_human_decision'):
                raise BuilderWorkflowError('this admission can only produce a human decision, not a directly executable proposal')
            gate = self.graph.workflow.prototype_edit_context('scenario', project_ref.partition(':')[2])
            if retained['change_id'] != gate['change']['change_id'] or not gate['capabilities']['can_edit_prototype']:
                raise BuilderWorkflowError('semantic proposal requires its active editable Change')
            if 'option_set' in retained:
                raise BuilderWorkflowError('semantic admission already owns a frozen option set')
            if 'proposal' in retained:
                if retained['proposal'] != proposal:
                    raise BuilderWorkflowError('conflicting proposal under the same semantic admission')
                return {'status': 'planned', 'request': copy.deepcopy(retained['prepared_request']), 'replayed': True}
            root, gate, document, runtime, locales = self._base(project_ref)
            self._require_admitted_base(retained, gate, document, runtime, locales)
            if proposal['status'] != 'proposed':
                if proposal['ops']:
                    raise BuilderWorkflowError('clarification or unsupported proposal cannot carry operations')
                return {'status': proposal['status'], 'message': proposal['message'], 'model_calls': 0}
            if not proposal['ops']:
                return {'status': 'noop', 'message': proposal['message'] or 'The proposal changes no admitted property.'}
            request, working = self._plan_proposal(project_ref, admission_id, proposal, retained, document)
            if digest(working) == retained['base_hash']:
                return {'status': 'noop', 'message': 'The proposal changes no admitted semantic property.'}
            atomic_write_json(path, {**retained, 'proposal': dict(proposal), 'prepared_request': request, 'prepared_digest': digest(request)})
            return {'status': 'planned', 'request': request, 'replayed': False}

    def _plan_proposal(self, project_ref, admission_id, proposal, retained, document):
        if len(proposal['ops']) > retained['max_ops']:
            raise BuilderWorkflowError('proposal exceeds admitted operation capacity')
        masks = {row['ref']: set(row['properties']) for row in retained['write_masks']}
        ops = []
        working = copy.deepcopy(document)
        for seq, proposed in enumerate(proposal['ops'], 1):
            kind, ref = proposed['kind'], proposed['ref']
            prop = operation_property(proposed)
            if kind not in retained['operation_kinds'] or prop not in masks.get(ref, set()):
                raise BuilderWorkflowError('proposal is outside the Core-admitted property write set')
            op = {'seq': seq, 'kind': kind, 'ref': ref}
            if kind == 'label.set':
                op.update(locale=proposed['locale'], expected=_label(working, ref)[proposed['locale']], text=proposed['text'])
            elif kind == 'view.scope.value.set':
                op.update(field_ref=proposed['field_ref'], expected=copy.deepcopy(scope_filter(working, ref, proposed['field_ref'])['value']), value=copy.deepcopy(proposed['value']))
            elif kind == 'command.guard.value.set':
                op.update(expected=copy.deepcopy(guard_condition(working, ref)['value']), value=copy.deepcopy(proposed['value']))
            elif kind == INSPECTION_SELECTION:
                op.update(expected=inspection_surface(working, ref)['fixture']['initial_selection_ref'], value=proposed['value'])
            elif kind == MOMENT_MEMBER_ORDER:
                from .activity_order_revision import current_order
                op.update(role=proposed['role'], expected=current_order(working, ref, proposed['role']),
                          member_refs=copy.deepcopy(proposed['member_refs']))
            elif kind == MOMENT_ADVICE_COPY:
                from .activity_advice_revision import advice_value, _moment
                op.update(locale=proposed['locale'], expected=advice_value(_moment(working, ref), proposed['locale']),
                          text=proposed['text'])
            else:
                op.update(expected=copy.deepcopy(_view(working, ref)['field_refs']), field_refs=copy.deepcopy(proposed['field_refs']))
            working = reduce_graph(working, [dict(op, seq=1)], write_refs=[ref])['semantic_document']
            ops.append(op)
        request = {'schema': 'adaos.builder.semantic_graph_change.v1', 'project_ref': project_ref,
            'change_id': retained['change_id'], 'transaction_id': admission_id, 'source_revision': retained['source_revision'],
            'base_hash': retained['base_hash'], 'expected_generation': retained['expected_generation'],
            'write_refs': sorted({op['ref'] for op in ops}), 'ops': ops, 'source_request': retained['source_request'],
            'admission': {'id': admission_id, 'digest': retained['admission_digest']}}
        if retained.get('base_publication_ref') is not None:
            request['base_publication_ref'] = retained['base_publication_ref']
        return request, working

    def prepare_options(self, *, project_ref: str, admission_id: str, proposals: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        return self._frozen_options(project_ref, admission_id, proposals)

    def prepare_model_review(self, *, project_ref: str, admission_id: str,
                             proposal: Mapping[str, Any]) -> dict[str, Any]:
        """The model can offer one exact applicable effect, not execute it or supply a second option by fiat."""
        Draft202012Validator(proposal_contract()).validate(proposal)
        _root, path = self._location(project_ref, admission_id)
        retained = _read(path)
        self._verify_admission_digest(retained)
        if not retained.get('require_human_decision'):
            raise BuilderWorkflowError('model review was not selected at admission')
        if proposal['status'] != 'proposed':
            if proposal['ops']:
                raise BuilderWorkflowError('clarification or unsupported proposal cannot carry operations')
            return {'status': proposal['status'], 'message': proposal['message']}
        if proposal['ops']:
            option_set = self._frozen_options(project_ref, admission_id, [proposal], model_review=True)
            if option_set is not None:
                return {'status': 'review_ready', 'option_set': option_set}
        return {'status': 'noop', 'message': proposal['message'] or 'The proposal changes no admitted semantic property.'}

    def read_model_decision(self, *, project_ref: str, admission_id: str) -> dict[str, Any]:
        """Present only an exact frozen decision observed by the retained model job, never caller-supplied ops."""
        _root, path = self._location(project_ref, admission_id)
        retained = _read(path)
        self._verify_admission_digest(retained)
        model = _read(path.with_suffix('.model.json'))
        result = model.get('result') or {}
        frozen = retained.get('option_set') or {}
        descriptor = frozen.get('descriptor') or {}
        if (not retained.get('require_human_decision') or model.get('admission_id') != admission_id
                or not model.get('job_id') or model.get('status') != 'completed'
                or result.get('root_job_id') != model['job_id']
                or digest(model.get('request')) != model.get('request_digest')
                or digest(result) != model.get('result_digest')
                or result.get('status') not in ('review_ready', 'options_ready')
                or result.get('option_set') != descriptor or not descriptor):
            raise BuilderWorkflowError('no exact completed model decision for this semantic admission')
        for row in descriptor['options']:
            self._option_request(frozen, row['option_id'])
        return copy.deepcopy(descriptor)

    def prepare_verbatim_review(self, *, project_ref: str, instruction: str, source_message_id: str,
                               expected_revision: str | None) -> dict[str, Any]:
        """Freeze one exact deterministic edit from an authenticated author's text.

        Unlike comparison mode, this accepts no caller-supplied proposal or ops.
        It does not answer general-language changes or advance the source.
        """
        self._location(project_ref)
        source = self.graph.prepare_request(project_ref=project_ref, instruction=instruction,
            source_message_id=source_message_id, expected_revision=expected_revision)
        if source['status'] != 'planned':
            return source
        exact = source['request']
        if not exact.get('base_publication_ref') or source.get('replayed'):
            raise BuilderWorkflowError('verbatim review requires the current immutable Prototype')
        ops = exact['ops']
        from .activity_order_revision import is_order_revision
        layout = ops[0] if is_order_revision(ops) else None
        advice = ops[0] if len(ops) == 1 and ops[0]['kind'] == MOMENT_ADVICE_COPY else None
        properties: dict[str, list[str]] = {}
        for op in ops:
            properties.setdefault(op['ref'], []).append(operation_property(op))
        packet = self.begin(project_ref=project_ref, instruction=instruction, source_message_id=source_message_id,
            write_refs=exact['write_refs'], write_properties=properties,
            operation_kinds=[op['kind'] for op in ops], max_ops=len(ops),
            expected_publication_ref=exact['base_publication_ref'], expected_revision=exact['source_revision'],
            require_human_decision=layout is not None or advice is not None, _verbatim_order=layout, _verbatim_advice=advice)
        proposal = {'schema': PROPOSAL_SCHEMA, 'status': 'proposed', 'message': '',
                    'ops': [{key: value for key, value in op.items() if key not in ('seq', 'expected')} for op in ops]}
        review = self._frozen_options(project_ref, packet['admission_id'], [proposal], verbatim=exact)
        return {'status': 'review_ready', 'option_set': review}

    def refinement_target(self, *, project_ref: str, admission_id: str, option_set_id: str) -> dict[str, Any] | None:
        """Check eligibility from the exact frozen property, not the proposal's text."""
        _, path = self._location(project_ref, admission_id)
        return self._refinement_target(_read(path), option_set_id)

    def _refinement_target(self, retained, option_set_id):
        self._verify_admission_digest(retained)
        frozen = retained.get('option_set') or {}
        descriptor = frozen.get('descriptor') or {}
        if (descriptor.get('option_set_id') != option_set_id or not retained.get('base_publication_ref')
                or not descriptor.get('options') or retained.get('option_selection')):
            return None
        targets = []
        for row in descriptor['options']:
            request = self._option_request(frozen, row['option_id'])
            if (request.get('base_publication_ref') != retained['base_publication_ref']
                    or request['source_revision'] != retained['source_revision']
                    or request['base_hash'] != retained['base_hash']
                    or len(request['ops']) != 1):
                return None
            op = request['ops'][0]
            target = {'ref': op['ref'], 'property': operation_property(op), 'before': op['expected']}
            if op['kind'] == 'label.set':
                target.update(kind='copy', locale=op['locale'])
            elif op['kind'] == MOMENT_ADVICE_COPY:
                target.update(kind='copy', locale=op['locale'], operation_kind=MOMENT_ADVICE_COPY)
            elif op['kind'] == MOMENT_MEMBER_ORDER:
                target.update(kind='order', role=op['role'])
            else:
                return None
            targets.append(target)
        first = targets[0]
        if any(target != first for target in targets[1:]):
            return None
        return {**first,
                'source_message_id': retained['source_request']['source_message_id']}

    def prepare_refinement(self, *, kind: str, project_ref: str, admission_id: str, option_set_id: str,
                           response_id: str, origin_message_id: str, source_message_id: str,
                           instruction: str, expected_revision: str) -> dict[str, Any]:
        """Reserve one reply to a verified Refine gesture; prepare a new exact review, never a write."""
        from .activity_order_revision import parse_order_refinement, plan_order_refinement
        from .attended_copy_refinement import parse_copy_refinement

        if kind == 'copy':
            parsed, status = parse_copy_refinement(instruction), 'exact_text'
        elif kind == 'order':
            parsed, status = parse_order_refinement(instruction), 'exact_pair'
        else:
            raise BuilderWorkflowError('unsupported refinement family')
        if (not parsed or parsed['status'] != status or not response_id or len(response_id) > 240
                or not source_message_id or len(source_message_id) > 240 or source_message_id == origin_message_id):
            raise BuilderWorkflowError('refinement requires one exact, independently admitted author reply')
        _, path = self._location(project_ref, admission_id)
        reply_key = _REFINEMENT_REPLIES[kind]
        with _LOCK, mutation_lock(path.parent / '.mutation.lock'):
            retained = _read(path)
            target = self._refinement_target(retained, option_set_id)
            if (target is None or target['kind'] != kind or target['source_message_id'] != origin_message_id
                    or expected_revision != retained['source_revision']
                    or time.time() >= retained['option_set']['descriptor']['expires_epoch']):
                return {'status': 'refinement_unavailable'}
            _, gate, document, runtime, locales = self._base(project_ref)
            self._require_admitted_base(retained, gate, document, runtime, locales)
            ref = target['ref']
            if kind == 'copy':
                if parsed['text'] == target['before']:
                    return {'status': 'no_change'}
                operation = {'seq': 1, 'kind': target.get('operation_kind', 'label.set'), 'ref': ref, 'locale': target['locale'],
                             'expected': target['before'], 'text': parsed['text']}
                if operation['kind'] == MOMENT_ADVICE_COPY:
                    from .activity_advice_revision import _moment, update_advice
                    try:
                        update_advice(copy.deepcopy(_moment(document, ref)), operation)
                    except BuilderWorkflowError:
                        return {'status': 'refinement_parameters'}
            else:
                published = gate['publication_edit_basis']
                order = plan_order_refinement(document, published.brief, target, parsed)
                if order['status'] != 'planned':
                    return order
                operation = order['operation']
            proof = {'admission_id': admission_id, 'option_set_id': option_set_id, 'response_id': response_id,
                     'source_message_id': origin_message_id, 'change_id': retained['change_id'],
                     'expected_generation': retained['expected_generation']}
            reservation = {'response_id': response_id, 'source_message_id': source_message_id,
                           'instruction_digest': digest(instruction.strip())}
            existing = retained.get(reply_key)
            if existing is not None and existing != reservation:
                return {'status': 'refinement_already_replied'}
            if existing is None:
                atomic_write_json(path, {**retained, reply_key: reservation})
        exact = {'base_publication_ref': retained['base_publication_ref'], 'source_revision': expected_revision,
                 'base_hash': retained['base_hash'], 'change_id': proof['change_id'],
                 'expected_generation': proof['expected_generation'],
                 'source_request': {'instruction': instruction.strip(), 'source_message_id': source_message_id},
                 'write_refs': [ref], 'ops': [operation]}
        packet = self.begin(project_ref=project_ref, instruction=instruction, source_message_id=source_message_id,
            write_refs=[ref], write_properties={ref: [target['property']]}, operation_kinds=[operation['kind']],
            expected_publication_ref=retained['base_publication_ref'], expected_revision=expected_revision,
            require_human_decision=True, _refines=proof, _verbatim_order=operation if kind == 'order' else None,
            _verbatim_advice=operation if operation['kind'] == MOMENT_ADVICE_COPY else None)
        proposal = {'schema': PROPOSAL_SCHEMA, 'status': 'proposed', 'message': '',
                    'ops': [{key: value for key, value in exact['ops'][0].items() if key not in ('seq', 'expected')}]}
        review = self._frozen_options(project_ref, packet['admission_id'], [proposal], verbatim=exact)
        return {'status': 'review_ready', 'option_set': review}

    def _frozen_options(self, project_ref, admission_id, proposals, *, verbatim=None, model_review=False):
        from .semantic_prototype import compile_semantic_prototype

        review_mode = 'verbatim_edit' if verbatim is not None else 'model_proposal' if model_review else None
        minimum = 1 if review_mode is not None else 2
        if (review_mode is not None and len(proposals) != 1) or not minimum <= len(proposals) <= 4:
            raise BuilderWorkflowError('present two to four semantic alternatives for acceptance')
        for proposal in proposals:
            Draft202012Validator(proposal_contract()).validate(proposal)
        root, path = self._location(project_ref, admission_id)
        with _LOCK, mutation_lock(path.parent / '.mutation.lock'):
            retained = _read(path)
            self._verify_admission_digest(retained)
            if retained.get('verbatim_order_digest') is not None:
                from .activity_order_revision import is_order_revision
                if (verbatim is None or not is_order_revision(verbatim['ops'])
                        or digest(verbatim['ops'][0]) != retained['verbatim_order_digest']):
                    raise BuilderWorkflowError('arrangement review is bound to the exact verbatim operation')
            advice_digest = retained.get('verbatim_advice_digest')
            if advice_digest is not None and (verbatim is None or len(verbatim['ops']) != 1
                    or verbatim['ops'][0]['kind'] != MOMENT_ADVICE_COPY or digest(verbatim['ops'][0]) != advice_digest):
                raise BuilderWorkflowError('tip review is bound to the exact verbatim operation')
            model_order = retained.get('model_order_scope')
            if model_order is not None and (not model_review or verbatim is not None or len(proposals) != 1):
                raise BuilderWorkflowError('model order may prepare only a single exact human review')
            model_advice = retained.get('model_advice_scope')
            if model_advice is not None and (not model_review or verbatim is not None or len(proposals) != 1):
                raise BuilderWorkflowError('model tip copy may prepare only a single exact human review')
            if model_review and not retained.get('require_human_decision'):
                raise BuilderWorkflowError('model review was not selected at admission')
            existing = retained.get('option_set')
            proposal_digest = digest(proposals)
            if existing:
                if (existing['proposal_digest'] != proposal_digest
                        or existing['descriptor'].get('review_mode') != review_mode
                        or existing.get('verbatim_digest') != (digest(verbatim) if verbatim is not None else None)):
                    raise BuilderWorkflowError('conflicting proposals under the same semantic option set')
                if digest(existing['descriptor']) != existing['descriptor_digest']:
                    raise BuilderWorkflowError('semantic option set integrity mismatch')
                return copy.deepcopy(existing['descriptor'])
            if 'prepared_request' in retained:
                raise BuilderWorkflowError('semantic admission already owns one prepared request')
            root, gate, document, runtime, locales = self._base(project_ref)
            self._require_admitted_base(retained, gate, document, runtime, locales)
            compilation_ref = f"project:{gate['object_id']}"
            published = gate.get('publication_edit_basis')
            if published is None:
                baseline = verify_baseline(document, runtime, project_ref=compilation_ref, runtime_root=root)
                self.graph.verify_locale_assets(root, baseline)
            options = []
            requests = {}
            for proposal in proposals:
                if proposal['status'] != 'proposed' or not proposal['ops']:
                    raise BuilderWorkflowError('a semantic alternative requires an applicable proposal')
                request, candidate = self._plan_proposal(project_ref, admission_id, proposal, retained, document)
                if verbatim is not None and any(request[key] != verbatim[key] for key in (
                    'base_publication_ref', 'base_hash', 'source_revision', 'change_id', 'source_request',
                    'expected_generation', 'ops', 'write_refs',
                )):
                    raise BuilderWorkflowError('verbatim review must match the admitted deterministic edit')
                review_brief = None
                if retained.get('verbatim_order_digest') is not None or model_order is not None:
                    from .activity_order_revision import derive_order_revision
                    if candidate == document:
                        continue
                    layout = derive_order_revision(document, published.brief, request['ops'][0])
                    candidate, review_brief = layout.document, layout.brief
                if advice_digest is not None or model_advice is not None:
                    from .activity_advice_revision import derive_advice_revision
                    if candidate == document:
                        continue
                    layout = derive_advice_revision(document, published.brief, request['ops'][0])
                    candidate, review_brief = layout.document, layout.brief
                candidate_digest = digest(candidate)
                if candidate_digest == retained['base_hash']:
                    continue
                option_id = 'option-' + candidate_digest.removeprefix('sha256:')[:32]
                if option_id in requests:
                    continue
                if published is not None:
                    compiled = published.preview_compile(candidate, derived_brief=review_brief)
                else:
                    from adaos.services.ui_component_contracts import component_contract_for_webui
                    with component_contract_for_webui(runtime):
                        compiled = compile_semantic_prototype(
                            candidate, project_ref=compilation_ref, primary_locale=baseline['primary_locale'],
                        )
                if compiled['semantic_digest'] != candidate_digest:
                    raise BuilderWorkflowError('option compilation changed semantics outside the admitted write set')
                requests[option_id] = request
                options.append({
                    'option_id': option_id,
                    'ordinal': len(options) + 1,
                    'description': proposal['message'],
                    'write_refs': request['write_refs'],
                    'semantic_digest': candidate_digest,
                    'projected_webui_digest': digest(compiled['webui']),
                    'operation_digest': digest(request),
                })
            if model_review and not options:
                return None
            if len(options) < minimum:
                raise BuilderWorkflowError('review requires distinct applicable effects')
            descriptor = {
                'schema': OPTION_SET_SCHEMA,
                'option_set_id': 'options-' + digest([admission_id, options]).removeprefix('sha256:')[:32],
                'admission_id': admission_id,
                'project_ref': project_ref,
                'source_revision': retained['source_revision'],
                'base_hash': retained['base_hash'],
                'compiler_digest': retained['compiler_digest'],
                'requirement_delta_digest': digest([retained['source_request'], retained['write_masks']]),
                'evidence_refs': ['message:' + retained['source_request']['source_message_id']],
                'expires_epoch': int(time.time()) + 3600,
                'options': options,
            }
            if review_mode is not None:
                descriptor['review_mode'] = review_mode
            if 'refines' in retained:
                descriptor['evidence_refs'].append('interaction-response:' + retained['refines']['response_id'])
            Draft202012Validator(option_set_contract()).validate(descriptor)
            atomic_write_json(path, {**retained, 'option_set': {
                'descriptor': descriptor, 'descriptor_digest': digest(descriptor),
                'proposal_digest': proposal_digest, 'requests': requests,
                **({'verbatim_digest': digest(verbatim)} if verbatim is not None else {}),
            }})
            return copy.deepcopy(descriptor)

    def apply_option_selection(
        self, *, project_ref: str, admission_id: str, option_set_id: str, option_id: str,
        response_id: str, operation_digest: str,
    ) -> dict[str, Any]:
        _root, path = self._location(project_ref, admission_id)
        with _LOCK, mutation_lock(path.parent / '.mutation.lock'):
            retained = _read(path)
            self._verify_admission_digest(retained)
            frozen = retained.get('option_set')
            descriptor = (frozen or {}).get('descriptor') or {}
            if descriptor.get('option_set_id') != option_set_id:
                raise BuilderWorkflowError('selection does not identify this frozen option set')
            request = self._option_request(frozen, option_id)
            if digest(request) != operation_digest:
                raise BuilderWorkflowError('author response does not bind the retained operation')
            if any(retained.get(key) for key in _REFINEMENT_REPLIES.values()):
                raise BuilderWorkflowError('this semantic option set was closed for refinement')
            selection = {'option_id': option_id, 'response_id': response_id}
            existing = retained.get('option_selection')
            is_order = retained.get('verbatim_order_digest') is not None or retained.get('model_order_scope') is not None
            review_key = ('verified_order_decision' if is_order else 'verified_advice_decision'
                          if retained.get('verbatim_advice_digest') is not None or retained.get('model_advice_scope') is not None else None)
            if review_key is not None:
                # Keep the canonical decision address with the selection.
                # Reconciliation can prove the settled effect even after the
                # original dispatch or its UI is no longer available.
                if existing is None:
                    if retained.get('model_order_scope') is not None or retained.get('model_advice_scope') is not None:
                        self.read_model_decision(project_ref=project_ref, admission_id=admission_id)
                    from .semantic_options import activity_decision_evidence
                    selection[review_key] = activity_decision_evidence(
                        project_ref=project_ref, admission_id=admission_id, option_set_id=option_set_id,
                        option_id=option_id, response_id=response_id, operation_digest=operation_digest)
                else:
                    selection[review_key] = existing.get(review_key)
            if existing is not None and existing != selection:
                raise BuilderWorkflowError('the semantic option set already has a decision')
            if existing is None:
                if time.time() >= descriptor['expires_epoch']:
                    raise BuilderWorkflowError('semantic option set has expired')
                _root, gate, document, runtime, locales = self._base(project_ref)
                self._require_admitted_base(retained, gate, document, runtime, locales)
                atomic_write_json(path, {**retained, 'option_selection': selection})
            # A previously selected response may have committed just before
            # its caller lost the receipt and another workflow phase began.
            # Only this exact durable selection can re-observe that effect.
            result = self._observe_selected_publication(request) if existing is not None else None
            if result is None:
                result = self.graph.apply(request)
            selected = next(row for row in descriptor['options'] if row['option_id'] == option_id)
            if result['semantic_digest'] != selected['semantic_digest']:
                raise BuilderWorkflowError('applied effect does not match the retained option')
            return {**result, 'option_set_id': option_set_id, 'option_id': option_id, 'response_id': response_id}

    def _observe_selected_publication(self, request: Mapping[str, Any]) -> dict[str, Any] | None:
        """Recover the receipt for an exact prior choice, without reopening its edit gate."""
        from .publication_semantic_edits import observe_committed_replay, write_receipt_address

        if 'base_publication_ref' not in request:
            return None  # The legacy editable-source journal has no immutable lineage proof.
        self.verify_request(request, require_current_compiler=False)
        workflow = self.graph.workflow
        project = request['project_ref']
        operation_root = _operation_root(workflow, project)
        path = operation_root / (digest([request['change_id'], request['transaction_id']])[7:] + '.json')
        with mutation_lock(operation_root / '.mutation.lock'):
            journal = observe_committed_replay(workflow, project.partition(':')[2], path, request)
            if journal is None:
                return None
            write_receipt_address(operation_root, journal)
            return {**journal['result'], 'replayed': True}

    def read_option_review(self, *, project_ref: str, admission_id: str, option_set_id: str) -> dict[str, Any]:
        """Explain an already frozen option set without reading mutable application source."""
        from .option_review import project_frozen_review

        _root, path = self._location(project_ref, admission_id)
        retained = _read(path)
        self._verify_admission_digest(retained)
        frozen = retained.get('option_set') or {}
        descriptor = frozen.get('descriptor') or {}
        if (descriptor.get('option_set_id') != option_set_id or descriptor.get('project_ref') != project_ref
                or descriptor.get('admission_id') != admission_id
                or descriptor.get('base_hash') != retained.get('base_hash')):
            raise BuilderWorkflowError('review does not identify this frozen semantic option set')
        requests = {row['option_id']: self._option_request(frozen, row['option_id']) for row in descriptor['options']}
        order_source = None
        if retained.get('verbatim_order_digest') is not None or retained.get('model_order_scope') is not None:
            from .publication_edit_basis import canonical_document
            from .prototype_publications import PrototypePublications

            prior = PrototypePublications(self.graph.workflow.state_dir).load(retained['base_publication_ref'])
            order_source = canonical_document(prior)
            if (prior['seed']['project_ref'] != project_ref or prior['seed']['revision'] != retained['source_revision']
                    or digest(order_source) != retained['base_hash']):
                raise BuilderWorkflowError('order review cannot read captions from a different source')
        return project_frozen_review(descriptor, requests, order_source=order_source)

    @staticmethod
    def _option_request(frozen, option_id):
        descriptor = frozen['descriptor']
        if digest(descriptor) != frozen['descriptor_digest']:
            raise BuilderWorkflowError('semantic option set integrity mismatch')
        selected = next((row for row in descriptor['options'] if row['option_id'] == option_id), None)
        request = frozen['requests'].get(option_id)
        if selected is None or request is None or digest(request) != selected['operation_digest']:
            raise BuilderWorkflowError('selection does not match a retained semantic option')
        return request

    @staticmethod
    def _verify_admission_digest(retained: Mapping[str, Any]) -> None:
        mutable = ('admission_digest', 'prepared_request', 'proposal', 'prepared_digest', 'option_set',
                   'option_selection', *_REFINEMENT_REPLIES.values())
        if digest({key: value for key, value in retained.items() if key not in mutable}) != retained['admission_digest']:
            raise BuilderWorkflowError('semantic admission integrity mismatch')

    def _require_admitted_base(self, retained, gate, document, runtime, locales) -> None:
        if (gate['change']['change_id'] != retained['change_id'] or gate['generation'] != retained['expected_generation']
                or self.graph.workflow.current_prototype_revision('scenario', gate['object_id']) != retained['source_revision']
                or gate.get('base_publication_ref') != retained.get('base_publication_ref')
                or digest(document) != retained['base_hash'] or digest(runtime) != retained['runtime_hash']
                or {locale: digest(value) for locale, value in locales.items()} != retained['locale_hashes']
                or compiler_digest() != retained['compiler_digest']):
            raise BuilderWorkflowError('stale immutable semantic admission; explicit new scope is required')

    def prepare_document(self, *, project_ref: str, admission_id: str, candidate: Mapping[str, Any],
                         for_review: bool = False) -> dict[str, Any]:
        """Controlled full-document reference with the same authority and commit gate."""
        prepare = self.prepare_model_review if for_review else self.prepare
        if set(candidate) != {'status', 'message', 'semantic_document'}:
            raise BuilderWorkflowError('invalid full-document proposal envelope')
        if candidate['status'] not in ('proposed', 'clarification', 'unsupported'):
            raise BuilderWorkflowError('invalid full-document proposal status')
        if candidate['status'] != 'proposed':
            if candidate['semantic_document'] is not None:
                raise BuilderWorkflowError('nonproposal must not carry a candidate document')
            return prepare(project_ref=project_ref, admission_id=admission_id, proposal={
                'schema': PROPOSAL_SCHEMA, 'status': candidate['status'], 'message': candidate['message'], 'ops': []})
        _root, path = self._location(project_ref, admission_id)
        record = _read(path)
        _root, _gate, before, _runtime, _locales = self._base(project_ref)
        after = candidate['semantic_document']
        if not isinstance(after, Mapping):
            raise BuilderWorkflowError('full-document proposal requires a semantic object')
        expected = copy.deepcopy(before)
        ops = []
        for mask in record['write_masks']:
            ref = mask['ref']
            for prop in mask['properties']:
                if prop == 'guard.when.value':
                    original, updated = guard_condition(before, ref)['value'], guard_condition(after, ref)['value']
                    if digest(original) != digest(updated):
                        guard_condition(expected, ref)['value'] = copy.deepcopy(updated)
                        ops.append({'kind': 'command.guard.value.set', 'ref': ref, 'value': copy.deepcopy(updated)})
                elif prop == 'field_refs':
                    original, updated = _view(before, ref)['field_refs'], _view(after, ref)['field_refs']
                    if original != updated:
                        _view(expected, ref)['field_refs'] = copy.deepcopy(updated)
                        ops.append({'kind': 'view.fields.reorder', 'ref': ref, 'field_refs': copy.deepcopy(updated)})
                elif prop == INSPECTION_PROPERTY:
                    original = inspection_surface(before, ref)['fixture']['initial_selection_ref']
                    updated = inspection_surface(after, ref)['fixture']['initial_selection_ref']
                    if original != updated:
                        target = inspection_surface(expected, ref)
                        target['fixture']['initial_selection_ref'] = updated
                        target['proof']['selected_ref'] = updated
                        ops.append({'kind': INSPECTION_SELECTION, 'ref': ref, 'value': updated})
                elif prop.startswith('scope_filters.'):
                    field_ref = prop[len('scope_filters.'):-len('.value')]
                    original, updated = scope_filter(before, ref, field_ref)['value'], scope_filter(after, ref, field_ref)['value']
                    if digest(original) != digest(updated):
                        scope_filter(expected, ref, field_ref)['value'] = copy.deepcopy(updated)
                        ops.append({'kind': 'view.scope.value.set', 'ref': ref, 'field_ref': field_ref, 'value': copy.deepcopy(updated)})
                else:
                    locale = prop.partition('.')[2]
                    original, updated = _label(before, ref)[locale], _label(after, ref)[locale]
                    if original != updated:
                        _label(expected, ref)[locale] = updated
                        ops.append({'kind': 'label.set', 'ref': ref, 'locale': locale, 'text': updated})
        if after != expected:
            raise BuilderWorkflowError('full-document candidate changed semantics outside its admitted property write set')
        return prepare(project_ref=project_ref, admission_id=admission_id, proposal={
            'schema': PROPOSAL_SCHEMA, 'status': 'proposed', 'message': candidate['message'], 'ops': ops})

    def verify_request(self, request: Mapping[str, Any], *, require_current_compiler: bool = True) -> None:
        """Verify exact admission; only an independently observed completed effect can skip the compiler check."""
        permit = request['admission']
        _root, path = self._location(request['project_ref'], permit['id'])
        retained = _read(path)
        self._verify_admission_digest(retained)
        selected = retained.get('option_selection')
        if selected:
            prepared = self._option_request(retained['option_set'], selected['option_id'])
        else:
            prepared = retained.get('prepared_request')
        if (permit['digest'] != retained.get('admission_digest') or prepared != request
                or (not selected and retained.get('prepared_digest') != digest(request))):
            raise BuilderWorkflowError('semantic request does not match its Core-issued admission')
        if require_current_compiler and compiler_digest() != retained['compiler_digest']:
            raise BuilderWorkflowError('compiler contracts changed since semantic admission; explicit new scope is required')

    def selected_activity_decision(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Returned only for the exact frozen presentation edit selected by its trusted review."""
        self.verify_request(request, require_current_compiler=False)
        _, path = self._location(request['project_ref'], request['admission']['id'])
        retained = _read(path)
        selection = retained.get('option_selection') or {}
        descriptor = (retained.get('option_set') or {}).get('descriptor') or {}
        op = request['ops'][0]
        is_order = op['kind'] == MOMENT_MEMBER_ORDER
        if not is_order and op['kind'] != MOMENT_ADVICE_COPY:
            raise BuilderWorkflowError('not a reviewed activity presentation edit')
        proof = selection.get('verified_order_decision' if is_order else 'verified_advice_decision') or {}
        verbatim = (descriptor.get('review_mode') == 'verbatim_edit'
                    and retained.get('verbatim_order_digest' if is_order else 'verbatim_advice_digest') == digest(op))
        proposed = (descriptor.get('review_mode') == 'model_proposal' and (
            retained.get('model_order_scope') == {'ref': op['ref'], 'role': op.get('role')} if is_order else
            retained.get('model_advice_scope') == {'ref': op['ref'], 'locale': op.get('locale')}))
        if (not retained.get('require_human_decision') or not (verbatim or proposed)
                or proof.get('interaction_id') != 'interaction.' + str(descriptor.get('option_set_id'))
                or proof.get('response_id') != selection.get('response_id')
                or proof.get('operation_digest') != digest(request) or not proof.get('presentation_id')):
            raise BuilderWorkflowError('activity presentation edit is not bound to a verified canonical review')
        return {**proof, 'option_set_id': descriptor['option_set_id'], 'option_id': selection['option_id'],
                'admission_id': retained['admission_id']}
