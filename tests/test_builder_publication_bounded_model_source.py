from __future__ import annotations

import copy
import json

import pytest

from adaos.services.builder.semantic_admission import PROPOSAL_SCHEMA, SemanticAdmissionService
from adaos.services.builder.semantic_graph import SemanticGraphService
from adaos.services.builder.semantic_proposer import SemanticProposer
from adaos.services.builder.workflow import BuilderWorkflowError
from test_builder_immutable_semantic_edits import edit_request, seed
from test_builder_prototype_publications import document, workflow_target  # noqa: F401


def test_native_full_document_opt_in_and_paid_resume_use_only_the_exact_admitted_source(workflow_target, document):
    workflow, root, store, before, _ready = seed(workflow_target, document)
    service = SemanticAdmissionService(SemanticGraphService(workflow))
    canonical = before['compiled']['semantic_document']
    amended = copy.deepcopy(canonical)
    view = next(row for row in amended['views'] if row['role'] == 'collection')
    ref = f"view:{view['id']}"
    view['title']['en'] = 'Native full-document title'
    packet = service.begin(project_ref=f'scenario:{root.name}', instruction='Change only the English title',
        source_message_id='message.native.full.document', write_refs=[ref], write_properties={ref: ['title.en']})
    # Negative fixture: even when a stale DEV mirror exists, it is not the
    # admitted source and must never enter the explicit full-document wire.
    shadow = root / 'semantic.webui.json'
    shadow.write_text('{"wrong_source":"must never be transmitted"}', encoding='utf-8')
    calls, observations = [], []

    def submit(**envelope):
        calls.append(envelope)
        payload = json.loads(next(row['content'] for row in envelope['messages'] if row['role'] == 'user'))
        assert payload['semantic_document'] == canonical and 'wrong_source' not in row_contents(envelope)
        return {'job_id': 'job.native.document'}

    def wait(job_id, **_):
        observations.append(job_id)
        if len(observations) == 1:
            raise TimeoutError('Only the observer stopped')
        return {'status': 'completed', 'job_id': job_id, 'output_text': json.dumps({
            'status': 'proposed', 'message': 'English title only', 'semantic_document': amended})}

    proposer = SemanticProposer(service, submit=submit, wait=wait)
    args = {'project_ref': packet['project_ref'], 'admission_id': packet['admission_id'], 'model': 'gpt-5',
            'output_mode': 'full_document'}
    with pytest.raises(TimeoutError):
        proposer.propose(**args)
    shadow.write_text('{"wrong_source":"second unrelated mirror"}', encoding='utf-8')
    prepared = proposer.propose(**args)
    assert prepared['status'] == 'planned' and len(calls) == 1 and observations == ['job.native.document'] * 2
    assert prepared['request']['base_publication_ref'] == before['publication_ref']
    assert workflow._committed_prototype_publication('scenario', root.name) == before
    applied = service.graph.apply(prepared['request'])
    assert store.load(applied['publication_ref'])['document'] == amended
    assert shadow.read_text('utf-8') == '{"wrong_source":"second unrelated mirror"}'


def row_contents(envelope):
    return '\n'.join(row.get('content', '') for row in envelope['messages'])


@pytest.mark.parametrize('mode', ['bounded_ops', 'full_document', 'option_set'])
def test_stale_native_admission_never_submits_another_provider_job(workflow_target, document, mode):
    workflow, root, _store, before, _ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    service = SemanticAdmissionService(graph)
    view, real_change = edit_request(graph, root, before)
    ref = f"view:{view['id']}"
    packet = service.begin(project_ref=real_change['project_ref'], instruction='Later change of name',
        source_message_id='message.native.stale-model', write_refs=[ref], write_properties={ref: ['title.en']})
    graph.apply(real_change)
    current = workflow.lifecycle_state('scenario', root.name)
    proposer = SemanticProposer(service, submit=lambda **_: pytest.fail('must not send a stale scoped proposal'),
                                wait=lambda *_, **__: pytest.fail('no provider receipt exists'))
    with pytest.raises(BuilderWorkflowError, match='stale immutable|base changed'):
        proposer.propose(project_ref=packet['project_ref'], admission_id=packet['admission_id'], model='gpt-5', output_mode=mode)
    assert workflow.lifecycle_state('scenario', root.name) == current


def reviewed_packet(workflow, root, previous):
    graph = SemanticGraphService(workflow)
    service = SemanticAdmissionService(graph)
    view, rename = edit_request(graph, root, previous)
    ref = f"view:{view['id']}"
    explicit = dict(project_ref=rename['project_ref'], instruction='Suggest a clearer existing title',
        source_message_id='message.native.model-review', write_refs=[ref], write_properties={ref: ['title.en']},
        expected_publication_ref=previous['publication_ref'], expected_revision=previous['seed']['revision'])
    packet = service.begin(**explicit, require_human_decision=True)
    assert packet['require_human_decision'] is True
    return service, packet, ref, view, rename, explicit


def provider_answer(*, ref, text, locale='en'):
    return {'schema': PROPOSAL_SCHEMA, 'status': 'proposed', 'message': 'Model prose is not proof of effect',
            'ops': [{'kind': 'label.set', 'ref': ref, 'locale': locale, 'text': text}]}


@pytest.mark.parametrize('mode', ['bounded_ops', 'full_document', 'option_set'])
def test_native_model_proposal_is_an_exact_decision_not_a_direct_plan(workflow_target, document, mode):
    from adaos.services import conversation_interactions as actions
    from adaos.services.builder.semantic_options import execute_response, present_model_decision

    workflow, root, store, previous, _ready = seed(workflow_target, document)
    service, packet, ref, view, _rename, explicit = reviewed_packet(workflow, root, previous)
    project, admission = packet['project_ref'], packet['admission_id']
    canonical = previous['compiled']['semantic_document']
    title = 'Equipment for upcoming sessions'
    answer = provider_answer(ref=ref, text=title)
    amended = copy.deepcopy(canonical)
    next(row for row in amended['views'] if row['id'] == view['id'])['title']['en'] = title
    if mode == 'full_document':
        payload = {'status': 'proposed', 'message': 'Different prose', 'semantic_document': amended}
    elif mode == 'option_set':
        payload = {'status': 'proposed', 'message': '', 'options': [answer, provider_answer(ref=ref, text='Equipment list')]}
    else:
        payload = answer
    with pytest.raises(BuilderWorkflowError, match='only produce a human decision'):
        service.prepare(project_ref=project, admission_id=admission, proposal=answer)
    with pytest.raises(BuilderWorkflowError, match='identity conflicts'):
        service.begin(**explicit, require_human_decision=False)
    seen = []

    def submit(**envelope):
        seen.append(envelope)
        assert envelope['tools'] == [] and envelope['tool_choice'] == 'none'
        return {'job_id': 'job.native.review'}

    def wait(job_id, **_):
        return {'job_id': job_id, 'status': 'completed', 'output_text': json.dumps(payload)}

    proposer = SemanticProposer(service, submit=submit, wait=wait)
    request = dict(project_ref=project, admission_id=admission, model='gpt-5', output_mode=mode)
    planned = proposer.propose(**request)
    assert proposer.propose(**request) == planned and len(seen) == 1
    assert 'request' not in planned and 'prepared_request' not in planned
    assert planned['status'] == ('options_ready' if mode == 'option_set' else 'review_ready')
    assert workflow._committed_prototype_publication('scenario', root.name) == previous
    presentation = present_model_decision(service, project_ref=project, admission_id=admission,
        conversation_id='native.model.review', principal_scope=['user:author'], locale='ru',
        webspace_id='desktop', thread_id='prompt-project:' + project)
    assert presentation['option_set'] == planned['option_set']
    descriptor, interaction = presentation['option_set'], presentation['interaction']
    assert len(descriptor['options']) == (2 if mode == 'option_set' else 1)
    if mode != 'option_set':
        assert descriptor['review_mode'] == 'model_proposal' and interaction['actions'][0]['label'] == 'Применить изменение'
    chosen = descriptor['options'][0]
    _root, path = service._location(project, admission)
    record = json.loads(path.read_text(encoding='utf-8'))
    assert 'prepared_request' not in record and 'option_selection' not in record
    unpublished = record['option_set']['requests'][chosen['option_id']]
    with pytest.raises(BuilderWorkflowError, match='Core-issued admission'):
        service.graph.apply(unpublished)
    facts = service.read_option_review(project_ref=project, admission_id=admission, option_set_id=descriptor['option_set_id'])
    assert facts['alternatives'][0]['facts'] == [{'before': view['title']['en'], 'after': title, 'kind': 'localized_text',
        'language': 'en', 'property': 'title.en', 'subject_ref': ref}]
    channel = actions.negotiate_presentation(interaction, actions.standard_capability_profile('web'))
    token = next(action['token'] for action in channel['actions'] if action['action_id'] == chosen['option_id'])
    with pytest.raises(actions.ConversationInteractionError, match='not authorized'):
        actions.submit_action_token(token, actor_id='user:other', idempotency_key='not-the-author')
    selection = actions.submit_action_token(token, actor_id='user:author', idempotency_key='correct-author')['response']
    result = execute_response(service, interaction['interaction_id'], selection['response_id'])
    assert result['status'] == 'succeeded' and result['outcome']['model_calls'] == 0
    assert result['outcome']['revision'] == f"{int(previous['seed']['revision']) + 1:03d}"
    assert store.load(result['outcome']['publication_ref'])['document'] == amended
    assert execute_response(service, interaction['interaction_id'], selection['response_id']) == result


@pytest.mark.parametrize('case', ['unadmitted_property', 'late_answer', 'same_value', 'unrelated_authoring_source'])
def test_native_model_review_refuses_unfounded_or_late_effects(workflow_target, document, case):
    workflow, root, _store, previous, _ready = seed(workflow_target, document)
    service, packet, ref, view, rename, _explicit = reviewed_packet(workflow, root, previous)
    project, admission = packet['project_ref'], packet['admission_id']
    invocations = []

    def submit(**_):
        invocations.append('mock.no_external_model')
        return {'job_id': 'job.native.unsupported'}

    def wait(job_id, **_):
        if case == 'late_answer':
            service.graph.apply(rename)
        value = view['title']['en'] if case == 'same_value' else 'A proposed title'
        props = 'ru' if case == 'unadmitted_property' else 'en'
        target = 'view:other-application' if case == 'unrelated_authoring_source' else ref
        return {'status': 'completed', 'job_id': job_id, 'output_text': json.dumps(provider_answer(ref=target, text=value, locale=props))}

    proposer = SemanticProposer(service, submit=submit, wait=wait)
    args = dict(project_ref=project, admission_id=admission, model='gpt-5')
    if case == 'same_value':
        assert proposer.propose(**args)['status'] == 'noop'
    else:
        with pytest.raises(BuilderWorkflowError, match='no valid semantic proposal'):
            proposer.propose(**args)
    _root, path = service._location(project, admission)
    assert 'option_set' not in json.loads(path.read_text(encoding='utf-8'))
    with pytest.raises(BuilderWorkflowError, match='no exact completed model decision'):
        service.read_model_decision(project_ref=project, admission_id=admission)
    assert invocations == ['mock.no_external_model']
    expected_revision = int(previous['seed']['revision']) + int(case == 'late_answer')
    assert workflow.current_prototype_revision('scenario', root.name) == f'{expected_revision:03d}'


def test_expired_native_model_review_never_records_a_selection_or_source_effect(workflow_target, document, monkeypatch):
    from types import SimpleNamespace

    from adaos.services.builder import semantic_admission as admission_module

    workflow, root, _store, previous, _ready = seed(workflow_target, document)
    service, packet, ref, _view, _rename, _explicit = reviewed_packet(workflow, root, previous)
    project, admission = packet['project_ref'], packet['admission_id']
    proposer = SemanticProposer(service, submit=lambda **_: {'job_id': 'job.native.review-expiry'},
        wait=lambda job_id, **_: {'job_id': job_id, 'status': 'completed',
                                 'output_text': json.dumps(provider_answer(ref=ref, text='Time-bounded change'))})
    prepared = proposer.propose(project_ref=project, admission_id=admission, model='gpt-5')
    assert prepared['status'] == 'review_ready'
    input_version = workflow.lifecycle_state('scenario', root.name)
    intake = workflow.prototype_edit_context('scenario', root.name, include_intake=True)['change']
    review = prepared['option_set']
    [effect] = review['options']
    _root, path = service._location(project, admission)
    frozen = path.read_bytes()
    monkeypatch.setattr(admission_module, 'time', SimpleNamespace(time=lambda: review['expires_epoch']))
    with pytest.raises(BuilderWorkflowError, match='expired'):
        service.apply_option_selection(project_ref=project, admission_id=admission, option_set_id=review['option_set_id'],
            option_id=effect['option_id'], response_id='response-expired-before-selection', operation_digest=effect['operation_digest'])
    assert path.read_bytes() == frozen
    observed = workflow.lifecycle_state('scenario', root.name)
    assert all(observed[key] == input_version[key] for key in ('generation', 'prototype', 'automation', 'delivery'))
    assert workflow.prototype_edit_context('scenario', root.name, include_intake=True)['change'] == intake
