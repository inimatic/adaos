"""Durable, opt-in LLM proposals over an immutable Core semantic admission."""
from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from typing import Any

from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from .semantic_admission import SemanticAdmissionService, PROPOSAL_SCHEMA, proposal_contract, compiler_digest
from .semantic_graph import INSPECTION_PROPERTY, INSPECTION_SELECTION, MOMENT_ADVICE_COPY, MOMENT_MEMBER_ORDER, _read, digest
from .run_observability import execution_metrics_from_llm
from .workflow import BuilderWorkflowError

RULES = """You propose a bounded edit to an existing AdaOS declarative prototype.
Use only the Core-admitted stable refs, operation kinds and writable properties.
Localized labels are independent en/ru slots: change only the requested locale.
field_refs is the order of existing table columns, not a resource schema change.
view.scope.value.set changes one explicitly admitted existing permanent filter value;
it cannot remove the scope, change its field, or widen to undeclared fixture values.
Read-only dependency descriptors explain current labels; they grant no write authority.
command.guard.value.set edits only the value of an admitted existing simple equals
predicate within its declared typed domain. Preserve its field, operator, required
inputs, fixed effects, confirmation and every other command obligation.
An admitted fixture inspection selection changes only its exact local default
among the declared eligible ids (or null); it does not change owner observations
or acceptance. Core derives the matching proof. Never invent a fixture or owner.
Do not change ids, records, relationships or other unadmitted properties.
If the request is ambiguous, return clarification and no operations. If it requires
an unadmitted operation, return unsupported and no operations. Do not guess a target.
Return only the structured result. Core derives all preconditions and validates
the complete merged prototype; your output cannot grant or widen its own scope."""


def provider_contract(admission: Mapping[str, Any]) -> dict[str, Any]:
    contract = proposal_contract()
    contract['properties']['schema'] = {'type': 'string', 'enum': [PROPOSAL_SCHEMA]}
    contract['properties']['message'].pop('maxLength', None)
    contract['properties']['ops']['maxItems'] = admission['max_ops']
    variants = contract['properties']['ops']['items']['anyOf']
    admitted = []
    for variant in variants:
        props = variant['properties']
        kind = props['kind'].pop('const')
        if kind not in admission['operation_kinds']:
            continue
        props['kind'].update(type='string', enum=[kind])
        if kind == MOMENT_MEMBER_ORDER:
            for mask in admission['write_masks']:
                for prop in mask['properties']:
                    if prop not in {'focal_refs', 'supporting_refs'}:
                        continue
                    selected = copy.deepcopy(variant)
                    fields = selected['properties']
                    fields['ref'] = {'type': 'string', 'enum': [mask['ref']]}
                    fields['role'] = {'type': 'string', 'enum': [prop.removesuffix('_refs')]}
                    target = next(item for item in admission['context']['targets'] if item['ref'] == mask['ref'])
                    members = target['values'][prop]
                    fields['member_refs'] = {'type': 'array', 'minItems': len(members), 'maxItems': len(members),
                                             'items': {'type': 'string', 'enum': members}}
                    admitted.append(selected)
            continue
        if kind == MOMENT_ADVICE_COPY:
            for mask in admission['write_masks']:
                for prop in mask['properties']:
                    if prop not in {'advice.en', 'advice.ru'}:
                        continue
                    selected = copy.deepcopy(variant)
                    fields = selected['properties']
                    fields['ref'] = {'type': 'string', 'enum': [mask['ref']]}
                    fields['locale'] = {'type': 'string', 'enum': [prop.partition('.')[2]]}
                    fields['text'] = {'type': 'string'}
                    admitted.append(selected)
            continue
        if kind == INSPECTION_SELECTION:
            for mask in admission['write_masks']:
                if INSPECTION_PROPERTY not in mask['properties']:
                    continue
                selected = copy.deepcopy(variant)
                fields = selected['properties']
                fields['ref'] = {'type': 'string', 'enum': [mask['ref']]}
                target = next(item for item in admission['context']['targets'] if item['ref'] == mask['ref'])
                values = target['allowed_values'][INSPECTION_PROPERTY]
                choices = [value for value in values if value is not None]
                fields['value'] = {'anyOf': [
                    *([{'type': 'string', 'enum': choices}] if choices else []),
                    {'type': 'null'},
                ]}
                admitted.append(selected)
            continue
        if kind == 'view.scope.value.set':
            for mask in admission['write_masks']:
                for prop in mask['properties']:
                    if not prop.startswith('scope_filters.'):
                        continue
                    selected = copy.deepcopy(variant)
                    fields = selected['properties']
                    fields['ref'] = {'type': 'string', 'enum': [mask['ref']]}
                    fields['field_ref'] = {'type': 'string', 'enum': [prop[len('scope_filters.'):-len('.value')]]}
                    target = next(item for item in admission['context']['targets'] if item['ref'] == mask['ref'])
                    current = target['values'][prop]
                    fields['value'] = {'type': 'boolean' if isinstance(current, bool) else 'number' if isinstance(current, (float, int)) else 'string'}
                    options = target.get('allowed_values', {}).get(prop)
                    if options:
                        options = [value for value in options if value not in (None, '') and
                            (type(value) is type(current) or isinstance(current, (int, float)) and not isinstance(current, bool)
                             and isinstance(value, (int, float)) and not isinstance(value, bool))]
                        fields['value']['enum'] = list(dict.fromkeys(options))
                    admitted.append(selected)
            continue
        if kind == 'command.guard.value.set':
            for mask in admission['write_masks']:
                if 'guard.when.value' not in mask['properties']:
                    continue
                selected = copy.deepcopy(variant)
                selected['properties']['ref'] = {'type': 'string', 'enum': [mask['ref']]}
                target = next(item for item in admission['context']['targets'] if item['ref'] == mask['ref'])
                current = target['values']['guard.when.value']
                selected['properties']['value'] = {'type': 'boolean' if isinstance(current, bool) else 'number' if isinstance(current, (int, float)) else 'string',
                    'enum': target['allowed_values']['guard.when.value']}
                admitted.append(selected)
            continue
        refs = [mask['ref'] for mask in admission['write_masks'] if
                ('field_refs' in mask['properties'] if kind == 'view.fields.reorder'
                 else any(prop.startswith(('title.', 'label.')) for prop in mask['properties']))]
        props['ref'] = {'type': 'string', 'enum': refs}
        if kind == 'label.set':
            props['text'] = {'type': 'string'}
            props['locale']['enum'] = sorted({prop.partition('.')[2] for mask in admission['write_masks']
                for prop in mask['properties'] if prop.startswith(('title.', 'label.'))})
        elif kind == 'view.fields.reorder':
            props['field_refs'].pop('uniqueItems', None)
            props['field_refs']['items'] = {'type': 'string'}
        if refs:
            admitted.append(variant)
    contract['properties']['ops']['items']['anyOf'] = admitted
    return contract


def document_shape(value):
    """Strict shape of the frozen source; Core still checks every protected value."""
    if isinstance(value, Mapping):
        return {'type': 'object', 'properties': {key: document_shape(item) for key, item in value.items()},
                'required': list(value), 'additionalProperties': False}
    if isinstance(value, list):
        variants = []
        for item in value:
            shape = document_shape(item)
            if shape not in variants:
                variants.append(shape)
        return {'type': 'array', 'items': variants[0] if len(variants) == 1 else {'anyOf': variants} if variants else {'type': 'string'},
                'minItems': len(value), 'maxItems': len(value)}
    if value is None: return {'type': 'null'}
    if isinstance(value, bool): return {'type': 'boolean'}
    if isinstance(value, int): return {'type': 'integer'}
    if isinstance(value, float): return {'type': 'number'}
    return {'type': 'string'}


def _response_metrics(job: Mapping[str, Any], effort: str) -> dict[str, Any]:
    candidates = [job]
    for _ in range(4):
        added = [value for candidate in candidates for key in ('result', 'response', 'data', 'job', '_protocol')
                 if isinstance(value := candidate.get(key), Mapping) and all(value is not old for old in candidates)]
        if not added:
            break
        candidates.extend(added)
    # Root wrappers may hold timing while the nested response owns usage/cost.
    # Merge disjoint measurements; a thin wrapper must not hide billed tokens.
    selected = {}
    telemetry = {}
    for row in reversed(candidates):
        for key in ('model', 'usage', 'cost'):
            if row.get(key):
                selected[key] = row[key]
        for key, value in (row.get('telemetry') or {}).items():
            if isinstance(value, Mapping) and isinstance(telemetry.get(key), Mapping):
                telemetry[key] = {**telemetry[key], **value}
            elif value is not None:
                telemetry[key] = value
    usage = dict(telemetry.get('usage') or selected.get('usage') or {})
    for name, nested, key in [('cached_input_tokens', 'input_tokens_details', 'cached_tokens'),
                              ('reasoning_tokens', 'output_tokens_details', 'reasoning_tokens')]:
        value = (usage.get(nested) or {}).get(key)
        if name not in usage and value is not None:
            usage[name] = value
    selected['usage'] = usage
    if telemetry.get('usage'):
        telemetry['usage'] = usage
    selected['telemetry'] = telemetry
    metrics = execution_metrics_from_llm(selected, reasoning_effort=effort)
    metrics.setdefault('llm_calls', 1)
    metrics.setdefault('repair_attempts', 0)
    job_id = job.get('job_id') or (job.get('job') or {}).get('id')
    if job_id:
        metrics.setdefault('source_refs', [f'llm_job:{job_id}'])
    if job.get('funding_source') == 'personal_subscription':
        # Token usage is real; API list-price estimates are not subscription cost.
        metrics.pop('cost_usd', None)
        metrics.pop('cost_basis', None)
        metrics['source_refs'] = ['ai_attempt:' + str(job.get('job_id') or '')]
    elif 'cost_usd' not in metrics:
        from .model_costs import estimate_observed_model_cost
        estimate = estimate_observed_model_cost(metrics)
        if estimate:
            metrics.update(cost_usd=estimate['estimated_usd'], cost_basis='estimate')
    return metrics


class SemanticProposer:
    def __init__(self, admission: SemanticAdmissionService, *, submit=None, wait=None):
        from adaos.sdk.llm import llm_client
        self.admission = admission
        self.submit = submit or llm_client.submit_response_job
        self.wait = wait or llm_client.wait_response_job

    def _observe_run(self, record, retained, activity):
        attempt_prefix = 'ai_attempt:' if retained['request'].get('ai_resource_ref') else 'llm_job:'
        metrics = retained.get('execution_metrics') or {'source': 'builder.llm_result',
            'model': retained['request']['model'],
            'llm_calls': 1, 'repair_attempts': 0, 'source_refs': [attempt_prefix + retained['job_id']]}
        effort = (retained['request'].get('reasoning') or {}).get('effort')
        if effort:
            metrics.setdefault('reasoning_effort', effort)
        option_planning = 'options' in retained['request']['text']['format']['schema']['properties']
        run_id = record['admission_id'] + ('.options' if option_planning else '')
        return self.admission.graph.workflow.record_semantic_model_observation(
            record['project_ref'].removeprefix('scenario:'), change_id=record['change_id'],
            run_id=run_id, activity='prototype_semantic_model_' + activity,
            execution_metrics=metrics, source_message_id=record['source_request']['source_message_id'])

    def propose(self, *, project_ref: str, admission_id: str, model: str, reasoning_effort: str = 'high',
                max_tokens: int = 32768, timeout_s: float = 300, output_mode: str = 'bounded_ops',
                ai_resource_ref: str | None = None, subscription_output_policy: str | None = None,
                ai_expected_binding: str | None = None) -> dict[str, Any]:
        from .model_controls import reasoning_for_model
        if not model or isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or not 1024 <= max_tokens <= 65536:
            raise BuilderWorkflowError('Explicit model and bounded output capacity are required')
        if output_mode not in ('bounded_ops', 'full_document', 'option_set'):
            raise BuilderWorkflowError('unsupported semantic proposal output mode')
        reasoning = reasoning_for_model(model, reasoning_effort)
        _root, path = self.admission._location(project_ref, admission_id)
        record = _read(path)
        if record.get('verbatim_order_digest') is not None:
            raise BuilderWorkflowError('verbatim presentation order does not admit a model proposal')
        if record.get('verbatim_advice_digest') is not None:
            raise BuilderWorkflowError('verbatim advice copy does not admit a model proposal')
        model_order = record.get('model_order_scope') is not None
        model_advice = record.get('model_advice_scope') is not None
        if model_order and output_mode != 'bounded_ops':
            raise BuilderWorkflowError('one existing role admits only a bounded presentation order suggestion')
        if model_advice and output_mode != 'bounded_ops':
            raise BuilderWorkflowError('one existing tip locale admits only a bounded wording suggestion')
        model_path = path.with_suffix('.model.json')
        observed_request = _read(model_path) if model_path.is_file() else {}
        submit, wait = self.submit, self.wait
        if ai_resource_ref is not None:
            from .personal_prototype import PersonalPrototypeJobs
            from adaos.services.ai.service import RESOURCE_REF
            if ai_resource_ref != RESOURCE_REF or subscription_output_policy != 'provider_default':
                raise BuilderWorkflowError('Personal ChatGPT requires explicit resource selection and provider-default output consent; no token cap is promised')
            client = PersonalPrototypeJobs()
            submit, wait = client.submit, client.wait
        if 'component_snapshot' not in record and not observed_request.get('job_id'):
            raise BuilderWorkflowError('An unpinned legacy admission requires explicit new admission before inference')
        self.admission._verify_admission_digest(record)
        human_decision = record.get('require_human_decision', False)
        if compiler_digest() != record['compiler_digest'] and not observed_request.get('job_id'):
            raise BuilderWorkflowError('Proposal admission integrity/compiler dependency mismatch')
        gate = self.admission.graph.workflow.prototype_edit_context('scenario', project_ref.partition(':')[2])
        if record['change_id'] != gate['change']['change_id'] or not gate['capabilities']['can_edit_prototype']:
            raise BuilderWorkflowError('Proposal requires its active editable Change')
        packet = self.admission._packet(record)
        user_input = {'request': record['source_request']['instruction'], 'context': packet['context'],
            'authoring_discovery': packet['authoring_discovery'],
            'admitted_scope': {'write_masks': packet['write_masks'], 'max_ops': packet['max_ops'],
                               'operation_kinds': packet['operation_kinds']}}
        if model_advice:
            [target] = packet['context']['targets']
            # A translated template can be revised with its existing token
            # names; neither bound values nor app/dependency drafts are input.
            user_input['context'] = {key: target[key] for key in ('ref', 'values', 'template_parameters')}
            user_input.pop('authoring_discovery')
        contract = provider_contract(packet)
        instructions = RULES
        if model_order:
            instructions += (
                '\nThe only writable value is the display order inside one existing moment role. '
                'Use captions as read-only context; output a permutation of all listed members in the same role. '
                'Never move a member across roles, rename a panel, or change executor sequence, data, requirements '
                'or authority. If a change needs any of those, return unsupported with no operations. '
                'Return one useful proposal or none; separate human review is required.'
            )
        if model_advice:
            instructions += (
                '\nThe only writable value is one existing optional tip template in the admitted locale. '
                'Keep the same named tokens in braces as listed in template_parameters. Never fill them in, '
                'drop them, add another data source, change required guidance, or imply a new workflow effect. '
                'Return one useful wording or none; separate human review is required.'
            )
        if output_mode == 'full_document':
            frozen = observed_request.get('request')
            if frozen:
                # Resume from the already sealed input, never a later source
                # file. The full-document lane is an explicit opt-in.
                if digest(frozen) != observed_request['request_digest']:
                    raise BuilderWorkflowError('Retained full-document request integrity mismatch')
                try:
                    [content] = [message['content'] for message in frozen['messages'] if message['role'] == 'user']
                    source = json.loads(content)['semantic_document']
                except (KeyError, TypeError, ValueError) as exc:
                    raise BuilderWorkflowError('Retained request is not an exact full-document proposal') from exc
                if digest(source) != record['base_hash']:
                    raise BuilderWorkflowError('Retained full-document input differs from its admitted basis')
            else:
                _root, full_gate, source, full_runtime, full_locales = self.admission._base(project_ref)
                self.admission._require_admitted_base(record, full_gate, source, full_runtime, full_locales)
            user_input['semantic_document'] = source
            contract = {'type': 'object', 'additionalProperties': False, 'required': ['status', 'message', 'semantic_document'],
                'properties': {'status': {'type': 'string', 'enum': ['proposed', 'clarification', 'unsupported']},
                    'message': {'type': 'string'}, 'semantic_document': {'anyOf': [document_shape(source), {'type': 'null'}]}}}
            instructions += '\nFor this full-document mode, return the complete semantic_document with only admitted values changed. Preserve all other values and array order exactly. Nonproposals use null.'
        elif output_mode == 'option_set':
            contract = {
                'type': 'object', 'additionalProperties': False, 'required': ['status', 'message', 'options'],
                'properties': {
                    'status': {'type': 'string', 'enum': ['proposed', 'clarification', 'unsupported']},
                    'message': {'type': 'string'},
                    'options': {'type': 'array', 'maxItems': 4, 'items': contract},
                },
            }
            instructions += (
                '\nThe author asked to compare alternatives. Return two to four applicable, materially distinct '
                'proposals for the same admitted request. Describe the observable effect of each in its message. '
                'Use the choice owner and default rules in authoring_discovery. Leave equivalent defaults to Core. '
                'Return options=[] with clarification or unsupported if there are fewer than two valid choices. '
                'You may describe trade-offs. The author accepts an option after Core verifies it.'
            )
        messages = [{'role': 'system', 'content': instructions}, {'role': 'user', 'content': json.dumps(
            user_input, ensure_ascii=False, separators=(',', ':'))}]
        text = {'format': {'type': 'json_schema', 'name': 'builder_semantic_op_proposal', 'strict': True,
                           'schema': contract}}
        envelope = {'messages': messages, 'model': model, 'reasoning': reasoning, 'max_tokens': max_tokens,
                    'text': text, 'tools': [], 'tool_choice': 'none', 'profile_scope': 'development'}
        if ai_resource_ref is not None:
            from adaos.sdk import ai
            previous = observed_request.get('request') or {}
            retained_binding = previous.get('ai_expected_binding')
            if ai_expected_binding is not None and (not isinstance(ai_expected_binding, str)
                    or not ai_expected_binding.strip()
                    or (retained_binding and retained_binding != ai_expected_binding)):
                raise BuilderWorkflowError('Personal Prototype cannot change its selected connection binding')
            pinned_binding = retained_binding or ai_expected_binding or ai.status().get('binding_ref')
            if not pinned_binding:
                raise BuilderWorkflowError('Connect personal ChatGPT in Subscription before selecting it for Prototype')
            envelope.pop('max_tokens')
            envelope.update(ai_resource_ref=ai_resource_ref, ai_expected_binding=pinned_binding,
                            subscription_output_policy=subscription_output_policy)
        from adaos.services.contract_context_admission import prepare_component_input
        envelope, input_admission = prepare_component_input(envelope, snapshot=record.get('component_snapshot'),
            required_ids=packet['authoring_discovery']['required_closure'])
        if len(json.dumps(envelope, ensure_ascii=False).encode('utf-8')) > 256 * 1024:
            raise BuilderWorkflowError('The admitted proposal exceeds its bounded context capacity')
        request_digest = digest(envelope)
        with mutation_lock(model_path.parent / '.model.lock'):
            retained = _read(model_path) if model_path.is_file() else {}
            if retained:
                frozen = retained['request']
                frozen_properties = frozen['text']['format']['schema']['properties']
                frozen_mode = next((mode for field, mode in (
                    ('semantic_document', 'full_document'), ('options', 'option_set'),
                ) if field in frozen_properties), 'bounded_ops')
                if (digest(frozen) != retained['request_digest'] or frozen_mode != output_mode
                        or any(frozen.get(key) != envelope.get(key) for key in
                               ('model', 'reasoning', 'max_tokens', 'tools', 'tool_choice', 'profile_scope',
                                'ai_resource_ref', 'ai_expected_binding', 'subscription_output_policy'))):
                    raise BuilderWorkflowError('A retained proposal cannot change its model/profile/context on retry')
                # Software/prompt updates must not replace a previously sealed
                # Root request. Resume its exact envelope, not a new paid input.
                envelope = copy.deepcopy(frozen)
                request_digest = retained['request_digest']
            if 'result' in retained:
                if human_decision and digest(retained['result']) != retained.get('result_digest'):
                    raise BuilderWorkflowError('Retained model decision result integrity mismatch')
                return copy.deepcopy(retained['result'])
            # Recheck the immutable base before any paid submission, not after it.
            if not retained.get('job_id'):
                _root, gate, document, runtime, locales = self.admission._base(project_ref)
                try:
                    self.admission._require_admitted_base(record, gate, document, runtime, locales)
                except BuilderWorkflowError as exc:
                    raise BuilderWorkflowError('The proposal base changed before model submission') from exc
            if not retained:
                retained = {'schema': 'adaos.builder.semantic_model_request.v1', 'admission_id': admission_id,
                    'request_id': f'builder-semantic-proposal:{admission_id}', 'request_digest': request_digest,
                    'request': envelope, 'status': 'prepared'}
                retained['contract_input_admission'] = input_admission
                atomic_write_json(model_path, retained)
            if not retained.get('job_id'):
                from adaos.services.contract_context_admission import component_input_scope
                with component_input_scope(record['component_snapshot'], required_ids=input_admission['required_closure'], route='increment'):
                    submitted = submit(**envelope, request_id=retained['request_id'], stream=False,
                                            provider_max_attempts=1, timeout=30)
                job_id = submitted.get('job_id') or (submitted.get('job') or {}).get('id')
                if not job_id:
                    raise BuilderWorkflowError('Root returned no durable proposal job identity')
                retained.update(job_id=job_id, base_url=(submitted.get('_client') or {}).get('base_url'), status='submitted')
                atomic_write_json(model_path, retained)
            self._observe_run(record, retained, 'started')
            job = wait(retained['job_id'], base_url=retained.get('base_url'), timeout_s=timeout_s, poll_interval_s=0.5)
            metrics = _response_metrics(job, reasoning_effort)
            metrics.setdefault('model', model)
            retained.update(status='observed', job=job, execution_metrics=metrics)
            atomic_write_json(model_path, retained)
            output = job.get('output_text')
            if compiler_digest() != record['compiler_digest']:
                self._observe_run(record, retained, 'failed')
                result = {'status': 'stale_contract', 'model_calls': 1, 'execution_metrics': metrics,
                    'root_job_id': retained['job_id'],
                    'request_digest': request_digest, 'findings': [{'code': 'contract.compiler_snapshot_incompatible',
                    'detail': 'The paid job was observed on its pinned input; no proposal was applied or rebased.'}]}
                persisted = {**retained, 'status': 'stale_contract', 'result': result}
                if human_decision:
                    persisted['result_digest'] = digest(result)
                atomic_write_json(model_path, persisted)
                return result
            if not output or str(job.get('status') or '') not in ('succeeded', 'completed'):
                self._observe_run(record, retained, 'failed')
                raise BuilderWorkflowError('Proposal job is incomplete, refused or failed; no source was changed')
            try:
                proposal = json.loads(output)
                if output_mode == 'option_set':
                    prepared = self._prepare_options(project_ref, admission_id, proposal)
                elif output_mode == 'full_document':
                    prepared = self.admission.prepare_document(
                        project_ref=project_ref, admission_id=admission_id, candidate=proposal, for_review=human_decision)
                elif human_decision:
                    prepared = self.admission.prepare_model_review(
                        project_ref=project_ref, admission_id=admission_id, proposal=proposal)
                else:
                    prepared = self.admission.prepare(
                        project_ref=project_ref, admission_id=admission_id, proposal=proposal)
            except Exception as exc:
                self._observe_run(record, retained, 'failed')
                raise BuilderWorkflowError('The model returned no valid semantic proposal') from exc
            self._observe_run(record, retained, 'ready' if prepared['status'] in {'planned', 'options_ready', 'review_ready'} else prepared['status'])
            result = {**prepared, 'proposal': proposal, 'execution_metrics': metrics, 'root_job_id': retained['job_id'],
                'provider_job_id': retained['job_id'], 'ai_resource_ref': ai_resource_ref,
                'admission_id': admission_id, 'model_calls': metrics['llm_calls'], 'requested_model': model,
                'reasoning_effort': reasoning_effort, 'output_mode': output_mode,
                'input_bytes': len(json.dumps(envelope['messages'], ensure_ascii=False).encode('utf-8'))}
            persisted = {**retained, 'status': 'completed', 'result': result}
            if human_decision:
                persisted['result_digest'] = digest(result)
            atomic_write_json(model_path, persisted)
            return result

    def _prepare_options(self, project_ref, admission_id, proposal):
        if not isinstance(proposal, dict) or set(proposal) != {'status', 'message', 'options'}:
            raise BuilderWorkflowError('invalid semantic option proposal envelope')
        status, message, options = proposal['status'], proposal['message'], proposal['options']
        if not isinstance(message, str) or len(message) > 512 or not isinstance(options, list):
            raise BuilderWorkflowError('invalid semantic option proposal content')
        if status in ('clarification', 'unsupported') and not options:
            return {'status': status, 'message': message}
        if status != 'proposed':
            raise BuilderWorkflowError('nonproposal must not contain options')
        option_set = self.admission.prepare_options(project_ref=project_ref, admission_id=admission_id, proposals=options)
        return {'status': 'options_ready', 'option_set': option_set}
