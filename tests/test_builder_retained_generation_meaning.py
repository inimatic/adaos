import copy
import json
import pytest

from test_builder_accepted_meaning import accepted
from test_builder_generation_candidates import setup
from test_builder_workflow import workflow_project as _workflow_project
from adaos.services.builder.generation_authoring import (
    commit_generation_publication, prepare_generation_publication, retained_generation_meaning,
)
from adaos.services.builder.generation_journals import GenerationJournals
from adaos.services.builder.generation_submissions import GenerationSubmissions
from adaos.services.builder.interpretation_runs import InterpretationRunRejected
from adaos.services.builder.prototype_stage import empty_canvas_widget

workflow_project = _workflow_project


@pytest.mark.parametrize('fault', [None, 'request', 'revision', 'project'])
def test_replay_uses_its_original_turn_instead_of_the_accepted_baseline_meaning(workflow_project, fault):
    service, _ = workflow_project
    directory, publication, baseline = accepted(service)
    statement = 'Покажи другой список.'
    result = setup(service, directory, baseline=baseline, statement=statement,
        job='failed-successor', request='successor-request')
    options = {'journal_dir': directory, 'project_ref': 'scenario:recipes',
        'job_id': result['wire']['job_id'], 'request_text': statement,
        'expected_revision': publication['seed']['revision']}
    if fault == 'request': options['request_text'] = 'Another task'
    elif fault == 'revision': options['expected_revision'] = '999'
    elif fault == 'project': options['project_ref'] = 'scenario:foreign'
    before = copy.deepcopy(service.lifecycle_state('scenario', 'recipes'))
    if fault:
        with pytest.raises((InterpretationRunRejected, ValueError)):
            retained_generation_meaning(service, **options)
    else:
        context = retained_generation_meaning(service, **options)
        assert context['brief']['task_contract']['source']['statement'] == statement
        assert context['brief']['digest'] != publication['brief']['digest']
        assert context['provider_calls'] == 0
        assert context['core_generation_result']['output_ref'] == result['output_ref']
        assert retained_generation_meaning(service, **options) == context
    assert service.lifecycle_state('scenario', 'recipes') == before


@pytest.mark.parametrize('modified_canvas', [False, True])
def test_original_empty_canvas_reuses_the_existing_result_and_run(workflow_project, modified_canvas):
    service, root = workflow_project
    path = root / 'webui.json'
    webui = json.loads(path.read_text(encoding='utf-8'))
    webui['generated_by'] = 'builder_skill'
    page = webui['ui']['application']['desktop']['pageSchema']
    page['widgets'] = [empty_canvas_widget()]
    previous = {'schema': 'adaos.builder.ui_revision.v1', 'scenario_id': 'recipes', 'revision': '001',
                'after_webui': webui, 'patch': {'operation': 'create_scenario_draft'}}
    (root / 'ui_revisions/001.json').write_text(json.dumps(previous), encoding='utf-8')
    path.write_text(json.dumps(webui), encoding='utf-8')
    service.transition('scenario', 'recipes', 'prototype_revision_recorded', actor='test',
                       metadata={'revision': '001'})
    journals = GenerationJournals(service)
    journal_ref = journals.prepare('scenario:recipes')['journal_ref']
    directory = journals.resolve(journal_ref)
    source = setup(service, directory, statement='Просмотреть список.')
    submissions = GenerationSubmissions(
        directory, binding=source['binding'], origin=source['origin'], plan=source['plan'])
    with submissions.submitting(source['wire']['request_id']) as register:
        register({'job_id': source['wire']['job_id']})
    options = dict(journal_dir=directory, project_ref='scenario:recipes', job_id=source['wire']['job_id'],
                   request_text='Просмотреть список.', expected_revision='001')
    if modified_canvas:
        page['widgets'][0]['id'] = 'unretained-view'
        path.write_text(json.dumps(webui), encoding='utf-8')
        with pytest.raises(InterpretationRunRejected):
            retained_generation_meaning(service, **options)
        return
    result = retained_generation_meaning(service, **options)
    receipt = result['core_generation_result']
    assert result['baseline'] is None and result['provider_calls'] == 0
    assert receipt['journal_ref'] == journal_ref and receipt['output_ref'] == source['output_ref']
    assert receipt['binding_ref'] == source['binding']['binding_id']
    arguments = dict(journal_dir=directory, request_id=receipt['request_id'], output_ref=receipt['output_ref'])
    prepared = prepare_generation_publication(service, **arguments)
    assert not prepared['head_advanced'] and prepared['revision'] == '002'
    committed = commit_generation_publication(service, **arguments, publication_ref=prepared['publication_ref'])
    assert committed['run_id'] == source['binding']['run_id']
