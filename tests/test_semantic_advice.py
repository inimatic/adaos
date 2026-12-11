"""Supplemental help is not an essential instruction, action or data port."""
import copy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from adaos.e2e.activity_experience_conformance import advisory_activity_reference, parameterized_activity_reference
from adaos.services.builder.activity_design_proposal import PROFILE_AUTO, PROFILE_V3, PROFILE_V4, proposal_contract
from adaos.services.builder.semantic_activity import accepted_presentation_copy_handoff, activity_layout_findings
from adaos.services.builder.semantic_graph_model import semantic_document_to_graph
from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate, semantic_prototype_provider_contract
from adaos.services.builder.task_interpretation import admit_interpretation, interpretation_contract
from adaos.services.builder.task_spec import seal
from adaos.services.builder_intent import capture_intent, compile_prototype_brief
from adaos.services.ui_component_contracts import component_context_for_workspace, component_contract_findings, lowering_receipt
from adaos.services.ui_widget_inputs import flatten_widgets, widget_input_findings
from test_activity_design_proposal import prepared, tr


ROOT=Path(__file__).resolve().parents[1]


def widgets(result):
    return {row["id"]:row for row in flatten_widgets(result["webui"]["ui"]["application"]["desktop"]["pageSchema"]["widgets"])}


@pytest.mark.parametrize("name",["builder","pm"])
def test_advice_is_a_separate_typed_slot_with_existing_context_and_unchanged_authority(name):
    candidate,brief,proof=advisory_activity_reference(ROOT,name)
    prior_candidate,prior_brief=parameterized_activity_reference(ROOT,name)
    result=compile_semantic_prototype_candidate(candidate,brief=brief,project_ref="fixture:advice-"+name)
    baseline=compile_semantic_prototype_candidate(prior_candidate,brief=prior_brief,project_ref="fixture:advice-"+name)
    doc=result["semantic_document"];old=baseline["semantic_document"]
    for key in ("resources","views","relationships","commands","capability_surfaces","automation_requirements","capability_gaps"):
        assert doc[key]==old[key]
    assert component_context_for_workspace(brief)["pin"]["family_sources"][1]["version"]=="1.9.0"
    assert not widget_input_findings(result["webui"])
    assert not component_contract_findings(result["webui"])
    current=widgets(result)[proof["heading"]];previous=widgets(baseline)[proof["heading"]]
    assert current["title_i18n"]==previous["title_i18n"]
    assert current["inputs"]["description_i18n"]==previous["inputs"]["description_i18n"]
    assert current["inputs"]["description"]==proof["expected"]["en"]["guidance"]
    assert current["inputs"]["advice"]==proof["expected"]["en"]["advice"]
    assert "advice" not in previous["inputs"]
    assert "actions" not in current and not current["children"]
    # Both the exact message template and existing parameter are preserved.
    advice=next(row for row in doc["layout"]["activity"]["moments"] if row["id"]==proof["moment"])["advice"]
    spec=current["inputs"]["advice_i18n"]
    assert spec["translations"]==advice["translations"]
    parameter=advice["parameters"][0]
    source=next(row for row in doc["capability_surfaces"] if "surface:"+row["id"]==parameter["surface_ref"])
    assert spec["dataParams"]=={parameter["name"]:{"source":"literal","value":{"translations":{
        locale:source["title"][locale] for locale in ("en","ru")}}}}
    graph=semantic_document_to_graph(doc,brief=brief)
    assert any(edge["relation"]=="activity.copy_parameter" and edge["source"]=="moment:"+proof["moment"]
        and edge["target"]==parameter["surface_ref"] and ".advice.parameters[" in edge["path"] for edge in graph["edges"])
    handoff=accepted_presentation_copy_handoff(doc,{"decision":"accepted","revision":"001","webui_digest":"sha256:"+"a"*64,
        "admitted_meaning":{"semantic_digest":result["semantic_digest"],"publication_ref":"prototype-publication:"+"b"*24},
        "automation_requirements":[]})
    assert any(row["path"].endswith(".advice") for row in handoff["message_sources"])
    assert handoff["automation_requirement_refs"]==[]
    types=semantic_prototype_provider_contract(version="v2",brief=brief)
    assert "advice" in types["$defs"]["activityMoment"]["required"]
    old_types=semantic_prototype_provider_contract(version="v2",brief=prior_brief)
    assert "advice" not in old_types["$defs"]["activityMoment"]["properties"]


def test_advice_requires_an_explicit_complete_nullable_shape_and_reachable_moment():
    candidate,brief,_=advisory_activity_reference(ROOT,"builder")
    layout=candidate["layout"]
    malformed=copy.deepcopy(layout);malformed["activity"]["moments"][0].pop("advice")
    assert any(row["code"]=="semantic.activity_advice_shape_invalid" for row in activity_layout_findings(malformed))
    unreachable=copy.deepcopy(layout);unreachable["activity"]["moments"][2]["advice"]=tr("Tip","Подсказка")
    assert any(row["code"]=="semantic.activity_advice_unreachable" for row in activity_layout_findings(unreachable))
    invalid=copy.deepcopy(layout);invalid["activity"]["moments"][1]["advice"]["translations"]["ru"]="Нет параметра"
    assert any(row["code"]=="semantic.activity_copy_binding_invalid" for row in activity_layout_findings(invalid))


def test_fixed_advice_uses_the_locale_sidecar_without_data_or_a_hidden_override():
    candidate,prior,proof=advisory_activity_reference(ROOT,"pm")
    message=tr("Return to the evidence at any time.","К сведениям можно вернуться в любой момент.")
    candidate["layout"]["activity"]["moments"][0]["advice"]=message
    interface=copy.deepcopy(prior["interface_context"])
    interface["layout"]=copy.deepcopy(candidate["layout"])
    brief=compile_prototype_brief(capture_intent(prior["problem"]["value"]),interface_context=interface)
    result=compile_semantic_prototype_candidate(candidate,brief=brief,project_ref="fixture:fixed-advice")
    inputs=widgets(result)[proof["heading"]]["inputs"]
    spec=inputs["advice_i18n"]
    assert set(spec)=={"key","fallback"} and inputs["advice"]==message["en"]
    assert {lang:values[spec["key"]] for lang,values in result["locale_dictionaries"].items()}==message
    spec["translations"]={"en":"A hidden replacement"}
    with pytest.raises(ValueError,match="activity_advice_projection_changed"):
        lowering_receipt(result["semantic_document"],result["webui"])


def test_fresh_v4_first_wire_admits_advice_without_new_task_facts_and_old_auto_profile_is_not_rebased():
    intent,seed,task,base,design=prepared()
    old=seal({**task,"activity_design_profile":PROFILE_V3})
    new=seal({**task,"activity_design_profile":PROFILE_V4})
    proposed=copy.deepcopy(design)
    proposed["activity"]["moments"][0]["advice"]={"kind":"message","translations":tr("Tip about {event}","Подсказка про {event}"),
        "parameters":[{"name":"event","surface_ref":"surface:readiness-summary","field":"title"}]}
    for provider in (False,True):
        contract=interpretation_contract(task=new,provider=provider)
        Draft202012Validator.check_schema(contract)
        packet=copy.deepcopy({**base,"activity_design":proposed})
        if provider:
            for req in packet["requirements"]:req["reaffirms"]=[]
        Draft202012Validator(contract).validate(packet)
    assert not Draft202012Validator(proposal_contract(old)).is_valid(proposed)
    assert Draft202012Validator(proposal_contract(new)).is_valid(proposed)
    automatic=proposal_contract(seal({**task,"activity_design_profile":PROFILE_AUTO}))
    assert all("advice" not in value.get("properties",{}) for key,value in automatic["$defs"].items()
        if key.endswith("activityMoment"))
    _,prior=admit_interpretation(old,{**base,"activity_design":design},intent)
    _,fresh=admit_interpretation(new,{**base,"activity_design":proposed},intent)
    for key in ("requirements","facts","transitions","constraints"):
        assert fresh["task_contract"][key]==prior["task_contract"][key]
    assert component_context_for_workspace(fresh)["pin"]["family_sources"][1]["version"]=="1.9.0"
    assert "layout" not in semantic_prototype_provider_contract(version="v2",brief=fresh)["properties"]


def test_legacy_recheck_allows_only_a_new_validation_catalog_identity():
    from adaos.e2e.activity_design_conformance import retained_compiler_payload
    old={"webui":{"example":"exact"},"semantic_digest":"sha256:"+"c"*64,
        "validation":{"ok":True,"catalog_digest":"sha256:"+"a"*64,"findings":[]}}
    new=copy.deepcopy(old);new["validation"]["catalog_digest"]="sha256:"+"b"*64
    assert retained_compiler_payload(old,new)=={"authored_payload_exact":True,"validation_findings_exact":True,
        "previous_catalog_digest":"sha256:"+"a"*64,"current_catalog_digest":"sha256:"+"b"*64}
    for changed in ({**new,"webui":{"example":"changed"}}, {**new,"validation":{**new["validation"],"findings":["new"]}}):
        with pytest.raises(ValueError,match="exact authored payload"):
            retained_compiler_payload(old,changed)
