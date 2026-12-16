from __future__ import annotations

import copy
import json
from contextlib import contextmanager, nullcontext

import pytest

from adaos.services.builder import attended_semantic_edit as handler
from adaos.services.builder.attended_model_scope import discover_copy_scope, parse_copy_suggestion
from adaos.services.builder.semantic_admission import PROPOSAL_SCHEMA, SemanticAdmissionService
from adaos.services.builder.semantic_graph import SemanticGraphService
from test_builder_immutable_semantic_edits import edit_request, seed
from test_builder_prototype_publications import document, workflow_target  # noqa: F401


@pytest.mark.parametrize(('text', 'kind', 'label', 'language', 'mode'), [
    ('Suggest a shorter title for the view "Equipment" in English.', 'view', 'Equipment', 'en', 'bounded_ops'),
    ('Предложи короткое название для вида «Запасы» на русском', 'view', 'Запасы', 'ru', 'bounded_ops'),
    ('Compare two labels for the field Total in Russian', 'field', 'Total', 'ru', 'option_set'),
    ('Пожалуйста, предложи два варианта названия для раздела «Решения» на английском', 'surface', 'Решения', 'en', 'option_set'),
])
def test_ordinary_model_copy_request_names_a_visible_element_and_one_language(text, kind, label, language, mode):
    assert parse_copy_suggestion(text) == {'status': 'parsed', 'label': label, 'kind': kind,
                                          'locale': language, 'output_mode': mode}


@pytest.mark.parametrize('text', ['Suggest a title for the view "Equipment"', 'Suggest a better title',
    'Предложи короткое название для вида «Запасы» на русском и удали товары'])
def test_incomplete_or_additional_effects_cannot_fall_back_to_a_model_edit(text):
    assert parse_copy_suggestion(text) == {'status': 'clarification_required', 'reason': 'name_copy_target_and_language'}
    assert parse_copy_suggestion('How could I manage equipment here?') is None


def test_visible_localized_label_resolution_never_rolls_both_locales_or_shared_keys_into_a_write(workflow_target, document):
    workflow, root, _store, previous, _ready = seed(workflow_target, document)
    graph = SemanticGraphService(workflow)
    view, _edit = edit_request(graph, root, previous)
    canonical = previous['compiled']['semantic_document']
    assert len(canonical['views']) >= 2
    # A Russian speaker may refer to a currently visible English title. That
    # still admits only the Russian property, never both slots of the string.
    parsed = parse_copy_suggestion(f'Предложи короткое название для вида «{view["title"]["en"]}» на русском')
    ref = f"view:{view['id']}"
    assert discover_copy_scope(canonical, parsed) == {'status': 'scoped', 'write_refs': [ref],
                                                    'write_properties': {ref: ['title.ru']}}
    ambiguous = copy.deepcopy(canonical)
    next(row for row in ambiguous['views'] if row['id'] != view['id'])['title']['ru'] = parsed['label']
    assert discover_copy_scope(ambiguous, parsed)['reason'] == 'copy_target_ambiguous'
    shared = copy.deepcopy(canonical)
    next(row for row in shared['views'] if row['id'] != view['id'])['title']['key'] = view['title']['key']
    assert discover_copy_scope(shared, parsed)['reason'] == 'copy_target_not_independently_editable'


def turn_fixture(workflow, root, previous):
    graph = SemanticGraphService(workflow)
    view, edit = edit_request(graph, root, previous)
    project = edit['project_ref']
    turn = {'scope': 'application', 'status': 'ready', 'actor_ref': 'user:author', 'user_ref': 'user:author',
        'project_ref': project, 'thread_id': 'prompt-project:' + project, 'webspace_id': 'desktop',
        'conversation_id': 'native.copy.suggestion', 'source_message_id': 'message.web.copy', 'ingress_route_id': 'voice_chat',
        'text': f'Предложи короткое название для вида «{view["title"]["en"]}» на русском', 'locale': 'ru'}
    return SemanticAdmissionService(graph), view, turn, {'project_ref': project, 'prototype_revision': edit['source_revision']}


def test_copy_suggestion_uses_verified_turn_and_selected_personal_model_outside_router_context(workflow_target, document, monkeypatch):
    from adaos.sdk import access
    from adaos.sdk.builder import conversation
    from adaos.services import conversation_store
    from adaos.services.builder import personal_prototype

    workflow, root, _store, previous, _ready = seed(workflow_target, document)
    service, view, turn, focus = turn_fixture(workflow, root, previous)
    before = workflow.lifecycle_state('scenario', root.name)
    intake = workflow.prototype_edit_context('scenario', root.name, include_intake=True)['change']
    ledger_context, requests = [], []
    ref = f"view:{view['id']}"

    @contextmanager
    def router_context(*, source_id):
        assert source_id == turn['source_message_id']
        ledger_context.append(source_id)
        try:
            yield
        finally:
            ledger_context.pop()

    def profile(project):
        assert not ledger_context and project == ('scenario', root.name)
        return 'gpt-5', {'resource_ref': 'ai-resource:personal-chatgpt', 'binding_ref': 'synthetic-selected-binding',
                         'subscription_output_policy': 'provider_default'}, 'user'

    def submit(self, **job):
        assert not ledger_context and job['ai_expected_binding'] == 'synthetic-selected-binding'
        assert job['tools'] == [] and 'max_tokens' not in job
        request = json.loads(next(row['content'] for row in job['messages'] if row['role'] == 'user'))
        assert request['request'] == turn['text'] and 'semantic_document' not in request
        assert request['admitted_scope']['write_masks'] == [{'ref': ref, 'properties': ['title.ru']}]
        requests.append(job['request_id'])
        return {'job_id': 'job.native.suggest-copy'}

    answer = {'schema': PROPOSAL_SCHEMA, 'status': 'proposed', 'message': 'Untrusted model prose',
              'ops': [{'kind': 'label.set', 'ref': ref, 'locale': 'ru', 'text': 'Полезная надпись'}]}
    monkeypatch.setattr(SemanticAdmissionService, 'from_context', lambda: service)
    monkeypatch.setattr(access, 'require', lambda name: name == 'workspace.write')
    monkeypatch.setattr(handler, 'router_topic_context', router_context)
    monkeypatch.setattr(conversation, '_dialog_model', profile)
    monkeypatch.setattr(personal_prototype.PersonalPrototypeJobs, 'submit', submit)
    monkeypatch.setattr(personal_prototype.PersonalPrototypeJobs, 'wait', lambda self, job_id, **_kw:
        {'job_id': job_id, 'status': 'completed', 'output_text': json.dumps(answer, ensure_ascii=False)})
    assert handler.maybe_review_native_edit({**turn, 'user_ref': 'user:unrelated'}, focus) is None
    assert handler.maybe_review_native_edit({**turn, 'thread_id': 'wrong'}, focus) is None
    stale = handler.maybe_review_native_edit(turn, {**focus, 'prototype_revision': '000'})
    assert stale['reason'] == 'prototype_changed' and stale['model_calls'] == 0
    assert not requests
    reply = handler.maybe_review_native_edit(turn, focus)
    assert reply['disposition'] == 'semantic_review_ready' and reply['model_calls'] == 1
    assert reply['response_envelope']['actions'] == [] and 'Untrusted model prose' not in reply['message']
    interaction_id = reply['response_envelope']['interaction']['interaction_id']
    assert handler.maybe_review_native_edit(turn, focus)['response_envelope']['interaction']['interaction_id'] == interaction_id
    assert len(requests) == 1
    meta = conversation_store.get_interaction(interaction_id)['metadata']
    review = service.read_option_review(project_ref=turn['project_ref'], admission_id=meta['admission_id'],
                                        option_set_id=meta['option_set_id'])
    assert review['alternatives'][0]['facts'] == [{'kind': 'localized_text', 'subject_ref': ref, 'property': 'title.ru',
        'language': 'ru', 'before': view['title']['ru'], 'after': 'Полезная надпись'}]
    after = workflow.lifecycle_state('scenario', root.name)
    assert all(after[key] == before[key] for key in ('generation', 'prototype', 'automation', 'delivery'))
    assert workflow.prototype_edit_context('scenario', root.name, include_intake=True)['change'] == intake


def test_copy_suggestion_gives_localized_next_step_without_defaulting_to_root_or_writing(workflow_target, document, monkeypatch):
    from adaos.sdk import access
    from adaos.sdk.builder import conversation
    from adaos.services.builder.semantic_proposer import SemanticProposer

    workflow, root, _store, previous, _ready = seed(workflow_target, document)
    service, _view, turn, focus = turn_fixture(workflow, root, previous)
    monkeypatch.setattr(SemanticAdmissionService, 'from_context', lambda: service)
    monkeypatch.setattr(access, 'require', lambda name: name == 'workspace.write')
    monkeypatch.setattr(handler, 'router_topic_context', lambda **_: nullcontext())
    monkeypatch.setattr(SemanticProposer, 'propose', lambda *args, **kwargs: pytest.fail('must not acquire a provider'))
    monkeypatch.setattr(conversation, '_dialog_model', lambda *_: ('gpt-5', {'id': 'root-model'}, 'project'))
    helpful = handler.maybe_review_native_edit(turn, focus)
    assert helpful['reason'] == 'copy_suggestion_select_chatgpt' and helpful['model_calls'] == 0
    assert 'Прототип не изменён' in helpful['message']
    missing = handler.maybe_review_native_edit({**turn, 'text': 'Suggest a better title'}, focus)
    assert missing['reason'] == 'name_copy_target_and_language' and missing['effects'] == []
    _root, private = service._location(turn['project_ref'])
    assert not list(private.glob('*.json'))
    assert workflow._committed_prototype_publication('scenario', root.name) == previous
