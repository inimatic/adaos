from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from adaos.services.builder.errors import BuilderWorkflowError
from adaos.services.builder.localization import BuilderLocalization
from adaos.services.builder.prototype_history import PrototypeHistoryService
from adaos.services.builder.workflow import BuilderWorkflowService
from test_builder_prototype_publications import document, prepare_for_workflow, workflow_target  # noqa: F401


def test_new_interface_uses_the_current_users_language_even_when_the_chat_differs(monkeypatch):
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services import personalization_runtime
    from adaos.services.builder.interface_locales import current_interface_locales
    from adaos.services.policy import caller

    actor = SubjectRef('user', 'author')
    monkeypatch.setattr(caller, 'current_caller', lambda: actor)
    monkeypatch.setattr(personalization_runtime, 'current_user_profile_service', lambda: SimpleNamespace(
        get_profile=lambda user_id, *, actor: SimpleNamespace(language='fr-FR', locale='fr-FR')))
    assert current_interface_locales('ru') == ('en', 'fr')


def test_working_delta_preserves_other_languages_and_execution(tmp_path):
    root = tmp_path / 'scenarios' / 'reader'
    root.mkdir(parents=True)
    (root / 'scenario.yaml').write_text('id: reader\nversion: 0.1.0\nui:\n  manifest: webui.json\n', encoding='utf-8')
    page = {'id': 'reader', 'title': 'Messages', 'title_i18n': {'key': 'reader.title', 'fallback': 'Messages'},
            'widgets': [{'id': 'refresh', 'area': 'main', 'type': 'ui.actions', 'inputs': {'buttons': [
                {'id': 'refresh', 'label': 'Refresh {mailbox}', 'label_i18n': {'key': 'reader.refresh'}}]},
                'actions': [{'on': 'click:refresh', 'type': 'callSkill', 'tool': 'example.list',
                             'params': {'folder': '$state.folder'}}]}]}
    original = {'ui': {'application': {'desktop': {'pageSchema': page}}}}
    (root / 'webui.json').write_text(json.dumps(original), encoding='utf-8')
    locale_dir = root / 'assets' / 'i18n'
    locale_dir.mkdir(parents=True)
    english = b'{"reader.title":"Messages","reader.refresh":"Refresh {mailbox}"}'
    (locale_dir / 'en.json').write_bytes(english)
    (locale_dir / 'fr.json').write_bytes(b'{"reader.title":"Courrier"}')
    workflow = BuilderWorkflowService(tmp_path / 'skills', root.parent, state_dir=tmp_path / 'state')
    workflow.transition('scenario', 'reader', 'plan_change_set', metadata={
        'change_set_id': 'CH-language', 'request': 'Add French',
        'issues': [{'issue_id': 'translation', 'title': 'Review French', 'lane': 'prototype',
                    'acceptance_criteria': ['Existing commands keep their binding']}],
    })
    assert PrototypeHistoryService(workflow).initialize_canvas('reader', change_id='CH-language', actor='user:owner') == '001'
    service = BuilderLocalization(workflow)
    plan = service.plan('reader', 'fr-FR')
    assert set(plan['missing']) == {'reader.refresh'}
    params = {'change_id': 'CH-language', 'locale': 'fr', 'expected_delta_digest': plan['delta_digest']}
    with pytest.raises(BuilderWorkflowError, match='named parameters'):
        service.apply('reader', **params, translations={'reader.refresh': 'Actualiser'})
    with pytest.raises(BuilderWorkflowError, match='exactly the missing keys'):
        service.apply('reader', **params, translations={'reader.title': 'Boîte', 'reader.refresh': 'Actualiser {mailbox}'})
    result = service.apply('reader', **params, translations={'reader.refresh': 'Actualiser {mailbox}'})
    assert result['revision'] == '002' and result['added_keys'] == ['reader.refresh']
    assert service.apply('reader', **params, translations={'reader.refresh': 'Actualiser {mailbox}'}) == result
    assert (locale_dir / 'en.json').read_bytes() == english
    assert json.loads((locale_dir / 'fr.json').read_bytes()) == {'reader.title': 'Courrier', 'reader.refresh': 'Actualiser {mailbox}'}
    current = json.loads((root / 'webui.json').read_bytes())
    application = current['ui']['application']
    assert application.pop('resources')['reader.i18n.fr']['path'] == 'assets/i18n/fr.json'
    assert current == original
    assert service.plan('reader', 'fr')['missing'] == {}
    workflow.snapshot_current_automation('scenario', 'reader')
    snapshot = workflow.automation_snapshot_root('scenario', 'reader') / 'assets' / 'i18n'
    assert (snapshot / 'en.json').read_bytes() == english
    assert (snapshot / 'fr.json').read_bytes() == (locale_dir / 'fr.json').read_bytes()


def test_native_delta_preserves_the_original_publication_and_accepted_words(workflow_target, document):
    workflow, _root, planned = workflow_target
    store, original = prepare_for_workflow(workflow, document)
    store.materialize(original['publication_ref'])
    workflow.commit_prepared_prototype('scenario', 'publication-test', original['publication_ref'],
                                       expected_generation=planned['generation'])
    service = BuilderLocalization(workflow)
    delta = service.plan('publication-test', 'fr')
    translations = {key: entry['texts'].get('en') or next(iter(entry['texts'].values()))
                    for key, entry in delta['missing'].items()}
    result = service.apply('publication-test', change_id='CH-publication', locale='fr',
                           expected_delta_digest=delta['delta_digest'], translations=translations)
    assert result['revision'] == '003'
    compiled = store.load(result['publication_ref'])['compiled']['locale_dictionaries']
    assert compiled['en'] == original['compiled']['locale_dictionaries']['en']
    assert compiled['ru'] == original['compiled']['locale_dictionaries']['ru']
    assert all(compiled['fr'][key] == text for key, text in translations.items())
    assert store.load(original['publication_ref']) == original
    assert service.apply('publication-test', change_id='CH-publication', locale='fr',
                         expected_delta_digest=delta['delta_digest'], translations=translations) == result
