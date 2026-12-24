import copy
import json

import pytest

from adaos.services.builder.task_pipeline import prepare_generation_request
from adaos.services.builder.task_interpretation import TaskInterpretationRejected
from test_builder_task_interpretation import prepared


class Provider:
    def __init__(self, proposal, fail_observation=False):
        self.proposal = proposal
        self.submissions = []
        self.observations = []
        self.fail_observation = fail_observation
    def submit(self, messages, **options):
        self.submissions.append((messages, options))
        return {'job_id': 'same-job', 'status': 'queued'}
    def wait(self, job_id, **options):
        self.observations.append(job_id)
        if self.fail_observation:
            raise TimeoutError('Observer disconnected')
        proposal = copy.deepcopy(self.proposal)
        name = self.submissions[-1][1]['text']['format']['name']
        if name.endswith(('clause_refs_v2', 'clause_quotes_v3')):
            for row in proposal['requirements']:
                row['source_clause'] = row['clause_ids'][0]
                statement = row.pop('statement')
                if name.endswith('clause_quotes_v3'):
                    row['statement_text'] = statement
        return {'job_id': job_id, 'status': 'succeeded', 'output_text': json.dumps(proposal),
                'telemetry': {'provider_calls': 1, 'usage': {'input_tokens': 12, 'output_tokens': 34}}}


def invocation(tmp_path, provider):
    intent, task, _ = prepared()
    request = {'output_mode': 'semantic_v2', 'prototype_brief': {}, 'base_request': {},
               'dynamic_request': {'instruction': intent['statement'], 'scenario_id': 'qualification'}}
    return prepare_generation_request(request, metadata={'builder_task_pipeline': '1',
        'builder_ai_resource_ref': 'ai-resource:personal-chatgpt', 'prototype_intent': intent},
        model='exact-selected-model', reasoning={'effort': 'low'}, provider=provider, journal_dir=tmp_path)


def _reviewed_first_draft():
    from adaos.services.builder.prototype_stage import empty_canvas_widget
    from adaos.services.builder_context import digest
    from adaos.services.builder_intent import capture_intent, compile_prototype_brief
    original, _, proposal = prepared()
    intent = capture_intent(original["statement"], project_ref="project:qualification", change_ref="change:harbor",
                            source={"kind": "chat", "ref": "m.author"})
    proposal["source_digest"] = intent["digest"]
    first = {"issue_id": "pier", "lane": "prototype", "title": "Показать причал", "acceptance_criteria": ["Виден DOCK-713"]}
    change = {"change_id": "harbor", "intent": "Карта для диспетчера. Экспорт CSV оставим на потом.", "issues": [first,
        {**first, "issue_id": "fog", "lane": "automation", "applicable_phases": ["prototype", "automation"],
         "acceptance_criteria": ["Виден FOG-268"]},
        {**first, "issue_id": "later", "phase_dispositions": {"prototype": {"action": "discharge", "reason": "Позже"}}},
        {**first, "issue_id": "only_automation", "lane": "automation"},
        {**first, "issue_id": "external", "kind": "platform_obligation"}, {**first, "issue_id": "closed", "status": "resolved"}]}
    packet = {"schema": "adaos.builder.context_packet.v1", "project": {"ref": "project:qualification"}, "change": change}
    packet["digest"] = digest(packet)
    canvas = {"ui": {"application": {"desktop": {"pageSchema": {"widgets": [empty_canvas_widget()]}}}}}
    request = {"output_mode": "semantic_v2", "base_request": {}, "dynamic_request": {"instruction": original["statement"]},
               "current_payload": canvas, "task_source": {"intent": intent, "brief": compile_prototype_brief(intent)}}
    metadata = {"reviewed_native_edit": True, "source_message_id": "m.author", "builder_context_packet": packet,
                "builder_context_packet_digest": packet["digest"]}
    return request, metadata, proposal


@pytest.mark.parametrize("advanced", [False, True])
@pytest.mark.parametrize("working_source", [False, True])
def test_reviewed_first_prototype_carries_only_its_active_checks_to_the_selected_provider(tmp_path, advanced, working_source):
    from adaos.services.builder_context import digest
    request, metadata, proposal = _reviewed_first_draft()
    if working_source:
        request["current_payload"]["ui"]["application"]["desktop"]["pageSchema"]["widgets"] = [{"id": "existing-files"}]
        ref = "artifact://context/sha256/" + "a" * 64
        request["dynamic_request"]["reference_artifacts"] = [{"receipt": {"ref": ref}}]
        metadata["builder_reviewed_working_source_ref"] = ref
    if advanced:
        metadata["builder_task_pipeline"] = "1"
    provider = Provider(proposal)
    result = prepare_generation_request(request, metadata=metadata, model="selected", reasoning={"effort": "low"},
                                        provider=provider, journal_dir=tmp_path)
    wire = json.loads(result["user_prompt"])["builder_request"]
    if advanced:
        sent = provider.submissions[0][0]
        plan = wire["prototype_brief"]["reviewed_prototype_plan"]
        assert json.loads(sent[-1]["content"])["reviewed_prototype_plan"] == plan
        assert result["generation_plan"]["model_context_digest"] == digest(wire["prototype_brief"])
        repeat = prepare_generation_request(request, metadata=metadata, model="selected", reasoning={"effort": "low"},
                                            provider=provider, journal_dir=tmp_path)
        assert len(provider.submissions) == 1 and repeat["generation_plan"] == result["generation_plan"]
    else:
        assert not provider.submissions
        plan = wire["reviewed_prototype_plan"]
    assert [row["issue_id"] for row in plan["requirements"]] == ["pier", "fog"]
    assert [row["acceptance_criteria"] for row in plan["requirements"]] == [["Виден DOCK-713"], ["Виден FOG-268"]]
    assert plan["change_ref"] == "change:harbor" and plan["project_ref"] == "project:qualification"
    assert plan["original_change_brief"] == metadata["builder_context_packet"]["change"]["intent"]


def test_reviewed_first_draft_preserves_the_original_brief_without_individual_product_checks(tmp_path):
    from adaos.services.builder_context import digest
    request, metadata, proposal = _reviewed_first_draft()
    packet = metadata["builder_context_packet"]
    packet["change"]["issues"] = []
    packet["digest"] = metadata["builder_context_packet_digest"] = digest({k: v for k, v in packet.items() if k != "digest"})
    result = prepare_generation_request(request, metadata=metadata, model="selected", reasoning={},
                                        provider=Provider(proposal), journal_dir=tmp_path)
    plan = json.loads(result["user_prompt"])["builder_request"]["reviewed_prototype_plan"]
    assert plan["requirements"] == [] and plan["original_change_brief"] == packet["change"]["intent"]


def test_automatic_design_receives_the_first_reviewed_plan_as_product_context(tmp_path):
    from adaos.services.builder.activity_design_proposal import PROFILE_AUTO

    request, metadata, proposal = _reviewed_first_draft()
    metadata.update(builder_task_pipeline=True, builder_activity_design_profile=PROFILE_AUTO)
    proposal["activity_design"] = {"kind": "ordinary", "proposal": None}
    provider = Provider(proposal)
    result = prepare_generation_request(request, metadata=metadata, model="selected", reasoning={},
                                        provider=provider, journal_dir=tmp_path)

    messages = provider.submissions[0][0]
    context = json.loads(messages[-1]["content"])["reviewed_prototype_plan"]
    assert [item["issue_id"] for item in context["requirements"]] == ["pier", "fog"]
    wire = json.loads(result["user_prompt"])["builder_request"]
    assert wire["prototype_brief"]["reviewed_prototype_plan"] == context
    assert result["prototype_brief"]["task_contract"]["activity_design_selection"]["kind"] == "ordinary"


@pytest.mark.parametrize("key", ["dynamic_request", "base_request"])
def test_automatic_design_refuses_a_caller_supplied_reviewed_plan(tmp_path, key):
    from adaos.services.builder.activity_design_proposal import PROFILE_AUTO

    request, _, proposal = _reviewed_first_draft()
    request[key]["reviewed_prototype_plan"] = {"requirements": [{"title": "Claimed scope"}]}
    provider = Provider(proposal)
    with pytest.raises(TaskInterpretationRejected) as rejected:
        prepare_generation_request(request, metadata={"builder_task_pipeline": True,
                                    "builder_activity_design_profile": PROFILE_AUTO}, model="selected",
                                   reasoning={}, provider=provider, journal_dir=tmp_path)

    assert rejected.value.findings[0]["code"] == "task.activity_design_scope_invalid"
    assert not provider.submissions


@pytest.mark.parametrize("alter", ["criteria", "empty", "project", "change", "author"])
def test_first_prototype_refuses_changed_or_misaddressed_plan_before_model_use(tmp_path, alter):
    from adaos.services.builder_context import digest
    request, metadata, proposal = _reviewed_first_draft()
    packet = metadata["builder_context_packet"]
    if alter == "criteria":
        packet["change"]["issues"][0]["acceptance_criteria"] = ["Подменено"]
    elif alter == "empty":
        packet["change"]["issues"] = []
    elif alter == "author":
        metadata["source_message_id"] = "m.someone_else"
    else:
        if alter == "project":
            packet["project"]["ref"] = "project:another"
        else:
            packet["change"]["change_id"] = "other-change"
        packet["digest"] = metadata["builder_context_packet_digest"] = digest({k: v for k, v in packet.items() if k != "digest"})
    provider = Provider(proposal)
    with pytest.raises(ValueError, match="reviewed project plan"):
        prepare_generation_request(request, metadata=metadata, model="selected", reasoning={}, provider=provider, journal_dir=tmp_path)
    assert not provider.submissions


def test_semantic_input_preparation_pins_owner_local_output_before_generation(tmp_path):
    from adaos.services.builder_context import digest
    intent, _, proposal = prepared()
    dynamic = {'instruction': intent['statement'], 'scenario_id': 'qualification'}
    request = {'output_mode': 'semantic_v2', 'base_request': {}, 'dynamic_request': dynamic,
        'system_prompt': 'Compile the admitted semantic task.',
        'stable_user_prompt': json.dumps({'stable_builder_context': {}}),
        'capability_user_prompt': json.dumps({'semantic_capability_context': {}}),
        'user_prompt': json.dumps({'builder_request': dynamic})}
    provider = Provider(proposal)
    prepared_request = prepare_generation_request(request, metadata={'builder_task_pipeline': '1',
        'builder_semantic_input_profile': 'semantic-input-v1', 'prototype_intent': intent,
        'builder_ai_resource_ref': 'ai-resource:personal-chatgpt'}, model='selected', reasoning={'effort': 'low'},
        provider=provider, journal_dir=tmp_path)
    schema = prepared_request['provider_output_schema']
    assert prepared_request['generation_plan']['route'] == 'two_stage'
    assert schema['properties']['requirement_bindings']['maxItems'] == 0
    assert prepared_request['generation_plan']['output_schema_digest'] == digest(schema)
    brief_context = json.loads(prepared_request['user_prompt'])['builder_request']['prototype_brief']
    browsing_context = brief_context['workspace_browsing']
    assert browsing_context['invocation_example']['command_bar']['band'] == 'bottom'
    assert browsing_context['operation_targets']['preview'] == ['current_record']
    assert 'workspaceBrowsing' in schema['$defs']
    assert len(provider.submissions) == 1  # Interpretation only; no candidate call or repair.


def test_ordinary_edit_keeps_the_retained_browsing_shape_in_the_provider_contract(tmp_path):
    from pathlib import Path

    from jsonschema import Draft202012Validator

    from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate
    from adaos.services.builder_intent import compile_prototype_brief

    fixture = Path(__file__).parent / 'fixtures' / 'composable_workspaces' / 'drive.browsing.candidate.json'
    candidate = json.loads(fixture.read_bytes())
    candidate['requirement_bindings'] = [{
        'requirement_ref': 'residual:01', 'semantic_refs': [{'kind': 'view', 'id': 'left_files'}],
    }]
    baseline = compile_semantic_prototype_candidate(
        candidate, brief=compile_prototype_brief('Place the primary pane on the left.'),
    )['semantic_document']
    intent, _, proposal = prepared()
    request = {'output_mode': 'semantic_v2', 'base_request': {},
               'dynamic_request': {'instruction': intent['statement'], 'current_semantic': baseline}}
    result = prepare_generation_request(
        request, metadata={'builder_task_pipeline': '1', 'prototype_intent': intent},
        model='selected', reasoning={}, provider=Provider(proposal), journal_dir=tmp_path,
    )

    schema = result['provider_output_schema']
    editable_layout = {'$schema': schema['$schema'], '$defs': schema['$defs'], **schema['properties']['layout']}
    layout_validator = Draft202012Validator(editable_layout)

    def localized(value):
        if isinstance(value, dict):
            if set(value) == {'en'}:
                return {locale: value['en'] for locale in result['output_locales']}
            return {key: localized(item) for key, item in value.items()}
        if isinstance(value, list):
            return [localized(item) for item in value]
        return value

    incomplete = localized(candidate['layout'])
    layout_validator.validate(incomplete)
    incomplete['workspace'].pop('browsing')
    assert not layout_validator.is_valid(incomplete)
    incomplete.pop('workspace')
    assert not layout_validator.is_valid(incomplete)
    assert result['base_request']['prototype_brief']['workspace_browsing']['continuation']


def test_preservation_preparation_composition_and_personal_normalization_share_the_same_pinned_grammar(tmp_path):
    from adaos.sdk.builder import prototype
    from adaos.sdk.llm.llm_client import _llm_root_payload
    from adaos.services.builder.semantic_input import compose_semantic_input
    from test_builder_semantic_reaffirmation import reaffirm
    intent,_,proposal,old,previous,_=reaffirm()
    dynamic={'instruction':intent['statement'],'scenario_id':'qualification','current_semantic':previous}
    request={'output_mode':'semantic_v2','base_request':{},'dynamic_request':dynamic,
        'system_prompt':'Compile the admitted semantic task.',
        'stable_user_prompt':json.dumps({'stable_builder_context':{'semantic_invariants':prototype.semantic_generation_guidance()}}),
        'capability_user_prompt':json.dumps({'semantic_capability_context':{}}),
        'user_prompt':json.dumps({'builder_request':dynamic})}
    provider=Provider(proposal)
    prepared_request=prepare_generation_request(request,metadata={'builder_task_pipeline':'1',
        'builder_semantic_input_profile':'semantic-input-v1','prototype_intent':intent,
        'builder_ai_resource_ref':'ai-resource:personal-chatgpt'},model='selected',reasoning={'effort':'medium'},
        previous_brief=old,provider=provider,journal_dir=tmp_path)
    schema=prepared_request['provider_output_schema']
    assert set(schema['properties'])=={'schema','preserve_baseline'}
    plan=prepared_request['generation_plan']
    text={'format':{'type':'json_schema','strict':True,'schema':schema}}
    messages=[{'role':role,'content':prepared_request[key]} for role,key in (
        ('system','system_prompt'),('user','stable_user_prompt'),('user','capability_user_prompt'),('user','user_prompt'))]
    messages=compose_semantic_input(messages,plan=plan,text=text)
    payload,_=_llm_root_payload(messages,model='selected',reasoning={'effort':'medium'},text=text,
        tools=None,tool_choice='none',generation_plan=plan,generation_transport='personal')
    assert payload and len(provider.submissions)==1  # No generation/API call in this integration witness.


def test_two_stage_preparation_binds_exact_task_and_replays_without_second_interpretation(tmp_path):
    _, _, proposal = prepared()
    provider = Provider(proposal)
    request = invocation(tmp_path, provider)
    assert request['generation_plan']['route'] == 'two_stage'
    assert request['interpretation_receipt']['provider_calls'] == 1
    assert request['interpretation_receipt']['usage']['input_tokens'] == 12
    assert len(provider.submissions) == 1
    assert provider.submissions[0][1]['tools'] == []
    assert request['base_request']['selected_ui_capabilities']['qualification']['prototype_brief'] == request['prototype_brief']
    repeated = invocation(tmp_path, provider)
    assert repeated == request
    assert len(provider.submissions) == 1 and provider.observations == ['same-job']


def test_fresh_composition_and_review_capabilities_do_not_require_a_design_reference(tmp_path):
    intent, _, proposal = prepared()
    guide = {'name': 'observation.json', 'authority': 'reference_only', 'text': '{"layout":"review column"}'}
    request = {'output_mode': 'semantic_v2', 'base_request': {},
               'dynamic_request': {'instruction': intent['statement'], 'scenario_id': 'qualification'}}
    options = dict(metadata={'builder_task_pipeline': '1', 'prototype_intent': intent,
                   'builder_ai_resource_ref': 'ai-resource:personal-chatgpt'},
                   model='selected', reasoning={'effort': 'medium'})
    native = prepare_generation_request(request, provider=Provider(proposal), journal_dir=tmp_path / 'native', **options)
    request['dynamic_request']['reference_artifacts'] = [guide]
    guided = prepare_generation_request(request, provider=Provider(proposal), journal_dir=tmp_path / 'guided', **options)
    assert native['provider_output_schema'] == guided['provider_output_schema']
    assert 'exploredWorkspaceLayout' in native['provider_output_schema']['$defs']
    assert native['dynamic_request']['prototype_brief']['record_review_presentation'] == (
        guided['dynamic_request']['prototype_brief']['record_review_presentation'])
    assert native['task_spec'] == guided['task_spec']
    assert guided['generation_plan']['reference_artifacts_digest']
    assert 'reference_artifacts_digest' not in native['generation_plan']


def test_revision_design_without_an_owned_base_stops_before_inference(tmp_path):
    from adaos.services.builder.generation_profiles import profile_metadata

    intent, _, proposal = prepared()
    provider = Provider(proposal)
    with pytest.raises(TaskInterpretationRejected) as error:
        prepare_generation_request({'output_mode': 'semantic_v2', 'base_request': {},
            'dynamic_request': {'instruction': intent['statement'], 'scenario_id': 'qualification'}},
            metadata=profile_metadata('s2-inline-experience-redesign-v1'),
            model='selected', reasoning={'effort': 'low'}, provider=provider, journal_dir=tmp_path)
    assert error.value.findings[0]['code'] == 'task.revision_design_scope_invalid'
    assert not provider.submissions


def test_explicit_fresh_interpretation_does_not_silently_become_cached_s1_with_a_repair_slot(tmp_path,monkeypatch):
    intent,_,proposal=prepared()
    provider=Provider(proposal)
    from adaos.services.builder import task_pipeline
    monkeypatch.setattr(task_pipeline,'_recover_admitted_interpretation',lambda *a,**k:pytest.fail('Fresh S2 reused old meaning'))
    monkeypatch.setattr(task_pipeline,'_exact_source_replay',lambda *a,**k:pytest.fail('Fresh S2 replayed old meaning'))
    result=prepare_generation_request({'output_mode':'semantic_v2','base_request':{},
        'dynamic_request':{'instruction':intent['statement'],'scenario_id':'qualification'}},
        metadata={'builder_task_pipeline':'1','builder_ai_resource_ref':'ai-resource:personal-chatgpt',
            'prototype_intent':intent,'builder_interpretation_reuse':False,'builder_candidate_repair_limit':0,
            'builder_provider_call_limit':2},model='selected',reasoning={'effort':'high'},
        provider=provider,journal_dir=tmp_path)
    assert len(provider.submissions)==1
    assert result['generation_plan']['route']=='two_stage'
    assert result['generation_plan']['candidate_repair_limit']==0
    assert [row['name'] for row in result['generation_plan']['stages']]==['interpretation','generation']


@pytest.mark.parametrize('existing',[[],['en','ru']])
def test_locale_closure_is_recomputed_from_admitted_meaning_and_baseline_not_a_seed_default(tmp_path,existing):
    from adaos.services.builder_intent import capture_intent
    from adaos.sdk.builder.prototype import semantic_revision_context
    from test_builder_task_assertions import amendment
    from test_builder_task_preservation import prepared_change
    previous,_=prepared_change()
    _,_,initial=prepared()
    base=invocation(tmp_path,Provider(initial))['prototype_brief']
    intent,_,proposal,_=amendment(base)
    previous['title']={code:'Existing' for code in existing} or {'ru':'Исходное'}
    if not existing:
        def ru_only(node):
            if isinstance(node,dict):
                if set(node)<= {'key','en','ru'} and ('ru' in node or 'en' in node):
                    node['ru']=node.get('ru',node.get('en'))
                    node.pop('en',None)
                for child in node.values():ru_only(child)
            elif isinstance(node,list):
                for child in node:ru_only(child)
        ru_only(previous)
    capsule=semantic_revision_context(previous,base,source_ref='semantic.webui.json',revision='001')
    result=prepare_generation_request({'output_mode':'semantic_v2','base_request':{},'output_locales':['en','ru'],
        'dynamic_request':{'instruction':intent['statement'],'current_semantic':capsule,'output_locales':['en','ru']}},
        metadata={'builder_task_pipeline':'1','prototype_intent':intent},model='selected',reasoning=None,
        provider=Provider(proposal),journal_dir=tmp_path,previous_brief=base)
    expected=existing or ['ru']
    assert result['output_locales']==expected
    assert result['dynamic_request']['output_locales']==expected
    assert result['generation_plan']['output_locales']==expected


def test_observation_restart_recovers_the_same_durable_interpretation_job(tmp_path):
    _, _, proposal = prepared()
    provider = Provider(proposal, fail_observation=True)
    with pytest.raises(TimeoutError): invocation(tmp_path, provider)
    provider.fail_observation = False
    request = invocation(tmp_path, provider)
    assert request['task_spec']['interpretation_status'] == 'admitted'
    assert len(provider.submissions) == 1 and provider.observations == ['same-job', 'same-job']


def test_bad_interpretation_is_retained_and_never_becomes_a_candidate_request(tmp_path):
    _, _, proposal = prepared()
    proposal['facts'][0]['value'] = 0
    provider = Provider(proposal)
    with pytest.raises(TaskInterpretationRejected): invocation(tmp_path, provider)
    assert len(provider.submissions) == 1
    retained = json.loads(next(tmp_path.glob('builder-interpretation-*.json')).read_text(encoding='utf-8'))
    assert json.loads(retained['result']['output_text'])['facts'] == proposal['facts']
    assert all('source_clause' in row and 'statement' not in row
               for row in json.loads(retained['result']['output_text'])['requirements'])
    assert retained['admission']['status'] == 'rejected'
    assert retained['admission']['findings'][0]['code'].startswith('task.')


def test_provider_schema_refusal_is_durable_typed_and_never_reinterpreted(tmp_path):
    from adaos.services.builder.task_pipeline import TaskInterpretationProviderFailed
    from adaos.sdk.builder.prototype import task_admission_failure
    class Rejected(Provider):
        def wait(self,job_id,**options):
            self.observations.append(job_id)
            return {'job_id':job_id,'status':'failed','error':'PRIVATE-PROVIDER-PROSE',
                'telemetry':{'provider_calls':1},'tool_telemetry':{'provider_rejection':{
                    'kind':'schema','http_status':400,'code':'invalid_json_schema','param':'text.format.schema'}}}
    provider=Rejected(None)
    for _ in range(2):
        with pytest.raises(TaskInterpretationProviderFailed) as caught:
            invocation(tmp_path,provider)
        refusal=task_admission_failure(caught.value,locale='en')
        assert refusal['error']=='prototype_task_provider_failed'
        assert refusal['next_action']=='repair_provider_contract'
        assert 'PRIVATE' not in str(caught.value) and 'PRIVATE' not in str(refusal)
        assert refusal['candidate_created'] is False and refusal['paid_candidate_generation'] is False
    assert len(provider.submissions)==1 and provider.observations==['same-job']
    retained=json.loads(next(tmp_path.glob('*.json')).read_text(encoding='utf-8'))
    assert retained['status']=='failed' and 'admission' not in retained


def test_interpretation_receipt_does_not_assume_one_call_from_a_job_identity(tmp_path):
    _,_,proposal=prepared()
    class Unmetered(Provider):
        def wait(self,job_id,**options):
            result=super().wait(job_id,**options)
            del result['telemetry']['provider_calls']
            return result
    result=invocation(tmp_path,Unmetered(proposal))
    assert result['interpretation_receipt']['provider_calls'] is None


def test_uncertain_submission_needs_recovery_and_cannot_spend_twice(tmp_path):
    _, _, proposal = prepared()
    class Interrupted(Provider):
        def submit(self, messages, **options):
            self.submissions.append((messages, options))
            raise TimeoutError('Acknowledgement lost')
    provider = Interrupted(proposal)
    with pytest.raises(TimeoutError): invocation(tmp_path, provider)
    with pytest.raises(ValueError, match='outcome is unknown'): invocation(tmp_path, provider)
    assert len(provider.submissions) == 1


@pytest.mark.parametrize("planned", [False, True])
def test_durable_adapter_recovers_lost_submit_acknowledgement_without_a_second_job(tmp_path, planned):
    _, _, proposal = prepared()

    class Durable(Provider):
        def __init__(self):
            super().__init__(proposal)
            self.reconciled = []

        def submit(self, messages, **options):
            self.submissions.append((copy.deepcopy(messages), copy.deepcopy(options)))
            raise TimeoutError('Core committed its job before acknowledgement was lost')

        def reconcile_submission(self, messages, **options):
            self.reconciled.append((copy.deepcopy(messages), copy.deepcopy(options)))
            assert messages == self.submissions[0][0]
            assert options == self.submissions[0][1]
            return {'job_id': 'same-job', 'status': 'queued'}

    provider = Durable()
    from adaos.services.builder.provider_jobs import PlannedBuilderJobs
    port = PlannedBuilderJobs(provider, None, tmp_path) if planned else provider
    with pytest.raises(TimeoutError):
        invocation(tmp_path, port)
    result = invocation(tmp_path, port)
    assert result['task_spec']['interpretation_status'] == 'admitted'
    assert len(provider.submissions) == len(provider.reconciled) == 1
    assert provider.observations == ['same-job']
    retained = json.loads(next(tmp_path.glob('builder-interpretation-*.json')).read_text(encoding='utf-8'))
    assert retained['submission_recovery']['previous_status'] == 'submission_outcome_unknown'


def test_unavailable_mcp_is_admitted_before_spending_on_interpretation(tmp_path, monkeypatch):
    monkeypatch.setenv('ADAOS_BUILDER_PROTOTYPE_MCP_ENABLED', '1')
    from adaos.services.builder import prototype_mcp
    monkeypatch.setattr(prototype_mcp, 'enabled', lambda: False)
    _, _, proposal = prepared()
    provider = Provider(proposal)
    with pytest.raises(TaskInterpretationRejected) as error:
        invocation(tmp_path, provider)
    assert error.value.findings[0]['code'] == 'task.retrieval_unavailable'
    assert not provider.submissions


def test_exact_source_replay_is_one_generation_stage_and_never_reinterprets(tmp_path):
    from adaos.services.builder_intent import capture_intent
    intent, _, proposal = prepared()
    provider = Provider(proposal)
    original = invocation(tmp_path, provider)
    later = capture_intent(intent['statement'], locale=intent['locale'], project_ref='project:qualification',
        source={'kind': 'chat', 'ref': 'a-new-user-turn'})
    request = {'output_mode': 'semantic_v2', 'base_request': {},
        'dynamic_request': {'instruction': later['statement'], 'scenario_id': 'qualification'}}
    result = prepare_generation_request(request, metadata={'builder_task_pipeline': '1',
        'builder_ai_resource_ref': 'ai-resource:personal-chatgpt', 'prototype_intent': later},
        model='exact-selected-model', reasoning={'effort': 'low'}, provider=provider,
        previous_brief=original['prototype_brief'], journal_dir=tmp_path)
    assert result['generation_plan']['route'] == 'single_stage'
    assert result['generation_preflight_plan']['route'] == 'single_stage'
    assert result['interpretation_receipt']['provider_calls'] == 0
    assert len(provider.submissions) == 1
    assert result['prototype_brief']['task_contract']['derivation']['kind'] == 'exact_source_replay'
    assert result['prototype_brief']['task_contract']['derivation']['meaning_source_digest'] == intent['digest']
    assert result['task_spec']['source']['digest'] == later['digest'] != intent['digest']
    assert result['task_spec']['acceptance'] == original['task_spec']['acceptance']


def test_a_self_sealed_contract_cannot_claim_single_stage_execution_without_core_admission(tmp_path):
    from adaos.services.builder.task_interpretation import admit_interpretation
    intent, task, proposal = prepared()
    _, brief = admit_interpretation(task, proposal, intent)
    provider = Provider(proposal)
    request = {'output_mode': 'semantic_v2', 'base_request': {}, 'dynamic_request': {'instruction': intent['statement']}}
    with pytest.raises(TaskInterpretationRejected) as error:
        prepare_generation_request(request, metadata={'builder_task_pipeline': '1',
            'prototype_intent': intent, 'prototype_brief': brief}, model='exact-selected-model', reasoning=None,
            provider=provider, journal_dir=tmp_path)
    assert error.value.findings[0]['code'] == 'task.seed_admission_missing'
    assert not provider.submissions


def test_reused_task_source_is_checked_against_actual_instruction_before_any_model_call(tmp_path):
    from adaos.services.builder.task_pipeline import admit_task_source
    intent, _, proposal = prepared()
    provider = Provider(proposal)
    request = {'output_mode': 'semantic_v2', 'base_request': {}, 'dynamic_request': {'instruction': 'Unrelated source'},
        'task_source': admit_task_source(intent['statement'], metadata={'prototype_intent': intent})}
    with pytest.raises(ValueError, match='disagree'):
        prepare_generation_request(request, metadata={'builder_task_pipeline': '1'}, model='selected',
            reasoning=None, provider=provider, journal_dir=tmp_path)
    assert not provider.submissions


@pytest.mark.parametrize('history', ['legacy', 'foreign'])
def test_known_history_blockers_precede_paid_interpretation(tmp_path, history):
    from adaos.services.builder_intent import compile_prototype_brief, capture_intent
    from adaos.services.builder.task_interpretation import admit_interpretation
    intent, task, proposal = prepared()
    previous = compile_prototype_brief(intent)
    if history == 'foreign':
        from adaos.services.builder.task_spec import seal
        _, previous = admit_interpretation(task, proposal, intent)
        previous['task_contract']['source']['scope']['project_ref'] = 'project:other'
        previous = seal(previous, id_key='brief_id', prefix='brief:')
    provider = Provider(proposal)
    later = capture_intent('Keep all prior behavior.', project_ref='project:qualification')
    with pytest.raises(TaskInterpretationRejected) as error:
        prepare_generation_request({'output_mode':'semantic_v2', 'base_request':{},
            'dynamic_request':{'instruction':later['statement']}},
            metadata={'builder_task_pipeline':'1','prototype_intent':later}, model='selected', reasoning=None,
            provider=provider, journal_dir=tmp_path, previous_brief=previous)
    assert error.value.findings[0]['code'] == ('task.legacy_history_unadmitted' if history == 'legacy' else 'task.history_scope_conflict')
    assert not provider.submissions and not provider.observations


def test_source_mismatch_is_typed_and_cannot_spend(tmp_path):
    intent, _, proposal = prepared()
    provider = Provider(proposal)
    with pytest.raises(TaskInterpretationRejected) as error:
        prepare_generation_request({'output_mode':'semantic_v2','base_request':{},
            'dynamic_request':{'instruction':'Unrelated'}},
            metadata={'builder_task_pipeline':'1','prototype_intent':intent}, model='selected', reasoning=None,
            provider=provider,journal_dir=tmp_path)
    assert error.value.findings[0]['gate'] == 'G0'
    assert error.value.findings[0]['code'] == 'task.source_mismatch'
    assert not provider.submissions


def test_pre_generation_failure_reuses_admitted_meaning_only_on_the_same_history_basis(tmp_path, monkeypatch):
    from adaos.services.builder import task_preservation
    from adaos.services.builder_intent import capture_intent
    from test_builder_task_assertions import amendment
    _,_,initial=prepared()
    initial_provider=Provider(initial)
    original=invocation(tmp_path,initial_provider)
    intent,_,proposal,_=amendment(original['prototype_brief'])
    provider=Provider(proposal)
    request={'output_mode':'semantic_v2','base_request':{},'dynamic_request':{'instruction':intent['statement']}}
    options={'metadata':{'builder_task_pipeline':'1','prototype_intent':intent},'model':'selected',
        'reasoning':None,'provider':provider,'journal_dir':tmp_path,'previous_brief':original['prototype_brief']}
    def refuse(*args):raise TaskInterpretationRejected([{'code':'task.fixture_scope_unresolved','gate':'G4','owner':'capability_admission','detail':'No generation'}])
    with monkeypatch.context() as patch:
        patch.setattr(task_preservation,'fixture_write_scope',refuse)
        with pytest.raises(TaskInterpretationRejected):prepare_generation_request(request,**options)
    assert len(provider.submissions)==1
    failure=json.loads(next(tmp_path.glob('task-preflight-*.json')).read_text(encoding='utf-8'))
    assert failure['candidate_generation_submitted'] is False
    later=capture_intent(intent['statement'],project_ref='project:qualification',source={'kind':'chat','ref':'new-turn'})
    options['metadata']['prototype_intent']=later
    result=prepare_generation_request(request,**options)
    assert result['generation_plan']['route']=='single_stage'
    assert result['interpretation_receipt']['provider_calls']==0
    assert result['interpretation_receipt']['recovered_interpretation_job_id']=='same-job'
    assert len(provider.submissions)==1
    from adaos.services.builder.task_pipeline import _recover_admitted_interpretation
    changed=copy.deepcopy(original['prototype_brief'])
    changed['task_contract']['design_freedom'].append('different accepted history')
    assert _recover_admitted_interpretation(later,changed,tmp_path,{}) is None
    retained = next(path for path in tmp_path.glob('builder-interpretation-*.json')
        if json.loads(path.read_text(encoding='utf-8'))['task_spec']['source']['statement']==intent['statement'])
    record=json.loads(retained.read_text(encoding='utf-8'))
    bad=json.loads(record['result']['output_text'])
    bad['facts'][0]['value']=0
    record['result']['output_text']=json.dumps(bad)
    retained.write_text(json.dumps(record),encoding='utf-8')
    with pytest.raises(TaskInterpretationRejected):prepare_generation_request(request,**options)
    assert len(provider.submissions)==1


def test_first_unmaterialized_task_reuses_meaning_after_new_ingress_even_when_general_switch_is_off(tmp_path):
    from adaos.services.builder_intent import capture_intent
    intent,_,proposal=prepared()
    provider=Provider(proposal)
    original=invocation(tmp_path,provider)
    later=capture_intent(intent['statement'],project_ref=intent['scope']['project_ref'],locale=intent['locale'],
        source={'kind':'chat','ref':'new-user-turn'})
    request={'output_mode':'semantic_v2','base_request':{},'dynamic_request':{'instruction':later['statement']}}
    result=prepare_generation_request(request,metadata={'builder_task_pipeline':'0','prototype_intent':later},
        model='selected',reasoning=None,provider=provider,journal_dir=tmp_path,previous_brief=None)
    assert result['generation_plan']['route']=='single_stage'
    receipt=result['interpretation_receipt']
    assert receipt['provider_calls']==0 and receipt['recovered_interpretation_job_id']=='same-job'
    assert receipt['history_basis_digest'] is None
    assert result['prototype_brief']['task_contract']['facts']==original['prototype_brief']['task_contract']['facts']
    assert len(provider.submissions)==1 and provider.observations==['same-job']
    from adaos.services.builder.task_pipeline import _recover_admitted_interpretation
    other=capture_intent(intent['statement']+' Additional behavior.',project_ref=intent['scope']['project_ref'],locale=intent['locale'])
    assert _recover_admitted_interpretation(other,None,tmp_path,{}) is None


def test_unmaterialized_adoption_cannot_force_a_foreign_legacy_project_or_trust_a_corrupt_receipt(tmp_path):
    from adaos.services.builder_intent import capture_intent
    intent,_,proposal=prepared()
    provider=Provider(proposal)
    invocation(tmp_path,provider)
    foreign=capture_intent(intent['statement'],project_ref='project:foreign',locale=intent['locale'])
    request={'output_mode':'semantic_v2','base_request':{},'dynamic_request':{'instruction':foreign['statement']}}
    assert prepare_generation_request(request,metadata={'builder_task_pipeline':'0','prototype_intent':foreign},
        model='selected',reasoning=None,provider=provider,journal_dir=tmp_path) is request
    path=next(tmp_path.glob('builder-interpretation-*.json'))
    record=json.loads(path.read_text(encoding='utf-8'))
    record['admitted_task']['source']['statement']='Corrupted'
    path.write_text(json.dumps(record),encoding='utf-8')
    with pytest.raises(TaskInterpretationRejected) as error:
        prepare_generation_request({'output_mode':'semantic_v2','base_request':{},'dynamic_request':{'instruction':intent['statement']}},
            metadata={'builder_task_pipeline':'0','prototype_intent':intent},model='selected',reasoning=None,
            provider=provider,journal_dir=tmp_path)
    assert error.value.findings[0]['code']=='task.adoption_receipt_invalid'
    assert len(provider.submissions)==1
