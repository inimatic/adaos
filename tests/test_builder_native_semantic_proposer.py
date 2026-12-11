from __future__ import annotations

import copy
import json

import pytest

from adaos.services.builder.semantic_admission import SemanticAdmissionService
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
