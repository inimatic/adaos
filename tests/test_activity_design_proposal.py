"""A proposed interface is not a second TaskSpec or a source of authority."""
import copy
import json

import pytest
from jsonschema import Draft202012Validator

from adaos.services.builder.activity_design_proposal import (
    PROFILE, PROPOSAL_SCHEMA, compile_design, planned_surface_findings,
    proposal_contract,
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
    assert schema["$defs"]["workspaceSummarySurface"]["properties"]["id"]["enum"] == ["readiness-summary"]
    assert schema["$defs"]["workspaceConversationSurface"]["properties"]["region_role"]["enum"] == ["dialogue"]
    rows = [{key:row[key] for key in ("id","capability_ref","region_role")} | {"binding_mode":"fixture"}
            for row in context["design_candidate"]["surface_plan"]]
    assert not planned_surface_findings({"capability_surfaces":rows},context)
    for changed in (rows[:-1], [{**rows[0],"id":"other"},rows[1]], [{**rows[0],"region_role":"inspector"},rows[1]]):
        assert planned_surface_findings({"capability_surfaces":changed},context)[0]["code"] == "semantic.activity_design_surface_plan_changed"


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
