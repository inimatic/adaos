import copy
import json

import pytest
from jsonschema import ValidationError

from adaos.services.builder.semantic_admission import SemanticAdmissionService, ADMISSION_SCHEMA, PROPOSAL_SCHEMA
from adaos.services.builder.semantic_graph import digest
from adaos.services.builder.workflow import BuilderWorkflowError
from test_builder_semantic_inspector import graph_project  # noqa: F401


def begin(graph_project, **kwargs):
    graph, _workflow, _root, _document = graph_project
    service = SemanticAdmissionService(graph)
    packet = service.begin(project_ref='scenario:semantic_labels', instruction='Place state before name',
        source_message_id='source.message', write_refs=['view:work-list'], **kwargs)
    return service, packet


def test_explicit_property_mask_cannot_be_widened_by_a_model(graph_project):
    service, packet = begin(graph_project, write_properties={'view:work-list': ['title.en']})
    assert packet['write_masks'] == [{'ref': 'view:work-list', 'properties': ['title.en']}]
    candidate = {'schema': PROPOSAL_SCHEMA, 'status': 'proposed', 'message': '',
                 'ops': [{'kind': 'label.set', 'ref': 'view:work-list', 'locale': 'ru', 'text': 'Other'}]}
    with pytest.raises(BuilderWorkflowError, match='property write set'):
        service.prepare(project_ref=packet['project_ref'], admission_id=packet['admission_id'], proposal=candidate)


def test_empty_model_proposal_is_a_meterable_noop_not_a_mutation(graph_project):
    service, packet = begin(graph_project)
    result = service.prepare(project_ref=packet['project_ref'], admission_id=packet['admission_id'], proposal={
        'schema': PROPOSAL_SCHEMA, 'status': 'proposed', 'message': 'Already matches', 'ops': []})
    assert result['status'] == 'noop'
    assert graph_project[1].current_prototype_revision('scenario', 'semantic_labels') == '001'


def proposal(graph_project):
    _graph, _workflow, _root, document = graph_project
    view = next(row for row in document['views'] if row['id'] == 'work-list')
    return {'schema': PROPOSAL_SCHEMA, 'status': 'proposed', 'message': '',
        'ops': [{'kind': 'view.fields.reorder', 'ref': 'view:work-list', 'field_refs': list(reversed(view['field_refs']))}]}


def test_admission_contains_descriptors_not_records_and_binds_exact_base(graph_project):
    service, packet = begin(graph_project)
    assert packet['schema'] == ADMISSION_SCHEMA and packet['max_ops'] == 1
    assert packet['base_hash'] == digest(graph_project[3])
    assert packet['source_revision'] == '001' and packet['compiler_digest'].startswith('sha256:')
    assert [row['ref'] for row in packet['write_masks']] == ['view:work-list']
    assert 'records' not in packet['context'] and 'semantic_document' not in packet['context']
    assert service.begin(project_ref='scenario:semantic_labels', instruction='Place state before name',
        source_message_id='source.message', write_refs=['view:work-list']) == packet


def test_model_never_assigns_generation_preconditions_or_authority(graph_project):
    service, packet = begin(graph_project)
    prepared = service.prepare(project_ref=packet['project_ref'], admission_id=packet['admission_id'], proposal=proposal(graph_project))
    request = prepared['request']
    assert request['expected_generation'] == packet['expected_generation']
    assert request['source_revision'] == packet['source_revision']
    assert request['ops'][0]['expected'] != request['ops'][0]['field_refs']
    assert request['write_refs'] == ['view:work-list'] and request['ops'][0]['seq'] == 1
    before = copy.deepcopy(graph_project[3])
    result = graph_project[0].apply(request)
    assert result['revision'] == '002'
    assert graph_project[0].apply(request)['replayed']
    after = json.loads((graph_project[2] / 'semantic.webui.json').read_text(encoding='utf-8'))
    expected = copy.deepcopy(before)
    next(row for row in expected['views'] if row['id'] == 'work-list')['field_refs'].reverse()
    assert after == expected


@pytest.mark.parametrize('mutation', ['unknown_ref', 'extra_authority', 'data_operation', 'extra_operation', 'new_field'])
def test_invalid_proposal_cannot_mutate_source(graph_project, mutation):
    service, packet = begin(graph_project)
    value = proposal(graph_project)
    if mutation == 'unknown_ref': value['ops'][0]['ref'] = 'view:people-list'
    if mutation == 'extra_authority': value['expected_generation'] = 999
    if mutation == 'data_operation': value['ops'][0]['kind'] = 'resource.records.replace'
    if mutation == 'extra_operation': value['ops'].append(copy.deepcopy(value['ops'][0]))
    if mutation == 'new_field': value['ops'][0]['field_refs'][0] = 'new-field'
    before = (graph_project[2] / 'semantic.webui.json').read_bytes()
    with pytest.raises((BuilderWorkflowError, ValidationError)):
        service.prepare(project_ref=packet['project_ref'], admission_id=packet['admission_id'], proposal=value)
    assert (graph_project[2] / 'semantic.webui.json').read_bytes() == before
    assert graph_project[1].current_prototype_revision('scenario', 'semantic_labels') == '001'


def test_wrong_operation_family_is_rejected_even_for_an_admitted_ref(graph_project):
    service, packet = begin(graph_project, operation_kinds=['label.set'])
    with pytest.raises(BuilderWorkflowError, match='property write set'):
        service.prepare(project_ref=packet['project_ref'], admission_id=packet['admission_id'], proposal=proposal(graph_project))


@pytest.mark.parametrize('drift', ['generation', 'source', 'locale', 'locale_missing'])
def test_stale_or_drifted_admission_never_rebases_implicitly(graph_project, drift):
    service, packet = begin(graph_project)
    _graph, workflow, root, document = graph_project
    if drift == 'generation':
        workflow.transition('scenario', root.name, 'prototype_revision_recorded', metadata={'revision': '001'})
    elif drift == 'source':
        document['views'][0]['title']['en'] = 'Changed outside the admitted base'
        (root / 'semantic.webui.json').write_text(json.dumps(document), encoding='utf-8')
    elif drift == 'locale':
        (root / 'assets/i18n/en.json').write_text('{}', encoding='utf-8')
    else:
        (root / 'assets/i18n/en.json').unlink()
    with pytest.raises(BuilderWorkflowError):
        service.prepare(project_ref=packet['project_ref'], admission_id=packet['admission_id'], proposal=proposal(graph_project))
    if drift == 'locale_missing': assert not (root / 'assets/i18n/en.json').exists()


def test_conflicting_source_message_and_proposal_fail_closed(graph_project):
    service, packet = begin(graph_project)
    with pytest.raises(BuilderWorkflowError, match='conflicts'):
        service.begin(project_ref=packet['project_ref'], instruction='A different request', source_message_id='source.message', write_refs=['view:work-list'])
    value = proposal(graph_project)
    service.prepare(project_ref=packet['project_ref'], admission_id=packet['admission_id'], proposal=value)
    value['message'] = 'A different proposal'
    with pytest.raises(BuilderWorkflowError, match='conflicting proposal'):
        service.prepare(project_ref=packet['project_ref'], admission_id=packet['admission_id'], proposal=value)


def test_prepared_request_cannot_escape_admission_by_changing_payload(graph_project):
    service, packet = begin(graph_project)
    prepared = service.prepare(project_ref=packet['project_ref'], admission_id=packet['admission_id'], proposal=proposal(graph_project))
    request = prepared['request']
    request['ops'][0]['field_refs'].reverse()
    with pytest.raises(BuilderWorkflowError, match='Core-issued admission'):
        graph_project[0].apply(request)


def test_frozen_options_supply_exact_review_fact_values_without_a_new_source_read(graph_project, monkeypatch):
    service, packet = begin(graph_project, write_properties={'view:work-list': ['title.en']}, max_ops=2)
    project, admission = packet['project_ref'], packet['admission_id']
    title = next(row for row in graph_project[3]['views'] if row['id'] == 'work-list')['title']['en']
    rename = lambda text: {'kind': 'label.set', 'ref': 'view:work-list', 'locale': 'en', 'text': text}
    proposals = [{
        'schema': PROPOSAL_SCHEMA, 'status': 'proposed', 'message': 'Model prose must not be used as evidence',
        'ops': [rename('A transient title'), rename('The reviewed title')],
    }, {
        'schema': PROPOSAL_SCHEMA, 'status': 'proposed', 'message': 'Another description',
        'ops': [rename('A separate proposal')],
    }]
    option_set = service.prepare_options(project_ref=project, admission_id=admission, proposals=proposals)
    with monkeypatch.context() as guarded:
        guarded.setattr(SemanticAdmissionService, '_base', lambda *args: pytest.fail('must not inspect mutable source'))
        review = service.read_option_review(project_ref=project, admission_id=admission, option_set_id=option_set['option_set_id'])
    assert review['source'] == {'semantic_digest': packet['base_hash'], 'revision': packet['source_revision']}
    first = option_set['options'][0]
    assert review['alternatives'][0] == {'choice_id': first['option_id'], 'candidate_digest': first['semantic_digest'],
        'effect_digest': first['operation_digest'], 'facts': [{
            'kind': 'localized_text', 'subject_ref': 'view:work-list', 'property': 'title.en',
            'before': title, 'after': 'The reviewed title', 'language': 'en',
        }]}
    assert graph_project[1].current_prototype_revision('scenario', 'semantic_labels') == '001'
    assert 'Transient' not in json.dumps(review) and 'Model prose' not in json.dumps(review)

    _root, path = service._location(project, admission)
    stored = json.loads(path.read_text(encoding='utf-8'))
    stored['option_set']['requests'][first['option_id']]['ops'][-1]['text'] = 'Tampered effect'
    path.write_text(json.dumps(stored), encoding='utf-8')
    with pytest.raises(BuilderWorkflowError, match='retained semantic option'):
        service.read_option_review(project_ref=project, admission_id=admission, option_set_id=option_set['option_set_id'])


def test_review_facts_join_the_exact_admitted_ui_choice_without_changing_transport_or_authority(graph_project, monkeypatch):
    from adaos.services.conversation_interactions import negotiate_presentation, standard_capability_profile
    from adaos.services.builder.semantic_options import present_options
    from adaos.services.pending_action_projection import PendingActionProjectionError, project_pending_action_from_store

    service, packet = begin(graph_project, write_properties={'view:work-list': ['title.ru']})
    monkeypatch.setattr(SemanticAdmissionService, 'from_context', classmethod(lambda cls: service))
    proposals = [{
        'schema': PROPOSAL_SCHEMA, 'status': 'proposed', 'message': 'Uninformative summary',
        'ops': [{'kind': 'label.set', 'ref': 'view:work-list', 'locale': 'ru', 'text': title}],
    } for title in ('Первое значение', 'Второе значение')]
    prepared = present_options(service, project_ref=packet['project_ref'], admission_id=packet['admission_id'],
        proposals=proposals, conversation_id='review.effect.scope', principal_scope=['user:author', 'transport:telegram:author'])
    interaction = prepared['interaction']
    negotiate_presentation(interaction, standard_capability_profile('web'))
    identity = interaction['interaction_id']

    # Read transport first: it must neither receive the evidence nor prime a
    # cache entry that would hide the facts from the granted local interface.
    transport = project_pending_action_from_store(identity, principal={'kind': 'transport', 'id': 'telegram:author'})
    user = project_pending_action_from_store(identity, principal={'kind': 'user', 'id': 'author'})
    assert 'review_evidence' not in transport
    assert transport['choices'] == user['choices'] and transport['plan_digest'] == user['plan_digest']
    review = user['review_evidence']
    assert [row['choice_id'] for row in review['alternatives']] == [row['option_id'] for row in prepared['option_set']['options']]
    assert [row['facts'][0]['after'] for row in review['alternatives']] == ['Первое значение', 'Второе значение']
    assert 'action_token' not in json.dumps(review) and 'Uninformative' not in json.dumps(review)
    assert 'review_evidence' not in project_pending_action_from_store(identity, principal={'kind': 'transport', 'id': 'telegram:author'})
    with pytest.raises(PendingActionProjectionError, match='not authorized'):
        project_pending_action_from_store(identity, principal={'kind': 'user', 'id': 'someone-else'})


@pytest.mark.parametrize("route", ["web", "telegram_button", "telegram_label", "telegram_ordinal", "restart"])
def test_frozen_options_apply_the_same_candidate_through_canonical_channel_actions(graph_project, route, monkeypatch):
    import time

    from adaos.services import conversation_interactions
    from adaos.services import conversation_store
    from adaos.services.builder.semantic_options import execute_response, present_options

    graph, workflow, root, _document = graph_project
    service, packet = begin(graph_project, write_properties={'view:work-list': ['title.en']})
    project_ref, admission_id = packet['project_ref'], packet['admission_id']
    proposals = [{
        'schema': PROPOSAL_SCHEMA, 'status': 'proposed', 'message': title,
        'ops': [{'kind': 'label.set', 'ref': 'view:work-list', 'locale': 'en', 'text': title}],
    } for title in ('Work to complete', 'Tasks for review')]
    bound = present_options(
        service, project_ref=project_ref, admission_id=admission_id, proposals=proposals,
        conversation_id='conv.semantic.options', principal_scope=['user:author', 'transport:telegram:author'],
    )
    interaction = bound['interaction']
    options = bound['option_set']
    assert workflow.current_prototype_revision('scenario', root.name) == '001'
    assert [row['ordinal'] for row in options['options']] == [1, 2]
    chosen = options['options'][1]
    _root, path = service._location(project_ref, admission_id)
    unpublished = json.loads(path.read_text(encoding='utf-8'))['option_set']['requests'][chosen['option_id']]
    with pytest.raises(BuilderWorkflowError, match='Core-issued admission'):
        graph.apply(unpublished)
    telegram = route.startswith("telegram")
    channel, actor = ("telegram", "transport:telegram:author") if telegram else ("web", "user:author")
    presentation = conversation_interactions.negotiate_presentation(
        interaction, conversation_interactions.standard_capability_profile(channel),
    )
    action = next(row for row in presentation['actions'] if row['action_id'] == chosen['option_id'])
    with pytest.raises(conversation_interactions.ConversationInteractionError, match='not authorized'):
        conversation_interactions.submit_action_token(action['token'], actor_id='user:other', idempotency_key='denied')
    if telegram:
        with pytest.raises(conversation_interactions.ConversationInteractionError, match='verified conversation transport'):
            conversation_interactions.submit_action_token(
                action['token'], actor_id=actor, idempotency_key='unverified', transport_verified=False,
            )
    if route in {'telegram_label', 'telegram_ordinal'}:
        answered = conversation_interactions.submit_exact_action_label(
            interaction['conversation_id'], action['label'] if route == 'telegram_label' else '2',
            actor_id=actor, idempotency_key='accept-option', transport_verified=True,
        )
        assert answered['status'] == 'resolved'
    else:
        answered = conversation_interactions.submit_action_token(action['token'], actor_id=actor, idempotency_key='accept-option')
    response_id = answered['response']['response_id']
    if route == 'restart':
        with monkeypatch.context() as interrupted:
            def lost_dispatch_receipt(*args, **kwargs):
                raise OSError("process exited after commit")

            interrupted.setattr(conversation_store, 'complete_interaction_dispatch', lost_dispatch_receipt)
            with pytest.raises(OSError, match='after commit'):
                execute_response(service, interaction['interaction_id'], response_id)
        assert workflow.current_prototype_revision('scenario', root.name) == '002'
        resumed_at = time.time() + 31
        monkeypatch.setattr(time, 'time', lambda: resumed_at)
    response = execute_response(service, interaction['interaction_id'], response_id)
    assert response['status'] == 'succeeded'
    assert response['outcome']['option_id'] == chosen['option_id']
    assert response['outcome']['semantic_digest'] == chosen['semantic_digest']
    assert response['outcome']['model_calls'] == 0
    assert response['outcome']['artifact_digest'] == digest(json.loads((root / 'webui.json').read_text(encoding='utf-8')))
    assert execute_response(service, interaction['interaction_id'], response_id) == response
    assert workflow.current_prototype_revision('scenario', root.name) == '002'


@pytest.mark.parametrize('status', ['clarification', 'unsupported'])
def test_nonproposal_outcome_is_nonmutating(graph_project, status):
    service, packet = begin(graph_project)
    result = service.prepare(project_ref=packet['project_ref'], admission_id=packet['admission_id'],
        proposal={'schema': PROPOSAL_SCHEMA, 'status': status, 'message': 'Specify the target', 'ops': []})
    assert result['status'] == status
    assert graph_project[1].current_prototype_revision('scenario', 'semantic_labels') == '001'


def test_missing_locale_is_a_gate_for_both_deterministic_and_model_admission(graph_project):
    graph, _workflow, root, document = graph_project
    (root / 'assets/i18n/en.json').unlink()
    title = document['views'][0]['title']['en']
    with pytest.raises(BuilderWorkflowError, match='required locale'):
        graph.prepare_request(project_ref='scenario:semantic_labels', instruction=f'Rename view "{title}" to "Other" in English', source_message_id='real-message')
    with pytest.raises(BuilderWorkflowError, match='required locale'):
        begin(graph_project)
    assert not (root / 'assets/i18n/en.json').exists()


def test_full_document_reference_has_the_same_exact_write_scope(graph_project):
    service, packet = begin(graph_project)
    document = copy.deepcopy(graph_project[3])
    next(row for row in document['views'] if row['id'] == 'work-list')['field_refs'].reverse()
    planned = service.prepare_document(project_ref=packet['project_ref'], admission_id=packet['admission_id'],
        candidate={'status': 'proposed', 'message': '', 'semantic_document': document})
    assert planned['request']['write_refs'] == ['view:work-list']
    assert graph_project[0].apply(planned['request'])['revision'] == '002'


def test_full_document_cannot_hide_a_record_change(graph_project):
    service, packet = begin(graph_project)
    document = copy.deepcopy(graph_project[3])
    next(row for row in document['views'] if row['id'] == 'work-list')['field_refs'].reverse()
    document['resources'][0]['records'].clear()
    with pytest.raises(BuilderWorkflowError, match='outside its admitted'):
        service.prepare_document(project_ref=packet['project_ref'], admission_id=packet['admission_id'],
            candidate={'status': 'proposed', 'message': '', 'semantic_document': document})
    assert graph_project[1].current_prototype_revision('scenario', 'semantic_labels') == '001'
