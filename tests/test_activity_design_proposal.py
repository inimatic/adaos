"""A proposed interface is not a second TaskSpec or a source of authority."""
import copy
import json

import pytest
from jsonschema import Draft202012Validator

from adaos.services.builder.activity_design_proposal import (
    PROFILE, PROFILE_V1, PROFILE_V3, PROFILE_AUTO, PROPOSAL_SCHEMA, compile_design, planned_surface_findings,
    proposal_contract, validate_selection_receipt,
)
from adaos.services.builder.task_interpretation import (
    TaskInterpretationRejected, admit_interpretation, interpretation_contract,
    interpretation_messages,
)
from adaos.services.builder.task_pipeline import admit_task_source, prepare_generation_request
from adaos.services.builder.task_spec import compile_task_spec, seal, verify_identity
from adaos.services.builder_intent import capture_intent, compile_prototype_brief
from adaos.services.builder.semantic_prototype import semantic_prototype_provider_contract


def tr(en, ru):
    return {"en": en, "ru": ru}


def prepared():
    statement = ("A readiness overview helps seed exchange volunteers.\n"
                 "An illustrative conversation and a sample readiness summary.\n"
                 "No external effects.")
    intent = capture_intent(statement, locale="en", project_ref="project:seed-exchange",
                            authority={"external_effects": "denied", "destructive_effects": "denied"})
    brief = compile_prototype_brief(intent)
    task = admit_task_source(statement, metadata={"prototype_intent": intent, "prototype_brief": brief,
                                                 "builder_activity_design_profile": PROFILE})["task_spec"]
    base = {"schema": "adaos.builder.task_interpretation.v1", "source_digest": intent["digest"],
            "clause_roles": [{"clause_id":"clause:001","roles":["product"]},
                             {"clause_id":"clause:002","roles":["product"]},
                             {"clause_id":"clause:003","roles":["policy"]}],
            "requirements": [{"id":f"r{index}", "clause_ids":[row["id"]], "statement":row["text"].strip(),
                              "kind":kind,"operation":None,"verification_family":family,"supersedes":[]}
                             for index,(row,kind,family) in enumerate(zip(task["clauses"],
                                  ("information","ui","policy"),("runtime","layout","policy")),1)],
            "facts":[],"transitions":[],"constraints":[],"questions":[],"design_freedom":[]}
    summary = {"id":"readiness-summary", "capability_ref":"static.markdown", "region_role":"result",
               "source_clause_refs":["clause:001","clause:002"], "purpose":"Show observed readiness"}
    dialogue = {"id":"discussion", "capability_ref":"ui.chat", "region_role":"dialogue",
                "source_clause_refs":["clause:002"], "purpose":"Retain illustrative discussion"}
    design = {"schema":PROPOSAL_SCHEMA,
              "activity":{"id":"readiness","kind":"focus","goal":{
                  "kind":"message", "translations":tr("Review {event}", "Проверьте {event}"),
                  "parameters":[{"name":"event","surface_ref":"surface:readiness-summary","field":"title"}]},
                  "header_region_ref":"toolbar","focus_region_ref":"result","companion_ref":"surface:discussion",
                  "moments":[{"id":"review","label":tr("Readiness","Готовность"),"caption":None,
                              "purpose":tr("Check the result","Проверьте результат"),"guidance":None,
                              "focal_refs":["surface:readiness-summary"],"supporting_refs":[],"decision":None}],
                  "observation":None},
              "surface_plan":[summary,dialogue],"groups":[],
              "audience":{"clause_id":"clause:001","quote":"seed exchange volunteers"},
              "outcome":{"clause_id":"clause:001","quote":"A readiness overview"}}
    return intent, brief, task, base, design


def test_fresh_source_design_extends_the_same_interpretation_and_preserves_requirements():
    intent, seed, task, base, design = prepared()
    _, plain = admit_interpretation(compile_task_spec(intent, seed), base, intent)
    admitted, brief = admit_interpretation(task, {**base, "activity_design":design}, intent)
    context = brief["interface_context"]
    assert context["authority"] == "admitted_prototype_design"
    assert context["design_candidate"]["source_digest"] == intent["digest"]
    assert context["design_candidate"]["review_state"] == "proposal"
    assert context["design_candidate"]["candidate_layout_mode"] == "core_owned_v1"
    assert context["layout"]["activity"]["geometry"] == {"region_refs":["dialogue"],"viewport_refs":[]}
    assert context["layout"]["workspace"]["compact_peers"]["default_region_ref"] == "result"
    assert not context["acceptance"] and not brief["operations"]
    assert admitted["reviewed_interface_context"] == context
    assert brief["actors"]["value"] == "seed exchange volunteers"
    assert brief["outcome"]["value"] == "A readiness overview"
    for key in ("requirements","facts","transitions","constraints"):
        assert brief["task_contract"][key] == plain["task_contract"][key]
    verify_identity(admitted, id_key="task_spec_id", prefix="task:")
    verify_identity(brief, id_key="brief_id", prefix="brief:")
    assert compile_task_spec(intent, brief)["reviewed_interface_context"] == context


def test_strict_contract_adds_only_the_opt_in_design_grammar():
    _, seed, task, base, design = prepared()
    assert "activity_design" not in interpretation_contract()["properties"]
    for provider in (False, True):
        schema = interpretation_contract(task=task, provider=provider)
        Draft202012Validator.check_schema(schema)
        def strict_types(node):
            if isinstance(node,dict):
                if "enum" in node or "const" in node:
                    assert "type" in node
                for value in node.values(): strict_types(value)
            elif isinstance(node,list):
                for value in node: strict_types(value)
        strict_types(schema["$defs"]["activityExperience"])
        strict_types(schema["$defs"]["activityText"])
        strict_types(schema["$defs"]["activityFixtureObservation"])
        strict_types(schema["$defs"]["activityFixtureMoment"])
        payload = copy.deepcopy({**base,"activity_design":design})
        if provider:
            for row in payload["requirements"]:
                row["reaffirms"] = []
        Draft202012Validator(schema).validate(payload)
    body = json.loads(interpretation_messages(task)[1]["content"])["interpretation_request"]
    assert body["activity_design_guidance"]["profile"] == PROFILE
    assert "activity_design_guidance" not in json.loads(interpretation_messages(
        compile_task_spec(prepared()[0],seed))[1]["content"])["interpretation_request"]


def test_automatic_observation_uses_the_same_admitted_design_and_retains_exact_selection():
    from adaos.services.builder_context import digest
    intent, seed, task, base, design = prepared()
    auto = seal({**task,"activity_design_profile":PROFILE_AUTO})
    explicit = seal({**task,"activity_design_profile":PROFILE_V3})
    proposal = {"kind":"observation","proposal":design}
    _, prior = admit_interpretation(explicit,{**base,"activity_design":design},intent)
    admitted, brief = admit_interpretation(auto,{**base,"activity_design":proposal},intent)
    assert brief["interface_context"] == prior["interface_context"]
    selection = {"profile":PROFILE_AUTO,"kind":"observation","selected_profile":PROFILE_V3,
        "selection_digest":digest(proposal),"design_proposal_digest":digest(design)}
    assert brief["task_contract"]["activity_design_selection"] == selection
    assert admitted["activity_design_selection"] == selection == validate_selection_receipt(brief)
    assert compile_task_spec(intent,brief)["activity_design_selection"] == selection
    for key in ("requirements","facts","transitions","constraints"):
        assert brief["task_contract"][key] == prior["task_contract"][key]
    assert semantic_prototype_provider_contract(version="v2",brief=brief) == semantic_prototype_provider_contract(version="v2",brief=prior)
    for provider in (False,True):
        schema=interpretation_contract(task=auto,provider=provider)
        Draft202012Validator.check_schema(schema)
        for field in ("facts","transitions"):
            assert schema["properties"][field].get("maxItems") != 0
        wire = copy.deepcopy({**base,"activity_design":proposal})
        if provider:
            for row in wire["requirements"]:row["reaffirms"] = []
        validator=Draft202012Validator(schema)
        validator.validate(wire)
        assert not validator.is_valid({**wire,"activity_design":{"kind":"resource","proposal":design}})
        assert not validator.is_valid({**wire,"activity_design":{"kind":"ordinary","proposal":design}})
    guidance=json.loads(interpretation_messages(auto)[1]["content"])["interpretation_request"]["activity_design_guidance"]
    assert guidance["profile"] == PROFILE_AUTO and "ordinary" in guidance
    assert guidance["observation"]["profile"] == PROFILE_V3


def test_automatic_ordinary_preserves_task_without_an_imposed_activity_plan():
    from adaos.services.builder.activity_design_proposal import bind_candidate_layout
    from adaos.services.builder.semantic_prototype import SemanticPrototypeValidationError
    intent, seed, task, base, design = prepared()
    auto = seal({**task,"activity_design_profile":PROFILE_AUTO})
    _, normal=admit_interpretation(compile_task_spec(intent,seed),base,intent)
    admitted, brief=admit_interpretation(auto,{**base,"activity_design":{"kind":"ordinary","proposal":None}},intent)
    assert "interface_context" not in brief and "reviewed_interface_context" not in admitted
    receipt=brief["task_contract"]["activity_design_selection"]
    assert receipt["kind"]=="ordinary" and receipt["selected_profile"] is None and receipt["design_proposal_digest"] is None
    for key in ("requirements","facts","transitions","constraints"):
        assert brief["task_contract"][key] == normal["task_contract"][key]
    assert semantic_prototype_provider_contract(version="v2",brief=brief)==semantic_prototype_provider_contract(version="v2",brief=normal)
    candidate={"schema":"adaos.builder.semantic_prototype_candidate.v2","layout":{"pattern":"dashboard"}}
    assert bind_candidate_layout(candidate,brief)==(candidate,[])
    with pytest.raises(SemanticPrototypeValidationError,match="ordinary branch"):
        bind_candidate_layout({**candidate,"layout":{"activity":design["activity"]}},brief)
    wrong=copy.deepcopy(brief);wrong["interface_context"]=compile_design(task,design)[0]
    with pytest.raises(ValueError,match="Ordinary composition"):
        validate_selection_receipt(wrong)


def test_automatic_resource_design_does_not_create_storage_for_display_only_work():
    intent,_,task,base,design=prepared()
    auto=seal({**task,"activity_design_profile":PROFILE_AUTO})
    resource=copy.deepcopy(design)
    resource["surface_plan"]=[];resource["view_plan"]=[{"id":"samples","role":"collection","surface":"inline",
        "source_clause_refs":["clause:001"],"purpose":"Review samples"}]
    resource["activity"].update(goal=tr("Review","Проверьте"),companion_ref=None)
    resource["activity"]["moments"][0]["focal_refs"]=["view:samples"]
    proposal={**base,"activity_design":{"kind":"resource","proposal":resource}}
    Draft202012Validator(interpretation_contract(task=auto)).validate(proposal)
    with pytest.raises(TaskInterpretationRejected,match="needs grounded records"):
        admit_interpretation(auto,proposal,intent)


def test_automatic_selection_is_fresh_primary_only_and_does_not_repurpose_repair():
    with pytest.raises(TaskInterpretationRejected,match="no admitted candidate repair"):
        prepare_generation_request({"output_mode":"semantic_v2"},metadata={"builder_task_pipeline":True,
            "builder_activity_design_profile":PROFILE_AUTO,"builder_candidate_repair_limit":1},
            model="unused",reasoning=None,provider=None,journal_dir=None)


@pytest.mark.parametrize("fault",["unknown-clause","unknown-text-field","duplicate-surface","unassigned-surface",
                                  "invented-audience","bad-parameter","unsafe-scope","duplicate-role","false-companion"])
def test_invalid_design_is_rejected_without_promoting_authority(fault):
    intent, _, task, base, design = prepared()
    if fault == "unknown-clause": design["surface_plan"][0]["source_clause_refs"] = ["clause:999"]
    elif fault == "unknown-text-field": design["activity"]["goal"]["parameters"][0]["field"] = "fixture.value"
    elif fault == "duplicate-surface": design["surface_plan"].append(copy.deepcopy(design["surface_plan"][0]))
    elif fault == "unassigned-surface": design["surface_plan"].append({**design["surface_plan"][0],"id":"unassigned"})
    elif fault == "invented-audience": design["audience"]["quote"] = "staff customers"
    elif fault == "bad-parameter": design["activity"]["goal"]["translations"]["ru"] = "Проверьте всё"
    elif fault == "unsafe-scope":
        task = seal({**task,"authority":{**task["authority"],"external_effects":"allowed"}})
    elif fault == "duplicate-role": design["activity"]["moments"][0]["supporting_refs"] = ["surface:readiness-summary"]
    elif fault == "false-companion": design["activity"]["companion_ref"] = "surface:readiness-summary"
    with pytest.raises(TaskInterpretationRejected) as raised:
        admit_interpretation(task,{**base,"activity_design":design},intent)
    if fault == "unsafe-scope":
        assert raised.value.findings[0]["code"] == "task.interpretation_task_source_conflict"
        with pytest.raises(ValueError,match="restricted to the Prototype"):
            compile_design(task,design)
    else:
        assert raised.value.findings[0]["code"] in {"task.activity_design_rejected","task.interpretation_shape_invalid"}


def test_no_companion_does_not_force_an_empty_workspace_composition():
    _, _, task, _, design = prepared()
    design["activity"]["companion_ref"] = None
    design["surface_plan"].pop()
    context, _ = compile_design(task,design)
    assert "workspace" not in context["layout"]
    assert "geometry" not in context["layout"]["activity"]


def test_inspector_and_groups_are_compiled_without_model_geometry():
    _,_,task,_,design = prepared()
    extra = {**design["surface_plan"][0],"id":"preview","capability_ref":"visual.workspacePreview","region_role":"inspector"}
    design["surface_plan"].append(extra)
    design["groups"] = [{"id":"readiness","title":tr("Checks","Проверки"),"layout":"grid","columns":2,
                         "expanded":None,"surface_ids":["readiness-summary"]}]
    design["activity"]["moments"][0]["focal_refs"] = ["group:readiness"]
    context,_ = compile_design(task,design)
    assert context["layout"]["activity"]["geometry"] == {"region_refs":["dialogue"],"viewport_refs":["surface:preview"]}
    modes = context["layout"]["workspace"]["mode_switcher"]["modes"]
    assert "inspector" not in modes[0]["region_refs"] and "inspector" in modes[1]["region_refs"]
    assert [row["max_px"] for row in context["layout"]["regions"] if row["id"]=="dialogue"] == [680]


def test_exact_surface_families_and_ids_are_frozen_for_the_second_stage():
    intent,_,task,base,design = prepared()
    _,brief = admit_interpretation(task,{**base,"activity_design":design},intent)
    context = brief["interface_context"]
    schema = semantic_prototype_provider_contract(version="v2", locales=("en","ru"),brief=brief)
    Draft202012Validator.check_schema(schema)
    assert "layout" not in schema["properties"] and "layout" not in schema["required"]
    assert schema["$defs"]["workspaceSummarySurface"]["properties"]["id"]["enum"] == ["readiness-summary"]
    assert schema["$defs"]["workspaceConversationSurface"]["properties"]["region_role"]["enum"] == ["dialogue"]
    rows = [{key:row[key] for key in ("id","capability_ref","region_role")} | {"binding_mode":"fixture"}
            for row in context["design_candidate"]["surface_plan"]]
    assert not planned_surface_findings({"capability_surfaces":rows},context)
    for changed in (rows[:-1], [{**rows[0],"id":"other"},rows[1]], [{**rows[0],"region_role":"inspector"},rows[1]]):
        assert planned_surface_findings({"capability_surfaces":changed},context)[0]["code"] == "semantic.activity_design_surface_plan_changed"


def test_focus_and_journey_are_discriminated_in_the_strict_authoring_grammar():
    _,_,task,_,design=prepared()
    validator=Draft202012Validator(proposal_contract(task,provider=True))
    assert validator.is_valid(design)
    duplicate=copy.deepcopy(design)
    duplicate['activity']['moments'].append({**duplicate['activity']['moments'][0],'id':'another'})
    assert not validator.is_valid(duplicate)
    observed=copy.deepcopy(design)
    observed['activity']['observation']={'binding_mode':'fixture','current_ref':'review','initial_inspected_ref':'review',
        'states':[{'moment_ref':'review','status':'ready','eligible':True,'status_label':tr('Ready','Готово')}]}
    assert not validator.is_valid(observed)
    observed['activity']['kind']='journey'
    assert not validator.is_valid(observed)  # An ordered journey needs multiple moments.
    prior=seal({**task,'activity_design_profile':PROFILE_V1})
    assert Draft202012Validator(proposal_contract(prior)).is_valid(duplicate)


def test_core_layout_wire_omission_compiles_exactly_without_a_model_copy():
    from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate, SemanticPrototypeValidationError
    from adaos.services.builder.prototype_context import prototype_model_requirement_inventory, compile_prototype_model_context
    from adaos.e2e.activity_experience_conformance import summary
    intent,_,task,base,design=prepared()
    _,brief=admit_interpretation(task,{**base,'activity_design':design},intent)
    chat={'id':'discussion','capability_ref':'ui.chat','region_role':'dialogue','title':tr('Discussion','Диалог'),
        'binding_mode':'fixture','binding_contract':'adaos.ui.workspace_conversation_fixture.v1',
        'fixture':{'conversation_id':'sample-discussion','agent_label':tr('Companion','Помощник'),'messages':[]},
        'proof':{'kind':'conversation_history','message_count':0}}
    owners=[summary('readiness-summary',tr('Seed exchange','Обмен семенами'),tr('Sample readiness','Пример готовности')),chat]
    inventory=prototype_model_requirement_inventory(brief)
    candidate={'schema':'adaos.builder.semantic_prototype_candidate.v2','document_id':'seed-exchange',
        'title':tr('Seed exchange','Обмен семенами'),'resources':[],'views':[],'relationships':[],
        'capability_surfaces':owners,'commands':[],'representative_states':[],
        'requirement_bindings':[{'requirement_ref':row['id'],'semantic_refs':[{'kind':'surface','id':'readiness-summary'},
            {'kind':'surface','id':'discussion'}]} for row in inventory],
        'capability_gaps':[],'automation_requirements':[]}
    # Strict wire requires explicit owner-local declaration slots on these
    # surfaces only if the current provider grammar asks for them.
    wire=semantic_prototype_provider_contract(version='v2',locales=('en','ru'),brief=brief)
    for surface in owners:
        definition='workspaceSummarySurface' if surface['capability_ref']=='static.markdown' else 'workspaceConversationSurface'
        if 'fulfills' in wire['$defs'][definition]['required']:surface['fulfills']=[]
    Draft202012Validator(wire).validate(candidate)
    original=copy.deepcopy(candidate)
    compiled=compile_semantic_prototype_candidate(candidate,brief=brief,project_ref='project:seed-exchange')
    assert candidate==original and compiled['semantic_document']['layout']==brief['interface_context']['layout']
    assert any(row['kind']=='core_owned_activity_layout' for row in compiled['normalizations'])
    assert 'candidate_layout_policy' in compile_prototype_model_context(brief,compact=True)
    with pytest.raises(SemanticPrototypeValidationError,match='must omit'):
        compile_semantic_prototype_candidate({**candidate,'layout':brief['interface_context']['layout']},brief=brief)
    prior=seal({**task,'activity_design_profile':PROFILE_V1})
    _,old=admit_interpretation(prior,{**base,'activity_design':design},intent)
    assert 'candidate_layout_mode' not in old['interface_context']['design_candidate']
    assert 'layout' in semantic_prototype_provider_contract(version='v2',locales=('en','ru'),brief=old)['properties']


def test_exact_source_display_values_bind_to_existing_inspection_without_new_requirements():
    intent,_,_,_,design=prepared()
    statement=intent['statement']+'\nShow sample checks with these exact English names: Seed inventory, Table signage.'
    intent=capture_intent(statement,locale='en',project_ref='project:seed-exchange')
    task=admit_task_source(statement,metadata={'prototype_intent':intent,'builder_activity_design_profile':PROFILE})['task_spec']
    plan={'id':'checks','capability_ref':'ui.list','region_role':'result','source_clause_refs':['clause:004'],
          'purpose':'Inspect exact sample checks'}
    design['surface_plan'].append(plan)
    design['activity']['moments'][0]['focal_refs'].append('surface:checks')
    context,_=compile_design(task,design)
    [literal]=context['design_candidate']['display_literals']
    assert literal['locale']=='en' and literal['values']==['Seed inventory','Table signage']
    assert literal['surface_ref']=='surface:checks'
    children=[{'id':row['id'],'capability_ref':row['capability_ref'],'region_role':row['region_role'],'binding_mode':'fixture'}
              for row in context['design_candidate']['surface_plan']]
    children[-1]['fixture']={'items':[{'title':tr('Seed inventory','Семена')},{'title':tr('Table signage','Таблички')} ]}
    assert not planned_surface_findings({'capability_surfaces':children},context)
    children[-1]['fixture']['items'][1]['title']['en']='Example signage'
    assert planned_surface_findings({'capability_surfaces':children},context)[0]['code']=='semantic.activity_display_literals_changed'
    forged=copy.deepcopy(context)
    forged['design_candidate']['display_literals'][0]['values']=['Fake label']
    with pytest.raises(ValueError,match='different source or display evidence'):
        compile_prototype_brief(intent,interface_context=forged)
    design['surface_plan'].append({**plan,'id':'other-collection'})
    design['activity']['moments'][0]['focal_refs'].append('surface:other-collection')
    with pytest.raises(ValueError,match='unambiguous planned inspection'):
        compile_design(task,design)


def test_unreviewed_profile_cannot_be_used_to_replace_an_existing_design_or_skip_admission():
    intent,_,task,base,design = prepared()
    context,_ = compile_design(task,design)
    claimed = compile_prototype_brief(intent,interface_context=context)
    with pytest.raises(TaskInterpretationRejected,match="substitute"):
        admit_task_source(intent["statement"],metadata={"prototype_intent":intent,"prototype_brief":claimed})
    with pytest.raises(TaskInterpretationRejected,match="fresh unreviewed"):
        admit_task_source(intent["statement"],metadata={"prototype_intent":intent,"prototype_brief":claimed,
                          "builder_activity_design_profile":PROFILE})
    with pytest.raises(ValueError,match="different source"):
        compile_prototype_brief(capture_intent("An unrelated request"),interface_context=context)
    with pytest.raises(TaskInterpretationRejected,match="explicitly enabled fresh"):
        prepare_generation_request({"output_mode":"legacy"},metadata={"builder_task_pipeline":True,
            "builder_activity_design_profile":PROFILE},model="unused",reasoning=None,provider=None,journal_dir=None)
