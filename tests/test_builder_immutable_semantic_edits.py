from __future__ import annotations

import copy
import json

import pytest

from adaos.services.builder.prototype_publications import PrototypePublications
from adaos.services.builder.semantic_admission import PROPOSAL_SCHEMA, SemanticAdmissionService
from adaos.services.builder.semantic_graph import JOURNAL_SCHEMA, SemanticGraphService, digest, reduce_graph
from adaos.services.builder.semantic_ui import _operation_root
from adaos.services.builder.workflow import BuilderWorkflowError, BuilderWorkflowService
from adaos.services.resources.prototype import PrototypeResourceService
from test_builder_prototype_publications import (  # noqa: F401
    document, edit_stock, prepare_for_workflow, stock, workflow_target,
)


def seed(workflow_target, document):
    workflow, root, planned = workflow_target
    store, previous = prepare_for_workflow(workflow, document)
    ready = store.materialize(previous['publication_ref'])
    workflow.commit_prepared_prototype('scenario', root.name, previous['publication_ref'],
        expected_generation=planned['generation'])
    return workflow, root, store, previous, ready


def source_bytes(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob('*') if path.is_file()}


def edit_request(graph, root, previous):
    first = next(view for view in previous['compiled']['semantic_document']['views'] if view['role'] == 'collection')
    label = first['title']['en']
    request = graph.prepare_request(project_ref=f'scenario:{root.name}',
        instruction=f'Rename view "{label}" to "Live equipment" in English',
        source_message_id='message.native-label-edit', expected_revision=previous['seed']['revision'])['request']
    return first, request


def test_immutable_direct_bounded_edit_retains_actual_records_and_does_not_create_source_mirror(workflow_target, document):
    workflow, root, store, previous, ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    owner = f'scenario:{root.name}'
    assert not (root / 'semantic.webui.json').exists()
    unchanged_source = source_bytes(root)
    inspected = graph.inspect(project_ref=owner)
    assert inspected['status'] == 'verified' and inspected['publication_ref'] == previous['publication_ref']
    first, request = edit_request(graph, root, previous)
    assert request['base_publication_ref'] == previous['publication_ref']
    assert source_bytes(root) == unchanged_source
    runtime = PrototypeResourceService(state_dir=workflow.state_dir)
    edit_stock(runtime, ready, 'Record created before the human-approved display change')
    records = runtime.snapshot(stock(ready))['records']
    result = graph.apply(request)
    successor = store.load(result['publication_ref'])
    assert workflow.current_prototype_revision('scenario', root.name) == result['revision']
    assert store.load(previous['publication_ref']) == previous
    assert successor['seed']['previous_publication_ref'] == previous['publication_ref']
    assert successor['brief'] == previous['brief'] and successor['seed'].get('source_scope') == previous['seed'].get('source_scope')
    base = previous['compiled']['semantic_document']
    expected = copy.deepcopy(base)
    next(view for view in expected['views'] if view['id'] == first['id'])['title']['en'] = 'Live equipment'
    assert successor['document'] == expected
    assert reduce_graph(expected, result['inverse_ops'], write_refs=result['write_refs'])['semantic_document'] == base
    assert runtime.snapshot(stock(ready))['records'] == runtime.snapshot(stock(store.ready(result['publication_ref'])['materialization']))['records'] == records
    assert source_bytes(root) == unchanged_source
    observed = graph.inspect(project_ref=owner)
    assert observed['status'] == 'verified' and observed['write_count'] == 1
    assert observed['transaction']['base_publication_ref'] == previous['publication_ref']
    assert observed['transaction']['publication_ref'] == result['publication_ref']
    assert observed['transaction_source_revision'] == previous['seed']['revision']
    assert observed['transaction']['status'] == 'committed'
    assert graph.apply(request) == {**result, 'replayed': True}


def test_immutable_edit_refuses_legacy_mismatched_and_forged_requests_without_any_effect(workflow_target, document):
    workflow, root, store, previous, _ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    _first, request = edit_request(graph, root, previous)
    before = source_bytes(root)
    original_files = sorted(store.root.glob('*.json'))
    legacy = {key: value for key, value in request.items() if key != 'base_publication_ref'}
    for rejected, pattern in (
        (legacy, 'publication-bound request'),
        ({**request, 'base_publication_ref': 'prototype-publication:' + '0' * 24}, 'Stale immutable'),
        ({**request, 'expected_generation': request['expected_generation'] + 1}, 'Stale immutable'),
        ({**request, 'ops': [{**request['ops'][0], 'text': 'Unrequested change'}]}, 'verbatim|deterministic user request'),
    ):
        with pytest.raises(BuilderWorkflowError, match=pattern):
            graph.apply(rejected)
    assert source_bytes(root) == before
    assert sorted(store.root.glob('*.json')) == original_files
    assert workflow._committed_prototype_publication('scenario', root.name) == previous


def test_lost_immutable_commit_response_recovers_once_without_preparing_again(workflow_target, document, monkeypatch):
    workflow, root, store, previous, _ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    _first, request = edit_request(graph, root, previous)
    original_commit = BuilderWorkflowService.commit_prepared_prototype

    def lost_response(service, *args, **kwargs):
        original_commit(service, *args, **kwargs)
        raise OSError('Owner committed, caller did not receive the response')

    with monkeypatch.context() as interrupted:
        interrupted.setattr(BuilderWorkflowService, 'commit_prepared_prototype', lost_response)
        with pytest.raises(OSError, match='did not receive'):
            graph.apply(request)
    native = workflow._committed_prototype_publication('scenario', root.name)
    generation = workflow.lifecycle_state('scenario', root.name)['generation']
    journal_path = next(_operation_root(workflow, request['project_ref']).glob('*.json'))
    assert json.loads(journal_path.read_text('utf-8'))['status'] == 'prepared'
    observed = graph.inspect(project_ref=request['project_ref'])
    assert observed['transaction']['status'] == 'committed' and observed['publication_ref'] == native['publication_ref']
    assert json.loads(journal_path.read_text('utf-8'))['status'] == 'prepared', 'Inspection cannot recover or rewrite journals'
    monkeypatch.setattr(PrototypePublications, 'prepare', lambda *args, **kwargs: pytest.fail('must not reprepare'))
    resumed = graph.apply(request)
    assert resumed['replayed'] and resumed['publication_ref'] == native['publication_ref']
    assert workflow.lifecycle_state('scenario', root.name)['generation'] == generation
    assert json.loads(journal_path.read_text('utf-8'))['status'] == 'committed'
    assert store.load(native['publication_ref']) == native


def test_precommit_interruption_resumes_only_the_exact_preparation(workflow_target, document, monkeypatch):
    workflow, root, _store, previous, _ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    _view, request = edit_request(graph, root, previous)
    gate = workflow.lifecycle_state('scenario', root.name)
    original = BuilderWorkflowService.commit_prepared_prototype

    def interrupted(*args, **kwargs):
        raise OSError('Stopped between durable preparation and commit')

    with monkeypatch.context() as cut:
        cut.setattr(BuilderWorkflowService, 'commit_prepared_prototype', interrupted)
        with pytest.raises(OSError, match='between durable preparation and commit'):
            graph.apply(request)
    path = next(_operation_root(workflow, request['project_ref']).glob('*.json'))
    journal = json.loads(path.read_text('utf-8'))
    assert journal['status'] == 'prepared' and workflow.lifecycle_state('scenario', root.name) == gate
    assert graph.inspect(project_ref=request['project_ref'])['transaction'] is None
    assert workflow._committed_prototype_publication('scenario', root.name) == previous
    monkeypatch.setattr(PrototypePublications, 'prepare', lambda *args, **kwargs: pytest.fail('must retain the original branch'))

    def observe(*args, **kwargs):
        assert args[3] == journal['result']['publication_ref']
        return original(*args, **kwargs)

    monkeypatch.setattr(BuilderWorkflowService, 'commit_prepared_prototype', observe)
    result = graph.apply(request)
    assert result == journal['result']
    assert workflow.lifecycle_state('scenario', root.name)['generation'] == gate['generation'] + 1
    assert graph.apply(request) == {**result, 'replayed': True}


def test_completed_native_admission_survives_compiler_update_but_pending_plan_cannot_apply(workflow_target, document, monkeypatch):
    from adaos.services.builder import semantic_admission as admission_module

    workflow, root, _store, previous, _ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    service = SemanticAdmissionService(graph)
    view, _direct = edit_request(graph, root, previous)
    project, ref = f'scenario:{root.name}', f"view:{view['id']}"

    def plan(message, text):
        packet = service.begin(project_ref=project, instruction=text, source_message_id=message,
                               write_refs=[ref], write_properties={ref: ['title.en']})
        return service.prepare(project_ref=project, admission_id=packet['admission_id'], proposal={
            'schema': PROPOSAL_SCHEMA, 'status': 'proposed', 'message': '',
            'ops': [{'kind': 'label.set', 'ref': ref, 'locale': 'en', 'text': text}]})['request']

    request = plan('message.ambiguous.after.dispatch', 'Changed and already committed')
    commit = BuilderWorkflowService.commit_prepared_prototype

    def lost(*args, **kwargs):
        commit(*args, **kwargs)
        raise OSError('Old caller did not see its committed effect')

    with monkeypatch.context() as failure:
        failure.setattr(BuilderWorkflowService, 'commit_prepared_prototype', lost)
        with pytest.raises(OSError, match='did not see'):
            graph.apply(request)
    existing = workflow.lifecycle_state('scenario', root.name)
    pending = plan('message.pending.at.update', 'Not committed under the prior compiler')
    monkeypatch.setattr(admission_module, 'compiler_digest', lambda: 'sha256:' + '0' * 64)
    monkeypatch.setattr(PrototypePublications, 'prepare', lambda *args, **kwargs: pytest.fail('old compiled intent must not execute'))
    effect = graph.apply(request)
    assert effect['replayed'] is True and effect['publication_ref'] == existing['prototype']['publication_ref']
    assert effect['source_revision'] == previous['seed']['revision']
    with pytest.raises(BuilderWorkflowError, match='compiler contracts changed'):
        graph.apply(pending)
    assert workflow.lifecycle_state('scenario', root.name) == existing


def test_native_selection_must_match_exact_current_source_and_cannot_rebind_identity(workflow_target, document):
    workflow, root, store, previous, _ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    service = SemanticAdmissionService(graph)
    view, rename = edit_request(graph, root, previous)
    ref = f"view:{view['id']}"
    project = f'scenario:{root.name}'
    common = dict(project_ref=project, instruction='Prepare a better English title',
                  source_message_id='message.selected.edit', write_refs=[ref], write_properties={ref: ['title.en']})
    selected = dict(expected_publication_ref=previous['publication_ref'], expected_revision=previous['seed']['revision'])
    _root, private = service._location(project)
    for bad in ({'expected_publication_ref': 'prototype-publication:' + '0' * 24}, {'expected_revision': '000'}):
        with pytest.raises(BuilderWorkflowError, match='changed before semantic admission'):
            service.begin(**common, **{**selected, **bad})
    assert not list(private.glob('*.json'))
    packet = service.begin(**common, **selected)
    assert packet['base_publication_ref'] == selected['expected_publication_ref']
    assert packet['source_revision'] == selected['expected_revision']
    assert service.begin(**common, **selected) == packet
    effect = graph.apply(rename)
    with pytest.raises(BuilderWorkflowError, match='already admitted against a different Prototype'):
        service.begin(**common, expected_publication_ref=effect['publication_ref'], expected_revision=effect['revision'])
    assert len(list(private.glob('*.json'))) == 1
    assert store.load(effect['publication_ref'])['seed']['previous_publication_ref'] == previous['publication_ref']


@pytest.mark.parametrize('committed', [False, True])
def test_durable_review_dispatch_observes_committed_effect_after_edit_gate_closes(workflow_target, document, monkeypatch, committed):
    import time

    from adaos.services import conversation_interactions as interactions, conversation_store
    from adaos.services.builder import semantic_admission as admission_module
    from adaos.services.builder.semantic_options import execute_response, present_verbatim_review

    workflow, root, _store, previous, _ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    service = SemanticAdmissionService(graph)
    _view, request = edit_request(graph, root, previous)
    options = present_verbatim_review(service, project_ref=request['project_ref'], **request['source_request'],
        expected_revision=request['source_revision'], conversation_id='native.review.after.gate', principal_scope=['user:author'],
        locale='en', webspace_id='desktop', thread_id='prompt-project:' + request['project_ref'])
    interaction = options['interaction']
    channel = interactions.negotiate_presentation(interaction, interactions.standard_capability_profile('web'))
    response = interactions.submit_action_token(channel['actions'][0]['token'], actor_id='user:author',
        idempotency_key='accept-after-gate')['response']
    original = BuilderWorkflowService.commit_prepared_prototype

    def interrupted(*args, **kwargs):
        if committed:
            original(*args, **kwargs)
        raise OSError('Observer was interrupted during commit')

    with monkeypatch.context() as cut:
        cut.setattr(BuilderWorkflowService, 'commit_prepared_prototype', interrupted)
        with pytest.raises(OSError, match='interrupted during commit'):
            execute_response(service, interaction['interaction_id'], response['response_id'])

    current = workflow.lifecycle_state('scenario', root.name)
    authority = current['prototype']['publication_ref']
    assert (authority != previous['publication_ref']) is committed
    # A separate, explicit Prototype approval and handoff close semantic
    # edits. Neither may apply the interrupted choice retroactively.
    checks = [{'id': 'render.ready', 'status': 'passed', 'evidence_refs': ['test:render-native-cut']}]
    sizes = [('wide', 1440, 960), ('compact', 390, 844)]
    visuals = [{'breakpoint': key, 'viewport': {'width': width, 'height': height},
                'status': 'passed', 'evidence_ref': f'test:native-cut:{key}'} for key, width, height in sizes]
    accepted = workflow.accept_prototype('scenario', root.name, reviewer={'kind': 'human', 'id': 'user:author'},
        behavior_checks=checks, visual_checks=visuals, expected_generation=current['generation'])
    workflow.transition('scenario', root.name, 'handoff_to_automation', expected_generation=accepted['workflow']['generation'],
        metadata={'confirmed': True, 'task_id': 'task.native-review-qualification-only'})
    assert not workflow.prototype_edit_context('scenario', root.name)['capabilities']['can_edit_prototype']
    closed = workflow.lifecycle_state('scenario', root.name)
    assert closed['prototype']['stable'] and closed['prototype']['publication_ref'] == authority
    dispatch = conversation_store.get_interaction_dispatch(response_id=response['response_id'])
    retry_after = dispatch['lease_until'] + 0.1
    monkeypatch.setattr(time, 'time', lambda: retry_after)
    monkeypatch.setattr(admission_module, 'compiler_digest', lambda: 'sha256:' + '0' * 64)
    monkeypatch.setattr(PrototypePublications, 'prepare', lambda *args, **kwargs: pytest.fail('must not start or rebase a semantic edit'))
    monkeypatch.setattr(BuilderWorkflowService, 'commit_prepared_prototype', lambda *args, **kwargs: pytest.fail('must not apply after the gate closes'))
    if committed:
        replay = execute_response(service, interaction['interaction_id'], response['response_id'])
        assert replay['status'] == 'succeeded' and replay['outcome']['publication_ref'] == authority
        assert replay['outcome']['model_calls'] == 0
    else:
        with pytest.raises(BuilderWorkflowError, match='active editable Change'):
            execute_response(service, interaction['interaction_id'], response['response_id'])
        assert conversation_store.get_interaction_dispatch(response_id=response['response_id'])['status'] == 'failed'
    observed = workflow.lifecycle_state('scenario', root.name)
    assert all(observed[key] == closed[key] for key in ('generation', 'prototype', 'automation', 'delivery'))


def test_legacy_recovery_cannot_restore_an_old_renderer_over_same_number_native_head(workflow_target, document):
    workflow, root, _store, previous, _ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    owner = f'scenario:{root.name}'
    before = source_bytes(root)
    legacy = {'project_ref': owner, 'change_id': previous['seed']['change_id'], 'source_revision': '001',
              'expected_generation': workflow.lifecycle_state('scenario', root.name)['generation'] - 1}
    path = _operation_root(workflow, owner) / 'legacy-at-cutover.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'schema': JOURNAL_SCHEMA, 'status': 'prepared', 'request': legacy,
        'request_digest': digest(legacy), 'before_files': {'semantic.webui.json': None},
        'after_files': {'semantic.webui.json': 'e30='}, 'result': {'revision': previous['seed']['revision']}}), 'utf-8')
    _view, request = edit_request(graph, root, previous)
    assert request['base_publication_ref'] == previous['publication_ref']
    assert source_bytes(root) == before
    assert json.loads(path.read_text('utf-8'))['status'] == 'aborted'


def test_native_option_review_and_adoption_binds_the_original_publication(workflow_target, document):
    from adaos.services import conversation_interactions as interactions
    from adaos.services.builder.semantic_options import execute_response, present_options

    workflow, root, store, previous, _ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    service = SemanticAdmissionService(graph)
    owner = f'scenario:{root.name}'
    base = previous['compiled']['semantic_document']
    view = next(row for row in base['views'] if row['role'] == 'collection')
    ref = f"view:{view['id']}"
    packet = service.begin(project_ref=owner, instruction='Compare two English display names; no other changes',
        source_message_id='message.native-options', write_refs=[ref], write_properties={ref: ['title.en']})
    assert packet['base_publication_ref'] == previous['publication_ref']
    proposals = [{
        'schema': PROPOSAL_SCHEMA, 'status': 'proposed', 'message': title,
        'ops': [{'kind': 'label.set', 'ref': ref, 'locale': 'en', 'text': title}],
    } for title in ('Serviceable equipment', 'Our equipment')]
    review = present_options(service, project_ref=owner, admission_id=packet['admission_id'], proposals=proposals,
        conversation_id='native.review.choice', principal_scope=['user:author'])
    options, interaction = review['option_set'], review['interaction']
    evidence = service.read_option_review(project_ref=owner, admission_id=packet['admission_id'], option_set_id=options['option_set_id'])
    assert evidence['source'] == {'revision': previous['seed']['revision'], 'semantic_digest': digest(base)}
    assert workflow._committed_prototype_publication('scenario', root.name) == previous
    assert [row['facts'][0]['after'] for row in evidence['alternatives']] == ['Serviceable equipment', 'Our equipment']
    action = interactions.negotiate_presentation(interaction, interactions.standard_capability_profile('web'))['actions'][0]
    response = interactions.submit_action_token(action['token'], actor_id='user:author', idempotency_key='accept-native-edit')
    dispatch = execute_response(service, interaction['interaction_id'], response['response']['response_id'])
    assert dispatch['status'] == 'succeeded' and dispatch['outcome']['semantic_digest'] == options['options'][0]['semantic_digest']
    assert workflow.current_prototype_revision('scenario', root.name) != previous['seed']['revision']
    next_head = workflow._committed_prototype_publication('scenario', root.name)
    assert dispatch['outcome']['publication_ref'] == next_head['publication_ref']
    assert store.load(next_head['publication_ref']) == next_head
    assert next_head['seed']['previous_publication_ref'] == previous['publication_ref']
    assert not (root / 'semantic.webui.json').exists()


def test_verbatim_review_freezes_one_exact_operation_and_refinement_never_mutates(workflow_target, document):
    from adaos.services import conversation_interactions as interactions
    from adaos.services.builder.semantic_options import execute_response, present_verbatim_review

    workflow, root, _store, previous, _ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    admission = SemanticAdmissionService(graph)
    before = workflow.lifecycle_state('scenario', root.name)
    view, exact = edit_request(graph, root, previous)
    args = {'project_ref': exact['project_ref'], **exact['source_request'], 'expected_revision': exact['source_revision'],
            'conversation_id': 'native.review.verbatim', 'principal_scope': ['user:author'],
            'locale': 'en', 'webspace_id': 'desktop', 'thread_id': 'prompt-project:' + exact['project_ref']}
    result = present_verbatim_review(admission, **args)
    option_set, interaction = result['option_set'], result['interaction']
    assert present_verbatim_review(admission, **args) == result
    assert option_set['review_mode'] == 'verbatim_edit'
    assert option_set['evidence_refs'] == ['message:' + exact['source_request']['source_message_id']]
    assert len(option_set['options']) == 1
    evidence = admission.read_option_review(project_ref=exact['project_ref'], admission_id=option_set['admission_id'],
        option_set_id=option_set['option_set_id'])
    assert evidence['alternatives'][0]['facts'] == [{'kind': 'localized_text', 'subject_ref': 'view:' + view['id'],
        'property': 'title.en', 'before': view['title']['en'], 'after': 'Live equipment', 'language': 'en'}]
    with pytest.raises(BuilderWorkflowError, match='two to four'):
        admission.prepare_options(project_ref=exact['project_ref'], admission_id=option_set['admission_id'], proposals=[{}])
    with pytest.raises(BuilderWorkflowError, match='conflict'):
        present_verbatim_review(admission, **{**args, 'instruction': args['instruction'].replace('Live equipment', 'Other')})
    assert workflow.lifecycle_state('scenario', root.name) == before
    refine = next(row for row in interactions.negotiate_presentation(interaction,
        interactions.standard_capability_profile('web'))['actions'] if row['action_id'] == 'refine')
    reply = interactions.submit_action_token(refine['token'], actor_id='user:author', idempotency_key='refine-verbatim')
    assert execute_response(admission, interaction['interaction_id'], reply['response']['response_id'])['status'] == 'cancelled'
    assert workflow.lifecycle_state('scenario', root.name) == before
    assert workflow._committed_prototype_publication('scenario', root.name) == previous


def test_native_reversal_is_reviewed_and_forks_the_latest_records_instead_of_rolling_back(workflow_target, document):
    from adaos.services import conversation_interactions as interactions
    from adaos.services.builder.semantic_options import execute_response, present_verbatim_review

    workflow, root, store, previous, ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    service = SemanticAdmissionService(graph)
    original_view, before_request = edit_request(graph, root, previous)
    pristine_files = source_bytes(root)
    first_effect = graph.apply(before_request)
    publication_ref = first_effect['publication_ref']
    current_bundle = store.ready(publication_ref)['materialization']
    runtime = PrototypeResourceService(state_dir=workflow.state_dir)
    initial_records = runtime.snapshot(stock(ready))['records']
    edit_stock(runtime, current_bundle, 'A record edit after the rename, not part of the reversal')
    live_records = runtime.snapshot(stock(current_bundle))['records']
    assert initial_records != live_records

    source = {'project_ref': before_request['project_ref'], 'source_message_id': 'message.reviewed-native-reversal',
              'expected_revision': first_effect['revision']}
    assert graph.prepare_request(**source, instruction='Undo the last column order change') == {
        'status': 'clarification_required', 'reason': 'latest_edit_has_another_family'}
    instruction = 'Undo the last label change'
    inverse = graph.prepare_request(**source, instruction=instruction)['request']
    with pytest.raises(BuilderWorkflowError, match='supported verbatim request or a reviewed admission'):
        graph.apply(inverse)
    review = present_verbatim_review(service, **source, instruction=instruction,
        conversation_id='native.review.undo', principal_scope=['user:author'], locale='en',
        webspace_id='desktop', thread_id='prompt-project:' + source['project_ref'])
    options, interaction = review['option_set'], review['interaction']
    evidence = service.read_option_review(project_ref=source['project_ref'], admission_id=options['admission_id'],
                                          option_set_id=options['option_set_id'])
    assert evidence['alternatives'][0]['facts'][0]['before'] == 'Live equipment'
    assert evidence['alternatives'][0]['facts'][0]['after'] == original_view['title']['en']
    unchanged = workflow.lifecycle_state('scenario', root.name)
    assert unchanged['prototype']['publication_ref'] == publication_ref
    action = interactions.negotiate_presentation(interaction, interactions.standard_capability_profile('web'))['actions'][0]
    reply = interactions.submit_action_token(action['token'], actor_id='user:author', idempotency_key='accept-reversal')
    dispatch = execute_response(service, interaction['interaction_id'], reply['response']['response_id'])
    restored_ref = dispatch['outcome']['publication_ref']
    restored = store.load(restored_ref)
    assert dispatch['status'] == 'succeeded' and restored_ref not in {publication_ref, previous['publication_ref']}
    assert restored['seed']['previous_publication_ref'] == publication_ref
    assert restored['seed']['revision'] != first_effect['revision']
    assert restored['compiled']['semantic_document'] == previous['compiled']['semantic_document']
    assert runtime.snapshot(stock(store.ready(restored_ref)['materialization']))['records'] == live_records
    assert runtime.snapshot(stock(ready))['records'] == initial_records
    gate = workflow.lifecycle_state('scenario', root.name)
    assert gate['generation'] == unchanged['generation'] + 1 and gate['delivery'] == unchanged['delivery']
    assert source_bytes(root) == pristine_files


def test_tampered_native_receipt_address_blocks_read_and_inverse_without_mutation(workflow_target, document):
    workflow, root, _store, previous, _ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    _view, request = edit_request(graph, root, previous)
    missing = graph.prepare_request(project_ref=request['project_ref'], instruction='Undo the last label change',
                                    source_message_id='message.no-prior')
    assert missing == {'status': 'clarification_required', 'reason': 'no_exact_inverse_in_active_change'}
    result = graph.apply(request)
    path = next((_operation_root(workflow, request['project_ref']) / 'publication-edit-receipts').glob('*.json'))
    address = json.loads(path.read_text('utf-8'))
    path.write_text(json.dumps({**address, 'result_digest': 'irrelevant'}), encoding='utf-8')
    before = workflow.lifecycle_state('scenario', root.name)
    report = graph.inspect(project_ref=request['project_ref'])
    assert report['status'] == 'blocked' and report['block_reason'] == 'transaction_verification'
    assert report['write_set'] == []
    with pytest.raises(BuilderWorkflowError, match='exact address'):
        graph.prepare_request(project_ref=request['project_ref'], instruction='Undo the last label change',
                              source_message_id='message.tampered', expected_revision=result['revision'])
    assert workflow.lifecycle_state('scenario', root.name) == before


def test_stale_reviewed_inverse_does_not_restore_over_a_newer_native_edit(workflow_target, document):
    from adaos.services import conversation_interactions as interactions, conversation_store
    from adaos.services.builder.semantic_options import execute_response, present_verbatim_review

    workflow, root, store, previous, _ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    service = SemanticAdmissionService(graph)
    _view, request = edit_request(graph, root, previous)
    first = graph.apply(request)
    review = present_verbatim_review(service, project_ref=request['project_ref'], instruction='Undo the last label change',
        source_message_id='message.stale.native.inverse', expected_revision=first['revision'], locale='en',
        conversation_id='native.review.stale.inverse', principal_scope=['user:author'], webspace_id='desktop',
        thread_id='prompt-project:' + request['project_ref'])
    competing = graph.prepare_request(project_ref=request['project_ref'], expected_revision=first['revision'],
        instruction='Rename view "Live equipment" to "Equipment inventory" in English',
        source_message_id='message.fresher.rename')['request']
    latest = graph.apply(competing)
    before = workflow.lifecycle_state('scenario', root.name)
    interaction = review['interaction']
    action = interactions.negotiate_presentation(interaction, interactions.standard_capability_profile('web'))['actions'][0]
    answer = interactions.submit_action_token(action['token'], actor_id='user:author', idempotency_key='accept-stale-inverse')
    response_id = answer['response']['response_id']
    with pytest.raises(BuilderWorkflowError, match='stale immutable semantic admission'):
        execute_response(service, interaction['interaction_id'], response_id)
    assert conversation_store.get_interaction_dispatch(response_id=response_id)['status'] == 'failed'
    assert workflow.lifecycle_state('scenario', root.name) == before
    assert store.load(latest['publication_ref']) == workflow._committed_prototype_publication('scenario', root.name)


def test_ordinary_native_shortcut_only_accepts_same_verified_web_project(workflow_target, document, monkeypatch):
    from contextlib import nullcontext
    from adaos.sdk import access
    from adaos.services import conversation_store
    from adaos.services.builder import attended_semantic_edit as handler

    workflow, root, _store, previous, _ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    _view, exact = edit_request(graph, root, previous)
    service = SemanticAdmissionService(graph)
    monkeypatch.setattr(SemanticAdmissionService, 'from_context', lambda: service)
    monkeypatch.setattr(handler, 'router_topic_context', lambda **_: nullcontext())
    monkeypatch.setattr(access, 'require', lambda name: name == 'workspace.write')
    project_ref = exact['project_ref']
    focus = {'project_ref': project_ref, 'prototype_revision': exact['source_revision']}
    turn = {'scope': 'application', 'status': 'ready', 'actor_ref': 'user:author', 'user_ref': 'user:author',
            'project_ref': project_ref, 'thread_id': 'prompt-project:' + project_ref, 'webspace_id': 'desktop',
            'conversation_id': 'native.editor.turn', 'source_message_id': 'message.web.shortcut', 'ingress_route_id': 'voice_chat',
            'text': exact['source_request']['instruction'], 'locale': 'ru'}
    for substitutions in ({'actor_ref': 'transport:telegram:author'}, {'user_ref': 'user:other'},
                          {'thread_id': 'prompt-project:scenario:other'}, {'scope': 'projectless'}, {'ingress_route_id': 'max'},
                          {'addressed_projects': [{'project_ref': 'project:other'}]}, {'text': 'What is this project?'}):
        assert handler.maybe_review_native_edit({**turn, **substitutions}, focus) is None
    stalled = handler.maybe_review_native_edit(turn, {**focus, 'prototype_revision': '001'})
    assert stalled['reason'] == 'prototype_changed' and stalled['model_calls'] == 0
    precise = handler.maybe_review_native_edit(turn, focus)
    assert precise['disposition'] == 'semantic_review_ready' and precise['model_calls'] == 0
    assert precise['source_message_id'] == turn['source_message_id']
    assert precise['response_envelope']['actions'] == []
    pending = conversation_store.get_interaction(precise['response_envelope']['interaction']['interaction_id'])
    assert [action['label'] for action in pending['actions']] == ['Применить изменение', 'Уточнить запрос']
    assert workflow._committed_prototype_publication('scenario', root.name) == previous
