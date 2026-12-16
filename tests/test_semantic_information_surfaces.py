"""Typed information is a presentation, not a fictitious resource/editor."""
import copy
import json

import pytest
from jsonschema import Draft202012Validator

from adaos.services.builder.semantic_prototype import (
    compile_semantic_prototype_candidate, semantic_prototype_provider_contract,
    SemanticPrototypeValidationError,
)
from adaos.services.builder.prototype_context import prototype_model_requirement_inventory
from adaos.services.builder.task_interpretation import admit_interpretation, interpretation_contract
from adaos.services.builder.activity_design_proposal import PROFILE_V1
from adaos.services.builder.task_spec import seal
from adaos.services.builder.workflow import BuilderWorkflowError
from adaos.services.ui_component_contracts import (
    admitted_workspace_surface_refs, component_context_for_workspace, project_workspace_component_contract,
    workspace_profile_version,
)
from adaos.services.ui_widget_inputs import flatten_widgets,widget_input_findings
from test_activity_design_proposal import prepared,tr


def information_candidate(*, field_values=False):
    intent,_,task,base,design=prepared()
    design['surface_plan'][0]['capability_ref']='item.details'
    design['surface_plan'].append({'id':'review-criteria','capability_ref':'ui.list.summary','region_role':'result',
        'source_clause_refs':['clause:001'],'purpose':'Read independent sample criteria without selection'})
    design['activity']['moments'][0]['focal_refs'].append('surface:review-criteria')
    if field_values:
        from adaos.services.builder.activity_design_proposal import PROFILE_V3
        task=seal({**task,'activity_design_profile':PROFILE_V3})
        design['activity']['goal']={'kind':'message','translations':tr(
            'For {audience}; tables: {count}; ready: {ready}; permission: {handoff}',
            'Для {audience}; столов: {count}; готовность: {ready}; разрешение: {handoff}'),
            'parameters':[{'name':name,'surface_ref':'surface:readiness-summary','field':f'fixture.fields.{name}.value'}
                          for name in ('audience','count','ready','handoff')]}
    _,brief=admit_interpretation(task,{**base,'activity_design':design},intent)
    fields={'id':'readiness-summary','capability_ref':'item.details','region_role':'result',
        'title':tr('Your idea','Ваш замысел'),'binding_mode':'fixture','binding_contract':'adaos.ui.workspace_field_stack_fixture.v1',
        'fixture':{'fields':[{'id':'audience','label':tr('Audience','Для кого'),'value':tr('Volunteers','Волонтёры')},
                             {'id':'count','label':tr('Tables','Столы'),'value':3},
                             {'id':'ready','label':tr('Ready','Готово'),'value':False},
                             {'id':'handoff','label':tr('Handoff permission','Разрешение на передачу'),'value':None}]},
        'proof':{'kind':'field_stack','field_count':4},'fulfills':[]}
    summary={'id':'review-criteria','capability_ref':'ui.list.summary','region_role':'result','numbered':True,
        'title':tr('First result','Первый результат'),'binding_mode':'fixture','binding_contract':'adaos.ui.workspace_readonly_summary_fixture.v1',
        'fixture':{'items':[{'id':'packing','title':tr('Check packing','Проверить упаковку'),
            'subtitle':tr('See the receipt','Посмотреть квитанцию'),'badge':tr('Not verified','Не проверено')},
            {'id':'signage','title':tr('Check signage','Проверить таблички'),'subtitle':None,'badge':None}]},
        'proof':{'kind':'summary_items','item_count':2},'fulfills':[]}
    chat={'id':'discussion','capability_ref':'ui.chat','region_role':'dialogue','title':tr('Discussion','Диалог'),
        'binding_mode':'fixture','binding_contract':'adaos.ui.workspace_conversation_fixture.v1',
        'fixture':{'conversation_id':'sample-discussion','agent_label':tr('Companion','Помощник'),'messages':[]},
        'proof':{'kind':'conversation_history','message_count':0},'fulfills':[]}
    refs=prototype_model_requirement_inventory(brief)
    candidate={'schema':'adaos.builder.semantic_prototype_candidate.v2','document_id':'information-readiness',
        'title':tr('Seed exchange','Обмен семенами'),'resources':[],'views':[],'relationships':[],
        'capability_surfaces':[fields,summary,chat],'commands':[],'representative_states':[],
        'requirement_bindings':[{'requirement_ref':row['id'],'semantic_refs':[{'kind':'surface','id':'readiness-summary'},
            {'kind':'surface','id':'discussion'},{'kind':'surface','id':'review-criteria'}]} for row in refs],
        'capability_gaps':[],'automation_requirements':[]}
    return candidate,brief


def test_native_information_surfaces_compile_to_existing_read_only_widgets_and_exact_pins():
    candidate,brief=information_candidate()
    wire=semantic_prototype_provider_contract(version='v2',locales=('en','ru'),brief=brief)
    Draft202012Validator.check_schema(wire)
    Draft202012Validator(wire).validate(candidate)
    result=compile_semantic_prototype_candidate(candidate,brief=brief,project_ref='project:information-readiness')
    doc=result['semantic_document']
    assert not any(doc[key] for key in ('resources','views','commands','relationships','automation_requirements','capability_gaps'))
    assert doc['layout']==brief['interface_context']['layout']
    page=result['webui']['ui']['application']['desktop']['pageSchema']
    by_id={row['id']:row for row in flatten_widgets(page['widgets'])}
    facts=by_id['readiness-summary']
    assert facts['type']=='item.details' and facts['inputs']['fieldStack'] is True
    assert 'selectedStateKey' not in facts['inputs'] and not facts.get('actions')
    values=facts['dataSource']['value']
    fields={row['id']:row for row in facts['inputs']['fields']}
    assert values[fields['audience']['key']]=='Volunteers'
    assert values[fields['count']['key']]==3
    assert values[fields['ready']['key']] is False
    assert values[fields['handoff']['key']] is None
    assert fields['handoff'].get('unobservedText')=='Not observed'
    assert values[fields['audience']['key']+'_i18n']['key'] in result['locale_dictionaries']['ru']
    summary=by_id['review-criteria-summary']
    assert summary['type']=='ui.list' and summary['inputs']['variant']=='summary' and summary['inputs']['numbered'] is True
    assert not summary.get('actions') and not any(key in summary['inputs'] for key in ('selectedStateKey','currentKey','buttons'))
    assert summary['dataSource']['literal'] is True and summary['dataSource']['value'][0]['badge']=='Not verified'
    assert not widget_input_findings(page)
    assert result['webui']['ui']['application']['desktop']['pageSchema']['meta']['builder']['workspace_component_contract']['version']=='1.6.0'
    relations=result['contract_lowering']['workspace_family']['relations']
    assert {'workspace.field_stack','workspace.read_only_summary'} <= {row['mapping_id'] for row in relations}
    assert any('review-criteria-summary' in path for path in result['source_map']['surface:review-criteria'])


@pytest.mark.parametrize('fault',['duplicate-field','count','duplicate-summary','action'])
def test_information_surface_cannot_gain_a_selection_or_fabricated_proof(fault):
    candidate,brief=information_candidate()
    if fault=='duplicate-field':
        candidate['capability_surfaces'][0]['fixture']['fields'][1]['id']='audience'
    elif fault=='count':candidate['capability_surfaces'][0]['proof']['field_count']=2
    elif fault=='duplicate-summary':candidate['capability_surfaces'][1]['fixture']['items'][1]['id']='packing'
    else:candidate['capability_surfaces'][1]['actions']=[{'on':'select','type':'updateState','params':{'approved':True}}]
    with pytest.raises(BuilderWorkflowError):
        compile_semantic_prototype_candidate(candidate,brief=brief)


def test_information_profile_is_explicit_and_old_family_declarations_remain_separate():
    _,brief=information_candidate()
    pin=component_context_for_workspace(brief)['pin']
    assert pin['family_sources'][1]['version']=='1.6.0'
    assert {'item.details','ui.list','layout.group'} <= set(pin['required_ids'])
    assert workspace_profile_version(['ui.chat'],activity=brief['interface_context']['layout']['activity'])=='1.5.0'
    assert set(project_workspace_component_contract('1.5.0')['semantic_surfaces'])=={
        'ui.chat','ui.list','feedback.taskProgress','static.markdown','visual.metricTile','visual.workspacePreview'}
    implicit=copy.deepcopy(brief)
    implicit['interface_context'].pop('functional_surface_refs')
    assert not {'item.details','ui.list.summary'}&admitted_workspace_surface_refs(implicit)


def test_observation_profile_excludes_business_fact_and_transition_arrays_but_legacy_remains():
    _,_,task,base,design=prepared()
    wire=interpretation_contract(task=task,provider=True)
    assert wire['properties']['facts']['maxItems']==0 and wire['properties']['transitions']['maxItems']==0
    assert {'item.details','ui.list.summary'}<=set(wire['$defs']['activityDesignSurface']['properties']['capability_ref']['enum'])
    old=interpretation_contract(task=seal({**task,'activity_design_profile':PROFILE_V1}),provider=True)
    assert old['properties']['facts'].get('maxItems',1)>0
    assert 'ui.list.summary' not in old['$defs']['activityDesignSurface']['properties']['capability_ref']['enum']


def test_unavailable_future_moment_has_navigation_but_no_invented_body_or_data():
    from adaos.services.builder.activity_design_proposal import compile_design,proposal_contract
    candidate,_=information_candidate()
    intent,_,task,base,design=prepared()
    design['surface_plan'][0]['capability_ref']='item.details'
    design['surface_plan'].append({'id':'review-criteria','capability_ref':'ui.list.summary','region_role':'result',
        'source_clause_refs':['clause:001'],'purpose':'Read independent sample criteria without selection'})
    activity=design['activity']
    activity['moments'][0]['focal_refs'].append('surface:review-criteria')
    activity['moments'].append({'id':'later','label':tr('Later','Позже'),'caption':None,
        'purpose':tr('Future handoff','Будущая передача'),'guidance':None,'focal_refs':[],
        'supporting_refs':[],'decision':None})
    activity['kind']='journey'
    activity['observation']={'binding_mode':'fixture','current_ref':'review','initial_inspected_ref':'review','states':[
        {'moment_ref':'review','status':'ready','eligible':True,'status_label':tr('Review','Проверка')},
        {'moment_ref':'later','status':'not_started','eligible':False,'status_label':tr('Unavailable','Недоступно')}]}
    _,brief=admit_interpretation(task,{**base,'activity_design':design},intent)
    assert brief['interface_context']['layout']['activity']['deferred_content']=='navigation_only'
    result=compile_semantic_prototype_candidate(candidate,brief=brief,project_ref='project:information-readiness')
    page=result['webui']['ui']['application']['desktop']['pageSchema']
    by_id={row['id']:row for row in flatten_widgets(page['widgets'])}
    steps=by_id['activity-readiness-steps']
    assert steps['dataSource']['value'][-1]['disabled'] is True
    assert not any(key.startswith('activity-readiness-later-') for key in by_id)
    assert result['source_map']['moment:later']==['ui.application.desktop.pageSchema.widgets.@activity-readiness-steps']
    assert page['meta']['builder']['workspace_component_contract']['version']=='1.7.0'
    assert len(result['semantic_document']['capability_surfaces'])==3
    assert not result['automation_requirements']
    invalid=copy.deepcopy(design)
    invalid['activity']['observation']['states'][-1]['eligible']=True
    with pytest.raises(ValueError,match='eligible moment needs focal'):
        compile_design(task,invalid)
    legacy=seal({**task,'activity_design_profile':PROFILE_V1})
    assert not Draft202012Validator(proposal_contract(legacy)).is_valid(design)


def test_managed_information_title_edit_preserves_activity_message_template_and_exact_owner(tmp_path):
    from adaos.sdk.builder import semantic_ui as sdk
    from adaos.services.builder.semantic_graph import SemanticGraphService
    from adaos.services.builder.semantic_admission import SemanticAdmissionService, PROPOSAL_SCHEMA
    from adaos.services.builder.semantic_proposer import provider_contract
    from adaos.services.builder.workflow import BuilderWorkflowService

    candidate,brief=information_candidate()
    result=compile_semantic_prototype_candidate(candidate,brief=brief,project_ref='project:information-readiness')
    before=result['semantic_document']
    root=tmp_path/'scenarios'/'information-readiness'
    skills=tmp_path/'skills'
    root.mkdir(parents=True);skills.mkdir()
    files={'semantic.webui.json':before, 'webui.json':result['webui'],
           'scenario.json':{'id':root.name,'version':'0.1.0','ui':{'manifest':'webui.json'}},
           'ui_revisions/001.json':{},
           **{f'assets/i18n/{locale}.json':messages for locale,messages in result['locale_dictionaries'].items()}}
    for name,value in files.items():
        path=root/name;path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps(value,ensure_ascii=False),encoding='utf-8')
    (root/'ui_revisions/current.txt').write_text('001\n',encoding='utf-8')
    (root/'scenario.yaml').write_text(f'id: {root.name}\nversion: 0.1.0\n',encoding='utf-8')
    workflow=BuilderWorkflowService(skills,root.parent,state_dir=tmp_path/'state')
    workflow.transition('scenario',root.name,'plan_change_set',metadata={'change_set_id':'presentation-change',
        'request':'Change only the displayed name of the readiness summary.',
        'issues':[{'issue_id':'presentation','title':'Display name','lane':'prototype',
                   'acceptance_criteria':['Keep the summary facts and meaning of the message unchanged.']}]})
    graph=SemanticGraphService(workflow);admission=SemanticAdmissionService(graph)
    project='scenario:'+root.name
    ref='surface:readiness-summary';summary='surface:review-criteria'
    inspected=graph.inspect(project_ref=project)
    assert inspected['status']=='verified'
    refs={row['ref']:row for row in inspected['refs']}
    assert set(refs[summary]['supported_writes'])=={'title.en','title.ru'}
    assert refs[ref]['presentation_dependents']==[{'ref':'activity:readiness',
        'path':'$.layout.activity.goal.parameters[0].surface_ref','relation':'activity.copy_parameter'}]
    from pathlib import Path
    inspector_schema=json.loads((Path(__file__).resolve().parents[1]/'src/adaos/abi/builder.semantic_inspector.v1.schema.json').read_text('utf-8'))
    Draft202012Validator(inspector_schema).validate(inspected)
    packet=admission.begin(project_ref=project,instruction='Use exactly Room readiness / Готовность зала as the displayed name.',
        source_message_id='source-1',write_refs=[ref],write_properties={ref:['title.en','title.ru']},
        operation_kinds=['label.set'],max_ops=2)
    source=packet['authoring_discovery']['source']
    assert next(row for row in source['families'] if row['contract_id']=='ui.workspace_observation')['version']=='1.6.0'
    assert 'item.details' in packet['authoring_discovery']['required_closure']
    proposal={'schema':PROPOSAL_SCHEMA,'status':'proposed','message':'','ops':[
        {'kind':'label.set','ref':ref,'locale':'en','text':'Room readiness'},
        {'kind':'label.set','ref':ref,'locale':'ru','text':'Готовность зала'}]}
    Draft202012Validator(provider_contract(packet)).validate(proposal)
    planned=admission.prepare(project_ref=project,admission_id=packet['admission_id'],proposal=proposal)
    transaction=graph.apply(planned['request'])
    after=json.loads((root/'semantic.webui.json').read_text(encoding='utf-8'))
    expected=copy.deepcopy(before)
    expected['capability_surfaces'][0]['title'].update(en='Room readiness',ru='Готовность зала')
    assert after==expected
    assert sdk.replay(after,transaction['inverse_ops'],write_refs=[ref])['semantic_document']==before
    assert graph.apply(planned['request'])['replayed'] is True
    runtime=json.loads((root/'webui.json').read_text(encoding='utf-8'))
    def goal(webui):
        return next(row for row in flatten_widgets(webui['ui']['application']['desktop']['pageSchema']['widgets'])
                    if row['id']=='activity-readiness-goal')['inputs']['description_i18n']
    old,new=goal(result['webui']),goal(runtime)
    assert new['key']==old['key'] and new['translations']==old['translations']
    assert new['dataParams']['event']['value']['translations']=={'en':'Room readiness','ru':'Готовность зала'}
    assert graph.inspect(project_ref=project)['status']=='verified'


def test_contextual_copy_uses_exact_stable_field_values_not_the_card_title_or_a_new_source():
    from adaos.services.builder.semantic_activity import accepted_presentation_copy_handoff
    from adaos.services.builder.semantic_graph_model import semantic_document_to_graph,semantic_graph_to_document
    candidate,brief=information_candidate(field_values=True)
    compiled=compile_semantic_prototype_candidate(candidate,brief=brief,project_ref='project:information-readiness')
    def copy_spec(result):
        page=result['webui']['ui']['application']['desktop']['pageSchema']
        return next(row for row in flatten_widgets(page['widgets']) if row['id']=='activity-readiness-goal')['inputs']
    inputs=copy_spec(compiled);spec=inputs['description_i18n']
    assert spec['dataParams']['audience']['value']['translations']=={'en':'Volunteers','ru':'Волонтёры'}
    assert spec['dataParams']['count']['value']==3
    assert spec['dataParams']['ready']['value'] is False
    assert spec['dataParams']['handoff']['value']['translations']=={'en':'Not observed','ru':'Нет наблюдения'}
    assert inputs['description']=='For Volunteers; tables: 3; ready: false; permission: Not observed'
    assert compiled['contract_lowering']['workspace_family']['source']['version']=='1.8.0'
    assert not compiled['automation_requirements']
    # Reorder the actual fields and change exactly one illustrative data value.
    changed=copy.deepcopy(candidate)
    fields=changed['capability_surfaces'][0]['fixture']['fields']
    fields.reverse()
    next(row for row in fields if row['id']=='audience')['value']=tr('Families','Семьи')
    successor=compile_semantic_prototype_candidate(changed,brief=brief,project_ref='project:information-readiness')
    updated=copy_spec(successor)['description_i18n']
    expected=copy.deepcopy(spec);expected['dataParams']['audience']['value']['translations']=tr('Families','Семьи')
    assert updated==expected and not successor['automation_requirements']
    assert compiled['semantic_document']['layout']==successor['semantic_document']['layout']
    graph=semantic_document_to_graph(successor['semantic_document'],brief=brief)
    assert semantic_graph_to_document(graph,brief=brief)==successor['semantic_document']
    accepted={'decision':'accepted','revision':'001','webui_digest':'sha256:'+'a'*64,
              'admitted_meaning':{'semantic_digest':successor['semantic_digest'],'publication_ref':'prototype-publication:'+'b'*24},
              'automation_requirements':[]}
    handoff=accepted_presentation_copy_handoff(successor['semantic_document'],accepted)
    assert {p['field'] for p in handoff['message_sources'][0]['parameters']}=={
        'fixture.fields.audience.value','fixture.fields.count.value','fixture.fields.ready.value','fixture.fields.handoff.value'}
    assert handoff['automation_requirement_refs']==[]


def test_field_parameter_refuses_missing_identity_wrong_role_and_old_authoring_wire():
    from adaos.services.builder.activity_design_proposal import PROFILE_V3,compile_design,proposal_contract
    candidate,brief=information_candidate(field_values=True)
    fields=candidate['capability_surfaces'][0]['fixture']['fields']
    fields.pop(0);candidate['capability_surfaces'][0]['proof']['field_count']=len(fields)
    with pytest.raises(BuilderWorkflowError,match='stable field identity'):
        compile_semantic_prototype_candidate(candidate,brief=brief)
    intent,_,task,base,design=prepared()
    design['activity']['goal']['parameters'][0]['field']='fixture.fields.0.value'
    assert not Draft202012Validator(proposal_contract(task)).is_valid(design)
    upgraded=seal({**task,'activity_design_profile':PROFILE_V3})
    assert Draft202012Validator(proposal_contract(upgraded)).is_valid(design)
    # A planned markdown surface cannot be treated as a typed field owner.
    with pytest.raises(ValueError,match='planned scalar port'):
        compile_design(upgraded,design)


def test_field_value_authoring_wire_discriminates_group_layout_parameters():
    from adaos.services.builder.activity_design_proposal import PROFILE_V3,proposal_contract
    _,_,task,_,design=prepared()
    task=seal({**task,'activity_design_profile':PROFILE_V3})
    group={'id':'readiness','title':tr('Readiness','Готовность'),'layout':'stack','columns':None,
           'expanded':None,'surface_ids':['readiness-summary']}
    design['groups']=[group]
    validator=Draft202012Validator(proposal_contract(task,provider=True))
    assert validator.is_valid(design)
    for change in ({'columns':1},{'expanded':True},{'layout':'grid'},{'layout':'disclosure'}):
        invalid=copy.deepcopy(design);invalid['groups'][0].update(change)
        assert not validator.is_valid(invalid)
    for change in ({'layout':'grid','columns':2},{'layout':'disclosure','expanded':True},{'layout':'section'}):
        valid=copy.deepcopy(design);valid['groups'][0].update(change)
        assert validator.is_valid(valid)
